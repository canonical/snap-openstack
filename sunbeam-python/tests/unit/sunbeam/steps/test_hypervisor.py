# SPDX-FileCopyrightText: 2023 - Canonical Ltd
# SPDX-License-Identifier: Apache-2.0

import json
from unittest.mock import Mock, call, patch

import click
import pytest
from keystoneauth1.exceptions.catalog import EndpointNotFound
from keystoneauth1.exceptions.connection import ConnectFailure
from openstack.exceptions import SDKException

from sunbeam.clusterd.service import NodeNotExistInClusterException
from sunbeam.core.common import ResultType
from sunbeam.core.juju import ApplicationNotFoundException, ModelNotFoundException
from sunbeam.core.terraform import TerraformException
from sunbeam.steps.hypervisor import (
    DeployHypervisorApplicationStep,
    ReapplyHypervisorOptionalIntegrationsStep,
    ReapplyHypervisorTerraformPlanStep,
    RemoveHypervisorReferencesStep,
    RemoveHypervisorUnitStep,
)


# Common fixtures
# Additional fixtures specific to hypervisor tests
@pytest.fixture
def read_config_patch():
    """Patch for read_config function."""
    with patch(
        "sunbeam.steps.hypervisor.read_config",
        Mock(return_value={"model": "openstack"}),
    ) as mock:
        yield mock


def test_deploy_hypervisor_uses_openstack_snap_channel(
    basic_deployment, basic_client, basic_jhelper, mocker
):
    mocker.patch("sunbeam.steps.hypervisor.OPENSTACK_CHANNEL", "2026.1/edge")
    basic_client.cluster.list_nodes_by_role.return_value = []
    step = DeployHypervisorApplicationStep(
        basic_deployment,
        basic_client,
        Mock(),
        Mock(output=lambda: {}),
        Mock(),
        basic_jhelper,
        Mock(),
        "openstack-machines",
    )

    with patch("sunbeam.steps.hypervisor.get_vault_kv_offer_url", return_value=None):
        assert step.extra_tfvars()["snap_channel"] == "2026.1/edge"


class TestRemoveHypervisorUnitStep:
    @pytest.fixture
    def remove_hypervisor_step(
        self,
        basic_client,
        test_name,
        basic_jhelper,
        test_model,
        basic_deployment,
        read_config_patch,
    ):
        """Create RemoveHypervisorUnitStep instance for testing."""
        return RemoveHypervisorUnitStep(
            basic_client,
            basic_jhelper,
            basic_deployment,
            test_name,
            test_model,
        )

    def test_is_skip(
        self,
        remove_hypervisor_step,
        basic_client,
        basic_jhelper,
        read_config_patch,
        step_context,
    ):
        id = "1"
        basic_client.cluster.get_node_info.return_value = {"machineid": id}
        basic_jhelper.get_application.return_value = Mock(
            units={"hypervisor/1": Mock(machine=id)}
        )
        basic_jhelper.run_action.return_value = {"results": {"result": []}}

        result = remove_hypervisor_step.is_skip(step_context)

        basic_client.cluster.get_node_info.assert_called_once()
        basic_jhelper.get_application.assert_called_once()
        assert result.result_type == ResultType.COMPLETED

    def test_is_skip_node_missing(
        self,
        basic_client,
        test_name,
        basic_jhelper,
        test_model,
        basic_deployment,
        read_config_patch,
        step_context,
    ):
        basic_client.cluster.get_node_info.side_effect = NodeNotExistInClusterException(
            "Node missing..."
        )

        step = RemoveHypervisorUnitStep(
            basic_client,
            basic_jhelper,
            basic_deployment,
            test_name,
            test_model,
        )
        result = step.is_skip(step_context)

        basic_client.cluster.get_node_info.assert_called_once()
        assert result.result_type == ResultType.SKIPPED

    def test_is_skip_application_missing(
        self,
        basic_client,
        test_name,
        basic_jhelper,
        test_model,
        basic_deployment,
        read_config_patch,
        step_context,
    ):
        basic_jhelper.get_application.side_effect = ApplicationNotFoundException(
            "Application missing..."
        )

        step = RemoveHypervisorUnitStep(
            basic_client,
            basic_jhelper,
            basic_deployment,
            test_name,
            test_model,
        )
        result = step.is_skip(step_context)

        basic_jhelper.get_application.assert_called_once()
        assert result.result_type == ResultType.SKIPPED

    def test_is_skip_unit_missing(
        self,
        basic_client,
        test_name,
        basic_jhelper,
        test_model,
        basic_deployment,
        read_config_patch,
        step_context,
    ):
        basic_client.cluster.get_node_info.return_value = {}
        basic_jhelper.get_application.return_value = Mock(units={})

        step = RemoveHypervisorUnitStep(
            basic_client,
            basic_jhelper,
            basic_deployment,
            test_name,
            test_model,
        )
        result = step.is_skip(step_context)

        basic_client.cluster.get_node_info.assert_called_once()
        basic_jhelper.get_application.assert_called_once()
        assert result.result_type == ResultType.SKIPPED

    def test_is_skip_running_guests(
        self,
        basic_client,
        test_name,
        basic_jhelper,
        test_model,
        basic_deployment,
        read_config_patch,
        step_context,
    ):
        basic_client.cluster.get_node_info.return_value = {"machineid": "1"}
        basic_jhelper.get_application.return_value = Mock(
            units={"hypervisor/1": Mock(machine="1")}
        )
        basic_jhelper.run_action.return_value = {"result": json.dumps(["1", "2"])}
        step = RemoveHypervisorUnitStep(
            basic_client,
            basic_jhelper,
            basic_deployment,
            test_name,
            test_model,
        )
        result = step.is_skip(step_context)
        assert result.result_type == ResultType.FAILED

    @patch("sunbeam.steps.hypervisor.remove_hypervisor")
    def test_run(
        self,
        remove_hypervisor,
        basic_client,
        test_name,
        basic_jhelper,
        test_model,
        basic_deployment,
        read_config_patch,
        step_context,
    ):
        step = RemoveHypervisorUnitStep(
            basic_client,
            basic_jhelper,
            basic_deployment,
            test_name,
            test_model,
        )
        step.unit = "unit/1"
        result = step.run(step_context)
        assert result.result_type == ResultType.COMPLETED
        remove_hypervisor.assert_called_once_with(
            basic_jhelper, basic_deployment, "test-0"
        )

    @patch("sunbeam.steps.hypervisor.remove_hypervisor")
    def test_run_guests(
        self,
        remove_hypervisor,
        basic_client,
        test_name,
        basic_jhelper,
        test_model,
        basic_deployment,
        read_config_patch,
        step_context,
    ):
        step = RemoveHypervisorUnitStep(
            basic_client,
            basic_jhelper,
            basic_deployment,
            test_name,
            test_model,
        )
        result = step.run(step_context)
        assert result.result_type == ResultType.FAILED
        assert not remove_hypervisor.called

    @patch("sunbeam.steps.hypervisor.remove_hypervisor")
    def test_run_guests_force(
        self,
        remove_hypervisor,
        basic_client,
        test_name,
        basic_jhelper,
        test_model,
        basic_deployment,
        read_config_patch,
        step_context,
    ):
        basic_jhelper.run_action.return_value = {"result": json.dumps(["1", "2"])}
        step = RemoveHypervisorUnitStep(
            basic_client,
            basic_jhelper,
            basic_deployment,
            test_name,
            test_model,
            True,
        )
        step.unit = "unit/1"
        result = step.run(step_context)
        assert result.result_type == ResultType.COMPLETED
        remove_hypervisor.assert_called_once_with(
            basic_jhelper, basic_deployment, "test-0"
        )

    @patch("sunbeam.steps.hypervisor.remove_hypervisor")
    def test_run_application_not_found(
        self,
        remove_hypervisor,
        basic_client,
        test_name,
        basic_jhelper,
        test_model,
        basic_deployment,
        read_config_patch,
        step_context,
    ):
        basic_jhelper.run_action.return_value = {"result": "[]"}
        basic_jhelper.remove_unit.side_effect = ApplicationNotFoundException(
            "Application missing..."
        )

        step = RemoveHypervisorUnitStep(
            basic_client,
            basic_jhelper,
            basic_deployment,
            test_name,
            test_model,
        )
        step.unit = "unit/1"
        result = step.run(step_context)

        basic_jhelper.remove_unit.assert_called_once()
        assert result.result_type == ResultType.FAILED
        assert result.message == "Application missing..."

    @patch("sunbeam.steps.hypervisor.remove_hypervisor")
    def test_run_timeout(
        self,
        remove_hypervisor,
        basic_client,
        test_name,
        basic_jhelper,
        test_model,
        basic_deployment,
        read_config_patch,
        step_context,
    ):
        basic_jhelper.run_action.return_value = {"result": "[]"}
        basic_jhelper.wait_application_ready.side_effect = TimeoutError("timed out")

        step = RemoveHypervisorUnitStep(
            basic_client,
            basic_jhelper,
            basic_deployment,
            test_name,
            test_model,
        )
        step.unit = "unit/1"
        result = step.run(step_context)

        basic_jhelper.wait_application_ready.assert_called_once()
        assert result.result_type == ResultType.FAILED
        assert result.message == "timed out"


class TestRemoveHypervisorReferencesStep:
    @patch("sunbeam.steps.hypervisor.get_admin_connection")
    @patch("sunbeam.steps.hypervisor.remove_network_service")
    @patch("sunbeam.steps.hypervisor.remove_compute_service")
    def test_run_removes_short_and_fqdn_references(
        self,
        remove_compute_service,
        remove_network_service,
        get_admin_connection,
        basic_jhelper,
        basic_deployment,
        step_context,
    ):
        conn = Mock()
        conn.compute.services.return_value = []
        conn.network.agents.return_value = []
        get_admin_connection.return_value = conn
        step = RemoveHypervisorReferencesStep(
            basic_jhelper,
            basic_deployment,
            "cloud-4",
            "cloud-4.maas",
        )

        result = step.run(step_context)

        assert result.result_type == ResultType.COMPLETED
        assert remove_compute_service.call_args_list == [
            call("cloud-4", conn),
            call("cloud-4.maas", conn),
        ]
        assert remove_network_service.call_args_list == [
            call("cloud-4", conn),
            call("cloud-4.maas", conn),
        ]
        assert conn.compute.services.call_args_list == [
            call(host="cloud-4"),
            call(host="cloud-4.maas"),
        ]
        assert conn.network.agents.call_args_list == [
            call(host="cloud-4"),
            call(host="cloud-4.maas"),
        ]

    @patch("sunbeam.steps.hypervisor.HYPERVISOR_REFERENCES_POLL_INTERVAL", 0)
    @patch("sunbeam.steps.hypervisor.get_admin_connection")
    @patch("sunbeam.steps.hypervisor.remove_network_service")
    @patch("sunbeam.steps.hypervisor.remove_compute_service")
    def test_run_retries_until_references_are_gone(
        self,
        remove_compute_service,
        remove_network_service,
        get_admin_connection,
        basic_jhelper,
        basic_deployment,
        step_context,
    ):
        conn = Mock()
        conn.compute.services.side_effect = [[Mock()], [], [], []]
        conn.network.agents.return_value = []
        get_admin_connection.return_value = conn
        step = RemoveHypervisorReferencesStep(
            basic_jhelper,
            basic_deployment,
            "cloud-4",
            "cloud-4.maas",
        )

        result = step.run(step_context)

        assert result.result_type == ResultType.COMPLETED
        assert remove_compute_service.call_count == 4
        assert remove_network_service.call_count == 4

    @patch("sunbeam.steps.hypervisor.get_admin_connection")
    @patch("sunbeam.steps.hypervisor.remove_network_service")
    @patch("sunbeam.steps.hypervisor.remove_compute_service")
    def test_run_deduplicates_equal_hostnames(
        self,
        remove_compute_service,
        remove_network_service,
        get_admin_connection,
        basic_jhelper,
        basic_deployment,
        step_context,
    ):
        conn = Mock()
        conn.compute.services.return_value = []
        conn.network.agents.return_value = []
        get_admin_connection.return_value = conn
        step = RemoveHypervisorReferencesStep(
            basic_jhelper,
            basic_deployment,
            "cloud-4",
            "cloud-4",
        )

        result = step.run(step_context)

        assert result.result_type == ResultType.COMPLETED
        remove_compute_service.assert_called_once_with("cloud-4", conn)
        remove_network_service.assert_called_once_with("cloud-4", conn)

    @pytest.mark.parametrize(
        "error",
        [
            SDKException("control plane unavailable"),
            EndpointNotFound("control plane unavailable"),
            click.ClickException("Unable to get keystone leader"),
        ],
    )
    @patch("sunbeam.steps.hypervisor.get_admin_connection")
    def test_run_force_skips_client_error(
        self,
        get_admin_connection,
        basic_jhelper,
        basic_deployment,
        step_context,
        error,
    ):
        get_admin_connection.side_effect = error
        step = RemoveHypervisorReferencesStep(
            basic_jhelper,
            basic_deployment,
            "cloud-4",
            "cloud-4.maas",
            force=True,
        )

        result = step.run(step_context)

        assert result.result_type == ResultType.SKIPPED
        assert result.message == str(error)
        get_admin_connection.assert_called_once_with(basic_jhelper, basic_deployment)

    @pytest.mark.parametrize(
        "error",
        [
            ConnectFailure("control plane unavailable"),
            click.ClickException("Unable to get keystone leader"),
        ],
    )
    @patch("sunbeam.steps.hypervisor.HYPERVISOR_REFERENCES_POLL_INTERVAL", 0)
    @patch("sunbeam.steps.hypervisor.get_admin_connection")
    def test_run_retries_client_error(
        self,
        get_admin_connection,
        basic_jhelper,
        basic_deployment,
        step_context,
        error,
    ):
        conn = Mock()
        conn.compute.services.return_value = []
        conn.network.agents.return_value = []
        get_admin_connection.side_effect = [error, conn]
        step = RemoveHypervisorReferencesStep(
            basic_jhelper,
            basic_deployment,
            "cloud-4",
            "cloud-4.maas",
        )

        result = step.run(step_context)

        assert result.result_type == ResultType.COMPLETED
        assert get_admin_connection.call_count == 2

    @patch("sunbeam.steps.hypervisor.HYPERVISOR_REFERENCES_TIMEOUT", 0)
    @patch("sunbeam.steps.hypervisor.get_admin_connection")
    @patch("sunbeam.steps.hypervisor.remove_network_service")
    @patch("sunbeam.steps.hypervisor.remove_compute_service")
    def test_run_fails_when_references_persist(
        self,
        remove_compute_service,
        remove_network_service,
        get_admin_connection,
        basic_jhelper,
        basic_deployment,
        step_context,
    ):
        conn = Mock()
        conn.compute.services.return_value = [Mock()]
        conn.network.agents.return_value = [Mock()]
        get_admin_connection.return_value = conn
        step = RemoveHypervisorReferencesStep(
            basic_jhelper,
            basic_deployment,
            "cloud-4",
            "cloud-4.maas",
        )

        result = step.run(step_context)

        assert result.result_type == ResultType.FAILED
        assert remove_compute_service.called
        assert remove_network_service.called

    @pytest.mark.parametrize("force", [False, True])
    @pytest.mark.parametrize(
        "error",
        [
            ModelNotFoundException("Model 'openstack' not found"),
            ApplicationNotFoundException("Application 'keystone' not found"),
        ],
    )
    @patch("sunbeam.steps.hypervisor.get_admin_connection")
    def test_run_skips_without_control_plane(
        self,
        get_admin_connection,
        basic_jhelper,
        basic_deployment,
        step_context,
        force,
        error,
    ):
        get_admin_connection.side_effect = error
        step = RemoveHypervisorReferencesStep(
            basic_jhelper,
            basic_deployment,
            "cloud-4",
            "cloud-4.maas",
            force=force,
        )

        result = step.run(step_context)

        assert result.result_type == ResultType.SKIPPED
        get_admin_connection.assert_called_once_with(basic_jhelper, basic_deployment)


class TestReapplyHypervisorTerraformPlanStep:
    @pytest.fixture
    def get_network_config_patch(self):
        """Patch for get_external_network_configs function."""
        with patch(
            "sunbeam.steps.hypervisor.get_external_network_configs",
            Mock(return_value={}),
        ) as mock:
            yield mock

    @pytest.fixture
    def get_pci_allowedlist_config_patch(self):
        """Patch for get_pci_allowedlist_config function."""
        with patch(
            "sunbeam.steps.hypervisor.get_pci_allowedlist_config",
            Mock(return_value={}),
        ) as mock:
            yield mock

    @pytest.fixture
    def get_dpdk_config_patch(self):
        """Patch for get_dpdk_config function."""
        with patch(
            "sunbeam.steps.hypervisor.get_dpdk_config",
            Mock(return_value={}),
        ) as mock:
            yield mock

    @pytest.fixture
    def reapply_hypervisor_step(
        self,
        basic_client,
        basic_tfhelper,
        basic_jhelper,
        basic_manifest,
        test_model,
        read_config_patch,
        get_network_config_patch,
        get_pci_allowedlist_config_patch,
        get_dpdk_config_patch,
    ):
        """Create ReapplyHypervisorTerraformPlanStep instance for testing."""
        basic_client.cluster.list_nodes_by_role.return_value = []
        return ReapplyHypervisorTerraformPlanStep(
            basic_client, basic_tfhelper, basic_jhelper, basic_manifest, test_model
        )

    def test_is_skip(
        self,
        basic_client,
        basic_tfhelper,
        basic_jhelper,
        basic_manifest,
        test_model,
        read_config_patch,
        get_network_config_patch,
        get_pci_allowedlist_config_patch,
        get_dpdk_config_patch,
        step_context,
    ):
        basic_client.cluster.list_nodes_by_role.return_value = ["node-1"]
        step = ReapplyHypervisorTerraformPlanStep(
            basic_client, basic_tfhelper, basic_jhelper, basic_manifest, test_model
        )
        result = step.is_skip(step_context)

        assert result.result_type == ResultType.COMPLETED

    def test_run_pristine_installation(
        self,
        reapply_hypervisor_step,
        basic_jhelper,
        basic_tfhelper,
        step_context,
    ):
        basic_jhelper.get_application.side_effect = ApplicationNotFoundException(
            "not found"
        )

        with patch(
            "sunbeam.steps.hypervisor.get_vault_kv_offer_url", return_value=None
        ):
            result = reapply_hypervisor_step.run(step_context)

        basic_tfhelper.update_tfvars_and_apply_tf.assert_called_once()
        basic_jhelper.wait_until_desired_status.assert_called_once()
        call_args = basic_jhelper.wait_until_desired_status.call_args
        assert call_args.args == ("test-model", ["openstack-hypervisor"])
        assert call_args.kwargs["status"] == ["active", "unknown", "waiting"]
        assert call_args.kwargs["agent_status"] == ["idle"]
        assert result.result_type == ResultType.COMPLETED

    def test_reapply_without_saved_base_keeps_noble_hypervisor(
        self, reapply_hypervisor_step, basic_jhelper, basic_tfhelper, step_context
    ):
        basic_jhelper.get_deployment_charm_base.return_value = "ubuntu@24.04"

        with patch(
            "sunbeam.steps.hypervisor.get_vault_kv_offer_url", return_value=None
        ):
            result = reapply_hypervisor_step.run(step_context)

        assert result.result_type == ResultType.COMPLETED
        basic_jhelper.get_deployment_charm_base.assert_called_once_with(
            "test-model", "openstack-hypervisor"
        )
        apply = basic_tfhelper.update_tfvars_and_apply_tf
        assert apply.call_args.kwargs["override_tfvars"]["charm_base"] == "ubuntu@24.04"

    @patch("sunbeam.steps.hypervisor.get_external_network_configs")
    @patch("sunbeam.steps.hypervisor.get_pci_allowedlist_config")
    @patch("sunbeam.steps.hypervisor.get_dpdk_config")
    def test_run_after_configure_step(
        self,
        get_dpdk_config,
        get_pci_allowedlist_config,
        get_external_network_configs,
        basic_client,
        basic_tfhelper,
        basic_jhelper,
        basic_manifest,
        test_model,
        read_config_patch,
        step_context,
    ):
        # This is a case where external network configs are already added
        # and Reapply terraform plan is called.
        # Check if override_tfvars contain external network configs
        # previously added
        network_config_tfvars = {
            "external-bridge": "br-ex",
            "external-bridge-address": "172.16.2.1/24",
            "physnet-name": "physnet1",
        }
        pci_config_tfvars = {
            "pci-device-specs": '[{"vendor_id": "8086", "product_id": "1563", "physical_network": "physnet1"}]'
        }
        dpdk_config_tfvars = {
            "dpdk-enabled": False,
            "dpdk-datapath-cores": 0,
            "dpdk-controlplane-cores": 0,
            "dpdk-memory": 0,
            "dpdk-driver": "vfio-pci",
        }
        get_external_network_configs.return_value = network_config_tfvars
        get_pci_allowedlist_config.return_value = pci_config_tfvars
        get_dpdk_config.return_value = dpdk_config_tfvars
        # Configure the mock to return an empty list for storage nodes
        basic_client.cluster.list_nodes_by_role.return_value = []
        step = ReapplyHypervisorTerraformPlanStep(
            basic_client, basic_tfhelper, basic_jhelper, basic_manifest, test_model
        )

        basic_jhelper.get_model_owner.return_value = "test-owner"
        basic_jhelper.get_model_uuid.return_value = "test-uuid"

        with patch(
            "sunbeam.steps.hypervisor.get_vault_kv_offer_url", return_value=None
        ):
            result = step.run(step_context)

        basic_tfhelper.update_tfvars_and_apply_tf.assert_called_once()

        expected_override_tfvars: dict = {
            "charm_config": {},
            "vault-kv-offer-url": None,
            "vault-kv-offering-controller": None,
        }
        expected_override_tfvars["charm_config"].update(network_config_tfvars)
        expected_override_tfvars["charm_config"].update(pci_config_tfvars)
        expected_override_tfvars["charm_config"].update(dpdk_config_tfvars)

        override_tfvars_from_mock_call = (
            basic_tfhelper.update_tfvars_and_apply_tf.call_args.kwargs.get(
                "override_tfvars", {}
            )
        )
        expected_override_tfvars["machine_model_uuid"] = "test-uuid"
        expected_override_tfvars["charm_base"] = "ubuntu@26.04"

        assert override_tfvars_from_mock_call == expected_override_tfvars
        assert result.result_type == ResultType.COMPLETED

    def test_run_uses_confirmed_offer_instead_of_saved_candidate(
        self, reapply_hypervisor_step, basic_tfhelper, step_context
    ):
        with patch(
            "sunbeam.steps.hypervisor.get_vault_kv_offer_url",
            return_value="confirmed.vault-kv",
        ):
            reapply_hypervisor_step.run(step_context)

        override = basic_tfhelper.update_tfvars_and_apply_tf.call_args.kwargs[
            "override_tfvars"
        ]
        assert override["vault-kv-offer-url"] == "confirmed.vault-kv"
        assert override["vault-kv-offering-controller"] is None

    def test_run_uses_remote_controller_from_confirmed_offer(
        self, reapply_hypervisor_step, basic_tfhelper, step_context
    ):
        with patch(
            "sunbeam.steps.hypervisor.get_vault_kv_offer_url",
            return_value="vault-controller:admin/vault.vault-kv",
        ):
            reapply_hypervisor_step.run(step_context)

        override = basic_tfhelper.update_tfvars_and_apply_tf.call_args.kwargs[
            "override_tfvars"
        ]
        assert override["vault-kv-offering-controller"] == "vault-controller"

    def test_run_tf_apply_failed(
        self, reapply_hypervisor_step, basic_tfhelper, step_context
    ):
        basic_tfhelper.update_tfvars_and_apply_tf.side_effect = TerraformException(
            "apply failed..."
        )

        with patch(
            "sunbeam.steps.hypervisor.get_vault_kv_offer_url", return_value=None
        ):
            result = reapply_hypervisor_step.run(step_context)

        basic_tfhelper.update_tfvars_and_apply_tf.assert_called_once()
        assert result.result_type == ResultType.FAILED
        assert result.message == "apply failed..."

    def test_run_waiting_timed_out(
        self, reapply_hypervisor_step, basic_jhelper, step_context
    ):
        basic_jhelper.wait_until_desired_status.side_effect = TimeoutError("timed out")

        with patch(
            "sunbeam.steps.hypervisor.get_vault_kv_offer_url", return_value=None
        ):
            result = reapply_hypervisor_step.run(step_context)

        basic_jhelper.wait_until_desired_status.assert_called_once()
        assert result.result_type == ResultType.FAILED
        assert result.message == "timed out"


class TestReapplyHypervisorOptionalIntegrationsStep:
    def test_tf_apply_extra_args_includes_barbican(self):
        """Barbican integration target must be in the optional integrations list."""
        step = ReapplyHypervisorOptionalIntegrationsStep.__new__(
            ReapplyHypervisorOptionalIntegrationsStep
        )
        args = step.tf_apply_extra_args()
        assert "-target=juju_integration.hypervisor-barbican" in args

    def test_tf_apply_extra_args_includes_masakari(self):
        """Masakari integration target must still be present after barbican addition."""
        step = ReapplyHypervisorOptionalIntegrationsStep.__new__(
            ReapplyHypervisorOptionalIntegrationsStep
        )
        args = step.tf_apply_extra_args()
        assert "-target=juju_integration.hypervisor-masakari" in args
