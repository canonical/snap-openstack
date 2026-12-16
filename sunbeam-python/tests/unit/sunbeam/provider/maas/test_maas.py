# SPDX-FileCopyrightText: 2023 - Canonical Ltd
# SPDX-License-Identifier: Apache-2.0

import copy
import json
from builtins import ConnectionRefusedError
from ssl import SSLError
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch

import pytest
from click.testing import CliRunner
from lightkube import ApiError
from maas.client.bones import CallError

import sunbeam.provider.maas.steps as maas_steps
from sunbeam.core.checks import DiagnosticResultType
from sunbeam.core.deployment import Networks
from sunbeam.core.deployments import DeploymentsConfig
from sunbeam.core.juju import ControllerNotFoundException
from sunbeam.core.manifest import Manifest
from sunbeam.provider.maas.client import MaasClient, _convert_raw_machine
from sunbeam.provider.maas.commands import (
    configure_cmd,
    remove_node,
    validate_deployment_cmd,
    validate_machine_cmd,
)
from sunbeam.provider.maas.deployment import (
    ROLE_NETWORK_MAPPING,
    MaasDeployment,
    RoleTags,
    StorageTags,
)
from sunbeam.provider.maas.steps import (
    ActionFailedException,
    AddMaasDeployment,
    DeploymentRolesCheck,
    IpRangesCheck,
    MaasAddMachinesToClusterdStep,
    MaasBootstrapJujuStep,
    MaasConfigDPDKStep,
    MaasConfigSRIOVStep,
    MaasConfigureMicrocephOSDStep,
    MaasCreateLoadBalancerIPPoolsStep,
    MaasDeployInfraMachinesStep,
    MaasDeployK8SApplicationStep,
    MaasDeployMachinesStep,
    MaasRemoveMachineFromClusterdStep,
    MaasScaleJujuStep,
    MaasSetOpenStackNetworkAgentsStep,
    MachineComputeNicCheck,
    MachineNetworkCheck,
    MachineRequirementsCheck,
    MachineRolesCheck,
    MachineRootDiskCheck,
    MachineStorageCheck,
    Result,
    ResultType,
    UnitNotFoundException,
    ZoneBalanceCheck,
    ZonesCheck,
)
from sunbeam.steps.certificates import DeployCertificatesProviderApplicationStep
from sunbeam.steps.cinder_volume import (
    DisableCinderVolumeServicesStep,
    RemoveCinderVolumeServicesStep,
    RemoveCinderVolumeUnitsStep,
)
from sunbeam.steps.hypervisor import (
    RemoveHypervisorReferencesStep,
    RemoveHypervisorUnitStep,
)
from sunbeam.steps.juju import RemoveJujuMachineStep
from sunbeam.steps.microceph import RemoveMicrocephOSDsStep, RemoveMicrocephUnitsStep
from sunbeam.steps.microovn import (
    ReapplyMicroOVNTerraformPlanStep,
    RemoveMicroOVNUnitsStep,
)
from sunbeam.steps.role_distributor import (
    ReapplyRoleDistributorApplicationStep,
    RemoveRoleDistributorUnitsStep,
)


class TestConvertRawMachine:
    def test_preserves_fqdn(self):
        machine_raw = {
            "system_id": "sysid",
            "hostname": "cloud-4",
            "fqdn": "cloud-4.maas",
            "blockdevice_set": [],
            "interface_set": [],
            "zone": {"name": "default"},
            "status_name": "Ready",
            "cpu_count": 4,
            "memory": 8192,
        }

        machine = _convert_raw_machine(machine_raw, None)

        assert machine["fqdn"] == "cloud-4.maas"

    def test_preserves_ovs_bridge_type(self):
        machine = _convert_raw_machine(
            {
                "system_id": "sysid",
                "hostname": "net1",
                "fqdn": "net1.maas",
                "blockdevice_set": [],
                "interface_set": [
                    {
                        "id": 1,
                        "name": "br-data",
                        "mac_address": "02:00:00:00:00:01",
                        "tags": ["neutron:physnet1"],
                        "type": "bridge",
                        "params": {"bridge_type": "ovs"},
                        "parents": ["bond1"],
                    }
                ],
                "zone": {"name": "default"},
                "status_name": "Ready",
                "cpu_count": 4,
                "memory": 8192,
            },
            None,
        )
        assert machine["nics"][0]["type"] == "bridge"
        assert machine["nics"][0]["params"] == {"bridge_type": "ovs"}
        assert machine["nics"][0]["parents"] == ["bond1"]


class TestMaasProviderBridgeSelection:
    @pytest.fixture
    def network_step(self, mocker):
        client = Mock()
        client.cluster.get_node_info.return_value = {"role": ["network"]}
        step = MaasSetOpenStackNetworkAgentsStep(
            client, Mock(), ["net1"], Mock(), "machines"
        )
        maas_machines = mocker.patch("sunbeam.provider.maas.client.list_machines")
        return step, maas_machines

    @pytest.mark.parametrize(
        "interface_type, params",
        [
            ("physical", {}),
            ("bond", {}),
            ("vlan", {}),
            ("bridge", {"bridge_type": "standard"}),
        ],
    )
    def test_tagged_ovs_bridge_and_legacy_uplink(
        self, network_step, interface_type, params
    ):
        step, maas_machines = network_step
        maas_machines.return_value = [
            {
                "hostname": "net1",
                "nics": [
                    {
                        "name": "br-data",
                        "tags": ["neutron:physnet1"],
                        "type": "bridge",
                        "params": {"bridge_type": "ovs"},
                        "parents": ["bond1", "enp9s0"],
                    },
                    {
                        "name": "dedicated",
                        "type": interface_type,
                        "params": params,
                        "tags": ["neutron:physnet2"],
                    },
                ],
            }
        ]

        assert step.is_skip(Mock()).result_type == ResultType.COMPLETED
        assert step.bridge_mappings == {
            "net1": "br-physnet2:physnet2:dedicated br-data:physnet1:bond1,enp9s0:existing"
        }

    @pytest.mark.parametrize(
        "uplink_physnet, error",
        [
            ("physnet1", "both a bridge and an uplink are tagged for physnet1"),
            ("physnet2", "generated provider bridge name br-physnet2"),
        ],
    )
    def test_conflicting_provider_tags_fail_before_apply(
        self, network_step, uplink_physnet, error
    ):
        step, maas_machines = network_step
        maas_machines.return_value = [
            {
                "hostname": "net1",
                "nics": [
                    {
                        "name": "br-physnet2",
                        "type": "bridge",
                        "tags": ["neutron:physnet1"],
                        "params": {"bridge_type": "ovs"},
                        "parents": ["bond1", "enp9s0"],
                    },
                    {
                        "name": "dedicated",
                        "type": "physical",
                        "tags": [f"neutron:{uplink_physnet}"],
                    },
                ],
            }
        ]

        result = step.is_skip(Mock())

        assert result.result_type == ResultType.FAILED
        assert error in result.message

    @pytest.mark.parametrize(
        "parents, uplink_tags, error",
        [
            ([], [], "br-data has no uplink in MAAS"),
            (
                ["bond1"],
                ["neutron:physnet2"],
                "uplink bond1 is already attached to a tagged OVS bridge",
            ),
        ],
    )
    def test_invalid_ovs_uplink_fails_before_apply(
        self, network_step, parents, uplink_tags, error
    ):
        step, maas_machines = network_step
        maas_machines.return_value = [
            {
                "hostname": "net1",
                "nics": [
                    {
                        "name": "br-data",
                        "type": "bridge",
                        "tags": ["neutron:physnet1"],
                        "params": {"bridge_type": "ovs"},
                        "parents": parents,
                    },
                    {"name": "bond1", "type": "bond", "tags": uplink_tags},
                ],
            }
        ]

        result = step.is_skip(Mock())

        assert result.result_type == ResultType.FAILED
        assert error in result.message


class TestMaasClientGetMachine:
    def test_missing_resource_tag_raises_value_error(self, mocker):
        maas_client = mocker.patch("sunbeam.provider.maas.client.maas_client")
        machines_api = Mock()
        maas_client.connect.return_value.machines.list.__self__ = machines_api
        machines_api._handler.read.side_effect = CallError(
            request={"method": "GET", "uri": "http://localhost:5240/MAAS"},
            response=Mock(status=400, reason="Bad Request"),
            content=b"No such tag(s): 'openstack-sunbeam'.",
            call=None,
        )
        client = MaasClient("http://localhost:5240/MAAS", "token", "openstack-sunbeam")

        with pytest.raises(ValueError, match="No such tag"):
            client.get_machine("node-1")

        machines_api._handler.read.assert_called_once_with(
            hostname="node-1", tags="openstack-sunbeam"
        )


class TestMaasConfigureCommand:
    def test_network_agents_include_all_microovn_nodes(
        self,
        mocker,
        tmp_path,
    ):
        client = Mock()
        nodes_by_role = {
            RoleTags.NETWORK.value: [{"name": "net-1"}],
            RoleTags.COMPUTE.value: [{"name": "compute-1"}],
            RoleTags.CONTROL.value: [{"name": "control-1"}],
        }
        client.cluster.list_nodes_by_role.side_effect = nodes_by_role.__getitem__

        tfhelper = Mock()
        tfhelper.env = {}
        tfhelper.path = tmp_path

        deployment = Mock()
        deployment.get_client.return_value = client
        deployment.get_manifest.return_value = Mock(core={}, features={})
        deployment.get_tfhelper.return_value = tfhelper
        deployment.juju_controller = "controller"
        deployment.juju_account = "account"
        deployment.openstack_machines_model = "openstack-machines"

        jhelper = Mock()
        jhelper.model_exists.return_value = True

        mocker.patch("sunbeam.provider.maas.commands.run_preflight_checks")
        mocker.patch(
            "sunbeam.provider.maas.commands.MaasClient.from_deployment",
            return_value=Mock(),
        )
        mocker.patch("sunbeam.provider.maas.commands.JujuHelper", return_value=jhelper)
        mocker.patch(
            "sunbeam.provider.maas.commands.retrieve_admin_credentials",
            return_value={
                "OS_AUTH_URL": "https://keystone.example.com",
                "OS_AUTH_VERSION": "3",
            },
        )
        run_plan = mocker.patch("sunbeam.provider.maas.commands.run_plan")
        mocker.patch(
            "sunbeam.provider.maas.commands.retrieve_dashboard_url",
            return_value="https://horizon.example.com",
        )

        result = CliRunner().invoke(configure_cmd, obj=deployment)

        assert result.exit_code == 0, result.output
        plan = run_plan.call_args.args[0]
        network_agents_step = next(
            step
            for step in plan
            if isinstance(step, maas_steps.MaasSetOpenStackNetworkAgentsStep)
        )
        assert network_agents_step.names == ["net-1", "compute-1", "control-1"]


class TestAddMaasDeployment:
    @pytest.fixture
    def add_maas_deployment(self):
        return AddMaasDeployment(
            Mock(),
            MaasDeployment(
                name="test-deployment",
                token="test_token",
                url="test_url",
            ),
        )

    def test_is_skip_with_existing_deployment(self, add_maas_deployment, step_context):
        deployments_config = DeploymentsConfig(
            active="test-deployment",
            deployments=[
                MaasDeployment(
                    name="test-deployment",
                    url="test_url2",
                    token="test_token",
                )
            ],
        )
        add_maas_deployment.deployments_config = deployments_config
        result = add_maas_deployment.is_skip(step_context)
        assert result.result_type == ResultType.FAILED

    def test_is_skip_with_no_existing_deployment(
        self, add_maas_deployment, step_context
    ):
        deployments_config = DeploymentsConfig()
        add_maas_deployment.deployments_config = deployments_config
        result = add_maas_deployment.is_skip(step_context)
        assert result.result_type == ResultType.COMPLETED

    def test_run_with_successful_connection(
        self, add_maas_deployment, mocker, step_context
    ):
        mocker.patch("sunbeam.provider.maas.client.MaasClient", autospec=True)
        result = add_maas_deployment.run(step_context)
        assert result.result_type == ResultType.COMPLETED

    def test_run_with_connection_refused_error(
        self, add_maas_deployment, mocker, step_context
    ):
        mocker.patch(
            "sunbeam.provider.maas.client.MaasClient",
            side_effect=ConnectionRefusedError("Connection refused"),
        )
        result = add_maas_deployment.run(step_context)
        assert result.result_type == ResultType.FAILED

    def test_run_with_ssl_error(self, add_maas_deployment, mocker, step_context):
        mocker.patch(
            "sunbeam.provider.maas.client.MaasClient", side_effect=SSLError("SSL error")
        )
        result = add_maas_deployment.run(step_context)
        assert result.result_type == ResultType.FAILED

    def test_run_with_call_error(self, add_maas_deployment, mocker, step_context):
        mocker.patch(
            "sunbeam.provider.maas.client.MaasClient",
            side_effect=CallError(
                request={"method": "GET", "uri": "http://localhost:5240/MAAS"},
                response=Mock(status=401, reason="unauthorized"),
                content=b"",
                call=None,
            ),
        )
        result = add_maas_deployment.run(step_context)
        assert result.result_type == ResultType.FAILED

    def test_run_with_unknown_error(self, add_maas_deployment, mocker, step_context):
        mocker.patch(
            "sunbeam.provider.maas.client.MaasClient",
            side_effect=Exception("Unknown error"),
        )
        result = add_maas_deployment.run(step_context)
        assert result.result_type == ResultType.FAILED


class TestMachineRolesCheck:
    def test_run_with_no_assigned_roles(self):
        machine = {"hostname": "test_machine", "roles": []}
        check = MachineRolesCheck(machine)
        result = check.run()
        assert result.passed == DiagnosticResultType.FAILURE
        assert result.details["machine"] == "test_machine"

    def test_run_with_assigned_roles(self):
        machine = {"hostname": "test_machine", "roles": ["role1", "role2"]}
        check = MachineRolesCheck(machine)
        result = check.run()
        assert result.passed is DiagnosticResultType.SUCCESS
        assert result.details["machine"] == "test_machine"


class TestRoleNetworkMapping:
    def test_control_role_requires_data_network(self):
        expected = {
            Networks.DATA,
            Networks.INTERNAL,
            Networks.MANAGEMENT,
            Networks.PUBLIC,
            Networks.STORAGE,
        }
        assert set(ROLE_NETWORK_MAPPING[RoleTags.CONTROL]) == expected

    def test_network_role_does_not_require_public_or_storage(self):
        """Network role nodes (OVN gateways) only need internal, management and data."""
        mapping = set(ROLE_NETWORK_MAPPING[RoleTags.NETWORK])
        assert Networks.PUBLIC not in mapping
        assert Networks.STORAGE not in mapping
        assert mapping == {Networks.INTERNAL, Networks.MANAGEMENT, Networks.DATA}


class TestMachineNetworkCheck:
    def test_run_with_incomplete_network_mapping(self, mocker):
        snap = Mock()
        mocker.patch(
            "sunbeam.provider.maas.client.get_network_mapping", return_value={}
        )
        machine = {
            "hostname": "test_machine",
            "roles": ["role1", "role2"],
            "spaces": [],
        }
        check = MachineNetworkCheck(snap, machine)
        result = check.run()
        assert result.passed is DiagnosticResultType.FAILURE
        assert result.details["machine"] == "test_machine"
        assert result.message and "network mapping" in result.message

    def test_run_with_no_assigned_roles(self, mocker):
        snap = Mock()
        mocker.patch(
            "sunbeam.provider.maas.client.get_network_mapping",
            return_value=dict.fromkeys(Networks.values(), "alpha"),
        )
        machine = {"hostname": "test_machine", "roles": [], "spaces": []}
        check = MachineNetworkCheck(snap, machine)
        result = check.run()
        assert result.passed is DiagnosticResultType.FAILURE
        assert result.details["machine"] == "test_machine"
        assert result.message and "no role assigned" in result.message

    def test_run_with_missing_spaces(self, mocker):
        snap = Mock()
        mocker.patch(
            "sunbeam.provider.maas.client.get_network_mapping",
            return_value={
                **{network.value: "alpha" for network in Networks},
                **{Networks.PUBLIC.value: "beta"},
            },
        )
        machine = {
            "hostname": "test_machine",
            "roles": [RoleTags.CONTROL.value],
            "spaces": ["alpha"],
        }
        check = MachineNetworkCheck(snap, machine)
        result = check.run()
        assert result.passed is DiagnosticResultType.FAILURE
        assert result.details["machine"] == "test_machine"
        assert result.message and "missing beta" in result.message

    def test_run_with_successful_check(self, mocker):
        snap = Mock()
        mocker.patch(
            "sunbeam.provider.maas.client.get_network_mapping",
            return_value={network.value: "alpha" for network in Networks},
        )
        machine = {
            "hostname": "test_machine",
            "roles": RoleTags.values(),
            "spaces": ["alpha"],
        }
        check = MachineNetworkCheck(snap, machine)
        result = check.run()
        assert result.passed is DiagnosticResultType.SUCCESS
        assert result.details["machine"] == "test_machine"


class TestMachineStorageCheck:
    def test_run_with_no_assigned_roles(self):
        machine = {"hostname": "test_machine", "roles": [], "storage": {}}
        check = MachineStorageCheck(machine)
        result = check.run()
        assert result.passed is DiagnosticResultType.FAILURE
        assert result.details["machine"] == "test_machine"
        assert result.message and "machine has no role assigned" in result.message


class TestValidateDeploymentCommand:
    def test_exit_nonzero_on_failed_checks(self, mocker):
        runner = CliRunner()
        deployment = MaasDeployment(name="test", token="token", url="url")

        mocker.patch("sunbeam.provider.maas.commands.run_preflight_checks")
        mocker.patch(
            "sunbeam.provider.maas.commands.MaasClient.from_deployment",
            return_value=Mock(),
        )
        mocker.patch("sunbeam.provider.maas.commands.list_machines", return_value=[])
        mocker.patch(
            "sunbeam.provider.maas.commands._run_maas_meta_checks",
            return_value=[{"passed": DiagnosticResultType.FAILURE.value}],
        )
        mocker.patch(
            "sunbeam.provider.maas.commands._save_report",
            return_value="/tmp/report.yaml",
        )

        result = runner.invoke(validate_deployment_cmd, obj=deployment)

        assert result.exit_code == 1
        assert "Validation failed" in result.output

    def test_exit_zero_on_successful_checks(self, mocker):
        runner = CliRunner()
        deployment = MaasDeployment(name="test", token="token", url="url")

        mocker.patch("sunbeam.provider.maas.commands.run_preflight_checks")
        mocker.patch(
            "sunbeam.provider.maas.commands.MaasClient.from_deployment",
            return_value=Mock(),
        )
        mocker.patch("sunbeam.provider.maas.commands.list_machines", return_value=[])
        mocker.patch(
            "sunbeam.provider.maas.commands._run_maas_meta_checks",
            return_value=[{"passed": DiagnosticResultType.SUCCESS.value}],
        )
        mocker.patch(
            "sunbeam.provider.maas.commands._save_report",
            return_value="/tmp/report.yaml",
        )

        result = runner.invoke(validate_deployment_cmd, obj=deployment)

        assert result.exit_code == 0
        assert "Validation failed" not in result.output


class TestValidateMachineCommand:
    def test_exit_nonzero_on_failed_checks(self, mocker):
        runner = CliRunner()
        deployment = MaasDeployment(name="test", token="token", url="url")

        mocker.patch("sunbeam.provider.maas.commands.run_preflight_checks")
        mocker.patch(
            "sunbeam.provider.maas.commands.MaasClient.from_deployment",
            return_value=Mock(),
        )
        mocker.patch(
            "sunbeam.provider.maas.commands.get_machine",
            return_value={"hostname": "node1"},
        )
        mocker.patch(
            "sunbeam.provider.maas.commands._run_maas_checks",
            return_value=[{"passed": DiagnosticResultType.FAILURE.value}],
        )
        mocker.patch(
            "sunbeam.provider.maas.commands._save_report",
            return_value="/tmp/report.yaml",
        )

        result = runner.invoke(validate_machine_cmd, ["node1"], obj=deployment)

        assert result.exit_code == 1
        assert "Validation failed" in result.output

    def test_exit_zero_on_successful_checks(self, mocker):
        runner = CliRunner()
        deployment = MaasDeployment(name="test", token="token", url="url")

        mocker.patch("sunbeam.provider.maas.commands.run_preflight_checks")
        mocker.patch(
            "sunbeam.provider.maas.commands.MaasClient.from_deployment",
            return_value=Mock(),
        )
        mocker.patch(
            "sunbeam.provider.maas.commands.get_machine",
            return_value={"hostname": "node1"},
        )
        mocker.patch(
            "sunbeam.provider.maas.commands._run_maas_checks",
            return_value=[
                {"passed": DiagnosticResultType.SUCCESS.value},
                {"passed": DiagnosticResultType.WARNING.value},
            ],
        )
        mocker.patch(
            "sunbeam.provider.maas.commands._save_report",
            return_value="/tmp/report.yaml",
        )

        result = runner.invoke(validate_machine_cmd, ["node1"], obj=deployment)

        assert result.exit_code == 0

    def test_run_with_not_storage_node(self):
        machine = {
            "hostname": "test_machine",
            "roles": ["role1", "role2"],
            "storage": {},
        }
        check = MachineStorageCheck(machine)
        result = check.run()
        assert result.passed is DiagnosticResultType.SUCCESS
        assert result.details["machine"] == "test_machine"
        assert result.message == "not a storage node."

    def test_run_with_no_ceph_storage(self):
        machine = {
            "hostname": "test_machine",
            "roles": [RoleTags.STORAGE.value],
            "storage": {},
        }
        check = MachineStorageCheck(machine)
        result = check.run()
        assert result.passed is DiagnosticResultType.FAILURE
        assert result.details["machine"] == "test_machine"
        assert result.message and "storage node has no ceph storage" in result.message
        assert result.diagnostics
        assert "https://maas.io/docs/how-to-use-storage-tags" in result.diagnostics

    def test_run_with_ceph_storage(self):
        machine = {
            "hostname": "test_machine",
            "roles": [RoleTags.STORAGE.value],
            "storage": {StorageTags.CEPH.value: ["/disk_a"]},
        }
        check = MachineStorageCheck(machine)
        result = check.run()
        assert result.passed is DiagnosticResultType.SUCCESS
        assert result.details["machine"] == "test_machine"
        assert result.message and StorageTags.CEPH.value in result.message


class TestMachineComputeNicCheck:
    def test_run_with_no_assigned_roles(self):
        machine = {"hostname": "test_machine", "roles": [], "nics": []}
        check = MachineComputeNicCheck(machine)
        result = check.run()
        assert result.passed is DiagnosticResultType.FAILURE
        assert result.details["machine"] == "test_machine"
        assert result.message and "machine has no role assigned" in result.message

    def test_run_with_not_compute_or_network_node(self):
        machine = {
            "hostname": "test_machine",
            "roles": ["role1", "role2"],
            "nics": [],
        }
        check = MachineComputeNicCheck(machine)
        result = check.run()
        assert result.passed is DiagnosticResultType.SUCCESS
        assert result.details["machine"] == "test_machine"
        assert result.message and "not required" in result.message

    def test_run_with_no_neutron_nic(self):
        machine = {
            "hostname": "test_machine",
            "roles": [RoleTags.COMPUTE.value],
            "nics": [],
        }
        check = MachineComputeNicCheck(machine)
        result = check.run()
        assert result.passed is DiagnosticResultType.SUCCESS
        assert result.details["machine"] == "test_machine"
        assert result.message and "not required" in result.message

    def test_run_with_neutron_nic(self):
        machine = {
            "hostname": "test_machine",
            "roles": [RoleTags.COMPUTE.value],
            "nics": [{"name": "eth0", "tags": ["neutron:physnet1"]}],
        }
        check = MachineComputeNicCheck(machine)
        result = check.run()
        assert result.passed is DiagnosticResultType.WARNING
        assert result.details["machine"] == "test_machine"
        assert result.message and "will be ignored" in result.message

    def test_run_with_different_physnet_tag(self):
        """Any compute-only neutron:<physnet> tag should warn."""
        machine = {
            "hostname": "test_machine",
            "roles": [RoleTags.COMPUTE.value],
            "nics": [{"name": "eth0", "tags": ["neutron:physnet2"]}],
        }
        check = MachineComputeNicCheck(machine)
        result = check.run()
        assert result.passed is DiagnosticResultType.WARNING


class TestMachineRootDiskCheck:
    def test_run_with_no_root_disk(self):
        machine = {"hostname": "test_machine"}
        check = MachineRootDiskCheck(machine)
        result = check.run()
        assert result.passed is DiagnosticResultType.FAILURE
        assert result.details["machine"] == "test_machine"
        assert result.message and "could not determine" in result.message

    def test_run_with_no_physical_blockdevices(self):
        machine = {
            "hostname": "test_machine",
            "root_disk": {"physical_blockdevices": []},
        }
        check = MachineRootDiskCheck(machine)
        result = check.run()
        assert result.passed is DiagnosticResultType.FAILURE
        assert result.details["machine"] == "test_machine"
        assert result.message and "could not determine" in result.message

    def test_run_with_virtual_devices_but_no_physical_devices(self):
        machine = {
            "hostname": "test_machine",
            "root_disk": {
                "physical_blockdevices": [],
                "virtual_blockdevice": {"name": "bcache01", "size": 500 * 1024**3},
                "root_partition": {"size": 500 * 1024**3},
            },
        }
        check = MachineRootDiskCheck(machine)
        result = check.run()
        assert result.passed is DiagnosticResultType.WARNING
        assert result.details["machine"] == "test_machine"
        assert result.message and "could not determine" in result.message

    def test_run_with_virtual_devices_and_physical_devices_but_not_all_ssds(self):
        machine = {
            "hostname": "test_machine",
            "root_disk": {
                "physical_blockdevices": [
                    {"name": "nvme01", "size": 1024**4, "tags": ["ssd"]},
                    {"name": "rotary-01", "size": 1024**4, "tags": ["rotary"]},
                ],
                "virtual_blockdevice": {"name": "vg0-lv0", "size": 2 * 1024**4},
                "root_partition": {"size": 500 * 1024**3},
            },
        }
        check = MachineRootDiskCheck(machine)
        result = check.run()
        assert result.passed is DiagnosticResultType.WARNING
        assert result.details["machine"] == "test_machine"
        assert result.message and "is not a SSD" in result.message

    def test_run_with_virtual_devices_and_physical_devices(self):
        machine = {
            "hostname": "test_machine",
            "root_disk": {
                "physical_blockdevices": [
                    {"name": "nvme01", "size": 1024**4, "tags": ["ssd"]},
                    {"name": "nvme02", "size": 1024**4, "tags": ["ssd"]},
                ],
                "virtual_blockdevice": {"name": "vg0-lv0", "size": 2 * 1024**4},
                "root_partition": {"size": 500 * 1024**3},
            },
        }
        check = MachineRootDiskCheck(machine)
        result = check.run()
        assert result.passed is DiagnosticResultType.SUCCESS
        assert result.details["machine"] == "test_machine"
        assert result.message and "is a SSD and is large enough" in result.message

    def test_run_with_no_ssd_tag(self):
        machine = {
            "hostname": "test_machine",
            "root_disk": {
                "physical_blockdevices": [
                    {"name": "rotary-01", "size": 1024**4, "tags": ["rotary"]}
                ],
                "root_partition": {"size": 500 * 1024**3},
            },
        }
        check = MachineRootDiskCheck(machine)
        result = check.run()
        assert result.passed is DiagnosticResultType.WARNING
        assert result.details["machine"] == "test_machine"
        assert result.message and "is not a SSD" in result.message

    def test_run_with_not_enough_space(self):
        machine = {
            "hostname": "test_machine",
            "root_disk": {
                "physical_blockdevices": [
                    {"name": "nvme01", "size": 1024**4, "tags": ["ssd"]}
                ],
                "root_partition": {"size": 1},
            },
        }
        check = MachineRootDiskCheck(machine)
        result = check.run()
        assert result.passed is DiagnosticResultType.WARNING
        assert result.details["machine"] == "test_machine"
        assert result.message and "is too small" in result.message

    def test_run_with_valid_root_disk(self):
        machine = {
            "hostname": "test_machine",
            "root_disk": {
                "physical_blockdevices": [
                    {"name": "nvme01", "size": 1024**4, "tags": ["ssd"]}
                ],
                "root_partition": {"size": 500 * 1024**3},
            },
        }
        check = MachineRootDiskCheck(machine)
        result = check.run()
        assert result.passed is DiagnosticResultType.SUCCESS
        assert result.details["machine"] == "test_machine"
        assert result.message and "is a SSD and is large enough" in result.message


class TestMachineRequirementsCheck:
    def test_run_with_insufficient_memory(self):
        machine = {
            "hostname": "test_machine",
            "cores": 16,
            "memory": 16384,  # 16GiB
            "roles": [RoleTags.CONTROL.value],
        }
        check = MachineRequirementsCheck(machine)
        result = check.run()
        assert result.passed is DiagnosticResultType.WARNING
        assert result.details["machine"] == "test_machine"
        assert result.message and "machine does not meet requirements" in result.message

    def test_run_with_insufficient_cores(self):
        machine = {
            "hostname": "test_machine",
            "cores": 8,
            "memory": 32768,  # 32GiB
            "roles": [RoleTags.CONTROL.value],
        }
        check = MachineRequirementsCheck(machine)
        result = check.run()
        assert result.passed is DiagnosticResultType.WARNING
        assert result.details["machine"] == "test_machine"
        assert result.message and "machine does not meet requirements" in result.message

    def test_run_with_sufficient_resources(self):
        machine = {
            "hostname": "test_machine",
            "cores": 16,
            "memory": 32768,  # 32GB
            "roles": [RoleTags.CONTROL.value],
        }
        check = MachineRequirementsCheck(machine)
        result = check.run()
        assert result.passed is DiagnosticResultType.SUCCESS
        assert result.details["machine"] == "test_machine"


class TestDeploymentRolesCheck:
    def test_run_with_insufficient_roles(self):
        machines = [
            {"hostname": "machine1", "roles": ["role1", "role2"]},
            {"hostname": "machine2", "roles": ["role1"]},
            {"hostname": "machine3", "roles": ["role2"]},
        ]
        check = DeploymentRolesCheck(machines, "Role", "role1", min_count=3)
        result = check.run()
        assert result.passed is DiagnosticResultType.WARNING
        assert result.message and "less than 3 Role" in result.message

    def test_run_with_sufficient_roles(self):
        machines = [
            {"hostname": "machine1", "roles": ["role1", "role2"]},
            {"hostname": "machine2", "roles": ["role1"]},
            {"hostname": "machine3", "roles": ["role1"]},
        ]
        check = DeploymentRolesCheck(machines, "Role", "role1", min_count=3)
        result = check.run()
        assert result.passed is DiagnosticResultType.SUCCESS
        assert result.message == "Role: 3"


class TestZonesCheck:
    def test_run_with_one_zone(self):
        zones = ["zone1"]
        check = ZonesCheck(zones)
        result = check.run()
        assert result.passed is DiagnosticResultType.SUCCESS
        assert result.message == "1 zone(s)"

    def test_run_with_two_zones(self):
        zones = ["zone1", "zone2"]
        check = ZonesCheck(zones)
        result = check.run()
        assert result.passed is DiagnosticResultType.WARNING
        assert result.message == "deployment has 2 zones"

    def test_run_with_three_zones(self):
        zones = ["zone1", "zone2", "zone3"]
        check = ZonesCheck(zones)
        result = check.run()
        assert result.passed is DiagnosticResultType.SUCCESS
        assert result.message == "3 zone(s)"


class TestZoneBalanceCheck:
    def test_run_with_balanced_roles(self):
        machines = {
            "zone1": [
                {"roles": [RoleTags.CONTROL.value, RoleTags.STORAGE.value]},
                {"roles": [RoleTags.CONTROL.value, RoleTags.COMPUTE.value]},
            ],
            "zone2": [
                {"roles": [RoleTags.CONTROL.value, RoleTags.STORAGE.value]},
                {"roles": [RoleTags.CONTROL.value, RoleTags.COMPUTE.value]},
            ],
        }
        check = ZoneBalanceCheck(machines)
        result = check.run()
        assert result.passed is DiagnosticResultType.SUCCESS
        assert result.message == "deployment is balanced"

    def test_run_with_unbalanced_roles(self):
        machines = {
            "zone1": [
                {"roles": [RoleTags.CONTROL.value, RoleTags.STORAGE.value]},
                {"roles": [RoleTags.CONTROL.value, RoleTags.COMPUTE.value]},
            ],
            "zone2": [
                {"roles": [RoleTags.CONTROL.value, RoleTags.STORAGE.value]},
                {"roles": [RoleTags.CONTROL.value]},
            ],
        }
        check = ZoneBalanceCheck(machines)
        result = check.run()
        assert result.passed is DiagnosticResultType.WARNING
        assert result.message and "compute distribution is unbalanced" in result.message


class TestIpRangesCheck:
    def test_run_with_missing_network_mapping(self, mocker):
        client = Mock()
        deployment = Mock()
        deployment.network_mapping = {}
        check = IpRangesCheck(client, deployment)
        result = check.run()
        assert result.passed is DiagnosticResultType.FAILURE
        assert result.diagnostics and "network mapping" in result.diagnostics

    def test_run_with_missing_public_ip_ranges(self, mocker):
        client = Mock()
        deployment = Mock()
        deployment.network_mapping = {
            **{
                network.value: "data"
                for network in Networks
                if network != Networks.PUBLIC
            },
            **{Networks.PUBLIC.value: "public_space"},
        }
        deployment.public_api_label = "public_api"
        get_ip_ranges_from_space_mock = mocker.patch(
            "sunbeam.provider.maas.client.get_ip_ranges_from_space", return_value={}
        )
        check = IpRangesCheck(client, deployment)
        result = check.run()
        assert result.passed is DiagnosticResultType.FAILURE
        assert result.diagnostics and deployment.public_api_label in result.diagnostics
        get_ip_ranges_from_space_mock.assert_any_call(client, "public_space")

    def test_run_with_missing_internal_ip_ranges(self, mocker):
        client = Mock()
        deployment = Mock()
        deployment.network_mapping = {
            **{
                network.value: "data"
                for network in Networks
                if network != Networks.INTERNAL
            },
            **{Networks.INTERNAL.value: "internal_space"},
        }
        deployment.public_api_label = "public_api"
        deployment.internal_api_label = "internal_api"

        public_ip_ranges = {
            "any_cidr": [
                {
                    "start": "192.168.0.1",
                    "end": "192.168.0.10",
                    "label": "public_api",
                },
            ]
        }

        get_ip_ranges_from_space_mock = mocker.patch(
            "sunbeam.provider.maas.client.get_ip_ranges_from_space",
            side_effect=[public_ip_ranges, {}],
        )
        check = IpRangesCheck(client, deployment)
        result = check.run()
        assert result.passed is DiagnosticResultType.FAILURE
        assert (
            result.diagnostics and deployment.internal_api_label in result.diagnostics
        )
        get_ip_ranges_from_space_mock.assert_any_call(client, "internal_space")

    def test_run_with_successful_check(self, mocker):
        client = Mock()
        deployment = Mock()
        deployment.network_mapping = {
            Networks.PUBLIC.value: "public_space",
            Networks.INTERNAL.value: "internal_space",
            **{
                network.value: "data"
                for network in Networks
                if network not in (Networks.PUBLIC, Networks.INTERNAL)
            },
        }
        deployment.public_api_label = "public_api"
        deployment.internal_api_label = "internal_api"

        public_ip_ranges = {
            "192.168.0.0/24": [
                {
                    "start": "192.168.0.1",
                    "end": "192.168.0.10",
                    "label": "public_api",
                }
            ]
        }
        internal_ip_ranges = {
            "10.0.0.0/24": [
                {
                    "start": "10.0.0.1",
                    "end": "10.0.0.10",
                    "label": "internal_api",
                }
            ]
        }

        get_ip_ranges_from_space_mock = mocker.patch(
            "sunbeam.provider.maas.client.get_ip_ranges_from_space",
            side_effect=[public_ip_ranges, internal_ip_ranges],
        )
        check = IpRangesCheck(client, deployment)
        result = check.run()
        assert result.passed is DiagnosticResultType.SUCCESS
        get_ip_ranges_from_space_mock.assert_any_call(client, "public_space")
        get_ip_ranges_from_space_mock.assert_any_call(client, "internal_space")


class TestMaasBootstrapJujuStep:
    @pytest.mark.parametrize(
        ("base", "expected"), [(None, "ubuntu@26.04"), ("ubuntu@24.04", "ubuntu@24.04")]
    )
    def test_bootstrap_base(self, snap, mocker, base, expected):
        mocker.patch.object(maas_steps, "Snap", return_value=snap)
        bootstrap_args = ["--bootstrap-constraints", "root-disk=5G"]
        step = MaasBootstrapJujuStep(
            Mock(),
            "test_cloud",
            "maas",
            "controller",
            "password",
            bootstrap_args,
            base=base,
        )

        assert (
            step.bootstrap_args[step.bootstrap_args.index("--bootstrap-base") + 1]
            == expected
        )
        assert bootstrap_args == ["--bootstrap-constraints", "root-disk=5G"]

    def test_is_skip_with_no_machines(self, snap, mocker, step_context):
        maas_client = Mock()
        mocker.patch(
            "sunbeam.provider.maas.client.list_machines",
            return_value=[],
        )
        mocker.patch.object(maas_steps, "Snap", return_value=snap)
        step = MaasBootstrapJujuStep(
            maas_client=maas_client,
            cloud="test_cloud",
            cloud_type="test_cloud_type",
            controller="test_controller",
            password="test_password",
        )
        result = step.is_skip(step_context)
        assert result.result_type == ResultType.FAILED
        assert result.message and "No machines with tag" in result.message

    def test_is_skip_with_multiple_machines(self, snap, mocker, step_context):
        maas_client = Mock()
        mocker.patch(
            "sunbeam.provider.maas.client.list_machines",
            return_value=[
                {"hostname": "machine1", "system_id": "1st"},
                {"hostname": "machine2", "system_id": "2nd"},
            ],
        )
        mocker.patch(
            "sunbeam.steps.juju.BootstrapJujuStep.is_skip",
            return_value=Result(ResultType.COMPLETED),
        )
        mocker.patch.object(maas_steps, "Snap", return_value=snap)
        step = MaasBootstrapJujuStep(
            maas_client=maas_client,
            cloud="test_cloud",
            cloud_type="test_cloud_type",
            controller="test_controller",
            password="test_password",
        )
        result = step.is_skip(step_context)
        assert result.result_type == ResultType.COMPLETED
        assert "--to" in step.bootstrap_args
        assert step.bootstrap_args[-1].endswith("1st")

    def test_is_skip_with_single_machine(self, snap, mocker, step_context):
        maas_client = Mock()
        mocker.patch(
            "sunbeam.provider.maas.client.list_machines",
            return_value=[
                {"hostname": "machine1", "system_id": "1st"},
            ],
        )
        mocker.patch(
            "sunbeam.steps.juju.BootstrapJujuStep.is_skip",
            return_value=Result(ResultType.COMPLETED),
        )
        mocker.patch.object(maas_steps, "Snap", return_value=snap)
        step = MaasBootstrapJujuStep(
            maas_client=maas_client,
            cloud="test_cloud",
            cloud_type="test_cloud_type",
            controller="test_controller",
            password="test_password",
        )
        result = step.is_skip(step_context)
        assert result.result_type == ResultType.COMPLETED
        assert "--to" in step.bootstrap_args
        assert step.bootstrap_args[-1].endswith("1st")


class TestMaasScaleJujuStep:
    def test_is_skip_with_controller_not_found(self, mocker, step_context):
        maas_client = mocker.Mock()
        controller = "test_controller"
        step = MaasScaleJujuStep(maas_client, controller)
        mocker.patch.object(
            step,
            "get_controller",
            side_effect=ControllerNotFoundException("Controller not found"),
        )
        result = step.is_skip(step_context)
        assert result.result_type == ResultType.FAILED
        assert result.message == f"Controller {controller} not found"

    def test_is_skip_with_no_registered_machines(self, mocker, step_context):
        maas_client = mocker.Mock()
        controller = "test_controller"
        step = MaasScaleJujuStep(maas_client, controller)
        mocker.patch.object(
            step, "get_controller", return_value={"controller-machines": None}
        )
        result = step.is_skip(step_context)
        assert result.result_type == ResultType.FAILED
        assert result.message == f"Controller {controller} has no machines registered."

    def _controller_machines_raw(self) -> list[dict]:
        return [
            {
                "hostname": "c-1",
                "blockdevice_set": [],
                "interface_set": [],
                "zone": {"name": "default"},
                "tag_names": [RoleTags.JUJU_CONTROLLER.value],
                "status_name": "deployed",
                "cpu_count": 4,
                "memory": 32768,
            },
            {
                "hostname": "c-1",
                "blockdevice_set": [],
                "interface_set": [],
                "zone": {"name": "default"},
                "tag_names": [RoleTags.JUJU_CONTROLLER.value],
                "status_name": "deployed",
                "cpu_count": 4,
                "memory": 32768,
            },
        ]

    def test_is_skip_with_already_correct_number_of_controllers(
        self, mocker, step_context
    ):
        maas_client = mocker.Mock(
            list_machines=Mock(return_value=self._controller_machines_raw())
        )
        controller = "test_controller"
        step = MaasScaleJujuStep(maas_client, controller)
        step.n = 2
        mocker.patch.object(
            step, "get_controller", return_value={"controller-machines": [1, 2]}
        )
        result = step.is_skip(step_context)
        assert result.result_type == ResultType.SKIPPED

    def test_is_skip_with_cannot_scale_down_controllers(self, mocker, step_context):
        maas_client = mocker.Mock(
            list_machines=Mock(return_value=self._controller_machines_raw())
        )
        controller = "test_controller"
        step = MaasScaleJujuStep(maas_client, controller)
        step.n = 1
        mocker.patch.object(
            step, "get_controller", return_value={"controller-machines": [1, 2]}
        )
        result = step.is_skip(step_context)
        assert result.result_type == ResultType.FAILED
        assert result.message == f"Can't scale down controllers from 2 to {step.n}."

    def test_is_skip_with_insufficient_juju_controllers(self, mocker, step_context):
        maas_client = mocker.Mock()
        controller = "test_controller"
        step = MaasScaleJujuStep(maas_client, controller)
        step.n = 3
        mocker.patch.object(
            step, "get_controller", return_value={"controller-machines": [1, 2]}
        )
        mocker.patch(
            "sunbeam.provider.maas.client.list_machines",
            side_effect=[
                [
                    {"hostname": "machine1", "system_id": "1st"},
                    {"hostname": "machine2", "system_id": "2nd"},
                ],
                [],
            ],
        )
        result = step.is_skip(step_context)
        assert result.result_type == ResultType.SKIPPED

    def test_is_skip_with_completed(self, mocker, step_context):
        maas_client = mocker.Mock()
        controller = "test_controller"
        step = MaasScaleJujuStep(maas_client, controller)
        step.n = 3
        mocker.patch.object(
            step,
            "get_controller",
            return_value={"controller-machines": {"1": {"instance-id": "1st"}}},
        )
        mocker.patch(
            "sunbeam.provider.maas.client.list_machines",
            return_value=[
                {"hostname": "machine1", "system_id": "1st"},
                {"hostname": "machine2", "system_id": "2nd"},
                {"hostname": "machine3", "system_id": "3rd"},
            ],
        )
        result = step.is_skip(step_context)
        assert result.result_type == ResultType.COMPLETED

    def test_is_skip_with_no_region_controller_machines(self, mocker, step_context):
        """Test that the step continues when no region controller machines are found."""
        maas_client = mocker.Mock()
        controller = "test_controller"
        step = MaasScaleJujuStep(maas_client, controller)
        step.n = 3
        mocker.patch.object(
            step,
            "get_controller",
            return_value={"controller-machines": {"1": {"instance-id": "1st"}}},
        )
        # First call returns juju-controller machines, second call raises ValueError
        mocker.patch(
            "sunbeam.provider.maas.client.list_machines",
            side_effect=[
                [
                    {"hostname": "machine1", "system_id": "1st"},
                    {"hostname": "machine2", "system_id": "2nd"},
                    {"hostname": "machine3", "system_id": "3rd"},
                ],
                ValueError(
                    "No machines found"
                ),  # Simulates no region controller machines
            ],
        )
        result = step.is_skip(step_context)
        # Should complete successfully even without region controller machines
        assert result.result_type == ResultType.COMPLETED
        assert "--to" in " ".join(step.extra_args)


class TestMaasAddMachinesToClusterdStep:
    @pytest.fixture
    def maas_add_machines_to_clusterd_step(self):
        client = Mock()
        maas_client = Mock()
        return MaasAddMachinesToClusterdStep(client, maas_client)

    def test_is_skip_with_no_filtered_machines(
        self,
        mocker,
        maas_add_machines_to_clusterd_step,
        step_context,
    ):
        mocker.patch("sunbeam.provider.maas.client.list_machines", return_value=[])
        result = maas_add_machines_to_clusterd_step.is_skip(step_context)
        assert result.result_type == ResultType.FAILED
        assert result.message == "Maas deployment has no machines."

    def test_is_skip_with_filtered_machines(
        self,
        mocker,
        maas_add_machines_to_clusterd_step,
        step_context,
    ):
        mocker.patch(
            "sunbeam.provider.maas.client.list_machines",
            return_value=[
                {"hostname": "machine1", "roles": [RoleTags.CONTROL.value]},
                {"hostname": "machine2", "roles": [RoleTags.COMPUTE.value]},
            ],
        )
        maas_add_machines_to_clusterd_step.client.cluster.list_nodes.return_value = []
        result = maas_add_machines_to_clusterd_step.is_skip(step_context)
        assert result.result_type == ResultType.COMPLETED

    def test_run_with_no_machines_and_nodes(
        self, maas_add_machines_to_clusterd_step, step_context
    ):
        maas_add_machines_to_clusterd_step.machines = None
        maas_add_machines_to_clusterd_step.nodes = None
        result = maas_add_machines_to_clusterd_step.run(step_context)
        assert result.result_type == ResultType.FAILED
        assert result.message == "No machines to add / node to update."

    def test_run_with_machines_and_nodes(
        self, maas_add_machines_to_clusterd_step, step_context
    ):
        maas_add_machines_to_clusterd_step.machines = [
            {
                "hostname": "machine1",
                "roles": [RoleTags.CONTROL.value],
                "system_id": "1st",
                "architecture": "amd64",
                "is_dpu": False,
                "image_name": "",
            },
            {
                "hostname": "machine2",
                "roles": [RoleTags.COMPUTE.value],
                "system_id": "2nd",
                "architecture": "arm64",
                "is_dpu": True,
                "image_name": "bf-3.2.1-v2-ovs-hack",
            },
        ]
        maas_add_machines_to_clusterd_step.nodes = [
            {
                "hostname": "machine1",
                "roles": [RoleTags.CONTROL.value],
                "system_id": "1st",
                "architecture": "amd64",
                "is_dpu": False,
                "image_name": "",
            },
            {
                "hostname": "machine2",
                "roles": [RoleTags.COMPUTE.value],
                "system_id": "2nd",
                "architecture": "arm64",
                "is_dpu": True,
                "image_name": "bf-3.2.1-v2-ovs-hack",
            },
        ]
        maas_add_machines_to_clusterd_step.maas_client.ensure_boot_resource_name_exists.return_value = None
        result = maas_add_machines_to_clusterd_step.run(step_context)
        assert result.result_type == ResultType.COMPLETED
        maas_add_machines_to_clusterd_step.client.cluster.add_node_info.assert_any_call(
            "machine2",
            [RoleTags.COMPUTE.value],
            systemid="2nd",
            arch="arm64",
            is_dpu=True,
            image_name="bf-3.2.1-v2-ovs-hack",
        )
        maas_add_machines_to_clusterd_step.client.cluster.update_node_info.assert_any_call(
            "machine2",
            [RoleTags.COMPUTE.value],
            systemid="2nd",
            arch="arm64",
            is_dpu=True,
            image_name="bf-3.2.1-v2-ovs-hack",
        )

    def test_run_fails_when_dpu_image_tag_does_not_exist_in_maas(
        self, maas_add_machines_to_clusterd_step, step_context
    ):
        maas_add_machines_to_clusterd_step.machines = [
            {
                "hostname": "pc8a-rb3-n4-dpu",
                "roles": [RoleTags.NETWORK.value],
                "system_id": "dpu-sys",
                "architecture": "arm64",
                "is_dpu": True,
                "image_name": "missing-image",
            }
        ]
        maas_add_machines_to_clusterd_step.nodes = []
        maas_add_machines_to_clusterd_step.maas_client.ensure_boot_resource_name_exists.side_effect = ValueError(
            "Image with name missing-image is missing from maas boot-resources"
        )

        result = maas_add_machines_to_clusterd_step.run(step_context)

        assert result.result_type == ResultType.FAILED
        assert result.message == (
            "Image with name missing-image is missing from maas boot-resources"
        )


class TestMaasDeployMachinesStep:
    @pytest.fixture
    def maas_deploy_machines_step(self):
        deployment = Mock()
        deployment.resource_tag = "test-tag"
        client = Mock()
        jhelper = Mock()
        model = "test_model"
        return MaasDeployMachinesStep(deployment, client, jhelper, model)

    @pytest.fixture
    def step_with_dpu_image_tag(self):
        """Step configured for a clusterd node with a dpu-image tag."""
        deployment = Mock()
        deployment.resource_tag = "test-tag"
        client = Mock()
        jhelper = Mock()
        model = "test_model"
        manifest = Manifest.model_validate(
            {"core": {"config": {"maas_base": "ubuntu@26.04"}}}
        )
        return MaasDeployMachinesStep(deployment, client, jhelper, model, manifest)

    def test_is_skip_with_no_clusterd_nodes(
        self, maas_deploy_machines_step, step_context
    ):
        maas_deploy_machines_step.client.cluster.list_nodes.return_value = []
        result = maas_deploy_machines_step.is_skip(step_context)
        assert result.result_type == ResultType.FAILED
        assert result.message == "No machines found in clusterd."

    def test_is_skip_with_juju_controller_nodes(
        self, maas_deploy_machines_step, step_context
    ):
        maas_deploy_machines_step.client.cluster.list_nodes.return_value = [
            {"name": "test_node", "machineid": 1, "role": ["juju-controller"]}
        ]
        result = maas_deploy_machines_step.is_skip(step_context)
        assert result.result_type == ResultType.SKIPPED

    def test_is_skip_with_infra_nodes(self, maas_deploy_machines_step, step_context):
        maas_deploy_machines_step.client.cluster.list_nodes.return_value = [
            {"name": "test_node", "machineid": 1, "role": ["sunbeam"]}
        ]
        result = maas_deploy_machines_step.is_skip(step_context)
        assert result.result_type == ResultType.SKIPPED

    def test_is_skip_with_existing_machine_id(
        self, maas_deploy_machines_step, step_context
    ):
        maas_deploy_machines_step.client.cluster.list_nodes.return_value = [
            {"name": "test_node", "machineid": 1, "systemid": "abc"}
        ]
        maas_deploy_machines_step.jhelper.get_machines.return_value = {
            "2": Mock(hostname="test_node", instance_id="abc")
        }
        result = maas_deploy_machines_step.is_skip(step_context)
        assert result.result_type == ResultType.FAILED
        msg = (
            "Machine test_node already exists in model test_model with id 2,"
            " expected the id 1."
        )
        assert result.message == msg

    def test_is_skip_matches_dpu_by_system_id_when_hostname_differs(
        self, maas_deploy_machines_step, step_context
    ):
        maas_deploy_machines_step.client.cluster.list_nodes.return_value = [
            {
                "name": "pc8a-rb3-n4-dpu",
                "machineid": -1,
                "systemid": "8fhqbs",
                "is_dpu": True,
            }
        ]
        maas_deploy_machines_step.jhelper.get_machines.return_value = {
            "54": Mock(
                hostname="packer-ubuntu",
                instance_id="8fhqbs",
                display_name="pc8a-rb3-n4-dpu",
            )
        }
        result = maas_deploy_machines_step.is_skip(step_context)
        assert result.result_type == ResultType.COMPLETED
        assert maas_deploy_machines_step.nodes_to_deploy == []
        assert len(maas_deploy_machines_step.nodes_to_update) == 1

    def test_is_skip_with_nodes_to_deploy(
        self, maas_deploy_machines_step, step_context
    ):
        maas_deploy_machines_step.client.cluster.list_nodes.return_value = [
            {"name": "test_node", "machineid": -1}
        ]
        maas_deploy_machines_step.jhelper.get_machines.return_value = {}
        result = maas_deploy_machines_step.is_skip(step_context)
        assert result.result_type == ResultType.COMPLETED

    @pytest.mark.parametrize(
        ("configured_base", "custom_role", "incompatible_app"),
        [
            ("ubuntu@26.04", "network", "MicroOVN"),
            ("ubuntu@24.04", "network", None),
            ("ubuntu@26.04", "storage", "Sunbeam Machine"),
        ],
    )
    def test_rejects_incompatible_charm_bases_before_provisioning(
        self,
        maas_deploy_machines_step,
        step_context,
        configured_base,
        custom_role,
        incompatible_app,
    ):
        step = maas_deploy_machines_step
        step.requested_base = configured_base
        step.client.cluster.list_nodes.return_value = [
            {"name": "control", "machineid": -1, "role": ["control"]},
            {
                "name": "dpu",
                "machineid": -1,
                "role": [custom_role],
                "image_name": "custom-dpu",
            },
        ]
        step.jhelper.get_machines.return_value = {}

        result = step.is_skip(step_context)

        if incompatible_app:
            assert result.result_type == ResultType.FAILED
            assert f"{incompatible_app} requires one Ubuntu base" in result.message
            assert "ubuntu@24.04, ubuntu@26.04" in result.message
        else:
            assert result.result_type == ResultType.COMPLETED
        step.jhelper.add_machine.assert_not_called()

    @pytest.mark.parametrize("existing_base", ["24.04", "26.04"])
    def test_add_node_infers_existing_workload_base(
        self, maas_deploy_machines_step, step_context, existing_base
    ):
        step = maas_deploy_machines_step
        step.client.cluster.list_nodes.return_value = [
            {"name": "existing", "machineid": 1, "systemid": "old"},
            {"name": "joining", "machineid": -1, "systemid": "new"},
        ]
        step.jhelper.get_machines.return_value = {
            "1": Mock(
                hostname="existing",
                instance_id="old",
                base=SimpleNamespace(name="ubuntu", channel=existing_base),
            )
        }
        step.jhelper.add_machine.return_value = "2"

        expected = (
            ResultType.FAILED if existing_base == "24.04" else ResultType.COMPLETED
        )
        result = step.is_skip(step_context)
        assert result.result_type == expected
        if expected == ResultType.COMPLETED:
            assert step.run(step_context).result_type == ResultType.COMPLETED
            assert step.jhelper.add_machine.call_args.kwargs["base"] == (
                f"ubuntu@{existing_base}"
            )
        else:
            assert "Cannot infer one Ubuntu base" in result.message

    def test_run(self, maas_deploy_machines_step, step_context):
        maas_deploy_machines_step.nodes_to_deploy = [
            {"name": "test_node1", "systemid": "1st"},
            {"name": "test_node2", "systemid": "2nd"},
        ]
        maas_deploy_machines_step.nodes_to_update = [
            {"name": "test_node3"},
            {"name": "test_node4"},
        ]
        maas_deploy_machines_step.jhelper.get_machines.return_value = {
            "1": Mock(hostname="test_node3", id=1),
            "2": Mock(hostname="test_node4", id=2),
        }

        maas_deploy_machines_step.jhelper.add_machine.side_effect = ["0", "1"]
        result = maas_deploy_machines_step.run(step_context)
        assert result.result_type == ResultType.COMPLETED
        assert maas_deploy_machines_step.client.cluster.update_node_info.call_count == 4
        for add_machine in maas_deploy_machines_step.jhelper.add_machine.call_args_list:
            assert add_machine.kwargs["base"] == "ubuntu@26.04"
        assert (
            maas_deploy_machines_step.jhelper.wait_all_machines_deployed.call_count == 1
        )

    def test_get_node_constraints_returns_default_without_dpu_image_tag(
        self, maas_deploy_machines_step
    ):
        """No image_name in clusterd → only default tag constraint."""
        node = {"name": "n1", "systemid": "s1", "arch": "arm64"}
        constraints = maas_deploy_machines_step._get_node_constraints(node)
        assert constraints == ["tags=test-tag", "arch=arm64"]

    def test_get_node_constraints_adds_image_id_from_clusterd(
        self, step_with_dpu_image_tag
    ):
        """arm64 node with image_name in clusterd → adds image-id constraint."""
        step = step_with_dpu_image_tag
        constraints = step._get_node_constraints(
            {
                "name": "n4-dpu",
                "systemid": "arm-sys",
                "arch": "arm64",
                "image_name": "bf-3.2.1-v2-ovs-hack",
            }
        )
        assert "tags=test-tag" in constraints
        assert "image-id=bf-3.2.1-v2-ovs-hack" in constraints
        assert "arch=arm64" in constraints

    def test_get_node_constraints_no_image_id_for_amd64_node(
        self, step_with_dpu_image_tag
    ):
        """amd64 node without image_name → no image-id constraint."""
        step = step_with_dpu_image_tag
        constraints = step._get_node_constraints(
            {"name": "n1", "systemid": "x86-sys", "arch": "amd64"}
        )
        assert constraints == ["tags=test-tag"]
        assert "image-id=bf-3.2.1-v2-ovs-hack" not in constraints

    def test_run_uses_image_id_constraint_for_arm64_and_default_for_amd64(
        self, step_with_dpu_image_tag, step_context
    ):
        """Mixed cluster: arm64 DPU gets image-id constraint, amd64 does not."""
        step = step_with_dpu_image_tag
        step.nodes_to_deploy = [
            {"name": "n1-x86", "systemid": "x86-sys", "arch": "amd64"},
            {
                "name": "n4-dpu",
                "systemid": "arm-sys",
                "arch": "arm64",
                "is_dpu": True,
                "image_name": "bf-3.2.1-v2-ovs-hack",
            },
        ]
        step.nodes_to_update = []
        step.jhelper.add_machine.side_effect = ["0", "1"]
        step.jhelper.get_machines.return_value = {}

        result = step.run(step_context)

        assert result.result_type == ResultType.COMPLETED
        calls = step.jhelper.add_machine.call_args_list
        # First batch (non-DPU) deploys x86 before DPU
        assert calls[0].kwargs["base"] == "ubuntu@26.04"
        assert calls[1].kwargs["base"] == "ubuntu@24.04"
        assert calls[0].kwargs["constraints"] == ["tags=test-tag"]
        arm_constraints = calls[1].kwargs["constraints"]
        assert "tags=test-tag" in arm_constraints
        assert "image-id=bf-3.2.1-v2-ovs-hack" in arm_constraints
        assert "arch=arm64" in arm_constraints
        assert step.jhelper.wait_all_machines_deployed.call_count == 2

    def test_run_deploys_non_dpu_before_dpu(
        self, maas_deploy_machines_step, step_context
    ):
        step = maas_deploy_machines_step
        step.nodes_to_deploy = [
            {
                "name": "pc8a-rb3-n4-dpu",
                "systemid": "dpu-sys",
                "is_dpu": True,
            },
            {"name": "pc8a-rb3-n4", "systemid": "host-sys", "is_dpu": False},
        ]
        step.nodes_to_update = []
        step.jhelper.add_machine.side_effect = ["9", "10"]
        step.jhelper.get_machines.return_value = {}

        result = step.run(step_context)

        assert result.result_type == ResultType.COMPLETED
        calls = step.jhelper.add_machine.call_args_list
        assert calls[0].args[0] == "system-id=host-sys"
        assert calls[1].args[0] == "system-id=dpu-sys"
        assert step.jhelper.wait_all_machines_deployed.call_count == 2


class TestMaasDeployInfraMachinesStep:
    @pytest.fixture
    def maas_deploy_machines_step(self):
        maas_client = Mock()
        deployment = Mock()
        deployment.resource_tag = "test-tag"
        jhelper = Mock()
        model = "test_model"
        return MaasDeployInfraMachinesStep(maas_client, deployment, jhelper, model)

    def test_is_skip(self, mocker, maas_deploy_machines_step, step_context):
        mocker.patch(
            "sunbeam.provider.maas.client.list_machines",
            return_value=[
                {
                    "hostname": "test_node1",
                    "system_id": "1st",
                    "roles": [RoleTags.SUNBEAM.value],
                }
            ],
        )
        maas_deploy_machines_step.jhelper.get_machines.return_value = {}
        result = maas_deploy_machines_step.is_skip(step_context)
        assert result.result_type == ResultType.COMPLETED

    def test_is_skip_no_infra_nodes(
        self, mocker, maas_deploy_machines_step, step_context
    ):
        mocker.patch("sunbeam.provider.maas.client.list_machines", return_value=[])
        maas_deploy_machines_step.jhelper.get_machines.return_value = {}
        result = maas_deploy_machines_step.is_skip(step_context)
        assert result.result_type == ResultType.FAILED

    def test_is_skip_all_infra_nodes_deployed(
        self, mocker, maas_deploy_machines_step, step_context
    ):
        mocker.patch(
            "sunbeam.provider.maas.client.list_machines",
            return_value=[
                {
                    "hostname": "test_node1",
                    "system_id": "1st",
                    "roles": [RoleTags.SUNBEAM.value],
                }
            ],
        )
        maas_deploy_machines_step.jhelper.get_machines.return_value = {
            "1": Mock(hostname="test_node1")
        }
        result = maas_deploy_machines_step.is_skip(step_context)
        assert result.result_type == ResultType.SKIPPED

    @pytest.mark.parametrize("base", [None, "ubuntu@24.04"])
    def test_run(self, maas_deploy_machines_step, step_context, base):
        old_step = maas_deploy_machines_step
        maas_deploy_machines_step = MaasDeployInfraMachinesStep(
            old_step.maas_client,
            old_step.deployment,
            old_step.jhelper,
            old_step.model,
            base=base,
        )
        maas_deploy_machines_step.machines_to_deploy = [
            {
                "hostname": "test_node1",
                "system_id": "1st",
                "roles": [RoleTags.SUNBEAM.value],
            },
            {
                "hostname": "test_node2",
                "system_id": "2nd",
                "roles": [RoleTags.SUNBEAM.value],
            },
        ]
        result = maas_deploy_machines_step.run(step_context)
        assert result.result_type == ResultType.COMPLETED
        assert maas_deploy_machines_step.jhelper.add_machine.call_count == 2
        for add_machine in maas_deploy_machines_step.jhelper.add_machine.call_args_list:
            assert add_machine.args[2] == (base or "ubuntu@26.04")
        assert (
            maas_deploy_machines_step.jhelper.wait_all_machines_deployed.call_count == 1
        )


def test_maas_certificates_use_target_machine_base(step_context):
    jhelper = Mock()
    jhelper.get_machines.return_value = {"4": Mock(), "5": Mock()}
    jhelper.get_deployment_charm_base.return_value = "ubuntu@26.04"
    step = DeployCertificatesProviderApplicationStep(jhelper, Manifest(), "infra")

    assert step.run(step_context).result_type == ResultType.COMPLETED
    jhelper.get_deployment_charm_base.assert_called_once_with(
        "infra", "tls-operator", machine_ids=["4"]
    )
    assert jhelper.deploy.call_args.kwargs["base"] == "ubuntu@26.04"
    assert jhelper.deploy.call_args.kwargs["to"] == ["4"]


class TestMaasConfigureMicrocephOSDStep:
    @pytest.fixture
    def jhelper(self):
        jhelper = Mock()
        jhelper.get_leader_unit = Mock(return_value="leader_unit")
        jhelper.get_unit_from_machine = Mock(return_value="unit/1")
        jhelper.get_model = Mock()
        jhelper.get_model_closing = Mock()
        return jhelper

    @pytest.fixture
    def step(self, jhelper):
        client = Mock()
        maas_client = Mock()
        manifest = Mock()
        names = ["machine1", "machine2"]
        step = MaasConfigureMicrocephOSDStep(
            client, maas_client, jhelper, names, manifest, "test-model"
        )
        return step

    @pytest.fixture
    def microceph_disks(self):
        return {
            "machine1": {
                "osds": ["/dev/sdb", "/dev/sdc"],
                "unpartitioned_disks": ["/dev/sdd"],
                "unit": "unit/1",
            },
            "machine2": {
                "osds": ["/dev/sde"],
                "unpartitioned_disks": ["/dev/sdf", "/dev/sdg"],
                "unit": "unit/2",
            },
        }

    @pytest.fixture
    def maas_disks(self):
        return {
            "machine1": ["/dev/sdb", "/dev/sdc"],
            "machine2": ["/dev/sde", "/dev/sdf"],
        }

    @pytest.fixture
    def step_with_disks(self, step, microceph_disks, maas_disks):
        step._get_microceph_disks = Mock(return_value=microceph_disks)
        step._get_maas_disks = Mock(return_value=maas_disks)
        return step

    def test_get_microceph_disks(self, step, jhelper, microceph_disks):
        osds = (
            '[{"location": "machine1", "path": "/dev/sdb"},'
            ' {"location": "machine1", "path": "/dev/sdc"},'
            ' {"location": "machine2", "path": "/dev/sde"}]'
        )
        jhelper.run_action = Mock(
            side_effect=[
                {
                    "osds": (osds),
                    "unpartitioned-disks": '[{"path": "/dev/sdd"}]',
                },
                {
                    "osds": (osds),
                    "unpartitioned-disks": '[{"path": "/dev/sdf"},'
                    ' {"path": "/dev/sdg"}]',
                },
            ]
        )
        step.client.cluster.get_node_info.return_value = {"machineid": 1}
        step.client.cluster.list_nodes.return_value = [
            {"name": "machine1"},
            {"name": "machine2"},
        ]
        step.jhelper.get_unit_from_machine.side_effect = [
            "unit/1",
            "unit/2",
        ]
        step.jhelper.get_machines.return_value = {
            "machine1": Mock(hostname="test_node1"),
            "machine2": Mock(hostname="test_node2"),
        }

        ctxt_mgr = Mock()
        ctxt_mgr.return_value = Mock(
            machines={
                "1": Mock(hostname="test_node1", id=1),
                "2": Mock(hostname="test_node2", id=2),
            }
        )
        ctxt_mgr._aexit__.return_value = None
        step.jhelper.get_model_closing = Mock(return_value=ctxt_mgr)

        # Call the method under test
        result = step._get_microceph_disks()

        expected_osds = [osd["path"] for osd in json.loads(osds)]
        expected_microceph_disks = copy.deepcopy(microceph_disks)
        for unit, disks in expected_microceph_disks.items():
            expected_microceph_disks[unit]["osds"] = expected_osds

        # Assert the result
        assert result == expected_microceph_disks

    def test_list_disks(self, step, jhelper):
        jhelper.run_action = Mock(
            return_value={
                "osds": (
                    '[{"location": "machine1", "path": "/dev/sdb"},'
                    ' {"location": "machine1", "path": "/dev/sdc"}]'
                ),
                "unpartitioned-disks": '[{"path": "/dev/sdd"}]',
            }
        )
        result = step._list_disks("unit1")
        assert result == (
            [
                {"location": "machine1", "path": "/dev/sdb"},
                {"location": "machine1", "path": "/dev/sdc"},
            ],
            [{"path": "/dev/sdd"}],
        )

    def test_compute_disks_to_configure(self, step):
        microceph_disks = {
            "osds": ["/dev/sdb", "/dev/sdc"],
            "unpartitioned_disks": ["/dev/sdd", "/dev/sde"],
            "unit": "unit/1",
        }
        maas_disks = {"/dev/sdb", "/dev/sdc", "/dev/sdd"}
        result = step._compute_disks_to_configure(microceph_disks, maas_disks)
        assert result == ["/dev/sdd"]

    def test_compute_disks_to_configure_no_maas_disks(self, step):
        microceph_disks = {
            "osds": ["/dev/sdb", "/dev/sdc"],
            "unpartitioned_disks": ["/dev/sdd"],
            "unit": "unit/1",
        }
        maas_disks = set()
        with pytest.raises(ValueError) as e:
            step._compute_disks_to_configure(microceph_disks, maas_disks)
        assert str(e.value) == "Machine 'unit/1' does not have any 'ceph' disk defined."

    def test_compute_disks_to_configure_unknown_osds(self, step):
        microceph_disks = {
            "osds": ["/dev/sdb", "/dev/sdc", "/dev/sdd"],
            "unpartitioned_disks": ["/dev/sde"],
            "unit": "unit/1",
        }
        maas_disks = {"/dev/sdb", "/dev/sdc"}
        with pytest.raises(ValueError) as e:
            step._compute_disks_to_configure(microceph_disks, maas_disks)
        exc_msg = "Machine 'unit/1' has OSDs from disks unknown to MAAS: {'/dev/sdd'}"
        assert str(e.value) == exc_msg

    def test_compute_disks_to_configure_missing_disks(self, step):
        microceph_disks = {
            "osds": ["/dev/sdb", "/dev/sdc"],
            "unpartitioned_disks": ["/dev/sdd"],
            "unit": "unit1",
        }
        maas_disks = {"/dev/sdb", "/dev/sdc", "/dev/sde"}
        with pytest.raises(ValueError) as e:
            step._compute_disks_to_configure(microceph_disks, maas_disks)
        assert str(e.value) == "Machine 'unit1' is missing disks: {'/dev/sde'}"

    def test_is_skip_completed(self, step_with_disks, step_context):
        result = step_with_disks.is_skip(step_context)
        assert result.result_type == ResultType.COMPLETED

    def test_is_skip_failed_get_microceph_disks(self, step, step_context):
        step._get_microceph_disks = Mock(
            side_effect=ValueError("Failed to list microceph disks from units")
        )
        result = step.is_skip(step_context)
        assert result.result_type == ResultType.FAILED
        assert result.message == "Failed to list microceph disks from units"

    def test_is_skip_failed_get_maas_disks(self, step, step_context):
        step._get_microceph_disks = Mock(return_value={})
        step._get_maas_disks = MagicMock(
            side_effect=ValueError("Failed to list disks from MAAS")
        )
        result = step.is_skip(step_context)
        assert result.result_type == ResultType.FAILED
        assert result.message == "Failed to list disks from MAAS"

    def test_run(self, step_with_disks, jhelper, step_context):
        jhelper.run_action = Mock(return_value={"status": "completed"})
        result = step_with_disks.run(step_context)
        assert result.result_type == ResultType.COMPLETED

    def test_run_failed_run_action(self, step_with_disks, jhelper, step_context):
        step_with_disks.disks_to_configure = {"unit/1": ["/dev/sdd"]}
        step_with_disks.unit_to_hostname = {"unit/1": "machine1"}
        jhelper.run_action = Mock(
            side_effect=ActionFailedException("Failed to run action")
        )
        result = step_with_disks.run(step_context)
        assert result.result_type == ResultType.FAILED
        assert result.message == "Failed to run action"

    def test_run_failed_unit_not_found(self, step_with_disks, jhelper, step_context):
        step_with_disks.disks_to_configure = {"unit/1": ["/dev/sdd"]}
        step_with_disks.unit_to_hostname = {"unit/1": "machine1"}
        jhelper.run_action = Mock(side_effect=UnitNotFoundException("Unit not found"))
        result = step_with_disks.run(step_context)
        assert result.result_type == ResultType.FAILED
        assert result.message == "Unit not found"

    def test_wipe_requested_true(self, step):
        step.manifest.core.config.microceph_config = Mock()
        machine_cfg = Mock()
        machine_cfg.dangerous_i_acknowledge_i_will_lose_data_wipe_disks = True
        step.manifest.core.config.microceph_config.root.get = Mock(
            return_value=machine_cfg
        )
        assert step._wipe_requested("machine1") is True

    def test_wipe_requested_false(self, step):
        step.manifest.core.config.microceph_config = Mock()
        machine_cfg = Mock()
        machine_cfg.dangerous_i_acknowledge_i_will_lose_data_wipe_disks = False
        step.manifest.core.config.microceph_config.root.get = Mock(
            return_value=machine_cfg
        )
        assert step._wipe_requested("machine1") is False

    def test_wipe_requested_no_machine_config(self, step):
        step.manifest.core.config.microceph_config = Mock()
        step.manifest.core.config.microceph_config.root.get = Mock(return_value=None)
        assert step._wipe_requested("machine1") is False

    def test_wipe_requested_no_microceph_config(self, step):
        step.manifest.core.config.microceph_config = None
        assert step._wipe_requested("machine1") is False

    def test_run_with_wipe_disks_true(self, step_with_disks, jhelper, step_context):
        step_with_disks.disks_to_configure = {"unit/1": ["/dev/sdd"]}
        step_with_disks.unit_to_hostname = {"unit/1": "machine1"}
        step_with_disks.manifest.core.config.microceph_config = Mock()
        machine_cfg = Mock()
        machine_cfg.dangerous_i_acknowledge_i_will_lose_data_wipe_disks = True
        step_with_disks.manifest.core.config.microceph_config.root.get = Mock(
            return_value=machine_cfg
        )
        jhelper.run_action = Mock(return_value={"status": "completed"})
        result = step_with_disks.run(step_context)
        assert result.result_type == ResultType.COMPLETED
        jhelper.run_action.assert_called_once_with(
            "unit/1",
            "test-model",
            "add-osd",
            action_params={"device-id": "/dev/sdd", "wipe": True},
        )

    def test_run_with_wipe_disks_false(self, step_with_disks, jhelper, step_context):
        step_with_disks.disks_to_configure = {"unit/1": ["/dev/sdd"]}
        step_with_disks.unit_to_hostname = {"unit/1": "machine1"}
        step_with_disks.manifest.core.config.microceph_config = None
        jhelper.run_action = Mock(return_value={"status": "completed"})
        result = step_with_disks.run(step_context)
        assert result.result_type == ResultType.COMPLETED
        jhelper.run_action.assert_called_once_with(
            "unit/1",
            "test-model",
            "add-osd",
            action_params={"device-id": "/dev/sdd"},
        )


@pytest.fixture()
def deployment_k8s():
    dep = Mock()
    dep.name = "test_deployment"
    dep.public_api_label = "public_api"
    dep.internal_api_label = "internal_api"

    def get_space(network):
        if network == Networks.PUBLIC:
            return "public_space"
        elif network == Networks.INTERNAL:
            return "internal_space"
        return "data"

    dep.get_space.side_effect = get_space
    yield dep


class TestMaasDeployK8SApplicationStep:
    def test_extra_tfvars_with_ranges(self, deployment_k8s):
        step = MaasDeployK8SApplicationStep(
            deployment_k8s,
            MagicMock(),
            MagicMock(),
            MagicMock(),
            MagicMock(),
            MagicMock(),
            "test-model",
        )
        step.ranges = "10.0.0.0/28"
        step.client.cluster.get_config.return_value = "{}"
        expected_tfvars = {
            "endpoint_bindings": [
                {"space": "data"},
                {"endpoint": "cluster", "space": "internal_space"},
            ],
            "k8s_config": {
                "kube-apiserver-extra-args": "default-not-ready-toleration-seconds=60 default-unreachable-toleration-seconds=60",
                "load-balancer-cidrs": "10.0.0.0/28",
                "load-balancer-enabled": True,
                "load-balancer-l2-mode": True,
                "node-labels": "sunbeam/deployment=test_deployment",
            },
        }

        assert step.extra_tfvars() == expected_tfvars

    def test_is_skip_with_public_ranges_error(
        self, mocker, deployment_k8s, step_context
    ):
        mocker.patch(
            "sunbeam.provider.maas.client.get_ip_ranges_from_space",
            side_effect=ValueError("Failed to get ip ranges"),
        )
        step = MaasDeployK8SApplicationStep(
            deployment_k8s,
            MagicMock(),
            MagicMock(),
            MagicMock(),
            MagicMock(),
            MagicMock(),
            "test-model",
        )
        result = step.is_skip(step_context)
        assert result.result_type == ResultType.FAILED
        assert result.message == "Failed to find ip ranges for space: 'public_space'"

    def test_is_skip_with_no_public_ranges(self, mocker, deployment_k8s, step_context):
        mocker.patch(
            "sunbeam.provider.maas.client.get_ip_ranges_from_space",
            return_value={},
        )
        step = MaasDeployK8SApplicationStep(
            deployment_k8s,
            MagicMock(),
            MagicMock(),
            MagicMock(),
            MagicMock(),
            MagicMock(),
            "test-model",
        )
        result = step.is_skip(step_context)
        assert result.result_type == ResultType.FAILED
        assert (
            result.message == "Failed to find public ip range for label: 'public_api'"
        )

    def test_is_skip_with_internal_ranges_error(
        self, mocker, deployment_k8s, step_context
    ):
        mocker.patch(
            "sunbeam.provider.maas.client.get_ip_ranges_from_space",
            side_effect=[
                {
                    "10.0.0.0/24": [
                        {
                            "start": "10.0.0.10",
                            "end": "10.0.0.20",
                            "label": "public_api",
                        }
                    ]
                },
                ValueError("Failed to get ip ranges"),
            ],
        )
        step = MaasDeployK8SApplicationStep(
            deployment_k8s,
            MagicMock(),
            MagicMock(),
            MagicMock(),
            MagicMock(),
            MagicMock(),
            "test-model",
        )
        result = step.is_skip(step_context)
        assert result.result_type == ResultType.FAILED
        assert result.message == "Failed to find ip ranges for space: 'internal_space'"

    def test_is_skip_with_no_internal_ranges(
        self, mocker, deployment_k8s, step_context
    ):
        mocker.patch(
            "sunbeam.provider.maas.client.get_ip_ranges_from_space",
            side_effect=[
                {
                    "10.0.0.0/24": [
                        {
                            "start": "10.0.0.10",
                            "end": "10.0.0.20",
                            "label": "public_api",
                        }
                    ]
                },
                {},
            ],
        )
        step = MaasDeployK8SApplicationStep(
            deployment_k8s,
            MagicMock(),
            MagicMock(),
            MagicMock(),
            MagicMock(),
            MagicMock(),
            "test-model",
        )
        result = step.is_skip(step_context)
        assert result.result_type == ResultType.FAILED
        assert (
            result.message == "Failed to find public ip range for label: 'internal_api'"
        )


class FakeIPPool:
    """k8s ipaddresspool."""

    def __init__(self, addresses):
        self.spec = {"addresses": addresses}


class TestMaasCreateLoadBalancerIPPoolsStep:
    @pytest.fixture(autouse=True)
    def no_pinned_endpoint_ips(self, mocker):
        return mocker.patch(
            "sunbeam.core.steps.get_pinned_endpoint_ips", return_value={}
        )

    @pytest.fixture
    def read_config(self, mocker):
        kubeconfig = {
            "apiVersion": "v1",
            "clusters": [
                {
                    "cluster": {
                        "server": "http://localhost:8888",
                    },
                    "name": "mock-cluster",
                }
            ],
            "contexts": [
                {
                    "context": {"cluster": "mock-cluster", "user": "admin"},
                    "name": "mock",
                }
            ],
            "current-context": "mock",
            "kind": "Config",
            "preferences": {},
            "users": [{"name": "admin", "user": {"token": "mock-token"}}],
        }

        with mocker.patch(
            "sunbeam.core.steps.read_config", return_value=kubeconfig
        ) as p:
            yield p

    def test_run(self, deployment_k8s, mocker, read_config, step_context):
        pool_name = deployment_k8s.public_api_label
        deployment_k8s.public_ip_pool = pool_name
        ippool_from_maas = {
            "10.149.100.128/25": [
                {"label": pool_name, "start": "10.149.100.200", "end": "10.149.100.210"}
            ]
        }

        cclient = Mock()
        maas_client = Mock()
        k8s_snap = Mock()
        mocker.patch("sunbeam.core.k8s.Snap", k8s_snap)
        mocker.patch(
            "sunbeam.core.steps.l_client.Client",
            new=Mock(
                return_value=Mock(
                    get=Mock(return_value=FakeIPPool(["10.149.100.200-10.149.100.210"]))
                )
            ),
        )
        k8s_snap().config.get.return_value = "k8s"
        get_ip_ranges_from_space_mock = mocker.patch(
            "sunbeam.provider.maas.client.get_ip_ranges_from_space",
            return_value=ippool_from_maas,
        )

        step = MaasCreateLoadBalancerIPPoolsStep(deployment_k8s, cclient, maas_client)

        result = step.run(step_context)
        assert result.result_type == ResultType.COMPLETED
        get_ip_ranges_from_space_mock.assert_any_call(maas_client, "public_space")
        step.kube.create.assert_not_called()
        step.kube.get.assert_called_once_with(
            step.lbpool_resource, name=pool_name, namespace="metallb-system"
        )
        step.kube.delete.assert_not_called()

    def test_run_with_missing_ipaddresspool(
        self, deployment_k8s, mocker, read_config, step_context
    ):
        pool_name = deployment_k8s.public_api_label
        ippool_from_maas = {
            "10.149.100.128/25": [
                {"label": pool_name, "start": "10.149.100.200", "end": "10.149.100.210"}
            ]
        }

        cclient = Mock()
        maas_client = Mock()
        k8s_snap = Mock()
        mocker.patch("sunbeam.core.k8s.Snap", k8s_snap)
        api_error = ApiError.__new__(ApiError)
        api_error.status = Mock(code=404)
        mocker.patch(
            "sunbeam.core.steps.l_client.Client",
            new=Mock(return_value=Mock(get=Mock(side_effect=api_error))),
        )
        k8s_snap().config.get.return_value = "k8s"

        def get_ip_ranges_side_effect(client, space):
            if space == "public_space":
                return ippool_from_maas
            return {}  # No storage ranges

        get_ip_ranges_from_space_mock = mocker.patch(
            "sunbeam.provider.maas.client.get_ip_ranges_from_space",
            side_effect=get_ip_ranges_side_effect,
        )

        step = MaasCreateLoadBalancerIPPoolsStep(deployment_k8s, cclient, maas_client)

        result = step.run(step_context)
        assert result.result_type == ResultType.COMPLETED
        get_ip_ranges_from_space_mock.assert_any_call(maas_client, "public_space")
        # Only public pool is created when storage ranges don't exist
        assert step.kube.create.call_count == 1
        assert step.kube.create.mock_calls[0][1][0].get("spec", {}).get(
            "addresses"
        ) == ["10.149.100.200-10.149.100.210"]

    def test_run_with_different_ippool(
        self, deployment_k8s, mocker, read_config, step_context
    ):
        pool_name = deployment_k8s.public_api_label
        ippool_from_maas = {
            "10.149.100.128/25": [
                {"label": pool_name, "start": "10.149.100.200", "end": "10.149.100.210"}
            ]
        }

        cclient = Mock()
        maas_client = Mock()
        k8s_snap = Mock()
        mocker.patch("sunbeam.core.k8s.Snap", k8s_snap)
        mocker.patch(
            "sunbeam.core.steps.l_client.Client",
            new=Mock(
                return_value=Mock(
                    get=Mock(return_value=FakeIPPool(["10.149.100.120-10.149.100.130"]))
                )
            ),
        )
        k8s_snap().config.get.return_value = "k8s"

        def get_ip_ranges_side_effect(client, space):
            if space == "public_space":
                return ippool_from_maas
            return {}  # No storage ranges

        get_ip_ranges_from_space_mock = mocker.patch(
            "sunbeam.provider.maas.client.get_ip_ranges_from_space",
            side_effect=get_ip_ranges_side_effect,
        )

        step = MaasCreateLoadBalancerIPPoolsStep(deployment_k8s, cclient, maas_client)

        result = step.run(step_context)
        assert result.result_type == ResultType.COMPLETED
        get_ip_ranges_from_space_mock.assert_any_call(maas_client, "public_space")
        # Only public pool is replaced when storage ranges don't exist
        assert step.kube.replace.call_count == 1
        assert step.kube.replace.mock_calls[0][1][0].spec.get("addresses") == [
            "10.149.100.200-10.149.100.210"
        ]


class TestMaasConfigDPDKStep:
    @patch("sunbeam.provider.maas.client.MaasClient")
    def _get_step(self, mock_maas_client, manifest=None):
        return MaasConfigDPDKStep(
            deployment=Mock(),
            client=Mock(),
            jhelper=Mock(),
            model="test-model",
            manifest=manifest,
            accept_defaults=True,
        )

    @patch("sunbeam.provider.maas.client.list_machines")
    def test_get_nics(self, mock_list_machines):
        mock_list_machines.return_value = [
            {
                "hostname": "node1",
                "nics": [
                    {"name": "eth1", "tags": ["some-tag", "neutron:dpdk"]},
                    {"name": "eth2", "tags": []},
                ],
            },
            {
                "hostname": "node2",
                "nics": [
                    {"name": "eth1", "tags": ["some-tag"]},
                    {"name": "eth2", "tags": ["neutron:dpdk"]},
                ],
            },
            {
                "hostname": "node3",
                "nics": [
                    {"name": "eth1", "tags": []},
                    {"name": "eth2", "tags": []},
                ],
            },
            {
                "hostname": "node4",
                "nics": [
                    {"name": "eth1", "tags": []},
                    {"name": "eth2", "tags": []},
                ],
            },
        ]

        manifest = Mock()
        manifest.core.config.dpdk.ports = {
            "node2": ["eth1"],
            "node3": ["eth1"],
        }

        expected_nics = {
            "node1": ["eth1"],
            "node2": ["eth2", "eth1"],
            "node3": ["eth1"],
            "node4": [],
        }

        step = self._get_step(manifest=manifest)
        step._prompt_nics()

        assert expected_nics == step.nics


class TestMachineComputeNicCheckNetworkNode:
    """Test MachineComputeNicCheck validates network nodes correctly."""

    def test_run_with_network_node_and_nic(self):
        """Network node with neutron tag should pass."""
        machine = {
            "hostname": "test_machine",
            "roles": [RoleTags.NETWORK.value],
            "nics": [{"name": "eth1", "tags": ["neutron:physnet1"]}],
        }
        check = MachineComputeNicCheck(machine)
        result = check.run()
        assert result.passed is DiagnosticResultType.SUCCESS
        assert result.details["machine"] == "test_machine"
        assert result.message and "neutron NIC found" in result.message

    def test_run_with_network_node_no_nic(self):
        """Network node without neutron tag should fail."""
        machine = {
            "hostname": "test_machine",
            "roles": [RoleTags.NETWORK.value],
            "nics": [{"name": "eth1", "tags": []}],
        }
        check = MachineComputeNicCheck(machine)
        result = check.run()
        assert result.passed is DiagnosticResultType.FAILURE
        assert result.details["machine"] == "test_machine"
        assert result.message and "no neutron NIC found" in result.message

    def test_run_with_compute_role_warns_and_network_role_passes_with_nic(self):
        """Only network nodes require and consume a neutron NIC."""
        compute_machine = {
            "hostname": "test_machine_compute",
            "roles": [RoleTags.COMPUTE.value],
            "nics": [{"name": "eth1", "tags": ["neutron:physnet1"]}],
        }
        compute_result = MachineComputeNicCheck(compute_machine).run()
        assert compute_result.passed is DiagnosticResultType.WARNING
        assert compute_result.message and "will be ignored" in compute_result.message

        network_machine = {
            "hostname": "test_machine_network",
            "roles": [RoleTags.NETWORK.value],
            "nics": [{"name": "eth1", "tags": ["neutron:physnet1"]}],
        }
        network_result = MachineComputeNicCheck(network_machine).run()
        assert network_result.passed is DiagnosticResultType.SUCCESS
        assert network_result.message and "neutron NIC found" in network_result.message

    def test_run_with_network_node_different_physnet(self):
        """Network node with any neutron:<physnet> tag should pass."""
        machine = {
            "hostname": "test_machine",
            "roles": [RoleTags.NETWORK.value],
            "nics": [{"name": "eth1", "tags": ["neutron:external"]}],
        }
        check = MachineComputeNicCheck(machine)
        result = check.run()
        assert result.passed is DiagnosticResultType.SUCCESS


class TestMachineComputeNicCheckDefaultRoles:
    """Test MachineComputeNicCheck behavior with default role separation."""

    def test_compute_only_no_nic_success(self):
        """Compute-only node without NIC succeeds."""
        machine = {
            "hostname": "test_machine",
            "roles": [RoleTags.COMPUTE.value],
            "nics": [{"name": "eth0", "tags": []}],
        }
        check = MachineComputeNicCheck(machine)
        result = check.run()
        assert result.passed is DiagnosticResultType.SUCCESS
        assert result.message and "not required" in result.message

    def test_compute_only_with_nic_warns(self):
        """Compute-only node with neutron NIC warns."""
        machine = {
            "hostname": "test_machine",
            "roles": [RoleTags.COMPUTE.value],
            "nics": [{"name": "eth0", "tags": ["neutron:physnet1"]}],
        }
        check = MachineComputeNicCheck(machine)
        result = check.run()
        assert result.passed is DiagnosticResultType.WARNING
        assert result.message and "will be ignored" in result.message

    def test_network_node_no_nic_failure(self):
        """Network node without NIC fails."""
        machine = {
            "hostname": "test_machine",
            "roles": [RoleTags.NETWORK.value],
            "nics": [{"name": "eth0", "tags": []}],
        }
        check = MachineComputeNicCheck(machine)
        result = check.run()
        assert result.passed is DiagnosticResultType.FAILURE

    def test_network_node_with_nic_success(self):
        """Network node with NIC succeeds."""
        machine = {
            "hostname": "test_machine",
            "roles": [RoleTags.NETWORK.value],
            "nics": [{"name": "eth0", "tags": ["neutron:physnet1"]}],
        }
        check = MachineComputeNicCheck(machine)
        result = check.run()
        assert result.passed is DiagnosticResultType.SUCCESS

    def test_compute_network_with_nic_success(self):
        """Compute+network node with NIC succeeds."""
        machine = {
            "hostname": "test_machine",
            "roles": [RoleTags.COMPUTE.value, RoleTags.NETWORK.value],
            "nics": [{"name": "eth0", "tags": ["neutron:physnet1"]}],
        }
        check = MachineComputeNicCheck(machine)
        result = check.run()
        assert result.passed is DiagnosticResultType.SUCCESS

    def test_compute_network_no_nic_failure(self):
        """Compute+network node without NIC fails."""
        machine = {
            "hostname": "test_machine",
            "roles": [RoleTags.COMPUTE.value, RoleTags.NETWORK.value],
            "nics": [{"name": "eth0", "tags": []}],
        }
        check = MachineComputeNicCheck(machine)
        result = check.run()
        assert result.passed is DiagnosticResultType.FAILURE

    def test_control_only_success(self):
        """Control-only node succeeds."""
        machine = {
            "hostname": "test_machine",
            "roles": [RoleTags.CONTROL.value],
            "nics": [{"name": "eth0", "tags": []}],
        }
        check = MachineComputeNicCheck(machine)
        result = check.run()
        assert result.passed is DiagnosticResultType.SUCCESS

    def test_control_with_nic_warns(self):
        """Control-only node with neutron NIC warns."""
        machine = {
            "hostname": "test_machine",
            "roles": [RoleTags.CONTROL.value],
            "nics": [{"name": "eth0", "tags": ["neutron:physnet1"]}],
        }
        check = MachineComputeNicCheck(machine)
        result = check.run()
        assert result.passed is DiagnosticResultType.WARNING
        assert result.message and "will be ignored" in result.message

    def test_no_roles_failure(self):
        """Machine with no roles fails."""
        machine = {
            "hostname": "test_machine",
            "roles": [],
            "nics": [{"name": "eth0", "tags": []}],
        }
        check = MachineComputeNicCheck(machine)
        result = check.run()
        assert result.passed is DiagnosticResultType.FAILURE


class TestMachineComputeNicCheckMultiPhysnet:
    """Test NIC checks with different physnets on different hosts."""

    def test_different_physnets_on_network_nodes(self):
        """Two network nodes, each with a different physnet, both pass."""
        for physnet in ["neutron:physnet1", "neutron:physnet2"]:
            machine = {
                "hostname": "test_machine",
                "roles": [RoleTags.NETWORK.value],
                "nics": [{"name": "eth1", "tags": [physnet]}],
            }
            check = MachineComputeNicCheck(machine)
            result = check.run()
            assert result.passed is DiagnosticResultType.SUCCESS

    def test_multiple_neutron_nics_on_one_host(self):
        """A network node with two NICs for different physnets passes."""
        machine = {
            "hostname": "test_machine",
            "roles": [RoleTags.NETWORK.value],
            "nics": [
                {"name": "eth1", "tags": ["neutron:physnet1"]},
                {"name": "eth2", "tags": ["neutron:physnet2"]},
            ],
        }
        check = MachineComputeNicCheck(machine)
        result = check.run()
        assert result.passed is DiagnosticResultType.SUCCESS

    def test_non_neutron_tags_ignored(self):
        """NICs with non-neutron tags don't satisfy the check."""
        machine = {
            "hostname": "test_machine",
            "roles": [RoleTags.NETWORK.value],
            "nics": [{"name": "eth0", "tags": ["sometag", "othertag"]}],
        }
        check = MachineComputeNicCheck(machine)
        result = check.run()
        assert result.passed is DiagnosticResultType.FAILURE

    def test_compute_with_physnet2_warns(self):
        """Compute-only with neutron:physnet2 warns (NIC ignored)."""
        machine = {
            "hostname": "test_machine",
            "roles": [RoleTags.COMPUTE.value],
            "nics": [{"name": "eth1", "tags": ["neutron:physnet2"]}],
        }
        check = MachineComputeNicCheck(machine)
        result = check.run()
        assert result.passed is DiagnosticResultType.WARNING


class TestMaasDeploymentProperties:
    """Test MAAS deployment properties."""

    def test_storage_ippool_label(self):
        """Test storage_ippool_label property returns correct value."""
        deployment = MaasDeployment(
            name="test-deployment",
            url="http://maas.local",
            token="test-token",
        )
        assert deployment.storage_ippool_label == "test-deployment-storage-ippool"

    def test_storage_ip_pool(self):
        """Test storage_ip_pool property returns correct value."""
        deployment = MaasDeployment(
            name="test-deployment",
            url="http://maas.local",
            token="test-token",
        )
        assert deployment.storage_ip_pool == "test-deployment-storage-ippool"

    def test_storage_ippool_label_with_different_names(self):
        """Test storage_ippool_label with different deployment names."""
        test_cases = [
            ("my-cloud", "my-cloud-storage-ippool"),
            ("prod-deployment", "prod-deployment-storage-ippool"),
            ("dev", "dev-storage-ippool"),
        ]

        for deployment_name, expected_label in test_cases:
            deployment = MaasDeployment(
                name=deployment_name,
                url="http://maas.local",
                token="test-token",
            )
            assert deployment.storage_ippool_label == expected_label
            assert deployment.storage_ip_pool == expected_label


class TestRemoveNode:
    @pytest.fixture(autouse=True)
    def mock_maas_machine(self, mocker):
        maas_client = mocker.patch(
            "sunbeam.provider.maas.commands.MaasClient.from_deployment"
        ).return_value
        get_machine = mocker.patch(
            "sunbeam.provider.maas.commands.get_machine",
            return_value={"hostname": "node-1", "fqdn": "node-1.maas"},
        )
        return maas_client, get_machine

    @patch("sunbeam.provider.maas.commands.JujuHelper")
    @patch("sunbeam.provider.maas.commands.run_preflight_checks")
    @patch("sunbeam.provider.maas.commands.run_plan")
    @pytest.mark.parametrize("force_arg", [[], ["--force"]], ids=["normal", "force"])
    def test_remove_requires_ndr_placement_to_be_drained(
        self, run_plan_cmd, run_preflight, juju_helper, mock_maas_machine, force_arg
    ):
        deployment = Mock()
        deployment.get_ovn_manager.return_value.get_machines.return_value = []
        cluster = deployment.get_client.return_value.cluster
        cluster.get_config.return_value = (
            '{"instances": {"node-1": [{"host": "node-1.red.v4"}]}}'
        )

        result = CliRunner().invoke(remove_node, [*force_arg, "node-1"], obj=deployment)

        assert result.exit_code == 1
        assert "Drain dynamic routing placement" in result.output
        assert run_plan_cmd.call_count == 1
        cluster.unlock_terraform_plan.assert_called_once_with(
            *cluster.lock_terraform_plan.call_args.args
        )

    @patch("sunbeam.provider.maas.commands.JujuHelper")
    @patch("sunbeam.provider.maas.commands.run_preflight_checks")
    @patch("sunbeam.provider.maas.commands.run_plan")
    @pytest.mark.parametrize(
        ("cli_args", "force"),
        [(["node-1"], False), (["--force", "node-1"], True)],
    )
    def test_remove_orders_cleanup_steps(
        self,
        run_plan_cmd,
        run_preflight,
        juju_helper,
        mock_maas_machine,
        cli_args,
        force,
    ):
        maas_client, get_machine = mock_maas_machine
        deployment = Mock()
        deployment.get_client.return_value.cluster.get_config.return_value = "{}"
        deployment.openstack_machines_model = "openstack-machines"
        deployment.get_ovn_manager.return_value.get_machines.return_value = []

        result = CliRunner().invoke(remove_node, cli_args, obj=deployment)

        assert result.exit_code == 0, result.output
        get_machine.assert_called_once_with(maas_client, "node-1")
        plan = run_plan_cmd.call_args_list[1][0][0]
        hypervisor_unit_index = next(
            i
            for i, step in enumerate(plan)
            if isinstance(step, RemoveHypervisorUnitStep)
        )
        microovn_index = next(
            i
            for i, step in enumerate(plan)
            if isinstance(step, RemoveMicroOVNUnitsStep)
        )
        references_index = next(
            i
            for i, step in enumerate(plan)
            if isinstance(step, RemoveHypervisorReferencesStep)
        )
        hypervisor_unit = plan[hypervisor_unit_index]
        references = plan[references_index]

        assert hypervisor_unit.deployment is None
        assert references._hostnames == ("node-1", "node-1.maas")
        assert references.force is force
        assert microovn_index < references_index

        disable_index = next(
            i
            for i, step in enumerate(plan)
            if isinstance(step, DisableCinderVolumeServicesStep)
        )
        cinder_units_index = next(
            i
            for i, step in enumerate(plan)
            if isinstance(step, RemoveCinderVolumeUnitsStep)
        )
        cinder_services_index = next(
            i
            for i, step in enumerate(plan)
            if isinstance(step, RemoveCinderVolumeServicesStep)
        )
        assert disable_index < cinder_units_index < cinder_services_index
        assert plan[disable_index].force is force
        assert plan[cinder_services_index].force is force

        osd_index = next(
            i
            for i, step in enumerate(plan)
            if isinstance(step, RemoveMicrocephOSDsStep)
        )
        unit_index = next(
            i
            for i, step in enumerate(plan)
            if isinstance(step, RemoveMicrocephUnitsStep)
        )
        assert osd_index < unit_index
        assert plan[osd_index].node == "node-1"
        assert plan[osd_index]._hostnames == ("node-1", "node-1.maas")
        assert plan[osd_index].force is force

    @patch("sunbeam.provider.maas.commands.JujuHelper")
    @patch("sunbeam.provider.maas.commands.run_preflight_checks")
    @patch("sunbeam.provider.maas.commands.run_plan")
    def test_remove_without_maas_machine_requires_force(
        self, run_plan_cmd, run_preflight, juju_helper, mock_maas_machine
    ):
        _, get_machine = mock_maas_machine
        get_machine.side_effect = ValueError("Machine 'node-1' not found.")
        deployment = Mock()
        deployment.get_client.return_value.cluster.get_config.return_value = "{}"
        deployment.get_ovn_manager.return_value.get_machines.return_value = []

        result = CliRunner().invoke(remove_node, ["node-1"], obj=deployment)

        assert result.exit_code == 1
        assert "--force" in result.output
        assert run_plan_cmd.call_count == 1

    @patch("sunbeam.provider.maas.commands.JujuHelper")
    @patch("sunbeam.provider.maas.commands.run_preflight_checks")
    @patch("sunbeam.provider.maas.commands.run_plan")
    def test_forced_remove_without_maas_machine_uses_cluster_name(
        self, run_plan_cmd, run_preflight, juju_helper, mock_maas_machine
    ):
        _, get_machine = mock_maas_machine
        get_machine.side_effect = ValueError("Machine 'node-1' not found.")
        deployment = Mock()
        deployment.get_client.return_value.cluster.get_config.return_value = "{}"
        deployment.openstack_machines_model = "openstack-machines"
        deployment.get_ovn_manager.return_value.get_machines.return_value = []

        result = CliRunner().invoke(remove_node, ["--force", "node-1"], obj=deployment)

        assert result.exit_code == 0, result.output
        plan = run_plan_cmd.call_args_list[1][0][0]
        references = next(
            step for step in plan if isinstance(step, RemoveHypervisorReferencesStep)
        )
        osds = next(step for step in plan if isinstance(step, RemoveMicrocephOSDsStep))
        assert references._hostnames == ("node-1",)
        assert osds._hostnames == ("node-1",)

    @patch("sunbeam.provider.maas.commands.JujuHelper")
    @patch("sunbeam.provider.maas.commands.run_preflight_checks")
    @patch("sunbeam.provider.maas.commands.run_plan")
    def test_remove_cleans_role_distributor_before_machine_removal_and_reapplies(
        self,
        run_plan_cmd,
        run_preflight,
        juju_helper,
    ):
        deployment = Mock()
        deployment.get_client.return_value.cluster.get_config.return_value = "{}"
        deployment.openstack_machines_model = "openstack-machines"
        deployment.get_manifest.return_value = Mock()
        deployment.get_tfhelper.return_value = Mock()
        deployment.get_ovn_manager.return_value.get_machines.return_value = ["1"]

        runner = CliRunner()
        result = runner.invoke(remove_node, ["node-1"], obj=deployment)

        assert result.exit_code == 0, result.output

        plan = run_plan_cmd.call_args_list[1][0][0]
        role_remove_idx = next(
            i
            for i, step in enumerate(plan)
            if isinstance(step, RemoveRoleDistributorUnitsStep)
        )
        juju_remove_idx = next(
            i for i, step in enumerate(plan) if isinstance(step, RemoveJujuMachineStep)
        )
        clusterd_remove_idx = next(
            i
            for i, step in enumerate(plan)
            if isinstance(step, MaasRemoveMachineFromClusterdStep)
        )
        role_reapply_idx = next(
            i
            for i, step in enumerate(plan)
            if isinstance(step, ReapplyRoleDistributorApplicationStep)
        )

        assert role_remove_idx < juju_remove_idx
        assert clusterd_remove_idx < role_reapply_idx

    @patch("sunbeam.provider.maas.commands.JujuHelper")
    @patch("sunbeam.provider.maas.commands.run_preflight_checks")
    @patch("sunbeam.provider.maas.commands.run_plan")
    def test_remove_reapplies_microovn_terraform_plan_after_cluster_removal(
        self,
        run_plan_cmd,
        run_preflight,
        juju_helper,
    ):
        deployment = Mock()
        deployment.get_client.return_value.cluster.get_config.return_value = "{}"
        deployment.openstack_machines_model = "openstack-machines"
        deployment.get_manifest.return_value = Mock()
        deployment.get_tfhelper.return_value = Mock()
        deployment.get_ovn_manager.return_value.get_machines.return_value = ["1"]

        runner = CliRunner()
        result = runner.invoke(remove_node, ["node-1"], obj=deployment)

        assert result.exit_code == 0, result.output

        plan = run_plan_cmd.call_args_list[1][0][0]
        clusterd_remove_idx = next(
            i
            for i, step in enumerate(plan)
            if isinstance(step, MaasRemoveMachineFromClusterdStep)
        )
        microovn_reapply_idx = next(
            i
            for i, step in enumerate(plan)
            if isinstance(step, ReapplyMicroOVNTerraformPlanStep)
        )

        assert clusterd_remove_idx < microovn_reapply_idx

    @patch("sunbeam.provider.maas.commands.JujuHelper")
    @patch("sunbeam.provider.maas.commands.run_preflight_checks")
    @patch("sunbeam.provider.maas.commands.run_plan")
    def test_remove_skips_role_distributor_when_microovn_has_no_machines(
        self,
        run_plan_cmd,
        run_preflight,
        juju_helper,
    ):
        deployment = Mock()
        deployment.get_client.return_value.cluster.get_config.return_value = "{}"
        deployment.openstack_machines_model = "openstack-machines"
        deployment.get_manifest.return_value = Mock()
        deployment.get_tfhelper.return_value = Mock()
        deployment.get_ovn_manager.return_value.get_machines.return_value = []

        runner = CliRunner()
        result = runner.invoke(remove_node, ["node-1"], obj=deployment)

        assert result.exit_code == 0, result.output

        plan = run_plan_cmd.call_args_list[1][0][0]
        assert not any(
            isinstance(step, RemoveRoleDistributorUnitsStep) for step in plan
        )
        assert not any(
            isinstance(step, ReapplyRoleDistributorApplicationStep) for step in plan
        )
        assert not any(
            isinstance(step, ReapplyMicroOVNTerraformPlanStep) for step in plan
        )


class TestIsMaasDeployment:
    """Test is_maas_deployment TypeGuard function."""

    def test_is_maas_deployment_with_maas_deployment(self):
        """Test that MaasDeployment returns True."""
        from sunbeam.provider.maas.deployment import is_maas_deployment

        deployment = MaasDeployment(
            name="test-deployment",
            url="http://maas.local",
            token="test-token",
        )
        assert is_maas_deployment(deployment) is True

    def test_is_maas_deployment_with_base_deployment(self, mocker):
        """Test that non-MAAS Deployment returns False."""
        from sunbeam.core.deployment import Deployment
        from sunbeam.provider.maas.deployment import is_maas_deployment

        # Create a mock non-MAAS deployment
        deployment = mocker.Mock(spec=Deployment)
        assert is_maas_deployment(deployment) is False


class TestParseImageNameFromTags:
    def test_extracts_image_name_from_tag(self):
        from sunbeam.provider.maas.client import parse_image_name_from_tags

        assert (
            parse_image_name_from_tags(["network", "dpu-image-bf-3.2.1-v2-ovs-hack"])
            == "bf-3.2.1-v2-ovs-hack"
        )

    def test_returns_none_when_tag_missing(self):
        from sunbeam.provider.maas.client import parse_image_name_from_tags

        assert parse_image_name_from_tags(["network", "dpu"]) is None

    def test_returns_none_when_tag_names_missing(self):
        from sunbeam.provider.maas.client import parse_image_name_from_tags

        assert parse_image_name_from_tags(None) is None

    def test_raises_when_multiple_dpu_image_tags(self):
        from sunbeam.provider.maas.client import parse_image_name_from_tags

        with pytest.raises(ValueError, match="Multiple dpu-image tags"):
            parse_image_name_from_tags(["dpu-image-one", "dpu-image-two"])

    def test_raises_when_dpu_image_tag_has_empty_name(self):
        from sunbeam.provider.maas.client import parse_image_name_from_tags

        with pytest.raises(ValueError, match="image name is empty"):
            parse_image_name_from_tags(["network", "dpu-image-"])


class TestMaasConfigSRIOVStep:
    @pytest.fixture
    def step(self, mocker):
        mocker.patch.object(
            maas_steps.maas_client.MaasClient, "from_deployment", return_value=Mock()
        )
        mocker.patch.object(maas_steps.maas_client, "list_machines", return_value=[])
        mocker.patch.object(
            maas_steps.nic_utils, "fetch_gpus", return_value={"gpus": []}
        )
        return MaasConfigSRIOVStep(
            deployment=Mock(),
            client=Mock(),
            jhelper=Mock(),
            model="openstack-machines",
        )

    @pytest.fixture
    def machine(self):
        return {
            "system_id": "host-sid",
            "hostname": "compute-1",
            "nics": [
                {
                    "name": "ens1f0np0",
                    "mac_address": "00:11:22:33:44:55",
                    "tags": ["sriov:no-physnet"],
                }
            ],
        }

    @pytest.fixture
    def nics(self, mocker):
        nics = [
            {
                "name": "ens1f0np0",
                "pci_address": "0000:41:00.0",
                "vendor_id": "0x15b3",
                "product_id": "0x101d",
                "pf_pci_address": "",
            },
            {
                "name": "ens1f0v0",
                "pci_address": "0000:41:00.2",
                "vendor_id": "0x15b3",
                "product_id": "0x101e",
                "pf_pci_address": "0000:41:00.0",
            },
            {
                "name": "ens1f0r0",
                "pci_address": "0000:41:00.0",
                "vendor_id": "0x15b3",
                "product_id": "0x101d",
                "pf_pci_address": "",
            },
            {
                "name": "ens2f0np0",
                "pci_address": "0000:42:00.0",
                "vendor_id": "0x15b3",
                "product_id": "0x101d",
                "pf_pci_address": "",
            },
            {
                "name": "ens2f0v0",
                "pci_address": "0000:42:00.2",
                "vendor_id": "0x15b3",
                "product_id": "0x101e",
                "pf_pci_address": "0000:42:00.0",
            },
            {"name": "br0", "pci_address": "", "vendor_id": "", "product_id": ""},
        ]
        mocker.patch.object(
            maas_steps.nic_utils, "fetch_nics", return_value={"nics": nics}
        )
        return nics

    @pytest.mark.parametrize(
        "tag,physnet",
        [
            ("sriov:no-physnet", None),
            ("sriov:physnet1", "physnet1"),
            ("sriov-hw-offload:no-physnet", None),
        ],
    )
    @pytest.mark.parametrize("vf_name", ["ens1f0v0", ""])
    @pytest.mark.parametrize("reverse", [False, True])
    def test_tagged_pf_keeps_child_vfs_and_representors(
        self, step, machine, nics, tag, physnet, vf_name, reverse
    ):
        machine["nics"][0]["tags"] = [tag]
        nics[1]["name"] = vf_name
        if reverse:
            nics.reverse()

        allowedlist, excluded = step._get_pci_config([machine])

        assert allowedlist == [
            {
                "address": "0000:41:00.0",
                "vendor_id": "15b3",
                "product_id": "101d",
                "physical_network": physnet,
            }
        ]
        assert set(excluded["compute-1"]) == {"0000:42:00.0", "0000:42:00.2"}

    @pytest.mark.parametrize("tag_prefix", ["sriov", "sriov-hw-offload"])
    @pytest.mark.parametrize(
        "physnet,expected_physnet",
        [
            ("none", None),
            ("None", None),
            ("null", None),
            ("NULL", None),
            ("no-physnet", None),
            ("No-Physnet", None),
            ("PhysNetA", "PhysNetA"),
        ],
    )
    @pytest.mark.parametrize("exclude_pf", [False, True])
    def test_tagged_physnet_aliases_are_normalized_for_pf_and_vf_specs(
        self, step, machine, nics, tag_prefix, physnet, expected_physnet, exclude_pf
    ):
        machine["nics"][0]["tags"] = [f"{tag_prefix}:{physnet}"]
        nics.append(dict(nics[1], name="ens1f0v1", pci_address="0000:41:00.3"))
        step.manifest = Mock()
        step.manifest.core.config.pci.device_specs = []
        step.manifest.core.config.pci.excluded_devices = {"compute-1": ["0000:41:00.2"]}
        if exclude_pf:
            step.manifest.core.config.pci.excluded_devices["compute-1"].append(
                "0000:41:00.0"
            )

        allowedlist, excluded = step._get_pci_config([machine])

        assert allowedlist == [
            {
                "address": "0000:41:00.3" if exclude_pf else "0000:41:00.0",
                "vendor_id": "15b3",
                "product_id": "101e" if exclude_pf else "101d",
                "physical_network": expected_physnet,
            }
        ]
        expected_excluded = {"0000:41:00.2", "0000:42:00.0", "0000:42:00.2"}
        if exclude_pf:
            expected_excluded.add("0000:41:00.0")
        assert set(excluded["compute-1"]) == expected_excluded

    @pytest.mark.parametrize("missing_id", ["vendor_id", "product_id"])
    def test_invalid_tagged_device_does_not_select_child_vfs(
        self, step, machine, nics, missing_id
    ):
        nics[0][missing_id] = ""

        allowedlist, excluded = step._get_pci_config([machine])

        assert allowedlist == []
        assert "0000:41:00.2" in excluded["compute-1"]

    def test_preserves_manifest_specs_and_explicit_vf_and_gpu_exclusions(
        self, mocker, step, machine, nics
    ):
        gpu = {
            "pci_address": "0000:81:00.0",
            "vendor_id": "0x10de",
            "product_id": "0x1db4",
        }
        reserved_gpu = dict(gpu, pci_address="0000:82:00.0")
        gpu_spec = {
            "address": "0000:81:00.0",
            "vendor_id": "10de",
            "product_id": "1db4",
        }
        manifest_specs = [gpu_spec]
        manifest_excluded = {
            "compute-1": ["0000:41:00.2", "0000:82:00.0"],
            "other-host": ["0000:41:00.2"],
        }
        step.manifest = Mock()
        step.manifest.core.config.pci.device_specs = manifest_specs
        step.manifest.core.config.pci.excluded_devices = manifest_excluded
        mocker.patch.object(
            maas_steps.nic_utils,
            "fetch_gpus",
            return_value={"gpus": [gpu, reserved_gpu]},
        )

        allowedlist, excluded = step._get_pci_config([machine])

        assert allowedlist[0] == gpu_spec
        assert len(allowedlist) == 2
        assert set(excluded["compute-1"]) == {
            "0000:41:00.2",
            "0000:82:00.0",
            "0000:42:00.0",
            "0000:42:00.2",
        }
        assert excluded["other-host"] == ["0000:41:00.2"]
        assert manifest_specs == [gpu_spec]
        assert manifest_excluded == {
            "compute-1": ["0000:41:00.2", "0000:82:00.0"],
            "other-host": ["0000:41:00.2"],
        }

    def test_directly_tagged_vf_does_not_select_parent_or_siblings(
        self, step, machine, nics
    ):
        machine["nics"][0]["name"] = "ens1f0v0"
        nics.append(dict(nics[1], name="ens1f0v1", pci_address="0000:41:00.3"))

        allowedlist, excluded = step._get_pci_config([machine])

        assert allowedlist == [
            {
                "address": "0000:41:00.2",
                "vendor_id": "15b3",
                "product_id": "101e",
                "physical_network": None,
            }
        ]
        assert set(excluded["compute-1"]) == {
            "0000:41:00.0",
            "0000:41:00.3",
            "0000:42:00.0",
            "0000:42:00.2",
        }

    def test_all_vfs_reserved_does_not_exclude_selected_pf(self, step, machine, nics):
        nics.append(dict(nics[1], name="ens1f0v1", pci_address="0000:41:00.3"))
        step.manifest = Mock()
        step.manifest.core.config.pci.device_specs = []
        step.manifest.core.config.pci.excluded_devices = {
            "compute-1": ["0000:41:00.2", "0000:41:00.3"]
        }

        allowedlist, excluded = step._get_pci_config([machine])

        assert allowedlist == [
            {
                "address": "0000:41:00.0",
                "vendor_id": "15b3",
                "product_id": "101d",
                "physical_network": None,
            }
        ]
        assert set(excluded["compute-1"]) == {
            "0000:41:00.2",
            "0000:41:00.3",
            "0000:42:00.0",
            "0000:42:00.2",
        }

    @pytest.mark.parametrize(
        "manifest_spec,covers_pf",
        [
            ({"address": "0000:41:*.*", "physical_network": "physnet1"}, True),
            (
                {
                    "vendor_id": "15b3",
                    "product_id": "101e",
                    "physical_network": "physnet1",
                },
                False,
            ),
            (
                {
                    "address": "0000:41:00.3",
                    "physical_network": "physnet1",
                    "trusted": "true",
                },
                False,
            ),
        ],
    )
    @pytest.mark.parametrize("exclude_pf", [False, True])
    def test_manifest_vf_specs_are_preserved_without_duplicate_specs(
        self, step, machine, nics, manifest_spec, covers_pf, exclude_pf
    ):
        machine["nics"][0]["tags"] = ["sriov:physnet1"]
        nics.append(dict(nics[1], name="ens1f0v1", pci_address="0000:41:00.3"))
        step.manifest = Mock()
        step.manifest.core.config.pci.device_specs = [manifest_spec]
        manifest_excluded = {"compute-1": ["0000:41:00.2"]}
        if exclude_pf:
            manifest_excluded["compute-1"].append("0000:41:00.0")
        step.manifest.core.config.pci.excluded_devices = manifest_excluded

        allowedlist, excluded = step._get_pci_config([machine])

        expected_specs = [manifest_spec]
        if not exclude_pf and not covers_pf:
            expected_specs.append(
                {
                    "address": "0000:41:00.0",
                    "vendor_id": "15b3",
                    "product_id": "101d",
                    "physical_network": "physnet1",
                }
            )
        assert allowedlist == expected_specs
        expected_excluded = {"0000:41:00.2", "0000:42:00.0", "0000:42:00.2"}
        if exclude_pf:
            expected_excluded.add("0000:41:00.0")
        assert set(excluded["compute-1"]) == expected_excluded
        assert step.manifest.core.config.pci.device_specs == [manifest_spec]
        assert manifest_excluded == {
            "compute-1": ["0000:41:00.2", "0000:41:00.0"]
            if exclude_pf
            else ["0000:41:00.2"]
        }

    @pytest.mark.parametrize("physnet", [None, "physnet1"])
    @pytest.mark.parametrize("reverse", [False, True])
    @pytest.mark.parametrize("reserve_all_vfs", [False, True])
    def test_excluded_tagged_pf_selects_only_unexcluded_child_vfs(
        self, step, machine, nics, physnet, reverse, reserve_all_vfs
    ):
        machine["nics"][0]["tags"] = [f"sriov:{physnet or 'no-physnet'}"]
        nics.append(dict(nics[1], name="ens1f0v1", pci_address="0000:41:00.3"))
        if reverse:
            nics.reverse()
        step.manifest = Mock()
        step.manifest.core.config.pci.device_specs = []
        step.manifest.core.config.pci.excluded_devices = {
            "compute-1": ["0000:41:00.0", "0000:41:00.2"]
        }
        if reserve_all_vfs:
            step.manifest.core.config.pci.excluded_devices["compute-1"].append(
                "0000:41:00.3"
            )

        allowedlist, excluded = step._get_pci_config([machine])

        assert allowedlist == (
            []
            if reserve_all_vfs
            else [
                {
                    "address": "0000:41:00.3",
                    "vendor_id": "15b3",
                    "product_id": "101e",
                    "physical_network": physnet,
                }
            ]
        )
        expected_excluded = {
            "0000:41:00.0",
            "0000:41:00.2",
            "0000:42:00.0",
            "0000:42:00.2",
        }
        if reserve_all_vfs:
            expected_excluded.add("0000:41:00.3")
        assert set(excluded["compute-1"]) == expected_excluded

    def test_excluded_tagged_pf_without_vfs_stays_excluded(self, step, machine, nics):
        nics[:] = [nics[0]]
        step.manifest = Mock()
        step.manifest.core.config.pci.device_specs = []
        step.manifest.core.config.pci.excluded_devices = {"compute-1": ["0000:41:00.0"]}

        allowedlist, excluded = step._get_pci_config([machine])

        assert allowedlist == []
        assert excluded == {"compute-1": ["0000:41:00.0"]}

    def test_excluded_manifest_pf_spec_does_not_hide_child_vf_spec(
        self, step, machine, nics
    ):
        pf_spec = {"address": "0000:41:00.0", "physical_network": None}
        step.manifest = Mock()
        step.manifest.core.config.pci.device_specs = [pf_spec]
        step.manifest.core.config.pci.excluded_devices = {"compute-1": ["0000:41:00.0"]}

        allowedlist, excluded = step._get_pci_config([machine])

        assert allowedlist == [
            pf_spec,
            {
                "address": "0000:41:00.2",
                "vendor_id": "15b3",
                "product_id": "101e",
                "physical_network": None,
            },
        ]
        assert "0000:41:00.0" in excluded["compute-1"]

    def test_direct_vf_tag_selects_vf_of_excluded_manifest_pf(
        self, step, machine, nics
    ):
        machine["nics"][0]["name"] = "ens1f0v0"
        machine["nics"][0]["tags"] = ["sriov:physnet1"]
        pf_spec = {"address": "0000:41:00.0", "physical_network": None}
        step.manifest = Mock()
        step.manifest.core.config.pci.device_specs = [pf_spec]
        step.manifest.core.config.pci.excluded_devices = {"compute-1": ["0000:41:00.0"]}

        allowedlist, excluded = step._get_pci_config([machine])

        assert allowedlist == [
            pf_spec,
            {
                "address": "0000:41:00.2",
                "vendor_id": "15b3",
                "product_id": "101e",
                "physical_network": "physnet1",
            },
        ]
        assert "0000:41:00.0" in excluded["compute-1"]

    @pytest.mark.parametrize("tag_parent", [False, True])
    def test_manifest_exclusion_wins_over_direct_vf_tag(
        self, step, machine, nics, tag_parent
    ):
        if not tag_parent:
            machine["nics"] = []
        machine["nics"].append(
            {
                "name": "ens1f0v0",
                "mac_address": "00:11:22:33:44:66",
                "tags": ["sriov:no-physnet"],
            }
        )
        step.manifest = Mock()
        step.manifest.core.config.pci.device_specs = []
        step.manifest.core.config.pci.excluded_devices = {"compute-1": ["0000:41:00.2"]}

        allowedlist, excluded = step._get_pci_config([machine])

        assert "0000:41:00.2" in excluded["compute-1"]
        assert [spec["address"] for spec in allowedlist] == (
            ["0000:41:00.0"] if tag_parent else []
        )

    def test_tagged_pci_addresses_are_scoped_to_each_host(self, step, machine, nics):
        other_machine = dict(
            machine, hostname="compute-2", system_id="other-sid", nics=[]
        )

        allowedlist, excluded = step._get_pci_config([machine, other_machine])

        assert len(allowedlist) == 1
        assert set(excluded["compute-1"]) == {"0000:42:00.0", "0000:42:00.2"}
        assert set(excluded["compute-2"]) == {
            "0000:41:00.0",
            "0000:41:00.2",
            "0000:42:00.0",
            "0000:42:00.2",
        }

    @pytest.mark.parametrize("reserve_all_vfs", [False, True])
    def test_mixed_cluster_preserves_remote_managed_dpu_vfs(
        self, mocker, step, machine, nics, reserve_all_vfs
    ):
        dpu_machine = dict(machine, hostname="compute-dpu", system_id="dpu-host-sid")
        dpu_nics = [
            dict(nics[0], product_name="BlueField-3 integrated ConnectX-7"),
            dict(nics[1], product_name="ConnectX Family mlx5Gen Virtual Function"),
        ]
        dpu_nics.append(dict(dpu_nics[1], name="ens1f0v1", pci_address="0000:41:00.3"))
        step.manifest = Mock()
        step.manifest.core.config.pci.device_specs = []
        step.manifest.core.config.pci.excluded_devices = {
            "compute-dpu": ["0000:41:00.2", "0000:42:00.0"]
        }
        if reserve_all_vfs:
            step.manifest.core.config.pci.excluded_devices["compute-dpu"].append(
                "0000:41:00.3"
            )
        mocker.patch.object(
            maas_steps.maas_client,
            "list_machines",
            return_value=[{"is_dpu": True, "parent_system_id": "dpu-host-sid"}],
        )
        mocker.patch.object(
            maas_steps.nic_utils,
            "fetch_nics",
            side_effect=lambda client, node_name, jhelper, model: {
                "nics": dpu_nics if node_name == "compute-dpu" else nics
            },
        )

        allowedlist, excluded = step._get_pci_config([machine, dpu_machine])

        expected_allowedlist = [
            {
                "address": "0000:41:00.0",
                "vendor_id": "15b3",
                "product_id": "101d",
                "physical_network": None,
            }
        ]
        if not reserve_all_vfs:
            expected_allowedlist.append(
                {
                    "address": "0000:41:00.3",
                    "vendor_id": "15b3",
                    "product_id": "101e",
                    "physical_network": None,
                    "remote_managed": "true",
                }
            )
        assert allowedlist == expected_allowedlist
        expected_excluded = {
            "compute-1": ["0000:42:00.0", "0000:42:00.2"],
            "compute-dpu": ["0000:41:00.2", "0000:42:00.0"],
        }
        if reserve_all_vfs:
            expected_excluded["compute-dpu"].append("0000:41:00.3")
        assert excluded == expected_excluded

    def test_run_persists_selection_and_sends_only_unselected_exclusions(
        self, mocker, step, machine, nics, step_context
    ):
        mocker.patch.object(step, "_get_compute_machines", return_value=[machine])
        write_answers = mocker.patch("sunbeam.core.questions.write_answers")
        step.client.cluster.get_node_info.return_value = {"machineid": "1"}
        step.jhelper.get_unit_from_machine.return_value = "openstack-hypervisor/0"

        result = step.run(step_context)

        assert result.result_type == ResultType.COMPLETED
        assert step.variables["pci_whitelist"][0]["address"] == "0000:41:00.0"
        assert step.variables["excluded_devices"] == {
            "compute-1": ["0000:42:00.0", "0000:42:00.2"]
        }
        write_answers.assert_called_once_with(step.client, "PCI", step.variables)
        step.jhelper.run_action.assert_called_once_with(
            "openstack-hypervisor/0",
            "openstack-machines",
            "set-hypervisor-local-settings",
            action_params={
                "pci-excluded-devices": json.dumps(["0000:42:00.0", "0000:42:00.2"])
            },
        )


class TestMaasConfigSRIOVStepDPU:
    def _step(self):
        with patch.object(
            maas_steps.maas_client.MaasClient, "from_deployment", return_value=Mock()
        ):
            step = MaasConfigSRIOVStep(
                deployment=Mock(),
                client=Mock(),
                jhelper=Mock(),
                model="openstack-machines",
                manifest=None,
            )
        return step

    def test_dpu_parent_host_allowedlists_only_vf_nics_as_remote_managed(self):
        step = self._step()
        compute_machines = [{"system_id": "host-sid", "hostname": "compute-4"}]

        dpu_machines = [
            {"hostname": "dpu-1", "is_dpu": True, "parent_system_id": "host-sid"}
        ]
        # Only the VF (product_name has "Virtual Function") is remote-managed;
        # the PF is ignored.
        host_nics = {
            "nics": [
                {
                    "name": "ens1f0np0",
                    "pci_address": "0000:41:00.0",
                    "vendor_id": "0x15b3",
                    "product_id": "0xa2dc",
                    "product_name": "BlueField-3 integrated ConnectX-7",
                },
                {
                    "name": "ens1f0v0",
                    "pci_address": "0000:41:00.3",
                    "vendor_id": "0x15b3",
                    "product_id": "0x101e",
                    "product_name": "ConnectX Family mlx5Gen Virtual Function",
                },
            ]
        }

        with (
            patch.object(
                maas_steps.maas_client, "list_machines", return_value=dpu_machines
            ),
            patch.object(maas_steps.nic_utils, "fetch_nics", return_value=host_nics),
        ):
            pci_allowedlist, _ = step._get_pci_config(compute_machines)

        assert pci_allowedlist == [
            {
                "address": "0000:41:00.3",
                "vendor_id": "15b3",
                "product_id": "101e",
                "physical_network": None,
                "remote_managed": "true",
            }
        ]

    def test_non_dpu_parent_uses_regular_sriov_path(self):
        step = self._step()
        compute_machines = [
            {"system_id": "host-sid", "hostname": "compute-4", "nics": []}
        ]

        with (
            patch.object(maas_steps.maas_client, "list_machines", return_value=[]),
            patch.object(step, "_record_dpu_vfs") as dpu_path,
            patch.object(maas_steps.nic_utils, "fetch_nics", return_value={"nics": []}),
            patch.object(maas_steps.nic_utils, "fetch_gpus", return_value={"gpus": []}),
        ):
            step._get_pci_config(compute_machines)

        dpu_path.assert_not_called()


class TestConfigureSRIOVInfraValidation:
    """The INFRA_APPS gate only runs when the openstack plan is reapplied.

    Without PCI aliases the command only reapplies the hypervisor plan:
    unrelated INFRA_APP drift must not block it.
    """

    def _deployment(self, pci_aliases=None):
        deployment = Mock()
        manifest = deployment.get_manifest.return_value
        if pci_aliases is None:
            manifest.core.config.pci = None
        else:
            manifest.core.config.pci = Mock(aliases=pci_aliases)
        deployment.get_tfhelper.side_effect = lambda plan: Mock()
        deployment.openstack_machines_model = "openstack-machines"
        return deployment

    @patch("sunbeam.provider.maas.steps.maas_client")
    @patch("sunbeam.provider.maas.commands.retrieve_admin_credentials")
    @patch("sunbeam.provider.maas.commands.run_preflight_checks")
    @patch("sunbeam.provider.maas.commands.run_plan")
    def test_gate_precedes_config_and_manifest_storage(
        self, run_plan, _preflight, _creds, _maas_client
    ):
        import click

        from sunbeam.provider.maas.commands import configure_sriov
        from sunbeam.steps.openstack import ValidateInfraAppsStep

        deployment = self._deployment(pci_aliases=["0000:00:05.0"])
        ctx = click.Context(configure_sriov, obj=deployment)

        with ctx:
            configure_sriov.callback(
                manifest_path=Mock(),
                accept_defaults=False,
                show_hints=False,
            )

        # Order: gate, manifest storage, then the sriov config plan.
        assert run_plan.call_count == 3
        gate_plan = run_plan.call_args_list[0][0][0]
        assert gate_plan[0].__class__.__name__ == "TerraformInitStep"
        assert isinstance(gate_plan[1], ValidateInfraAppsStep)
        storage_plan = run_plan.call_args_list[1][0][0]
        assert storage_plan[0].__class__.__name__ == "AddManifestStep"
        config_plan = run_plan.call_args_list[2][0][0]
        assert config_plan[0].__class__.__name__ == "MaasConfigSRIOVStep"

    @patch("sunbeam.provider.maas.steps.maas_client")
    @patch("sunbeam.provider.maas.commands.retrieve_admin_credentials")
    @patch("sunbeam.provider.maas.commands.run_preflight_checks")
    @patch("sunbeam.provider.maas.commands.run_plan")
    def test_hypervisor_only_path_is_not_gated(
        self, run_plan, _preflight, _creds, _maas_client
    ):
        """Without PCI aliases the openstack plan is not reapplied: no gate."""
        import click

        from sunbeam.provider.maas.commands import configure_sriov
        from sunbeam.steps.openstack import ValidateInfraAppsStep

        deployment = self._deployment()
        ctx = click.Context(configure_sriov, obj=deployment)

        with ctx:
            configure_sriov.callback(
                manifest_path=Mock(),
                accept_defaults=False,
                show_hints=False,
            )

        # Order: manifest storage, then the sriov config plan. No gate.
        assert run_plan.call_count == 2
        for call in run_plan.call_args_list:
            assert not any(
                isinstance(step, ValidateInfraAppsStep) for step in call.args[0]
            )
        storage_plan = run_plan.call_args_list[0][0][0]
        assert storage_plan[0].__class__.__name__ == "AddManifestStep"
        config_plan = run_plan.call_args_list[1][0][0]
        assert config_plan[0].__class__.__name__ == "MaasConfigSRIOVStep"
