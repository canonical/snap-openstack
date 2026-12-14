# SPDX-FileCopyrightText: 2024 - Canonical Ltd
# SPDX-License-Identifier: Apache-2.0

import ast
import builtins
import collections
import copy
import ipaddress
import json
import logging
import re
import shutil
import ssl
import textwrap
import typing
from datetime import datetime
from pathlib import Path
from typing import Sequence, Tuple

import click
import tenacity
from aiohttp import ClientError
from rich.console import Console
from rich.status import Status
from snaphelpers import Snap

import sunbeam.core.questions
import sunbeam.provider.maas.client as maas_client
import sunbeam.provider.maas.deployment as maas_deployment
import sunbeam.steps.k8s as k8s
import sunbeam.steps.microceph as microceph
import sunbeam.utils as sunbeam_utils
from sunbeam.clusterd.client import Client
from sunbeam.clusterd.service import NodeNotExistInClusterException
from sunbeam.commands.configure import (
    PCI_CONFIG_SECTION,
    BaseConfigDPDKStep,
)
from sunbeam.core.checks import Check, DiagnosticsCheck, DiagnosticsResult
from sunbeam.core.common import (
    RAM_4_GB_IN_MB,
    RAM_32_GB_IN_MB,
    BaseStep,
    Result,
    ResultType,
    StepContext,
    SunbeamException,
    parse_ip_range,
)
from sunbeam.core.deployment import CertPair, Networks
from sunbeam.core.deployments import DeploymentsConfig
from sunbeam.core.juju import (
    ActionFailedException,
    JujuHelper,
    JujuSecretNotFound,
    JujuStepHelper,
    LeaderNotFoundException,
    UnitNotFoundException,
)
from sunbeam.core.manifest import Manifest
from sunbeam.core.ovn import OvnManager
from sunbeam.core.steps import CreateLoadBalancerIPPoolsStep
from sunbeam.core.terraform import TerraformHelper
from sunbeam.lazy import LazyImport
from sunbeam.provider.common import nic_utils
from sunbeam.provider.maas.bgp import bridge_settings, resolve_maas_bridges
from sunbeam.steps import clusterd
from sunbeam.steps.bgp import MarkBGPProviderStep
from sunbeam.steps.cluster_status import ClusterStatusStep
from sunbeam.steps.clusterd import APPLICATION as CLUSTERD_APPLICATION
from sunbeam.steps.configure import (
    BaseUserQuestions,
    OpenstackNetworkAgentsUnitGetterMixin,
    SetExternalNetworkUnitsOptionsStep,
)
from sunbeam.steps.juju import (
    JUJU_CONTROLLER_CHARM,
    BootstrapJujuStep,
    ControllerNotFoundException,
    SaveControllerStep,
    ScaleJujuStep,
)
from sunbeam.steps.openstack import EndpointsConfigurationStep
from sunbeam.steps.sunbeam_machine import SUNBEAM_MACHINE_ROLES
from sunbeam.versions import MAAS_DEFAULT_BASE, SUPPORTED_RELEASE_BASES

if typing.TYPE_CHECKING:
    from maas.client import bones  # type: ignore [import-untyped]
else:
    bones = LazyImport("maas.client.bones")

LOG = logging.getLogger(__name__)
console = Console()

ROLES_NEEDED_ERROR = f"""A machine needs roles to be a part of an openstack deployment.
Available roles are: {maas_deployment.RoleTags.enabled_values()}.
Roles can be assigned to a machine by applying tags in MAAS.
More on assigning tags: https://maas.io/docs/how-to-use-machine-tags
"""
MACHINE_DEPLOY_TIMEOUT = 3600
# "amd64" is the Debian/MAAS name for x86_64.
DEFAULT_ARCHITECTURE = "amd64"


def _node_deploy_order_key(node: dict) -> tuple:
    """Sort key: non-DPU nodes before DPU nodes, then by hostname."""
    return (node.get("is_dpu", False), node.get("name", ""))


def _partition_nodes_by_dpu(nodes: list[dict]) -> tuple[list[dict], list[dict]]:
    """Split nodes into non-DPU and DPU groups, each sorted for stable deploy."""
    non_dpu = sorted(
        (n for n in nodes if not n.get("is_dpu", False)),
        key=lambda x: x["name"],
    )
    dpu = sorted(
        (n for n in nodes if n.get("is_dpu", False)),
        key=lambda x: x["name"],
    )
    return non_dpu, dpu


def _node_matches_juju_machine(node: dict, machine) -> bool:
    """Return True if a clusterd node corresponds to a Juju machine.

    Custom DPU images may report a template hostname (e.g. packer-ubuntu)
    while clusterd stores the MAAS hostname. Fall back to system ID and
    Juju display name when hostnames differ.
    """
    if node["name"] == machine.hostname:
        return True
    systemid = node.get("systemid") or ""
    if systemid and systemid == machine.instance_id:
        return True
    display_name = getattr(machine, "display_name", None)
    return bool(display_name and node["name"] == display_name)


class AddMaasDeployment(BaseStep):
    """Perform various checks and add MAAS-backed deployment."""

    def __init__(
        self,
        deployments_config: DeploymentsConfig,
        deployment: maas_deployment.MaasDeployment,
    ) -> None:
        super().__init__(
            "Add MAAS-backed deployment",
            "Adding MAAS-backed deployment for OpenStack usage",
        )
        self.deployments_config = deployments_config
        self.deployment = deployment

    def is_skip(self, context: StepContext) -> Result:
        """Check if deployment is already added."""
        try:
            self.deployments_config.get_deployment(self.deployment.name)
            return Result(
                ResultType.FAILED, f"Deployment {self.deployment.name} already exists."
            )
        except ValueError:
            pass

        current_deployments = set()
        for deployment in self.deployments_config.deployments:
            if maas_deployment.is_maas_deployment(deployment):
                current_deployments.add(
                    (
                        deployment.url,
                        deployment.resource_tag,
                    )
                )

        if (self.deployment.url, self.deployment.resource_tag) in current_deployments:
            return Result(
                ResultType.FAILED,
                "Deployment with same url and resource tag already exists.",
            )

        return Result(ResultType.COMPLETED)

    def run(self, context: StepContext) -> Result:
        """Check MAAS is working, write to local configuration."""
        try:
            client = maas_client.MaasClient(self.deployment.url, self.deployment.token)
            client.ensure_tag(self.deployment.resource_tag)
        except ValueError as e:
            LOG.debug("Failed to connect to maas", exc_info=True)
            return Result(ResultType.FAILED, str(e))
        except bones.CallError as e:
            if e.status == 401:
                LOG.debug("Unauthorized", exc_info=True)
                return Result(
                    ResultType.FAILED,
                    "Unauthorized, check your api token has necessary permissions.",
                )
            LOG.debug("Unknown error", exc_info=True)
            return Result(ResultType.FAILED, f"Unknown error, {e}")
        except Exception as e:
            match type(e.__cause__):
                case builtins.ConnectionRefusedError:
                    LOG.debug("Connection refused", exc_info=True)
                    return Result(
                        ResultType.FAILED, "Connection refused, is the url correct?"
                    )
                case ssl.SSLError:
                    LOG.debug("SSL error", exc_info=True)
                    return Result(
                        ResultType.FAILED, "SSL error, failed to connect to remote."
                    )
            LOG.info("Exception info", exc_info=True)
            return Result(ResultType.FAILED, str(e))

        spaces = {
            space
            for space in self.deployment.network_mapping.values()
            if space is not None
        }
        if len(spaces) > 0:
            try:
                maas_spaces = maas_client.list_spaces(client)
            except ValueError as e:
                LOG.debug("Failed to list spaces", exc_info=True)
                return Result(ResultType.FAILED, str(e))
            maas_unique_spaces: set[str] = {
                maas_space["name"] for maas_space in maas_spaces
            }
            difference = spaces.difference(maas_unique_spaces)
            if len(difference) > 0:
                return Result(
                    ResultType.FAILED,
                    f"Spaces {', '.join(difference)} not found in MAAS.",
                )

        if (
            self.deployment.juju_controller is None
            and self.deployment.juju_account is not None
        ):
            return Result(
                ResultType.FAILED,
                "Juju account configured, but Juju Controller not configured.",
            )

        if (
            self.deployment.juju_controller is not None
            and self.deployment.juju_account is None
        ):
            return Result(
                ResultType.FAILED,
                "Juju Controller configured, but Juju account not configured.",
            )

        if (
            self.deployment.juju_account is not None
            and self.deployment.juju_controller is not None
        ):
            jhelper = JujuHelper(self.deployment.juju_controller)
            try:
                jhelper.models()
            except Exception as e:
                LOG.debug("Failed to list models", exc_info=True)
                return Result(ResultType.FAILED, str(e))

        self.deployments_config.add_deployment(self.deployment)
        return Result(ResultType.COMPLETED)


class MachineRolesCheck(DiagnosticsCheck):
    """Check machine has roles assigned."""

    def __init__(self, machine: dict):
        super().__init__(
            "Role check",
            "Checking roles",
        )
        self.machine = machine

    def run(self) -> DiagnosticsResult:
        """List machines roles, fail if machine is missing roles."""
        super().run
        assigned_roles = self.machine["roles"]
        LOG.debug(
            "Machine %r assigned roles: %r", self.machine["hostname"], assigned_roles
        )
        if not assigned_roles:
            return DiagnosticsResult.fail(
                self.name,
                "machine has no role assigned.",
                diagnostics=ROLES_NEEDED_ERROR,
                machine=self.machine["hostname"],
            )

        return DiagnosticsResult.success(
            self.name,
            ", ".join(self.machine["roles"]),
            machine=self.machine["hostname"],
        )


class MachineNetworkCheck(DiagnosticsCheck):
    """Check machine has the right networks assigned."""

    def __init__(self, deployment: maas_deployment.MaasDeployment, machine: dict):
        super().__init__(
            "Network check",
            "Checking networks",
        )
        self.deployment = deployment
        self.machine = machine

    def run(self) -> DiagnosticsResult:
        """Check machine has access to required networks."""
        network_to_space_mapping = maas_client.get_network_mapping(self.deployment)
        spaces = network_to_space_mapping.values()
        if len(spaces) != len(Networks.values()) or not all(spaces):
            return DiagnosticsResult.fail(
                self.name,
                "network mapping is incomplete",
                diagnostics=textwrap.dedent(
                    """\
                    A complete map of networks to spaces is required to proceed.
                    Complete network mapping to using `sunbeam deployment space map...`.
                    """
                ),
                machine=self.machine["hostname"],
            )
        assigned_roles = self.machine["roles"]
        LOG.debug(
            "Machine %r assigned roles: %r", self.machine["hostname"], assigned_roles
        )
        if not assigned_roles:
            return DiagnosticsResult.fail(
                self.name,
                "machine has no role assigned",
                diagnostics=ROLES_NEEDED_ERROR,
                machine=self.machine["hostname"],
            )
        assigned_spaces = self.machine["spaces"]
        LOG.debug(
            "Machine %r assigned spaces: %r", self.machine["hostname"], assigned_spaces
        )
        required_networks: set[Networks] = set()
        for role in assigned_roles:
            required_networks.update(
                maas_deployment.ROLE_NETWORK_MAPPING[maas_deployment.RoleTags(role)]
            )
        LOG.debug(
            "Machine %r required networks: %r",
            self.machine["hostname"],
            required_networks,
        )
        required_spaces: set[str] = set()
        missing_spaces: set[str] = set()
        for network in required_networks:
            corresponding_space = network_to_space_mapping[network.value]
            if not corresponding_space:
                LOG.debug("Network %r has no corresponding space", network.value)
                continue
            required_spaces.add(corresponding_space)
            if corresponding_space and corresponding_space not in assigned_spaces:
                missing_spaces.add(corresponding_space)
        LOG.debug(
            "Machine %r missing spaces: %r", self.machine["hostname"], missing_spaces
        )
        if not assigned_spaces or missing_spaces:
            return DiagnosticsResult.fail(
                self.name,
                f"missing {', '.join(missing_spaces)}",
                diagnostics=textwrap.dedent(
                    f"""\
                    A machine needs to be in spaces to be a part of an openstack
                    deployment. Given machine has roles: {", ".join(assigned_roles)},
                    and therefore needs to be a part of the following spaces:
                    {", ".join(required_spaces)}."""
                ),
                machine=self.machine["hostname"],
            )
        return DiagnosticsResult.success(
            self.name,
            ", ".join(assigned_spaces),
            machine=self.machine["hostname"],
        )


class MachineStorageCheck(DiagnosticsCheck):
    """Check machine has storage assigned if required."""

    def __init__(self, machine: dict):
        super().__init__(
            "Storage check",
            "Checking storage",
        )
        self.machine = machine

    def run(self) -> DiagnosticsResult:
        """Check machine has storage assigned if required."""
        assigned_roles = self.machine["roles"]
        LOG.debug(
            "Machine %r assigned roles: %r", self.machine["hostname"], assigned_roles
        )
        if not assigned_roles:
            return DiagnosticsResult.fail(
                self.name,
                "machine has no role assigned.",
                ROLES_NEEDED_ERROR,
                machine=self.machine["hostname"],
            )
        if maas_deployment.RoleTags.STORAGE.value not in assigned_roles:
            self.message = "not a storage node."
            return DiagnosticsResult.success(
                self.name,
                self.message,
                machine=self.machine["hostname"],
            )
        # TODO(gboutry): check number of storage ?
        ceph_storage = self.machine["storage"].get(
            maas_deployment.StorageTags.CEPH.value, []
        )
        if len(ceph_storage) < 1:
            return DiagnosticsResult.fail(
                self.name,
                "storage node has no ceph storage",
                textwrap.dedent(
                    f"""\
                    A storage node needs to have ceph storage to be a part of
                    an openstack deployment. Either add ceph storage to the
                    machine or remove the storage role. Add the tag
                    `{maas_deployment.StorageTags.CEPH.value}` to the storage device in\
                     MAAS.
                    More on assigning tags:
                    https://maas.io/docs/how-to-use-storage-tags"""
                ),
                machine=self.machine["hostname"],
            )
        return DiagnosticsResult.success(
            self.name,
            ", ".join(
                f"{tag}({len(devices)})"
                for tag, devices in self.machine["storage"].items()
            ),
            machine=self.machine["hostname"],
        )


class MachineComputeNicCheck(DiagnosticsCheck):
    """Check machine has a neutron-tagged nic assigned if required."""

    NEUTRON_TAG_PREFIX = "neutron:"

    def __init__(self, machine: dict):
        super().__init__(
            "Compute Nic check",
            "Checking compute nic",
        )
        self.machine = machine

    def _has_neutron_nic(self) -> bool:
        """Check if any NIC has a tag starting with 'neutron:'."""
        for nic in self.machine["nics"]:
            for tag in nic["tags"]:
                if tag.startswith(self.NEUTRON_TAG_PREFIX):
                    return True
        return False

    def run(self) -> DiagnosticsResult:
        """Check machine has neutron nic if required."""
        assigned_roles = self.machine["roles"]
        LOG.debug(
            "Machine %r assigned roles: %r", self.machine["hostname"], assigned_roles
        )
        if not assigned_roles:
            return DiagnosticsResult.fail(
                self.name,
                "machine has no role assigned.",
                ROLES_NEEDED_ERROR,
                machine=self.machine["hostname"],
            )

        is_network_node = maas_deployment.RoleTags.NETWORK.value in assigned_roles
        needs_neutron_nic = is_network_node

        has_nic = self._has_neutron_nic()

        if not needs_neutron_nic and has_nic:
            return DiagnosticsResult.warn(
                self.name,
                "machine has a neutron-tagged NIC but does not have"
                " the network role; NIC will be ignored.",
                machine=self.machine["hostname"],
            )

        if not needs_neutron_nic:
            return DiagnosticsResult.success(
                self.name,
                "neutron NIC not required for this role.",
                machine=self.machine["hostname"],
            )

        if has_nic:
            return DiagnosticsResult.success(
                self.name,
                "neutron NIC found",
                machine=self.machine["hostname"],
            )

        return DiagnosticsResult.fail(
            self.name,
            "no neutron NIC found",
            textwrap.dedent(
                f"""\
                Tag a dedicated uplink or a MAAS-owned Open vSwitch bridge
                with '{self.NEUTRON_TAG_PREFIX}<physnet>' """
                f"""(e.g. {self.NEUTRON_TAG_PREFIX}physnet1),
                or remove the network role.
                More on assigning tags: https://maas.io/docs/how-to-use-network-tags
                """
            ),
            machine=self.machine["hostname"],
        )


class MachineRootDiskCheck(DiagnosticsCheck):
    """Check machine's root disk is a SSD and is large enough."""

    def __init__(self, machine: dict):
        super().__init__(
            "Root disk check",
            "Checking root disk",
        )
        self.machine = machine

    def run(self) -> DiagnosticsResult:
        """Check machine's root disk is a SSD and is large enough."""
        root_disk = self.machine.get("root_disk")

        if root_disk is None:
            return DiagnosticsResult.fail(
                self.name,
                "could not determine root disk",
                "A machine needs to have a root disk to be a"
                " part of an openstack deployment.",
                machine=self.machine["hostname"],
            )

        root_partition = root_disk.get("root_partition")
        if root_partition is None:
            return DiagnosticsResult.fail(
                self.name,
                "could not determine root partition",
                "A machine needs to have a root partition to be a"
                " part of an openstack deployment.",
                machine=self.machine["hostname"],
            )

        physical_devices = root_disk.get("physical_blockdevices", ())
        virtual_device = root_disk.get("virtual_blockdevice")
        if not physical_devices:
            if virtual_device:
                disk_msg = "Detected root disk to be a virtual device."
            else:
                disk_msg = "Could not deternine root disk to be a physical device."
            return DiagnosticsResult.warn(
                self.name,
                "could not determine physical devices",
                disk_msg
                + " A machine root disk needs to be be backed by physical devices"
                " be a part of an openstack deployment.",
                machine=self.machine["hostname"],
            )

        if any("ssd" not in device.get("tags", ()) for device in physical_devices):
            if virtual_device:
                disk_msg = (
                    "Detected root disk to be a virtual device backed by"
                    " physical devices that are not all SSDs."
                )
            else:
                disk_msg = (
                    "Detected root disk to be backed by physical devices that"
                    " are not all SSDs."
                )
            return DiagnosticsResult.warn(
                self.name,
                "root disk is not a SSD",
                disk_msg + " A machine root disk needs to be an SSD to be"
                " a part of an openstack deployment. Deploying "
                "without SSD root disk can lead to performance issues.",
                machine=self.machine["hostname"],
            )

        if root_partition.get("size", 0) < 500 * 1024**3:
            return DiagnosticsResult.warn(
                self.name,
                "root disk is too small",
                "A machine root disk needs to be at least 500GB"
                " to be a part of an openstack deployment.",
                machine=self.machine["hostname"],
            )

        return DiagnosticsResult.success(
            self.name,
            "root disk is a SSD and is large enough",
            machine=self.machine["hostname"],
        )


class MachineRequirementsCheck(DiagnosticsCheck):
    """Check machine meets requirements."""

    def __init__(self, machine: dict):
        super().__init__(
            "Machine requirements check",
            "Checking machine requirements",
        )
        self.machine = machine

    def run(self) -> DiagnosticsResult:
        """Check machine meets requirements."""
        ctrl_roles = [
            maas_deployment.RoleTags.JUJU_CONTROLLER.value,
            maas_deployment.RoleTags.SUNBEAM.value,
        ]
        if len(self.machine["roles"]) == 1 and self.machine["roles"][0] in ctrl_roles:
            memory_min = RAM_4_GB_IN_MB
            core_min = 2
        else:
            memory_min = RAM_32_GB_IN_MB
            core_min = 16
        if self.machine["memory"] < memory_min or self.machine["cores"] < core_min:
            return DiagnosticsResult.warn(
                self.name,
                "machine does not meet requirements",
                textwrap.dedent(
                    f"""\
                    A machine needs to have at least {core_min} cores and
                    {memory_min}MB RAM to be a part of an openstack deployment.
                    Either add more cores and memory to the machine or remove the
                    machine from the deployment.
                    {self.machine["hostname"]}:
                        roles: {self.machine["roles"]}
                        cores: {self.machine["cores"]}
                        memory: {self.machine["memory"]}MB"""
                ),
                machine=self.machine["hostname"],
            )

        return DiagnosticsResult.success(
            self.name,
            f"{self.machine['cores']} cores, {self.machine['memory']}MB RAM",
            machine=self.machine["hostname"],
        )


def _run_check_list(checks: Sequence[DiagnosticsCheck]) -> list[DiagnosticsResult]:
    check_results = []
    for check in checks:
        LOG.debug("Starting check %s", check.name)
        results = check.run()
        if isinstance(results, DiagnosticsResult):
            results = [results]
        for result in results:
            passed = result.passed.value
            LOG.debug(
                "Result for %r: passed=%r, message=%r",
                result.name,
                passed,
                result.message,
            )
            check_results.extend(results)
    return check_results


class DeploymentMachinesCheck(DiagnosticsCheck):
    """Check all machines inside deployment."""

    def __init__(
        self, deployment: maas_deployment.MaasDeployment, machines: list[dict]
    ):
        super().__init__(
            "Deployment check",
            "Checking machines, roles, networks and storage",
        )
        self.deployment = deployment
        self.machines = machines

    def run(self) -> list[DiagnosticsResult]:
        """Run a series of checks on the machines' definition."""
        if not self.machines:
            return [
                DiagnosticsResult.fail(
                    self.name,
                    "less than 2 machines",
                    "A deployment needs to have at least two machine"
                    " to be a part of an openstack deployment.",
                )
            ]
        checks: list[DiagnosticsCheck] = []
        for machine in self.machines:
            checks.append(MachineRolesCheck(machine))
            checks.append(MachineNetworkCheck(self.deployment, machine))
            checks.append(MachineStorageCheck(machine))
            checks.append(MachineComputeNicCheck(machine))
            checks.append(MachineRootDiskCheck(machine))
            checks.append(MachineRequirementsCheck(machine))
        results = _run_check_list(checks)
        results.append(
            DiagnosticsResult(self.name, DiagnosticsResult.coalesce_type(results))
        )
        return results


class DeploymentRolesCheck(DiagnosticsCheck):
    """Check deployment as enough nodes with given role."""

    def __init__(
        self,
        machines: list[dict],
        role_name: str,
        role_tag: str,
        min_count: int = 3,
        max_count: int | None = None,
    ):
        super().__init__(
            "Minimum role check",
            "Checking minimum number of machines with given role",
        )
        self.machines = machines
        self.role_name = role_name
        self.role_tag = role_tag
        self.min_count = min_count
        self.max_count = max_count

    def run(self) -> DiagnosticsResult:
        """Checks if there's enough machines with given role."""
        machines = 0
        for machine in self.machines:
            if self.role_tag in machine["roles"]:
                machines += 1
        failure_diagnostics = textwrap.dedent(
            """\
            A deployment needs to have at least {min_count} {role_name} to be
            a part of an openstack deployment. You need to add more {role_name}
            to the deployment using {role_tag} tag.
            More on using tags: https://maas.io/docs/how-to-use-machine-tags
            """
        )
        if machines == 0 and self.min_count > 0:
            return DiagnosticsResult.fail(
                self.name,
                "no machine with role: " + self.role_name,
                failure_diagnostics.format(
                    min_count=self.min_count,
                    role_name=self.role_name,
                    role_tag=self.role_tag,
                ),
            )
        if machines < self.min_count:
            return DiagnosticsResult.warn(
                self.name,
                "less than 3 " + self.role_name,
                failure_diagnostics.format(
                    min_count=self.min_count,
                    role_name=self.role_name,
                    role_tag=self.role_tag,
                ),
            )
        if self.max_count is not None and machines > self.max_count:
            return DiagnosticsResult.fail(
                self.name,
                f"{self.role_tag} not allowed",
                "This type of deployment is not allowed to have "
                f"{self.role_tag} nodes.",
            )
        return DiagnosticsResult.success(
            self.name,
            f"{self.role_name}: {machines}",
        )


class ZonesCheck(DiagnosticsCheck):
    """Check that there either 1 zone or more than 2 zones."""

    def __init__(self, zones: list[str]):
        super().__init__(
            "Zone check",
            "Checking zones",
        )
        self.zones = zones

    def run(self) -> DiagnosticsResult:
        """Checks deployment zones."""
        nb_zones = len(self.zones)
        diagnostics = textwrap.dedent(
            f"""\
            A deployment needs to have either 1 zone or more than 2 zones.
            Current zones: {", ".join(self.zones)}
            """
        )
        if nb_zones == 0:
            return DiagnosticsResult.fail(
                self.name, "deployment has no zone", diagnostics
            )
        if len(self.zones) == 2:
            return DiagnosticsResult.warn(
                self.name, "deployment has 2 zones", diagnostics
            )
        return DiagnosticsResult.success(
            self.name,
            f"{len(self.zones)} zone(s)",
        )


class ZoneBalanceCheck(DiagnosticsCheck):
    """Check that roles are balanced throughout zones."""

    def __init__(self, machines: dict[str, list[dict]]):
        super().__init__(
            "Zone balance check",
            "Checking role distribution across zones",
        )
        self.machines = machines

    def run(self) -> DiagnosticsResult:
        """Check role distribution across zones."""
        zone_role_counts: dict[str, dict[str, int]] = {}
        for zone, machines in self.machines.items():
            zone_role_counts.setdefault(zone, {})
            for machine in machines:
                for role in machine["roles"]:
                    zone_role_counts[zone].setdefault(role, 0)
                    zone_role_counts[zone][role] += 1
        LOG.debug("Zone role counts: %r", zone_role_counts)
        unbalanced_roles = []
        distribution = ""
        for role in maas_deployment.RoleTags.values():
            role_any_zone_counts = [
                zone_role_counts[zone].get(role, 0) for zone in zone_role_counts
            ]
            max_count = max(role_any_zone_counts)
            min_count = min(role_any_zone_counts)
            if max_count != min_count:
                unbalanced_roles.append(role)
            distribution += f"{role}:"
            for zone, counts in zone_role_counts.items():
                distribution += f"\n  {zone}={counts.get(role, 0)}"
            distribution += "\n"

        if unbalanced_roles:
            diagnostics = textwrap.dedent(
                """\
                A deployment needs to have the same number of machines with the same
                role in each zone. Either add more machines to the zones or remove the
                zone from the deployment.
                More on using tags: https://maas.io/docs/how-to-use-machine-tags
                Distribution of roles across zones:
                """
            )
            diagnostics += distribution
            return DiagnosticsResult.warn(
                self.name,
                f"{', '.join(unbalanced_roles)} distribution is unbalanced",
                diagnostics,
            )
        return DiagnosticsResult.success(
            self.name,
            "deployment is balanced",
            distribution,
        )


class IpRangesCheck(DiagnosticsCheck):
    """Check IP ranges are complete."""

    _missing_range_diagnostic = textwrap.dedent(
        """\
        IP ranges are required to proceed.
        You need to setup a Reserverd IP Range for any subnet in the
        space ({space!r}) mapped to the {network!r} network.
        Multiple ip ranges can be defined in on the same/different subnets
        in the space. Each of these ip ranges should have as comment:
        {label!r}.

        More on setting up IP ranges:
        https://maas.io/docs/how-to-manage-ip-ranges
        """
    )

    def __init__(
        self,
        client: maas_client.MaasClient,
        deployment: maas_deployment.MaasDeployment,
    ):
        super().__init__(
            "IP ranges check",
            "Checking IP ranges",
        )
        self.client = client
        self.deployment = deployment

    def _get_ranges_for_label(
        self, subnet_ranges: dict[str, list[dict[str, str]]], label: str
    ) -> list[tuple[str, str]]:
        """Ip ranges for a given label."""
        ip_ranges = []
        for ranges in subnet_ranges.values():
            for ip_range in ranges:
                if ip_range["label"] == label:
                    ip_ranges.append((ip_range["start"], ip_range["end"]))

        return ip_ranges

    def run(
        self,
    ) -> DiagnosticsResult:
        """Check Public and Internal ip ranges are set."""
        public_space = self.deployment.network_mapping.get(Networks.PUBLIC.value)
        internal_space = self.deployment.network_mapping.get(Networks.INTERNAL.value)
        if public_space is None or internal_space is None:
            return DiagnosticsResult.fail(
                self.name,
                "IP ranges are not set",
                textwrap.dedent(
                    """\
                    A complete map of networks to spaces is required to proceed.
                    Complete network mapping to using `sunbeam deployment space map...`.
                    """
                ),
            )

        public_subnet_ranges = maas_client.get_ip_ranges_from_space(
            self.client, public_space
        )
        internal_subnet_ranges = maas_client.get_ip_ranges_from_space(
            self.client, internal_space
        )

        public_ip_ranges = self._get_ranges_for_label(
            public_subnet_ranges, self.deployment.public_api_label
        )
        internal_ip_ranges = self._get_ranges_for_label(
            internal_subnet_ranges, self.deployment.internal_api_label
        )
        if len(public_ip_ranges) == 0:
            return DiagnosticsResult.fail(
                self.name,
                "Public IP ranges are not set",
                self._missing_range_diagnostic.format(
                    space=public_space,
                    network=Networks.PUBLIC.value,
                    label=self.deployment.public_api_label,
                ),
            )

        if len(internal_ip_ranges) == 0:
            return DiagnosticsResult.fail(
                self.name,
                "Internal IP ranges are not set",
                self._missing_range_diagnostic.format(
                    space=internal_space,
                    network=Networks.INTERNAL.value,
                    label=self.deployment.internal_api_label,
                ),
            )

        diagnostics = (
            f"Public IP ranges: {public_ip_ranges!r}\n"
            f"Internal IP ranges: {internal_ip_ranges!r}"
        )

        return DiagnosticsResult.success(self.name, "IP ranges are set", diagnostics)


class DeploymentTopologyCheck(DiagnosticsCheck):
    """Check deployment topology."""

    def __init__(self, machines: list[dict]):
        super().__init__(
            "Topology check",
            "Checking zone distribution",
        )
        self.machines = machines

    def _has_region_controllers(self):
        for machine in self.machines:
            if maas_deployment.RoleTags.REGION_CONTROLLER.value in machine["roles"]:
                return True
        return False

    def run(self) -> list[DiagnosticsResult]:
        """Run a sequence of checks to validate deployment topology."""
        if len(self.machines) < 2:
            return [
                DiagnosticsResult.fail(
                    self.name,
                    "less than 2 machines",
                    "A deployment needs to have at least two machine"
                    " to be a part of an openstack deployment.",
                )
            ]

        has_region_controllers = self._has_region_controllers()
        # A deployment that contains a region controller is not allowed to contain
        # other roles such as control, storage or network.
        # However, regular deployments can also act as primary regions.

        machines_by_zone = maas_client._group_machines_by_zone(self.machines)
        checks: list[DiagnosticsCheck] = []
        if JujuStepHelper().get_external_controllers():
            LOG.info(
                "External juju controllers registered, skipping DeploymentRoleCheck "
                "for juju controllers"
            )
        else:
            checks.append(
                DeploymentRolesCheck(
                    self.machines,
                    "juju controllers",
                    maas_deployment.RoleTags.JUJU_CONTROLLER.value,
                )
            )
        checks.append(
            DeploymentRolesCheck(
                self.machines,
                "infra nodes",
                maas_deployment.RoleTags.SUNBEAM.value,
            )
        )
        checks.append(
            DeploymentRolesCheck(
                self.machines,
                "control nodes",
                maas_deployment.RoleTags.CONTROL.value,
                min_count=(0 if has_region_controllers else 3),
                max_count=(0 if has_region_controllers else None),
            )
        )
        checks.append(
            DeploymentRolesCheck(
                self.machines,
                "compute nodes",
                maas_deployment.RoleTags.COMPUTE.value,
                min_count=(0 if has_region_controllers else 3),
                max_count=(0 if has_region_controllers else None),
            )
        )
        checks.append(
            DeploymentRolesCheck(
                self.machines,
                "storage nodes",
                maas_deployment.RoleTags.STORAGE.value,
                min_count=(0 if has_region_controllers else 3),
                max_count=(0 if has_region_controllers else None),
            )
        )
        checks.append(ZonesCheck(list(machines_by_zone.keys())))
        checks.append(ZoneBalanceCheck(machines_by_zone))

        results = _run_check_list(checks)
        results.append(
            DiagnosticsResult(self.name, DiagnosticsResult.coalesce_type(results))
        )
        return results


class DeploymentNetworkingCheck(DiagnosticsCheck):
    """Check deployment networking."""

    def __init__(
        self,
        client: maas_client.MaasClient,
        deployment: maas_deployment.MaasDeployment,
    ):
        super().__init__(
            "Networking check",
            "Checking networking",
        )
        self.client = client
        self.deployment = deployment

    def run(self) -> list[DiagnosticsResult]:
        """Run a sequence of checks to validate deployment networking."""
        checks = []
        checks.append(IpRangesCheck(self.client, self.deployment))

        results = _run_check_list(checks)
        results.append(
            DiagnosticsResult(self.name, DiagnosticsResult.coalesce_type(results))
        )
        return results


class NetworkMappingCompleteCheck(Check):
    """Check network mapping is complete."""

    def __init__(self, deployment: maas_deployment.MaasDeployment):
        super().__init__(
            "NetworkMapping Check",
            "Checking network mapping is complete",
        )
        self.deployment = deployment

    def run(self, check_status: Status | None = None) -> bool:
        """Check network mapping is complete."""
        network_to_space_mapping = self.deployment.network_mapping
        spaces = network_to_space_mapping.values()
        if len(spaces) != len(Networks.values()) or not all(spaces):
            self.message = (
                "A complete map of networks to spaces is required to proceed."
                " Complete network mapping to using `sunbeam deployment space map...`."
            )
            return False
        return True


class JujuControllerCheck(Check):
    """Check for juju controller node if required."""

    def __init__(self, deployment: maas_deployment.MaasDeployment, juju_controller):
        super().__init__(
            "Check for juju controller", "Checking if juju controller node is requred"
        )
        self.deployment = deployment
        self.controller = juju_controller
        self.maas_client = maas_client.MaasClient.from_deployment(deployment)

    def run(self, check_status: Status | None = None) -> bool:
        """Check if juju controller is required."""
        machines = maas_client.list_machines(
            self.maas_client, tags=maas_deployment.RoleTags.JUJU_CONTROLLER.value
        )
        if self.controller and machines:
            hostnames = [m.get("hostname") for m in machines]
            self.message = (
                "WARNING: Machines with tag juju-controller not used in deployment: "
                f"{hostnames}"
            )
            LOG.warning(self.message)
            return True

        if not self.controller and not machines:
            self.message = (
                "A deployment needs to have at least 3 juju controllers to be "
                "a part of an openstack deployment. You need to add more "
                "juju-controller to the deployment using juju-controller tag."
            )
            return False

        return True


class MaasBootstrapJujuStep(BootstrapJujuStep):
    """Bootstrap the Juju controller."""

    def __init__(
        self,
        maas_client: maas_client.MaasClient,
        cloud: str,
        cloud_type: str,
        controller: str,
        password: str,
        bootstrap_args: list[str] | None = None,
        proxy_settings: dict | None = None,
        *,
        base: str | None = None,
    ):
        bootstrap_args = list(bootstrap_args or ())
        bootstrap_args.extend(
            (
                "--bootstrap-constraints",
                f"tags={maas_deployment.RoleTags.JUJU_CONTROLLER.value}",
                "--bootstrap-base",
                base or MAAS_DEFAULT_BASE,
            )
        )
        if proxy_settings:
            snap = Snap()
            controller_charm = str(
                snap.paths.user_common / "downloads" / JUJU_CONTROLLER_CHARM
            )
            bootstrap_args.extend(
                (
                    "--controller-charm-path",
                    controller_charm,
                )
            )
        bootstrap_args.extend(
            (
                "--config",
                f"admin-secret={password}",
            )
        )
        super().__init__(
            # client is not used when bootstrapping with maas,
            # as it was used during prompts and there's no prompt with maas
            None,  # type: ignore
            cloud,
            cloud_type,
            controller,
            bootstrap_args=bootstrap_args,
            proxy_settings=proxy_settings,
        )
        self.maas_client = maas_client

    def prompt(
        self,
        console: Console | None = None,
        show_hint: bool = False,
    ) -> None:
        """Determines if the step can take input from the user.

        Prompts are used by Steps to gather the necessary input prior to
        running the step. Steps should not expect that the prompt will be
        available and should provide a reasonable default where possible.
        """

    def has_prompts(self) -> bool:
        """Returns true if the step has prompts that it can ask the user.

        :return: True if the step can ask the user for prompts,
                 False otherwise
        """
        return False

    def is_skip(self, context: StepContext) -> Result:
        """Determines if the step should be skipped or not."""
        controller_tag = maas_deployment.RoleTags.JUJU_CONTROLLER.value
        machines = maas_client.list_machines(self.maas_client, tags=controller_tag)
        if len(machines) == 0:
            return Result(
                ResultType.FAILED,
                f"No machines with tag {controller_tag!r} found.",
            )
        controller = sorted(machines, key=lambda x: x["hostname"])[0]
        self.bootstrap_args.extend(("--to", "system-id=" + controller["system_id"]))
        return super().is_skip(context)


class MaasScaleJujuStep(ScaleJujuStep):
    """Scale Juju Controller on MAAS deployment."""

    def __init__(
        self,
        maas_client: maas_client.MaasClient,
        controller: str,
        extra_args: list[str] | None = None,
    ):
        extra_args = extra_args or []
        extra_args.extend(
            (
                "--constraints",
                f"tags={maas_deployment.RoleTags.JUJU_CONTROLLER.value}",
            )
        )
        super().__init__(controller, extra_args=extra_args, wait_timeout="30m")
        self.client = maas_client

    def is_skip(self, context: StepContext) -> Result:
        """Determines if the step should be skipped or not."""
        try:
            controller = self.get_controller(self.controller)
        except ControllerNotFoundException as e:
            LOG.debug("Failed to get controller %s: %r", self.controller, e)
            return Result(ResultType.FAILED, f"Controller {self.controller} not found")

        controller_machines = controller.get("controller-machines")
        if controller_machines is None:
            return Result(
                ResultType.FAILED,
                f"Controller {self.controller} has no machines registered.",
            )
        nb_controllers = len(controller_machines)

        if nb_controllers == self.n:
            LOG.debug("Already the correct number of controllers, skipping scaling")
            return Result(ResultType.SKIPPED)

        if nb_controllers > self.n:
            return Result(
                ResultType.FAILED,
                f"Can't scale down controllers from {nb_controllers} to {self.n}.",
            )

        machines = maas_client.list_machines(
            self.client, tags=maas_deployment.RoleTags.JUJU_CONTROLLER.value
        )
        try:
            machines += maas_client.list_machines(
                self.client, tags=maas_deployment.RoleTags.REGION_CONTROLLER.value
            )
        except ValueError:
            LOG.debug("No machines with region controller tag found")

        if len(machines) < self.n:
            LOG.debug(
                "Found %d juju controllers, need %d to scale, skipping...",
                len(machines),
                self.n,
            )
            return Result(ResultType.SKIPPED)
        machines = sorted(machines, key=lambda x: x["hostname"])

        system_ids = [machine["system_id"] for machine in machines]
        for controller_machine in controller_machines.values():
            if controller_machine["instance-id"] in system_ids:
                system_ids.remove(controller_machine["instance-id"])

        placement = ",".join(f"system-id={system_id}" for system_id in system_ids)

        self.extra_args.extend(("--to", placement))
        return Result(ResultType.COMPLETED)


class MaasSaveControllerStep(SaveControllerStep):
    """Save maas controller information locally."""

    def __init__(
        self,
        controller: str | None,
        deployment_name: str,
        deployments_config: DeploymentsConfig,
        data_location: Path,
        is_external: bool = False,
    ):
        super().__init__(
            controller, deployment_name, deployments_config, data_location, is_external
        )

    def is_skip(self, context: StepContext) -> Result:
        """Determines if the step should be skipped or not."""
        if not maas_deployment.is_maas_deployment(self.deployment):
            return Result(ResultType.SKIPPED)

        return super().is_skip(context)


class ClusterdCredentials(typing.NamedTuple):
    """Credentials to reach clusterd remotely."""

    url: str
    certificate_authority: str
    certpair: CertPair


def get_clusterd_credentials(jhelper: JujuHelper, model: str) -> ClusterdCredentials:
    """Retrieve clusterd credentials from the clusterd leader unit.

    :raises ValueError: if the credentials could not be retrieved
    """
    try:
        leader_unit = jhelper.get_leader_unit(CLUSTERD_APPLICATION, model)
        credentials = jhelper.run_action(leader_unit, model, "get-credentials")
    except (LeaderNotFoundException, ValueError, ActionFailedException) as e:
        raise ValueError(str(e)) from e

    url = credentials.get("url")
    if url is None:
        raise ValueError("Failed to retrieve clusterd url")

    certificate_authority = credentials.get("certificate-authority")
    certificate = credentials.get("certificate")
    private_key = None
    if private_key_secret := credentials.get("private-key-secret"):
        try:
            secret = jhelper.get_secret(model, private_key_secret)
        except JujuSecretNotFound as e:
            raise ValueError(str(e)) from e
        private_key = secret["private-key"]

    if not certificate_authority or not certificate or not private_key:
        raise ValueError("Failed to retrieve clusterd credentials")

    return ClusterdCredentials(
        url=url,
        certificate_authority=certificate_authority,
        certpair=CertPair(certificate=certificate, private_key=private_key),
    )


class MaasBackupClusterdCredentialsStep(BaseStep):
    """Back up deployments configuration holding clusterd credentials."""

    def __init__(
        self,
        jhelper: JujuHelper,
        deployment_name: str,
        deployments_config: DeploymentsConfig,
    ):
        super().__init__(
            "Backup clusterd credentials",
            "Backing up clusterd credentials",
        )
        self.jhelper = jhelper
        self.deployment_name = deployment_name
        self.deployments_config = deployments_config

    def is_skip(self, context: StepContext) -> Result:
        """Determines if the step should be skipped or not."""
        deployment = self.deployments_config.get_deployment(self.deployment_name)
        if not maas_deployment.is_maas_deployment(deployment):
            return Result(ResultType.SKIPPED)
        if not (
            deployment.clusterd_address
            or deployment.clusterd_certificate_authority
            or deployment.clusterd_certpair
        ):
            LOG.debug("No clusterd credentials stored, nothing to back up")
            return Result(ResultType.SKIPPED)

        try:
            credentials = get_clusterd_credentials(self.jhelper, deployment.infra_model)
        except ValueError as e:
            return Result(ResultType.FAILED, str(e))
        if (
            deployment.clusterd_address == credentials.url
            and deployment.clusterd_certificate_authority
            == credentials.certificate_authority
            and deployment.clusterd_certpair == credentials.certpair
        ):
            LOG.debug("Stored clusterd credentials are up to date, skipping backup")
            return Result(ResultType.SKIPPED)
        return Result(ResultType.COMPLETED)

    def run(self, context: StepContext) -> Result:
        """Back up deployments configuration file.

        Create backup file in same directory with extension bk.{timestamp}.
        The result message is the path to the backup file.
        """
        path = self.deployments_config.path
        timestamp = datetime.now().strftime("%Y%m%d%H%M%S")
        backup_path = path.with_name(f"{path.name}.bk.{timestamp}")
        LOG.debug("Backing up %s to %s", path, backup_path)
        try:
            shutil.copy(path, backup_path)
            backup_path.chmod(0o600)
        except OSError as e:
            return Result(ResultType.FAILED, f"Failed to back up {path}: {e}")
        return Result(ResultType.COMPLETED, str(backup_path))


class MaasSaveClusterdCredentialsStep(BaseStep):
    """Save clusterd credentials locally."""

    def __init__(
        self,
        jhelper: JujuHelper,
        deployment_name: str,
        deployments_config: DeploymentsConfig,
    ):
        super().__init__(
            "Save clusterd credentials",
            "Saving clusterd credentials locally",
        )
        self.jhelper = jhelper
        self.deployment_name = deployment_name
        self.deployments_config = deployments_config

    def is_skip(self, context: StepContext) -> Result:
        """Determines if the step should be skipped or not."""
        deployment = self.deployments_config.get_deployment(self.deployment_name)
        if not maas_deployment.is_maas_deployment(deployment):
            return Result(ResultType.SKIPPED)
        self.model = deployment.infra_model
        return Result(ResultType.COMPLETED)

    def run(self, context: StepContext) -> Result:
        """Save clusterd address to deployment information."""
        try:
            credentials = get_clusterd_credentials(self.jhelper, self.model)
        except ValueError as e:
            return Result(ResultType.FAILED, str(e))

        try:
            client = Client.from_http(
                credentials.url,
                credentials.certificate_authority,
                credentials.certpair.certificate,
                credentials.certpair.private_key,
            )
        except ValueError:
            LOG.debug("Failed to instantiate client", exc_info=True)
            return Result(ResultType.FAILED, "Failed to instanciate remote client")

        try:
            client.cluster.list_nodes()
        except Exception as e:
            return Result(ResultType.FAILED, str(e))
        deployment = self.deployments_config.get_deployment(self.deployment_name)
        if not maas_deployment.is_maas_deployment(deployment):
            return Result(ResultType.FAILED)

        deployment.clusterd_address = credentials.url
        deployment.clusterd_certificate_authority = credentials.certificate_authority
        deployment.clusterd_certpair = credentials.certpair
        self.deployments_config.write()
        return Result(ResultType.COMPLETED)


class MaasRemoveDeploymentCredentialsStep(BaseStep):
    """Remove deployment credentials."""

    def __init__(
        self,
        deployment_name: str,
        deployments_config: DeploymentsConfig,
    ):
        super().__init__(
            "Remove deployment credentials",
            "Removing deployment credentials",
        )
        self.deployment_name = deployment_name
        self.deployments_config = deployments_config

    def is_skip(self, context: StepContext) -> Result:
        """Determines if the step should be skipped or not."""
        deployment = self.deployments_config.get_deployment(self.deployment_name)
        if not maas_deployment.is_maas_deployment(deployment):
            return Result(ResultType.SKIPPED)
        return Result(ResultType.COMPLETED)

    def run(self, context: StepContext) -> Result:
        """Remove credentials from deployment information."""
        deployment = self.deployments_config.get_deployment(self.deployment_name)
        if not maas_deployment.is_maas_deployment(deployment):
            return Result(ResultType.FAILED)
        deployment.clusterd_address = None
        deployment.clusterd_certificate_authority = None
        deployment.clusterd_certpair = None
        # Do not unregister external controllers
        if (
            juju_controller := deployment.juju_controller
        ) and not juju_controller.is_external:
            deployment.juju_account = None
            deployment.juju_controller = None
        self.deployments_config.write()
        return Result(ResultType.COMPLETED)


class MaasAddMachinesToClusterdStep(BaseStep):
    """Add machines from MAAS to Clusterd."""

    nodes: Sequence[dict] | None
    machines: Sequence[dict] | None

    def __init__(self, client: Client, maas_client: maas_client.MaasClient):
        super().__init__("Add machines", "Adding machines to Clusterd")
        self.client = client
        self.maas_client = maas_client
        self.machines = None
        self.nodes = None

    def is_skip(self, context: StepContext) -> Result:
        """Determines if the step should be skipped or not."""
        maas_machines = maas_client.list_machines(self.maas_client)
        LOG.debug("Machines fetched: %s", maas_machines)
        filtered_machines = []
        for machine in maas_machines:
            if set(machine["roles"]).intersection(
                set(maas_deployment.RoleTags.enabled_values())
            ):
                filtered_machines.append(machine)
        LOG.debug("Machines containing worker roles: %s", filtered_machines)
        if filtered_machines is None or len(filtered_machines) == 0:
            return Result(ResultType.FAILED, "Maas deployment has no machines.")
        clusterd_nodes = self.client.cluster.list_nodes()
        nodes_to_update = []
        for node in clusterd_nodes:
            for machine in filtered_machines:
                if node["name"] == machine["hostname"]:
                    filtered_machines.remove(machine)
                    if (
                        sorted(node["role"]) != sorted(machine["roles"])
                        or node.get("arch", DEFAULT_ARCHITECTURE)
                        != machine.get("architecture", DEFAULT_ARCHITECTURE)
                        or node.get("is_dpu", False) != machine.get("is_dpu", False)
                        or node.get("image_name", "") != machine.get("image_name", "")
                        or node.get("systemid", "") != machine["system_id"]
                    ):
                        nodes_to_update.append(machine)
                    break
        self.nodes = nodes_to_update
        self.machines = filtered_machines
        return Result(ResultType.COMPLETED)

    def _validate_machine_image_name(self, machine: dict) -> Result | None:
        """Return a failure result when the machine's dpu-image tag is invalid."""
        image_name = machine.get("image_name")
        if not image_name:
            return None
        try:
            self.maas_client.ensure_boot_resource_name_exists(image_name)
        except ValueError as e:
            return Result(ResultType.FAILED, str(e))
        return None

    def run(self, context: StepContext) -> Result:
        """Add machines to clusterd."""
        if self.machines is None or self.nodes is None:
            # only happens if is_skip() was not called before, or if run executed
            # even if is_skip reported a failure
            return Result(ResultType.FAILED, "No machines to add / node to update.")
        for machine in list(self.machines) + list(self.nodes):
            validation = self._validate_machine_image_name(machine)
            if validation is not None:
                return validation
        for machine in self.machines:
            self.client.cluster.add_node_info(
                machine["hostname"],
                machine["roles"],
                systemid=machine["system_id"],
                arch=machine.get("architecture", DEFAULT_ARCHITECTURE),
                is_dpu=machine.get("is_dpu", False),
                image_name=machine.get("image_name", ""),
            )
        for machine in self.nodes:
            self.client.cluster.update_node_info(
                machine["hostname"],
                machine["roles"],
                systemid=machine["system_id"],
                arch=machine.get("architecture", DEFAULT_ARCHITECTURE),
                is_dpu=machine.get("is_dpu", False),
                image_name=machine.get("image_name", ""),
            )
        return Result(ResultType.COMPLETED)


class MaasRemoveMachineFromClusterdStep(BaseStep):
    """Remove machine from Clusterd."""

    def __init__(self, client: Client, node: str):
        super().__init__("Remove machine", "Adding machine from Clusterd")
        self.client = client
        self.node = node

    def is_skip(self, context: StepContext) -> Result:
        """Determines if the step should be skipped or not."""
        try:
            self.client.cluster.get_node_info(self.node)
        except NodeNotExistInClusterException:
            return Result(ResultType.SKIPPED)
        return Result(ResultType.COMPLETED)

    def run(self, context: StepContext) -> Result:
        """Add machines to Juju model."""
        try:
            self.client.cluster.remove_node_info(self.node)
        except Exception:
            LOG.debug("Failed to remove machine", exc_info=True)
            return Result(ResultType.FAILED, f"Failed to remove {self.node}")
        return Result(ResultType.COMPLETED)


class MaasDeployMachinesStep(BaseStep):
    """Deploy machines stored in Clusterd in Juju."""

    def __init__(
        self,
        deployment: maas_deployment.MaasDeployment,
        client: Client,
        jhelper: JujuHelper,
        model: str,
        manifest: "Manifest | None" = None,
    ):
        super().__init__("Deploy machines", "Deploying machines in Juju")
        self.client = client
        self.deployment = deployment
        self.jhelper = jhelper
        self.model = model
        self.manifest = manifest
        self.requested_base = manifest.core.config.maas_base if manifest else None
        self.base = self.requested_base or MAAS_DEFAULT_BASE

    def _validate_deploy_inventory(self, clusterd_nodes: list[dict]) -> Result | None:
        if not clusterd_nodes:
            return Result(ResultType.FAILED, "No machines found in clusterd.")
        if not self.manifest or not (bgp := self.manifest.core.config.active_bgp):
            return None
        names = [
            node["name"]
            for node in clusterd_nodes
            if "network" in (node.get("role") or [])
        ]
        if not names:
            return Result(
                ResultType.FAILED,
                "MAAS BGP requires at least one node with the network role",
            )
        try:
            resolve_maas_bridges(
                maas_client.MaasClient.from_deployment(self.deployment),
                bgp,
                names,
                physnet=next(iter(self.manifest.core.config.external_networks or {})),
            )
        except ValueError as exc:
            return Result(ResultType.FAILED, str(exc))
        except (
            ClientError,
            OSError,
            SunbeamException,
            maas_client.maas_bones.CallError,
            maas_client.maas_bones.helpers.ConnectError,
            maas_client.maas_bones.helpers.RemoteError,
        ):
            return Result(
                ResultType.FAILED,
                "Unable to read MAAS inventory for BGP. Check the MAAS "
                "connection and deployment credentials, then retry deploy.",
            )
        return None

    def is_skip(self, context: StepContext) -> Result:
        """Determines if the step should be skipped or not."""
        clusterd_nodes = self.client.cluster.list_nodes()
        if failure := self._validate_deploy_inventory(clusterd_nodes):
            return failure

        juju_machines = self.jhelper.get_machines(self.model)

        nodes_to_deploy = clusterd_nodes.copy()
        nodes_to_update = []
        existing_workload_machines = []
        existing_node_bases: list[tuple[list[str], str]] = []
        for node in clusterd_nodes:
            node_machine_id = node["machineid"]
            role = node.get("role")
            if role and (
                maas_deployment.RoleTags.JUJU_CONTROLLER.value in role
                or maas_deployment.RoleTags.SUNBEAM.value in role
            ):
                # Juju Controllers should not be deployed by this step
                nodes_to_deploy.remove(node)
                continue
            for id, machine in juju_machines.items():
                if _node_matches_juju_machine(node, machine):
                    if int(id) != node_machine_id and node_machine_id != -1:
                        return Result(
                            ResultType.FAILED,
                            f"Machine {node['name']} already exists in model"
                            f" {self.model} with id {id},"
                            f" expected the id {node['machineid']}.",
                        )
                    if (
                        node["systemid"] != machine.instance_id
                        and node["systemid"] != ""
                    ):
                        return Result(
                            ResultType.FAILED,
                            f"Machine {node['name']} already exists in model"
                            f" {self.model} with systemid {machine.instance_id},"
                            f" expected the systemid {node['systemid']}.",
                        )
                    if node_machine_id == -1:
                        nodes_to_update.append(node)
                    if not node.get("image_name"):
                        existing_workload_machines.append(machine)
                    if role and machine.base:
                        existing_node_bases.append(
                            (role, f"{machine.base.name}@{machine.base.channel}")
                        )
                    nodes_to_deploy.remove(node)
                    break

        self.base = self.requested_base or MAAS_DEFAULT_BASE
        if (
            self.requested_base is None
            and existing_workload_machines
            and any(not node.get("image_name") for node in nodes_to_deploy)
        ):
            bases = {
                f"{machine.base.name}@{machine.base.channel}" if machine.base else ""
                for machine in existing_workload_machines
            }
            if len(bases) != 1 or not bases.issubset(SUPPORTED_RELEASE_BASES.values()):
                return Result(
                    ResultType.FAILED,
                    "Cannot infer one Ubuntu base from the existing MAAS workload "
                    "machines. Set core.config.maas_base in the deployment manifest.",
                )
            self.base = bases.pop()

        if failure := self._validate_provisioning_bases(
            nodes_to_deploy, existing_node_bases
        ):
            return failure

        self.nodes_to_deploy = sorted(nodes_to_deploy, key=_node_deploy_order_key)
        self.nodes_to_update = nodes_to_update

        if not self.nodes_to_deploy and not self.nodes_to_update:
            return Result(ResultType.SKIPPED)
        return Result(ResultType.COMPLETED)

    def _get_node_architecture(self, node: dict) -> str:
        """Return the architecture stored in clusterd for this node."""
        return node.get("arch") or DEFAULT_ARCHITECTURE

    def _get_node_constraints(self, node: dict) -> list[str]:
        """Return the Juju constraints for deploying this node.

        Adds arch and image-id constraints from clusterd when the node has a
        non-default architecture or a custom image name from a dpu-image-<name>
        MAAS tag.
        """
        constraints = ["tags=" + self.deployment.resource_tag]
        architecture = self._get_node_architecture(node)
        image_name = node.get("image_name") or ""

        if architecture == "arm64":
            constraints.append("arch=arm64")

        if image_name:
            LOG.debug(
                "Node %r has custom image — adding image-id=%r constraint",
                node["name"],
                image_name,
            )
            constraints.append("image-id=" + image_name)

        return constraints

    def _validate_provisioning_bases(
        self, nodes: list[dict], existing_node_bases: list[tuple[list[str], str]]
    ) -> Result | None:
        placements = (
            ("MicroOVN", OvnManager(self.client).get_roles_for_microovn()),
            ("Sunbeam Machine", SUNBEAM_MACHINE_ROLES),
        )
        for application, roles in placements:
            role_names = {role.name.lower() for role in roles}
            new_bases = {
                self._get_provisioning_base(node)
                for node in nodes
                if role_names.intersection(node.get("role") or [])
            }
            if not new_bases:
                continue
            selected_bases = new_bases | {
                base
                for node_roles, base in existing_node_bases
                if role_names.intersection(node_roles)
            }
            if len(selected_bases) > 1:
                bases = ", ".join(sorted(selected_bases))
                return Result(
                    ResultType.FAILED,
                    f"{application} requires one Ubuntu base. The selected MAAS "
                    f"machines would use {bases}. Tagged DPU images use ubuntu@24.04. "
                    "Set core.config.maas_base to ubuntu@24.04 for a fresh "
                    "deployment with tagged images, or use machines with a "
                    "consistent base for these roles.",
                )
        return None

    def _get_provisioning_base(self, node: dict) -> str:
        """Keep the existing Noble base for tagged custom images."""
        return "ubuntu@24.04" if node.get("image_name") else self.base

    def _add_nodes_to_juju(self, context: StepContext, nodes: list[dict]) -> None:
        """Register clusterd nodes as Juju machines in the model."""
        for node in nodes:
            self.update_status(context, f"deploying {node['name']}")
            constraints = self._get_node_constraints(node)
            LOG.debug(
                "Adding machine %s to model %s with constraints %s",
                node["name"],
                self.model,
                constraints,
            )
            juju_machine = self.jhelper.add_machine(
                "system-id=" + node["systemid"],
                self.model,
                base=self._get_provisioning_base(node),
                constraints=constraints,
            )
            self.client.cluster.update_node_info(
                node["name"], machineid=int(juju_machine)
            )

    def _sync_updated_node_machine_ids(self) -> None:
        """Update clusterd machine IDs for nodes already present in Juju."""
        machines = self.jhelper.get_machines(self.model)
        for node in self.nodes_to_update:
            LOG.debug("Updating machine %s in model %s", node["name"], self.model)
            for machine_id, machine in machines.items():
                if _node_matches_juju_machine(node, machine):
                    self.client.cluster.update_node_info(
                        node["name"], machineid=int(machine_id)
                    )
                    break

    def run(self, context: StepContext) -> Result:
        """Deploy machines in Juju."""
        non_dpu_nodes, dpu_nodes = _partition_nodes_by_dpu(self.nodes_to_deploy)
        deploy_batches = [
            ("non-DPU", non_dpu_nodes),
            ("DPU", dpu_nodes),
        ]

        deployed_any = False
        for batch_label, batch in deploy_batches:
            if not batch:
                continue
            deployed_any = True
            self._add_nodes_to_juju(context, batch)
            self._sync_updated_node_machine_ids()
            wait_message = "waiting for machines to deploy"
            timeout_message = "Timeout waiting for machines to deploy."
            if batch_label == "DPU":
                wait_message = "waiting for DPU machines to deploy"
                timeout_message = "Timeout waiting for DPU machines to deploy."
            self.update_status(context, wait_message)
            try:
                self.jhelper.wait_all_machines_deployed(
                    self.model, MACHINE_DEPLOY_TIMEOUT
                )
            except TimeoutError:
                LOG.debug(
                    "Timeout waiting for %s machines to deploy",
                    batch_label,
                    exc_info=True,
                )
                return Result(
                    ResultType.FAILED,
                    timeout_message,
                )

        if not deployed_any:
            self._sync_updated_node_machine_ids()
            try:
                self.jhelper.wait_all_machines_deployed(
                    self.model, MACHINE_DEPLOY_TIMEOUT
                )
            except TimeoutError:
                LOG.debug("Timeout waiting for machines to deploy", exc_info=True)
                return Result(
                    ResultType.FAILED, "Timeout waiting for machines to deploy."
                )

        return Result(ResultType.COMPLETED)


class MaasDeployInfraMachinesStep(BaseStep):
    """Deploy infra machines."""

    def __init__(
        self,
        maas_client: maas_client.MaasClient,
        deployment: maas_deployment.MaasDeployment,
        jhelper: JujuHelper,
        model: str,
        *,
        base: str | None = None,
    ):
        super().__init__("Deploy Infra machines", "Deploying infra machines")
        self.maas_client = maas_client
        self.deployment = deployment
        self.jhelper = jhelper
        self.model = model
        self.base = base or MAAS_DEFAULT_BASE

    def is_skip(self, context: StepContext) -> Result:
        """Determines if the step should be skipped or not."""
        maas_machines = maas_client.list_machines(self.maas_client)
        LOG.debug("Machines fetched: %s", maas_machines)
        filtered_machines = []
        for machine in maas_machines:
            if set(machine["roles"]).intersection(
                {
                    maas_deployment.RoleTags.SUNBEAM.value,
                }
            ):
                filtered_machines.append(machine)
        LOG.debug("Machines containing infra role: %s", filtered_machines)
        if filtered_machines is None or len(filtered_machines) == 0:
            return Result(ResultType.FAILED, "Maas deployment has no infra machines.")

        self.machines_to_deploy = filtered_machines.copy()
        juju_machines = self.jhelper.get_machines(self.model)
        LOG.debug("Machines already deployed: %s", juju_machines)

        for filtered_machine in filtered_machines:
            for id, deployed_machine in juju_machines.items():
                if filtered_machine["hostname"] == deployed_machine.hostname:
                    self.machines_to_deploy.remove(filtered_machine)

        if not self.machines_to_deploy:
            return Result(ResultType.SKIPPED)
        return Result(ResultType.COMPLETED)

    def run(self, context: StepContext) -> Result:
        """Deploy machines in Juju."""
        for machine in self.machines_to_deploy:
            self.update_status(context, f"deploying {machine['hostname']}")
            LOG.debug("Adding machine %s to model %s", machine["hostname"], self.model)
            self.jhelper.add_machine(
                "system-id=" + machine["system_id"],
                self.model,
                self.base,
                constraints=[
                    "tags="
                    + maas_deployment.RoleTags.SUNBEAM.value
                    + ","
                    + self.deployment.resource_tag
                ],
            )
        try:
            self.jhelper.wait_all_machines_deployed(self.model, MACHINE_DEPLOY_TIMEOUT)
        except TimeoutError:
            LOG.debug("Timeout waiting for machines to deploy", exc_info=True)
            return Result(ResultType.FAILED, "Timeout waiting for machines to deploy.")
        return Result(ResultType.COMPLETED)


class MaasConfigureMicrocephOSDStep(BaseStep):
    """Configure Microceph OSD disks."""

    def __init__(
        self,
        client: Client,
        maas_client: maas_client.MaasClient,
        jhelper: JujuHelper,
        names: list[str],
        manifest: Manifest,
        model: str,
    ):
        super().__init__("Configure MicroCeph storage", "Configuring MicroCeph storage")
        self.client = client
        self.maas_client = maas_client
        self.jhelper = jhelper
        self.names = names
        self.manifest = manifest
        self.model = model
        self.disks_to_configure: dict[str, list[str]] = {}
        self.unit_to_hostname: dict[str, str] = {}

    @tenacity.retry(
        stop=tenacity.stop_after_attempt(3),
        wait=tenacity.wait_exponential(min=2, max=10),
        retry=tenacity.retry_if_exception_type(ActionFailedException),
    )
    def _list_disks(self, unit: str) -> tuple[dict, dict]:
        """Call list-disks action on an unit."""
        LOG.debug("Running list-disks on : %r", unit)
        action_result = self.jhelper.run_action(
            unit, self.model, "list-disks", action_params={"host-only": True}
        )
        LOG.debug(
            "Result after running action list-disks on %r: %r",
            unit,
            action_result,
        )
        osds = ast.literal_eval(action_result.get("osds", "[]"))
        unpartitioned_disks = ast.literal_eval(
            action_result.get("unpartitioned-disks", "[]")
        )
        return osds, unpartitioned_disks

    def _get_microceph_disks(self) -> dict:
        """Retrieve all disks added to microceph.

        Return a dict of format:
            {
                "<machine>": {
                    "osds": ["<disk1_path>", "<disk2_path>"],
                    "unpartitioned_disks": ["<disk3_path>"]
                    "unit": "<unit_name>"
                }
            }
        """
        disks: dict[str, dict] = {}
        default_disk: dict[str, list[str]] = {"osds": [], "unpartitioned_disks": []}
        for name in self.names:
            machine_id = str(self.client.cluster.get_node_info(name)["machineid"])
            unit = self.jhelper.get_unit_from_machine(
                microceph.APPLICATION, machine_id, self.model
            )
            if unit is None:
                raise ValueError(
                    f"{microceph.APPLICATION}'s unit not found on {name}."
                    " Is microceph deployed on this machine?"
                )
            osd_disks, unit_unpartitioned_disks = self._list_disks(unit)
            disks.setdefault(name, copy.deepcopy(default_disk))["osds"].extend(
                osd["path"] for osd in osd_disks
            )
            disks[name]["unpartitioned_disks"].extend(
                uud["path"] for uud in unit_unpartitioned_disks
            )
            disks[name]["unit"] = unit
            self.unit_to_hostname[unit] = name
        return disks

    def _get_maas_disks(self) -> dict:
        """Retrieve all disks from MAAS per machine.

        Return a dict of format:
            {
                "<machine>": ["<disk1_path>", "<disk2_path>"]
            }
        """
        machines = maas_client.list_machines(self.maas_client, hostname=self.names)
        disks = {}
        for machine in machines:
            disks[machine["hostname"]] = [
                device["id_path"]
                for device in machine["storage"][maas_deployment.StorageTags.CEPH.value]
            ]

        return disks

    def _compute_disks_to_configure(
        self, microceph_disks: dict, maas_disks: set[str]
    ) -> list[str]:
        """Compute the disks that need to be configured for the machine."""
        machine_osds = set(microceph_disks["osds"])
        machine_unpartitioned_disks = set(microceph_disks["unpartitioned_disks"])
        machine_unit = microceph_disks["unit"]
        if len(maas_disks) == 0:
            raise ValueError(
                f"Machine {machine_unit!r} does not have any"
                f" {maas_deployment.StorageTags.CEPH.value!r} disk defined."
            )
        # Get all disks that are in Ceph but not in MAAS
        unknown_osds = machine_osds - maas_disks
        # Get all disks that are in MAAS but neither in Ceph nor unpartitioned
        missing_disks = maas_disks - machine_osds - machine_unpartitioned_disks
        # Disks to partition
        disks_to_configure = maas_disks.intersection(machine_unpartitioned_disks)

        if len(unknown_osds) > 0:
            raise ValueError(
                f"Machine {machine_unit!r} has OSDs from disks unknown to MAAS:"
                f" {unknown_osds}"
            )
        if len(missing_disks) > 0:
            raise ValueError(
                f"Machine {machine_unit!r} is missing disks: {missing_disks}"
            )
        if len(disks_to_configure) > 0:
            LOG.debug(
                "Unit %r will configure the following disks: %r",
                machine_unit,
                disks_to_configure,
            )
            return list(disks_to_configure)

        return []

    def is_skip(self, context: StepContext) -> Result:
        """Determines if the step should be skipped or not."""
        try:
            microceph_disks = self._get_microceph_disks()
            LOG.debug("Computing disk mapping: %r", microceph_disks)
        except ValueError as e:
            LOG.debug("Failed to list MicroCeph disks from units", exc_info=True)
            return Result(ResultType.FAILED, str(e))

        try:
            maas_disks = self._get_maas_disks()
            LOG.debug("Maas disks: %r", maas_disks)
        except ValueError as e:
            LOG.debug("Failed to list disks from MAAS", exc_info=True)
            return Result(ResultType.FAILED, str(e))

        disks_to_configure: dict[str, list[str]] = {}

        for name in self.names:
            try:
                machine_disks_to_configure = self._compute_disks_to_configure(
                    microceph_disks[name], set(maas_disks.get(name, []))
                )
            except ValueError as e:
                LOG.debug(
                    "Failed to compute disks to configure for machine %r",
                    name,
                    exc_info=True,
                )
                return Result(ResultType.FAILED, str(e))
            if len(machine_disks_to_configure) > 0:
                disks_to_configure[microceph_disks[name]["unit"]] = (
                    machine_disks_to_configure
                )

        if len(disks_to_configure) == 0:
            LOG.debug("No disks to configure, skipping step")
            return Result(ResultType.SKIPPED)

        self.disks_to_configure = disks_to_configure
        return Result(ResultType.COMPLETED)

    def _wipe_requested(self, hostname: str) -> bool:
        """Check if disk wipe is requested for the machine."""
        if mceph_cfg := self.manifest.core.config.microceph_config:
            if machine_cfg := mceph_cfg.root.get(hostname):
                return machine_cfg.dangerous_i_acknowledge_i_will_lose_data_wipe_disks
        return False

    def run(self, context: StepContext) -> Result:
        """Configure local disks on microceph."""
        for unit, disks in self.disks_to_configure.items():
            hostname = self.unit_to_hostname[unit]
            wipe_disks = self._wipe_requested(hostname)
            action_params: dict[str, typing.Any] = {
                "device-id": ",".join(disks),
            }
            if wipe_disks:
                LOG.debug(
                    "User expressly accepted to wipe disks before adding OSDs for %s",
                    hostname,
                )
                action_params["wipe"] = True
            try:
                LOG.debug("Running action add-osd on %r", unit)
                action_result = self.jhelper.run_action(
                    unit,
                    self.model,
                    "add-osd",
                    action_params=action_params,
                )
                LOG.debug(
                    "Result after running action add-osd on %r: %r", unit, action_result
                )
            except (UnitNotFoundException, ActionFailedException) as e:
                LOG.debug("Failed to run action add-osd on %r", unit, exc_info=True)
                return Result(ResultType.FAILED, str(e))
        return Result(ResultType.COMPLETED)


def _to_joined_range(subnet_ranges: dict[str, list[dict]], label: str) -> str:
    """Convert a list of ip ranges to a string for cni config.

    Current cni config format is: <ip start>-<ip end>,<ip start>-<ip end>,...
    """
    lb_range = []
    for ip_ranges in subnet_ranges.values():
        for ip_range in ip_ranges:
            if ip_range["label"] == label:
                lb_range.append(f"{ip_range['start']}-{ip_range['end']}")
    if len(lb_range) == 0:
        raise ValueError("No ip range found for label: " + label)
    return ",".join(lb_range)


def get_space_api_range(
    client: maas_client.MaasClient,
    space: str,
    api_label: str,
) -> str:
    """Get the API range for a specific space."""
    try:
        ranges = maas_client.get_ip_ranges_from_space(client, space)
        LOG.debug("Public ip ranges: %r", ranges)
    except ValueError as e:
        raise ValueError(f"Failed to find ip ranges for space: {space!r}") from e
    try:
        parsed_ranges = _to_joined_range(ranges, api_label)
        LOG.debug("Parsed range: %r", parsed_ranges)
    except ValueError as e:
        raise ValueError(
            f"Failed to find public ip range for label: {api_label!r}",
        ) from e
    return parsed_ranges


class MaasDeployK8SApplicationStep(k8s.DeployK8SApplicationStep):
    """Deploy K8S application using Terraform."""

    deployment: maas_deployment.MaasDeployment
    ranges: str | None

    def __init__(
        self,
        deployment: maas_deployment.MaasDeployment,
        client: Client,
        maas_client: maas_client.MaasClient,
        tfhelper: TerraformHelper,
        jhelper: JujuHelper,
        manifest: Manifest,
        model: str,
        accept_defaults: bool = False,
    ):
        super().__init__(
            deployment,
            client,
            tfhelper,
            jhelper,
            manifest,
            model,
            accept_defaults,
        )
        self.maas_client = maas_client

    def prompt(
        self,
        console: Console | None = None,
        show_hint: bool = False,
    ) -> None:
        """Determines if the step can take input from the user.

        Prompts are used by Steps to gather the necessary input prior to
        running the step. Steps should not expect that the prompt will be
        available and should provide a reasonable default where possible.
        """

    def has_prompts(self) -> bool:
        """Returns true if the step has prompts that it can ask the user.

        :return: True if the step can ask the user for prompts,
                 False otherwise
        """
        return False

    def _get_loadbalancer_range(self) -> str | None:
        """Return loadbalancer range from public space."""
        return self.ranges

    def is_skip(self, context: StepContext):
        """Determines if the step should be skipped or not."""
        internal_space = self.deployment.get_space(Networks.INTERNAL)
        public_space = self.deployment.get_space(Networks.PUBLIC)
        try:
            _ = get_space_api_range(
                self.maas_client, public_space, self.deployment.public_api_label
            )
        except ValueError as e:
            LOG.debug(
                "Failed to get API range for public space: %r",
                public_space,
                exc_info=True,
            )
            return Result(ResultType.FAILED, str(e))
        try:
            internal_range = get_space_api_range(
                self.maas_client, internal_space, self.deployment.internal_api_label
            )
        except ValueError as e:
            LOG.debug(
                "Failed to get API range for internal space: %r",
                internal_space,
                exc_info=True,
            )
            return Result(ResultType.FAILED, str(e))
        self.ranges = internal_range

        return super().is_skip(context)


class MaasSetExternalNetworkUnitsOptionsStep(SetExternalNetworkUnitsOptionsStep):
    """Configure external network settings on the machines."""

    def __init__(
        self,
        client: Client,
        maas_client: maas_client.MaasClient,
        names: list[str],
        jhelper: JujuHelper,
        model: str,
        manifest: Manifest | None = None,
    ):
        super().__init__(
            client,
            names,
            jhelper,
            model,
            manifest,
        )
        self.maas_client = maas_client

    def has_prompts(self) -> bool:
        """Returns true if the step has prompts that it can ask the user.

        :return: True if the step can ask the user for prompts,
                 False otherwise
        """
        return False

    def _get_maas_bridge_mappings(self) -> dict[str, str | None]:
        """Retrieve bridge mappings from MAAS per machine.

        A neutron tag on an OVS bridge selects that bridge. A tag on
        another interface uses the interface as an uplink.

        Return a dict of format:
            {
                "<machine>": "<bridge_mapping>" | None
            }
        """
        machines = maas_client.list_machines(self.maas_client, hostname=self.names)
        bridge_mappings: dict[str, str | None] = {}
        for machine in machines:
            hostname = machine["hostname"]
            nic_to_physnet_map: dict[str, str] = {}
            existing_bridges: dict[str, str] = {}
            uplinks_by_bridge: dict[str, list[str]] = {}
            for nic in machine["nics"]:
                for tag in nic["tags"]:
                    if not tag.startswith("neutron:"):
                        continue
                    _, _, physnet = tag.partition(":")
                    device = nic["name"]
                    if (
                        nic.get("type") == "bridge"
                        and (nic.get("params") or {}).get("bridge_type") == "ovs"
                    ):
                        if (
                            not physnet
                            or ":" in physnet
                            or any(char.isspace() for char in physnet)
                        ):
                            raise ValueError(
                                f"{hostname}: invalid provider tag {tag!r}"
                            )
                        if (
                            physnet in existing_bridges
                            or device in existing_bridges.values()
                        ):
                            raise ValueError(
                                f"{hostname}: conflicting provider bridge tag "
                                f"{tag!r} on {device}"
                            )
                        if not (uplinks := nic.get("parents")):
                            raise ValueError(
                                f"{hostname}: {device} has no uplink in MAAS"
                            )
                        existing_bridges[physnet] = device
                        uplinks_by_bridge[device] = uplinks
                    else:
                        if device in nic_to_physnet_map:
                            LOG.warning(
                                "Device %r already mapped to physnet %r,"
                                " skipping for physnet %r",
                                device,
                                physnet,
                                nic_to_physnet_map[device],
                            )
                            continue
                        nic_to_physnet_map[device] = physnet

            if conflicting := existing_bridges.keys() & nic_to_physnet_map.values():
                raise ValueError(
                    f"{hostname}: both a bridge and an uplink are tagged for "
                    f"{', '.join(sorted(conflicting))}"
                )

            adopted_uplinks = {
                uplink for uplinks in uplinks_by_bridge.values() for uplink in uplinks
            }
            if conflicts := adopted_uplinks.intersection(nic_to_physnet_map):
                raise ValueError(
                    f"{hostname}: uplink {', '.join(sorted(conflicts))} "
                    "is already attached to a tagged OVS bridge"
                )

            generated_bridges = {
                self._create_bridge_name(physnet)
                for physnet in nic_to_physnet_map.values()
            }
            if collisions := generated_bridges.intersection(existing_bridges.values()):
                raise ValueError(
                    f"{hostname}: generated provider bridge name "
                    f"{', '.join(sorted(collisions))} conflicts with a tagged OVS "
                    "bridge"
                )

            uplinks = self._build_bridge_mapping(
                [(physnet, device) for device, physnet in nic_to_physnet_map.items()]
            )
            bridges = " ".join(
                f"{device}:{physnet}:{','.join(uplinks_by_bridge[device])}:existing"
                for physnet, device in sorted(existing_bridges.items())
            )
            bridge_mappings[hostname] = (
                " ".join(filter(None, (uplinks, bridges))) or None
            )
        return bridge_mappings

    def is_skip(self, context: StepContext):
        """Determines if the step should be skipped or not."""
        result = super().is_skip(context)
        if result.result_type == ResultType.FAILED:
            return result
        # Skip if no network nodes to configure
        if not self.names:
            return Result(ResultType.SKIPPED, "No network nodes to configure.")
        try:
            bridge_mappings = self._get_maas_bridge_mappings()
        except ValueError as exc:
            return Result(ResultType.FAILED, str(exc))
        LOG.debug("Bridge mappings: %r", bridge_mappings)

        bgp_enabled = self.manifest and self.manifest.core.config.active_bgp
        for machine, nic in bridge_mappings.items():
            if nic is None:
                node = self.client.cluster.get_node_info(machine)
                node_roles = node.get("role", [])
                if "network" in node_roles and not bgp_enabled:
                    return Result(
                        ResultType.FAILED,
                        f"Machine {machine} needs a neutron:* tag on an uplink "
                        "or OVS bridge.",
                    )
            else:
                node = self.client.cluster.get_node_info(machine)
                node_roles = node.get("role", [])
                if "network" not in node_roles:
                    LOG.warning(
                        "Machine %r has a neutron-tagged NIC but does not have"
                        " the network role; NIC will be ignored.",
                        machine,
                    )

        self.bridge_mappings = bridge_mappings
        return Result(ResultType.COMPLETED)


class MaasSetOpenStackNetworkAgentsStep(
    MaasSetExternalNetworkUnitsOptionsStep, OpenstackNetworkAgentsUnitGetterMixin
):
    """Configure OpenStack network agents settings on the machine."""

    APP = "openstack-network-agents"
    DISPLAY_NAME = "network agents"
    ACTION = "set-network-agents-local-settings"
    SUPPORTS_CHASSIS_AS_GW = True

    def is_skip(
        self, context: StepContext, *, reserve_bgp_identities: bool = True
    ) -> Result:
        """Resolve BGP and provider mappings before applying any unit settings."""
        self.bgp_settings: dict[str, dict] = {}
        result = super().is_skip(context)
        if result.result_type != ResultType.COMPLETED:
            return result
        if not self.manifest or not (bgp := self.manifest.core.config.active_bgp):
            return result

        names = [
            name
            for name in self.names
            if "network" in self.client.cluster.get_node_info(name).get("role", [])
        ]
        if not names:
            return Result(
                ResultType.FAILED, "MAAS BGP requires a node with the network role"
            )
        physnet = next(iter(self.manifest.core.config.external_networks or {}))
        try:
            provider_mappings: dict[str, int | None] = {}
            for name in names:
                mappings = (self.bridge_mappings.get(name) or "").split()
                if not mappings:
                    provider_mappings[name] = None
                    continue
                matches = [
                    index
                    for index, mapping in enumerate(mappings)
                    if mapping.split(":")[1] == physnet
                ]
                if len(matches) != 1:
                    raise ValueError(
                        f"{name}: tag one provider interface with neutron:{physnet}"
                    )
                provider_mappings[name] = matches[0]
            settings = bridge_settings(
                self.client,
                self.maas_client,
                bgp,
                names,
                physnet=physnet,
                reserve=reserve_bgp_identities,
            )
            combined_mappings = self._merge_bgp_mappings(
                settings, physnet, provider_mappings
            )
        except ValueError as exc:
            return Result(ResultType.FAILED, str(exc))
        self.bgp_settings = settings
        self.bridge_mappings.update(combined_mappings)
        return result

    def _merge_bgp_mappings(
        self,
        settings: dict[str, dict],
        physnet: str,
        provider_mappings: dict[str, int | None],
    ) -> dict[str, str]:
        combined_mappings = {}
        for name, config in settings.items():
            mappings = (self.bridge_mappings[name] or "").split()
            index = provider_mappings[name]
            if index is None:
                mappings.append(f"{self._create_bridge_name(physnet)}:{physnet}")
            else:
                bridge, _, interface, *mode = mappings[index].split(":")
                if not mode and any(
                    uplink["interface"] == interface for uplink in config["uplinks"]
                ):
                    # The fabric bridge owns the physical port until MicroOVN
                    # takes over the provider mapping.
                    mappings[index] = f"{bridge}:{physnet}"
            used = {value for mapping in mappings for value in mapping.split(":")[:2]}
            for uplink in config["uplinks"]:
                bridge = uplink["bridge"]
                if bridge in used:
                    raise ValueError(
                        f"{name}: BGP bridge {bridge!r} conflicts with "
                        "a provider mapping"
                    )
                mapping = f"{bridge}:{bridge}:{uplink['interface']}"
                if uplink.get("mode") != "managed":
                    mapping += ":existing"
                mappings.append(mapping)
            combined_mappings[name] = " ".join(mappings)
        return combined_mappings

    def _network_action_parameters(self, name: str) -> dict[str, str]:
        settings = self.bgp_settings.get(name)
        return {"bgp-bridge-config": json.dumps(settings)} if settings else {}


MaasMarkBGPProviderStep = MarkBGPProviderStep


class MaasUserQuestions(BaseUserQuestions):
    """Ask user configuration questions."""

    def __init__(
        self,
        client: Client,
        maas_client: maas_client.MaasClient,
        manifest: Manifest | None = None,
        accept_defaults: bool = False,
    ):
        super().__init__(client, manifest, accept_defaults)
        self.maas_client = maas_client

    def _get_question_bank(
        self,
        console: Console | None,
        preseed: dict,
        show_hint: bool,
    ) -> sunbeam.core.questions.QuestionBank:
        return sunbeam.core.questions.QuestionBank(
            questions=maas_deployment.maas_user_questions(self.maas_client),
            console=console,
            preseed=preseed,
            previous_answers=self.variables.get("user"),
            accept_defaults=self.accept_defaults,
            show_hint=show_hint,
        )

    def _configure_remote_access(
        self,
        user_bank: sunbeam.core.questions.QuestionBank,
    ) -> None:
        self.variables["user"]["remote_access_location"] = sunbeam_utils.REMOTE_ACCESS


class MaasClusterStatusStep(ClusterStatusStep):
    deployment: maas_deployment.MaasDeployment

    def models(self) -> list[str]:
        """List of models to query status from."""
        models = [self.deployment.infra_model]
        if self.jhelper.model_exists(self.deployment.openstack_machines_model):
            models.append(self.deployment.openstack_machines_model)
            return models

        LOG.debug(
            "Model %s is not found. This is expected when cluster is bootstrapped but"
            " not yet deployed. Skipping model.",
            self.deployment.openstack_machines_model,
        )
        return models

    def _update_microcluster_status(self, status: dict, microcluster_status: dict):
        """How to update microcluster status in the status dict.

        In MAAS, clusterd is deployed as an application. We have to map the unit
        to the machine to display the correct status.
        """
        for member, member_status in microcluster_status.items():
            for node_status in status[self.deployment.infra_model].values():
                clusterd_status = node_status.get("applications", {}).get(
                    clusterd.APPLICATION
                )
                if not clusterd_status:
                    # machine does not have a cluster unit
                    continue
                unit_name = clusterd_status.get("name")
                if member == unit_name.replace("/", "-"):
                    node_status["clusterd-status"] = member_status
                    break


class MaasCreateLoadBalancerIPPoolsStep(CreateLoadBalancerIPPoolsStep):
    """Create Loadbalancer IP Pool."""

    def __init__(
        self,
        deployment: maas_deployment.MaasDeployment,
        client: Client,
        maas_client: maas_client.MaasClient,
    ):
        super().__init__(client)
        self.deployment = deployment
        self.maas_client = maas_client

    def _to_range(self, subnet_ranges: dict[str, list[dict]], label: str) -> list[str]:
        """Convert a list of ip ranges to a list for cni config.

        Current cni config format is: [<ip start>-<ip end>,<ip  start>-<ip end>,...]
        """
        lb_range = []
        for ip_ranges in subnet_ranges.values():
            for ip_range in ip_ranges:
                if ip_range["label"] == label:
                    lb_range.append(f"{ip_range['start']}-{ip_range['end']}")

        return lb_range

    def ippools(self) -> dict[str, list[str]]:
        """Return IP address pools for public and storage networks.

        Returns IP pool definitions for public and storage networks.
        Public network is required; if unavailable, no pools are created.
        Storage network is optional.

        Returns:
        Dict mapping pool names to lists of IP address ranges.
        Format: {<pool_name>: [<ip_ranges>]}
        """
        public_space = self.deployment.get_space(Networks.PUBLIC)
        storage_space = self.deployment.get_space(Networks.STORAGE)

        ippools: dict[str, list[str]] = {}
        try:
            public_ranges = maas_client.get_ip_ranges_from_space(
                self.maas_client, public_space
            )
            LOG.debug("Public ip ranges: %r", public_ranges)
        except ValueError:
            LOG.debug("Failed to ip ranges for space: %r", public_space, exc_info=True)
            return {}

        # Create metallb ipaddresspool for storage if the label exists in maas
        try:
            storage_ranges = maas_client.get_ip_ranges_from_space(
                self.maas_client, storage_space
            )
            LOG.debug("Storage ip ranges: %r", storage_ranges)
        except ValueError:
            LOG.debug("Failed to ip ranges for space: %r", storage_space)
            storage_ranges = {}

        public_metallb_range = self._to_range(  # noqa
            public_ranges, self.deployment.public_api_label
        )
        ippools.update({self.deployment.public_ip_pool: public_metallb_range})

        if storage_ranges:
            storage_metallb_range = self._to_range(
                storage_ranges, self.deployment.storage_ippool_label
            )
            if storage_metallb_range:
                ippools.update({self.deployment.storage_ip_pool: storage_metallb_range})

        return ippools


class MaasConfigSRIOVStep(BaseStep):
    """Prompt user for SR-IOV configuration."""

    def __init__(
        self,
        deployment: maas_deployment.MaasDeployment,
        client: Client,
        jhelper: JujuHelper,
        model: str,
        manifest: Manifest | None = None,
        accept_defaults: bool = False,
    ):
        super().__init__("SR-IOV Settings", "Configure SR-IOV")
        self.client = client
        self.maas_client = maas_client.MaasClient.from_deployment(deployment)
        self.jhelper = jhelper
        self.model = model
        self.manifest = manifest
        self.accept_defaults = accept_defaults
        self.variables: dict = {}

    def prompt(
        self,
        console: Console | None = None,
        show_hint: bool = False,
    ) -> None:
        """Determines if the step can take input from the user.

        Prompts are used by Steps to gather the necessary input prior to
        running the step. Steps should not expect that the prompt will be
        available and should provide a reasonable default where possible.
        """

    def has_prompts(self) -> bool:
        """Returns true if the step has prompts that it can ask the user.

        :return: True if the step can ask the user for prompts,
                 False otherwise
        """
        return False

    def _get_compute_machines(self) -> list:
        return maas_client.list_machines(
            self.maas_client, tags=maas_deployment.RoleTags.COMPUTE.value
        )

    def _get_sriov_nics_from_maas_tags(self, machine: dict) -> dict:
        # Retrieve nics that contain one of the following tags:
        # * sriov:physnet1
        # * sriov:no-physnet
        # * sriov-hw-offload:physnet1
        # * sriov-hw-offload:no-physnet
        #
        # At the moment, the snap automatically configures the Neutron
        # sr-iov agent for nics that do not support hardware offloading.
        # As such, we don't really need to make the distinction between
        # sriov and sriov-hw-offload nics. However, this function will
        # accept "sriov-hw-offload" in case we decide to handle those
        # tagged nics differently.
        sriov_nics = {}
        pattern = r"^sriov(?:-hw-offload)?:([\w_-]+)$"
        for nic in machine["nics"]:
            for tag in nic["tags"]:
                groups = re.findall(pattern, tag)
                if not groups or len(groups) > 1:
                    continue
                physnet = groups[0]
                if physnet.lower() in ("none", "null", "no-physnet"):
                    physnet = None
                sriov_nics[nic["name"]] = {
                    "name": nic["name"],
                    "physnet": physnet,
                    "mac_address": nic["mac_address"],
                }
        return sriov_nics

    def _dpu_parent_system_ids(self) -> set[str]:
        """Return system IDs of compute hosts that are the parent of a DPU."""
        dpus = maas_client.list_machines(
            self.maas_client, tags=maas_deployment.RoleTags.NETWORK.value
        )
        return {
            dpu["parent_system_id"]
            for dpu in dpus
            if dpu.get("is_dpu") and dpu.get("parent_system_id")
        }

    def _get_pci_config(
        self, compute_machines: list[dict]
    ) -> Tuple[list[dict], dict[str, list]]:
        pci_allowedlist: list[dict] = []
        excluded_devices: dict[str, list] = {}

        if self.manifest:
            pci_config = self.manifest.core.config.pci
            if pci_config and pci_config.device_specs:
                pci_allowedlist = copy.deepcopy(pci_config.device_specs)
                LOG.debug("PCI allowedlist from manifest: %s", pci_allowedlist)
            if pci_config and pci_config.excluded_devices:
                excluded_devices = copy.deepcopy(pci_config.excluded_devices)
                LOG.debug("PCI exclude list from manifest: %s", excluded_devices)

        dpu_parent_system_ids = self._dpu_parent_system_ids()

        for machine in compute_machines:
            node_name = machine["hostname"]

            # A DPU parent host claims the DPU's remote-managed VFs instead of
            # doing regular SR-IOV allowedlisting. The VF interfaces are reported by
            # the host's own openstack-hypervisor (name contains "vf").
            if machine.get("system_id") in dpu_parent_system_ids:
                self._record_dpu_vfs(node_name, pci_allowedlist, excluded_devices)
                continue

            sriov_tagged_nics = self._get_sriov_nics_from_maas_tags(machine)

            # nics reported by the compute-hypervisor snap.
            snap_nics = nic_utils.fetch_nics(
                self.client, node_name, self.jhelper, self.model
            )

            # Resolve tagged PCI addresses before filtering so NIC ordering does
            # not affect child VFs or representors sharing a selected address.
            tagged_pci_physnets = {
                nic["pci_address"]: sriov_tagged_nics[nic["name"]]["physnet"]
                for nic in snap_nics["nics"]
                if nic["name"] in sriov_tagged_nics
                and nic.get("pci_address")
                and nic.get("product_id")
                and nic.get("vendor_id")
            }
            node_excluded_devices = excluded_devices.get(node_name) or []

            for snap_nic in snap_nics["nics"]:
                nic_name = snap_nic["name"]
                if not (snap_nic.get("product_id") and snap_nic.get("vendor_id")):
                    LOG.debug("Ignoring nic, not a PCI device: %s", snap_nic["name"])
                    continue

                if snap_nic["pci_address"] in node_excluded_devices:
                    # Explicit exclusions take precedence over MAAS selection.
                    LOG.debug(
                        "Skipping NIC %s (%s) on node %s: PCI address is excluded",
                        nic_name,
                        snap_nic["pci_address"],
                        node_name,
                    )
                    continue

                if nic_name in sriov_tagged_nics:
                    physnet = sriov_tagged_nics[nic_name]["physnet"]
                elif snap_nic["pci_address"] in tagged_pci_physnets:
                    # A representor can share the selected PF's PCI address.
                    LOG.debug(
                        "Skipping duplicate selection for NIC %s (%s) on node %s: "
                        "PCI address is already selected by MAAS tags",
                        nic_name,
                        snap_nic["pci_address"],
                        node_name,
                    )
                    continue
                elif snap_nic.get("pf_pci_address") in tagged_pci_physnets:
                    pf_address = snap_nic["pf_pci_address"]
                    if pf_address not in node_excluded_devices:
                        # The hypervisor expands selected PFs into VFs.
                        LOG.debug(
                            "Selecting VF %s (%s) on node %s through PF %s: "
                            "the hypervisor will expand the selected PF",
                            nic_name,
                            snap_nic["pci_address"],
                            node_name,
                            pf_address,
                        )
                        continue
                    physnet = tagged_pci_physnets[pf_address]
                else:
                    # Add to the per-node exclusion list.
                    LOG.debug(
                        "Excluding NIC %s (%s) on node %s: no matching MAAS "
                        "SR-IOV selection for the device or its parent PF",
                        nic_name,
                        snap_nic["pci_address"],
                        node_name,
                    )
                    nic_utils.exclude_sriov_nic(node_name, snap_nic, excluded_devices)
                    continue

                self._record_sriov_nic(
                    node_name, snap_nic, pci_allowedlist, excluded_devices, physnet
                )

            # Handle PCI passthrough devices
            # All GPU devices returned by openstack-hypervisor will be added
            # as PCI passthrough devices to pci_allowedlist.
            # openstack-hypervisor currently returns all devices that are intended
            # for PCI passthrough as vGPU is not yet supported. So no filtering is
            # reuired on devices returned from openstack-hypervisor.
            try:
                snap_gpus = nic_utils.fetch_gpus(
                    self.client, node_name, self.jhelper, self.model
                )
            except (UnitNotFoundException, ActionFailedException) as e:
                LOG.debug(
                    "Failed fetching GPUs from node %s",
                    node_name,
                    exc_info=True,
                )
                raise click.ClickException(
                    f"Failed in fetching GPUs from node {node_name}"
                ) from e

            for snap_gpu in snap_gpus["gpus"]:
                nic_utils.allowedlist_pci_passthrough_device(
                    node_name, snap_gpu, pci_allowedlist, excluded_devices
                )

        return pci_allowedlist, excluded_devices

    def _record_sriov_nic(
        self,
        node_name: str,
        nic: dict,
        pci_allowedlist: list[dict],
        excluded_devices: dict[str, list],
        physnet: str | None,
    ) -> None:
        """Record a selected NIC without relying on an excluded parent PF."""
        if nic.get("pf_pci_address") not in (excluded_devices.get(node_name) or []):
            nic_utils.allowedlist_sriov_nic(
                node_name, nic, pci_allowedlist, excluded_devices, physnet
            )
            return

        # Hypervisor NIC discovery applies exclusions before selecting PFs to
        # expand. Record this VF directly because its excluded PF spec cannot
        # trigger expansion.
        LOG.debug(
            "Selecting VF %s (%s) on node %s directly: parent PF %s is excluded",
            nic.get("name"),
            nic["pci_address"],
            node_name,
            nic["pf_pci_address"],
        )
        if not nic_utils.is_pci_device_allowedlisted(
            node_name, nic, pci_allowedlist, excluded_devices
        ):
            pci_allowedlist.append(
                {
                    "address": nic["pci_address"],
                    "vendor_id": nic["vendor_id"].replace("0x", ""),
                    "product_id": nic["product_id"].replace("0x", ""),
                    "physical_network": physnet,
                }
            )

    def _record_dpu_vfs(
        self,
        node_name: str,
        pci_allowedlist: list[dict],
        excluded_devices: dict[str, list],
    ) -> None:
        """Record a DPU parent host's remote-managed VFs.

        Off-path SmartNIC DPUs run the networking control plane while Nova on the
        parent host claims the virtual functions. The VFs show up in the host's
        openstack-hypervisor list-nics with "Virtual Function" in their
        product_name; we record them as remote-managed device specs on the host.
        """
        snap_nics = nic_utils.fetch_nics(
            self.client, node_name, self.jhelper, self.model
        )

        for snap_nic in snap_nics["nics"]:
            if "virtual function" not in (snap_nic.get("product_name") or "").lower():
                continue
            if not (snap_nic.get("product_id") and snap_nic.get("vendor_id")):
                LOG.debug("Ignoring DPU nic, not a PCI device: %s", snap_nic["name"])
                continue
            if snap_nic["pci_address"] in (excluded_devices.get(node_name) or []):
                LOG.debug(
                    "Skipping DPU VF %s (%s) on node %s: PCI address is excluded",
                    snap_nic.get("name"),
                    snap_nic["pci_address"],
                    node_name,
                )
                continue
            nic_utils.record_remote_managed_vf(
                node_name, snap_nic, pci_allowedlist, excluded_devices, None
            )

    def run(self, context: StepContext) -> Result:
        """Apply individual hypervisor settings."""
        self.update_status(context, "setting PCI configuration")

        compute_machines = self._get_compute_machines()

        pci_allowedlist, excluded_devices = self._get_pci_config(compute_machines)
        # "pci_whitelist" is the persisted answer-store key from earlier
        # releases; kept as-is so upgrades don't lose an already-configured
        # allowedlist.
        self.variables["pci_whitelist"] = pci_allowedlist
        self.variables["excluded_devices"] = excluded_devices
        sunbeam.core.questions.write_answers(
            self.client, PCI_CONFIG_SECTION, self.variables
        )

        for machine in compute_machines:
            node_name = machine["hostname"]
            node_excluded_devices = excluded_devices.get(node_name) or []
            LOG.debug("PCI excluded devices [%s]: %s", node_name, node_excluded_devices)

            app = "openstack-hypervisor"
            action_cmd = "set-hypervisor-local-settings"

            node = self.client.cluster.get_node_info(node_name)
            machine_id = str(node.get("machineid"))
            unit = self.jhelper.get_unit_from_machine(app, machine_id, self.model)
            try:
                self.jhelper.run_action(
                    unit,
                    self.model,
                    action_cmd,
                    action_params={
                        "pci-excluded-devices": json.dumps(node_excluded_devices),
                    },
                )
            except (ActionFailedException, TimeoutError):
                msg = f"Unable to set hypervisor {node_name} configuration"
                LOG.warning(msg)
                return Result(ResultType.FAILED, msg)

        return Result(ResultType.COMPLETED)


class MaasEndpointsConfigurationStep(EndpointsConfigurationStep):
    """Configuration endpoints for local provider."""

    def __init__(
        self,
        deployment: maas_deployment.MaasDeployment,
        client: Client,
        m_client: maas_client.MaasClient,
        manifest: Manifest | None = None,
        accept_defaults: bool = False,
    ):
        super().__init__(client, manifest, accept_defaults)
        self.deployment = deployment
        self.maas_client = m_client
        self.internal_range = None
        self.public_range = None

    # TODO(gboutry): Typing unhappy while it should be.
    @typing.no_type_check
    def _internal_loadbalancer_range(self) -> list[str]:
        """Load the load balancer range."""
        if not self.internal_range:
            self.internal_range = get_space_api_range(
                self.maas_client,
                self.deployment.get_space(Networks.INTERNAL),
                self.deployment.internal_api_label,
            ).split(",")
        return self.internal_range

    @typing.no_type_check
    def _public_loadbalancer_range(self) -> list[str]:
        """Load the public load balancer range."""
        if not self.public_range:
            self.public_range = get_space_api_range(
                self.maas_client,
                self.deployment.get_space(Networks.PUBLIC),
                self.deployment.public_api_label,
            ).split(",")
        return self.public_range

    def _validate_endpoint(self, endpoint: str, ip: str) -> bool:
        """Let's validate the endpoint."""
        ip_address = ipaddress.ip_address(ip)
        if endpoint in ("public", "rgw"):
            ip_ranges = self._public_loadbalancer_range()
        else:
            ip_ranges = self._internal_loadbalancer_range()

        for ip_range in ip_ranges:
            start_ip, end_ip = parse_ip_range(ip_range)
            # Check if all IP versions match
            if (
                ip_address.version != start_ip.version
                or start_ip.version != end_ip.version
            ):
                LOG.debug(
                    "IP version mismatch in range: ip=%s (v%d) vs range=%s-%s "
                    "(v%d-v%d)",
                    ip_address,
                    ip_address.version,
                    start_ip,
                    end_ip,
                    start_ip.version,
                    end_ip.version,
                )
                continue

            is_in_range = start_ip <= ip_address <= end_ip  # type: ignore
            LOG.debug(
                "IP %s %s in loadbalancer range %s-%s",
                ip_address,
                "is" if is_in_range else "is not",
                start_ip,
                end_ip,
            )
            if is_in_range:
                return True
        return False


class MaasConfigDPDKStep(BaseConfigDPDKStep):
    """Prompt user for SR-IOV configuration."""

    def __init__(
        self,
        deployment: maas_deployment.MaasDeployment,
        client: Client,
        jhelper: JujuHelper,
        model: str,
        manifest: Manifest | None = None,
        accept_defaults: bool = False,
    ):
        super().__init__(client, jhelper, model, manifest, accept_defaults)
        self.maas_client = maas_client.MaasClient.from_deployment(deployment)

    def _get_compute_machines(self) -> list:
        return maas_client.list_machines(
            self.maas_client, tags=maas_deployment.RoleTags.COMPUTE.value
        )

    def _get_dpdk_nics_from_maas_tags(self, machine: dict) -> list[str]:
        # Retrieve nics that contain the "neutron:dpdk" tag.

        dpdk_nics = []
        for nic in machine["nics"]:
            if "neutron:dpdk" in nic["tags"]:
                dpdk_nics.append(nic["name"])
        return dpdk_nics

    def _get_dpdk_port_map(self, compute_machines: list[dict]) -> dict[str, list[str]]:
        # The list of DPDK interfaces for each compute node.
        dpdk_port_map = collections.defaultdict(list)

        # Get DPDK nics defined using MAAS tags.
        for machine in compute_machines:
            node_name = machine["hostname"]
            dpdk_port_map[node_name] = self._get_dpdk_nics_from_maas_tags(machine)

        # Get DPDK nics defined in the manifest.
        dpdk_manifest_ports = self._get_dpdk_manifest_ports() or {}
        # Merge the port lists.
        for node_name, ports in dpdk_manifest_ports.items():
            for port in ports:
                if port not in dpdk_port_map[node_name]:
                    dpdk_port_map[node_name].append(port)

        return dict(dpdk_port_map)

    def _prompt_nics(
        self,
        console: Console | None = None,
        show_hint: bool = False,
    ) -> None:
        # In MAAS mode, we'll fetch the nics from the manifest and
        # MASS tags, without actually showing user prompts.
        compute_machines = self._get_compute_machines()
        self.nics = self._get_dpdk_port_map(compute_machines)

    def run(self, context: StepContext) -> Result:
        """Apply individual hypervisor settings."""
        self.update_status(context, "setting DPDK ports")

        compute_machines = self._get_compute_machines()
        for machine in compute_machines:
            node_name = machine["hostname"]
            dpdk_ports = self.nics.get(node_name) or []
            LOG.debug("DPDK ports [%s]: %s", node_name, dpdk_ports)

            app = "openstack-hypervisor"
            action_cmd = "set-hypervisor-local-settings"

            node = self.client.cluster.get_node_info(node_name)
            machine_id = str(node.get("machineid"))
            unit = self.jhelper.get_unit_from_machine(app, machine_id, self.model)
            try:
                self.jhelper.run_action(
                    unit,
                    self.model,
                    action_cmd,
                    action_params={
                        "ovs-dpdk-ports": ",".join(dpdk_ports or ""),
                    },
                )
            except (ActionFailedException, TimeoutError):
                msg = f"Unable to set hypervisor {node_name} configuration"
                LOG.warning(msg)
                return Result(ResultType.FAILED, msg)

        return Result(ResultType.COMPLETED)
