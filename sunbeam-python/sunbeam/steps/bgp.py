# SPDX-FileCopyrightText: 2026 - Canonical Ltd
# SPDX-License-Identifier: Apache-2.0

"""Register the OVN provider and the per-chassis fabric uplinks."""

import json
from typing import Protocol

import tenacity
from keystoneauth1.exceptions import ClientException
from openstack.connection import Connection
from openstack.exceptions import HttpException, SDKException

from sunbeam.clusterd.client import Client
from sunbeam.core.common import (
    BaseStep,
    Result,
    ResultType,
    StepContext,
    SunbeamException,
)
from sunbeam.core.deployment import Deployment
from sunbeam.core.juju import ActionFailedException, JujuHelper, UnitNotFoundException
from sunbeam.core.manifest import NEUTRON_OVN_BGP_OPTION, Manifest
from sunbeam.core.openstack import OPENSTACK_MODEL
from sunbeam.core.openstack_api import get_admin_connection
from sunbeam.provider.common.bgp import prepare_intent
from sunbeam.steps.configure import OpenstackNetworkAgentsUnitGetterMixin


class BGPNetworkSettings(Protocol):
    """Network-agent settings resolved before provider registration."""

    bgp_settings: dict[str, dict]


class ConfigureBGPIntentStep(BaseStep):
    """Enable BGP after deployment if provider networking has not been used."""

    def __init__(
        self,
        deployment: Deployment,
        client: Client,
        manifest: Manifest,
        jhelper: JujuHelper,
        keystone_helper: JujuHelper,
        *,
        state_key: str,
        provider: str,
        network_settings: BaseStep | None,
        allow_additions: bool = False,
    ):
        super().__init__("Validate BGP intent", "Validating BGP intent")
        self.deployment = deployment
        self.client = client
        self.manifest = manifest
        self.jhelper = jhelper
        self.keystone_helper = keystone_helper
        self.state_key = state_key
        self.provider = provider
        self.network_settings = network_settings
        self.allow_additions = allow_additions

    def run(self, context: StepContext) -> Result:
        """Check the requested intent and activate Neutron when enabling BGP."""
        try:
            prepare_intent(
                self.client,
                self.manifest,
                control_plane_exists=True,
                state_key=self.state_key,
                provider=self.provider,
                activate_existing=lambda: self._activate(context),
                allow_additions=self.allow_additions,
            )
        except (ValueError, SunbeamException, TimeoutError) as exc:
            return Result(ResultType.FAILED, str(exc))
        except (SDKException, ClientException, tenacity.RetryError):
            return Result(
                ResultType.FAILED,
                "Unable to verify provider networks or Neutron OVN BGP readiness. "
                "Check Neutron and retry 'sunbeam configure bgp'.",
            )
        return Result(ResultType.COMPLETED)

    def _activate(self, context: StepContext) -> None:
        if self.network_settings is None:
            raise ValueError("BGP requires at least one network node")
        result = self.network_settings.is_skip(context)
        if result.result_type != ResultType.COMPLETED:
            raise ValueError(result.message)

        with get_admin_connection(
            self.keystone_helper,
            self.deployment,
            region_name=self.deployment.get_region_name(),
        ) as connection:
            if not self._activation_config(connection):
                self.jhelper.set_app_config(
                    "neutron", OPENSTACK_MODEL, {NEUTRON_OVN_BGP_OPTION: True}
                )
                self.jhelper.wait_until_active(OPENSTACK_MODEL, apps=["neutron"])

            # Juju can report active before all Neutron workers have reloaded.
            retry = tenacity.Retrying(
                retry=tenacity.retry_if_result(lambda ready: not ready)
                | tenacity.retry_if_exception(
                    lambda error: (
                        isinstance(error, HttpException)
                        and error.status_code in {502, 503, 504}
                    )
                ),
                stop=tenacity.stop_after_delay(120),
                wait=tenacity.wait_fixed(5),
            )
            retry(
                lambda: any(
                    extension.alias == "ovn-bgp"
                    for extension in connection.network.extensions()
                )
            )

    def _activation_config(self, connection: Connection) -> bool:
        # The single-physnet BGP plan can replace existing mappings.
        for network in connection.network.networks():
            if (
                network.is_router_external
                or network.provider_physical_network
                or network.provider_network_type in {"flat", "vlan"}
                or any(
                    segment.get("provider:physical_network")
                    for segment in (network.segments or [])
                )
            ):
                raise ValueError(
                    f"Cannot enable BGP while Neutron has provider or external "
                    f"network {network.name or network.id!r}. Existing provider "
                    "networks require an explicit migration."
                )

        return neutron_bgp_enabled(self.jhelper)


def neutron_bgp_enabled(juju: JujuHelper) -> bool:
    """Read the Neutron charm's BGP setting."""
    config = juju.get_app_config("neutron", OPENSTACK_MODEL)
    if NEUTRON_OVN_BGP_OPTION not in config:
        raise ValueError(f"The deployed Neutron charm lacks {NEUTRON_OVN_BGP_OPTION}")
    return config[NEUTRON_OVN_BGP_OPTION] is True


class MarkBGPProviderStep(BaseStep, OpenstackNetworkAgentsUnitGetterMixin):
    """Register the provider switch and the participating nodes' BGP peering intent."""

    APP = "openstack-network-agents"

    def __init__(
        self,
        deployment: Deployment,
        client: Client,
        jhelper: JujuHelper,
        network_nodes: list[str],
        physnet: str,
        network_settings: BGPNetworkSettings,
    ):
        super().__init__("Set BGP provider network", "Registering BGP provider network")
        self.client = client
        self.jhelper = jhelper
        self.model = deployment.openstack_machines_model
        self.network_nodes = network_nodes
        self.physnet = physnet
        self.network_settings = network_settings

    def run(self, context: StepContext) -> Result:
        """Register the provider switch when its OVN topology is available."""
        if not self.network_nodes:
            return Result(ResultType.FAILED, "No network node can register BGP")
        nodes = sorted(self.network_nodes)
        failures = []
        for name in nodes:
            try:
                result = self.jhelper.run_action(
                    self.get_unit(name),
                    self.model,
                    "set-bgp-provider-network",
                    action_params={"physnet": self.physnet},
                )
            except (ActionFailedException, TimeoutError, UnitNotFoundException) as exc:
                failures.append(f"{name}: {exc}")
            else:
                break
        else:
            return Result(
                ResultType.FAILED,
                f"Unable to register the BGP provider network: {'; '.join(failures)}",
            )
        status = result.get("provider-status")
        if status == "pending":
            return Result(
                ResultType.SKIPPED,
                "BGP provider registration is pending. Rerun "
                "'sunbeam configure bgp' after the flat provider network "
                f"on {self.physnet!r} is ready.",
            )
        if status != "registered":
            return Result(
                ResultType.FAILED, "Unexpected BGP provider registration result"
            )
        for registered, name in enumerate(nodes):
            self.update_status(context, f"registering BGP peering on {name}")
            progress = f"({registered}/{len(nodes)} nodes registered)"
            settings = self.network_settings.bgp_settings.get(name)
            if not settings:
                return Result(
                    ResultType.FAILED,
                    f"Missing BGP uplink settings for {name} {progress}",
                )
            try:
                mode = (
                    "bridge-peering"
                    if settings.get("peering-mode") == "numbered"
                    else "attach"
                )
                status = self._register_peering(self.get_unit(name), settings, mode)
            except (ActionFailedException, TimeoutError, UnitNotFoundException) as exc:
                return Result(
                    ResultType.FAILED,
                    f"Unable to register BGP peering on {name} {progress}: {exc}",
                )
            if status == "pending":
                return Result(
                    ResultType.FAILED,
                    f"Neutron BGP uplink ports on {name} are pending {progress}. Rerun "
                    "'sunbeam configure bgp' after the ports are ready.",
                )
            if status != "registered":
                return Result(
                    ResultType.FAILED,
                    f"Unexpected BGP peering result from {name} {progress}",
                )
        return Result(ResultType.COMPLETED)

    @tenacity.retry(
        stop=tenacity.stop_after_attempt(8),
        wait=tenacity.wait_fixed(5),
        retry=tenacity.retry_if_result(lambda status: status == "pending"),
        retry_error_callback=lambda _: "pending",
    )
    def _register_peering(self, unit: str, settings: dict, mode: str) -> str | None:
        result = self.jhelper.run_action(
            unit,
            self.model,
            f"set-bgp-{mode}",
            action_params={"bgp-bridge-config": json.dumps(settings)},
        )
        return result.get(f"{mode}-status")
