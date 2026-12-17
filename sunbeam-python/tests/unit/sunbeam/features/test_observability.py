# SPDX-FileCopyrightText: 2023 - Canonical Ltd
# SPDX-License-Identifier: Apache-2.0

import json
import re
from pathlib import Path
from unittest.mock import MagicMock, Mock, patch
from unittest.mock import call as mock_call

import click
import pytest
from jubilant.statustypes import AppStatus, AppStatusRelation, FormattedBase

from sunbeam.clusterd.service import ConfigItemNotFoundException
from sunbeam.core.common import ResultType
from sunbeam.core.manifest import Manifest
from sunbeam.core.terraform import TerraformException
from sunbeam.features.observability import feature as observability_feature


@pytest.fixture()
def observabilityfeature():
    with patch("sunbeam.features.observability.feature.ObservabilityFeature") as p:
        p.external_offer_relations.side_effect = lambda: {
            "grafana-dashboards-provider": p.grafana_offer_url,
            "send-remote-write": p.prometheus_offer_url,
            "send-loki-logs": p.loki_offer_url,
        }
        yield p


@pytest.fixture()
def ssnap():
    with patch("sunbeam.core.k8s.Snap") as p:
        yield p


@pytest.fixture()
def update_config():
    with patch("sunbeam.features.observability.feature.update_config") as p:
        yield p


@pytest.fixture()
def read_config_obs():
    with patch("sunbeam.features.observability.feature.read_config") as p:
        yield p


@pytest.fixture()
def k8shelper():
    with patch("sunbeam.features.observability.feature.K8SHelper") as p:
        p.get_default_storageclass.return_value = "csi-rawfile-default"
        yield p


@pytest.fixture()
def run_plan_obs():
    with patch("sunbeam.features.observability.feature.run_plan") as p:
        yield p


@pytest.fixture()
def juju_helper_obs():
    with patch("sunbeam.features.observability.feature.JujuHelper") as p:
        yield p


class TestDeployObservabilityStackStep:
    def test_run(
        self,
        deployment,
        tfhelper,
        jhelper,
        observabilityfeature,
        ssnap,
        read_config_obs,
        update_config,
        k8shelper,
        step_context,
    ):
        ssnap().config.get.return_value = "k8s"
        observabilityfeature.deployment.proxy_settings.return_value = {}
        jhelper.get_application_names.return_value = ["app1", "app2", "app3"]
        read_config_obs.side_effect = ConfigItemNotFoundException("not found")
        observabilityfeature.name = "observability.embedded"
        step = observability_feature.DeployObservabilityStackStep(
            deployment, observabilityfeature, tfhelper, jhelper
        )
        result = step.run(step_context)

        tfhelper.update_tfvars_and_apply_tf.assert_called_once()
        jhelper.wait_until_active.assert_called_once()
        assert result.result_type == ResultType.COMPLETED

    def test_run_tf_apply_failed(
        self,
        deployment,
        tfhelper,
        jhelper,
        observabilityfeature,
        ssnap,
        read_config_obs,
        update_config,
        k8shelper,
        step_context,
    ):
        ssnap().config.get.return_value = "k8s"
        observabilityfeature.deployment.proxy_settings.return_value = {}
        read_config_obs.side_effect = ConfigItemNotFoundException("not found")
        observabilityfeature.name = "observability.embedded"
        tfhelper.update_tfvars_and_apply_tf.side_effect = TerraformException(
            "apply failed..."
        )

        step = observability_feature.DeployObservabilityStackStep(
            deployment, observabilityfeature, tfhelper, jhelper
        )
        result = step.run(step_context)

        tfhelper.update_tfvars_and_apply_tf.assert_called_once()
        jhelper.wait_until_active.assert_not_called()
        assert result.result_type == ResultType.FAILED
        assert result.message == "apply failed..."

    def test_run_waiting_timed_out(
        self,
        deployment,
        tfhelper,
        jhelper,
        observabilityfeature,
        ssnap,
        read_config_obs,
        update_config,
        k8shelper,
        step_context,
    ):
        ssnap().config.get.return_value = "k8s"
        observabilityfeature.deployment.proxy_settings.return_value = {}
        jhelper.get_application_names.return_value = ["app1", "app2", "app3"]
        jhelper.wait_until_active.side_effect = TimeoutError("timed out")
        read_config_obs.side_effect = ConfigItemNotFoundException("not found")
        observabilityfeature.name = "observability.embedded"

        step = observability_feature.DeployObservabilityStackStep(
            deployment, observabilityfeature, tfhelper, jhelper
        )
        result = step.run(step_context)

        tfhelper.update_tfvars_and_apply_tf.assert_called_once()
        jhelper.wait_until_active.assert_called_once()
        assert result.result_type == ResultType.FAILED
        assert result.message == "timed out"

    def test_is_skip_no_modification(
        self, deployment, tfhelper, jhelper, observabilityfeature, ssnap, step_context
    ):
        ssnap().config.get.return_value = "k8s"
        with patch(
            "sunbeam.features.observability.feature"
            ".check_storage_modifications_in_manifest",
            return_value=[],
        ):
            step = observability_feature.DeployObservabilityStackStep(
                deployment, observabilityfeature, tfhelper, jhelper
            )
            result = step.is_skip(step_context)
        assert result.result_type == ResultType.COMPLETED

    def test_is_skip_modification_detected(
        self, deployment, tfhelper, jhelper, observabilityfeature, ssnap, step_context
    ):
        ssnap().config.get.return_value = "k8s"
        with patch(
            "sunbeam.features.observability.feature"
            ".check_storage_modifications_in_manifest",
            return_value=["prometheus-storage"],
        ):
            step = observability_feature.DeployObservabilityStackStep(
                deployment, observabilityfeature, tfhelper, jhelper
            )
            result = step.is_skip(step_context)
        assert result.result_type == ResultType.FAILED
        assert "immutable" in result.message


class TestUpdateObservabilityModelConfigStep:
    """Test the UpdateObservabilityModelConfigStep."""

    def test_is_skip_no_modification(
        self, deployment, tfhelper, observabilityfeature, ssnap, step_context
    ):
        ssnap().config.get.return_value = "k8s"
        with patch(
            "sunbeam.features.observability.feature"
            ".check_storage_modifications_in_manifest",
            return_value=[],
        ):
            step = observability_feature.UpdateObservabilityModelConfigStep(
                deployment, observabilityfeature, tfhelper
            )
            result = step.is_skip(step_context)
        assert result.result_type == ResultType.COMPLETED

    def test_is_skip_modification_detected(
        self, deployment, tfhelper, observabilityfeature, ssnap, step_context
    ):
        ssnap().config.get.return_value = "k8s"
        with patch(
            "sunbeam.features.observability.feature"
            ".check_storage_modifications_in_manifest",
            return_value=["prometheus-storage"],
        ):
            step = observability_feature.UpdateObservabilityModelConfigStep(
                deployment, observabilityfeature, tfhelper
            )
            result = step.is_skip(step_context)
        assert result.result_type == ResultType.FAILED
        assert "immutable" in result.message


class TestRemoveObservabilityStackStep:
    def test_run(
        self, deployment, tfhelper, jhelper, observabilityfeature, ssnap, step_context
    ):
        ssnap().config.get.return_value = "k8s"
        step = observability_feature.RemoveObservabilityStackStep(
            deployment, observabilityfeature, tfhelper, jhelper
        )
        result = step.run(step_context)

        tfhelper.update_tfvars.assert_called_once_with(
            deployment.get_client(),
            observabilityfeature.manifest,
            tfvar_config=observability_feature.COS_CONFIG_KEY,
            override_tfvars={"model": step.model, "cloud": step.cloud},
            persist=False,
        )
        tfhelper.destroy.assert_called_once()
        jhelper.wait_model_gone.assert_called_once()
        assert result.result_type == ResultType.COMPLETED

    def test_run_tf_destroy_failed(
        self,
        deployment,
        tfhelper,
        jhelper,
        observabilityfeature,
        ssnap,
        step_context,
    ):
        ssnap().config.get.return_value = "k8s"
        tfhelper.destroy.side_effect = TerraformException("destroy failed...")

        step = observability_feature.RemoveObservabilityStackStep(
            deployment, observabilityfeature, tfhelper, jhelper
        )
        result = step.run(step_context)

        tfhelper.destroy.assert_called_once()
        jhelper.wait_model_gone.assert_not_called()
        assert result.result_type == ResultType.FAILED
        assert result.message == "destroy failed..."

    def test_run_waiting_timed_out(
        self,
        deployment,
        tfhelper,
        jhelper,
        observabilityfeature,
        ssnap,
        step_context,
    ):
        ssnap().config.get.return_value = "k8s"
        jhelper.wait_model_gone.side_effect = TimeoutError("timed out")

        step = observability_feature.RemoveObservabilityStackStep(
            deployment, observabilityfeature, tfhelper, jhelper
        )
        result = step.run(step_context)

        assert result.result_type == ResultType.FAILED
        assert result.message == "timed out"


class TestAttachHardwareObserverResourceStep:
    def test_run(self, deployment, jhelper, step_context):
        """Happy path: attach_resource called with correct args."""
        step = observability_feature.AttachHardwareObserverResourceStep(
            deployment, jhelper, "firmware", "/tmp/firmware.bin"
        )
        result = step.run(step_context)

        jhelper.attach_resource.assert_called_once_with(
            observability_feature.HARDWARE_OBSERVER_APP,
            deployment.openstack_machines_model,
            "firmware",
            "/tmp/firmware.bin",
        )
        assert result.result_type == ResultType.COMPLETED

    def test_run_attach_failed(self, deployment, jhelper, step_context):
        """Exception from attach_resource returns FAILED."""
        jhelper.attach_resource.side_effect = Exception("attach failed")

        step = observability_feature.AttachHardwareObserverResourceStep(
            deployment, jhelper, "firmware", "/tmp/firmware.bin"
        )
        result = step.run(step_context)

        jhelper.attach_resource.assert_called_once()
        assert result.result_type == ResultType.FAILED
        assert result.message == "attach failed"


class TestListHardwareObserverResourcesStep:
    def test_run(self, deployment, jhelper, step_context):
        """Happy path: returns JSON-encoded list of resource dicts sorted by name."""
        resources = [
            {"name": "firmware", "type": "file", "description": "Firmware binary"},
            {"name": "storcli-amd64", "type": "file", "description": "StorCLI tool"},
        ]
        jhelper.get_application_resources.return_value = resources

        step = observability_feature.ListHardwareObserverResourcesStep(
            deployment, jhelper
        )
        result = step.run(step_context)

        jhelper.get_application_resources.assert_called_once_with(
            observability_feature.HARDWARE_OBSERVER_APP,
            deployment.openstack_machines_model,
        )
        assert result.result_type == ResultType.COMPLETED
        assert json.loads(result.message) == resources

    def test_run_failed(self, deployment, jhelper, step_context):
        """Exception from get_application_resources returns FAILED."""
        jhelper.get_application_resources.side_effect = Exception("list failed")

        step = observability_feature.ListHardwareObserverResourcesStep(
            deployment, jhelper
        )
        result = step.run(step_context)

        assert result.result_type == ResultType.FAILED
        assert result.message == "list failed"


class TestAttachResourceCommand:
    """Tests for the attach_resource CLI command (resource name validation)."""

    def _resources_json(self, names):
        return json.dumps(
            [{"name": n, "type": "file", "description": ""} for n in names]
        )

    def _make_feature(self):
        return observability_feature.EmbeddedObservabilityFeature.__new__(
            observability_feature.EmbeddedObservabilityFeature
        )

    def _call_attach(self, feature, deployment, resource_name, resource_path):
        """Invoke attach_resource callback with an active Click context."""
        cmd = observability_feature.ObservabilityFeature.attach_resource
        with click.Context(cmd, obj=deployment):
            return feature.attach_resource.callback(
                feature, resource_name, resource_path
            )

    def test_invalid_resource_name_raises(
        self, deployment, run_plan_obs, juju_helper_obs
    ):
        """attach_resource raises ClickException when name is not in the list."""
        with patch(
            "sunbeam.features.observability.feature.get_step_message",
            return_value=self._resources_json(["firmware", "storcli-amd64"]),
        ):
            with pytest.raises(click.ClickException) as exc_info:
                self._call_attach(
                    self._make_feature(), deployment, "bad-resource", "/tmp/file.bin"
                )

        msg = exc_info.value.format_message()
        assert "bad-resource" in msg
        assert "hardware-monitoring-utility list" in msg

    def test_valid_resource_name_proceeds(
        self, deployment, run_plan_obs, juju_helper_obs
    ):
        """attach_resource proceeds to attach when name is valid."""
        with patch(
            "sunbeam.features.observability.feature.get_step_message",
            return_value=self._resources_json(["firmware"]),
        ):
            self._call_attach(
                self._make_feature(), deployment, "firmware", "/tmp/file.bin"
            )

        # Two run_plan calls: one for list, one for attach
        assert run_plan_obs.call_count == 2


class TestDeployObservabilityAgentStep:
    def test_run(
        self, deployment, tfhelper, jhelper, observabilityfeature, step_context
    ):
        step = observability_feature.DeployObservabilityAgentStep(
            deployment, Mock(), observabilityfeature, tfhelper, jhelper
        )
        result = step.run(step_context)

        tfhelper.update_tfvars_and_apply_tf.assert_called_once()
        jhelper.wait_application_ready.assert_called_once()
        assert result.result_type == ResultType.COMPLETED

    @pytest.mark.parametrize("channel", ["24.04", "26.04"])
    def test_run_uses_machine_principal_base(
        self, deployment, tfhelper, jhelper, observabilityfeature, step_context, channel
    ):
        jhelper.get_model_status.return_value.apps = {
            "sunbeam-machine": Mock(base=FormattedBase(name="ubuntu", channel=channel))
        }
        step = observability_feature.DeployObservabilityAgentStep(
            deployment, Mock(), observabilityfeature, tfhelper, jhelper
        )

        assert step.run(step_context).result_type == ResultType.COMPLETED
        overrides = tfhelper.update_tfvars_and_apply_tf.call_args.kwargs[
            "override_tfvars"
        ]
        assert overrides["opentelemetry-collector-base"] == f"ubuntu@{channel}"

    @pytest.mark.parametrize("principal_exists", [False, True])
    def test_run_fails_without_machine_principal_base(
        self,
        deployment,
        tfhelper,
        jhelper,
        observabilityfeature,
        step_context,
        principal_exists,
    ):
        deployment.openstack_machines_model = "openstack-machines"
        jhelper.get_model_status.return_value.apps = (
            {"sunbeam-machine": Mock(base=None)} if principal_exists else {}
        )
        step = observability_feature.DeployObservabilityAgentStep(
            deployment, Mock(), observabilityfeature, tfhelper, jhelper
        )

        result = step.run(step_context)

        assert result.result_type == ResultType.FAILED
        assert "'sunbeam-machine' in model 'openstack-machines'" in result.message
        tfhelper.update_tfvars_and_apply_tf.assert_not_called()
        jhelper.wait_application_ready.assert_not_called()

    def test_run_connects_both_microovn_architectures_and_supported_agents(
        self, deployment, tfhelper, jhelper, observabilityfeature, step_context
    ):
        jhelper.get_model_status.return_value.apps = {
            "sunbeam-machine": Mock(
                base=FormattedBase(name="ubuntu", channel="24.04"),
                subordinate_to=[],
                units={"sunbeam-machine/0": Mock()},
            ),
            "microovn": Mock(subordinate_to=[], units={}),
            "microovn-arm64": Mock(
                subordinate_to=[], units={"microovn-arm64/0": Mock()}
            ),
            "openstack-network-agents": Mock(
                charm_name="openstack-network-agents", subordinate_to=[]
            ),
            "openstack-network-agents-arm64": Mock(
                charm_name="openstack-network-agents", subordinate_to=[]
            ),
            "legacy-agents": Mock(charm_name="openstack-network-agents"),
            "openstack-hypervisor": Mock(subordinate_to=["sunbeam-machine"]),
        }
        jhelper.get_application_endpoints.return_value = {
            "openstack-network-agents": {"cos-agent", "juju-info"},
            "openstack-network-agents-arm64": {"cos-agent", "juju-info"},
            "legacy-agents": {"juju-info"},
        }
        step = observability_feature.DeployObservabilityAgentStep(
            deployment, Mock(), observabilityfeature, tfhelper, jhelper
        )

        assert step.run(step_context).result_type == ResultType.COMPLETED
        override = tfhelper.update_tfvars_and_apply_tf.call_args.kwargs[
            "override_tfvars"
        ]
        assert override["observability-agent-integration-apps"] == [
            "openstack-hypervisor",
            "microceph",
            "k8s",
            "microovn",
            "microovn-arm64",
            "openstack-network-agents",
            "openstack-network-agents-arm64",
        ]
        assert step.principal_units == {
            "sunbeam-machine": 1,
            "microovn": 0,
            "microovn-arm64": 1,
        }

    def test_run_excludes_microovn_when_absent(
        self, deployment, tfhelper, jhelper, observabilityfeature, step_context
    ):
        """Microovn is not added when it does not exist in the model."""
        jhelper.get_model_status.return_value = Mock(
            apps={
                "sunbeam-machine": Mock(
                    base=FormattedBase(name="ubuntu", channel="24.04")
                ),
                "openstack-hypervisor": Mock(),
            }
        )

        step = observability_feature.DeployObservabilityAgentStep(
            deployment, Mock(), observabilityfeature, tfhelper, jhelper
        )
        step.run(step_context)

        call_kwargs = tfhelper.update_tfvars_and_apply_tf.call_args.kwargs
        integration_apps = call_kwargs["override_tfvars"][
            "observability-agent-integration-apps"
        ]
        assert "microovn" not in integration_apps

    def test_run_connects_chrony_client(
        self, deployment, tfhelper, jhelper, observabilityfeature, step_context
    ):
        """chrony-client shares sunbeam-machine with the collector."""
        jhelper.get_model_status.return_value = Mock(
            apps={
                "sunbeam-machine": Mock(
                    base=FormattedBase(name="ubuntu", channel="24.04")
                ),
                "openstack-hypervisor": Mock(),
                "chrony-client": Mock(),
            }
        )
        step = observability_feature.DeployObservabilityAgentStep(
            deployment, Mock(), observabilityfeature, tfhelper, jhelper
        )

        assert step.run(step_context).result_type == ResultType.COMPLETED
        override = tfhelper.update_tfvars_and_apply_tf.call_args.kwargs[
            "override_tfvars"
        ]
        assert "chrony-client" in override["observability-agent-integration-apps"]

    def test_run_tf_apply_failed(
        self,
        deployment,
        tfhelper,
        jhelper,
        observabilityfeature,
        step_context,
    ):
        tfhelper.update_tfvars_and_apply_tf.side_effect = TerraformException(
            "apply failed..."
        )

        step = observability_feature.DeployObservabilityAgentStep(
            deployment, Mock(), observabilityfeature, tfhelper, jhelper
        )
        result = step.run(step_context)

        tfhelper.update_tfvars_and_apply_tf.assert_called_once()
        jhelper.wait_application_ready.assert_not_called()
        assert result.result_type == ResultType.FAILED
        assert result.message == "apply failed..."

    def test_run_waiting_timed_out(
        self,
        deployment,
        tfhelper,
        jhelper,
        observabilityfeature,
        step_context,
    ):
        jhelper.wait_application_ready.side_effect = TimeoutError("timed out")

        step = observability_feature.DeployObservabilityAgentStep(
            deployment, Mock(), observabilityfeature, tfhelper, jhelper
        )
        result = step.run(step_context)

        tfhelper.update_tfvars_and_apply_tf.assert_called_once()
        jhelper.wait_application_ready.assert_called_once()
        assert result.result_type == ResultType.FAILED
        assert result.message == "timed out"


def test_refresh_collector_integrates_network_agents_deployed_later(
    deployment, jhelper, read_config_obs
):
    related = ["openstack-hypervisor", "microceph", "k8s", "microovn"]
    read_config_obs.return_value = {"observability-agent-integration-apps": related}
    collector = Mock(
        relations={"cos-agent": [AppStatusRelation(related_app=app) for app in related]}
    )
    jhelper.get_model_status.return_value.apps = {
        "opentelemetry-collector": collector,
        "microovn": Mock(),
        "openstack-network-agents": Mock(charm_name="openstack-network-agents"),
    }
    jhelper.get_application_endpoints.return_value = {
        "openstack-network-agents": {"cos-agent"}
    }

    observability_feature.refresh_machine_collector_integrations(deployment, jhelper)

    tfhelper = deployment.get_tfhelper.return_value
    tfhelper.init.assert_called_once()
    tfhelper.update_tfvars_and_apply_tf.assert_called_once_with(
        deployment.get_client(),
        deployment.get_manifest(),
        tfvar_config=observability_feature.OBSERVABILITY_AGENT_CONFIG_KEY,
        override_tfvars={
            "observability-agent-integration-apps": [
                *related,
                "openstack-network-agents",
            ]
        },
        tf_apply_extra_args=[
            "-target=juju_integration.observability-agent-integrations"
        ],
    )


class TestRemoveObservabilityAgentStep:
    def test_run(
        self,
        deployment,
        tfhelper,
        jhelper,
        observabilityfeature,
        update_config,
        step_context,
    ):
        step = observability_feature.RemoveObservabilityAgentStep(
            deployment, observabilityfeature, tfhelper, jhelper
        )
        result = step.run(step_context)

        tfhelper.destroy.assert_called_once()
        jhelper.wait_application_gone.assert_called_once()
        assert result.result_type == ResultType.COMPLETED

    def test_run_tf_destroy_failed(
        self,
        deployment,
        tfhelper,
        jhelper,
        observabilityfeature,
        step_context,
    ):
        tfhelper.destroy.side_effect = TerraformException("destroy failed...")

        step = observability_feature.RemoveObservabilityAgentStep(
            deployment, observabilityfeature, tfhelper, jhelper
        )
        result = step.run(step_context)

        tfhelper.destroy.assert_called_once()
        jhelper.wait_application_gone.assert_not_called()
        assert result.result_type == ResultType.FAILED
        assert result.message == "destroy failed..."

    def test_run_waiting_timed_out(
        self,
        deployment,
        tfhelper,
        jhelper,
        observabilityfeature,
        step_context,
    ):
        jhelper.wait_application_gone.side_effect = TimeoutError("timed out")

        step = observability_feature.RemoveObservabilityAgentStep(
            deployment, observabilityfeature, tfhelper, jhelper
        )
        result = step.run(step_context)

        tfhelper.destroy.assert_called_once()
        jhelper.wait_application_gone.assert_called_once()
        assert result.result_type == ResultType.FAILED
        assert result.message == "timed out"


class TestDeployObservabilityAgentInfraStep:
    def test_run(
        self, deployment, tfhelper, jhelper, observabilityfeature, step_context
    ):
        deployment.infra_model = "openstack-infra"
        step = observability_feature.DeployObservabilityAgentInfraStep(
            deployment, observabilityfeature, tfhelper, jhelper
        )
        result = step.run(step_context)

        tfhelper.update_tfvars_and_apply_tf.assert_called_once()
        jhelper.wait_application_ready.assert_called_once()
        assert result.result_type == ResultType.COMPLETED

    def test_run_uses_sunbeam_clusterd_for_juju_info(
        self, deployment, tfhelper, jhelper, observabilityfeature, step_context
    ):
        """sunbeam-clusterd is the juju-info principal, cos-agent list is empty.

        Also asserts that tls_insecure_skip_verify is NOT set for the infra model.
        """
        deployment.infra_model = "openstack-infra"
        jhelper.get_model_status.return_value.apps = {
            "sunbeam-clusterd": Mock(
                base=FormattedBase(name="ubuntu", channel="26.04"),
                units={"sunbeam-clusterd/0": Mock(), "sunbeam-clusterd/1": Mock()},
            )
        }
        step = observability_feature.DeployObservabilityAgentInfraStep(
            deployment, observabilityfeature, tfhelper, jhelper
        )
        step.run(step_context)

        call_kwargs = tfhelper.update_tfvars_and_apply_tf.call_args.kwargs
        override_tfvars = call_kwargs["override_tfvars"]
        assert override_tfvars["opentelemetry-collector-base"] == "ubuntu@26.04"
        assert override_tfvars["observability-agent-integration-apps"] == []
        assert override_tfvars["observability-agent-integration-apps-juju-info"] == [
            observability_feature.SUNBEAM_CLUSTERD_APP
        ]
        assert "opentelemetry-collector-config" not in override_tfvars
        assert step.principal_units == 2

    @pytest.mark.parametrize("principal_exists", [False, True])
    def test_run_fails_without_infra_principal_base(
        self,
        deployment,
        tfhelper,
        jhelper,
        observabilityfeature,
        step_context,
        principal_exists,
    ):
        deployment.infra_model = "openstack-infra"
        jhelper.get_model_status.return_value.apps = (
            {"sunbeam-clusterd": Mock(base=None)} if principal_exists else {}
        )
        step = observability_feature.DeployObservabilityAgentInfraStep(
            deployment, observabilityfeature, tfhelper, jhelper
        )

        result = step.run(step_context)

        assert result.result_type == ResultType.FAILED
        assert "'sunbeam-clusterd' in model 'openstack-infra'" in result.message
        tfhelper.update_tfvars_and_apply_tf.assert_not_called()
        jhelper.wait_application_ready.assert_not_called()

    def test_run_connects_infra_chrony_client(
        self, deployment, tfhelper, jhelper, observabilityfeature, step_context
    ):
        """chrony-client on infra hosts is related over cos-agent when present."""
        deployment.infra_model = "openstack-infra"
        jhelper.get_model_status.return_value.apps = {
            "sunbeam-clusterd": Mock(
                base=FormattedBase(name="ubuntu", channel="26.04")
            ),
            "chrony-client": Mock(),
        }
        step = observability_feature.DeployObservabilityAgentInfraStep(
            deployment, observabilityfeature, tfhelper, jhelper
        )
        step.run(step_context)

        override_tfvars = tfhelper.update_tfvars_and_apply_tf.call_args.kwargs[
            "override_tfvars"
        ]
        assert override_tfvars["observability-agent-integration-apps"] == [
            "chrony-client"
        ]

    def test_run_tf_apply_failed(
        self,
        deployment,
        tfhelper,
        jhelper,
        observabilityfeature,
        step_context,
    ):
        deployment.infra_model = "openstack-infra"
        tfhelper.update_tfvars_and_apply_tf.side_effect = TerraformException(
            "apply failed..."
        )

        step = observability_feature.DeployObservabilityAgentInfraStep(
            deployment, observabilityfeature, tfhelper, jhelper
        )
        result = step.run(step_context)

        tfhelper.update_tfvars_and_apply_tf.assert_called_once()
        jhelper.wait_application_ready.assert_not_called()
        assert result.result_type == ResultType.FAILED
        assert result.message == "apply failed..."

    def test_run_waiting_timed_out(
        self,
        deployment,
        tfhelper,
        jhelper,
        observabilityfeature,
        step_context,
    ):
        deployment.infra_model = "openstack-infra"
        jhelper.wait_application_ready.side_effect = TimeoutError("timed out")

        step = observability_feature.DeployObservabilityAgentInfraStep(
            deployment, observabilityfeature, tfhelper, jhelper
        )
        result = step.run(step_context)

        tfhelper.update_tfvars_and_apply_tf.assert_called_once()
        jhelper.wait_application_ready.assert_called_once()
        assert result.result_type == ResultType.FAILED
        assert result.message == "timed out"


class TestRemoveObservabilityAgentInfraStep:
    def test_run(
        self,
        deployment,
        tfhelper,
        jhelper,
        observabilityfeature,
        update_config,
        step_context,
    ):
        deployment.infra_model = "openstack-infra"
        step = observability_feature.RemoveObservabilityAgentInfraStep(
            deployment, observabilityfeature, tfhelper, jhelper
        )
        result = step.run(step_context)

        tfhelper.destroy.assert_called_once()
        jhelper.wait_application_gone.assert_called_once()
        assert result.result_type == ResultType.COMPLETED

    def test_run_tf_destroy_failed(
        self,
        deployment,
        tfhelper,
        jhelper,
        observabilityfeature,
        step_context,
    ):
        deployment.infra_model = "openstack-infra"
        tfhelper.destroy.side_effect = TerraformException("destroy failed...")

        step = observability_feature.RemoveObservabilityAgentInfraStep(
            deployment, observabilityfeature, tfhelper, jhelper
        )
        result = step.run(step_context)

        tfhelper.destroy.assert_called_once()
        jhelper.wait_application_gone.assert_not_called()
        assert result.result_type == ResultType.FAILED
        assert result.message == "destroy failed..."

    def test_run_waiting_timed_out(
        self,
        deployment,
        tfhelper,
        jhelper,
        observabilityfeature,
        step_context,
    ):
        deployment.infra_model = "openstack-infra"
        jhelper.wait_application_gone.side_effect = TimeoutError("timed out")

        step = observability_feature.RemoveObservabilityAgentInfraStep(
            deployment, observabilityfeature, tfhelper, jhelper
        )
        result = step.run(step_context)

        tfhelper.destroy.assert_called_once()
        jhelper.wait_application_gone.assert_called_once()
        assert result.result_type == ResultType.FAILED
        assert result.message == "timed out"


@pytest.fixture()
def remote_cos_model_names(jhelper):
    jhelper.get_model_name_with_owner.side_effect = lambda model: f"admin/{model}"


@pytest.mark.usefixtures("remote_cos_model_names")
class TestIntegrateRemoteCosOffersStep:
    @pytest.mark.parametrize("maas", [False, True])
    @pytest.mark.parametrize("loki_offer", ["", "remotecos:admin/loki"])
    def test_run_integrates_all_collectors(
        self,
        deployment,
        jhelper,
        observabilityfeature,
        run,
        step_context,
        maas,
        loki_offer,
    ):
        observabilityfeature.grafana_offer_url = "remotecos:admin/grafana"
        observabilityfeature.prometheus_offer_url = "remotecos:admin/prometheus"
        observabilityfeature.loki_offer_url = loki_offer
        deployment.openstack_machines_model = "openstack-machines"
        deployment.infra_model = "openstack-infra"
        targets = [
            ("openstack", "opentelemetry-collector"),
            ("openstack", "opentelemetry-collector-infra"),
            ("openstack-machines", "opentelemetry-collector"),
        ]
        if maas:
            targets.append(("openstack-infra", "opentelemetry-collector"))
        offers = [
            ("grafana-dashboards-provider", "remotecos:admin/grafana"),
            ("send-remote-write", "remotecos:admin/prometheus"),
        ]
        if loki_offer:
            offers.append(("send-loki-logs", loki_offer))

        with (
            patch(
                "sunbeam.features.observability.feature.is_maas_deployment",
                return_value=maas,
            ),
            patch.object(
                observability_feature.IntegrateRemoteCosOffersStep,
                "_get_juju_binary",
                return_value="juju",
            ),
        ):
            step = observability_feature.IntegrateRemoteCosOffersStep(
                deployment, observabilityfeature, jhelper
            )
            result = step.run(step_context)

        assert [call.args[0] for call in run.call_args_list] == [
            ["juju", "integrate", "-m", f"admin/{model}", f"{app}:{endpoint}", offer]
            for model, app in targets
            for endpoint, offer in offers
        ]
        assert jhelper.wait_application_ready.call_args_list == [
            mock_call(
                app, model, timeout=observability_feature.OBSERVABILITY_DEPLOY_TIMEOUT
            )
            for model, app in targets
        ]
        assert result.result_type == ResultType.COMPLETED

    def test_run(
        self, deployment, jhelper, observabilityfeature, snap, run, step_context
    ):
        observabilityfeature.grafana_offer_url = "remotecos:admin/grafana"
        observabilityfeature.prometheus_offer_url = "remotecos:admin/prometheus"
        observabilityfeature.loki_offer_url = "remotecos:admin/loki"
        deployment.openstack_machines_model = "test-model"
        step = observability_feature.IntegrateRemoteCosOffersStep(
            deployment, observabilityfeature, jhelper
        )

        result = step.run(step_context)
        jhelper.wait_application_ready.assert_called()
        assert result.result_type == ResultType.COMPLETED

    @pytest.mark.parametrize("ready_checks", [1, 2])
    def test_run_waiting_timedout(
        self,
        deployment,
        jhelper,
        observabilityfeature,
        snap,
        run,
        step_context,
        ready_checks,
    ):
        jhelper.wait_application_ready.side_effect = [None] * (ready_checks - 1) + [
            TimeoutError("timed out")
        ]

        observabilityfeature.grafana_offer_url = "remotecos:admin/grafana"
        observabilityfeature.prometheus_offer_url = "remotecos:admin/prometheus"
        observabilityfeature.loki_offer_url = "remotecos:admin/loki"
        deployment.openstack_machines_model = "test-model"
        step = observability_feature.IntegrateRemoteCosOffersStep(
            deployment, observabilityfeature, jhelper
        )

        result = step.run(step_context)
        assert jhelper.wait_application_ready.call_count == ready_checks
        assert result.result_type == ResultType.FAILED
        assert result.message == "timed out"

    def test_run_maas_includes_infra_model(
        self,
        deployment,
        jhelper,
        observabilityfeature,
        snap,
        run,
        step_context,
    ):
        """For MAAS deployments, infra_model is included in the integration loop."""
        observabilityfeature.grafana_offer_url = "remotecos:admin/grafana"
        observabilityfeature.prometheus_offer_url = "remotecos:admin/prometheus"
        observabilityfeature.loki_offer_url = "remotecos:admin/loki"
        deployment.openstack_machines_model = "openstack-machines"
        deployment.infra_model = "openstack-infra"

        with patch(
            "sunbeam.features.observability.feature.is_maas_deployment",
            return_value=True,
        ):
            step = observability_feature.IntegrateRemoteCosOffersStep(
                deployment, observabilityfeature, jhelper
            )
            result = step.run(step_context)

        # Both openstack collectors and the machines and infra collectors.
        assert jhelper.wait_application_ready.call_count == 4
        assert result.result_type == ResultType.COMPLETED

    def test_run_non_maas_excludes_infra_model(
        self,
        deployment,
        jhelper,
        observabilityfeature,
        snap,
        run,
        step_context,
    ):
        """For non-MAAS deployments, only openstack and machines models are used."""
        observabilityfeature.grafana_offer_url = "remotecos:admin/grafana"
        observabilityfeature.prometheus_offer_url = "remotecos:admin/prometheus"
        observabilityfeature.loki_offer_url = "remotecos:admin/loki"
        deployment.openstack_machines_model = "openstack-machines"

        with patch(
            "sunbeam.features.observability.feature.is_maas_deployment",
            return_value=False,
        ):
            step = observability_feature.IntegrateRemoteCosOffersStep(
                deployment, observabilityfeature, jhelper
            )
            result = step.run(step_context)

        # Both openstack collectors and the machines collector.
        assert jhelper.wait_application_ready.call_count == 3
        assert result.result_type == ResultType.COMPLETED


@pytest.mark.usefixtures("remote_cos_model_names")
class TestRemoveRemoteCosOffersStep:
    @pytest.mark.parametrize("maas", [False, True])
    @pytest.mark.parametrize("loki_relation", [False, True])
    def test_run_removes_relations_from_all_collectors(
        self,
        deployment,
        jhelper,
        observabilityfeature,
        step_context,
        run,
        maas,
        loki_relation,
    ):
        deployment.openstack_machines_model = "openstack-machines"
        deployment.infra_model = "openstack-infra"
        models = {
            "openstack": ["opentelemetry-collector", "opentelemetry-collector-infra"],
            "openstack-machines": ["opentelemetry-collector"],
        }
        if maas:
            models["openstack-infra"] = ["opentelemetry-collector"]
        relations = {
            "grafana-dashboards-provider": [AppStatusRelation(related_app="grafana")],
            "send-remote-write": [
                AppStatusRelation(related_app="prometheus"),
                AppStatusRelation(related_app="prometheus-secondary"),
            ],
        }
        if loki_relation:
            relations["send-loki-logs"] = [AppStatusRelation(related_app="loki")]
        jhelper.get_model_status.side_effect = [
            Mock(
                apps={
                    app: AppStatus(
                        charm="opentelemetry-collector",
                        charm_origin="charmhub",
                        charm_name="opentelemetry-collector",
                        charm_rev=1,
                        exposed=False,
                        relations={
                            **relations,
                            "unrelated": [AppStatusRelation(related_app="other")],
                        },
                    )
                    for app in apps
                }
            )
            for apps in models.values()
        ]

        with (
            patch(
                "sunbeam.features.observability.feature.is_maas_deployment",
                return_value=maas,
            ),
            patch.object(
                observability_feature.RemoveRemoteCosOffersStep,
                "_get_juju_binary",
                return_value="juju",
            ),
        ):
            step = observability_feature.RemoveRemoteCosOffersStep(
                deployment, observabilityfeature, jhelper
            )
            result = step.run(step_context)

        assert jhelper.get_model_status.call_args_list == [
            mock_call(model) for model in models
        ]
        assert [call.args[0] for call in run.call_args_list] == [
            [
                "juju",
                "remove-relation",
                "-m",
                f"admin/{model}",
                f"{app}:{endpoint}",
                related.related_app,
            ]
            for model, apps in models.items()
            for app in apps
            for endpoint, related_apps in relations.items()
            for related in related_apps
        ]
        assert jhelper.wait_application_ready.call_args_list == [
            mock_call(
                app,
                model,
                accepted_status=["blocked"],
                timeout=observability_feature.OBSERVABILITY_DEPLOY_TIMEOUT,
            )
            for model, apps in models.items()
            for app in apps
        ]
        assert result.result_type == ResultType.COMPLETED

    def test_run(
        self, deployment, jhelper, observabilityfeature, snap, run, step_context
    ):
        observabilityfeature.deployment.openstack_machines_model = "test-model"
        jhelper.get_model_status.side_effect = [
            Mock(
                apps={
                    "opentelemetry-collector": Mock(
                        relations={
                            "send-loki-logs": [AppStatusRelation(related_app="loki")]
                        }
                    )
                }
            ),
            Mock(
                apps={
                    "openstack-hypervisor": Mock(
                        relations={"identity-service": "keystone:identity_service"}
                    )
                }
            ),
        ]
        step = observability_feature.RemoveRemoteCosOffersStep(
            deployment, observabilityfeature, jhelper
        )

        result = step.run(step_context)
        run.assert_called_once()
        jhelper.wait_application_ready.assert_called()
        assert result.result_type == ResultType.COMPLETED

    def test_run_no_remote_offers(
        self,
        deployment,
        jhelper,
        observabilityfeature,
        snap,
        run,
        step_context,
    ):
        observabilityfeature.deployment.openstack_machines_model = "test-model"
        jhelper.get_model_status.side_effect = [Mock(apps={}), Mock(apps={})]
        step = observability_feature.RemoveRemoteCosOffersStep(
            deployment, observabilityfeature, jhelper
        )

        result = step.run(step_context)
        run.assert_not_called()
        jhelper.wait_application_ready.assert_called()
        assert result.result_type == ResultType.COMPLETED

    @pytest.mark.parametrize("ready_checks", [1, 2])
    def test_run_waiting_timedout(
        self,
        deployment,
        jhelper,
        observabilityfeature,
        snap,
        run,
        step_context,
        ready_checks,
    ):
        observabilityfeature.deployment.openstack_machines_model = "test-model"
        jhelper.get_model_status.side_effect = [
            Mock(
                apps={
                    "opentelemetry-collector": Mock(
                        relations={
                            "send-loki-logs": [AppStatusRelation(related_app="loki")]
                        }
                    )
                }
            ),
            Mock(
                apps={
                    "openstack-hypervisor": Mock(
                        relations={"identity-service": "keystone:identity_service"}
                    )
                }
            ),
        ]
        jhelper.wait_application_ready.side_effect = [None] * (ready_checks - 1) + [
            TimeoutError("timed out")
        ]
        step = observability_feature.RemoveRemoteCosOffersStep(
            deployment, observabilityfeature, jhelper
        )

        result = step.run(step_context)
        run.assert_called_once()
        assert jhelper.wait_application_ready.call_count == ready_checks
        assert result.result_type == ResultType.FAILED
        assert result.message == "timed out"

    def test_run_maas_includes_infra_model(
        self,
        deployment,
        jhelper,
        observabilityfeature,
        snap,
        run,
        step_context,
    ):
        """For MAAS deployments, infra_model is included in the remove loop."""
        deployment.openstack_machines_model = "openstack-machines"
        deployment.infra_model = "openstack-infra"
        # Return empty apps for all 3 models (openstack, machines, infra)
        jhelper.get_model_status.side_effect = [
            Mock(apps={}),
            Mock(apps={}),
            Mock(apps={}),
        ]
        with patch(
            "sunbeam.features.observability.feature.is_maas_deployment",
            return_value=True,
        ):
            step = observability_feature.RemoveRemoteCosOffersStep(
                deployment, observabilityfeature, jhelper
            )
            result = step.run(step_context)

        # Both OpenStack collectors and the machine and MAAS infra collectors.
        assert jhelper.wait_application_ready.call_count == 4
        assert result.result_type == ResultType.COMPLETED

    def test_run_non_maas_excludes_infra_model(
        self,
        deployment,
        jhelper,
        observabilityfeature,
        snap,
        run,
        step_context,
    ):
        """For non-MAAS deployments, only openstack and machines models are used."""
        deployment.openstack_machines_model = "openstack-machines"
        # Return empty apps for 2 models (openstack, machines)
        jhelper.get_model_status.side_effect = [Mock(apps={}), Mock(apps={})]
        with patch(
            "sunbeam.features.observability.feature.is_maas_deployment",
            return_value=False,
        ):
            step = observability_feature.RemoveRemoteCosOffersStep(
                deployment, observabilityfeature, jhelper
            )
            result = step.run(step_context)

        # Both OpenStack collectors and the machine collector.
        assert jhelper.wait_application_ready.call_count == 3
        assert result.result_type == ResultType.COMPLETED


class TestExternalObservabilityEnablePlans:
    """Test enablement plans for ExternalObservabilityFeature."""

    def _run_enable_plans(self, feature, deployment, run_plan_obs, is_maas):
        feature._manifest = Mock()
        feature.grafana_offer_url = "external:owner/cos.dashboards"
        feature.prometheus_offer_url = "external:owner/cos.prometheus"
        feature.loki_offer_url = "external:owner/cos.loki"
        with (
            patch(
                "sunbeam.features.observability.feature.is_maas_deployment",
                return_value=is_maas,
            ),
            patch.object(feature, "_read_provider_config", return_value={}),
            patch("sunbeam.features.observability.feature.update_config"),
        ):
            feature.run_enable_plans(deployment, Mock(), False)

        return [step for call in run_plan_obs.call_args_list for step in call.args[0]]

    def test_maas_infra_agent_step_accepts_blocked(
        self, deployment, run_plan_obs, juju_helper_obs
    ):
        """External COS: infra agent is blocked until offers are integrated.

        With an external COS, integrations are only created by
        IntegrateRemoteCosOffersStep after all agents are deployed, so the
        infra agent deploy step must accept 'blocked' status (LP#2159965).
        """
        feature = observability_feature.ExternalObservabilityFeature()
        steps = self._run_enable_plans(feature, deployment, run_plan_obs, is_maas=True)

        infra_steps = [
            step
            for step in steps
            if isinstance(step, observability_feature.DeployObservabilityAgentInfraStep)
        ]
        assert len(infra_steps) == 1
        assert "blocked" in infra_steps[0].accepted_app_status
        assert "active" in infra_steps[0].accepted_app_status

    def test_maas_integrate_offers_runs_after_infra_agent(
        self, deployment, run_plan_obs, juju_helper_obs
    ):
        """Offers are integrated only after the infra agent is deployed."""
        feature = observability_feature.ExternalObservabilityFeature()
        steps = self._run_enable_plans(feature, deployment, run_plan_obs, is_maas=True)

        step_types = [type(step) for step in steps]
        assert step_types.index(
            observability_feature.IntegrateRemoteCosOffersStep
        ) > step_types.index(observability_feature.DeployObservabilityAgentInfraStep)


class TestObservabilityFeatureTimeouts:
    """Test timeout calculation for ObservabilityFeature."""

    def test_set_application_timeout_on_enable_single_control(self, deployment):
        """Test timeout calculation with 1 control node."""
        deployment.get_client().cluster.list_nodes_by_role.return_value = ["node1"]
        feature = observability_feature.EmbeddedObservabilityFeature()

        timeout = feature.set_application_timeout_on_enable(deployment)

        deployment.get_client().cluster.list_nodes_by_role.assert_called_once_with(
            "control"
        )
        assert timeout == observability_feature.OBSERVABILITY_AGENT_K8S_DEPLOY_TIMEOUT

    def test_set_application_timeout_on_enable_multiple_control(self, deployment):
        """Test timeout calculation with multiple control nodes."""
        deployment.get_client().cluster.list_nodes_by_role.return_value = [
            "node1",
            "node2",
            "node3",
        ]
        feature = observability_feature.EmbeddedObservabilityFeature()

        timeout = feature.set_application_timeout_on_enable(deployment)

        deployment.get_client().cluster.list_nodes_by_role.assert_called_once_with(
            "control"
        )
        assert (
            timeout == observability_feature.OBSERVABILITY_AGENT_K8S_DEPLOY_TIMEOUT * 3
        )


class TestCosStorage:
    """Test COS charm storage helpers."""

    def test_storage_from_manifest(self):
        """Charms with storage in manifest are extracted."""
        manifest = Manifest(
            **{
                "features": {
                    "observability": {
                        "embedded": {
                            "software": {
                                "charms": {
                                    "prometheus-k8s": {"storage": {"database": "8G"}},
                                    "loki-k8s": {
                                        "storage": {
                                            "active-index-directory": "16G",
                                            "loki-chunks": "16G",
                                        }
                                    },
                                }
                            }
                        }
                    }
                }
            }
        )

        result = observability_feature.get_cos_storage_from_manifest(manifest)

        assert result == {
            "prometheus-storage": {"database": "8G"},
            "loki-storage": {"active-index-directory": "16G", "loki-chunks": "16G"},
        }

    def test_storage_from_manifest_empty(self):
        """No charms with storage returns empty dict."""
        manifest = Manifest()
        assert not observability_feature.get_cos_storage_from_manifest(manifest)

    def test_storage_from_manifest_non_dict(self):
        """Non-dict storage values are ignored."""
        manifest = MagicMock()
        charm = MagicMock()
        charm.model_extra = {"storage": "not-a-dict"}
        manifest.find_charm.return_value = charm
        assert not observability_feature.get_cos_storage_from_manifest(manifest)

    def test_storage_dict_empty(self, read_config_obs):
        """Returns empty when DB and manifest have no storage."""
        read_config_obs.side_effect = ConfigItemNotFoundException("not found")
        manifest = Manifest()
        assert not observability_feature.get_cos_storage_dict(Mock(), manifest)

    def test_storage_dict_from_db(self, read_config_obs):
        """DB values are returned."""
        read_config_obs.return_value = {"prometheus-storage": {"database": "8G"}}
        manifest = Manifest()
        result = observability_feature.get_cos_storage_dict(Mock(), manifest)
        assert result == {"prometheus-storage": {"database": "8G"}}

    def test_storage_dict_manifest_overrides_db(self, read_config_obs):
        """Manifest values override DB values."""
        read_config_obs.return_value = {"prometheus-storage": {"database": "4G"}}
        manifest = Manifest(
            **{
                "features": {
                    "observability": {
                        "embedded": {
                            "software": {
                                "charms": {
                                    "prometheus-k8s": {"storage": {"database": "16G"}}
                                }
                            }
                        }
                    }
                }
            }
        )
        result = observability_feature.get_cos_storage_dict(Mock(), manifest)
        assert result["prometheus-storage"] == {"database": "16G"}

    def test_storage_dict_deep_merges(self, read_config_obs):
        """Partial manifest merges with DB, not replaces."""
        read_config_obs.return_value = {
            "loki-storage": {"active-index-directory": "4G", "loki-chunks": "4G"}
        }
        manifest = Manifest(
            **{
                "features": {
                    "observability": {
                        "embedded": {
                            "software": {
                                "charms": {
                                    "loki-k8s": {"storage": {"loki-chunks": "8G"}}
                                }
                            }
                        }
                    }
                }
            }
        )
        result = observability_feature.get_cos_storage_dict(Mock(), manifest)
        assert result["loki-storage"] == {
            "active-index-directory": "4G",
            "loki-chunks": "8G",
        }


class TestObservabilityFeaturePostEnable:
    """Test the post_enable grant access logic."""

    def test_manifest_tfvar_map_supports_collector_base_and_storage(self):
        """OpenStack plan maps the collector charm base and storage to tfvars."""
        feature = observability_feature.EmbeddedObservabilityFeature()

        collector = feature.default_software_overrides().charms[
            "opentelemetry-collector-k8s"
        ]
        collector_map = feature.manifest_attributes_tfvar_map()[feature.tfplan][
            "charms"
        ]["opentelemetry-collector-k8s"]

        assert collector.model_dump(by_alias=True)["base"] == "ubuntu@26.04"
        assert collector_map["base"] == "opentelemetry-collector-base"
        assert collector_map["storage"] == "opentelemetry-collector-storage"
        assert collector_map["storage-map"] == "opentelemetry-collector-storage-map"

    def test_post_enable_grants_access_to_all_nodes(
        self, deployment, update_config, run_plan_obs, juju_helper_obs
    ):
        """All nodes get JujuGrantModelAccessStep called via run_plan."""
        deployment.get_client.return_value.cluster.list_juju_users.return_value = [
            {"username": "node-1", "token": "t"},
            {"username": "node-2", "token": "t"},
            {"username": "node-3", "token": "t"},
        ]
        feature = observability_feature.EmbeddedObservabilityFeature()

        feature.post_enable(deployment, MagicMock(), show_hints=False)

        assert run_plan_obs.call_count == 3
        for i, call in enumerate(run_plan_obs.call_args_list, start=1):
            plan = call[0][0]
            assert len(plan) == 1
            step = plan[0]
            assert isinstance(step, observability_feature.JujuGrantModelAccessStep)
            assert step.username == f"node-{i}"
            assert step.model == observability_feature.OBSERVABILITY_MODEL

    def test_post_enable_handles_grant_failure_gracefully(
        self, deployment, update_config, run_plan_obs, juju_helper_obs
    ):
        """If granting access fails for one node, others are still processed."""
        deployment.get_client.return_value.cluster.list_juju_users.return_value = [
            {"username": "node-1", "token": "t"},
            {"username": "node-2", "token": "t"},
            {"username": "node-3", "token": "t"},
        ]
        run_plan_obs.side_effect = [None, Exception("grant failed"), None]
        feature = observability_feature.EmbeddedObservabilityFeature()

        feature.post_enable(deployment, MagicMock(), show_hints=False)

        assert run_plan_obs.call_count == 3


class TestDeployHardwareObserverStep:
    @pytest.mark.parametrize("charm_base", ["ubuntu@24.04", "ubuntu@26.04"])
    def test_run(
        self,
        deployment,
        tfhelper,
        jhelper,
        observabilityfeature,
        step_context,
        charm_base,
    ):
        """Happy path: terraform applies against sunbeam-machine, wait succeeds."""
        jhelper.get_deployment_charm_base.return_value = charm_base
        step = observability_feature.DeployHardwareObserverStep(
            deployment, Mock(), observabilityfeature, tfhelper, jhelper
        )
        result = step.run(step_context)

        tfhelper.update_tfvars_and_apply_tf.assert_called_once()
        override = tfhelper.update_tfvars_and_apply_tf.call_args.kwargs[
            "override_tfvars"
        ]
        assert override["principal-applications"] == ["sunbeam-machine"]
        assert override["hardware-observer-base"] == charm_base
        jhelper.get_deployment_charm_base.assert_called_once_with(
            deployment.openstack_machines_model, "hardware-observer"
        )
        jhelper.wait_application_ready.assert_called_once()
        assert result.result_type == ResultType.COMPLETED

    def test_run_tf_apply_failed(
        self, deployment, tfhelper, jhelper, observabilityfeature, step_context
    ):
        """Terraform failure returns FAILED without waiting."""
        tfhelper.update_tfvars_and_apply_tf.side_effect = TerraformException(
            "apply failed..."
        )

        step = observability_feature.DeployHardwareObserverStep(
            deployment, Mock(), observabilityfeature, tfhelper, jhelper
        )
        result = step.run(step_context)

        tfhelper.update_tfvars_and_apply_tf.assert_called_once()
        jhelper.wait_application_ready.assert_not_called()
        assert result.result_type == ResultType.FAILED
        assert result.message == "apply failed..."

    def test_run_waiting_timed_out(
        self, deployment, tfhelper, jhelper, observabilityfeature, step_context
    ):
        """Timeout waiting for hardware-observer returns FAILED."""
        jhelper.wait_application_ready.side_effect = TimeoutError("timed out")

        step = observability_feature.DeployHardwareObserverStep(
            deployment, Mock(), observabilityfeature, tfhelper, jhelper
        )
        result = step.run(step_context)

        tfhelper.update_tfvars_and_apply_tf.assert_called_once()
        jhelper.wait_application_ready.assert_called_once()
        assert result.result_type == ResultType.FAILED
        assert result.message == "timed out"

    def test_run_accepted_status_includes_blocked(
        self, deployment, tfhelper, jhelper, observabilityfeature, step_context
    ):
        """Default accepted_app_status allows blocked so the step does not fail."""
        step = observability_feature.DeployHardwareObserverStep(
            deployment, Mock(), observabilityfeature, tfhelper, jhelper
        )
        assert "blocked" in step.accepted_app_status
        assert "active" in step.accepted_app_status


class TestRemoveHardwareObserverStep:
    def test_run(
        self,
        deployment,
        tfhelper,
        jhelper,
        observabilityfeature,
        update_config,
        step_context,
    ):
        """Happy path: destroy succeeds, app gone, config cleared."""
        step = observability_feature.RemoveHardwareObserverStep(
            deployment, observabilityfeature, tfhelper, jhelper
        )
        result = step.run(step_context)

        tfhelper.destroy.assert_called_once()
        jhelper.wait_application_gone.assert_called_once()
        waited_apps = jhelper.wait_application_gone.call_args.args[0]
        assert waited_apps == ["hardware-observer"]
        assert result.result_type == ResultType.COMPLETED

    def test_run_tf_destroy_failed(
        self, deployment, tfhelper, jhelper, observabilityfeature, step_context
    ):
        """Terraform destroy failure returns FAILED without waiting."""
        tfhelper.destroy.side_effect = TerraformException("destroy failed...")

        step = observability_feature.RemoveHardwareObserverStep(
            deployment, observabilityfeature, tfhelper, jhelper
        )
        result = step.run(step_context)

        tfhelper.destroy.assert_called_once()
        jhelper.wait_application_gone.assert_not_called()
        assert result.result_type == ResultType.FAILED
        assert result.message == "destroy failed..."

    def test_run_waiting_timed_out(
        self, deployment, tfhelper, jhelper, observabilityfeature, step_context
    ):
        """Timeout waiting for app to be gone returns FAILED."""
        jhelper.wait_application_gone.side_effect = TimeoutError("timed out")

        step = observability_feature.RemoveHardwareObserverStep(
            deployment, observabilityfeature, tfhelper, jhelper
        )
        result = step.run(step_context)

        tfhelper.destroy.assert_called_once()
        jhelper.wait_application_gone.assert_called_once()
        assert result.result_type == ResultType.FAILED
        assert result.message == "timed out"


class TestTerraformChannelDefaults:
    """Terraform plan channel defaults should stay in sync with feature.py constants."""

    def _tfvar_dir(self) -> Path:
        return Path(observability_feature.__file__).parent / "etc"

    def _channel_default(self, tf_file: Path, variable: str) -> str:
        text = tf_file.read_text()
        pattern = (
            r'variable\s+"' + re.escape(variable) + r'"\s*\{'
            r'[^}]*?default\s*=\s*"([^"]+)"'
        )
        match = re.search(pattern, text, re.DOTALL)
        assert match, f"no default found for {variable} in {tf_file.name}"
        return match.group(1)

    @pytest.mark.parametrize(
        ("variable", "channel"),
        [
            ("alertmanager-channel", observability_feature.ALERTMANAGER_CHANNEL),
            ("catalogue-channel", observability_feature.CATALOGUE_CHANNEL),
            ("grafana-channel", observability_feature.GRAFANA_CHANNEL),
            ("loki-channel", observability_feature.LOKI_CHANNEL),
            ("prometheus-channel", observability_feature.PROMETHEUS_CHANNEL),
        ],
    )
    def test_cos_channel_default_matches_charm_channel(self, variable, channel):
        tf_file = self._tfvar_dir() / "deploy-cos" / "variables.tf"
        assert self._channel_default(tf_file, variable) == channel

    def test_traefik_channel_default_matches_traefik_channel(self):
        tf_file = self._tfvar_dir() / "deploy-cos" / "variables.tf"
        assert (
            self._channel_default(tf_file, "traefik-channel")
            == observability_feature.TRAEFIK_CHANNEL
        )

    def test_collector_channel_default_matches_collector_channel(self):
        tf_file = self._tfvar_dir() / "deploy-grafana-agent" / "variables.tf"
        assert (
            self._channel_default(tf_file, "opentelemetry-collector-channel")
            == observability_feature.OPENTELEMETRY_COLLECTOR_CHANNEL
        )

    def test_hardware_observer_channel_default_matches_hardware_observer_channel(self):
        tf_file = self._tfvar_dir() / "deploy-hardware-observer" / "variables.tf"
        assert (
            self._channel_default(tf_file, "hardware-observer-channel")
            == observability_feature.HARDWARE_OBSERVER_CHANNEL
        )


@pytest.fixture
def cos_offer_urls():
    return {
        "grafana-dashboard-offer-url": "owner/cos.dashboards",
        "receive-remote-write-offer-url": "owner/cos.prometheus",
        "logging-offer-url": "owner/cos.loki",
    }


@pytest.mark.parametrize("external", [False, True])
@pytest.mark.parametrize("maas", [False, True])
def test_final_readiness_scope(
    deployment, jhelper, mocker, cos_offer_urls, external, maas
):
    feature = (
        observability_feature.ExternalObservabilityFeature()
        if external
        else observability_feature.EmbeddedObservabilityFeature()
    )
    feature.grafana_offer_url = "external:owner/cos.dashboards"
    feature.prometheus_offer_url = "external:owner/cos.prometheus"
    feature.loki_offer_url = "external:owner/cos.loki"
    mocker.patch.object(feature, "get_cos_offer_urls", return_value=cos_offer_urls)
    runner = mocker.patch("sunbeam.features.observability.feature.run_plan")
    deployment.openstack_machines_model = "machines"
    machine_agent = Mock(
        integration_apps=["microovn", "microovn-arm64", "openstack-network-agents"],
        principal_units={"sunbeam-machine": 3, "microovn": 0, "microovn-arm64": 2},
    )
    infra_agent = Mock(model="infra", principal_units=2) if maas else None

    feature._wait_until_ready(deployment, jhelper, machine_agent, infra_agent, False)

    [step] = runner.call_args.args[0]
    requirements = step.requirements
    assert set(requirements) == (
        {"openstack", "machines"}
        | ({"infra"} if maas else set())
        | ({"observability"} if not external else set())
    )
    assert set(requirements["openstack"]) == {
        "opentelemetry-collector",
        "opentelemetry-collector-infra",
    }
    collector = requirements["machines"]["opentelemetry-collector"]
    assert collector.principals == {
        "sunbeam-machine": 3,
        "microovn": 0,
        "microovn-arm64": 2,
    }
    assert collector.relations["cos-agent"] == {
        "microovn",
        "microovn-arm64",
        "openstack-network-agents",
        "hardware-observer",
    }
    assert collector.offer_relations == {
        "grafana-dashboards-provider": f"{'external:' if external else ''}owner/cos.dashboards",
        "send-remote-write": f"{'external:' if external else ''}owner/cos.prometheus",
        "send-loki-logs": f"{'external:' if external else ''}owner/cos.loki",
    }
    assert requirements["openstack"][
        "opentelemetry-collector-infra"
    ].offer_relations == (collector.offer_relations)
    hardware = requirements["machines"]["hardware-observer"]
    assert hardware.status == ("active", "blocked")
    assert hardware.principals == {"sunbeam-machine": 3}
    if maas:
        assert requirements["infra"]["opentelemetry-collector"].principals == {
            "sunbeam-clusterd": 2,
        }
    deployment.get_tfhelper.assert_not_called()


@pytest.mark.parametrize("external", [False, True])
def test_observability_final_gate_failure_reaches_cli(
    deployment, mocker, cos_offer_urls, external
):
    from click.testing import CliRunner

    from sunbeam.core.common import run_plan
    from sunbeam.core.manifest import FeatureConfig

    feature_type = (
        observability_feature.ExternalObservabilityFeature
        if external
        else observability_feature.EmbeddedObservabilityFeature
    )
    feature = feature_type()
    feature._manifest = Mock()
    mocker.patch.object(feature, "pre_enable")
    post_enable = mocker.patch.object(feature, "post_enable")
    update_feature_info = mocker.patch.object(feature, "update_feature_info")
    feature.grafana_offer_url = "external:owner/cos.dashboards"
    feature.prometheus_offer_url = "external:owner/cos.prometheus"
    feature.loki_offer_url = "external:owner/cos.loki"
    mocker.patch.object(feature, "get_cos_offer_urls", return_value=cos_offer_urls)
    mocker.patch.object(feature, "_read_provider_config", return_value={})
    record = mocker.patch("sunbeam.features.observability.feature.update_config")
    deployment.openstack_machines_model = "machines"
    helper = mocker.patch(
        "sunbeam.features.observability.feature.JujuHelper"
    ).return_value
    helper.wait_until_models_ready.side_effect = TimeoutError(
        "hardware-observer/2: agent executing"
    )
    mocker.patch(
        "sunbeam.features.observability.feature.is_maas_deployment", return_value=False
    )

    def run_final_only(plan, console, show_hints):
        final = [
            step
            for step in plan
            if isinstance(step, observability_feature.WaitForFeatureReadyStep)
        ]
        if final:
            return run_plan(final, console, show_hints)
        return {}

    mocker.patch(
        "sunbeam.features.observability.feature.run_plan", side_effect=run_final_only
    )

    @click.command()
    def enable():
        feature.enable_feature(deployment, FeatureConfig(), False)

    result = CliRunner().invoke(enable)
    assert result.exit_code == 1
    assert "hardware-observer/2: agent executing" in result.output
    assert "Observability enabled" not in result.output
    post_enable.assert_not_called()
    update_feature_info.assert_not_called()
    helper.wait_until_models_ready.assert_called_once()
    record.assert_called_once()
    assert record.call_args.args[2]["provider"] == feature.get_provider_type().name
    cluster = deployment.get_client.return_value.cluster
    cluster.unlock_terraform_plan.assert_called_once_with(
        *cluster.lock_terraform_plan.call_args.args
    )
    assert helper.wait_until_models_ready.call_args.args[1] == 7200


@pytest.mark.parametrize(
    "feature_type",
    [
        observability_feature.EmbeddedObservabilityFeature,
        observability_feature.ExternalObservabilityFeature,
    ],
)
def test_refresh_does_not_run_final_enablement_wait(deployment, mocker, feature_type):
    feature = feature_type()
    feature._manifest = Mock()
    runner = mocker.patch("sunbeam.features.observability.feature.run_plan")
    mocker.patch("sunbeam.features.observability.feature.JujuHelper")
    mocker.patch(
        "sunbeam.features.observability.feature.is_maas_deployment",
        return_value=False,
    )
    feature.upgrade_hook(deployment)
    assert runner.called
    assert not any(
        isinstance(step, observability_feature.WaitForFeatureReadyStep)
        for call in runner.call_args_list
        for step in call.args[0]
    )


@pytest.mark.parametrize("retry_enabled", [False, True])
def test_partial_enable_reserves_provider_and_allows_cleanup(
    deployment, mocker, cos_offer_urls, retry_enabled
):
    from click.testing import CliRunner

    from sunbeam.core.manifest import FeatureConfig
    from sunbeam.features.interface.v1.openstack import OpenStackControlPlaneFeature

    provider = {}
    finished = set()
    mocker.patch.object(OpenStackControlPlaneFeature, "pre_checks")
    mocker.patch("sunbeam.features.interface.v1.base.run_preflight_checks")
    mocker.patch.object(OpenStackControlPlaneFeature, "check_enablement_requirements")
    mocker.patch.object(OpenStackControlPlaneFeature, "enable_requirements")
    mocker.patch(
        "sunbeam.features.observability.feature.read_config",
        side_effect=lambda *args: provider.copy(),
    )

    def write_config(client, key, value):
        provider.clear()
        provider.update(value)

    mocker.patch(
        "sunbeam.features.observability.feature.update_config", side_effect=write_config
    )
    embedded = observability_feature.EmbeddedObservabilityFeature()
    external = observability_feature.ExternalObservabilityFeature()
    for feature in (embedded, external):
        feature._manifest = Mock()
        mocker.patch.object(feature, "post_enable")
        mocker.patch.object(
            feature,
            "update_feature_info",
            side_effect=lambda client, info: finished.add(info["enabled"]),
        )
    mocker.patch.object(embedded, "get_cos_offer_urls", return_value=cos_offer_urls)
    mocker.patch.object(embedded, "run_disable_plans")
    mocker.patch(
        "sunbeam.features.observability.feature.is_maas_deployment", return_value=False
    )
    should_fail = True

    def run_plan(plan, *args):
        if any(
            isinstance(step, observability_feature.DeployObservabilityStackStep)
            for step in plan
        ):
            assert provider == {"provider": "EMBEDDED"}
        if should_fail and any(
            isinstance(step, observability_feature.WaitForFeatureReadyStep)
            for step in plan
        ):
            raise click.ClickException("collector is still busy")

    mocker.patch(
        "sunbeam.features.observability.feature.run_plan", side_effect=run_plan
    )

    @click.command()
    @click.argument("operation")
    def manage(operation):
        if operation == "disable":
            embedded.disable_feature(deployment, False)
        elif operation == "disable-external":
            external.disable_feature(deployment, False)
        else:
            feature = embedded if operation == "embedded" else external
            feature.enable_feature(deployment, FeatureConfig(), False)

    runner = CliRunner()
    failure = runner.invoke(manage, ["embedded"])
    assert failure.exit_code == 1, failure.output
    assert "collector is still busy" in failure.output
    assert "Observability enabled" not in failure.output
    assert finished == set()
    assert provider == {"provider": "EMBEDDED"}
    conflict = runner.invoke(manage, ["external"])
    assert conflict.exit_code == 1, conflict.output
    assert "Disable that provider before switching" in conflict.output
    wrong_disable = runner.invoke(manage, ["disable-external"])
    assert wrong_disable.exit_code == 1, wrong_disable.output
    assert "Disable that provider before switching" in wrong_disable.output
    assert provider == {"provider": "EMBEDDED"}
    assert finished == set()
    if retry_enabled:
        should_fail = False
        retry = runner.invoke(manage, ["embedded"])
        assert retry.exit_code == 0, retry.output
        assert "Observability enabled" in retry.output
        assert finished == {"true"}
    disabled = runner.invoke(manage, ["disable"])
    assert disabled.exit_code == 0, disabled.output
    assert provider == {}
    assert finished == ({"true", "false"} if retry_enabled else {"false"})


@pytest.mark.parametrize(
    "resolved", ["cos-controller:operator/cos.dashboards", "operator/cos.dashboards"]
)
def test_external_enable_resolves_ownerless_offer_before_deploy(
    deployment, mocker, resolved
):
    from copy import copy

    from click.testing import CliRunner

    from sunbeam.features.interface.v1.base import ClickInstantiator

    feature = observability_feature.ExternalObservabilityFeature()
    feature._manifest = Mock()
    mocker.patch.object(feature, "snap")
    mocker.patch("sunbeam.features.observability.feature.run_preflight_checks")
    mocker.patch("sunbeam.features.observability.feature.run_plan")
    mocker.patch(
        "sunbeam.features.observability.feature.is_maas_deployment", return_value=False
    )
    preflight = mocker.patch.object(feature, "pre_enable")
    reserve = mocker.patch.object(feature, "_record_provider")
    mocker.patch.object(feature, "_wait_until_ready")
    mocker.patch.object(feature, "post_enable")
    mocker.patch.object(feature, "update_feature_info")
    juju = mocker.patch(
        "sunbeam.features.observability.feature.JujuHelper"
    ).return_value
    juju.controller = "local-controller"
    juju.get_model_name_with_owner.return_value = "admin/openstack"

    def show_offer(*args, **kwargs):
        preflight.assert_called_once()
        reserve.assert_not_called()
        return {resolved: {}}

    juju.cli.side_effect = show_offer
    enable_cmd = copy(feature.toggle_commands()[0])
    enable_cmd.callback = ClickInstantiator(enable_cmd.callback, feature)

    result = CliRunner().invoke(
        enable_cmd,
        [
            "cos-controller",
            "cos.dashboards:dashboard",
            "owner/cos.prometheus",
            "owner/cos.loki",
        ],
        obj=deployment,
    )

    assert result.exit_code == 0, result.exception
    assert feature.external_offer_relations() == {
        "grafana-dashboards-provider": "cos-controller:operator/cos.dashboards:dashboard",
        "send-remote-write": "cos-controller:owner/cos.prometheus",
        "send-loki-logs": "cos-controller:owner/cos.loki",
    }
    juju.cli.assert_called_once_with(
        "show-offer",
        "--model",
        "local-controller:admin/openstack",
        "cos-controller:cos.dashboards",
        include_controller=False,
    )
    reserve.assert_called_once_with(deployment)


@pytest.mark.parametrize(
    "offer",
    [
        "remote:/cos.offer",
        "remote:owner/.offer",
        "remote:cos.offer:",
        "remote: admin/cos.dashboards",
        "remote:admin/cos.dashboards:dash board",
        "cos.example.com:cos.example.com:admin/cos.dashboards",
        "cos.example.com:cos.example.com:cos.dashboards",
    ],
)
def test_invalid_offer_url_is_rejected_without_querying_juju(offer):
    feature = observability_feature.ExternalObservabilityFeature()
    feature.grafana_offer_url = offer
    feature.prometheus_offer_url = "external:owner/cos.prometheus"
    feature.loki_offer_url = "external:owner/cos.loki"
    jhelper = Mock()
    with pytest.raises(click.ClickException, match="COS offers must use"):
        feature._resolve_offer_urls(jhelper)
    jhelper.cli.assert_not_called()


@pytest.mark.parametrize(
    "step_type",
    [
        observability_feature.RemoveHardwareObserverStep,
        observability_feature.RemoveObservabilityAgentStep,
        observability_feature.RemoveObservabilityAgentInfraStep,
    ],
)
def test_partial_cleanup_supplies_required_vars_before_destroy(
    deployment, tfhelper, jhelper, observabilityfeature, mocker, step_context, step_type
):
    jhelper.get_model_uuid.return_value = "machine-model-uuid"
    observabilityfeature.set_tfvars_on_disable.return_value = {}
    mocker.patch("sunbeam.features.observability.feature.update_config")

    def destroy(*, reporter):
        tfhelper.update_tfvars.assert_called_once_with(
            deployment.get_client(),
            observabilityfeature.manifest,
            tfvar_config=step_type._CONFIG,
            override_tfvars={"principal-application-model-uuid": "machine-model-uuid"},
            persist=False,
        )

    tfhelper.destroy.side_effect = destroy
    step = step_type(deployment, observabilityfeature, tfhelper, jhelper)
    assert step.run(step_context).result_type == ResultType.COMPLETED
    tfhelper.destroy.assert_called_once()


def test_unlock_failure_preserves_the_operation_error(deployment, mocker):
    mocker.patch("sunbeam.features.observability.feature.run_preflight_checks")
    cluster = deployment.get_client.return_value.cluster
    cluster.unlock_terraform_plan.side_effect = RuntimeError("unlock failed")
    feature = observability_feature.EmbeddedObservabilityFeature()

    with pytest.raises(click.ClickException, match="collector is busy"):
        with feature._operation_lock(deployment):
            raise click.ClickException("collector is busy")


def test_operation_lock_conflict_leaves_existing_lock_in_place(deployment, mocker):
    mocker.patch("sunbeam.features.observability.feature.run_preflight_checks")
    cluster = deployment.get_client.return_value.cluster
    cluster.lock_terraform_plan.side_effect = (
        observability_feature.TerraformPlanLockConflictException("locked")
    )
    feature = observability_feature.EmbeddedObservabilityFeature()

    with pytest.raises(click.ClickException, match="change is already in progress"):
        with feature._operation_lock(deployment):
            pytest.fail("operation ran without acquiring the lock")
    cluster.unlock_terraform_plan.assert_not_called()


def test_external_retry_rejects_changed_offer(deployment, mocker):
    feature = observability_feature.ExternalObservabilityFeature()
    feature.grafana_offer_url = "external:owner/cos.dashboards"
    feature.prometheus_offer_url = "external:owner/cos.new-prometheus"
    feature.loki_offer_url = "external:owner/cos.loki"
    stored = feature.external_offer_relations()
    stored["send-remote-write"] = "external:owner/cos.original-prometheus"
    mocker.patch.object(
        feature,
        "_read_provider_config",
        return_value={"provider": "EXTERNAL", "offers": stored},
    )
    write = mocker.patch("sunbeam.features.observability.feature.update_config")

    with pytest.raises(click.ClickException, match="offers have changed"):
        feature._record_provider(deployment)

    write.assert_not_called()


@pytest.mark.parametrize("enable", [False, True])
@pytest.mark.parametrize("lock_missing", [False, True])
def test_completed_operation_reports_unlock_outcome(
    deployment, mocker, enable, lock_missing
):
    from click.testing import CliRunner

    from sunbeam.core.manifest import FeatureConfig
    from sunbeam.features.interface.v1.openstack import OpenStackControlPlaneFeature

    mocker.patch("sunbeam.features.observability.feature.run_preflight_checks")
    update_config = mocker.patch("sunbeam.features.observability.feature.update_config")
    feature = observability_feature.EmbeddedObservabilityFeature()
    completed = mocker.patch.object(
        OpenStackControlPlaneFeature, "enable_feature" if enable else "disable_feature"
    )
    cluster = deployment.get_client.return_value.cluster
    cluster.unlock_terraform_plan.side_effect = (
        observability_feature.ConfigItemNotFoundException("Lock not found")
        if lock_missing
        else RuntimeError("unlock failed")
    )

    @click.command()
    def change():
        if enable:
            feature.enable_feature(deployment, FeatureConfig(), False)
        else:
            feature.disable_feature(deployment, False)

    result = CliRunner().invoke(change)
    completed.assert_called_once()
    if not enable:
        update_config.assert_called_once_with(
            deployment.get_client(), observability_feature.OBSERVABILITY_FEATURE_KEY, {}
        )
    if lock_missing:
        assert result.exit_code == 0
        assert f"Observability {'enabled' if enable else 'disabled'}." in result.output
    else:
        assert result.exit_code == 1
        assert "Observability operation completed" in result.output
        assert "sunbeam plans list" in result.output
        assert "Could not release the operation lock" in result.output
