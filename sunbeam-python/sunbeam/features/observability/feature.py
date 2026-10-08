# SPDX-FileCopyrightText: 2023 - Canonical Ltd
# SPDX-License-Identifier: Apache-2.0

"""Observability feature.

Feature to deploy and manage observability, powered by COS Lite.
This feature have options to deploy a COS Lite stack internally
or point to an external COS Lite.
"""

import copy
import enum
import json
import logging
import queue
from collections.abc import Collection
from pathlib import Path

import click
from jubilant.statustypes import AppStatus
from packaging.version import Version
from rich.console import Console
from rich.table import Table

from sunbeam.clusterd.client import Client
from sunbeam.clusterd.service import (
    ClusterServiceUnavailableException,
    ConfigItemNotFoundException,
)
from sunbeam.core.checks import (
    Check,
    JujuControllerRegistrationCheck,
    JujuLoginCheck,
    run_preflight_checks,
)
from sunbeam.core.common import (
    BaseStep,
    Result,
    ResultType,
    StepContext,
    convert_proxy_to_model_configs,
    get_step_message,
    read_config,
    run_plan,
    update_config,
    update_status_background,
)
from sunbeam.core.deployment import Deployment
from sunbeam.core.juju import (
    ActionFailedException,
    ApplicationReadiness,
    JujuException,
    JujuHelper,
    JujuStepHelper,
    JujuWaitException,
)
from sunbeam.core.k8s import K8SHelper
from sunbeam.core.manifest import (
    AddManifestStep,
    CharmManifest,
    FeatureConfig,
    Manifest,
    SoftwareConfig,
    TerraformManifest,
    check_storage_modifications_in_manifest,
)
from sunbeam.core.openstack import OPENSTACK_MODEL
from sunbeam.core.steps import (
    PatchLoadBalancerServicesIPPoolStep,
    PatchLoadBalancerServicesIPStep,
)
from sunbeam.core.terraform import (
    TerraformException,
    TerraformHelper,
    TerraformInitStep,
    TerraformStateLockedException,
)
from sunbeam.features.interface.v1.base import (
    BaseFeatureGroup,
    FeatureRequirement,
    is_maas_deployment,
)
from sunbeam.features.interface.v1.openstack import (
    DisableOpenStackApplicationStep,
    EnableOpenStackApplicationStep,
    OpenStackControlPlaneFeature,
    TerraformPlanLocation,
)
from sunbeam.features.loadbalancer.feature import (
    OCTAVIA_AMPHORA_CA_CERT_MESSAGE,
    OCTAVIA_AMPHORA_CONTROLLER_CERT_MESSAGE,
    OCTAVIA_AMPHORA_NETWORK_WAITING_MESSAGE,
    OCTAVIA_AMPHORA_RELATIONS_MISSING_MESSAGE,
)
from sunbeam.features.vault.feature import (
    VAULT_APPLICATION_NAME,
    VAULT_MANUAL_SETUP_STATUS_MESSAGES,
)
from sunbeam.steps import openstack
from sunbeam.steps.juju import (
    JujuGrantModelAccessStep,
    RemoveSaasApplicationsStep,
)
from sunbeam.steps.k8s import CREDENTIAL_SUFFIX
from sunbeam.steps.openstack import ValidateInfraAppsStep
from sunbeam.steps.readiness import WaitForFeatureReadyStep, terraform_readiness
from sunbeam.utils import click_option_show_hints, pass_method_obj
from sunbeam.versions import TRAEFIK_CHANNEL

LOG = logging.getLogger(__name__)
console = Console()

OBSERVABILITY_FEATURE_KEY = "ObservabilityProviderType"
OBSERVABILITY_MODEL = "observability"
OBSERVABILITY_DEPLOY_TIMEOUT = 1800  # 30 minutes
OBSERVABILITY_AGENT_K8S_DEPLOY_TIMEOUT = 1800  # 30 minutes
OBSERVABILITY_READINESS_TIMEOUT = 7200  # 120 minutes, shared across affected models
COS_TFPLAN = "cos-plan"
OBSERVABILITY_AGENT_TFPLAN = "grafana-agent-plan"
OBSERVABILITY_AGENT_INFRA_TFPLAN = "observability-agent-infra-plan"
HARDWARE_OBSERVER_TFPLAN = "hardware-observer-plan"
COS_CONFIG_KEY = "TerraformVarsFeatureObservabilityPlanCos"
OBSERVABILITY_AGENT_CONFIG_KEY = (
    "TerraformVarsFeatureObservabilityPlanObservabilityAgent"
)
OBSERVABILITY_AGENT_INFRA_CONFIG_KEY = (
    "TerraformVarsFeatureObservabilityPlanObservabilityAgentInfra"
)
HARDWARE_OBSERVER_CONFIG_KEY = "TerraformVarsFeatureObservabilityPlanHardwareObserver"

COS_STORAGE_KEY = "ObservabilityStorage"

CHARM_STORAGE_MAP = {
    "prometheus-k8s": "prometheus-storage",
    "loki-k8s": "loki-storage",
    "grafana-k8s": "grafana-storage",
    "alertmanager-k8s": "alertmanager-storage",
}

ALERTMANAGER_CHANNEL = "0.31/stable"
CATALOGUE_CHANNEL = "3.0/stable"
GRAFANA_CHANNEL = "12.4/stable"
LOKI_CHANNEL = "3.7/stable"
PROMETHEUS_CHANNEL = "3.11/stable"
OPENTELEMETRY_COLLECTOR_CHANNEL = "0.130/stable"
OPENTELEMETRY_COLLECTOR_K8S_CHANNEL = "0.130/stable"
OBSERVABILITY_OFFER_INTERFACES = [
    "grafana_dashboard",
    "prometheus_remote_write",
    "loki_push_api",
]
OBSERVABILITY_AGENT_INTEGRATION_APPS = ["openstack-hypervisor", "microceph", "k8s"]
OBSERVABILITY_AGENT_APP = "opentelemetry-collector"
OBSERVABILITY_AGENT_INFRA_APP = "opentelemetry-collector-infra"
MICROOVN_APPS = {"microovn", "microovn-arm64"}
NETWORK_AGENTS_CHARM = "openstack-network-agents"
SUNBEAM_MACHINE_APP = "sunbeam-machine"
SUNBEAM_CLUSTERD_APP = "sunbeam-clusterd"

HARDWARE_OBSERVER_APP = "hardware-observer"
HARDWARE_OBSERVER_CHANNEL = "latest/stable"


def machine_collector_applications(
    jhelper: JujuHelper, model: str, apps: dict[str, AppStatus]
) -> list[str]:
    """Select applications with a machine collector cos-agent relation."""
    network_apps = sorted(
        name for name, app in apps.items() if app.charm_name == NETWORK_AGENTS_CHARM
    )
    log_providers = []
    if network_apps:
        endpoints = jhelper.get_application_endpoints(network_apps, model)
        log_providers = [
            name for name in network_apps if "cos-agent" in endpoints.get(name, set())
        ]

    # Each collector unit must share the MicroOVN principal of its network
    # agents to exchange data over the container-scoped cos-agent relation.
    return [
        *OBSERVABILITY_AGENT_INTEGRATION_APPS,
        *sorted(MICROOVN_APPS & apps.keys()),
        *log_providers,
    ]


def machine_collector_base(
    apps: dict[str, AppStatus], principal_name: str, model: str
) -> str:
    """Choose the charm base of the collector's principal application."""
    principal = apps.get(principal_name)
    if principal is None or principal.base is None:
        raise JujuException(
            f"Cannot determine the machine collector base: Juju did not report "
            f"a charm base for {principal_name!r} in model {model!r}"
        )
    return f"{principal.base.name}@{principal.base.channel}"


def refresh_machine_collector_integrations(
    deployment: Deployment, jhelper: JujuHelper
) -> None:
    """Pick up principals and log providers installed after observability."""
    try:
        client = deployment.get_client()
        config = read_config(client, OBSERVABILITY_AGENT_CONFIG_KEY)
        configured = set(config.get("observability-agent-integration-apps", []))
        if not configured:
            return
        model = deployment.openstack_machines_model
        apps = jhelper.get_model_status(model).apps
        if (collector := apps.get(OBSERVABILITY_AGENT_APP)) is None:
            return
        integrations = machine_collector_applications(jhelper, model, apps)
        related = {
            relation.related_app
            for relation in collector.relations.get("cos-agent", [])
        }
        if set(integrations) == configured and configured <= related:
            return
        tfhelper = deployment.get_tfhelper(OBSERVABILITY_AGENT_TFPLAN)
        tfhelper.init()
        tfhelper.update_tfvars_and_apply_tf(
            client,
            deployment.get_manifest(),
            tfvar_config=OBSERVABILITY_AGENT_CONFIG_KEY,
            override_tfvars={"observability-agent-integration-apps": integrations},
            tf_apply_extra_args=[
                "-target=juju_integration.observability-agent-integrations"
            ],
        )
    except ConfigItemNotFoundException:
        return
    except (JujuException, TerraformException, TerraformStateLockedException) as error:
        LOG.warning("Could not refresh machine collector integrations: %s", error)


class ProviderType(enum.Enum):
    EXTERNAL = 1
    EMBEDDED = 2


def get_cos_storage_from_manifest(
    manifest: Manifest,
) -> dict[str, dict[str, str]]:
    """Get charm storage for COS Lite from manifest file."""
    storage: dict[str, dict[str, str]] = {}
    for charm_name, tfvar_name in CHARM_STORAGE_MAP.items():
        charm = manifest.find_charm(charm_name)
        if charm and charm.model_extra:
            charm_storage = charm.model_extra.get("storage")
            if isinstance(charm_storage, dict) and charm_storage:
                storage[tfvar_name] = charm_storage
    return storage


def get_cos_storage_dict(
    client: Client, manifest: Manifest
) -> dict[str, dict[str, str]]:
    """Returns a dict containing the storage allocation for COS Lite.

    Storage is retrieved for each COS charm.
    Default storage sizes are defined in the Terraform variables.
    """
    try:
        storage_from_db = read_config(client, COS_STORAGE_KEY)
        if not isinstance(storage_from_db, dict):
            LOG.warning(
                "Invalid observability storage config in database: %s.", storage_from_db
            )
            raise ValueError("Invalid observability storage config in database")
    except (ConfigItemNotFoundException, ValueError):
        storage_from_db = {}

    storage_from_manifest = get_cos_storage_from_manifest(manifest)

    storage = copy.deepcopy(storage_from_db)
    for charm_key, charm_storage in storage_from_manifest.items():
        if (
            charm_key in storage
            and isinstance(storage[charm_key], dict)
            and isinstance(charm_storage, dict)
        ):
            storage[charm_key].update(charm_storage)
        else:
            storage[charm_key] = charm_storage

    return storage


def write_cos_storage_dict(client: Client, storage: dict):
    """Write the COS storage dict."""
    update_config(client, COS_STORAGE_KEY, storage)


class DeployObservabilityStackStep(BaseStep, JujuStepHelper):
    """Deploy Observability Stack using Terraform."""

    _CONFIG = COS_CONFIG_KEY

    def __init__(
        self,
        deployment: Deployment,
        feature: "ObservabilityFeature",
        tfhelper: TerraformHelper,
        jhelper: JujuHelper,
    ):
        super().__init__("Deploy Observability Stack", "Deploying Observability Stack")
        self.deployment = deployment
        self.feature = feature
        self.tfhelper = tfhelper
        self.jhelper = jhelper
        self.manifest = self.feature.manifest
        self.model = OBSERVABILITY_MODEL
        self.cloud = K8SHelper.get_cloud(deployment.name)

    def is_skip(self, context: StepContext) -> Result:
        """Determines if the step should be skipped or not.

        :return: ResultType.SKIPPED if the Step should be skipped,
                ResultType.COMPLETED or ResultType.FAILED otherwise
        """
        # Check for storage size modifications in manifest
        client = self.deployment.get_client()
        modified = check_storage_modifications_in_manifest(
            client,
            self.manifest,
            self.tfhelper.tfvar_map,
            self._CONFIG,
            extra_tfvar_config_keys=[self.feature.get_tfvar_config_key()],
        )
        if modified:
            return Result(
                ResultType.FAILED,
                "Storage sizes are immutable and cannot be modified"
                f" in manifest: {', '.join(modified)}",
            )

        return Result(ResultType.COMPLETED)

    def run(self, context: StepContext) -> Result:
        """Execute configuration using terraform."""
        f_manifest = self.manifest.get_feature(self.feature.name.split(".")[-1])
        if f_manifest is not None:
            model_config = f_manifest.software.juju.bootstrap_model_configs.get(
                OBSERVABILITY_MODEL, {}
            )
        else:
            model_config = {}
        proxy_settings = self.deployment.get_proxy_settings()
        model_config.update(convert_proxy_to_model_configs(proxy_settings))
        model_config.update({"workload-storage": K8SHelper.get_default_storageclass()})

        extra_tfvars: dict = {
            "model": self.model,
            "cloud": self.cloud,
            "credential": f"{self.cloud}{CREDENTIAL_SUFFIX}",
            "config": model_config,
        }

        # Get COS storage from database and manifest
        client = self.deployment.get_client()
        cos_storage = get_cos_storage_dict(client, self.manifest)
        write_cos_storage_dict(client, cos_storage)
        extra_tfvars.update(cos_storage)

        try:
            self.update_status(context, "deploying services")
            self.tfhelper.update_tfvars_and_apply_tf(
                self.deployment.get_client(),
                self.manifest,
                tfvar_config=self._CONFIG,
                override_tfvars=extra_tfvars,
                reporter=context.reporter,
            )
        except (TerraformException, TerraformStateLockedException) as e:
            LOG.warning("Error deploying Observability Stack: %r", e)
            return Result(ResultType.FAILED, str(e))

        apps = self.jhelper.get_application_names(self.model)
        LOG.debug("Application monitored for readiness: %s", apps)
        status_queue: queue.Queue[str] = queue.Queue()
        task = update_status_background(self, apps, status_queue, context.status)
        try:
            self.jhelper.wait_until_active(
                self.model,
                apps,
                timeout=OBSERVABILITY_DEPLOY_TIMEOUT,
                queue=status_queue,
                overlay=openstack.build_overlay_dict(apps),
            )
        except (JujuWaitException, TimeoutError) as e:
            LOG.debug("Failed to deploy Observability Stack", exc_info=True)
            return Result(ResultType.FAILED, str(e))
        finally:
            task.stop()

        return Result(ResultType.COMPLETED)


class UpdateObservabilityModelConfigStep(BaseStep, JujuStepHelper):
    """Update Observability Model config  using Terraform."""

    _CONFIG = COS_CONFIG_KEY

    def __init__(
        self,
        deployment: Deployment,
        feature: "ObservabilityFeature",
        tfhelper: TerraformHelper,
    ):
        super().__init__(
            "Update Observability Model Config",
            "Updating Observability proxy related model config",
        )
        self.deployment = deployment
        self.feature = feature
        self.tfhelper = tfhelper
        self.manifest = self.feature.manifest
        self.client = deployment.get_client()
        self.model = OBSERVABILITY_MODEL
        self.cloud = K8SHelper.get_cloud(deployment.name)

    def is_skip(self, context: StepContext) -> Result:
        """Determines if the step should be skipped or not.

        :return: ResultType.SKIPPED if the Step should be skipped,
                ResultType.COMPLETED or ResultType.FAILED otherwise
        """
        modified = check_storage_modifications_in_manifest(
            self.client,
            self.manifest,
            self.tfhelper.tfvar_map,
            self._CONFIG,
        )
        if modified:
            return Result(
                ResultType.FAILED,
                "Storage sizes are immutable and cannot be modified"
                f" in manifest: {', '.join(modified)}",
            )
        return Result(ResultType.COMPLETED)

    def run(self, context: StepContext) -> Result:
        """Execute configuration using terraform."""
        proxy_settings = self.deployment.get_proxy_settings()
        model_config = convert_proxy_to_model_configs(proxy_settings)
        model_config.update({"workload-storage": K8SHelper.get_default_storageclass()})
        extra_tfvars = {
            "model": self.model,
            "cloud": self.cloud,
            "credential": f"{self.cloud}{CREDENTIAL_SUFFIX}",
            "config": model_config,
        }

        try:
            self.tfhelper.update_tfvars_and_apply_tf(
                self.client,
                self.manifest,
                tfvar_config=self._CONFIG,
                override_tfvars=extra_tfvars,
                tf_apply_extra_args=["-target=juju_model.cos"],
                reporter=context.reporter,
            )
        except (TerraformException, TerraformStateLockedException) as e:
            LOG.warning("Error updating Observability Model config: %r", e)
            return Result(ResultType.FAILED, str(e))

        return Result(ResultType.COMPLETED)


class DeployObservabilityAgentStep(BaseStep, JujuStepHelper):
    """Deploy Observability Agent using Terraform."""

    _CONFIG = OBSERVABILITY_AGENT_CONFIG_KEY

    def __init__(
        self,
        deployment: Deployment,
        config: FeatureConfig,
        feature: "ObservabilityFeature",
        tfhelper: TerraformHelper,
        jhelper: JujuHelper,
        accepted_app_status: list[str] = ["active"],
    ):
        super().__init__("Deploy Observability Agent", "Deploy Observability Agent")
        self.deployment = deployment
        self.config = config
        self.feature = feature
        self.tfhelper = tfhelper
        self.jhelper = jhelper
        self.manifest = self.feature.manifest
        self.accepted_app_status = accepted_app_status
        self.client = self.deployment.get_client()
        self.model = self.deployment.openstack_machines_model

    def run(self, context: StepContext) -> Result:
        """Execute configuration using terraform."""
        try:
            apps = self.jhelper.get_model_status(self.model).apps
            charm_base = machine_collector_base(apps, SUNBEAM_MACHINE_APP, self.model)
        except JujuException as e:
            return Result(ResultType.FAILED, str(e))

        extra_tfvars = {
            "principal-application-model-uuid": self.jhelper.get_model_uuid(self.model),
            "observability-agent-integration-apps": machine_collector_applications(
                self.jhelper, self.model, apps
            ),
            "observability-agent-integration-apps-juju-info": [SUNBEAM_MACHINE_APP],
            "opentelemetry-collector-base": charm_base,
            # Workaround for https://github.com/canonical/opentelemetry-collector-k8s-operator/issues/265
            "opentelemetry-collector-config": {"tls_insecure_skip_verify": True},
        }
        # Offer URLs from COS are added from feature
        extra_tfvars.update(
            self.feature.set_tfvars_on_enable(self.deployment, self.config)
        )

        try:
            self.update_status(context, "deploying services")
            self.tfhelper.update_tfvars_and_apply_tf(
                self.client,
                self.manifest,
                tfvar_config=self._CONFIG,
                override_tfvars=extra_tfvars,
                reporter=context.reporter,
            )
        except (TerraformException, TerraformStateLockedException) as e:
            LOG.warning("Error deploying observability agent: %r", e)
            return Result(ResultType.FAILED, str(e))

        app = "opentelemetry-collector"
        LOG.debug("Application monitored for readiness: %s", app)
        try:
            self.jhelper.wait_application_ready(
                app,
                self.model,
                accepted_status=self.accepted_app_status,
                timeout=OBSERVABILITY_DEPLOY_TIMEOUT,
            )
        except (JujuWaitException, TimeoutError) as e:
            LOG.debug("Failed to deploy observability agent", exc_info=True)
            return Result(ResultType.FAILED, str(e))

        return Result(ResultType.COMPLETED)


class DeployHardwareObserverStep(BaseStep, JujuStepHelper):
    """Deploy Hardware Observer using Terraform."""

    _CONFIG = HARDWARE_OBSERVER_CONFIG_KEY

    def __init__(
        self,
        deployment: Deployment,
        config: FeatureConfig,
        feature: "ObservabilityFeature",
        tfhelper: TerraformHelper,
        jhelper: JujuHelper,
        accepted_app_status: list[str] = ["active", "blocked"],
    ):
        super().__init__("Deploy Hardware Observer", "Deploy Hardware Observer")
        self.deployment = deployment
        self.config = config
        self.feature = feature
        self.tfhelper = tfhelper
        self.jhelper = jhelper
        self.manifest = self.feature.manifest
        self.accepted_app_status = accepted_app_status
        self.client = self.deployment.get_client()
        self.model = self.deployment.openstack_machines_model

    def run(self, context: StepContext) -> Result:
        """Deploy hardware-observer and wait for it to settle."""
        try:
            charm_base = self.jhelper.get_deployment_charm_base(
                self.model, HARDWARE_OBSERVER_APP
            )
        except JujuException as e:
            return Result(ResultType.FAILED, str(e))

        extra_tfvars = {
            "principal-application-model-uuid": self.jhelper.get_model_uuid(self.model),
            "principal-applications": [SUNBEAM_MACHINE_APP],
            "observability-agent-app": OBSERVABILITY_AGENT_APP,
            "hardware-observer-base": charm_base,
        }

        try:
            self.update_status(context, "deploying services")
            self.tfhelper.update_tfvars_and_apply_tf(
                self.client,
                self.manifest,
                tfvar_config=self._CONFIG,
                override_tfvars=extra_tfvars,
                reporter=context.reporter,
            )
        except (TerraformException, TerraformStateLockedException) as e:
            LOG.exception("Error deploying hardware observer")
            return Result(ResultType.FAILED, str(e))

        LOG.debug("Application monitored for readiness: %s", HARDWARE_OBSERVER_APP)
        try:
            self.jhelper.wait_application_ready(
                HARDWARE_OBSERVER_APP,
                self.model,
                accepted_status=self.accepted_app_status,
                timeout=OBSERVABILITY_DEPLOY_TIMEOUT,
            )
        except (JujuWaitException, TimeoutError) as e:
            LOG.debug("Failed to deploy hardware observer", exc_info=True)
            return Result(ResultType.FAILED, str(e))

        return Result(ResultType.COMPLETED)


class RemoveHardwareObserverStep(BaseStep, JujuStepHelper):
    """Remove Hardware Observer using Terraform."""

    _CONFIG = HARDWARE_OBSERVER_CONFIG_KEY

    def __init__(
        self,
        deployment: Deployment,
        feature: "ObservabilityFeature",
        tfhelper: TerraformHelper,
        jhelper: JujuHelper,
    ):
        super().__init__("Remove Hardware Observer", "Removing Hardware Observer")
        self.deployment = deployment
        self.feature = feature
        self.tfhelper = tfhelper
        self.jhelper = jhelper
        self.manifest = self.feature.manifest
        self.client = deployment.get_client()
        self.model = deployment.openstack_machines_model

    def run(self, context: StepContext) -> Result:
        """Destroy hardware-observer terraform plan and wait for app to be gone."""
        try:
            self.tfhelper.destroy(reporter=context.reporter)
        except TerraformException as e:
            LOG.exception("Error destroying hardware observer")
            return Result(ResultType.FAILED, str(e))

        try:
            self.jhelper.wait_application_gone(
                [HARDWARE_OBSERVER_APP],
                self.model,
                timeout=OBSERVABILITY_DEPLOY_TIMEOUT,
            )
        except TimeoutError as e:
            LOG.debug("Failed to destroy hardware observer", exc_info=True)
            return Result(ResultType.FAILED, str(e))

        extra_tfvars = {
            "principal-application-model-uuid": self.jhelper.get_model_uuid(self.model),
        }
        update_config(self.client, self._CONFIG, extra_tfvars)

        return Result(ResultType.COMPLETED)


class AttachHardwareObserverResourceStep(BaseStep):
    """Attach a file resource to the hardware-observer application."""

    def __init__(
        self,
        deployment: Deployment,
        jhelper: JujuHelper,
        resource_name: str,
        resource_path: str,
    ):
        super().__init__(
            "Attach Hardware Observer Resource",
            f"Attaching resource {resource_name!r} to {HARDWARE_OBSERVER_APP}",
        )
        self.deployment = deployment
        self.jhelper = jhelper
        self.resource_name = resource_name
        self.resource_path = resource_path
        self.model = deployment.openstack_machines_model

    def run(self, context: StepContext) -> Result:
        """Upload a local file resource to the hardware-observer charm."""
        try:
            self.jhelper.attach_resource(
                HARDWARE_OBSERVER_APP,
                self.model,
                self.resource_name,
                self.resource_path,
            )
        except Exception as e:
            LOG.exception("Error attaching resource to hardware observer")
            return Result(ResultType.FAILED, str(e))

        return Result(ResultType.COMPLETED)


class ListHardwareObserverResourcesStep(BaseStep):
    """List resources defined for the hardware-observer application."""

    def __init__(
        self,
        deployment: Deployment,
        jhelper: JujuHelper,
    ):
        super().__init__(
            "List Hardware Observer Resources",
            f"Listing resources for {HARDWARE_OBSERVER_APP}",
        )
        self.deployment = deployment
        self.jhelper = jhelper
        self.model = deployment.openstack_machines_model

    def run(self, context: StepContext) -> Result:
        """Retrieve resource names from the hardware-observer application."""
        try:
            resources = self.jhelper.get_application_resources(
                HARDWARE_OBSERVER_APP,
                self.model,
            )
        except Exception as e:
            LOG.exception("Error listing resources for hardware observer")
            return Result(ResultType.FAILED, str(e))

        return Result(ResultType.COMPLETED, json.dumps(resources))


class RemoveObservabilityStackStep(BaseStep, JujuStepHelper):
    """Remove Observability Stack using Terraform."""

    def __init__(
        self,
        deployment: Deployment,
        feature: "ObservabilityFeature",
        tfhelper: TerraformHelper,
        jhelper: JujuHelper,
    ):
        super().__init__("Remove Observability Stack", "Removing Observability Stack")
        self.deployment = deployment
        self.feature = feature
        self.tfhelper = tfhelper
        self.manifest = self.feature.manifest
        self.jhelper = jhelper
        self.model = OBSERVABILITY_MODEL
        self.cloud = K8SHelper.get_cloud(deployment.name)

    def run(self, context: StepContext) -> Result:
        """Execute configuration using terraform."""
        try:
            self.tfhelper.destroy(reporter=context.reporter)
        except TerraformException as e:
            LOG.warning("Error destroying Observability Stack: %r", e)
            return Result(ResultType.FAILED, str(e))

        try:
            self.jhelper.wait_model_gone(
                self.model,
                timeout=OBSERVABILITY_DEPLOY_TIMEOUT,
            )
        except TimeoutError as e:
            LOG.debug("Failed to destroy Observability Stack", exc_info=True)
            return Result(ResultType.FAILED, str(e))

        return Result(ResultType.COMPLETED)


class RemoveObservabilityAgentStep(BaseStep, JujuStepHelper):
    """Remove Observability Agent using Terraform."""

    _CONFIG = OBSERVABILITY_AGENT_CONFIG_KEY

    def __init__(
        self,
        deployment: Deployment,
        feature: "ObservabilityFeature",
        tfhelper: TerraformHelper,
        jhelper: JujuHelper,
    ):
        super().__init__("Remove Observability Agent", "Removing Observability Agent")
        self.deployment = deployment
        self.feature = feature
        self.tfhelper = tfhelper
        self.jhelper = jhelper
        self.manifest = self.feature.manifest
        self.client = deployment.get_client()
        self.model = deployment.openstack_machines_model

    def run(self, context: StepContext) -> Result:
        """Execute configuration using terraform."""
        try:
            self.tfhelper.destroy(reporter=context.reporter)
        except TerraformException as e:
            LOG.warning("Error destroying observability agent: %r", e)
            return Result(ResultType.FAILED, str(e))

        apps = ["opentelemetry-collector"]
        try:
            self.jhelper.wait_application_gone(
                apps,
                self.model,
                timeout=OBSERVABILITY_DEPLOY_TIMEOUT,
            )
        except TimeoutError as e:
            LOG.debug("Failed to destroy observability agent", exc_info=True)
            return Result(ResultType.FAILED, str(e))

        extra_tfvars = {
            "principal-application-model-uuid": self.jhelper.get_model_uuid(self.model),
            "observability-agent-integration-apps": [],
        }
        # Offer URLs from COS are added from feature
        extra_tfvars.update(self.feature.set_tfvars_on_disable(self.deployment))
        update_config(self.client, self._CONFIG, extra_tfvars)

        return Result(ResultType.COMPLETED)


class DeployObservabilityAgentInfraStep(BaseStep, JujuStepHelper):
    """Deploy Observability Agent in openstack-infra model (MAAS only)."""

    _CONFIG = OBSERVABILITY_AGENT_INFRA_CONFIG_KEY

    def __init__(
        self,
        deployment: Deployment,
        feature: "ObservabilityFeature",
        tfhelper: TerraformHelper,
        jhelper: JujuHelper,
        accepted_app_status: list[str] = ["active"],
    ):
        super().__init__(
            "Deploy Observability Agent (infra)",
            "Deploy Observability Agent in infra model",
        )
        self.deployment = deployment
        self.feature = feature
        self.tfhelper = tfhelper
        self.jhelper = jhelper
        self.manifest = self.feature.manifest
        self.accepted_app_status = accepted_app_status
        self.client = self.deployment.get_client()
        self.model = self.deployment.infra_model  # type: ignore [attr-defined]

    def run(self, context: StepContext) -> Result:
        """Execute configuration using terraform."""
        try:
            apps = self.jhelper.get_model_status(self.model).apps
            charm_base = machine_collector_base(apps, SUNBEAM_CLUSTERD_APP, self.model)
        except JujuException as e:
            return Result(ResultType.FAILED, str(e))

        extra_tfvars = {
            "principal-application-model-uuid": self.jhelper.get_model_uuid(self.model),
            "observability-agent-integration-apps": [],
            "observability-agent-integration-apps-juju-info": [SUNBEAM_CLUSTERD_APP],
            "opentelemetry-collector-base": charm_base,
        }

        extra_tfvars.update(self.feature.get_cos_offer_urls(self.deployment))

        try:
            self.update_status(context, "deploying services")
            self.tfhelper.update_tfvars_and_apply_tf(
                self.client,
                self.manifest,
                tfvar_config=self._CONFIG,
                override_tfvars=extra_tfvars,
                reporter=context.reporter,
            )
        except (TerraformException, TerraformStateLockedException) as e:
            LOG.warning("Error deploying observability agent in infra model: %r", e)
            return Result(ResultType.FAILED, str(e))

        app = OBSERVABILITY_AGENT_APP
        LOG.debug("Application monitored for readiness: %s", app)
        try:
            self.jhelper.wait_application_ready(
                app,
                self.model,
                accepted_status=self.accepted_app_status,
                timeout=OBSERVABILITY_DEPLOY_TIMEOUT,
            )
        except (JujuWaitException, TimeoutError) as e:
            LOG.debug(
                "Failed to deploy observability agent in infra model", exc_info=True
            )
            return Result(ResultType.FAILED, str(e))

        return Result(ResultType.COMPLETED)


class RemoveObservabilityAgentInfraStep(BaseStep, JujuStepHelper):
    """Remove Observability Agent from openstack-infra model (MAAS only)."""

    _CONFIG = OBSERVABILITY_AGENT_INFRA_CONFIG_KEY

    def __init__(
        self,
        deployment: Deployment,
        feature: "ObservabilityFeature",
        tfhelper: TerraformHelper,
        jhelper: JujuHelper,
    ):
        super().__init__(
            "Remove Observability Agent (infra)",
            "Removing Observability Agent from infra model",
        )
        self.deployment = deployment
        self.feature = feature
        self.tfhelper = tfhelper
        self.jhelper = jhelper
        self.manifest = self.feature.manifest
        self.client = deployment.get_client()
        self.model = deployment.infra_model  # type: ignore [attr-defined]

    def run(self, context: StepContext) -> Result:
        """Execute configuration using terraform."""
        try:
            self.tfhelper.destroy(reporter=context.reporter)
        except TerraformException as e:
            LOG.warning("Error destroying observability agent in infra model: %r", e)
            return Result(ResultType.FAILED, str(e))

        apps = [OBSERVABILITY_AGENT_APP]
        try:
            self.jhelper.wait_application_gone(
                apps,
                self.model,
                timeout=OBSERVABILITY_DEPLOY_TIMEOUT,
            )
        except TimeoutError as e:
            LOG.debug(
                "Failed to destroy observability agent in infra model", exc_info=True
            )
            return Result(ResultType.FAILED, str(e))

        extra_tfvars = {
            "principal-application-model-uuid": self.jhelper.get_model_uuid(self.model),
            "observability-agent-integration-apps": [],
        }
        # Offer URLs from COS are added from feature
        extra_tfvars.update(self.feature.set_tfvars_on_disable(self.deployment))
        update_config(self.client, self._CONFIG, extra_tfvars)

        return Result(ResultType.COMPLETED)


class PatchCosLoadBalancerIPStep(PatchLoadBalancerServicesIPStep):
    def services(self) -> list[str]:
        """List of services to patch."""
        return ["traefik"]

    def model(self) -> str:
        """Name of the model to use."""
        return OBSERVABILITY_MODEL


class PatchCosLoadBalancerIPPoolStep(PatchLoadBalancerServicesIPPoolStep):
    def services(self) -> list[str]:
        """List of services to patch."""
        return ["traefik"]

    def model(self) -> str:
        """Name of the model to use."""
        return OBSERVABILITY_MODEL


class IntegrateRemoteCosOffersStep(BaseStep, JujuStepHelper):
    """Integrate COS Offers across Juju controllers.

    This is a workaround for https://github.com/juju/terraform-provider-juju/issues/119
    """

    def __init__(
        self,
        deployment: Deployment,
        feature: "ObservabilityFeature",
        jhelper: JujuHelper,
    ):
        super().__init__(
            "Integrate external Observability offers",
            "Integrating external Observability offers",
        )
        self.deployment = deployment
        self.feature = feature
        self.jhelper = jhelper
        self.model = OPENSTACK_MODEL
        self.relations = [
            (
                "grafana-dashboards-provider",
                self.feature.grafana_offer_url,
            ),
            (
                "send-remote-write",
                self.feature.prometheus_offer_url,
            ),
            ("send-loki-logs", self.feature.loki_offer_url),
        ]

    def run(self, context: StepContext) -> Result:
        """Execute integrations using external offers."""
        targets = [
            (OPENSTACK_MODEL, OBSERVABILITY_AGENT_APP),
            (OPENSTACK_MODEL, OBSERVABILITY_AGENT_INFRA_APP),
            (self.deployment.openstack_machines_model, OBSERVABILITY_AGENT_APP),
        ]
        if is_maas_deployment(self.deployment):
            targets.append(
                (self.deployment.infra_model, OBSERVABILITY_AGENT_APP)  # type: ignore [attr-defined]
            )

        for model, app in targets:
            model_with_owner = self.get_model_name_with_owner(model)
            for relation_pair in self.relations:
                if relation_pair[0] and relation_pair[1]:
                    self.integrate(
                        model_with_owner,
                        f"{app}:{relation_pair[0]}",
                        relation_pair[1],
                    )

        for model, app in targets:
            LOG.debug("Application monitored for readiness: %s", app)
            try:
                self.jhelper.wait_application_ready(
                    app,
                    model,
                    timeout=OBSERVABILITY_DEPLOY_TIMEOUT,
                )
            except (JujuWaitException, TimeoutError) as e:
                LOG.debug("Failed to deploy observability agent", exc_info=True)
                return Result(ResultType.FAILED, str(e))

        return Result(ResultType.COMPLETED)


class RemoveRemoteCosOffersStep(BaseStep, JujuStepHelper):
    """Remove COS Offers across Juju controllers.

    This is a workaround for https://github.com/juju/terraform-provider-juju/issues/119
    """

    def __init__(
        self,
        deployment: Deployment,
        feature: "ObservabilityFeature",
        jhelper: JujuHelper,
    ):
        super().__init__(
            "Remove external Observability offers",
            "Removing external Observability offers",
        )
        self.deployment = deployment
        self.feature = feature
        self.jhelper = jhelper
        self.endpoints = [
            "grafana-dashboards-provider",
            "send-remote-write",
            "send-loki-logs",
        ]

    def _get_relations(self, model: str, endpoints: list[str]) -> list[tuple[str, str]]:
        """Return model relations for the provided endpoints."""
        relations = []
        model_status = self.jhelper.get_model_status(model)
        for endpoint in endpoints:
            app, relation = endpoint.split(":")
            if app not in model_status.apps:
                continue
            app_status = model_status.apps[app]
            for related in app_status.relations.get(relation, []):
                relations.append((endpoint, related.related_app))

        return relations

    def run(self, context: StepContext) -> Result:
        """Remove integrations using external offers."""
        models = [
            (OPENSTACK_MODEL, [OBSERVABILITY_AGENT_APP, OBSERVABILITY_AGENT_INFRA_APP]),
            (self.deployment.openstack_machines_model, [OBSERVABILITY_AGENT_APP]),
        ]
        if is_maas_deployment(self.deployment):
            models.append((self.deployment.infra_model, [OBSERVABILITY_AGENT_APP]))  # type: ignore [attr-defined]

        for model, apps in models:
            model_with_owner = self.get_model_name_with_owner(model)
            endpoints = [
                f"{app}:{endpoint}" for app in apps for endpoint in self.endpoints
            ]
            relations = self._get_relations(model, endpoints)
            LOG.debug("List of relations to remove in model %s: %s", model, relations)
            for relation_pair in relations:
                self.remove_relation(
                    model_with_owner,
                    relation_pair[0],
                    relation_pair[1],
                )

        for model, apps in models:
            for app in apps:
                LOG.debug("Application monitored for readiness: %s", app)
                try:
                    self.jhelper.wait_application_ready(
                        app,
                        model,
                        accepted_status=["blocked"],
                        timeout=OBSERVABILITY_DEPLOY_TIMEOUT,
                    )
                except (JujuWaitException, TimeoutError) as e:
                    LOG.debug("Failed to deploy observability agent", exc_info=True)
                    return Result(ResultType.FAILED, str(e))

        return Result(ResultType.COMPLETED)


class ObservabilityFeatureGroup(BaseFeatureGroup):
    name = "observability"

    @click.group()
    @pass_method_obj
    def enable_group(self, deployment: Deployment) -> None:
        """Enable Observability service."""

    @click.group()
    @pass_method_obj
    def disable_group(self, deployment: Deployment) -> None:
        """Disable Observability service."""


class ObservabilityFeature(OpenStackControlPlaneFeature):
    version = Version("0.0.1")
    requires = {FeatureRequirement("telemetry")}

    # name = "observability"
    group = ObservabilityFeatureGroup
    tf_plan_location = TerraformPlanLocation.SUNBEAM_TERRAFORM_REPO

    def __init__(self) -> None:
        super().__init__()
        self.tfplan_cos = COS_TFPLAN
        self.tfplan_cos_dir = "deploy-cos"
        self.tfplan_observability_agent = OBSERVABILITY_AGENT_TFPLAN
        self.tfplan_observability_agent_dir = "deploy-grafana-agent"
        self.tfplan_observability_agent_k8s_dir = "deploy-grafana-agent-k8s"
        self.tfplan_observability_agent_infra = OBSERVABILITY_AGENT_INFRA_TFPLAN
        self.tfplan_observability_agent_infra_dir = "deploy-grafana-agent"
        self.tfplan_hardware_observer = HARDWARE_OBSERVER_TFPLAN
        self.tfplan_hardware_observer_dir = "deploy-hardware-observer"

        self.prometheus_offer_url = ""
        self.grafana_offer_url = ""
        self.loki_offer_url = ""

    @property
    def manifest(self) -> Manifest:
        """Return the manifest."""
        if self._manifest:
            return self._manifest

        manifest = click.get_current_context().obj.get_manifest(self.user_manifest)
        self._manifest = manifest

        return manifest

    def default_software_overrides(self) -> SoftwareConfig:
        """Feature software configuration."""
        return SoftwareConfig(
            charms={
                "cos-traefik-k8s": CharmManifest(channel=TRAEFIK_CHANNEL),
                "alertmanager-k8s": CharmManifest(channel=ALERTMANAGER_CHANNEL),
                "grafana-k8s": CharmManifest(channel=GRAFANA_CHANNEL),
                "catalogue-k8s": CharmManifest(channel=CATALOGUE_CHANNEL),
                "prometheus-k8s": CharmManifest(channel=PROMETHEUS_CHANNEL),
                "loki-k8s": CharmManifest(channel=LOKI_CHANNEL),
                "opentelemetry-collector": CharmManifest(
                    channel=OPENTELEMETRY_COLLECTOR_CHANNEL
                ),
                "opentelemetry-collector-k8s": CharmManifest.model_validate(
                    {
                        "channel": OPENTELEMETRY_COLLECTOR_K8S_CHANNEL,
                        "base": "ubuntu@26.04",
                    }
                ),
                "hardware-observer": CharmManifest(channel=HARDWARE_OBSERVER_CHANNEL),
            },
            terraform={
                self.tfplan_cos: TerraformManifest(
                    source=Path(__file__).parent / "etc" / self.tfplan_cos_dir
                ),
                self.tfplan_observability_agent: TerraformManifest(
                    source=Path(__file__).parent
                    / "etc"
                    / self.tfplan_observability_agent_dir
                ),
                self.tfplan_observability_agent_infra: TerraformManifest(
                    source=Path(__file__).parent
                    / "etc"
                    / self.tfplan_observability_agent_infra_dir
                ),
                self.tfplan_hardware_observer: TerraformManifest(
                    source=Path(__file__).parent
                    / "etc"
                    / self.tfplan_hardware_observer_dir
                ),
            },
        )

    def manifest_attributes_tfvar_map(self) -> dict:
        """Manifest attributes terraformvars map."""
        return {
            self.tfplan_cos: {
                "charms": {
                    "cos-traefik-k8s": {
                        "channel": "traefik-channel",
                        "revision": "traefik-revision",
                        "config": "traefik-config",
                    },
                    "alertmanager-k8s": {
                        "channel": "alertmanager-channel",
                        "revision": "alertmanager-revision",
                        "config": "alertmanager-config",
                        "storage": "alertmanager-storage",
                    },
                    "grafana-k8s": {
                        "channel": "grafana-channel",
                        "revision": "grafana-revision",
                        "config": "grafana-config",
                        "storage": "grafana-storage",
                    },
                    "catalogue-k8s": {
                        "channel": "catalogue-channel",
                        "revision": "catalogue-revision",
                        "config": "catalogue-config",
                    },
                    "prometheus-k8s": {
                        "channel": "prometheus-channel",
                        "revision": "prometheus-revision",
                        "config": "prometheus-config",
                        "storage": "prometheus-storage",
                    },
                    "loki-k8s": {
                        "channel": "loki-channel",
                        "revision": "loki-revision",
                        "config": "loki-config",
                        "storage": "loki-storage",
                    },
                }
            },
            self.tfplan_observability_agent: {
                "charms": {
                    "opentelemetry-collector": {
                        "channel": "opentelemetry-collector-channel",
                        "revision": "opentelemetry-collector-revision",
                        "config": "opentelemetry-collector-config",
                    },
                }
            },
            self.tfplan_observability_agent_infra: {
                "charms": {
                    "opentelemetry-collector": {
                        "channel": "opentelemetry-collector-channel",
                        "revision": "opentelemetry-collector-revision",
                        "config": "opentelemetry-collector-config",
                    },
                }
            },
            self.tfplan_hardware_observer: {
                "charms": {
                    "hardware-observer": {
                        "channel": "hardware-observer-channel",
                        "revision": "hardware-observer-revision",
                        "config": "hardware-observer-config",
                    },
                }
            },
            self.tfplan: {
                "charms": {
                    "opentelemetry-collector-k8s": {
                        "channel": "opentelemetry-collector-channel",
                        "base": "opentelemetry-collector-base",
                        "revision": "opentelemetry-collector-revision",
                        "config": "opentelemetry-collector-config",
                        "storage": "opentelemetry-collector-storage",
                        "storage-map": "opentelemetry-collector-storage-map",
                    }
                }
            },
        }

    def set_application_names(self, deployment: Deployment) -> list:
        """Application names handled by the main terraform plan."""
        # main plan only handles opentelemetry-collector-k8s,
        # named opentelemetry-collector
        return ["opentelemetry-collector"]

    def _readiness_requirements(
        self, deployment: Deployment, jhelper: JujuHelper
    ) -> dict[str, dict[str, ApplicationReadiness]]:
        """Freeze intended integrations and per-principal subordinate coverage."""
        collectors = [OBSERVABILITY_AGENT_APP, OBSERVABILITY_AGENT_INFRA_APP]
        result = {
            OPENSTACK_MODEL: terraform_readiness(
                deployment.get_tfhelper(self.tfplan),
                collectors,
                integration_apps=collectors,
            )
        }
        control_plane = result[OPENSTACK_MODEL]
        if VAULT_APPLICATION_NAME in control_plane:
            vault = control_plane[VAULT_APPLICATION_NAME]
            vault.status = ["active", "blocked"]
            vault.workload_status_message = VAULT_MANUAL_SETUP_STATUS_MESSAGES
        if "octavia" in control_plane:
            octavia = control_plane["octavia"]
            octavia.status = ["active", "waiting", "blocked"]
            octavia.workload_status_message = [
                OCTAVIA_AMPHORA_NETWORK_WAITING_MESSAGE,
                OCTAVIA_AMPHORA_RELATIONS_MISSING_MESSAGE,
                OCTAVIA_AMPHORA_CA_CERT_MESSAGE,
                OCTAVIA_AMPHORA_CONTROLLER_CERT_MESSAGE,
            ]
        machines = self._machine_readiness_requirements(deployment)
        result[deployment.openstack_machines_model] = machines
        if self.get_provider_type() == ProviderType.EMBEDDED:
            result[OBSERVABILITY_MODEL] = terraform_readiness(
                deployment.get_tfhelper(self.tfplan_cos)
            )
        if is_maas_deployment(deployment):
            infra_model = deployment.infra_model  # type: ignore [attr-defined]
            infra = terraform_readiness(
                deployment.get_tfhelper(self.tfplan_observability_agent_infra),
                [OBSERVABILITY_AGENT_APP],
                integration_apps=[OBSERVABILITY_AGENT_APP],
            )
            placements = list(jhelper.get_machines(infra_model))
            infra.setdefault(
                SUNBEAM_CLUSTERD_APP, ApplicationReadiness()
            ).machines = placements
            infra[OBSERVABILITY_AGENT_APP].units = None
            infra[OBSERVABILITY_AGENT_APP].principals = {
                SUNBEAM_CLUSTERD_APP: placements
            }
            result[infra_model] = infra
        if self.get_provider_type() == ProviderType.EXTERNAL:
            offers = {
                "grafana-dashboards-provider": self.grafana_offer_url,
                "send-remote-write": self.prometheus_offer_url,
                "send-loki-logs": self.loki_offer_url,
            }
            for apps in result.values():
                for app in collectors:
                    if app in apps:
                        for endpoint, offer in offers.items():
                            if offer:
                                apps[app].relations.setdefault(endpoint, set()).add(
                                    offer.rsplit(".", 1)[-1]
                                )
        return result

    def _machine_readiness_requirements(
        self, deployment: Deployment
    ) -> dict[str, ApplicationReadiness]:
        """Require collector coverage on every intended principal placement."""
        machines = terraform_readiness(
            deployment.get_tfhelper(self.tfplan_observability_agent),
            [OBSERVABILITY_AGENT_APP],
            integration_apps=[OBSERVABILITY_AGENT_APP],
        )
        hardware = terraform_readiness(
            deployment.get_tfhelper(self.tfplan_hardware_observer),
            [HARDWARE_OBSERVER_APP],
            integration_apps=[HARDWARE_OBSERVER_APP],
        )
        for app, requirement in hardware.items():
            if app not in machines:
                machines[app] = requirement
            else:
                for endpoint, peers in requirement.relations.items():
                    machines[app].relations.setdefault(endpoint, set()).update(peers)
        machines.setdefault(SUNBEAM_MACHINE_APP, ApplicationReadiness())
        machines[OBSERVABILITY_AGENT_APP].relations.setdefault("juju-info", set()).add(
            SUNBEAM_MACHINE_APP
        )
        machines[HARDWARE_OBSERVER_APP].relations.setdefault("general-info", set()).add(
            SUNBEAM_MACHINE_APP
        )
        machines[HARDWARE_OBSERVER_APP].relations.setdefault("cos-agent", set()).add(
            OBSERVABILITY_AGENT_APP
        )
        client = deployment.get_client()
        role_map = {
            SUNBEAM_MACHINE_APP: ["control", "compute", "storage", "region_controller"],
            "k8s": ["control", "region_controller"],
            "microceph": ["storage"],
            "openstack-hypervisor": ["compute"],
        }
        principals: dict[str, Collection[str]] = {}
        for app, roles in role_map.items():
            if app not in machines:
                continue
            placements = {
                str(node["machineid"])
                for role in roles
                for node in client.cluster.list_nodes_by_role(role)
                if node.get("machineid", -1) != -1
            }
            machines[app].machines = placements
            if not placements:
                machines[app].status = ["active", "unknown"]
            principals[app] = placements
        if MICROOVN_APP in machines:
            microovn = terraform_readiness(
                deployment.get_tfhelper("microovn-plan"), [MICROOVN_APP]
            )[MICROOVN_APP]
            machines[MICROOVN_APP].machines = microovn.machines
            machines[MICROOVN_APP].status = ["active", "unknown"]
            if microovn.machines is None:
                raise ValueError("MicroOVN placement missing from Terraform state")
            principals[MICROOVN_APP] = microovn.machines
        if "openstack-hypervisor" in machines:
            machines["openstack-hypervisor"].status = ["active", "unknown"]
            if not client.cluster.list_nodes_by_role("storage"):
                machines["openstack-hypervisor"].status = [
                    "active",
                    "unknown",
                    "waiting",
                ]
        machines[OBSERVABILITY_AGENT_APP].units = None
        machines[OBSERVABILITY_AGENT_APP].principals = principals
        machines[HARDWARE_OBSERVER_APP].units = None
        machines[HARDWARE_OBSERVER_APP].status = ["active", "blocked"]
        machines[HARDWARE_OBSERVER_APP].principals = {
            SUNBEAM_MACHINE_APP: principals[SUNBEAM_MACHINE_APP]
        }
        return machines

    def set_application_timeout_on_enable(self, deployment: Deployment) -> int:
        """Set application timeout on enable."""
        # Opentelemetry collector k8s is slow depending on scale of
        # deployment and number of application deployed on the control plane.
        n_control = len(deployment.get_client().cluster.list_nodes_by_role("control"))
        return OBSERVABILITY_AGENT_K8S_DEPLOY_TIMEOUT * n_control

    def get_cos_offer_urls(self, deployment: Deployment) -> dict:
        """Get COS offer URLs."""
        raise NotImplementedError

    def set_tfvars_on_enable(
        self, deployment: Deployment, config: FeatureConfig
    ) -> dict:
        """Set terraform variables to enable the application."""
        tfvars = {
            "enable-observability": True,
            # Workaround for https://github.com/canonical/opentelemetry-collector-k8s-operator/issues/265
            "opentelemetry-collector-config": {"tls_insecure_skip_verify": True},
        }
        tfvars.update(self.get_cos_offer_urls(deployment))
        return tfvars

    def set_tfvars_on_disable(self, deployment: Deployment) -> dict:
        """Set terraform variables to disable the application."""
        return {
            "enable-observability": False,
            "grafana-dashboard-offer-url": None,
            "logging-offer-url": None,
            "receive-remote-write-offer-url": None,
        }

    def set_tfvars_on_resize(
        self, deployment: Deployment, config: FeatureConfig
    ) -> dict:
        """Set terraform variables to resize the application."""
        return {}

    def get_provider_type(self) -> ProviderType:
        """Return provide type external or embedded."""
        raise NotImplementedError

    def get_provider_type_from_cluster(self, deployment: Deployment) -> str | None:
        """Return provider type from database.

        Return None if provider type is not set in database.
        """
        try:
            config = read_config(deployment.get_client(), OBSERVABILITY_FEATURE_KEY)
        except ConfigItemNotFoundException:
            config = {}

        return config.get("provider")

    def pre_checks(self, deployment: Deployment) -> None:
        """Perform preflight checks before enabling the feature.

        Also copies terraform plans to required locations.
        """
        super().pre_checks(deployment)
        provider = self.get_provider_type_from_cluster(deployment)
        if provider and provider != self.get_provider_type().name:
            raise Exception(f"Observability provider already set to {provider!r}")

    def post_enable(
        self, deployment: Deployment, config: FeatureConfig, show_hints: bool
    ) -> None:
        """Handler to perform tasks after the feature is enabled."""
        super().post_enable(deployment, config, show_hints)
        provider = {
            "provider": self.get_provider_type().name,
        }
        update_config(deployment.get_client(), OBSERVABILITY_FEATURE_KEY, provider)

        # Grant all existing Juju users access to the observability model
        client = deployment.get_client()
        jhelper = JujuHelper(deployment.juju_controller)

        for user in client.cluster.list_juju_users():
            user_name = user["username"]
            try:
                plan = [
                    JujuGrantModelAccessStep(jhelper, user_name, OBSERVABILITY_MODEL)
                ]
                run_plan(plan, console, show_hints)
            except Exception as e:
                LOG.warning(
                    "Failed to grant %s access to observability model: %s", user_name, e
                )

    def pre_disable(self, deployment: Deployment, show_hints: bool) -> None:
        """Handler to perform tasks before disabling the feature."""
        super().pre_disable(deployment, show_hints)
        try:
            config = read_config(deployment.get_client(), OBSERVABILITY_FEATURE_KEY)
        except ConfigItemNotFoundException:
            config = {}

        provider = config.get("provider")
        if provider and provider != self.get_provider_type().name:
            raise Exception(f"Observability provider set to {provider!r}")

    def post_disable(self, deployment: Deployment, show_hints: bool) -> None:
        """Handler to perform tasks after the feature is disabled."""
        super().post_disable(deployment, show_hints)

        config: dict = {}
        update_config(deployment.get_client(), OBSERVABILITY_FEATURE_KEY, config)

    # @click.group(invoke_without_command=True)
    # @pass_method_obj
    # def enable_cmd(self, deployment: Deployment) -> None:
    #     """Enable Observability service."""
    #     ctx = click.get_current_context()
    #     if ctx.invoked_subcommand is None:
    #         click.echo(
    #             "WARNING: This command is deprecated. "
    #             "Use `sunbeam enable observability embedded` instead."
    #         )
    #         self.enable_feature(deployment, FeatureConfig())

    # @click.group(invoke_without_command=True)
    # @pass_method_obj
    # def disable_cmd(self, deployment: Deployment) -> None:
    #     """Disable Observability service."""
    #     ctx = click.get_current_context()
    #     if ctx.invoked_subcommand is None:
    #         click.echo(
    #             "WARNING: This command is deprecated. "
    #             "Use `sunbeam disable observability embedded` instead."
    #         )
    #         self.disable_feature(deployment, FeatureConfig())

    @click.command()
    @click.argument("resource-name", type=str)
    @click.argument("resource-path", type=click.Path(exists=True, dir_okay=False))
    @pass_method_obj
    def attach_resource(
        self, deployment: Deployment, resource_name: str, resource_path: str
    ) -> None:
        """Attach a file resource to the hardware-observer charm.

        RESOURCE_NAME is the name of the resource.

        RESOURCE_PATH is the local path to the resource file to attach.

        Use the `sunbeam observability hardware-monitoring-utility list` command to see
        the available resource names.
        """
        jhelper = JujuHelper(deployment.juju_controller)

        list_plan = [ListHardwareObserverResourcesStep(deployment, jhelper)]
        list_results = run_plan(list_plan, console)
        raw = get_step_message(list_results, ListHardwareObserverResourcesStep)
        if raw is None:
            raise click.ClickException("Failed to retrieve resource list.")
        valid_names = [r["name"] for r in json.loads(raw)]
        if resource_name not in valid_names:
            raise click.ClickException(
                f"Unknown resource {resource_name!r}. "
                "Use the `sunbeam observability hardware-monitoring-utility list` "
                "command to see valid names."
            )

        plan = [
            AttachHardwareObserverResourceStep(
                deployment, jhelper, resource_name, resource_path
            )
        ]
        run_plan(plan, console)
        click.echo(f"Resource {resource_name!r} attached to {HARDWARE_OBSERVER_APP}.")

    @click.command()
    @pass_method_obj
    def list_resources(self, deployment: Deployment) -> None:
        """List available resource names for the hardware-observer charm."""
        jhelper = JujuHelper(deployment.juju_controller)
        plan = [ListHardwareObserverResourcesStep(deployment, jhelper)]
        plan_results = run_plan(plan, console)
        result = get_step_message(plan_results, ListHardwareObserverResourcesStep)
        if result is None:
            raise click.ClickException("Failed to retrieve resource list.")
        resources = json.loads(result)
        table = Table(title=f"{HARDWARE_OBSERVER_APP} resources")
        table.add_column("Name")
        table.add_column("Type")
        table.add_column("Description")
        for r in resources:
            table.add_row(
                r.get("name", ""),
                r.get("type", ""),
                r.get("description", ""),
            )
        console.print(table)

    @click.group()
    def hardware_monitoring_utility(self):
        """Manage hardware monitoring utility resources."""

    @click.group()
    def observability_group(self):
        """Manage Observability."""

    def upgrade_hook(
        self,
        deployment: Deployment,
        upgrade_release: bool = False,
        show_hints: bool = False,
    ):
        """Run upgrade.

        :param upgrade_release: Whether to upgrade release
        """
        # Supports --upgrade-release, so no condition required
        # based on upgrade_release flag
        self.run_enable_plans(deployment, FeatureConfig(), show_hints)


class EmbeddedObservabilityFeature(ObservabilityFeature):
    name = "observability.embedded"

    def update_proxy_model_configs(
        self, deployment: Deployment, show_hints: bool
    ) -> None:
        """Update proxy model configs."""
        try:
            if not self.is_enabled(deployment.get_client()):
                LOG.debug("Observability feature is not enabled, nothing to do")
                return
        except ClusterServiceUnavailableException:
            LOG.debug(
                "Failed to query for feature status, is cloud bootstrapped ?",
                exc_info=True,
            )
            return

        plan = [
            TerraformInitStep(deployment.get_tfhelper(self.tfplan_cos)),
            UpdateObservabilityModelConfigStep(
                deployment, self, deployment.get_tfhelper(self.tfplan_cos)
            ),
        ]
        run_plan(plan, console, show_hints)

    def run_enable_plans(
        self, deployment: Deployment, config: FeatureConfig, show_hints: bool
    ):
        """Run the enablement plans for embedded."""
        jhelper = JujuHelper(deployment.juju_controller)

        tfhelper = deployment.get_tfhelper(self.tfplan)
        tfhelper_cos = deployment.get_tfhelper(self.tfplan_cos)
        tfhelper_observability_agent = deployment.get_tfhelper(
            self.tfplan_observability_agent
        )
        tfhelper_hardware_observer = deployment.get_tfhelper(
            self.tfplan_hardware_observer
        )

        client = deployment.get_client()

        # This feature reapplys the openstack plan: make sure that apply
        # would not change an INFRA_APP (mysql, vault, traefik), and only
        # then store the user manifest in the database.
        run_plan(
            [
                TerraformInitStep(tfhelper),
                ValidateInfraAppsStep(
                    client,
                    tfhelper,
                    self.manifest,
                    skip_charms=self._own_infra_charms,
                ),
            ],
            console,
            show_hints,
        )

        plan = []
        if self.user_manifest:
            plan.append(AddManifestStep(deployment, self.user_manifest))

        cos_plan = [
            TerraformInitStep(tfhelper_cos),
            DeployObservabilityStackStep(deployment, self, tfhelper_cos, jhelper),
        ]
        if is_maas_deployment(deployment):
            cos_plan.append(
                PatchCosLoadBalancerIPPoolStep(client, deployment.public_api_label)  # type: ignore [attr-defined]
            )
        cos_plan.append(PatchCosLoadBalancerIPStep(client))

        observability_agent_k8s_plan = [
            TerraformInitStep(tfhelper),
            EnableOpenStackApplicationStep(
                deployment,
                config,
                tfhelper,
                jhelper,
                self,
                app_desired_status=["active"],
                agent_desired_status=["idle"],
            ),
        ]

        observability_agent_plan = [
            TerraformInitStep(tfhelper_observability_agent),
            DeployObservabilityAgentStep(
                deployment, config, self, tfhelper_observability_agent, jhelper
            ),
        ]

        hardware_observer_plan = [
            TerraformInitStep(tfhelper_hardware_observer),
            DeployHardwareObserverStep(
                deployment, config, self, tfhelper_hardware_observer, jhelper
            ),
        ]

        run_plan(plan, console, show_hints)
        run_plan(cos_plan, console, show_hints)
        run_plan(observability_agent_k8s_plan, console, show_hints)
        run_plan(observability_agent_plan, console, show_hints)
        run_plan(hardware_observer_plan, console, show_hints)

        if is_maas_deployment(deployment):
            tfhelper_observability_agent_infra = deployment.get_tfhelper(
                self.tfplan_observability_agent_infra
            )
            infra_agent_plan = [
                TerraformInitStep(tfhelper_observability_agent_infra),
                DeployObservabilityAgentInfraStep(
                    deployment,
                    self,
                    tfhelper_observability_agent_infra,
                    jhelper,
                ),
            ]
            run_plan(infra_agent_plan, console, show_hints)

        run_plan(
            [
                TerraformInitStep(deployment.get_tfhelper("microovn-plan")),
                WaitForFeatureReadyStep(
                    jhelper,
                    lambda: self._readiness_requirements(deployment, jhelper),
                    OBSERVABILITY_READINESS_TIMEOUT,
                ),
            ],
            console,
            show_hints,
        )
        click.echo("Observability enabled.")

    def run_disable_plans(self, deployment: Deployment, show_hints: bool):
        """Run the disablement plans for embedded."""
        jhelper = JujuHelper(deployment.juju_controller)
        tfhelper = deployment.get_tfhelper(self.tfplan)
        tfhelper_cos = deployment.get_tfhelper(self.tfplan_cos)
        tfhelper_observability_agent = deployment.get_tfhelper(
            self.tfplan_observability_agent
        )
        tfhelper_hardware_observer = deployment.get_tfhelper(
            self.tfplan_hardware_observer
        )

        observability_agent_k8s_plan = [
            TerraformInitStep(tfhelper),
            DisableOpenStackApplicationStep(deployment, tfhelper, jhelper, self),
            RemoveSaasApplicationsStep(
                jhelper, OPENSTACK_MODEL, offering_model=OBSERVABILITY_MODEL
            ),
        ]

        hardware_observer_plan = [
            TerraformInitStep(tfhelper_hardware_observer),
            RemoveHardwareObserverStep(
                deployment, self, tfhelper_hardware_observer, jhelper
            ),
        ]

        observability_agent_plan = [
            TerraformInitStep(tfhelper_observability_agent),
            RemoveObservabilityAgentStep(
                deployment, self, tfhelper_observability_agent, jhelper
            ),
            RemoveSaasApplicationsStep(
                jhelper,
                deployment.openstack_machines_model,
                offering_model=OBSERVABILITY_MODEL,
            ),
        ]

        cos_plan = [
            TerraformInitStep(tfhelper_cos),
            RemoveObservabilityStackStep(deployment, self, tfhelper_cos, jhelper),
        ]

        run_plan(observability_agent_k8s_plan, console, show_hints)
        run_plan(hardware_observer_plan, console, show_hints)

        if is_maas_deployment(deployment):
            tfhelper_observability_agent_infra = deployment.get_tfhelper(
                self.tfplan_observability_agent_infra
            )
            infra_agent_remove_plan = [
                TerraformInitStep(tfhelper_observability_agent_infra),
                RemoveObservabilityAgentInfraStep(
                    deployment, self, tfhelper_observability_agent_infra, jhelper
                ),
                RemoveSaasApplicationsStep(
                    jhelper,
                    deployment.infra_model,  # type: ignore [attr-defined]
                    offering_model=OBSERVABILITY_MODEL,
                ),
            ]
            run_plan(infra_agent_remove_plan, console, show_hints)

        run_plan(observability_agent_plan, console, show_hints)
        run_plan(cos_plan, console, show_hints)

        click.echo("Observability disabled.")

    @click.command()
    @pass_method_obj
    def dashboard_url(self, deployment: Deployment) -> None:
        """Retrieve COS Dashboard URL."""
        # Login to the Juju controller
        run_preflight_checks([JujuLoginCheck(deployment.juju_account)], console)

        jhelper = JujuHelper(deployment.juju_controller)

        with console.status("Retrieving dashboard URL from Grafana service ... "):
            # Retrieve config from juju actions
            model = OBSERVABILITY_MODEL
            app = "grafana"
            action_cmd = "get-admin-password"
            unit = jhelper.get_leader_unit(app, model)
            if not unit:
                _message = f"Unable to get {app} leader"
                raise click.ClickException(_message)

            try:
                action_result = jhelper.run_action(unit, model, action_cmd)
            except ActionFailedException:
                _message = "Unable to retrieve URL from Grafana service"
                raise click.ClickException(_message)

            url = action_result.get("url")
            if url:
                console.print(url)
            else:
                _message = "No URL provided by Grafana service"
                raise click.ClickException(_message)

    @click.command()
    @click_option_show_hints
    @pass_method_obj
    def enable_cmd(self, deployment: Deployment, show_hints: bool) -> None:
        """Deploy Observability stack."""
        self.enable_feature(deployment, FeatureConfig(), show_hints)

    @click.command()
    @click_option_show_hints
    @pass_method_obj
    def disable_cmd(self, deployment: Deployment, show_hints: bool) -> None:
        """Disable Observability stack."""
        self.disable_feature(deployment, show_hints)

    def enabled_commands(self) -> dict[str, list[dict]]:
        """Dict of clickgroup along with commands.

        Return the commands available once the feature is enabled.
        """
        return {
            "init": [{"name": "observability", "command": self.observability_group}],
            "init.observability": [
                {"name": "dashboard-url", "command": self.dashboard_url},
                {
                    "name": "hardware-monitoring-utility",
                    "command": self.hardware_monitoring_utility,
                },
            ],
            "init.observability.hardware-monitoring-utility": [
                {"name": "add", "command": self.attach_resource},
                {"name": "list", "command": self.list_resources},
            ],
        }

    def get_provider_type(self) -> ProviderType:
        """Return provide type external or embedded."""
        return ProviderType.EMBEDDED

    def get_cos_offer_urls(self, deployment: Deployment) -> dict:
        """Return COS offer URLs."""
        tfhelper_cos = deployment.get_tfhelper(self.tfplan_cos)
        output = tfhelper_cos.output()
        return {
            "grafana-dashboard-offer-url": output["grafana-dashboard-offer-url"],
            "logging-offer-url": output["loki-logging-offer-url"],
            "receive-remote-write-offer-url": output[
                "prometheus-receive-remote-write-offer-url"
            ],
        }


class ExternalObservabilityFeature(ObservabilityFeature):
    name = "observability.external"

    def run_enable_plans(
        self, deployment: Deployment, config: FeatureConfig, show_hints: bool
    ):
        """Run the enablement plans for external."""
        jhelper = JujuHelper(deployment.juju_controller)

        tfhelper = deployment.get_tfhelper(self.tfplan)
        tfhelper_observability_agent = deployment.get_tfhelper(
            self.tfplan_observability_agent
        )
        tfhelper_hardware_observer = deployment.get_tfhelper(
            self.tfplan_hardware_observer
        )

        client = deployment.get_client()

        # This feature reapplys the openstack plan: make sure that apply
        # would not change an INFRA_APP (mysql, vault, traefik), and only
        # then store the user manifest in the database.
        run_plan(
            [
                TerraformInitStep(tfhelper),
                ValidateInfraAppsStep(
                    client,
                    tfhelper,
                    self.manifest,
                    skip_charms=self._own_infra_charms,
                ),
            ],
            console,
            show_hints,
        )

        plan = []
        if self.user_manifest:
            plan.append(AddManifestStep(deployment, self.user_manifest))

        observability_agent_k8s_plan = [
            TerraformInitStep(tfhelper),
            EnableOpenStackApplicationStep(
                deployment,
                config,
                tfhelper,
                jhelper,
                self,
                app_desired_status=["active", "blocked"],
            ),
        ]

        observability_agent_plan = [
            TerraformInitStep(tfhelper_observability_agent),
            DeployObservabilityAgentStep(
                deployment,
                config,
                self,
                tfhelper_observability_agent,
                jhelper,
                accepted_app_status=["active", "blocked"],
            ),
        ]

        hardware_observer_plan = [
            TerraformInitStep(tfhelper_hardware_observer),
            DeployHardwareObserverStep(
                deployment, config, self, tfhelper_hardware_observer, jhelper
            ),
        ]

        # Workaround as integrations are not handled in terraform plan
        # https://github.com/juju/terraform-provider-juju/issues/119
        observability_integrations_plan = [
            IntegrateRemoteCosOffersStep(deployment, self, jhelper)
        ]

        run_plan(plan, console, show_hints)
        run_plan(observability_agent_k8s_plan, console, show_hints)
        run_plan(observability_agent_plan, console, show_hints)
        run_plan(hardware_observer_plan, console, show_hints)

        if is_maas_deployment(deployment):
            tfhelper_observability_agent_infra = deployment.get_tfhelper(
                self.tfplan_observability_agent_infra
            )
            infra_agent_plan = [
                TerraformInitStep(tfhelper_observability_agent_infra),
                DeployObservabilityAgentInfraStep(
                    deployment,
                    self,
                    tfhelper_observability_agent_infra,
                    jhelper,
                    accepted_app_status=["active", "blocked"],
                ),
            ]
            run_plan(infra_agent_plan, console, show_hints)

        run_plan(observability_integrations_plan, console, show_hints)

        run_plan(
            [
                TerraformInitStep(deployment.get_tfhelper("microovn-plan")),
                WaitForFeatureReadyStep(
                    jhelper,
                    lambda: self._readiness_requirements(deployment, jhelper),
                    OBSERVABILITY_READINESS_TIMEOUT,
                ),
            ],
            console,
            show_hints,
        )
        click.echo("Observability enabled.")

    def run_disable_plans(self, deployment: Deployment, show_hints: bool):
        """Run the disablement plans for external."""
        jhelper = JujuHelper(deployment.juju_controller)
        tfhelper = deployment.get_tfhelper(self.tfplan)
        tfhelper_observability_agent = deployment.get_tfhelper(
            self.tfplan_observability_agent
        )
        tfhelper_hardware_observer = deployment.get_tfhelper(
            self.tfplan_hardware_observer
        )

        # This feature reapplys the openstack plan: make sure that apply
        # would not change an INFRA_APP (mysql, vault, traefik) before
        # removing any remote COS relations: a rejected disable must not
        # disconnect the offers while the feature stays enabled.
        run_plan(
            [
                TerraformInitStep(tfhelper),
                ValidateInfraAppsStep(
                    deployment.get_client(),
                    tfhelper,
                    self.manifest,
                    skip_charms=self._own_infra_charms,
                ),
            ],
            console,
            show_hints,
        )

        # Workaround as integrations are not handled in terraform plan
        # https://github.com/juju/terraform-provider-juju/issues/119
        observability_remove_offers_plan = [
            RemoveRemoteCosOffersStep(deployment, self, jhelper)
        ]

        observability_agent_k8s_plan = [
            TerraformInitStep(tfhelper),
            DisableOpenStackApplicationStep(deployment, tfhelper, jhelper, self),
            RemoveSaasApplicationsStep(
                jhelper,
                OPENSTACK_MODEL,
                offering_interfaces=OBSERVABILITY_OFFER_INTERFACES,
            ),
        ]

        hardware_observer_plan = [
            TerraformInitStep(tfhelper_hardware_observer),
            RemoveHardwareObserverStep(
                deployment, self, tfhelper_hardware_observer, jhelper
            ),
        ]

        grafana_agent_plan = [
            TerraformInitStep(tfhelper_observability_agent),
            RemoveObservabilityAgentStep(
                deployment, self, tfhelper_observability_agent, jhelper
            ),
            RemoveSaasApplicationsStep(
                jhelper,
                deployment.openstack_machines_model,
                offering_interfaces=OBSERVABILITY_OFFER_INTERFACES,
            ),
        ]

        run_plan(observability_remove_offers_plan, console, show_hints)
        run_plan(observability_agent_k8s_plan, console, show_hints)
        run_plan(hardware_observer_plan, console, show_hints)

        if is_maas_deployment(deployment):
            tfhelper_observability_agent_infra = deployment.get_tfhelper(
                self.tfplan_observability_agent_infra
            )
            infra_agent_remove_plan = [
                TerraformInitStep(tfhelper_observability_agent_infra),
                RemoveObservabilityAgentInfraStep(
                    deployment, self, tfhelper_observability_agent_infra, jhelper
                ),
                RemoveSaasApplicationsStep(
                    jhelper,
                    deployment.infra_model,  # type: ignore [attr-defined]
                    offering_interfaces=OBSERVABILITY_OFFER_INTERFACES,
                ),
            ]
            run_plan(infra_agent_remove_plan, console, show_hints)

        run_plan(grafana_agent_plan, console, show_hints)

        click.echo("Observability disabled.")

    @click.command()
    @click.argument(
        "controller",
        type=str,
    )
    @click.argument(
        "grafana-dashboard-offer-url",
        type=str,
    )
    @click.argument(
        "prometheus-receive-remote-write-offer-url",
        type=str,
    )
    @click.argument("loki-logging-offer-url", type=str)
    @click_option_show_hints
    @pass_method_obj
    def enable_cmd(
        self,
        deployment: Deployment,
        controller: str,
        grafana_dashboard_offer_url: str,
        prometheus_receive_remote_write_offer_url: str,
        loki_logging_offer_url: str,
        show_hints: bool,
    ) -> None:
        """Connect to external Observability stack."""
        self.prometheus_offer_url = (
            f"{controller}:{prometheus_receive_remote_write_offer_url}"
        )
        self.grafana_offer_url = f"{controller}:{grafana_dashboard_offer_url}"
        self.loki_offer_url = f"{controller}:{loki_logging_offer_url}"

        data_location = self.snap.paths.user_data
        preflight_checks: list[Check] = []
        preflight_checks.append(
            JujuControllerRegistrationCheck(controller, data_location)
        )
        run_preflight_checks(preflight_checks, console)

        self.enable_feature(deployment, FeatureConfig(), show_hints)

    @click.command()
    @click_option_show_hints
    @pass_method_obj
    def disable_cmd(self, deployment: Deployment, show_hints: bool) -> None:
        """Disable Observability stack."""
        self.disable_feature(deployment, show_hints)

    def get_provider_type(self) -> ProviderType:
        """Return provide type external or embedded."""
        return ProviderType.EXTERNAL

    def enabled_commands(self) -> dict[str, list[dict]]:
        """Dict of clickgroup along with commands.

        Return the commands available once the feature is enabled.
        """
        return {
            "init": [{"name": "observability", "command": self.observability_group}],
            "init.observability": [
                {
                    "name": "hardware-monitoring-utility",
                    "command": self.hardware_monitoring_utility,
                },
            ],
            "init.observability.hardware-monitoring-utility": [
                {"name": "add", "command": self.attach_resource},
                {"name": "list", "command": self.list_resources},
            ],
        }

    def get_cos_offer_urls(self, deployment: Deployment) -> dict:
        """Return COS offer URLs."""
        # Returning empty dict as integrations are not handled in terraform plan
        # https://github.com/juju/terraform-provider-juju/issues/119
        # Should return URLs from user input when above bug is fixed
        return {}
