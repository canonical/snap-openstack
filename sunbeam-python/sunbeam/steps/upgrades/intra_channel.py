# SPDX-FileCopyrightText: 2023 - Canonical Ltd
# SPDX-License-Identifier: Apache-2.0

import logging
import queue

from requests.exceptions import RequestException
from rich.console import Console

from sunbeam import versions
from sunbeam.clusterd.client import Client
from sunbeam.clusterd.service import RemoteException
from sunbeam.core.common import (
    BaseStep,
    Result,
    ResultType,
    StepContext,
    SunbeamException,
    update_status_background,
)
from sunbeam.core.deployment import Deployment, Networks
from sunbeam.core.juju import (
    ActionFailedException,
    ApplicationNotFoundException,
    JujuException,
    JujuHelper,
    JujuStepHelper,
    JujuWaitException,
    build_pre_status_overlay,
)
from sunbeam.core.manifest import Manifest
from sunbeam.core.openstack import OPENSTACK_MODEL
from sunbeam.core.terraform import TerraformInitStep
from sunbeam.features.interface.v1.base import is_maas_deployment
from sunbeam.steps.chrony import DeployChronyClientInfraStep
from sunbeam.steps.cinder_volume import (
    DeployCinderVolumeApplicationStep,
    get_cinder_volume_config,
)
from sunbeam.steps.hypervisor import ReapplyHypervisorTerraformPlanStep
from sunbeam.steps.k8s import (
    EnsureCiliumDeviceByHostStep,
    EnsureDefaultL2AdvertisementMutedStep,
    EnsureL2AdvertisementByHostStep,
)
from sunbeam.steps.microceph import DeployMicrocephApplicationStep
from sunbeam.steps.microovn import (
    DeployMicroOVNApplicationStep,
)
from sunbeam.steps.mysql import (
    MySQLCharmUpgradeStep,
    MySQLRouterCharmRefreshStep,
    ReapplyMySQLTerraformPlanStep,
    get_mysql_applications,
    in_progress_mysql_application,
    load_upgrade_state,
)
from sunbeam.steps.openstack import (
    OpenStackPatchLoadBalancerServicesIPPoolStep,
    OpenStackPatchLoadBalancerServicesIPStep,
    ReapplyOpenStackTerraformPlanStep,
    ValidateInfraAppsStep,
    build_overlay_dict,
)
from sunbeam.steps.role_distributor import DeployRoleDistributorApplicationStep
from sunbeam.steps.sunbeam_machine import DeploySunbeamMachineApplicationStep
from sunbeam.steps.upgrades.base import UpgradeCoordinator, UpgradeFeatures
from sunbeam.storage.base import StorageBackendBase
from sunbeam.storage.manager import StorageBackendManager
from sunbeam.storage.steps import (
    PRINCIPAL_NON_HA_APPLICATION,
    DeploySpecificCinderVolumeStep,
)

LOG = logging.getLogger(__name__)
console = Console()

INFRA_APPS = ["mysql-k8s", "mysql-router-k8s", "vault-k8s", "k8s", "traefik-k8s"]

# Charms that must be refreshed with trust=True so that their upgrade-charm
# hook has the necessary k8s RBAC permissions (e.g. get/patch StatefulSets).
# octavia-k8s needs trust to remove legacy containers during upgrade.
CHARMS_REQUIRING_TRUST = {"octavia-k8s"}

# Snap-based charm applications that expose a refresh-snap action.
# These need to be refreshed explicitly after the charm refresh because
# their snaps are held to prevent spontaneous snapd auto-refreshes.
SNAP_APPS_MACHINE_MODEL: list[str] = [
    "openstack-hypervisor",
    "openstack-network-agents",
    "cinder-volume",
    "cinder-volume-noha",
    "epa-orchestrator",
    "manila-data",
    # consul-client apps deployed by the instance-recovery feature;
    # up to 3 apps depending on how many networks are in use.
    "consul-client-management",
    "consul-client-tenant",
    "consul-client-storage",
]

# Snap-based charm applications deployed in the infra model (MAAS only).
SNAP_APPS_INFRA_MODEL: list[str] = [
    "sunbeam-clusterd",
]

# Machine-model snap charms whose Terraform plans run *after* RefreshSnapStep
# and whose refresh-snap action accepts an optional `channel` parameter.
# Passing the target channel explicitly avoids reading a stale/invalid
# deployed snap-channel before Terraform applies the updated manifest.
# Excluded:
# - cinder-volume-noha: config already reapplied before RefreshSnapStep by
#   DeploySpecificCinderVolumeStep.
# - sunbeam-clusterd: config already reapplied before RefreshSnapStep by
#   ReapplyInfraModelConfigStep.
# - consul-client-*: its refresh-snap action does not accept a `channel` param.
SNAP_APPS_WITH_EXPLICIT_CHANNEL: frozenset[str] = frozenset(
    {
        "cinder-volume",
        "openstack-hypervisor",
        "openstack-network-agents",
        "epa-orchestrator",
        "manila-data",
    }
)


def _get_target_snap_channel(app_name: str, manifest: Manifest) -> str | None:
    """Return the effective manifest snap-channel for *app_name*, or None.

    Returns None for apps that do not accept a `channel` action parameter or
    whose config is already applied before RefreshSnapStep.
    """
    if app_name not in SNAP_APPS_WITH_EXPLICIT_CHANNEL:
        return None
    if app_name == "cinder-volume":
        return get_cinder_volume_config(manifest)["snap-channel"]
    charm_manifest = manifest.find_charm(app_name)
    if (
        charm_manifest
        and charm_manifest.config
        and "snap-channel" in charm_manifest.config
    ):
        return charm_manifest.config["snap-channel"]
    return versions.OPENSTACK_CHANNEL


class LatestInChannel(BaseStep, JujuStepHelper):
    def __init__(self, deployment: Deployment, jhelper: JujuHelper, manifest: Manifest):
        """Upgrade all charms to latest in current channel.

        :jhelper: Helper for interacting with pylibjuju
        """
        super().__init__(
            "In channel upgrade", "Upgrade charms to latest revision in current channel"
        )
        self.deployment = deployment
        self.jhelper = jhelper
        self.manifest = manifest

    def is_skip(self, context: StepContext) -> Result:
        """Step can be skipped if nothing needs refreshing."""
        return Result(ResultType.COMPLETED)

    def is_track_changed_for_any_charm(self, deployed_apps: dict):
        """Check if chanel track is same in manifest and deployed app."""
        for app_name, (charm, channel, _) in deployed_apps.items():
            # Infra apps are managed by dedicated subcommands; skip them.
            if charm in INFRA_APPS:
                continue
            charm_manifest = self.manifest.core.software.charms.get(charm)
            if not charm_manifest:
                for _, feature in self.manifest.get_features():
                    charm_manifest = feature.software.charms.get(charm)
                    if not charm_manifest:
                        continue
            if not charm_manifest:
                LOG.debug("Charm is not present in manifest: %s", charm)
                continue

            channel_from_manifest = charm_manifest.channel or ""
            if not channel_from_manifest:
                # No channel specified in manifest (revision only), skip track check
                continue
            track_from_manifest = channel_from_manifest.split("/")[0]
            track_from_deployed_app = channel.split("/")[0]
            # Compare tracks
            if track_from_manifest != track_from_deployed_app:
                LOG.debug(
                    "Channel track for app %s is different between the manifest "
                    "and the actual deployment (manifest: %s, deployed: %s)",
                    app_name,
                    track_from_manifest,
                    track_from_deployed_app,
                )
                return True

        return False

    def _wait_after_refresh(
        self,
        refreshed_apps: list[str],
        model: str,
        pre_refresh_status: dict[str, str],
        context: StepContext | None = None,
    ) -> Result:
        """Wait for refreshed apps to settle after a juju refresh.

        Each app is accepted in its pre-refresh workload status OR active so
        that apps that were in a non-active state before the refresh are not
        held against an impossible condition.
        """
        if not refreshed_apps:
            return Result(ResultType.COMPLETED)

        LOG.debug("Waiting for apps %s in model %s", refreshed_apps, model)
        if model == OPENSTACK_MODEL:
            overlay = build_pre_status_overlay(
                refreshed_apps,
                pre_refresh_status,
                build_overlay_dict(refreshed_apps),
            )
            LOG.debug("Waiting overlay for %s: %s", model, overlay)
            status_queue: queue.Queue[str] = queue.Queue()
            status = context.status if context else None
            task = update_status_background(self, refreshed_apps, status_queue, status)
            try:
                self.jhelper.wait_until_desired_status(
                    model,
                    refreshed_apps,
                    timeout=3600,  # 60 minutes
                    queue=status_queue,
                    overlay=overlay,
                )
            except (JujuWaitException, TimeoutError) as e:
                LOG.warning("Timed out waiting for refreshed %s: %r", refreshed_apps, e)
                return Result(ResultType.FAILED, str(e))
            finally:
                task.stop()
        else:
            # For machine applications, accept the pre-refresh status plus
            # active and unknown.
            try:
                for app_name in refreshed_apps:
                    prior = pre_refresh_status.get(app_name, "active")
                    accepted = list({prior, "active", "unknown"})
                    LOG.debug(
                        "Waiting for %s in %s with accepted_status=%s",
                        app_name,
                        model,
                        accepted,
                    )
                    self.jhelper.wait_application_ready(
                        app_name,
                        model,
                        accepted_status=accepted,
                        timeout=1800,  # 30 minutes
                    )
            except TimeoutError as e:
                LOG.warning("Timed out waiting for refreshed %s: %r", app_name, e)
                return Result(ResultType.FAILED, str(e))

        return Result(ResultType.COMPLETED)

    def refresh_apps(
        self, apps: dict, model: str, context: StepContext | None = None
    ) -> Result:
        """Refresh apps in the model.

        If there is no manifest charm entry, refresh the charm to latest revision.
        If manifest charm exists, refresh using channel and revision from manifest.

        After the refresh the wait accepts the app's pre-refresh workload status
        OR active.  This avoids false timeouts for apps that were in a
        non-active state (e.g. waiting, blocked) before the refresh was issued.
        """
        # Snapshot the workload status of every app before the refresh so the
        # post-refresh wait can use it as one of the accepted statuses.
        pre_refresh_status: dict[str, str] = {}
        try:
            pre_refresh_status = self.jhelper.snapshot_workload_status(
                model, list(apps)
            )
        except Exception:
            LOG.debug("Could not fetch pre-refresh status", exc_info=True)
        LOG.debug("Pre-refresh workload status in %s: %s", model, pre_refresh_status)

        refreshed_apps = []
        for app_name, (charm, channel, _) in apps.items():
            # Skip infra apps, they are refreshed via `sunbeam cluster refresh <app>`
            if charm in INFRA_APPS:
                continue
            manifest_charm = self.manifest.find_charm(charm)
            trust = charm in CHARMS_REQUIRING_TRUST

            if not manifest_charm:
                LOG.debug("Running refresh for app %s (no manifest entry)", app_name)
                self.jhelper.charm_refresh(app_name, model, trust=trust)
                refreshed_apps.append(app_name)
            else:
                LOG.debug("Running refresh for app %s with manifest config", app_name)
                self.jhelper.charm_refresh(
                    app_name,
                    model,
                    channel=manifest_charm.channel,
                    revision=manifest_charm.revision,
                    trust=trust,
                )
                refreshed_apps.append(app_name)

        return self._wait_after_refresh(
            refreshed_apps, model, pre_refresh_status, context
        )

    def run(self, context: StepContext) -> Result:
        """Refresh all charms identified as needing a refresh.

        If the manifest has charm channel and revision, terraform apply should update
        the charms.
        If the manifest has only charm, then juju refresh is required if channel is
        same as deployed charm, otherwise juju upgrade charm.
        """
        deployed_infra_apps: dict = {}
        if is_maas_deployment(self.deployment):
            deployed_infra_apps = self.get_charm_deployed_versions(
                self.deployment.infra_model
            )
        deployed_k8s_apps = self.get_charm_deployed_versions(OPENSTACK_MODEL)
        deployed_machine_apps = self.get_charm_deployed_versions(
            self.deployment.openstack_machines_model
        )

        all_deployed_apps = deployed_k8s_apps.copy()
        all_deployed_apps.update(deployed_machine_apps)
        all_deployed_apps.update(deployed_infra_apps)
        LOG.debug("All deployed apps: %s", all_deployed_apps)
        if self.is_track_changed_for_any_charm(all_deployed_apps):
            error_msg = (
                "Manifest has track values that require upgrades, rerun with "
                "option --upgrade-release for release upgrades."
            )
            return Result(ResultType.FAILED, error_msg)

        if is_maas_deployment(self.deployment):
            result = self.refresh_apps(
                deployed_infra_apps, self.deployment.infra_model, context
            )
            if result.result_type == ResultType.FAILED:
                return result

        result = self.refresh_apps(deployed_k8s_apps, OPENSTACK_MODEL, context)
        if result.result_type == ResultType.FAILED:
            return result

        result = self.refresh_apps(
            deployed_machine_apps, self.deployment.openstack_machines_model, context
        )
        if result.result_type == ResultType.FAILED:
            return result

        return Result(ResultType.COMPLETED)


class ReapplyInfraModelConfigStep(BaseStep, JujuStepHelper):
    """Re-apply manifest config to openstack-infra model applications.

    The infra model is not managed by Terraform, so config changes from
    the manifest must be applied directly via Juju.
    """

    # Map of Juju application name -> charm name in manifest
    INFRA_APPS: dict[str, str] = {
        "sunbeam-clusterd": "sunbeam-clusterd",
        "tls-operator": "self-signed-certificates",
    }

    def __init__(self, deployment: Deployment, jhelper: JujuHelper, manifest: Manifest):
        super().__init__(
            "Reapply infra model config",
            "Re-applying config to openstack-infra model applications",
        )
        self.deployment = deployment
        self.jhelper = jhelper
        self.manifest = manifest

    def is_skip(self, context: StepContext) -> Result:
        """Skip if not a MAAS deployment."""
        if not is_maas_deployment(self.deployment):
            return Result(ResultType.SKIPPED)
        return Result(ResultType.COMPLETED)

    def run(self, context: StepContext) -> Result:
        """Apply manifest charm config to each infra model application."""
        model = self.deployment.infra_model  # type: ignore[attr-defined]
        for app_name, charm_name in self.INFRA_APPS.items():
            charm_manifest = self.manifest.core.software.charms.get(charm_name)
            if not charm_manifest or not charm_manifest.config:
                LOG.debug(
                    "No manifest config for %s, skipping config reapply", charm_name
                )
                continue
            LOG.debug(
                "Reapplying config for %s in %s: %s",
                app_name,
                model,
                charm_manifest.config,
            )
            self.jhelper.set_app_config(app_name, model, charm_manifest.config)
        return Result(ResultType.COMPLETED)


class RefreshSnapStep(BaseStep, JujuStepHelper):
    """Run refresh-snap action on all snap-based charm units.

    This step must run after the charm refresh (so that the new refresh-snap
    action handler is present) and before any Terraform plan is applied.
    Snaps are held to prevent spontaneous snapd auto-refreshes; this step
    triggers a snap refresh on every unit before the Terraform plans are
    applied. For charms whose Terraform plans run later and whose refresh-snap
    action accepts a ``channel`` override, the effective target channel from
    the manifest is passed explicitly so a stale deployed ``snap-channel``
    cannot block recovery.
    """

    def __init__(self, deployment: Deployment, jhelper: JujuHelper, manifest: Manifest):
        super().__init__(
            "Refresh snaps",
            "Run refresh-snap action on snap-based charm units",
        )
        self.deployment = deployment
        self.jhelper = jhelper
        self.manifest = manifest

    def _refresh_snap_for_apps(
        self, apps: list[str], model: str, context: StepContext | None = None
    ) -> Result:
        """Run refresh-snap action on all units of *apps* in *model*."""
        for app_name in apps:
            try:
                application = self.jhelper.get_application(app_name, model)
            except ApplicationNotFoundException:
                LOG.debug(
                    "Application %s is not found in %s, skipping snap refresh",
                    app_name,
                    model,
                )
                continue

            target_channel = _get_target_snap_channel(app_name, self.manifest)
            params: dict[str, dict[str, str]] = {}
            if target_channel is not None:
                params["action_params"] = {"channel": target_channel}
                LOG.debug(
                    "Explicit refresh-snap channel for %s: %s",
                    app_name,
                    target_channel,
                )

            for unit_name in application.units:
                LOG.debug("Running refresh-snap on %s in %s", unit_name, model)
                if context is not None:
                    self.update_status(context, f"refreshing snap on {unit_name}")
                try:
                    self.jhelper.run_action(
                        unit_name,
                        model,
                        "refresh-snap",
                        timeout=600,
                        **params,
                    )
                except ActionFailedException as e:
                    LOG.warning("refresh-snap failed on %s: %s", unit_name, e)
                    return Result(ResultType.FAILED, str(e))

        return Result(ResultType.COMPLETED)

    def run(self, context: StepContext) -> Result:
        """Run refresh-snap on all snap-based charm applications."""
        result = self._refresh_snap_for_apps(
            SNAP_APPS_MACHINE_MODEL,
            self.deployment.openstack_machines_model,
            context,
        )
        if result.result_type == ResultType.FAILED:
            return result

        if is_maas_deployment(self.deployment):
            result = self._refresh_snap_for_apps(
                SNAP_APPS_INFRA_MODEL,
                self.deployment.infra_model,  # type: ignore[attr-defined]
                context,
            )
            if result.result_type == ResultType.FAILED:
                return result

        return Result(ResultType.COMPLETED)


def _get_shared_non_ha_cinder_volume_backend(
    client: Client,
) -> tuple[str, StorageBackendBase] | None:
    """Return (backend_name, backend_instance) for the shared non-HA backend.

    Non-HA storage backends (added via `sunbeam storage add`) all share a
    single principal application, `cinder-volume-noha`. Its charm config
    (including `snap-channel`) is only ever written by the storage-backend
    Terraform plan, which is otherwise only touched by `sunbeam storage
    add`/`sunbeam storage remove`. If any such backend is deployed, return
    one of them (any instance works, since the principal application and
    its config are shared) so its config can be reapplied from the manifest.
    """
    try:
        backends = client.cluster.get_storage_backends().root
    except (RemoteException, RequestException, ValueError) as e:
        raise SunbeamException(
            "Unable to list storage backends for cinder-volume-noha refresh. "
            "Check clusterd connectivity and retry cluster refresh."
        ) from e

    non_ha_backend = next(
        (b for b in backends if b.principal == PRINCIPAL_NON_HA_APPLICATION),
        None,
    )
    if non_ha_backend is None:
        return None

    manager = StorageBackendManager()
    try:
        backend_instance = manager.get_backend(non_ha_backend.type)
    except ValueError as e:
        raise SunbeamException(
            f"Storage backend type {non_ha_backend.type!r} for "
            f"{non_ha_backend.name!r} is not registered. Cannot reapply "
            "cinder-volume-noha config; restore support for this backend "
            "before retrying cluster refresh."
        ) from e

    return non_ha_backend.name, backend_instance


class LatestInChannelCoordinator(UpgradeCoordinator):
    """Coordinator for refreshing charms in their current channel."""

    def get_plan(self) -> list[BaseStep]:
        """Return the upgrade plan."""
        plan = [
            # Fail fast when the openstack plan would change an INFRA_APP
            # (mysql, mysql-router, vault, traefik): those upgrades belong
            # to the dedicated refresh subcommands.
            TerraformInitStep(self.deployment.get_tfhelper("openstack-plan")),
            ValidateInfraAppsStep(
                self.client,
                self.deployment.get_tfhelper("openstack-plan"),
                self.manifest,
            ),
            LatestInChannel(self.deployment, self.jhelper, self.manifest),
            ReapplyInfraModelConfigStep(self.deployment, self.jhelper, self.manifest),
        ]

        # Reapply manifest-driven config (e.g. snap-channel) to the shared
        # cinder-volume-noha application *before* RefreshSnapStep runs the
        # refresh-snap action against it, so the action picks up any
        # manifest changes rather than stale config.
        non_ha_backend = _get_shared_non_ha_cinder_volume_backend(self.client)
        if non_ha_backend is not None:
            backend_name, backend_instance = non_ha_backend
            backend_instance.register_terraform_plan(self.deployment)
            tfhelper = self.deployment.get_tfhelper(backend_instance.tfplan)
            plan.extend(
                [
                    TerraformInitStep(tfhelper),
                    DeploySpecificCinderVolumeStep(
                        self.deployment,
                        self.client,
                        tfhelper,
                        self.jhelper,
                        self.manifest,
                        backend_name,
                        backend_instance,
                        self.deployment.openstack_machines_model,
                        supports_ha=False,
                    ),
                ]
            )

        plan.append(RefreshSnapStep(self.deployment, self.jhelper, self.manifest))
        plan.extend(
            [
                # Microceph introduces new offer urls for rgw and so microceph
                # plan need to be applied before openstack plan
                TerraformInitStep(self.deployment.get_tfhelper("microceph-plan")),
                DeployMicrocephApplicationStep(
                    self.deployment,
                    self.client,
                    self.deployment.get_tfhelper("microceph-plan"),
                    self.jhelper,
                    self.manifest,
                    self.deployment.openstack_machines_model,
                ),
                TerraformInitStep(self.deployment.get_tfhelper("openstack-plan")),
                ReapplyOpenStackTerraformPlanStep(
                    self.deployment,
                    self.client,
                    self.deployment.get_tfhelper("openstack-plan"),
                    self.jhelper,
                    self.manifest,
                    self.deployment.openstack_machines_model,
                ),
                TerraformInitStep(self.deployment.get_tfhelper("sunbeam-machine-plan")),
                DeploySunbeamMachineApplicationStep(
                    self.deployment,
                    self.client,
                    self.deployment.get_tfhelper("sunbeam-machine-plan"),
                    self.jhelper,
                    self.manifest,
                    self.deployment.openstack_machines_model,
                ),
            ]
        )

        if is_maas_deployment(self.deployment):
            from sunbeam.provider.maas.client import MaasClient  # noqa: PLC0415
            from sunbeam.provider.maas.steps import (  # noqa: PLC0415
                MaasCreateLoadBalancerIPPoolsStep,
                MaasEnsurePinnedEndpointIPPoolsStep,
            )

            maas_client = MaasClient.from_deployment(self.deployment)
            plan.extend(
                [
                    # Introduce / reconcile time synchronization on infra hosts.
                    DeployChronyClientInfraStep(
                        self.jhelper,
                        self.manifest,
                        self.deployment.infra_model,  # type: ignore [attr-defined]
                    ),
                    MaasCreateLoadBalancerIPPoolsStep(
                        self.deployment,  # type: ignore [arg-type]
                        self.client,
                        maas_client,
                    ),
                    MaasEnsurePinnedEndpointIPPoolsStep(
                        self.deployment,  # type: ignore [arg-type]
                        self.client,
                        maas_client,
                        self.jhelper,
                        self.deployment.openstack_machines_model,
                    ),
                    EnsureCiliumDeviceByHostStep(
                        self.deployment,
                        self.client,
                        self.jhelper,
                        self.deployment.openstack_machines_model,
                    ),
                    EnsureL2AdvertisementByHostStep(
                        self.deployment,
                        self.client,
                        self.jhelper,
                        self.deployment.openstack_machines_model,
                        Networks.INTERNAL,
                        self.deployment.internal_ip_pool,  # type: ignore [attr-defined]
                    ),
                    EnsureL2AdvertisementByHostStep(
                        self.deployment,
                        self.client,
                        self.jhelper,
                        self.deployment.openstack_machines_model,
                        Networks.PUBLIC,
                        self.deployment.public_ip_pool,  # type: ignore [attr-defined]
                        remove_legacy=True,
                    ),
                    EnsureL2AdvertisementByHostStep(
                        self.deployment,
                        self.client,
                        self.jhelper,
                        self.deployment.openstack_machines_model,
                        Networks.STORAGE,
                        self.deployment.storage_ip_pool,  # type: ignore [attr-defined]
                        optional_if_pool_missing=True,
                        remove_legacy=True,
                    ),
                    EnsureDefaultL2AdvertisementMutedStep(
                        self.deployment, self.client, self.jhelper
                    ),
                    OpenStackPatchLoadBalancerServicesIPPoolStep(
                        self.client,
                        self.deployment.public_api_label,  # type: ignore [attr-defined]
                    ),
                ]
            )
        else:
            plan.extend(
                [
                    EnsureCiliumDeviceByHostStep(
                        self.deployment,
                        self.client,
                        self.jhelper,
                        self.deployment.openstack_machines_model,
                    ),
                ]
            )

        ovn_manager = self.deployment.get_ovn_manager()
        plan.extend([OpenStackPatchLoadBalancerServicesIPStep(self.client)])

        network_nodes = []
        microovn_roles = ovn_manager.get_roles_for_microovn()
        for role in microovn_roles:
            network_nodes.extend(
                self.client.cluster.list_nodes_by_role(role.name.lower())
            )

        if len(network_nodes):
            role_distributor_tfhelper = self.deployment.get_tfhelper(
                "role-distributor-plan"
            )
            plan.extend(
                [
                    TerraformInitStep(role_distributor_tfhelper),
                    DeployRoleDistributorApplicationStep(
                        self.deployment,
                        self.client,
                        role_distributor_tfhelper,
                        self.jhelper,
                        self.manifest,
                        self.deployment.openstack_machines_model,
                    ),
                ]
            )
            plan.extend(
                [
                    TerraformInitStep(self.deployment.get_tfhelper("microovn-plan")),
                    DeployMicroOVNApplicationStep(
                        self.deployment,
                        self.client,
                        self.deployment.get_tfhelper("microovn-plan"),
                        self.jhelper,
                        self.manifest,
                        self.deployment.openstack_machines_model,
                        ovn_manager,
                    ),
                ]
            )

        plan.extend(
            [
                TerraformInitStep(self.deployment.get_tfhelper("microceph-plan")),
                DeployMicrocephApplicationStep(
                    self.deployment,
                    self.client,
                    self.deployment.get_tfhelper("microceph-plan"),
                    self.jhelper,
                    self.manifest,
                    self.deployment.openstack_machines_model,
                ),
                TerraformInitStep(self.deployment.get_tfhelper("cinder-volume-plan")),
                DeployCinderVolumeApplicationStep(
                    self.deployment,
                    self.client,
                    self.deployment.get_tfhelper("cinder-volume-plan"),
                    self.jhelper,
                    self.manifest,
                    self.deployment.openstack_machines_model,
                ),
                TerraformInitStep(self.deployment.get_tfhelper("hypervisor-plan")),
                ReapplyHypervisorTerraformPlanStep(
                    self.client,
                    self.deployment.get_tfhelper("hypervisor-plan"),
                    self.jhelper,
                    self.manifest,
                    self.deployment.openstack_machines_model,
                ),
                UpgradeFeatures(self.deployment, upgrade_release=False),
            ]
        )

        return plan


class MySQLInChannelUpgradeCoordinator(UpgradeCoordinator):
    """Coordinator for refreshing mysql-k8s charm in its current channel."""

    def __init__(
        self,
        deployment: Deployment,
        client: Client,
        jhelper: JujuHelper,
        manifest: Manifest,
        reset_mysql_upgrade_state: bool,
    ):
        super().__init__(deployment, client, jhelper, manifest)
        self.reset_mysql_upgrade_state = reset_mysql_upgrade_state

    def get_plan(self) -> list[BaseStep]:
        """Return the upgrade plan."""
        try:
            mysql_apps = get_mysql_applications(self.jhelper, OPENSTACK_MODEL)
        except JujuException as exc:
            raise SunbeamException(
                f"Failed to discover MySQL applications in {OPENSTACK_MODEL}: {exc}"
            ) from exc
        # Resume the saved database first unless the user requested a reset.
        if not self.reset_mysql_upgrade_state:
            try:
                persisted = load_upgrade_state(self.client)
            except RemoteException as exc:
                raise SunbeamException(
                    f"Failed to load MySQL upgrade state from clusterd: {exc}"
                ) from exc
            if persisted:
                in_progress = in_progress_mysql_application(persisted)
                if in_progress not in mysql_apps:
                    raise SunbeamException(
                        f"MySQL upgrade state refers to {in_progress}, but that "
                        f"application was not found in {OPENSTACK_MODEL}. "
                        "Check the application and upgrade state before retrying."
                    )
                # Discovery returns a new list, so it is safe to reorder here.
                mysql_apps.remove(in_progress)
                mysql_apps.insert(0, in_progress)

        plan = [
            MySQLRouterCharmRefreshStep(
                self.deployment,
                self.client,
                self.jhelper,
                self.manifest,
            ),
            # Plan steps run in order, one database upgrade at a time.
            *[
                MySQLCharmUpgradeStep(
                    self.deployment,
                    self.client,
                    self.jhelper,
                    self.manifest,
                    # index 0 is the first database, so reset the shared state once.
                    reset_mysql_upgrade_state=(
                        self.reset_mysql_upgrade_state and index == 0
                    ),
                    application=app,
                )
                for index, app in enumerate(mysql_apps)
            ],
            TerraformInitStep(self.deployment.get_tfhelper("openstack-plan")),
            ReapplyMySQLTerraformPlanStep(
                self.deployment,
                self.client,
                self.deployment.get_tfhelper("openstack-plan"),
                self.jhelper,
                self.manifest,
            ),
        ]
        return plan
