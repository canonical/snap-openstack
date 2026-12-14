# SPDX-FileCopyrightText: 2023 - Canonical Ltd
# SPDX-License-Identifier: Apache-2.0

import logging
from typing import Any

from sunbeam import versions
from sunbeam.clusterd.client import Client
from sunbeam.core.common import Result, ResultType, Role, StepContext
from sunbeam.core.deployment import Deployment, Networks
from sunbeam.core.juju import JujuException, JujuHelper, JujuWaitException
from sunbeam.core.manifest import CharmManifest, Manifest
from sunbeam.core.steps import (
    DeployMachineApplicationStep,
    DestroyMachineApplicationStep,
    RemoveMachineUnitsStep,
)
from sunbeam.core.terraform import TerraformHelper
from sunbeam.steps.chrony import APPLICATION as CHRONY_CLIENT_APPLICATION
from sunbeam.steps.chrony import (
    CHRONY_CLIENT_APP_TIMEOUT,
    RECOVERY_HINT,
    chrony_ntp_sources,
)

LOG = logging.getLogger(__name__)
CONFIG_KEY = "TerraformVarsSunbeamMachine"
APPLICATION = "sunbeam-machine"
SUNBEAM_MACHINE_APP_TIMEOUT = 1800  # 30 minutes, deploys multiple units in parallel
SUNBEAM_MACHINE_UNIT_TIMEOUT = (
    1800  # 30 minutes, adding / removing units, can be multiple units in parallel
)
EPA_ORCHESTRATOR_APPLICATION = "epa-orchestrator"
SUNBEAM_MACHINE_ROLES = (
    Role.CONTROL,
    Role.COMPUTE,
    Role.STORAGE,
    Role.REGION_CONTROLLER,
)
SUBORDINATE_APPLICATIONS = [EPA_ORCHESTRATOR_APPLICATION, CHRONY_CLIENT_APPLICATION]


class DeploySunbeamMachineApplicationStep(DeployMachineApplicationStep):
    """Deploy openstack-hyervisor application using Terraform cloud."""

    uses_target_charm_base = True

    def __init__(
        self,
        deployment: Deployment,
        client: Client,
        tfhelper: TerraformHelper,
        jhelper: JujuHelper,
        manifest: Manifest,
        model: str,
        proxy_settings: dict = {},
    ):
        super().__init__(
            deployment,
            client,
            tfhelper,
            jhelper,
            manifest,
            CONFIG_KEY,
            APPLICATION,
            model,
            list(SUNBEAM_MACHINE_ROLES),
            "Deploy sunbeam-machine",
            "Deploying Sunbeam Machine",
        )
        self.proxy_settings = proxy_settings

    def get_application_timeout(self) -> int:
        """Return application timeout."""
        return SUNBEAM_MACHINE_APP_TIMEOUT

    def run(self, context: StepContext) -> Result:
        """Deploy sunbeam-machine, then wait for its chrony-client subordinate.

        Terraform returns once the juju-info relation exists, while the
        chrony-client units may still be installing or end up blocked. Waiting
        for sunbeam-machine alone would report success in that case.
        """
        result = super().run(context)
        if result.result_type != ResultType.COMPLETED or not self.wait_for_readiness:
            return result
        return self._wait_for_chrony_client()

    def _wait_for_chrony_client(self) -> Result:
        try:
            principal = self.jhelper.get_application(self.application, self.model)
        except JujuException as e:
            return Result(ResultType.FAILED, str(e))
        if not principal.units:
            # No principal units: Juju creates no subordinate units to wait for.
            LOG.debug("No %s units, not waiting for chrony-client", self.application)
            return Result(ResultType.COMPLETED)
        try:
            self.jhelper.wait_application_ready(
                CHRONY_CLIENT_APPLICATION,
                self.model,
                accepted_status=["active"],
                timeout=CHRONY_CLIENT_APP_TIMEOUT,
            )
        except (JujuWaitException, TimeoutError) as e:
            LOG.warning("chrony-client is not ready in %s: %r", self.model, e)
            return Result(
                ResultType.FAILED, f"chrony-client is not ready: {e}. {RECOVERY_HINT}"
            )
        return Result(ResultType.COMPLETED)

    def extra_tfvars(self) -> dict:
        """Extra terraform vars to pass to terraform apply."""
        tfvars: dict[str, Any] = {
            "endpoint_bindings": [
                {"space": self.deployment.get_space(Networks.MANAGEMENT)},
                {
                    "endpoint": "sunbeam-machine",
                    "space": self.deployment.get_space(Networks.INTERNAL),
                },
            ],
            "charm_config": {
                "http_proxy": self.proxy_settings.get("HTTP_PROXY", ""),
                "https_proxy": self.proxy_settings.get("HTTPS_PROXY", ""),
                "no_proxy": self.proxy_settings.get("NO_PROXY", ""),
            },
            "charm_epa_orchestrator_config": {
                "snap-channel": versions.OPENSTACK_CHANNEL
            },
            # Always passed: None clears a previous ntp-servers override, even
            # when other chrony-client charm config is set in the manifest, so
            # the charm falls back to its Ubuntu default sources.
            "chrony_ntp_sources": chrony_ntp_sources(self.manifest),
        }

        epa_charm_manifest: CharmManifest | None = (
            self.manifest.core.software.charms.get(EPA_ORCHESTRATOR_APPLICATION)
        )
        if epa_charm_manifest and epa_charm_manifest.config:
            tfvars["charm_epa_orchestrator_config"].update(epa_charm_manifest.config)

        return tfvars


class RemoveSunbeamMachineUnitsStep(RemoveMachineUnitsStep):
    """Remove Sunbeam machine Unit."""

    def __init__(
        self, client: Client, names: list[str] | str, jhelper: JujuHelper, model: str
    ):
        super().__init__(
            client,
            names,
            jhelper,
            CONFIG_KEY,
            APPLICATION,
            model,
            "Remove sunbeam-machine unit",
            f"Removing sunbeam-machine unit from machine(s) {names}",
        )

    def get_unit_timeout(self) -> int:
        """Return unit timeout in seconds."""
        return SUNBEAM_MACHINE_UNIT_TIMEOUT


class DestroySunbeamMachineApplicationStep(DestroyMachineApplicationStep):
    """Destroy Sunbeam Machine application using Terraform."""

    def __init__(
        self,
        client: Client,
        tfhelper: TerraformHelper,
        jhelper: JujuHelper,
        manifest: Manifest,
        model: str,
    ):
        super().__init__(
            client,
            tfhelper,
            jhelper,
            manifest,
            CONFIG_KEY,
            [*SUBORDINATE_APPLICATIONS, APPLICATION],
            model,
            "Destroy Sunbeam Machine",
            "Destroying Sunbeam Machine",
        )

    def get_application_timeout(self) -> int:
        """Return application timeout in seconds."""
        return SUNBEAM_MACHINE_APP_TIMEOUT
