# SPDX-FileCopyrightText: 2023 - Canonical Ltd
# SPDX-License-Identifier: Apache-2.0

import copy
import json
from builtins import ConnectionRefusedError
from ssl import SSLError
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
from sunbeam.provider.maas.client import MaasClient, _convert_raw_machine
from sunbeam.provider.maas.commands import (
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
    DeploymentMachinesCheck,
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
    MaasScaleJujuStep,
    MaasSetHypervisorUnitsOptionsStep,
    MaasSetOpenStackNetworkAgentsStep,
    MachineComputeNicCheck,
    MachineNetworkCheck,
    MachineRequirementsCheck,
    MachineRoleCombinationCheck,
    MachineRolesCheck,
    MachineRootDiskCheck,
    MachineStorageCheck,
    Result,
    ResultType,
    UnitNotFoundException,
    ZoneBalanceCheck,
    ZonesCheck,
)
from sunbeam.steps.cinder_volume import (
    DisableCinderVolumeServicesStep,
    RemoveCinderVolumeServicesStep,
    RemoveCinderVolumeUnitsStep,
)
from sunbeam.steps.hypervisor import (
    RemoveHypervisorReferencesStep,
    RemoveHypervisorUnitStep,
)
from sunbeam.steps.microceph import RemoveMicrocephOSDsStep, RemoveMicrocephUnitsStep
from sunbeam.steps.microovn import RemoveMicroOVNUnitsStep


class TestConvertRawMachine:
    def test_preserves_fqdn(self):
        machine_raw = {
            "system_id": "sysid",
            "hostname": "cloud-4",
            "fqdn": "cloud-4.maas",
            "tag_names": [],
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
                "tag_names": [],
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
    @pytest.fixture(
        params=[MaasSetOpenStackNetworkAgentsStep, MaasSetHypervisorUnitsOptionsStep]
    )
    def network_step(self, mocker, request):
        client = Mock()
        client.cluster.get_node_info.return_value = {"role": ["network"]}
        step = request.param(client, Mock(), ["net1"], Mock(), "machines")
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

    def test_unit_action_receives_supported_provider_settings(
        self, network_step, mocker
    ):
        step, _ = network_step
        mocker.patch("sunbeam.feature_gates.split_roles_enabled", return_value=True)
        mocker.patch.object(step, "get_unit", return_value="provider/0")
        step.bridge_mappings = {"net1": "br-data:physnet1:bond1,enp9s0:existing"}

        assert step.run(Mock()).result_type == ResultType.COMPLETED

        params = {"bridge-mapping": "br-data:physnet1:bond1,enp9s0:existing"}
        if isinstance(step, MaasSetOpenStackNetworkAgentsStep):
            params["enable-chassis-as-gw"] = True
        step.jhelper.run_action.assert_called_once_with(
            "provider/0", "machines", step.ACTION, action_params=params
        )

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


class TestMachineRoleCombinationCheck:
    def test_compute_and_network_split_roles_disabled(self):
        machine = {
            "hostname": "test_machine",
            "roles": [RoleTags.COMPUTE.value, RoleTags.NETWORK.value],
        }
        result = MachineRoleCombinationCheck(machine).run()
        assert result.passed is DiagnosticResultType.FAILURE
        assert result.details["machine"] == "test_machine"
        assert result.message == "machine has both compute and network roles."

    def test_diagnostics_enable_required_gates_before_split_roles(self):
        machine = {
            "hostname": "test_machine",
            "roles": [RoleTags.COMPUTE.value, RoleTags.NETWORK.value],
        }
        result = MachineRoleCombinationCheck(machine).run()
        diagnostics = result.diagnostics
        assert diagnostics is not None
        assert "Remove the compute or network tag" in diagnostics
        microovn = "sudo snap set openstack feature.microovn-sdn=true"
        split_roles = "sudo snap set openstack feature.split-roles=true"
        assert microovn in diagnostics
        assert split_roles in diagnostics
        assert diagnostics.index(microovn) < diagnostics.index(split_roles)

    @patch("sunbeam.provider.maas.steps.split_roles_enabled", return_value=True)
    def test_compute_and_network_split_roles_enabled(self, _):
        machine = {
            "hostname": "test_machine",
            "roles": [RoleTags.COMPUTE.value, RoleTags.NETWORK.value],
        }
        result = MachineRoleCombinationCheck(machine).run()
        assert result.passed is DiagnosticResultType.SUCCESS

    @pytest.mark.parametrize(
        "roles",
        [
            [],
            [RoleTags.COMPUTE.value, RoleTags.STORAGE.value],
            [RoleTags.CONTROL.value, RoleTags.NETWORK.value],
        ],
    )
    def test_non_conflicting_roles(self, roles):
        machine = {"hostname": "test_machine", "roles": roles}
        result = MachineRoleCombinationCheck(machine).run()
        assert result.passed is DiagnosticResultType.SUCCESS

    def test_machine_roles_check_unaffected(self):
        """The generic roles check keeps reporting the assigned roles."""
        machine = {
            "hostname": "test_machine",
            "roles": [RoleTags.COMPUTE.value, RoleTags.NETWORK.value],
        }
        result = MachineRolesCheck(machine).run()
        assert result.passed is DiagnosticResultType.SUCCESS


class TestDeploymentMachinesCheckRoleCombination:
    def test_runs_role_combination_check_per_machine(self, mocker):
        run_check_list = mocker.patch(
            "sunbeam.provider.maas.steps._run_check_list", return_value=[]
        )
        machines = [
            {"hostname": "node1", "roles": [RoleTags.CONTROL.value]},
            {
                "hostname": "node2",
                "roles": [RoleTags.COMPUTE.value, RoleTags.NETWORK.value],
            },
        ]
        DeploymentMachinesCheck(Mock(), machines).run()
        checks = run_check_list.call_args.args[0]
        combination_checks = [
            check for check in checks if isinstance(check, MachineRoleCombinationCheck)
        ]
        assert [check.machine["hostname"] for check in combination_checks] == [
            "node1",
            "node2",
        ]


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

    def test_runs_role_combination_check(self, mocker):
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
        run_checks = mocker.patch(
            "sunbeam.provider.maas.commands._run_maas_checks",
            return_value=[{"passed": DiagnosticResultType.SUCCESS.value}],
        )
        mocker.patch(
            "sunbeam.provider.maas.commands._save_report",
            return_value="/tmp/report.yaml",
        )

        runner.invoke(validate_machine_cmd, ["node1"], obj=deployment)

        checks = run_checks.call_args.args[0]
        assert any(isinstance(c, MachineRoleCombinationCheck) for c in checks)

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
        assert result.passed is DiagnosticResultType.FAILURE
        assert result.details["machine"] == "test_machine"
        assert result.message and "no neutron NIC found" in result.message
        assert result.diagnostics
        assert "https://maas.io/docs/how-to-use-network-tags" in result.diagnostics

    def test_run_with_neutron_nic(self):
        machine = {
            "hostname": "test_machine",
            "roles": [RoleTags.COMPUTE.value],
            "nics": [{"name": "eth0", "tags": ["neutron:physnet1"]}],
        }
        check = MachineComputeNicCheck(machine)
        result = check.run()
        assert result.passed is DiagnosticResultType.SUCCESS
        assert result.details["machine"] == "test_machine"
        assert result.message and "neutron NIC found" in result.message

    def test_run_with_different_physnet_tag(self):
        """Any neutron:<physnet> tag should be accepted."""
        machine = {
            "hostname": "test_machine",
            "roles": [RoleTags.COMPUTE.value],
            "nics": [{"name": "eth0", "tags": ["neutron:physnet2"]}],
        }
        check = MachineComputeNicCheck(machine)
        result = check.run()
        assert result.passed is DiagnosticResultType.SUCCESS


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

    def test_is_skip_with_compute_and_network_roles_split_roles_disabled(
        self,
        mocker,
        maas_add_machines_to_clusterd_step,
        step_context,
    ):
        mocker.patch(
            "sunbeam.provider.maas.client.list_machines",
            return_value=[
                {"hostname": "machine1", "roles": [RoleTags.CONTROL.value]},
                {
                    "hostname": "machine2",
                    "roles": [RoleTags.COMPUTE.value, RoleTags.NETWORK.value],
                },
            ],
        )
        maas_add_machines_to_clusterd_step.client.cluster.list_nodes.return_value = []
        result = maas_add_machines_to_clusterd_step.is_skip(step_context)
        assert result.result_type == ResultType.FAILED
        assert "machine2" in result.message
        assert "machine1" not in result.message
        maas_add_machines_to_clusterd_step.client.cluster.list_nodes.assert_not_called()

    @patch("sunbeam.provider.maas.steps.split_roles_enabled", return_value=True)
    def test_is_skip_with_compute_and_network_roles_split_roles_enabled(
        self,
        _,
        mocker,
        maas_add_machines_to_clusterd_step,
        step_context,
    ):
        mocker.patch(
            "sunbeam.provider.maas.client.list_machines",
            return_value=[
                {
                    "hostname": "machine1",
                    "roles": [RoleTags.COMPUTE.value, RoleTags.NETWORK.value],
                },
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
            },
            {
                "hostname": "machine2",
                "roles": [RoleTags.COMPUTE.value],
                "system_id": "2nd",
            },
        ]
        maas_add_machines_to_clusterd_step.nodes = [
            ("machine1", [RoleTags.CONTROL.value]),
            ("machine2", [RoleTags.COMPUTE.value]),
        ]
        result = maas_add_machines_to_clusterd_step.run(step_context)
        assert result.result_type == ResultType.COMPLETED


class TestMaasDeployMachinesStep:
    @pytest.fixture
    def maas_deploy_machines_step(self):
        deployment = Mock()
        deployment.resource_tag = "test-tag"
        client = Mock()
        jhelper = Mock()
        model = "test_model"
        return MaasDeployMachinesStep(deployment, client, jhelper, model)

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
            {"name": "test_node", "machineid": 1}
        ]
        maas_deploy_machines_step.jhelper.get_machines.return_value = {
            "2": Mock(hostname="test_node")
        }
        result = maas_deploy_machines_step.is_skip(step_context)
        assert result.result_type == ResultType.FAILED
        msg = (
            "Machine test_node already exists in model test_model with id 2,"
            " expected the id 1."
        )
        assert result.message == msg

    def test_is_skip_with_nodes_to_deploy(
        self, maas_deploy_machines_step, step_context
    ):
        maas_deploy_machines_step.client.cluster.list_nodes.return_value = [
            {"name": "test_node", "machineid": -1}
        ]
        maas_deploy_machines_step.jhelper.get_machines.return_value = {}
        result = maas_deploy_machines_step.is_skip(step_context)
        assert result.result_type == ResultType.COMPLETED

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
        assert (
            maas_deploy_machines_step.jhelper.wait_all_machines_deployed.call_count == 1
        )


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

    def test_run(self, mocker, maas_deploy_machines_step, step_context):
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
        assert (
            maas_deploy_machines_step.jhelper.wait_all_machines_deployed.call_count == 1
        )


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


class FakeL2Advertisement:
    """k8s ipaddresspool."""

    def __init__(self, name):
        self.spec = {"ipAddressPools": [name]}


class TestMaasCreateLoadBalancerIPPoolsStep:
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
                    get=Mock(
                        side_effect=[
                            FakeIPPool(["10.149.100.200-10.149.100.210"]),
                            FakeL2Advertisement(pool_name),
                            FakeIPPool(["10.149.100.200-10.149.100.210"]),
                            FakeL2Advertisement(pool_name),
                        ]
                    )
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
        mocker.patch(
            "sunbeam.core.steps.l_client.Client",
            new=Mock(return_value=Mock(get=Mock(side_effect=[None, None, None, None]))),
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

    def test_run_with_missing_l2advertisement(
        self,
        deployment_k8s,
        mocker,
        read_config,
        step_context,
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
            new=Mock(
                return_value=Mock(
                    get=Mock(
                        side_effect=[
                            FakeIPPool(["10.149.100.200-10.149.100.210"]),
                            api_error,
                            FakeIPPool(["10.149.100.200-10.149.100.210"]),
                            api_error,
                        ]
                    )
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
        # Only 2 get calls for public pool (ipaddresspool + l2advertisement)
        assert step.kube.get.call_count == 2
        assert step.kube.delete.call_count == 0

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
                    get=Mock(
                        side_effect=[
                            FakeIPPool(["10.149.100.120-10.149.100.130"]),
                            FakeL2Advertisement(pool_name),
                            FakeIPPool(["10.149.100.120-10.149.100.130"]),
                            FakeL2Advertisement(pool_name),
                        ]
                    )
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

    def test_run_with_compute_and_network_both_need_nic(self):
        """Both compute and network nodes require a neutron NIC."""
        for role in [RoleTags.COMPUTE.value, RoleTags.NETWORK.value]:
            machine = {
                "hostname": f"test_machine_{role}",
                "roles": [role],
                "nics": [{"name": "eth1", "tags": ["neutron:physnet1"]}],
            }
            check = MachineComputeNicCheck(machine)
            result = check.run()
            assert result.passed is DiagnosticResultType.SUCCESS
            assert result.message and "neutron NIC found" in result.message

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


class TestMachineComputeNicCheckSplitRoles:
    """Test MachineComputeNicCheck behavior when feature.split-roles is enabled."""

    @patch("sunbeam.provider.maas.steps.split_roles_enabled", return_value=True)
    def test_split_roles_on_compute_only_no_nic_success(self, mock_split):
        """Split-roles ON + compute-only node without NIC → SUCCESS."""
        machine = {
            "hostname": "test_machine",
            "roles": [RoleTags.COMPUTE.value],
            "nics": [{"name": "eth0", "tags": []}],
        }
        check = MachineComputeNicCheck(machine)
        result = check.run()
        assert result.passed is DiagnosticResultType.SUCCESS
        assert result.message and "not required" in result.message

    @patch("sunbeam.provider.maas.steps.split_roles_enabled", return_value=True)
    def test_split_roles_on_compute_only_with_nic_warns(self, mock_split):
        """Split-roles ON + compute-only with neutron NIC → WARNING."""
        machine = {
            "hostname": "test_machine",
            "roles": [RoleTags.COMPUTE.value],
            "nics": [{"name": "eth0", "tags": ["neutron:physnet1"]}],
        }
        check = MachineComputeNicCheck(machine)
        result = check.run()
        assert result.passed is DiagnosticResultType.WARNING
        assert result.message and "will be ignored" in result.message

    @patch("sunbeam.provider.maas.steps.split_roles_enabled", return_value=True)
    def test_split_roles_on_network_node_no_nic_failure(self, mock_split):
        """Split-roles ON + network node without NIC → FAILURE."""
        machine = {
            "hostname": "test_machine",
            "roles": [RoleTags.NETWORK.value],
            "nics": [{"name": "eth0", "tags": []}],
        }
        check = MachineComputeNicCheck(machine)
        result = check.run()
        assert result.passed is DiagnosticResultType.FAILURE

    @patch("sunbeam.provider.maas.steps.split_roles_enabled", return_value=True)
    def test_split_roles_on_network_node_with_nic_success(self, mock_split):
        """Split-roles ON + network node with NIC → SUCCESS."""
        machine = {
            "hostname": "test_machine",
            "roles": [RoleTags.NETWORK.value],
            "nics": [{"name": "eth0", "tags": ["neutron:physnet1"]}],
        }
        check = MachineComputeNicCheck(machine)
        result = check.run()
        assert result.passed is DiagnosticResultType.SUCCESS

    @patch("sunbeam.provider.maas.steps.split_roles_enabled", return_value=True)
    def test_split_roles_on_compute_network_with_nic_success(self, mock_split):
        """Split-roles ON + compute+network node with NIC → SUCCESS."""
        machine = {
            "hostname": "test_machine",
            "roles": [RoleTags.COMPUTE.value, RoleTags.NETWORK.value],
            "nics": [{"name": "eth0", "tags": ["neutron:physnet1"]}],
        }
        check = MachineComputeNicCheck(machine)
        result = check.run()
        assert result.passed is DiagnosticResultType.SUCCESS

    @patch("sunbeam.provider.maas.steps.split_roles_enabled", return_value=True)
    def test_split_roles_on_compute_network_no_nic_failure(self, mock_split):
        """Split-roles ON + compute+network node without NIC → FAILURE."""
        machine = {
            "hostname": "test_machine",
            "roles": [RoleTags.COMPUTE.value, RoleTags.NETWORK.value],
            "nics": [{"name": "eth0", "tags": []}],
        }
        check = MachineComputeNicCheck(machine)
        result = check.run()
        assert result.passed is DiagnosticResultType.FAILURE

    @patch("sunbeam.provider.maas.steps.split_roles_enabled", return_value=True)
    def test_split_roles_on_control_only_success(self, mock_split):
        """Split-roles ON + control-only node → SUCCESS."""
        machine = {
            "hostname": "test_machine",
            "roles": [RoleTags.CONTROL.value],
            "nics": [{"name": "eth0", "tags": []}],
        }
        check = MachineComputeNicCheck(machine)
        result = check.run()
        assert result.passed is DiagnosticResultType.SUCCESS

    @patch("sunbeam.provider.maas.steps.split_roles_enabled", return_value=True)
    def test_split_roles_on_control_with_nic_warns(self, mock_split):
        """Split-roles ON + control-only with neutron NIC → WARNING."""
        machine = {
            "hostname": "test_machine",
            "roles": [RoleTags.CONTROL.value],
            "nics": [{"name": "eth0", "tags": ["neutron:physnet1"]}],
        }
        check = MachineComputeNicCheck(machine)
        result = check.run()
        assert result.passed is DiagnosticResultType.WARNING
        assert result.message and "will be ignored" in result.message

    @patch("sunbeam.provider.maas.steps.split_roles_enabled", return_value=True)
    def test_split_roles_on_no_roles_failure(self, mock_split):
        """Split-roles ON + no roles → FAILURE."""
        machine = {
            "hostname": "test_machine",
            "roles": [],
            "nics": [{"name": "eth0", "tags": []}],
        }
        check = MachineComputeNicCheck(machine)
        result = check.run()
        assert result.passed is DiagnosticResultType.FAILURE

    @patch("sunbeam.provider.maas.steps.split_roles_enabled", return_value=False)
    def test_split_roles_off_compute_only_no_nic_failure(self, mock_split):
        """Split-roles OFF + compute-only without NIC → FAILURE."""
        machine = {
            "hostname": "test_machine",
            "roles": [RoleTags.COMPUTE.value],
            "nics": [{"name": "eth0", "tags": []}],
        }
        check = MachineComputeNicCheck(machine)
        result = check.run()
        assert result.passed is DiagnosticResultType.FAILURE

    @patch("sunbeam.provider.maas.steps.split_roles_enabled", return_value=False)
    def test_split_roles_off_network_only_no_nic_failure(self, mock_split):
        """Split-roles OFF + network-only without NIC → FAILURE."""
        machine = {
            "hostname": "test_machine",
            "roles": [RoleTags.NETWORK.value],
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

    @patch("sunbeam.provider.maas.steps.split_roles_enabled", return_value=True)
    def test_split_roles_compute_with_physnet2_warns(self, mock_split):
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


class TestMaasConfigSRIOVStep:
    @pytest.fixture
    def step(self, mocker):
        mocker.patch.object(
            maas_steps.maas_client.MaasClient, "from_deployment", return_value=Mock()
        )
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

        whitelist, excluded = step._get_pci_config([machine])

        assert whitelist == [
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

        whitelist, excluded = step._get_pci_config([machine])

        assert whitelist == [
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

        whitelist, excluded = step._get_pci_config([machine])

        assert whitelist == []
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

        whitelist, excluded = step._get_pci_config([machine])

        assert whitelist[0] == gpu_spec
        assert len(whitelist) == 2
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

        whitelist, excluded = step._get_pci_config([machine])

        assert whitelist == [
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

        whitelist, excluded = step._get_pci_config([machine])

        assert whitelist == [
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

        whitelist, excluded = step._get_pci_config([machine])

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
        assert whitelist == expected_specs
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

        whitelist, excluded = step._get_pci_config([machine])

        assert whitelist == (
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

        whitelist, excluded = step._get_pci_config([machine])

        assert whitelist == []
        assert excluded == {"compute-1": ["0000:41:00.0"]}

    def test_excluded_manifest_pf_spec_does_not_hide_child_vf_spec(
        self, step, machine, nics
    ):
        pf_spec = {"address": "0000:41:00.0", "physical_network": None}
        step.manifest = Mock()
        step.manifest.core.config.pci.device_specs = [pf_spec]
        step.manifest.core.config.pci.excluded_devices = {"compute-1": ["0000:41:00.0"]}

        whitelist, excluded = step._get_pci_config([machine])

        assert whitelist == [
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

        whitelist, excluded = step._get_pci_config([machine])

        assert whitelist == [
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

        whitelist, excluded = step._get_pci_config([machine])

        assert "0000:41:00.2" in excluded["compute-1"]
        assert [spec["address"] for spec in whitelist] == (
            ["0000:41:00.0"] if tag_parent else []
        )

    def test_tagged_pci_addresses_are_scoped_to_each_host(self, step, machine, nics):
        other_machine = dict(
            machine, hostname="compute-2", system_id="other-sid", nics=[]
        )

        whitelist, excluded = step._get_pci_config([machine, other_machine])

        assert len(whitelist) == 1
        assert set(excluded["compute-1"]) == {"0000:42:00.0", "0000:42:00.2"}
        assert set(excluded["compute-2"]) == {
            "0000:41:00.0",
            "0000:41:00.2",
            "0000:42:00.0",
            "0000:42:00.2",
        }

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
        self, run_plan_cmd, run_preflight, juju_helper, force_arg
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
