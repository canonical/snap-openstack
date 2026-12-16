# SPDX-FileCopyrightText: 2024 - Canonical Ltd
# SPDX-License-Identifier: Apache-2.0

import logging
from pathlib import Path

import click
from packaging.version import Version
from rich.console import Console

from sunbeam.core.common import BaseStep, run_plan
from sunbeam.core.deployment import Deployment, Networks
from sunbeam.core.juju import JujuHelper
from sunbeam.core.manifest import (
    AddManifestStep,
    CharmManifest,
    FeatureConfig,
    SoftwareConfig,
    TerraformManifest,
)
from sunbeam.core.openstack import OPENSTACK_MODEL
from sunbeam.core.terraform import TerraformInitStep
from sunbeam.features.interface.v1.openstack import (
    DisableOpenStackApplicationStep,
    EnableOpenStackApplicationStep,
    OpenStackControlPlaneFeature,
    TerraformPlanLocation,
)
from sunbeam.provider.maas.client import MaasClient
from sunbeam.provider.maas.deployment import is_maas_deployment
from sunbeam.provider.maas.steps import MaasCreateLoadBalancerIPPoolsStep
from sunbeam.steps.hypervisor import ReapplyHypervisorTerraformPlanStep
from sunbeam.steps.juju import RemoveSaasApplicationsStep
from sunbeam.steps.k8s import (
    EnsureCiliumDeviceByHostStep,
    EnsureL2AdvertisementByHostStep,
)
from sunbeam.steps.openstack import ValidateInfraAppsStep
from sunbeam.utils import click_option_show_hints, pass_method_obj
from sunbeam.versions import CONSUL_CHANNEL, OPENSTACK_CHANNEL

from . import consul

console = Console()
LOG = logging.getLogger(__name__)


class InstanceRecoveryFeature(OpenStackControlPlaneFeature):
    version = Version("0.0.1")

    name = "instance-recovery"
    tf_plan_location = TerraformPlanLocation.SUNBEAM_TERRAFORM_REPO
    tf_plan_consul_client = "consul-client-plan"

    def default_software_overrides(self) -> SoftwareConfig:
        """Feature software configuration."""
        return SoftwareConfig(
            charms={
                "consul-k8s": CharmManifest(channel=CONSUL_CHANNEL),
                "consul-client": CharmManifest(channel=CONSUL_CHANNEL),
                "masakari-k8s": CharmManifest(channel=OPENSTACK_CHANNEL),
            },
            terraform={
                self.tf_plan_consul_client: TerraformManifest(
                    source=Path(__file__).parent / "etc" / "deploy-consul-client"
                ),
            },
        )

    def manifest_attributes_tfvar_map(self) -> dict:
        """Manifest attributes terraformvars map."""
        return {
            self.tfplan: {
                "charms": {
                    "masakari-k8s": {
                        "channel": "masakari-channel",
                        "revision": "masakari-revision",
                        "config": "masakari-config",
                    },
                    "consul-k8s": {
                        "channel": "consul-channel",
                        "revision": "consul-revision",
                        "config": "consul-config",
                        "config-map": "consul-config-map",
                    },
                }
            },
            self.tf_plan_consul_client: {
                "charms": {
                    "consul-client": {
                        "channel": "consul-channel",
                        "revision": "consul-revision",
                        "config": "consul-config",
                        "config-map": "consul-config-map",
                    }
                }
            },
        }

    def pre_enable(
        self, deployment: Deployment, config: FeatureConfig, show_hints: bool
    ) -> None:
        """Handler to perform tasks before enabling the feature."""
        if self.get_cluster_topology(deployment) == "single":
            click.echo("WARNING: This feature is meant for multi-node deployment only.")

        super().pre_enable(deployment, config, show_hints)

    def _consul_client_plan(
        self, deployment: Deployment, jhelper: JujuHelper
    ) -> list[BaseStep]:
        tfhelper = deployment.get_tfhelper(self.tf_plan_consul_client)
        return [
            TerraformInitStep(tfhelper),
            consul.DeployConsulClientStep(
                deployment,
                tfhelper,
                deployment.get_tfhelper(self.tfplan),
                jhelper,
                self.manifest,
            ),
        ]

    def upgrade_hook(
        self,
        deployment: Deployment,
        upgrade_release: bool = False,
        show_hints: bool = False,
    ) -> None:
        """Reapply the Consul client plan during an in-channel refresh."""
        if upgrade_release:
            return
        jhelper = JujuHelper(deployment.juju_controller)
        run_plan(self._consul_client_plan(deployment, jhelper), console, show_hints)

    def run_enable_plans(
        self, deployment: Deployment, config: FeatureConfig, show_hints: bool
    ) -> None:
        """Run plans to enable consul and instance recovery features."""
        tfhelper = deployment.get_tfhelper(self.tfplan)
        tfhelper_openstack = deployment.get_tfhelper("openstack-plan")
        tfhelper_hypervisor = deployment.get_tfhelper("hypervisor-plan")
        jhelper = JujuHelper(deployment.juju_controller)

        # This feature reapplys the openstack plan: make sure that apply
        # would not change an INFRA_APP (mysql, vault, traefik), and only
        # then store the user manifest in the database.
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

        plan1: list[BaseStep] = []
        if self.user_manifest:
            plan1.append(AddManifestStep(deployment, self.user_manifest))
        plan1.extend(
            [
                TerraformInitStep(tfhelper),
                EnableOpenStackApplicationStep(
                    deployment, config, tfhelper, jhelper, self
                ),
            ]
        )
        run_plan(plan1, console, show_hints)

        plan2: list[BaseStep] = []
        if is_maas_deployment(deployment):
            message = (
                "Detected MAAS deployment, adding consul storage LoadBalancer patching "
                "steps"
            )
            LOG.debug(message)
            client = deployment.get_client()
            maas_client = MaasClient.from_deployment(deployment)
            plan2.extend(
                [
                    MaasCreateLoadBalancerIPPoolsStep(deployment, client, maas_client),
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
                        Networks.PUBLIC,
                        deployment.public_ip_pool,
                        optional_if_pool_missing=True,
                        remove_legacy=True,
                    ),
                    EnsureL2AdvertisementByHostStep(
                        deployment,
                        client,
                        jhelper,
                        deployment.openstack_machines_model,
                        Networks.STORAGE,
                        deployment.storage_ip_pool,
                        optional_if_pool_missing=True,
                        remove_legacy=True,
                    ),
                    consul.PatchConsulStorageLoadBalancerIPPoolStep(
                        client,
                        deployment.storage_ip_pool,
                        ignore_errors=True,
                    ),
                    consul.PatchConsulStorageLoadBalancerIPStep(
                        client,
                        pool_name=deployment.storage_ip_pool,
                        ignore_errors=True,
                    ),
                ]
            )
        plan2.extend(self._consul_client_plan(deployment, jhelper))
        run_plan(plan2, console, show_hints)

        openstack_tf_output = tfhelper_openstack.output()
        extra_tfvars = {
            "masakari-offer-url": openstack_tf_output.get("masakari-offer-url")
        }
        plan3: list[BaseStep] = []
        plan3.extend(
            [
                TerraformInitStep(tfhelper_hypervisor),
                ReapplyHypervisorTerraformPlanStep(
                    deployment.get_client(),
                    tfhelper_hypervisor,
                    jhelper,
                    self.manifest,
                    deployment.openstack_machines_model,
                    extra_tfvars=extra_tfvars,
                ),
            ]
        )
        run_plan(plan3, console, show_hints)
        click.echo(f"OpenStack {self.display_name} application enabled.")

    def run_disable_plans(self, deployment: Deployment, show_hints: bool) -> None:
        """Run plans to disable the consul and instance recovery features."""
        tfhelper = deployment.get_tfhelper(self.tfplan)
        tfhelper_hypervisor = deployment.get_tfhelper("hypervisor-plan")
        tfhelper_consul_client = deployment.get_tfhelper(self.tf_plan_consul_client)
        jhelper = JujuHelper(deployment.juju_controller)
        extra_tfvars = {"masakari-offer-url": None}

        # This feature reapplys the openstack plan when disabling the
        # Masakari application: validate INFRA_APPS before the teardown
        # steps (hypervisor reapply, SAAS removal, consul removal) so a
        # drift manifest cannot leave the feature half-disabled.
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

        plan = [
            TerraformInitStep(tfhelper_hypervisor),
            ReapplyHypervisorTerraformPlanStep(
                deployment.get_client(),
                tfhelper_hypervisor,
                jhelper,
                self.manifest,
                deployment.openstack_machines_model,
                extra_tfvars=extra_tfvars,
            ),
            RemoveSaasApplicationsStep(
                jhelper,
                deployment.openstack_machines_model,
                OPENSTACK_MODEL,
                saas_apps_to_delete=self.set_application_names(deployment),
            ),
            TerraformInitStep(tfhelper_consul_client),
            consul.RemoveConsulClientStep(deployment, tfhelper_consul_client, jhelper),
            TerraformInitStep(tfhelper),
            DisableOpenStackApplicationStep(deployment, tfhelper, jhelper, self),
        ]

        run_plan(plan, console, show_hints)

        click.echo(f"OpenStack {self.display_name} application disabled.")

    def set_application_names(self, deployment: Deployment) -> list:
        """Application names handled by the terraform plan."""
        instance_recovery_apps = consul.ConsulFeature.set_application_names(deployment)
        masakari_apps = ["masakari", "masakari-mysql-router"]
        if self.get_database_topology(deployment) == "multi":
            masakari_apps.append("masakari-mysql")
        instance_recovery_apps.extend(masakari_apps)

        return instance_recovery_apps

    def set_tfvars_on_enable(
        self, deployment: Deployment, config: FeatureConfig
    ) -> dict:
        """Set terraform variables to enable the application."""
        tfvars = consul.ConsulFeature.set_tfvars_on_enable(
            deployment=deployment, config=config, manifest=self.manifest
        )
        tfvars.update({"enable-masakari": True})

        return tfvars

    def set_tfvars_on_disable(self, deployment: Deployment) -> dict:
        """Set terraform variables to disable the application."""
        return {
            "enable-consul-management": False,
            "enable-consul-tenant": False,
            "enable-consul-storage": False,
            "enable-masakari": False,
        }

    def set_tfvars_on_resize(
        self, deployment: Deployment, config: FeatureConfig
    ) -> dict:
        """Set terraform variables to resize the application."""
        return {}

    def get_database_charm_processes(self) -> dict[str, dict[str, int]]:
        """Returns the database processes accessing this service."""
        return {
            "masakari": {"masakari-k8s": 8},
        }

    @click.command()
    @click_option_show_hints
    @pass_method_obj
    def enable_cmd(self, deployment: Deployment, show_hints: bool) -> None:
        """Enable OpenStack Instance Recovery service."""
        self.enable_feature(deployment, FeatureConfig(), show_hints)

    @click.command()
    @click_option_show_hints
    @pass_method_obj
    def disable_cmd(self, deployment: Deployment, show_hints: bool) -> None:
        """Disable OpenStack Instance Recovery service."""
        self.disable_feature(deployment, show_hints)
