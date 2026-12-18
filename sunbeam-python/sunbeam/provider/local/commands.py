# SPDX-FileCopyrightText: 2024 - Canonical Ltd
# SPDX-License-Identifier: Apache-2.0

import base64
import json
import logging
from pathlib import Path
from typing import Tuple, Type

import click
import yaml
from click.core import ParameterSource
from rich.console import Console
from snaphelpers import Snap

from sunbeam import utils
from sunbeam.clusterd.service import (
    ClusterServiceUnavailableException,
    ConfigItemNotFoundException,
)
from sunbeam.commands import backup_restore as backup_restore_cmds
from sunbeam.commands import refresh as refresh_cmds
from sunbeam.commands import resize as resize_cmds
from sunbeam.commands.bgp import configure_bgp, record_bgp_configuration
from sunbeam.commands.configure import (
    DemoSetup,
    TerraformDemoInitStep,
    UserOpenRCStep,
    retrieve_admin_credentials,
)
from sunbeam.commands.dashboard import retrieve_dashboard_url
from sunbeam.commands.proxy import PromptForProxyStep
from sunbeam.core.checks import (
    Check,
    DaemonGroupCheck,
    JujuControllerRegistrationCheck,
    JujuLoginCheck,
    JujuSnapCheck,
    LocalShareCheck,
    LxdGroupCheck,
    LXDJujuControllerRegistrationCheck,
    SshKeysConnectedCheck,
    SystemRequirementsCheck,
    TokenCheck,
    VerifyBootstrappedCheck,
    VerifyFQDNCheck,
    VerifyHypervisorHostnameCheck,
    run_preflight_checks,
)
from sunbeam.core.common import (
    CONTEXT_SETTINGS,
    FORMAT_DEFAULT,
    FORMAT_TABLE,
    FORMAT_VALUE,
    FORMAT_YAML,
    BaseStep,
    ResultType,
    Role,
    click_option_database,
    click_option_topology,
    get_step_message,
    get_step_result,
    read_config,
    roles_to_str_list,
    run_plan,
    update_config,
    validate_roles,
)
from sunbeam.core.deployment import (
    DEPLOYMENT_TYPE_CONFIG_KEY,
    Deployment,
    Networks,
)
from sunbeam.core.deployments import DeploymentsConfig, deployment_path
from sunbeam.core.juju import (
    JujuHelper,
    JujuStepHelper,
)
from sunbeam.core.k8s import K8S_CLOUD_SUFFIX
from sunbeam.core.manifest import AddManifestStep, Manifest
from sunbeam.core.openstack import OPENSTACK_MODEL
from sunbeam.core.questions import get_stdin_reopen_tty
from sunbeam.core.terraform import TerraformInitStep
from sunbeam.feature_gates import (
    feature_gate_command,
    feature_gate_option,
)
from sunbeam.features.dynamic_routing.feature import DynamicRoutingFeature
from sunbeam.provider.base import ProviderBase
from sunbeam.provider.common.multiregion import connect_to_region_controller
from sunbeam.provider.local.bgp import INTENT_KEY as LOCAL_BGP_INTENT_KEY
from sunbeam.provider.local.bgp import resolve_hosts
from sunbeam.provider.local.deployment import LOCAL_TYPE, LocalDeployment
from sunbeam.provider.local.steps import (
    LocalClusterStatusStep,
    LocalConfigDPDKStep,
    LocalConfigSRIOVStep,
    LocalEndpointsConfigurationStep,
    LocalSetOpenStackNetworkAgentsStep,
    LocalUserQuestions,
    PrepareLocalBGPIntentStep,
)
from sunbeam.steps import cluster_status
from sunbeam.steps.bgp import ConfigureBGPIntentStep, MarkBGPProviderStep
from sunbeam.steps.bootstrap_state import SetBootstrapped
from sunbeam.steps.cinder_volume import (
    CheckCinderVolumeDistributionStep,
    DeployCinderVolumeApplicationStep,
    RemoveCinderVolumeUnitsStep,
)
from sunbeam.steps.clusterd import (
    AskManagementCidrStep,
    ClusterAddJujuUserStep,
    ClusterAddNodeStep,
    ClusterInitStep,
    ClusterJoinNodeStep,
    ClusterRemoveNodeStep,
    ClusterUpdateJujuControllerStep,
    ClusterUpdateJujuUserStep,
    ClusterUpdateNodeStep,
    PromptCheckNodeExistStep,
    SaveManagementCidrStep,
)
from sunbeam.steps.horizon import AttachHorizonThemeStep
from sunbeam.steps.hypervisor import (
    DeployHypervisorApplicationStep,
    ReapplyHypervisorOptionalIntegrationsStep,
    ReapplyHypervisorTerraformPlanStep,
    RemoveHypervisorUnitStep,
)
from sunbeam.steps.juju import (
    AddCloudJujuStep,
    AddCredentialsJujuStep,
    AddJujuMachineStep,
    AddJujuModelStep,
    AddJujuSpaceStep,
    BackupBootstrapUserStep,
    BootstrapJujuStep,
    CheckJujuReachableStep,
    CreateJujuUserStep,
    JujuGrantModelAccessStep,
    JujuLoginStep,
    MigrateModelStep,
    RegisterJujuUserStep,
    RemoveJujuMachineStep,
    ResetJujuUserStep,
    SaveControllerStep,
    SaveJujuAdminUserLocallyStep,
    SaveJujuRemoteUserLocallyStep,
    SaveJujuUserLocallyStep,
    SwitchToController,
    UpdateJujuModelConfigStep,
)
from sunbeam.steps.k8s import (
    AddK8SCloudInClientStep,
    AddK8SCloudStep,
    AddK8SCredentialStep,
    CheckMysqlK8SDistributionStep,
    CheckRabbitmqK8SDistributionStep,
    CordonK8SUnitStep,
    DeployK8SApplicationStep,
    DrainK8SUnitStep,
    EnsureCiliumDeviceByHostStep,
    EnsureDefaultL2AdvertisementMutedStep,
    EnsureK8SUnitsTaggedStep,
    EnsureL2AdvertisementByHostStep,
    MigrateK8SKubeconfigStep,
    PatchServiceExternalTrafficStep,
    RemoveK8SUnitsStep,
    StoreK8SKubeConfigStep,
    UpdateK8SCloudStep,
)
from sunbeam.steps.microceph import (
    CheckMicrocephDistributionStep,
    ConfigureMicrocephOSDStep,
    DeployMicrocephApplicationStep,
    RemoveMicrocephUnitsStep,
)
from sunbeam.steps.microovn import (
    DeployMicroOVNApplicationStep,
    ReapplyMicroOVNOptionalIntegrationsStep,
    ReapplyMicroOVNTerraformPlanStep,
    RemoveMicroOVNUnitsStep,
)
from sunbeam.steps.openstack import (
    DeployControlPlaneStep,
    OpenStackPatchLoadBalancerServicesIPStep,
    PromptDatabaseTopologyStep,
    PromptRegionStep,
    ReapplyOpenStackTerraformPlanStep,
    ValidateInfraAppsStep,
)
from sunbeam.steps.role_distributor import (
    DeployRoleDistributorApplicationStep,
    ReapplyRoleDistributorApplicationStep,
    RemoveRoleDistributorUnitsStep,
)
from sunbeam.steps.sso import (
    DeployIdentityProvidersStep,
    SetKeystoneSAMLCertAndKeyStep,
    ValidateIdentityManifest,
)
from sunbeam.steps.sunbeam_machine import (
    DeploySunbeamMachineApplicationStep,
    RemoveSunbeamMachineUnitsStep,
)
from sunbeam.steps.sync_feature_gates import SyncFeatureGatesToCluster
from sunbeam.utils import (
    CatchGroup,
    click_option_show_hints,
)
from sunbeam.versions import determine_version

LOG = logging.getLogger(__name__)
console = Console()
DEPLOYMENTS_CONFIG_KEY = "deployments"
DEFAULT_LXD_CLOUD = "localhost"


@click.group("cluster", context_settings=CONTEXT_SETTINGS, cls=CatchGroup)
@click.pass_context
def cluster(ctx):
    """Manage the Sunbeam Cluster."""


def remove_trailing_dot(value: str) -> str:
    """Remove trailing dot from the value."""
    return value.rstrip(".")


class LocalProvider(ProviderBase):
    def register_add_cli(self, add: click.Group) -> None:
        """A local provider cannot add deployments."""
        pass

    def register_cli(
        self,
        init: click.Group,
        configure: click.Group,
        deployment: click.Group,
    ):
        """Register local provider commands to CLI.

        Local provider does not add commands to the deployment group.
        """
        init.add_command(cluster)
        configure.add_command(configure_cmd)
        configure.add_command(configure_bgp)
        configure.add_command(configure_sriov)
        configure.add_command(configure_dpdk)
        cluster.add_command(bootstrap)
        cluster.add_command(add)
        cluster.add_command(add_secondary_region_node)
        cluster.add_command(join)
        cluster.add_command(list_nodes)
        cluster.add_command(remove)
        cluster.add_command(resize_cmds.resize)
        cluster.add_command(refresh_cmds.refresh)
        cluster.add_command(backup_restore_cmds.backup_group)

    def deployment_type(self) -> Tuple[str, Type[Deployment]]:
        """Retrieve the deployment type and class."""
        return LOCAL_TYPE, LocalDeployment


def get_sunbeam_machine_plans(
    deployment: Deployment, jhelper: JujuHelper, manifest: Manifest
) -> list[BaseStep]:
    plans: list[BaseStep] = []
    client = deployment.get_client()
    proxy_settings = deployment.get_proxy_settings()

    sunbeam_machine_tfhelper = deployment.get_tfhelper("sunbeam-machine-plan")
    plans.extend(
        [
            TerraformInitStep(sunbeam_machine_tfhelper),
            DeploySunbeamMachineApplicationStep(
                deployment,
                client,
                sunbeam_machine_tfhelper,
                jhelper,
                manifest,
                deployment.openstack_machines_model,
                proxy_settings=proxy_settings,
            ),
        ]
    )

    return plans


def get_k8s_plans(
    deployment: Deployment,
    jhelper: JujuHelper,
    manifest: Manifest,
    accept_defaults: bool,
) -> list[BaseStep]:
    plans: list[BaseStep] = []
    client = deployment.get_client()
    fqdn = utils.get_fqdn()

    k8s_tfhelper = deployment.get_tfhelper("k8s-plan")
    plans.extend(
        [
            TerraformInitStep(k8s_tfhelper),
            DeployK8SApplicationStep(
                deployment,
                client,
                k8s_tfhelper,
                jhelper,
                manifest,
                deployment.openstack_machines_model,
                accept_defaults=accept_defaults,
            ),
            StoreK8SKubeConfigStep(
                deployment, client, jhelper, deployment.openstack_machines_model
            ),
            EnsureK8SUnitsTaggedStep(
                deployment,
                client,
                jhelper,
                deployment.openstack_machines_model,
                fqdn,
            ),
            EnsureCiliumDeviceByHostStep(
                deployment,
                client,
                jhelper,
                deployment.openstack_machines_model,
                fqdn,
            ),
            EnsureL2AdvertisementByHostStep(
                deployment,
                client,
                jhelper,
                deployment.openstack_machines_model,
                Networks.MANAGEMENT,
                deployment.internal_ip_pool,
                fqdn,
            ),
            EnsureDefaultL2AdvertisementMutedStep(deployment, client, jhelper),
        ]
    )

    return plans


def get_juju_controller_plans(
    deployment: Deployment,
    controller: str,
    data_location: Path,
    external_controller: bool = False,
) -> list[BaseStep]:
    """Get Juju controller related plans.

    Plans include the following:
    * Add cloud to juju controller
    * Add credentials if required to juju controller
    * Update Juju controller details to cluster db
    * Save Juju credentials locally
    """
    client = deployment.get_client()
    controller_ip = JujuStepHelper().get_controller_ip(controller)
    cloud_definition = JujuHelper.manual_cloud(deployment.name, controller_ip)
    credential_definition = JujuHelper.empty_credential(deployment.name)

    if external_controller:
        return [
            AddCloudJujuStep(deployment.name, cloud_definition, controller),
            # Not creating Juju user in external controller case because of juju bug
            # https://bugs.launchpad.net/juju/+bug/2073741
            ClusterUpdateJujuControllerStep(client, deployment.controller, True),
            SaveJujuRemoteUserLocallyStep(controller, data_location),
        ]
    else:
        return [
            AddCloudJujuStep(deployment.name, cloud_definition, controller),
            AddCredentialsJujuStep(
                deployment.name, "empty-creds", credential_definition, controller
            ),
            BackupBootstrapUserStep("admin", data_location),
            ClusterUpdateJujuControllerStep(client, controller, False),
            SaveJujuAdminUserLocallyStep(controller, data_location),
        ]


def get_juju_model_machine_plans(
    deployment: Deployment,
    jhelper: JujuHelper,
    local_management_ip: str,
    credential_name: str | None,
    manifest: Manifest,
) -> list[BaseStep]:
    """Get Juju model and machine related plans."""
    proxy_settings = deployment.get_proxy_settings()
    model = deployment.openstack_machines_model
    bootstrap_model_config = manifest.core.software.juju.bootstrap_model_configs.get(
        model
    )
    return [
        AddJujuModelStep(
            jhelper,
            model,
            deployment.name,
            credential_name,
            proxy_settings,
            bootstrap_model_config,
        ),
        AddJujuMachineStep(local_management_ip, model, jhelper),
    ]


def get_juju_spaces_plans(
    deployment: Deployment,
    jhelper: JujuHelper,
    management_cidr: str,
) -> list[BaseStep]:
    """Get Juju spaces related plans."""
    return [
        AddJujuSpaceStep(
            jhelper,
            deployment.openstack_machines_model,
            deployment.get_space(Networks.MANAGEMENT),
            [management_cidr],
        ),
        UpdateJujuModelConfigStep(
            jhelper,
            deployment.openstack_machines_model,
            {
                "default-space": deployment.get_space(Networks.MANAGEMENT),
            },
        ),
    ]


def get_juju_migrate_plans(
    deployment: Deployment,
    from_controller: str,
    to_controller: str,
    data_location: Path,
) -> list[BaseStep]:
    """Get Juju migrate related plans."""
    client = deployment.get_client()
    controller_ip = JujuStepHelper().get_controller_ip(to_controller)
    cloud_definition = JujuHelper.manual_cloud(deployment.name, controller_ip)
    credential_definition = JujuHelper.empty_credential(deployment.name)

    return [
        SwitchToController(deployment.controller),
        AddCloudJujuStep(deployment.name, cloud_definition, deployment.controller),
        AddCredentialsJujuStep(
            deployment.name,
            "empty-creds",
            credential_definition,
            deployment.controller,
        ),
        MigrateModelStep(
            deployment.openstack_machines_model,
            from_controller,
            to_controller,
        ),
        ClusterUpdateJujuControllerStep(client, deployment.controller, False),
        SaveJujuAdminUserLocallyStep(deployment.controller, data_location),
    ]


def get_juju_user_plans(
    deployment: Deployment,
    jhelper: JujuHelper,
    data_location: Path,
    token: str,
) -> list[BaseStep]:
    """Get Juju User related plans."""
    client = deployment.get_client()
    fqdn = utils.get_fqdn()

    return [
        ClusterAddJujuUserStep(client, fqdn, token),
        JujuGrantModelAccessStep(jhelper, fqdn, deployment.openstack_machines_model),
        BackupBootstrapUserStep(fqdn, data_location),
        SaveJujuUserLocallyStep(fqdn, data_location),
        RegisterJujuUserStep(
            client, fqdn, deployment.controller, data_location, replace=True
        ),
    ]


def _validate_bgp_host(manifest: Manifest, name: str, network_role: bool) -> None:
    if not (bgp := manifest.core.config.active_bgp):
        return
    try:
        settings = resolve_hosts(bgp)
    except ValueError as exc:
        raise click.ClickException(str(exc)) from exc
    if network_role and name not in settings:
        raise click.ClickException(f"{name}: missing manual BGP host settings")
    if not network_role and name in settings:
        raise click.ClickException(f"{name}: manual BGP requires the network role")


def get_juju_bootstrap_plans(
    deployment: Deployment,
    bootstrap_args: list,
):
    """Get Juju Bootstrap related plans."""
    client = deployment.get_client()
    proxy_settings = deployment.get_proxy_settings()

    # If the secret backend is left to defaults i.e., auto, the secret backend
    # is set to k8s if the controller is k8s based and non-k8s machines cannot
    # get secrets as they try to connect to k8s on service_ip which is not
    # reachable from non-k8s machines.
    # https://bugs.launchpad.net/snap-openstack/+bug/2091724
    # To avoid the bug, change the default secret backend to internal
    bootstrap_args.extend(
        [
            "--config",
            "controller-service-type=loadbalancer",
            "--model-default=secret-backend=internal",
        ]
    )

    return [
        AddK8SCloudInClientStep(deployment),
        BootstrapJujuStep(
            client,
            f"{deployment.name}{K8S_CLOUD_SUFFIX}",
            "k8s",
            deployment.controller,
            bootstrap_args=bootstrap_args,
            proxy_settings=proxy_settings,
        ),
        # note(gboutry): workaround for LP#2111922
        # Find more permanent solution when juju supports HA on k8s
        PatchServiceExternalTrafficStep(
            deployment,
            "controller-service",
            "controller-" + deployment.controller,
        ),
    ]


def deploy_and_migrate_juju_controller(
    deployment: LocalDeployment,
    manifest: Manifest,
    local_management_ip: str,
    management_cidr: str,
    data_location: Path,
    accept_defaults: bool,
    show_hints: bool = False,
):
    """Deploy LXD controller and migrate to k8s."""
    plan1: list[BaseStep] = []
    plan2: list[BaseStep] = []
    plan3: list[BaseStep] = []
    plan4: list[BaseStep] = []
    plan5: list[BaseStep] = []
    plan6: list[BaseStep] = []
    plan7: list[BaseStep] = []

    client = deployment.get_client()
    fqdn = utils.get_fqdn()
    juju_bootstrap_args = manifest.core.software.juju.bootstrap_args.copy()

    # Atmost one controller will be returned as one cloud is passed as argument.
    # lxd_controllers cannot be empty list since this is verified in preflight check.
    juju_step_helper = JujuStepHelper()
    lxd_controllers = juju_step_helper.get_controllers([DEFAULT_LXD_CLOUD])
    lxd_controller = lxd_controllers[0]
    if (
        determine_version() == "2026.1"
        and manifest.core.software.charms["k8s"].channel is None
        and not any(
            arg.partition("=")[0] == "--agent-version" for arg in juju_bootstrap_args
        )
    ):
        # Keep the controller agents compatible when the CLI is ahead of stable.
        details = juju_step_helper.get_controller(lxd_controller).get("details", {})
        if agent_version := details.get("agent-version"):
            juju_bootstrap_args.append(f"--agent-version={agent_version}")

    if not client.cluster.check_juju_controller_migrated():
        plan1 = get_juju_controller_plans(
            deployment, lxd_controller, data_location, external_controller=False
        )
        run_plan(plan1, console, show_hints)

    # Reload deployment with lxd controller admin user credentials
    deployment.reload_credentials()
    jhelper = JujuHelper(deployment.juju_controller)

    plan2 = get_juju_model_machine_plans(
        deployment, jhelper, local_management_ip, "empty-creds", manifest
    )
    run_plan(plan2, console, show_hints)

    plan3 = get_juju_spaces_plans(deployment, jhelper, management_cidr)
    plan3.extend(get_sunbeam_machine_plans(deployment, jhelper, manifest))
    plan3.extend(get_k8s_plans(deployment, jhelper, manifest, accept_defaults))
    run_plan(plan3, console, show_hints)
    # Disconnect all pylibjuju connections before bootstrapping new controller

    plan4 = get_juju_bootstrap_plans(deployment, juju_bootstrap_args)
    run_plan(plan4, console, show_hints)

    plan5 = get_juju_migrate_plans(
        deployment, lxd_controller, deployment.controller, data_location
    )
    run_plan(plan5, console, show_hints)
    client.cluster.set_juju_controller_migrated()

    # Reload deployment with sunbeam-controller admin user credentials
    deployment.reload_credentials()
    jhelper = JujuHelper(deployment.juju_controller)

    plan6 = [
        CreateJujuUserStep(fqdn),
    ]
    plan6_results = run_plan(plan6, console, show_hints)
    token = get_step_message(plan6_results, CreateJujuUserStep)

    plan7 = get_juju_user_plans(deployment, jhelper, data_location, token)
    run_plan(plan7, console, show_hints)


@click.command()
@click.option("-a", "--accept-defaults", help="Accept all defaults.", is_flag=True)
@click.option(
    "-m",
    "--manifest",
    "manifest_path",
    help="Manifest file.",
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
)
@click.option(
    "--role",
    "roles",
    multiple=True,
    default=["control", "compute", "network"],
    callback=validate_roles,
    help="Specify additional roles for the bootstrap node. "
    "Possible values: compute, storage, network, region_controller. "
    "Defaults to the compute role. Can be repeated and comma separated.",
)
@click_option_topology
@click_option_database
@click.option(
    "-c",
    "--controller",
    "juju_controller",
    type=str,
    help="Juju controller name",
)
@feature_gate_option(
    "--region-controller-token",
    "region_controller_token",
    gate_key="feature.multi-region",
    help="Token obtained from the region controller.",
    type=str,
)
@click_option_show_hints
@click.pass_context
def bootstrap(  # noqa: C901
    ctx: click.Context,
    roles: list[Role],
    topology: str,
    database: str,
    juju_controller: str | None = None,
    manifest_path: Path | None = None,
    accept_defaults: bool = False,
    show_hints: bool = False,
    region_controller_token: str | None = None,
) -> None:
    """Bootstrap the local node.

    Initialize the sunbeam cluster.
    """
    deployment: LocalDeployment = ctx.obj
    client = deployment.get_client()
    snap = Snap()

    path = deployment_path(snap)
    deployments = DeploymentsConfig.load(path)
    manifest = deployment.get_manifest(manifest_path)

    parameter_source = click.get_current_context().get_parameter_source("database")
    if parameter_source == ParameterSource.COMMANDLINE:
        LOG.warning(
            "WARNING: Option --database is deprecated and the value is ignored. "
            "Instead user is prompted to select the database topology. "
            "The database topology can also be set via manifest."
        )

    LOG.debug("Manifest used for deployment - core: %s", manifest.core)
    LOG.debug("Manifest used for deployment - features: %s", manifest.features)

    # Bootstrap node must always have the control role or region controller
    # role.
    if Role.CONTROL not in roles and Role.REGION_CONTROLLER not in roles:
        LOG.debug("Enabling control role for bootstrap")
        roles.append(Role.CONTROL)
    is_control_node = any(role.is_control_node() for role in roles)
    is_compute_node = any(role.is_compute_node() for role in roles)
    is_storage_node = any(role.is_storage_node() for role in roles)
    is_region_controller = any(role.is_region_controller() for role in roles)

    if is_region_controller and len(roles) > 1:
        raise click.ClickException(
            "The region controller role is mutually exclusive with all other roles."
        )

    fqdn = utils.get_fqdn()
    _validate_bgp_host(manifest, fqdn, Role.NETWORK in roles)

    roles_str = ",".join(role.name for role in roles)
    pretty_roles = ", ".join(role.name.lower() for role in roles)
    LOG.debug("Bootstrap node: roles %s", roles_str)

    data_location = snap.paths.user_data

    preflight_checks: list[Check] = []
    preflight_checks.append(SystemRequirementsCheck())
    preflight_checks.append(JujuSnapCheck())
    preflight_checks.append(SshKeysConnectedCheck())
    preflight_checks.append(DaemonGroupCheck())
    preflight_checks.append(LocalShareCheck())
    if is_compute_node:
        hypervisor_hostname = utils.get_hypervisor_hostname()
        preflight_checks.append(
            VerifyHypervisorHostnameCheck(fqdn, hypervisor_hostname)
        )
    if juju_controller:
        preflight_checks.append(
            JujuControllerRegistrationCheck(juju_controller, data_location)
        )
    else:
        preflight_checks.append(LxdGroupCheck())
        preflight_checks.append(LXDJujuControllerRegistrationCheck())

    run_preflight_checks(preflight_checks, console)

    # Mark deployment as active if not yet already
    try:
        deployments.add_deployment(deployment)
    except ValueError:
        # Deployment already added, ignore
        # This case arises when bootstrap command is run multiple times
        pass

    cidr_plan = []
    cidr_plan.append(AskManagementCidrStep(client, manifest, accept_defaults))
    results = run_plan(cidr_plan, console, show_hints)
    management_cidr = get_step_message(results, AskManagementCidrStep)

    try:
        local_management_ip = _resolve_local_ip_from_cidr(management_cidr)
    except ValueError as e:
        LOG.exception("Error resolving local management ip from cidr")
        raise click.ClickException("Cannot resolve local management ip") from e

    plan: list[BaseStep] = []
    plan.append(
        SaveControllerStep(
            juju_controller,
            deployment.name,
            deployments,
            data_location,
            bool(juju_controller),
        )
    )
    # We'll have to switch between the bootstrap controller and the
    # region controller, if provided.
    deployment_controller = (
        deployment.juju_controller.name if deployment.juju_controller else None
    )
    bootstrap_controller = (
        juju_controller or deployment_controller or "localhost-localhost"
    )
    plan.append(SwitchToController(bootstrap_controller))
    plan.append(JujuLoginStep(deployment.juju_account))
    # bootstrapped node is always machine 0 in controller model
    plan.append(ClusterInitStep(client, roles_to_str_list(roles), 0, management_cidr))
    plan.append(SyncFeatureGatesToCluster(client))
    plan.append(SaveManagementCidrStep(client, management_cidr))
    plan.append(PrepareLocalBGPIntentStep(client, manifest))
    plan.append(AddManifestStep(deployment, manifest_path))
    plan.append(
        PromptForProxyStep(
            deployment, accept_defaults=accept_defaults, manifest=manifest
        )
    )
    plan.append(PromptDatabaseTopologyStep(client, manifest, accept_defaults))
    plan.append(PromptRegionStep(client, manifest, accept_defaults))
    plan.append(ValidateIdentityManifest(client, manifest))
    run_plan(plan, console, show_hints)

    if region_controller_token:
        connect_to_region_controller(
            deployment,
            region_controller_token,
            bootstrap_controller,
            show_hints=show_hints,
        )
        deployments.update_deployment(deployment)

    update_config(client, DEPLOYMENTS_CONFIG_KEY, deployments.get_minimal_info())
    # Store deployment type for feature gate sync behavior
    client.cluster.update_config(DEPLOYMENT_TYPE_CONFIG_KEY, deployment.type)
    proxy_settings = deployment.get_proxy_settings()
    LOG.debug("Proxy settings: %s", proxy_settings)

    if juju_controller:
        plan11: list[BaseStep] = []
        plan12: list[BaseStep] = []
        plan13: list[BaseStep] = []

        plan11 = get_juju_controller_plans(
            deployment, juju_controller, data_location, external_controller=True
        )
        run_plan(plan11, console, show_hints)

        deployment.reload_credentials()
        jhelper = JujuHelper(deployment.juju_controller)

        plan12 = get_juju_model_machine_plans(
            deployment, jhelper, local_management_ip, None, manifest
        )
        run_plan(plan12, console, show_hints)

        plan13 = get_juju_spaces_plans(deployment, jhelper, management_cidr)
        plan13.extend(get_sunbeam_machine_plans(deployment, jhelper, manifest))
        plan13.extend(get_k8s_plans(deployment, jhelper, manifest, accept_defaults))
        plan13.append(AddK8SCloudStep(deployment, jhelper))
        run_plan(plan13, console, show_hints)
    else:
        plan21: list[BaseStep] = []

        deploy_and_migrate_juju_controller(
            deployment,
            manifest,
            local_management_ip,
            management_cidr,
            data_location,
            accept_defaults,
            show_hints,
        )

        # Reload deployment with sunbeam-controller {fqdn} user credentials
        deployment.reload_credentials()
        deployments.update_deployment(deployment)
        deployment.reload_tfhelpers()
        jhelper = JujuHelper(deployment.juju_controller)

        plan21.append(AddK8SCredentialStep(deployment, jhelper))
        run_plan(plan21, console, show_hints)

    ovn_manager = deployment.get_ovn_manager()

    plan1: list[BaseStep] = []

    microovn_tfhelper = deployment.get_tfhelper("microovn-plan")
    microovn_necessary = ovn_manager.is_microovn_necessary(roles)
    if microovn_necessary:
        role_distributor_tfhelper = deployment.get_tfhelper("role-distributor-plan")
        plan1.append(TerraformInitStep(role_distributor_tfhelper))
        plan1.append(
            DeployRoleDistributorApplicationStep(
                deployment,
                client,
                role_distributor_tfhelper,
                jhelper,
                manifest,
                deployment.openstack_machines_model,
            )
        )
        plan1.append(TerraformInitStep(microovn_tfhelper))
        plan1.append(
            DeployMicroOVNApplicationStep(
                deployment,
                client,
                microovn_tfhelper,
                jhelper,
                manifest,
                deployment.openstack_machines_model,
                ovn_manager,
            )
        )

    # Deploy Microceph application during bootstrap irrespective of node role.
    microceph_tfhelper = deployment.get_tfhelper("microceph-plan")
    plan1.append(TerraformInitStep(microceph_tfhelper))
    plan1.append(
        DeployMicrocephApplicationStep(
            deployment,
            client,
            microceph_tfhelper,
            jhelper,
            manifest,
            deployment.openstack_machines_model,
        )
    )
    cinder_volume_tfhelper = deployment.get_tfhelper("cinder-volume-plan")
    plan1.append(TerraformInitStep(cinder_volume_tfhelper))
    plan1.append(
        DeployCinderVolumeApplicationStep(
            deployment,
            client,
            cinder_volume_tfhelper,
            jhelper,
            manifest,
            deployment.openstack_machines_model,
        )
    )

    openstack_tfhelper = deployment.get_tfhelper("openstack-plan")
    plan1.append(TerraformInitStep(openstack_tfhelper))

    if is_storage_node:
        plan1.append(
            ConfigureMicrocephOSDStep(
                client,
                fqdn,
                jhelper,
                deployment.openstack_machines_model,
                accept_defaults=accept_defaults,
                manifest=manifest,
            )
        )

    if is_control_node or is_region_controller:
        plan1.append(
            LocalEndpointsConfigurationStep(
                client,
                manifest,
                accept_defaults=accept_defaults,
            )
        )
        plan1.append(
            DeployControlPlaneStep(
                deployment,
                openstack_tfhelper,
                jhelper,
                manifest,
                topology,
                deployment.openstack_machines_model,
                proxy_settings=proxy_settings,
                is_region_controller=is_region_controller,
            )
        )
        plan1.append(
            AttachHorizonThemeStep(
                client=client,
                jhelper=jhelper,
                manifest=manifest,
                model=OPENSTACK_MODEL,
            )
        )
        plan1.append(
            SetKeystoneSAMLCertAndKeyStep(
                deployment=deployment,
                tfhelper=openstack_tfhelper,
                jhelper=jhelper,
                manifest=manifest,
            )
        )
        plan1.append(
            DeployIdentityProvidersStep(
                deployment,
                openstack_tfhelper,
                jhelper,
                manifest,
            )
        )
        # Redeploy of Microceph is required to fill terraform vars
        # related to traefik-rgw/keystone-endpoints offers from
        # openstack model
        plan1.append(
            DeployMicrocephApplicationStep(
                deployment,
                client,
                microceph_tfhelper,
                jhelper,
                manifest,
                deployment.openstack_machines_model,
            )
        )
        # Fill AMQP / Keystone / MySQL offers from openstack model
        plan1.append(
            DeployCinderVolumeApplicationStep(
                deployment,
                client,
                cinder_volume_tfhelper,
                jhelper,
                manifest,
                deployment.openstack_machines_model,
            )
        )
        if microovn_necessary:
            plan1.append(
                ReapplyMicroOVNOptionalIntegrationsStep(
                    deployment,
                    client,
                    microovn_tfhelper,
                    jhelper,
                    manifest,
                    deployment.openstack_machines_model,
                    ovn_manager,
                )
            )

    run_plan(plan1, console, show_hints)

    plan2: list[BaseStep] = []

    if is_control_node or is_region_controller:
        plan2.append(OpenStackPatchLoadBalancerServicesIPStep(client))

    if not is_region_controller:
        # NOTE(jamespage):
        # As with MicroCeph, always deploy the openstack-hypervisor charm
        # and add a unit to the bootstrap node if required.
        hypervisor_tfhelper = deployment.get_tfhelper("hypervisor-plan")
        plan2.append(TerraformInitStep(hypervisor_tfhelper))
        plan2.append(
            DeployHypervisorApplicationStep(
                deployment,
                client,
                hypervisor_tfhelper,
                openstack_tfhelper,
                cinder_volume_tfhelper,
                jhelper,
                manifest,
                deployment.openstack_machines_model,
            )
        )

    network_settings = None
    if manifest.core.config.active_bgp and Role.NETWORK in roles:
        network_settings = LocalSetOpenStackNetworkAgentsStep(
            client,
            fqdn,
            jhelper,
            deployment.openstack_machines_model,
            manifest=manifest,
        )
        plan2.extend(
            [
                network_settings,
                MarkBGPProviderStep(
                    deployment,
                    client,
                    jhelper,
                    [fqdn],
                    next(iter(manifest.core.config.external_networks or {})),
                    network_settings,
                ),
            ]
        )

    plan2.append(SetBootstrapped(client))
    results = run_plan(plan2, console, show_hints)
    if network_settings is not None and (
        result := results.get(MarkBGPProviderStep.__name__)
    ):
        record_bgp_configuration(client, LOCAL_BGP_INTENT_KEY, network_settings, result)
    if message := get_step_message(results, MarkBGPProviderStep):
        console.print(message)

    click.echo(f"Node has been bootstrapped with roles: {pretty_roles}")


@click.command("sriov")
@click.option("-a", "--accept-defaults", help="Accept all defaults.", is_flag=True)
@click.option(
    "--clear-previous-config",
    help="Do not merge the new settings with the previous answers.",
    is_flag=True,
)
@click.option(
    "-m",
    "--manifest",
    "manifest_path",
    help="Manifest file.",
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
)
@click_option_show_hints
@click.pass_context
def configure_sriov(
    ctx: click.Context,
    manifest_path: Path | None = None,
    accept_defaults: bool = False,
    show_hints: bool = False,
    clear_previous_config: bool = False,
) -> None:
    """Configure SR-IOV."""
    deployment: LocalDeployment = ctx.obj
    client = deployment.get_client()
    fqdn = utils.get_fqdn()

    node = client.cluster.get_node_info(fqdn)

    if "compute" not in node["role"]:
        LOG.info("SR-IOV can only be configured on compute nodes")
        return

    manifest = deployment.get_manifest(manifest_path)

    # Login to the Juju controller
    run_preflight_checks([JujuLoginCheck(deployment.juju_account)], console)

    jhelper = deployment.get_juju_helper()
    jhelper_keystone = deployment.get_juju_helper(keystone=True)

    admin_credentials = retrieve_admin_credentials(
        jhelper_keystone, deployment, OPENSTACK_MODEL
    )
    admin_credentials["OS_INSECURE"] = "true"

    tfhelper_hypervisor = deployment.get_tfhelper("hypervisor-plan")
    tfhelper_openstack = deployment.get_tfhelper("openstack-plan")

    # The openstack plan is only reapplied to apply PCI aliases: the
    # hypervisor-only path leaves INFRA_APPS alone and must not be
    # blocked on unrelated pending changes.
    reapplies_openstack = bool(
        manifest and manifest.core.config.pci and manifest.core.config.pci.aliases
    )
    if reapplies_openstack:
        # This command must not upgrade INFRA_APPS: validate the manifest
        # against the deployment before changing anything on it, and before
        # storing the manifest in the cluster database.
        run_plan(
            [
                TerraformInitStep(tfhelper_openstack),
                ValidateInfraAppsStep(client, tfhelper_openstack, manifest),
            ],
            console,
            show_hints,
        )
    if manifest_path:
        run_plan([AddManifestStep(deployment, manifest_path)], console, show_hints)

    plan: list[BaseStep] = [
        LocalConfigSRIOVStep(
            client,
            fqdn,
            jhelper,
            deployment.openstack_machines_model,
            manifest,
            accept_defaults,
            show_initial_prompt=False,
            clear_previous_config=clear_previous_config,
        ),
        ReapplyHypervisorTerraformPlanStep(
            client,
            tfhelper_hypervisor,
            jhelper,
            manifest,
            model=deployment.openstack_machines_model,
        ),
    ]
    if reapplies_openstack:
        plan.append(
            ReapplyOpenStackTerraformPlanStep(
                deployment,
                client,
                tfhelper_openstack,
                jhelper,
                manifest,
                deployment.openstack_machines_model,
            )
        )
    run_plan(plan, console, show_hints)


@click.command("dpdk")
@click.option("-a", "--accept-defaults", help="Accept all defaults.", is_flag=True)
@click.option(
    "-m",
    "--manifest",
    "manifest_path",
    help="Manifest file.",
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
)
@click_option_show_hints
@click.pass_context
def configure_dpdk(
    ctx: click.Context,
    manifest_path: Path | None = None,
    accept_defaults: bool = False,
    show_hints: bool = False,
) -> None:
    """Configure DPDK."""
    deployment: LocalDeployment = ctx.obj
    client = deployment.get_client()
    fqdn = utils.get_fqdn()

    node = client.cluster.get_node_info(fqdn)

    if "compute" not in node["role"]:
        LOG.info("DPDK can only be configured on compute nodes")
        return

    manifest = deployment.get_manifest(manifest_path)

    # Login to the Juju controller
    run_preflight_checks([JujuLoginCheck(deployment.juju_account)], console)

    jhelper = deployment.get_juju_helper()
    jhelper_keystone = deployment.get_juju_helper(keystone=True)

    admin_credentials = retrieve_admin_credentials(
        jhelper_keystone,
        deployment,
        OPENSTACK_MODEL,
    )
    admin_credentials["OS_INSECURE"] = "true"

    tfhelper_hypervisor = deployment.get_tfhelper("hypervisor-plan")

    plan: list[BaseStep] = [
        LocalConfigDPDKStep(
            client,
            fqdn,
            jhelper,
            deployment.openstack_machines_model,
            manifest,
            accept_defaults,
        ),
        ReapplyHypervisorTerraformPlanStep(
            client,
            tfhelper_hypervisor,
            jhelper,
            manifest,
            model=deployment.openstack_machines_model,
        ),
    ]
    run_plan(plan, console, show_hints)


def _print_output(token: str, format: str, name: str):
    """Helper for printing formatted output."""
    if format == FORMAT_DEFAULT:
        console.print(f"Token for the Node {name}: {token}", soft_wrap=True)
    elif format == FORMAT_YAML:
        click.echo(yaml.dump({"token": token}))
    elif format == FORMAT_VALUE:
        click.echo(token)


def _write_to_file(token: str, output: Path):
    """Helper for writing token to file."""
    try:
        with output.open("w") as f:
            f.write(token)
    except OSError as e:
        raise click.ClickException(str(e)) from e
    console.print(f"Token written to file: {str(output)}")


@click.command()
@click.argument("name", type=str)
@click.option(
    "-f",
    "--format",
    type=click.Choice([FORMAT_DEFAULT, FORMAT_VALUE, FORMAT_YAML]),
    default=FORMAT_DEFAULT,
    help="Output format.",
)
@click.option(
    "-o",
    "--output",
    type=click.Path(
        file_okay=True,
        dir_okay=False,
        writable=True,
        resolve_path=True,
        path_type=Path,
    ),
    help="Output file for join token.",
)
@click_option_show_hints
@click.pass_context
def add(
    ctx: click.Context,
    name: str,
    format: str,
    output: Path | None,
    show_hints: bool,
) -> None:
    """Generate a token for a new node to join the cluster.

    NAME must be a fully qualified domain name.
    """
    preflight_checks = [DaemonGroupCheck(), VerifyFQDNCheck(name)]
    run_preflight_checks(preflight_checks, console)
    name = remove_trailing_dot(name)

    deployment: LocalDeployment = ctx.obj
    client = deployment.get_client()
    jhelper = JujuHelper(deployment.juju_controller)

    plan1: list[BaseStep] = [
        JujuLoginStep(deployment.juju_account),
        ClusterAddNodeStep(client, name),
        CreateJujuUserStep(name),
    ]

    plan1_results = run_plan(plan1, console, show_hints)

    # Grant the new node access to all Juju models
    plan_access = [
        JujuGrantModelAccessStep(jhelper, name, model["short-name"])
        for model in jhelper.models()
        if model["short-name"]
    ]
    if plan_access:
        run_plan(plan_access, console, show_hints)

    add_node_step_result = get_step_result(plan1_results, ClusterAddNodeStep)
    create_juju_user_step_result = get_step_result(plan1_results, CreateJujuUserStep)

    # If the node was re-added, the CreateJujuUserStep would have been skipped
    plan_juju_user: list[BaseStep]
    if (
        add_node_step_result.result_type == ResultType.COMPLETED
        and create_juju_user_step_result.result_type == ResultType.SKIPPED
    ):
        LOG.warning(
            "Node %s is re-added to the cluster. Generating a new Juju user token.",
            name,
        )

        plan_rtoken = [
            ResetJujuUserStep(name),
        ]
        plan_rtoken_results = run_plan(plan_rtoken, console, show_hints)
        user_token = get_step_message(plan_rtoken_results, ResetJujuUserStep)

        plan_juju_user = [
            ClusterUpdateJujuUserStep(client, name, user_token),
        ]
    else:
        user_token = get_step_message(plan1_results, CreateJujuUserStep)
        plan_juju_user = [ClusterAddJujuUserStep(client, name, user_token)]

    run_plan(plan_juju_user, console, show_hints)

    if add_node_step_result.result_type == ResultType.COMPLETED:
        token = str(add_node_step_result.message)
        if output:
            _write_to_file(token, output)
        else:
            _print_output(token, format, name)
    elif add_node_step_result.result_type == ResultType.SKIPPED:
        if add_node_step_result.message:
            token = str(add_node_step_result.message)
            if output:
                _write_to_file(token, output)
            else:
                _print_output(token, format, name)
        else:
            console.print("Node is already a member of the Sunbeam cluster")


@feature_gate_command(gate_key="feature.multi-region")
@click.command()
@click.argument("name", type=str)
@click.option(
    "-f",
    "--format",
    type=click.Choice([FORMAT_DEFAULT, FORMAT_VALUE, FORMAT_YAML]),
    default=FORMAT_DEFAULT,
    help="Output format.",
)
@click.option(
    "-o",
    "--output",
    type=click.Path(
        file_okay=True,
        dir_okay=False,
        writable=True,
        resolve_path=True,
        path_type=Path,
    ),
    help="Output file for join token.",
)
@click_option_show_hints
@click.pass_context
def add_secondary_region_node(
    ctx: click.Context,
    name: str,
    format: str,
    output: Path | None,
    show_hints: bool,
) -> None:
    """Generate a token for a secondary region node.

    NAME must be a fully qualified domain name.
    """
    preflight_checks = [DaemonGroupCheck(), VerifyFQDNCheck(name)]
    run_preflight_checks(preflight_checks, console)
    name = remove_trailing_dot(name)

    deployment: LocalDeployment = ctx.obj
    client = deployment.get_client()
    jhelper = JujuHelper(deployment.juju_controller)

    plan1: list[BaseStep] = [
        JujuLoginStep(deployment.juju_account),
        CreateJujuUserStep(name),
        JujuGrantModelAccessStep(jhelper, name, deployment.openstack_machines_model),
        JujuGrantModelAccessStep(jhelper, name, OPENSTACK_MODEL),
    ]

    plan1_results = run_plan(plan1, console, show_hints)

    juju_registration_token = get_step_message(plan1_results, CreateJujuUserStep)

    plan2 = [ClusterAddJujuUserStep(client, name, juju_registration_token)]
    run_plan(plan2, console, show_hints)

    deployment.reload_credentials()
    # The controller information is normally obtained through clusterd, however
    # ther other regions won't be part of the same cluster. As such,
    # we'll include this information in the join token.
    if not deployment.juju_controller:
        raise click.ClickException("Missing Juju controller information.")
    token_dict = {
        "juju_registration_token": juju_registration_token,
        "juju_controller": deployment.juju_controller.to_dict(),
        "name": name,
        "primary_region_name": deployment.get_region_name(),
    }
    token = base64.b64encode(json.dumps(token_dict).encode()).decode()

    if output:
        _write_to_file(token, output)
    else:
        _print_output(token, format, name)


@click.command()
@click.argument("token", type=str)
@click.option("-a", "--accept-defaults", help="Accept all defaults.", is_flag=True)
@click.option(
    "--role",
    "roles",
    multiple=True,
    default=["control", "compute"],
    callback=validate_roles,
    help=(
        f"Specify which roles ({', '.join(Role.enabled_values())})"
        " the node will be assigned in the cluster."
        " Can be repeated and comma separated."
    ),
)
@feature_gate_option(
    "--region-controller-token",
    "region_controller_token",
    gate_key="feature.multi-region",
    help="Token obtained from the region controller.",
    type=str,
)
@click_option_show_hints
@click.pass_context
def join(  # noqa: C901
    ctx: click.Context,
    token: str,
    roles: list[Role],
    accept_defaults: bool = False,
    show_hints: bool = False,
    region_controller_token: str | None = None,
) -> None:
    """Join node to the cluster.

    Join the node to the cluster.
    Use `-` as token to read from stdin.
    """
    if token == "-":
        token = get_stdin_reopen_tty()
    is_control_node = any(role.is_control_node() for role in roles)
    is_compute_node = any(role.is_compute_node() for role in roles)
    is_storage_node = any(role.is_storage_node() for role in roles)
    is_region_controller = any(role.is_region_controller() for role in roles)

    if is_region_controller and len(roles) > 1:
        raise click.ClickException(
            "The region controller role is mutually exclusive with all other roles."
        )

    # Register juju user with same name as Node fqdn
    name = utils.get_fqdn()

    roles_str = roles_to_str_list(roles)
    pretty_roles = ", ".join(role_.name.lower() for role_ in roles)
    LOG.debug("Node joining the cluster with roles: %s", pretty_roles)

    preflight_checks: list[Check] = []
    preflight_checks.append(SystemRequirementsCheck())
    preflight_checks.append(JujuSnapCheck())
    preflight_checks.append(SshKeysConnectedCheck())
    preflight_checks.append(DaemonGroupCheck())
    preflight_checks.append(LocalShareCheck())
    preflight_checks.append(TokenCheck(token))
    if is_compute_node:
        hypervisor_hostname = utils.get_hypervisor_hostname()
        preflight_checks.append(
            VerifyHypervisorHostnameCheck(name, hypervisor_hostname)
        )

    run_preflight_checks(preflight_checks, console)

    management_cidr = None
    try:
        management_cidr = utils.get_local_cidr_matching_token(token)
    except ValueError as e:
        LOG.debug(
            "Failed to find local cidr matching join token addresses",
            exc_info=True,
        )
        raise click.ClickException(
            f"Error in resolving management CIDR: {str(e)}"
        ) from e
    ip = _resolve_local_ip_from_cidr(management_cidr)

    deployment: LocalDeployment = ctx.obj
    client = deployment.get_client()
    snap = Snap()

    data_location = snap.paths.user_data
    path = deployment_path(snap)
    deployments = DeploymentsConfig.load(path)

    plan1 = [ClusterJoinNodeStep(client, token, ip, name, roles_str)]
    run_plan(plan1, console, show_hints)

    try:
        deployments_from_db = read_config(client, DEPLOYMENTS_CONFIG_KEY)
        deployment.name = deployments_from_db.get("active", "local")
        deployments.add_deployment(deployment)
    except (ConfigItemNotFoundException, ClusterServiceUnavailableException) as e:
        raise click.ClickException(
            f"Error in getting deployment details from cluster db: {str(e)}"
        )
    except ValueError:
        # Deployment already added, ignore
        # This case arises when bootstrap command is run multiple times
        pass

    # Loads juju controller
    deployment.reload_credentials()
    plan2 = [
        CheckJujuReachableStep(deployment.juju_controller),
        JujuLoginStep(deployment.juju_account),
        SaveJujuUserLocallyStep(name, data_location),
        RegisterJujuUserStep(client, name, deployment.controller, data_location),
    ]
    run_plan(plan2, console, show_hints)

    if region_controller_token:
        if not (deployment.juju_controller and deployment.juju_controller.name):
            # We shouldn't reach this, the controller is validated
            # through CheckJujuReachableStep.
            raise ValueError("Missing Juju controller name.")
        connect_to_region_controller(
            deployment,
            region_controller_token,
            deployment.juju_controller.name,
            show_hints=show_hints,
        )

    # Loads juju account
    deployment.reload_credentials()
    deployments.write()
    jhelper = JujuHelper(deployment.juju_controller)
    plan3 = [AddJujuMachineStep(ip, deployment.openstack_machines_model, jhelper)]
    plan3_results = run_plan(plan3, console, show_hints)

    deployment.reload_credentials()
    # Get manifest object once the cluster is joined
    manifest = deployment.get_manifest()
    _validate_bgp_host(manifest, name, Role.NETWORK in roles)
    # This command must not upgrade INFRA_APPS: refuse to join with a
    # manifest that would drift them before anything is deployed.
    run_plan(
        [
            TerraformInitStep(deployment.get_tfhelper("openstack-plan")),
            ValidateInfraAppsStep(
                client, deployment.get_tfhelper("openstack-plan"), manifest
            ),
        ],
        console,
        show_hints,
    )
    proxy_settings = deployment.get_proxy_settings()
    sunbeam_machine_tfhelper = deployment.get_tfhelper("sunbeam-machine-plan")
    k8s_tfhelper = deployment.get_tfhelper("k8s-plan")
    cinder_volume_tfhelper = deployment.get_tfhelper("cinder-volume-plan")
    microceph_tfhelper = deployment.get_tfhelper("microceph-plan")
    openstack_tfhelper = deployment.get_tfhelper("openstack-plan")
    hypervisor_tfhelper = deployment.get_tfhelper("hypervisor-plan")

    machine_id = -1
    machine_id_result = get_step_message(plan3_results, AddJujuMachineStep)
    if machine_id_result is not None:
        machine_id = int(machine_id_result)

    ovn_manager = deployment.get_ovn_manager()
    microovn_necessary = ovn_manager.is_microovn_necessary(roles)
    plan4: list[BaseStep] = []
    plan4.append(ClusterUpdateNodeStep(client, name, machine_id=machine_id))
    plan4.append(TerraformInitStep(sunbeam_machine_tfhelper))
    plan4.append(
        DeploySunbeamMachineApplicationStep(
            deployment,
            client,
            sunbeam_machine_tfhelper,
            jhelper,
            manifest,
            deployment.openstack_machines_model,
            proxy_settings=proxy_settings,
        )
    )

    if is_control_node or is_region_controller:
        # accept_defaults True to pick from manifest saved ones??
        plan4.append(TerraformInitStep(k8s_tfhelper))
        plan4.append(
            DeployK8SApplicationStep(
                deployment,
                client,
                k8s_tfhelper,
                jhelper,
                manifest,
                deployment.openstack_machines_model,
                accept_defaults=True,
                refresh=True,
            )
        )
        plan4.append(
            EnsureK8SUnitsTaggedStep(
                deployment,
                client,
                jhelper,
                deployment.openstack_machines_model,
                name,
            )
        )
        plan4.append(EnsureDefaultL2AdvertisementMutedStep(deployment, client, jhelper))
        plan4.append(
            EnsureCiliumDeviceByHostStep(
                deployment,
                client,
                jhelper,
                deployment.openstack_machines_model,
                name,
                reconcile_existing=True,
            ),
        )
        plan4.append(
            EnsureL2AdvertisementByHostStep(
                deployment,
                client,
                jhelper,
                deployment.openstack_machines_model,
                Networks.MANAGEMENT,
                deployment.internal_ip_pool,
                name,
            ),
        )
        plan4.append(AddK8SCredentialStep(deployment, jhelper))

    plan4.append(TerraformInitStep(openstack_tfhelper))
    plan4.append(TerraformInitStep(hypervisor_tfhelper))
    plan4.append(TerraformInitStep(cinder_volume_tfhelper))
    network_settings = None
    if microovn_necessary:
        microovn_tfhelper = deployment.get_tfhelper("microovn-plan")
        role_distributor_tfhelper = deployment.get_tfhelper("role-distributor-plan")
        plan4.append(TerraformInitStep(role_distributor_tfhelper))
        plan4.append(
            DeployRoleDistributorApplicationStep(
                deployment,
                client,
                role_distributor_tfhelper,
                jhelper,
                manifest,
                deployment.openstack_machines_model,
            )
        )
        plan4.append(TerraformInitStep(microovn_tfhelper))
        plan4.append(
            DeployMicroOVNApplicationStep(
                deployment,
                client,
                microovn_tfhelper,
                jhelper,
                manifest,
                deployment.openstack_machines_model,
                ovn_manager,
            )
        )
        plan4.append(
            ReapplyMicroOVNOptionalIntegrationsStep(
                deployment,
                client,
                microovn_tfhelper,
                jhelper,
                manifest,
                deployment.openstack_machines_model,
                ovn_manager,
            )
        )
        plan4.append(
            ReapplyMicroOVNTerraformPlanStep(
                client,
                microovn_tfhelper,
                jhelper,
                manifest,
                deployment.openstack_machines_model,
                deployment.get_ovn_manager(),
            )
        )
        network_settings = LocalSetOpenStackNetworkAgentsStep(
            client,
            name,
            jhelper,
            deployment.openstack_machines_model,
            join_mode=True,
            manifest=manifest,
        )
        plan4.append(network_settings)
        if manifest.core.config.active_bgp and Role.NETWORK in roles:
            plan4.append(
                MarkBGPProviderStep(
                    deployment,
                    client,
                    jhelper,
                    [name],
                    next(iter(manifest.core.config.external_networks or {})),
                    network_settings,
                )
            )

    if is_storage_node:
        # Check if this is the first storage node joining
        is_first_storage_node = (
            len(client.cluster.list_nodes_by_role(Role.STORAGE.name.lower())) <= 1
        )

        if is_first_storage_node:
            # Deploy MicroCeph WITHOUT waiting
            # The charm will be stuck in "waiting" because it needs traefik-route-rgw
            # integration which doesn't exist as enable-ceph=False.
            plan4.append(TerraformInitStep(microceph_tfhelper))
            plan4.append(
                DeployMicrocephApplicationStep(
                    deployment,
                    client,
                    microceph_tfhelper,
                    jhelper,
                    manifest,
                    deployment.openstack_machines_model,
                    wait_for_readiness=False,
                )
            )

            # Redeploy control plane with enable-ceph=true.  INFRA_APPS
            # drift was already validated before plan4 started.
            plan4.append(
                DeployControlPlaneStep(
                    deployment,
                    openstack_tfhelper,
                    jhelper,
                    manifest,
                    "auto",
                    deployment.openstack_machines_model,
                    is_region_controller=is_region_controller,
                )
            )

            # Redeploy MicroCeph with output from OS TF variables related to
            # traefik-rgw/keystone-endpoints offers from openstack model
            microceph_tfhelper = deployment.get_tfhelper("microceph-plan")
            plan4.append(TerraformInitStep(microceph_tfhelper))
            plan4.append(
                DeployMicrocephApplicationStep(
                    deployment,
                    client,
                    microceph_tfhelper,
                    jhelper,
                    manifest,
                    deployment.openstack_machines_model,
                )
            )
        else:
            # Deploy MicroCeph directly with blocking as OS TF variables are already set
            plan4.append(TerraformInitStep(microceph_tfhelper))
            plan4.append(
                DeployMicrocephApplicationStep(
                    deployment,
                    client,
                    microceph_tfhelper,
                    jhelper,
                    manifest,
                    deployment.openstack_machines_model,
                )
            )

        plan4.append(
            ConfigureMicrocephOSDStep(
                client,
                name,
                jhelper,
                deployment.openstack_machines_model,
                accept_defaults=accept_defaults,
                manifest=manifest,
            )
        )
        plan4.append(
            DeployCinderVolumeApplicationStep(
                deployment,
                client,
                cinder_volume_tfhelper,
                jhelper,
                manifest,
                deployment.openstack_machines_model,
            )
        )

        plan4.append(
            ReapplyHypervisorOptionalIntegrationsStep(
                deployment,
                client,
                hypervisor_tfhelper,
                openstack_tfhelper,
                cinder_volume_tfhelper,
                jhelper,
                manifest,
                deployment.openstack_machines_model,
            )
        )

    if is_compute_node:
        hypervisor_tfhelper = deployment.get_tfhelper("hypervisor-plan")
        plan4.extend(
            [
                TerraformInitStep(hypervisor_tfhelper),
                DeployHypervisorApplicationStep(
                    deployment,
                    client,
                    hypervisor_tfhelper,
                    openstack_tfhelper,
                    cinder_volume_tfhelper,
                    jhelper,
                    manifest,
                    deployment.openstack_machines_model,
                ),
            ]
        )
        plan4.extend(
            [
                LocalConfigSRIOVStep(
                    client,
                    name,
                    jhelper,
                    deployment.openstack_machines_model,
                    manifest,
                    accept_defaults,
                ),
                LocalConfigDPDKStep(
                    client,
                    name,
                    jhelper,
                    deployment.openstack_machines_model,
                    manifest,
                    accept_defaults,
                ),
                ReapplyHypervisorTerraformPlanStep(
                    client,
                    hypervisor_tfhelper,
                    jhelper,
                    manifest,
                    model=deployment.openstack_machines_model,
                ),
            ]
        )
        if manifest and manifest.core.config.pci and manifest.core.config.pci.aliases:
            plan4.append(
                ReapplyOpenStackTerraformPlanStep(
                    deployment,
                    client,
                    openstack_tfhelper,
                    jhelper,
                    manifest,
                    deployment.openstack_machines_model,
                )
            )

    results = run_plan(plan4, console, show_hints)
    if network_settings is not None and (
        result := results.get(MarkBGPProviderStep.__name__)
    ):
        record_bgp_configuration(
            client, LOCAL_BGP_INTENT_KEY, network_settings, result, merge=True
        )
    if message := get_step_message(results, MarkBGPProviderStep):
        console.print(message)

    click.echo(f"Node joined cluster with roles: {pretty_roles}")


def _resolve_local_ip_from_cidr(cidr: str) -> str:
    try:
        local_ip = utils.get_local_ip_by_cidr(cidr)
    except ValueError:
        LOG.debug(
            "Failed to find local address matching management CIDR %s",
            cidr,
            exc_info=True,
        )
        raise
    return local_ip


@click.command("list")
@click.option(
    "-f",
    "--format",
    type=click.Choice([FORMAT_TABLE, FORMAT_YAML]),
    default=FORMAT_TABLE,
    help="Output format.",
)
@click_option_show_hints
@click.pass_context
def list_nodes(
    ctx: click.Context,
    format: str,
    show_hints: bool,
) -> None:
    """List nodes in the cluster."""
    deployment: LocalDeployment = ctx.obj

    preflight_checks = [DaemonGroupCheck(), JujuLoginCheck(deployment.juju_account)]
    run_preflight_checks(preflight_checks, console)

    jhelper = JujuHelper(deployment.juju_controller)
    step = LocalClusterStatusStep(deployment, jhelper)
    results = run_plan([step], console, show_hints)
    msg = get_step_message(results, LocalClusterStatusStep)
    renderables = cluster_status.format_status(deployment, msg, format)
    for renderable in renderables:
        console.print(renderable)


@click.command()
@click.option(
    "--force",
    type=bool,
    help=("Skip safety checks and ignore cleanup errors for some tasks"),
    is_flag=True,
)
@click.argument("name", type=str)
@click_option_show_hints
@click.pass_context
def remove(ctx: click.Context, name: str, force: bool, show_hints: bool) -> None:
    """Remove a node from the cluster."""
    deployment: LocalDeployment = ctx.obj
    client = deployment.get_client()
    jhelper = JujuHelper(deployment.juju_controller)
    microovn_machine_ids = deployment.get_ovn_manager().get_machines()

    preflight_checks = [DaemonGroupCheck(), JujuLoginCheck(deployment.juju_account)]
    run_preflight_checks(preflight_checks, console)

    plan: list[BaseStep] = []

    if not force:
        plan.append(PromptCheckNodeExistStep(client, name))

    plan.extend(
        [
            CheckCinderVolumeDistributionStep(
                client,
                name,
                jhelper,
                deployment.openstack_machines_model,
                force=force,
            ),
            CheckMicrocephDistributionStep(
                client,
                name,
                jhelper,
                deployment.openstack_machines_model,
                force=force,
            ),
            CheckMysqlK8SDistributionStep(
                client,
                name,
                jhelper,
                deployment.openstack_machines_model,
                force=force,
            ),
            CheckRabbitmqK8SDistributionStep(
                client,
                name,
                jhelper,
                deployment.openstack_machines_model,
                force=force,
            ),
            MigrateK8SKubeconfigStep(
                client, name, jhelper, deployment.openstack_machines_model
            ),
            UpdateK8SCloudStep(deployment, jhelper),
            RemoveHypervisorUnitStep(
                client,
                jhelper,
                deployment,
                name,
                deployment.openstack_machines_model,
                force,
            ),
            RemoveCinderVolumeUnitsStep(
                client, name, jhelper, deployment.openstack_machines_model
            ),
            RemoveMicrocephUnitsStep(
                client, name, jhelper, deployment.openstack_machines_model
            ),
            RemoveMicroOVNUnitsStep(
                client, name, jhelper, deployment.openstack_machines_model
            ),
            CordonK8SUnitStep(
                client, name, jhelper, deployment.openstack_machines_model
            ),
            DrainK8SUnitStep(
                client,
                name,
                jhelper,
                deployment.openstack_machines_model,
                remove_pvc=True,
            ),
            RemoveK8SUnitsStep(
                client, name, jhelper, deployment.openstack_machines_model
            ),
            EnsureCiliumDeviceByHostStep(
                deployment,
                client,
                jhelper,
                deployment.openstack_machines_model,
            ),
            EnsureL2AdvertisementByHostStep(
                deployment,
                client,
                jhelper,
                deployment.openstack_machines_model,
                Networks.MANAGEMENT,
                deployment.internal_ip_pool,
            ),
            RemoveSunbeamMachineUnitsStep(
                client, name, jhelper, deployment.openstack_machines_model
            ),
            RemoveJujuMachineStep(
                client, name, jhelper, deployment.openstack_machines_model
            ),
            # Cannot remove user as the same user name cannot be resued,
            # so commenting the RemoveJujuUserStep
            # RemoveJujuUserStep(name),
            ClusterRemoveNodeStep(client, name),
        ]
    )
    if microovn_machine_ids:
        manifest = deployment.get_manifest()
        role_distributor_tfhelper = deployment.get_tfhelper("role-distributor-plan")
        microovn_tfhelper = deployment.get_tfhelper("microovn-plan")
        remove_k8s_unit_index = next(
            i for i, step in enumerate(plan) if isinstance(step, CordonK8SUnitStep)
        )
        plan.insert(
            remove_k8s_unit_index,
            RemoveRoleDistributorUnitsStep(
                client, name, jhelper, deployment.openstack_machines_model
            ),
        )
        plan.extend(
            [
                TerraformInitStep(role_distributor_tfhelper),
                ReapplyRoleDistributorApplicationStep(
                    deployment,
                    client,
                    role_distributor_tfhelper,
                    jhelper,
                    manifest,
                    deployment.openstack_machines_model,
                ),
                TerraformInitStep(microovn_tfhelper),
                ReapplyMicroOVNTerraformPlanStep(
                    client,
                    microovn_tfhelper,
                    jhelper,
                    manifest,
                    deployment.openstack_machines_model,
                    deployment.get_ovn_manager(),
                ),
            ]
        )

    with DynamicRoutingFeature().node_removal_guard(client, name):
        run_plan(plan, console, show_hints)
    click.echo(f"Removed node {name} from the cluster")
    # Removing machine does not clean up all deployed juju components. This is
    # deliberate, see https://bugs.launchpad.net/juju/+bug/1851489.
    # Without the workaround mentioned in LP#1851489, it is not possible to
    # reprovision the machine back.
    click.echo(
        "To reuse the machine run the following command on the node:\n\n"
        "    sudo /sbin/remove-juju-services\n"
    )
    click.echo(
        "To scale down the cluster run the following command:\n\n"
        "    sunbeam cluster resize\n"
    )


@click.command("deployment")
@click.option("-a", "--accept-defaults", help="Accept all defaults.", is_flag=True)
@click.option(
    "-m",
    "--manifest",
    "manifest_path",
    help="Manifest file.",
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
)
@click.option(
    "-o",
    "--openrc",
    help="Output file for cloud access details.",
    type=click.Path(dir_okay=False, path_type=Path),
)
@click_option_show_hints
@click.pass_context
def configure_cmd(
    ctx: click.Context,
    openrc: Path | None = None,
    manifest_path: Path | None = None,
    accept_defaults: bool = False,
    show_hints: bool = False,
) -> None:
    """Configure the cloud for sample usage and reconcile BGP when enabled."""
    deployment: LocalDeployment = ctx.obj
    client = deployment.get_client()
    preflight_checks: list[Check] = []
    preflight_checks.append(DaemonGroupCheck())
    preflight_checks.append(VerifyBootstrappedCheck(client))
    run_preflight_checks(preflight_checks, console)

    # Validate manifest file
    manifest = deployment.get_manifest(manifest_path)

    LOG.debug("Manifest used for deployment - core: %s", manifest.core)
    LOG.debug("Manifest used for deployment - features: %s", manifest.features)

    name = utils.get_fqdn(deployment.get_management_cidr())
    login_steps = [JujuLoginStep(deployment.juju_account)]
    if deployment.region_ctrl_juju_controller:
        login_steps.append(
            JujuLoginStep(
                deployment.region_ctrl_juju_account,
                deployment.region_ctrl_juju_controller.name,
            ),
        )

    run_plan(login_steps, console, show_hints)

    jhelper = deployment.get_juju_helper()
    jhelper_keystone = deployment.get_juju_helper(keystone=True)
    if not jhelper.model_exists(OPENSTACK_MODEL):
        LOG.error("Expected model %s is missing", OPENSTACK_MODEL)
        raise click.ClickException("Please run `sunbeam cluster bootstrap` first")
    # Check if the node is a network node
    node = client.cluster.get_node_info(name)

    admin_credentials = retrieve_admin_credentials(
        jhelper_keystone, deployment, OPENSTACK_MODEL
    )

    # Add OS_INSECURE as https not working with terraform openstack provider.
    admin_credentials["OS_INSECURE"] = "true"
    tfplan = "demo-setup"
    tfhelper = deployment.get_tfhelper(tfplan)
    tfhelper.env = (tfhelper.env or {}) | admin_credentials
    answer_file = tfhelper.path / "config.auto.tfvars.json"

    bgp = manifest.core.config.active_bgp
    network_settings = None
    if bgp:
        network_nodes = sorted(
            host["name"] for host in client.cluster.list_nodes_by_role("network")
        )
        if not network_nodes:
            raise click.ClickException("Manual BGP requires at least one network node")
        for host in network_nodes:
            _validate_bgp_host(manifest, host, True)
        network_settings = LocalSetOpenStackNetworkAgentsStep(
            client,
            network_nodes,
            jhelper,
            deployment.openstack_machines_model,
            manifest=manifest,
        )
    plan: list[BaseStep] = [
        ConfigureBGPIntentStep(
            deployment,
            client,
            manifest,
            jhelper,
            jhelper_keystone,
            state_key=LOCAL_BGP_INTENT_KEY,
            provider="manual",
            network_settings=network_settings,
            allow_additions=True,
        ),
        AddManifestStep(deployment, manifest_path),
    ]
    plan.append(
        LocalUserQuestions(
            client,
            answer_file=answer_file,
            manifest=manifest,
            accept_defaults=accept_defaults,
        )
    )
    if network_settings is not None:
        plan.append(network_settings)

    if "compute" in node["role"]:
        tfhelper_hypervisor = deployment.get_tfhelper("hypervisor-plan")
        plan.append(TerraformInitStep(tfhelper_hypervisor))
        plan.append(
            ReapplyHypervisorTerraformPlanStep(
                client,
                tfhelper_hypervisor,
                jhelper,
                manifest,
                model=deployment.openstack_machines_model,
            )
        )

    if {"control", "compute", "network"}.intersection(node["role"]):
        role_distributor_tfhelper = deployment.get_tfhelper("role-distributor-plan")
        microovn_tfhelper = deployment.get_tfhelper("microovn-plan")
        plan.append(TerraformInitStep(role_distributor_tfhelper))
        plan.append(
            DeployRoleDistributorApplicationStep(
                deployment,
                client,
                role_distributor_tfhelper,
                jhelper,
                manifest,
                deployment.openstack_machines_model,
            )
        )
        if not bgp:
            plan.append(
                LocalSetOpenStackNetworkAgentsStep(
                    client,
                    name,
                    jhelper,
                    deployment.openstack_machines_model,
                    # Accept preseed file but do not allow 'accept_defaults' as nic
                    # selection may vary from machine to machine and is potentially
                    # destructive if it takes over an unintended nic.
                    manifest=manifest,
                )
            )
        plan.append(TerraformInitStep(microovn_tfhelper))
        plan.append(
            ReapplyMicroOVNTerraformPlanStep(
                client,
                microovn_tfhelper,
                jhelper,
                manifest,
                deployment.openstack_machines_model,
                deployment.get_ovn_manager(),
            )
        )

    plan.extend(
        [
            TerraformDemoInitStep(client, tfhelper),
            DemoSetup(client=client, tfhelper=tfhelper, answer_file=answer_file),
            UserOpenRCStep(
                client=client,
                tfhelper=tfhelper,
                auth_url=admin_credentials["OS_AUTH_URL"],
                auth_version=admin_credentials["OS_AUTH_VERSION"],
                cacert=admin_credentials.get("OS_CACERT"),
                openrc=openrc,
            ),
        ]
    )
    if network_settings is not None:
        plan.append(
            MarkBGPProviderStep(
                deployment,
                client,
                jhelper,
                network_nodes,
                next(iter(manifest.core.config.external_networks or {})),
                network_settings,
            )
        )

    results = run_plan(plan, console, show_hints)
    if network_settings and (result := results.get(MarkBGPProviderStep.__name__)):
        record_bgp_configuration(client, LOCAL_BGP_INTENT_KEY, network_settings, result)
    if message := get_step_message(results, MarkBGPProviderStep):
        console.print(message)
    dashboard_url = retrieve_dashboard_url(jhelper_keystone)
    console.print("The cloud has been configured for sample usage.")
    console.print(
        "You can start using the OpenStack client"
        f" or access the OpenStack dashboard at {dashboard_url}"
    )
