# SPDX-FileCopyrightText: 2023 - Canonical Ltd
# SPDX-License-Identifier: Apache-2.0

import json
from unittest.mock import Mock, patch

import pytest
import tenacity

from sunbeam.clusterd.service import ConfigItemNotFoundException
from sunbeam.core.common import ResultType
from sunbeam.core.juju import (
    ApplicationNotFoundException,
    JujuWaitException,
)
from sunbeam.core.k8s import (
    METALLB_ADDRESS_POOL_ANNOTATION,
    METALLB_ALLOCATED_POOL_ANNOTATION,
    METALLB_IP_ANNOTATION,
)
from sunbeam.core.manifest import (
    Manifest,
    check_storage_modifications_in_manifest,
    load_stored_tfvars,
)
from sunbeam.core.openstack import ENDPOINTS_CONFIG_KEY, REGION_CONFIG_KEY
from sunbeam.core.terraform import TerraformException
from sunbeam.steps.openstack import (
    CONFIG_KEY,
    DATABASE_MEMORY_KEY,
    DEFAULT_RABBITMQ_STORAGE,
    DEFAULT_STORAGE_MULTI_DATABASE,
    DEFAULT_STORAGE_SINGLE_DATABASE,
    OPENSTACK_MODEL_CONFIG_KEY,
    RABBITMQ_STORAGE_KEY,
    DeployControlPlaneStep,
    EndpointsConfigurationStep,
    OpenStackPatchLoadBalancerServicesIPPoolStep,
    OpenStackPatchLoadBalancerServicesIPStep,
    ReapplyOpenStackTerraformPlanStep,
    UpdateOpenStackModelConfigStep,
    ValidateInfraAppsStep,
    compute_ha_scale,
    compute_ingress_scale,
    compute_os_api_scale,
    get_database_default_storage_dict,
    get_database_storage_dict,
    get_rabbitmq_storage_tfvars,
    pending_infra_app_changes,
    remove_blocked_apps_from_features,
    remove_blocked_apps_from_role,
)

TOPOLOGY = "single"
MODEL = "test-model"


@pytest.mark.parametrize("address_field", [None, "address", "ip"])
def test_shared_pool_preserves_ingress_configuration(
    basic_client, mocker, address_field
):
    endpoints = {"pools": {"shared": {"addresses": "172.16.1.201-172.16.1.240"}}}
    if address_field:
        endpoints["ingress-public"] = {
            "hostname": "openstack.example.net",
            address_field: "172.16.1.203",
        }
    manifest = Manifest.model_validate({"core": {"config": {"endpoints": endpoints}}})
    basic_client.cluster.get_config.return_value = "{}"
    step = EndpointsConfigurationStep(basic_client, manifest, accept_defaults=True)
    mocker.patch.object(step, "_validate_endpoint", return_value=True)

    step.prompt()

    assert step.variables["configure"] is bool(address_field)
    if address_field:
        assert step.variables["ingress-public"]["hostname"] == "openstack.example.net"
        assert step.variables["ingress-public"]["ip"] == "172.16.1.203"


@pytest.mark.parametrize(
    "pools", [{}, {"pools": {"shared": {"addresses": "192.0.2.0/28"}}}]
)
def test_empty_ingress_fields_do_not_configure_overrides(basic_client, pools):
    endpoints = {"ingress-public": {"hostname": None, "address": None}, **pools}
    manifest = Manifest.model_validate({"core": {"config": {"endpoints": endpoints}}})
    basic_client.cluster.get_config.return_value = "{}"
    step = EndpointsConfigurationStep(basic_client, manifest, accept_defaults=True)

    step.prompt()

    assert step.variables == {"configure": False}


# Additional fixtures specific to openstack tests
@pytest.fixture
def basic_client():
    """Basic client mock."""
    client = Mock()
    client.cluster.list_nodes_by_role.side_effect = [
        [{"name": f"control-{i}"} for i in range(4)],
        [{"name": f"storage-{i}"} for i in range(4)],
        [],
    ]
    return client


@pytest.fixture
def deployment_with_client(basic_client):
    """Deployment mock with configured client."""
    deployment = Mock()
    deployment.get_client.return_value = basic_client
    storage_manager = Mock()
    storage_manager.list_principal_applications.return_value = []
    deployment.get_storage_manager.return_value = storage_manager
    return deployment


@pytest.fixture
def config_mock(basic_client):
    """Mock configuration data."""
    configs = {
        REGION_CONFIG_KEY: json.dumps(
            {
                "region": "TestOne",
            }
        ),
        DATABASE_MEMORY_KEY: json.dumps({}),
        ENDPOINTS_CONFIG_KEY: json.dumps({}),
    }

    def _read_config_mock(key):
        if value := configs.get(key):
            return value
        raise ConfigItemNotFoundException(f"Config item {key} not found")

    basic_client.cluster.get_config.side_effect = _read_config_mock
    return configs


@pytest.fixture
def read_config_patch():
    """Patch for read_config in steps."""
    with patch(
        "sunbeam.core.steps.read_config",
        Mock(
            return_value={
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
        ),
    ) as mock:
        yield mock


class TestDeployControlPlaneStep:
    @pytest.mark.parametrize("charm_base", ["ubuntu@24.04", "ubuntu@26.04"])
    def test_run_pristine_installation(
        self,
        deployment_with_client,
        basic_tfhelper,
        basic_jhelper,
        basic_manifest,
        config_mock,
        snap_patch,
        snap_mock,
        step_context,
        charm_base,
    ):
        snap_mock().config.get.return_value = "k8s"
        basic_jhelper.get_application_names.return_value = ["app1"]
        basic_jhelper.get_deployment_charm_base.return_value = charm_base
        basic_jhelper.get_application.side_effect = ApplicationNotFoundException(
            "not found"
        )
        deployment_with_client.get_ovn_manager().get_control_plane_tfvars.return_value = {}

        step = DeployControlPlaneStep(
            deployment_with_client,
            basic_tfhelper,
            basic_jhelper,
            basic_manifest,
            TOPOLOGY,
            MODEL,
        )
        result = step.run(step_context)

        basic_tfhelper.update_tfvars_and_apply_tf.assert_called_once()
        tfvars = basic_tfhelper.update_tfvars_and_apply_tf.call_args.kwargs
        assert tfvars["override_tfvars"]["base"] == charm_base
        assert result.result_type == ResultType.COMPLETED

    def test_run_tf_apply_failed(
        self,
        deployment_with_client,
        basic_tfhelper,
        basic_jhelper,
        basic_manifest,
        config_mock,
        snap_patch,
        snap_mock,
        step_context,
    ):
        snap_mock().config.get.return_value = "k8s"
        deployment_with_client.get_ovn_manager().get_control_plane_tfvars.return_value = {}
        basic_tfhelper.update_tfvars_and_apply_tf.side_effect = TerraformException(
            "apply failed..."
        )

        step = DeployControlPlaneStep(
            deployment_with_client,
            basic_tfhelper,
            basic_jhelper,
            basic_manifest,
            TOPOLOGY,
            MODEL,
        )
        result = step.run(step_context)

        basic_tfhelper.update_tfvars_and_apply_tf.assert_called_once()
        assert result.result_type == ResultType.FAILED
        assert result.message == "apply failed..."

    def test_run_waiting_timed_out(
        self,
        deployment_with_client,
        basic_tfhelper,
        basic_jhelper,
        basic_manifest,
        config_mock,
        snap_patch,
        snap_mock,
        step_context,
    ):
        snap_mock().config.get.return_value = "k8s"
        deployment_with_client.get_ovn_manager().get_control_plane_tfvars.return_value = {}
        basic_jhelper.get_application_names.return_value = ["app1"]
        basic_jhelper.wait_until_active.side_effect = TimeoutError("timed out")

        step = DeployControlPlaneStep(
            deployment_with_client,
            basic_tfhelper,
            basic_jhelper,
            basic_manifest,
            TOPOLOGY,
            MODEL,
        )
        result = step.run(step_context)

        basic_jhelper.wait_until_active.assert_called_once()
        assert result.result_type == ResultType.FAILED
        assert result.message == "timed out"

    def test_run_unit_in_error_state(
        self,
        deployment_with_client,
        basic_tfhelper,
        basic_jhelper,
        basic_manifest,
        config_mock,
        snap_patch,
        snap_mock,
        step_context,
    ):
        snap_mock().config.get.return_value = "k8s"
        deployment_with_client.get_ovn_manager().get_control_plane_tfvars.return_value = {}
        basic_jhelper.get_application_names.return_value = ["app1"]
        basic_jhelper.wait_until_active.side_effect = JujuWaitException(
            "Unit in error: placement/0"
        )

        step = DeployControlPlaneStep(
            deployment_with_client,
            basic_tfhelper,
            basic_jhelper,
            basic_manifest,
            TOPOLOGY,
            MODEL,
        )
        result = step.run(step_context)

        basic_jhelper.wait_until_active.assert_called_once()
        assert result.result_type == ResultType.FAILED
        assert result.message == "Unit in error: placement/0"

    def test_is_skip_pristine(
        self,
        deployment_with_client,
        basic_tfhelper,
        basic_jhelper,
        basic_manifest,
        config_mock,
        snap_patch,
        snap_mock,
        step_context,
    ):
        snap_mock().config.get.return_value = "k8s"
        step = DeployControlPlaneStep(
            deployment_with_client,
            basic_tfhelper,
            basic_jhelper,
            basic_manifest,
            TOPOLOGY,
            MODEL,
        )
        with patch(
            "sunbeam.steps.openstack.read_config",
            Mock(side_effect=ConfigItemNotFoundException("not found")),
        ):
            result = step.is_skip(step_context)

        assert result.result_type == ResultType.COMPLETED

    def test_is_skip_subsequent_run(
        self,
        deployment_with_client,
        basic_tfhelper,
        basic_jhelper,
        basic_manifest,
        config_mock,
        snap_patch,
        snap_mock,
        step_context,
    ):
        snap_mock().config.get.return_value = "k8s"
        basic_tfhelper.tfvar_map = {"charms": {}}
        step = DeployControlPlaneStep(
            deployment_with_client,
            basic_tfhelper,
            basic_jhelper,
            basic_manifest,
            TOPOLOGY,
            MODEL,
        )
        with patch(
            "sunbeam.steps.openstack.read_config",
            Mock(return_value={"topology": "single", "database": "single"}),
        ):
            result = step.is_skip(step_context)

        assert result.result_type == ResultType.COMPLETED

    def test_is_skip_fails_on_storage_modification(
        self,
        deployment_with_client,
        basic_tfhelper,
        basic_jhelper,
        config_mock,
        snap_patch,
        snap_mock,
        step_context,
    ):
        snap_mock().config.get.return_value = "k8s"
        basic_tfhelper.tfvar_map = {
            "charms": {
                "rabbitmq-k8s": {"storage": "rabbitmq-storage"},
            }
        }
        manifest = Manifest(
            **{
                "core": {
                    "software": {
                        "charms": {"rabbitmq-k8s": {"storage": {"rabbitmq-data": "8G"}}}
                    }
                }
            }
        )
        step = DeployControlPlaneStep(
            deployment_with_client,
            basic_tfhelper,
            basic_jhelper,
            manifest,
            TOPOLOGY,
            MODEL,
        )
        mock_config = Mock(
            return_value={
                "topology": "single",
                "database": "single",
                "rabbitmq-storage": {"rabbitmq-data": "4G"},
            }
        )
        with (
            patch("sunbeam.steps.openstack.read_config", mock_config),
            patch("sunbeam.core.manifest.read_config", mock_config),
        ):
            result = step.is_skip(step_context)

        assert result.result_type == ResultType.FAILED
        assert "rabbitmq-storage" in result.message


class PatchLoadBalancerServicesIPStepTest:
    @pytest.fixture
    def patch_client(self):
        """Client for patch tests."""
        client = Mock()
        client.cluster.list_nodes_by_role.return_value = ["node-1"]
        return client

    def test_is_skip(
        self,
        patch_client,
        read_config_patch,
        snap_patch,
        snap_mock,
        step_context,
    ):
        snap_mock().config.get.return_value = "k8s"
        with patch(
            "sunbeam.core.steps.l_client.Client",
            new=Mock(
                return_value=Mock(
                    get=Mock(
                        return_value=Mock(
                            metadata=Mock(
                                annotations={METALLB_IP_ANNOTATION: "fake-ip"}
                            )
                        )
                    )
                )
            ),
        ):
            step = OpenStackPatchLoadBalancerServicesIPStep(patch_client)
            result = step.is_skip(step_context)
        assert result.result_type == ResultType.SKIPPED

    def test_is_skip_missing_annotation(
        self,
        patch_client,
        read_config_patch,
        snap_patch,
        snap_mock,
        step_context,
    ):
        snap_mock().config.get.return_value = "k8s"
        with patch(
            "sunbeam.core.steps.l_client.Client",
            new=Mock(
                return_value=Mock(
                    get=Mock(return_value=Mock(metadata=Mock(annotations={})))
                )
            ),
        ):
            step = OpenStackPatchLoadBalancerServicesIPStep(patch_client)
            result = step.is_skip(step_context)
        assert result.result_type == ResultType.COMPLETED

    def test_is_skip_missing_config(
        self,
        patch_client,
        snap_patch,
        snap_mock,
        step_context,
    ):
        snap_mock().config.get.return_value = "k8s"
        with patch(
            "sunbeam.core.steps.read_config",
            new=Mock(side_effect=ConfigItemNotFoundException),
        ):
            step = OpenStackPatchLoadBalancerServicesIPStep(patch_client)
            result = step.is_skip(step_context)
        assert result.result_type == ResultType.FAILED

    def test_run(
        self,
        patch_client,
        read_config_patch,
        snap_patch,
        snap_mock,
        step_context,
    ):
        snap_mock().config.get.return_value = "k8s"
        with patch(
            "sunbeam.core.steps.l_client.Client",
            new=Mock(
                return_value=Mock(
                    get=Mock(
                        return_value=Mock(
                            metadata=Mock(annotations={}),
                            status=Mock(
                                loadBalancer=Mock(ingress=[Mock(ip="fake-ip")])
                            ),
                        )
                    )
                )
            ),
        ):
            step = OpenStackPatchLoadBalancerServicesIPStep(patch_client)
            step.is_skip(step_context)
            result = step.run(step_context)
        assert result.result_type == ResultType.COMPLETED
        # Verify apply was called instead of patch
        step.kube.apply.assert_called_once()
        # Check that managedFields was cleared before apply
        service_arg = step.kube.apply.mock_calls[0][1][0]
        assert service_arg.metadata.annotations[METALLB_IP_ANNOTATION] == "fake-ip"
        # Verify field_manager was passed
        assert step.kube.apply.mock_calls[0][2]["field_manager"] == "sunbeam"


class TestPatchLoadBalancerServicesIPStaleAnnotation:
    """Tests for stale MetalLB IP annotation handling."""

    @pytest.fixture
    def patch_client(self):
        """Client mock returning node-1 for any role."""
        client = Mock()
        client.cluster.list_nodes_by_role.return_value = ["node-1"]
        return client

    def _make_service(self, ip_annotation=None, ingress_ip=None):
        """Helper: build a plausible lightkube Service mock."""
        annotations = {}
        if ip_annotation is not None:
            annotations[METALLB_IP_ANNOTATION] = ip_annotation
        ingress = [Mock(ip=ingress_ip)] if ingress_ip else None
        lb_status = Mock()
        lb_status.ingress = ingress
        status = Mock()
        status.loadBalancer = lb_status
        return Mock(
            metadata=Mock(
                annotations=annotations,
                name=None,
                managedFields=None,
            ),
            status=status,
        )

    def test_is_skip_stale_annotation_pending_returns_completed(
        self,
        patch_client,
        read_config_patch,
        snap_patch,
        snap_mock,
        step_context,
    ):
        """is_skip should return COMPLETED when a service has a stale IP annotation.

        Service is still in <pending> state (no allocated IP).
        """
        snap_mock().config.get.return_value = "k8s"

        # traefik and traefik-public have proper annotations+IPs; rabbitmq has a
        # stale annotation but no ingress (pending).
        svc_with_ip = self._make_service(ip_annotation="1.2.3.4", ingress_ip="1.2.3.4")
        svc_stale = self._make_service(ip_annotation="172.22.0.230", ingress_ip=None)

        get_mock = Mock(
            side_effect=[
                svc_with_ip,  # traefik-lb
                svc_with_ip,  # traefik-public-lb
                svc_stale,  # rabbitmq-lb  ← stale annotation, pending
            ]
        )
        with patch(
            "sunbeam.core.steps.l_client.Client",
            new=Mock(return_value=Mock(get=get_mock)),
        ):
            step = OpenStackPatchLoadBalancerServicesIPStep(patch_client)
            result = step.is_skip(step_context)

        assert result.result_type == ResultType.COMPLETED

    def test_run_removes_stale_ip_annotation(
        self,
        patch_client,
        read_config_patch,
        snap_patch,
        snap_mock,
        step_context,
    ):
        """run() should remove a stale IP annotation from a pending service.

        MetalLB can then assign a fresh IP from the pool.
        """
        snap_mock().config.get.return_value = "k8s"

        svc_with_ip = self._make_service(ip_annotation="1.2.3.4", ingress_ip="1.2.3.4")
        svc_with_ip.metadata.name = "traefik-lb"
        svc_stale = self._make_service(ip_annotation="172.22.0.230", ingress_ip=None)
        svc_stale.metadata.name = "rabbitmq-lb"

        # is_skip needs one pass over 3 services; run() needs another pass.
        get_mock = Mock(
            side_effect=[
                # is_skip pass
                svc_with_ip,  # traefik-lb
                svc_with_ip,  # traefik-public-lb
                svc_stale,  # rabbitmq-lb (stale → returns COMPLETED so run fires)
                # run pass
                svc_with_ip,  # traefik-lb  (annotation present + ingress → skip)
                svc_with_ip,  # traefik-public-lb  (same)
                svc_stale,  # rabbitmq-lb (stale → clear annotation)
                svc_with_ip,  # traefik-rgw-lb (annotation present + ingress → skip)
            ]
        )
        with patch(
            "sunbeam.core.steps.l_client.Client",
            new=Mock(return_value=Mock(get=get_mock)),
        ):
            step = OpenStackPatchLoadBalancerServicesIPStep(patch_client)
            step.is_skip(step_context)
            result = step.run(step_context)

        assert result.result_type == ResultType.COMPLETED
        # patch must have been called exactly once — for rabbitmq-lb
        step.kube.patch.assert_called_once()
        call_args = step.kube.patch.mock_calls[0]
        # First positional arg is the resource type
        from lightkube.resources import core_v1

        assert call_args[1][0] is core_v1.Service
        # Second positional arg is the service name
        assert call_args[1][1] == "rabbitmq-lb"
        # Third positional arg is the patch body — annotation set to None (deletion)
        patch_body = call_args[1][2]
        assert patch_body["metadata"]["annotations"][METALLB_IP_ANNOTATION] is None
        # patch_type must be MERGE
        from lightkube.types import PatchType

        assert call_args[2]["patch_type"] == PatchType.MERGE


class PatchLoadBalancerServicesIPPoolStepTest:
    @pytest.fixture
    def pool_name(self):
        """Pool name for testing."""
        return "fake-pool"

    @pytest.fixture
    def pool_client(self):
        """Client for pool tests."""
        client = Mock()
        client.cluster.list_nodes_by_role.return_value = ["node-1"]
        return client

    def test_run(
        self,
        pool_client,
        pool_name,
        read_config_patch,
        snap_patch,
        snap_mock,
        step_context,
    ):
        snap_mock().config.get.return_value = "k8s"
        kube_get_mock = Mock()
        kube_get_mock.side_effect = [
            Mock(
                metadata=Mock(
                    annotations={
                        METALLB_ADDRESS_POOL_ANNOTATION: pool_name,
                    }
                )
            ),
            Mock(
                metadata=Mock(
                    annotations={
                        METALLB_ADDRESS_POOL_ANNOTATION: pool_name,
                        METALLB_ALLOCATED_POOL_ANNOTATION: pool_name,
                    }
                )
            ),
            Mock(
                metadata=Mock(
                    annotations={
                        METALLB_ADDRESS_POOL_ANNOTATION: pool_name,
                        METALLB_ALLOCATED_POOL_ANNOTATION: pool_name,
                    }
                )
            ),
        ]
        with patch(
            "sunbeam.core.steps.l_client.Client",
            new=Mock(return_value=Mock(get=kube_get_mock)),
        ):
            step = OpenStackPatchLoadBalancerServicesIPPoolStep(pool_client, pool_name)
            result = step.run(step_context)
        assert result.result_type == ResultType.COMPLETED
        # Verify apply was called instead of patch
        step.kube.apply.assert_called_once()
        # Check the annotation
        service_arg = step.kube.apply.mock_calls[0][1][0]
        assert (
            service_arg.metadata.annotations[METALLB_ADDRESS_POOL_ANNOTATION]
            == pool_name
        )
        # Verify field_manager was passed
        assert step.kube.apply.mock_calls[0][2]["field_manager"] == "sunbeam"

    def test_run_missing_annotation(
        self,
        pool_client,
        pool_name,
        read_config_patch,
        snap_patch,
        snap_mock,
        step_context,
    ):
        snap_mock().config.get.return_value = "k8s"
        kube_get_mock = Mock()
        kube_get_mock.side_effect = [
            Mock(metadata=Mock(annotations={})),
            Mock(
                metadata=Mock(
                    annotations={
                        METALLB_ADDRESS_POOL_ANNOTATION: pool_name,
                        METALLB_ALLOCATED_POOL_ANNOTATION: pool_name,
                    }
                )
            ),
            Mock(
                metadata=Mock(
                    annotations={
                        METALLB_ADDRESS_POOL_ANNOTATION: pool_name,
                        METALLB_ALLOCATED_POOL_ANNOTATION: pool_name,
                    }
                )
            ),
        ]
        with patch(
            "sunbeam.core.steps.l_client.Client",
            new=Mock(return_value=Mock(get=kube_get_mock)),
        ):
            step = OpenStackPatchLoadBalancerServicesIPPoolStep(pool_client, pool_name)
            result = step.run(step_context)
        assert result.result_type == ResultType.COMPLETED
        # Verify apply was called instead of patch
        step.kube.apply.assert_called_once()
        # Check the annotation
        service_arg = step.kube.apply.mock_calls[0][1][0]
        assert (
            service_arg.metadata.annotations[METALLB_ADDRESS_POOL_ANNOTATION]
            == pool_name
        )
        # Verify field_manager was passed
        assert step.kube.apply.mock_calls[0][2]["field_manager"] == "sunbeam"

    def test_run_missing_config(
        self, pool_client, pool_name, snap_patch, snap_mock, step_context
    ):
        snap_mock().config.get.return_value = "k8s"
        with patch(
            "sunbeam.core.steps.read_config",
            new=Mock(side_effect=ConfigItemNotFoundException),
        ):
            step = OpenStackPatchLoadBalancerServicesIPPoolStep(pool_client, pool_name)
            result = step.run(step_context)
        assert result.result_type == ResultType.FAILED

    def test_run_same_ippool_already_allocation(
        self,
        pool_client,
        pool_name,
        read_config_patch,
        snap_patch,
        snap_mock,
        step_context,
    ):
        snap_mock().config.get.return_value = "k8s"
        with patch(
            "sunbeam.core.steps.l_client.Client",
            new=Mock(
                return_value=Mock(
                    get=Mock(
                        return_value=Mock(
                            metadata=Mock(
                                annotations={
                                    METALLB_ADDRESS_POOL_ANNOTATION: pool_name,
                                    METALLB_ALLOCATED_POOL_ANNOTATION: pool_name,
                                }
                            )
                        )
                    )
                )
            ),
        ):
            step = OpenStackPatchLoadBalancerServicesIPPoolStep(pool_client, pool_name)
            result = step.run(step_context)
        assert result.result_type == ResultType.COMPLETED
        step.kube.apply.assert_not_called()

    def test_run_different_ippool_already_allocated(
        self,
        pool_client,
        pool_name,
        read_config_patch,
        snap_patch,
        snap_mock,
        step_context,
    ):
        snap_mock().config.get.return_value = "k8s"
        kube_get_mock = Mock()
        kube_get_mock.side_effect = [
            Mock(
                metadata=Mock(
                    annotations={
                        METALLB_ADDRESS_POOL_ANNOTATION: pool_name,
                        METALLB_ALLOCATED_POOL_ANNOTATION: "another-pool",
                    }
                )
            ),
            Mock(
                metadata=Mock(
                    annotations={
                        METALLB_ADDRESS_POOL_ANNOTATION: pool_name,
                        METALLB_ALLOCATED_POOL_ANNOTATION: "another-pool",
                    }
                )
            ),
            Mock(
                metadata=Mock(
                    annotations={
                        METALLB_ADDRESS_POOL_ANNOTATION: pool_name,
                        METALLB_ALLOCATED_POOL_ANNOTATION: pool_name,
                    }
                )
            ),
            Mock(
                metadata=Mock(
                    annotations={
                        METALLB_ADDRESS_POOL_ANNOTATION: pool_name,
                        METALLB_ALLOCATED_POOL_ANNOTATION: pool_name,
                    }
                )
            ),
        ]
        with patch(
            "sunbeam.core.steps.l_client.Client",
            new=Mock(return_value=Mock(get=kube_get_mock)),
        ):
            step = OpenStackPatchLoadBalancerServicesIPPoolStep(pool_client, pool_name)
            step._wait_for_ip_allocated_from_pool_annotation_update.retry.wait = (
                tenacity.wait_none()
            )
            result = step.run(step_context)
        assert result.result_type == ResultType.COMPLETED
        # Verify apply was called instead of patch
        step.kube.apply.assert_called_once()
        # Check the annotation
        service_arg = step.kube.apply.mock_calls[0][1][0]
        assert (
            service_arg.metadata.annotations[METALLB_ADDRESS_POOL_ANNOTATION]
            == pool_name
        )
        # Verify field_manager was passed
        assert step.kube.apply.mock_calls[0][2]["field_manager"] == "sunbeam"


@pytest.mark.parametrize(
    "topology,control_nodes,scale",
    [
        ("single", 1, 1),
        ("multi", 2, 1),
        ("multi", 3, 3),
        ("multi", 9, 3),
        ("large", 9, 3),
    ],
)
def test_compute_ha_scale(topology, control_nodes, scale):
    assert compute_ha_scale(topology, control_nodes) == scale


@pytest.mark.parametrize(
    "topology,control_nodes,scale",
    [
        ("single", 1, 1),
        ("multi", 2, 2),
        ("multi", 3, 3),
        ("multi", 9, 3),
        ("large", 4, 6),
        ("large", 9, 7),
    ],
)
def test_compute_os_api_scale(topology, control_nodes, scale):
    assert compute_os_api_scale(topology, control_nodes) == scale


@pytest.mark.parametrize(
    "topology,control_nodes,scale",
    [
        ("single", 1, 1),
        ("multi", 2, 2),
        ("multi", 3, 3),
        ("multi", 9, 3),
        ("large", 4, 3),
        ("large", 9, 3),
    ],
)
def test_compute_ingress_scale(topology, control_nodes, scale):
    assert compute_ingress_scale(topology, control_nodes) == scale


class TestReapplyOpenStackTerraformPlanStep:
    @pytest.fixture
    def openstack_read_config_patch(self):
        """Patch for read_config in openstack steps."""
        with patch(
            "sunbeam.steps.openstack.read_config",
            Mock(return_value={"topology": "single", "database": "single"}),
        ) as mock:
            yield mock

    @pytest.fixture
    def openstack_client(self):
        """Client for openstack reapply tests."""
        return Mock(cluster=Mock(list_nodes_by_role=Mock(return_value=[1, 2, 3, 4])))

    @pytest.fixture
    def openstack_tfhelper(self):
        """Terraform helper for openstack tests."""
        return Mock()

    @pytest.fixture
    def openstack_jhelper(self):
        """Juju helper for openstack tests."""
        return Mock()

    @pytest.fixture
    def openstack_manifest(self):
        """Manifest for openstack tests."""
        manifest = Mock()
        manifest.core.config.pci = None
        return manifest

    @pytest.fixture
    def openstack_deployment(self):
        """Deployment for openstack tests."""
        deployment = Mock()
        storage_manager = Mock()
        storage_manager.list_principal_applications.return_value = []
        deployment.get_storage_manager.return_value = storage_manager
        return deployment

    def test_run(
        self,
        openstack_deployment,
        openstack_client,
        openstack_tfhelper,
        openstack_jhelper,
        openstack_manifest,
        openstack_read_config_patch,
        step_context,
    ):
        openstack_jhelper.get_application_names.return_value = [
            "placement",
            "nova-compute",
        ]
        step = ReapplyOpenStackTerraformPlanStep(
            openstack_deployment,
            openstack_client,
            openstack_tfhelper,
            openstack_jhelper,
            openstack_manifest,
            "test-machine-model",
        )
        result = step.run(step_context)

        openstack_tfhelper.update_tfvars_and_apply_tf.assert_called_once()
        assert result.result_type == ResultType.COMPLETED

    def test_run_tf_apply_failed(
        self,
        openstack_deployment,
        openstack_client,
        openstack_tfhelper,
        openstack_jhelper,
        openstack_manifest,
        openstack_read_config_patch,
        step_context,
    ):
        openstack_tfhelper.update_tfvars_and_apply_tf.side_effect = TerraformException(
            "apply failed..."
        )

        step = ReapplyOpenStackTerraformPlanStep(
            openstack_deployment,
            openstack_client,
            openstack_tfhelper,
            openstack_jhelper,
            openstack_manifest,
            "test-machine-model",
        )
        result = step.run(step_context)

        openstack_tfhelper.update_tfvars_and_apply_tf.assert_called_once()
        assert result.result_type == ResultType.FAILED
        assert result.message == "apply failed..."

    def test_run_waiting_timed_out(
        self,
        openstack_deployment,
        openstack_client,
        openstack_tfhelper,
        openstack_jhelper,
        openstack_manifest,
        openstack_read_config_patch,
        step_context,
    ):
        openstack_jhelper.get_application_names.return_value = [
            "placement",
            "nova-compute",
        ]
        openstack_jhelper.wait_until_active.side_effect = TimeoutError("timed out")

        step = ReapplyOpenStackTerraformPlanStep(
            openstack_deployment,
            openstack_client,
            openstack_tfhelper,
            openstack_jhelper,
            openstack_manifest,
            "test-machine-model",
        )
        result = step.run(step_context)

        openstack_jhelper.wait_until_active.assert_called_once()
        assert result.result_type == ResultType.FAILED
        assert result.message == "timed out"

    def test_run_unit_in_error_state(
        self,
        openstack_deployment,
        openstack_client,
        openstack_tfhelper,
        openstack_jhelper,
        openstack_manifest,
        openstack_read_config_patch,
        step_context,
    ):
        openstack_jhelper.get_application_names.return_value = [
            "placement",
            "nova-compute",
        ]
        openstack_jhelper.wait_until_active.side_effect = JujuWaitException(
            "Unit in error: placement/0"
        )

        step = ReapplyOpenStackTerraformPlanStep(
            openstack_deployment,
            openstack_client,
            openstack_tfhelper,
            openstack_jhelper,
            openstack_manifest,
            "test-machine-model",
        )
        result = step.run(step_context)

        openstack_jhelper.wait_until_active.assert_called_once()
        assert result.result_type == ResultType.FAILED
        assert result.message == "Unit in error: placement/0"


@pytest.fixture()
def read_config():
    with patch("sunbeam.steps.openstack.read_config") as p:
        yield p


@pytest.fixture()
def manifest_read_config():
    with patch("sunbeam.core.manifest.read_config") as p:
        yield p


@pytest.mark.parametrize(
    "many_mysql,clusterdb_configs,manifest,expected_storage",
    [
        # Defaults with no clusterdb and manifest
        (False, {}, {}, {"mysql": DEFAULT_STORAGE_SINGLE_DATABASE}),
        (True, {}, {}, DEFAULT_STORAGE_MULTI_DATABASE),
        # Values from clusterdb takes precedence when manifest is empty
        (False, {"mysql": "1G"}, {}, {"mysql": "1G"}),
        (True, {"nova": "10G"}, {}, {"nova": "10G"}),
        (True, {"neutron": "10G"}, {}, {"nova": "10G", "neutron": "10G"}),
        # Values from manifest as manifest takes precedence
        (
            False,
            {"mysql": "1G"},
            {"core": {"software": {"charms": {"mysql-k8s": {}}}}},
            {"mysql": "1G"},
        ),
        (
            False,
            {"mysql": "1G"},
            {
                "core": {
                    "software": {
                        "charms": {"mysql-k8s": {"storage": {"database": "20G"}}}
                    }
                }
            },
            {"mysql": "20G"},
        ),
        (
            True,
            {"nova": "1G"},
            {"core": {"software": {"charms": {"mysql-k8s": {}}}}},
            {"nova": "1G"},
        ),
        (
            True,
            {"nova": "1G"},
            {
                "core": {
                    "software": {
                        "charms": {
                            "mysql-k8s": {
                                "storage-map": {
                                    "nova": {"database": "20G"},
                                    "keystone": {"database": "10G"},
                                }
                            }
                        }
                    }
                }
            },
            {"nova": "20G", "keystone": "10G"},
        ),
    ],
)
def test_get_database_storage_dict(
    read_config, snap, many_mysql, clusterdb_configs, manifest, expected_storage
):
    client = Mock()
    read_config.return_value = clusterdb_configs
    manifest = Manifest(**manifest)
    default_storages = get_database_default_storage_dict(many_mysql)
    storages = get_database_storage_dict(client, many_mysql, manifest, default_storages)
    assert storages == expected_storage


# ---------------------------------------------------------------------------
# remove_blocked_apps_from_features
# ---------------------------------------------------------------------------


def test_remove_blocked_apps_from_features_active_app_excluded():
    jhelper = Mock()
    app_mock = Mock()
    app_mock.app_status.current = "active"
    jhelper.get_application.return_value = app_mock
    result = remove_blocked_apps_from_features(jhelper, "test-model")
    assert result == []


def test_remove_blocked_apps_from_features_blocked_app_included():
    jhelper = Mock()
    app_mock = Mock()
    app_mock.app_status.current = "blocked"
    jhelper.get_application.return_value = app_mock
    result = remove_blocked_apps_from_features(jhelper, "test-model")
    assert "barbican" in result
    assert "vault" in result


def test_remove_blocked_apps_from_features_missing_app_skipped():
    jhelper = Mock()
    jhelper.get_application.side_effect = ApplicationNotFoundException("not found")
    result = remove_blocked_apps_from_features(jhelper, "test-model")
    assert result == []


def test_remove_blocked_apps_from_features_mixed():
    jhelper = Mock()
    active_app = Mock()
    active_app.app_status.current = "active"
    blocked_app = Mock()
    blocked_app.app_status.current = "blocked"

    def _get_app(name, model):
        if name == "barbican":
            return blocked_app
        return active_app

    jhelper.get_application.side_effect = _get_app
    result = remove_blocked_apps_from_features(jhelper, "test-model")
    assert result == ["barbican"]


# ---------------------------------------------------------------------------
# remove_blocked_apps_from_role
# ---------------------------------------------------------------------------


def test_remove_blocked_apps_from_role_no_special_role():
    result = remove_blocked_apps_from_role(
        external_keystone_model=None,
        is_region_controller=False,
    )
    assert result == []


def test_remove_blocked_apps_from_role_external_keystone():
    result = remove_blocked_apps_from_role(
        external_keystone_model="some-model",
        is_region_controller=False,
    )
    assert "keystone" in result
    assert "horizon" in result


def test_remove_blocked_apps_from_role_region_controller():
    result = remove_blocked_apps_from_role(
        external_keystone_model=None,
        is_region_controller=True,
    )
    assert "nova" in result
    assert "glance" in result
    assert "neutron" in result
    assert "placement" in result


def test_remove_blocked_apps_from_role_both():
    result = remove_blocked_apps_from_role(
        external_keystone_model="some-model",
        is_region_controller=True,
    )
    # external keystone group
    assert "keystone" in result
    assert "horizon" in result
    # region controller group
    assert "nova" in result
    assert "glance" in result


# ---------------------------------------------------------------------------
# get_rabbitmq_storage_tfvars
# ---------------------------------------------------------------------------


class TestGetRabbitmqStorageTfvars:
    def test_new_deployment_gets_default(self, read_config, snap):
        """New deployment (no DB entries) should get the default 4G storage."""
        client = Mock()
        read_config.side_effect = ConfigItemNotFoundException("not found")
        manifest = Manifest()

        result = get_rabbitmq_storage_tfvars(client, manifest)

        assert result == {
            "rabbitmq-storage": {"rabbitmq-data": DEFAULT_RABBITMQ_STORAGE}
        }

    def test_existing_deployment_no_change(self, read_config, snap):
        """Existing deployment without rabbitmq storage should not get a default."""
        client = Mock()

        def _read_config_side_effect(_client, key):
            if key == CONFIG_KEY:
                return {"some": "data"}
            raise ConfigItemNotFoundException(f"{key} not found")

        read_config.side_effect = _read_config_side_effect
        manifest = Manifest()

        result = get_rabbitmq_storage_tfvars(client, manifest)

        assert result == {}

    def test_db_value_preserved(self, read_config, snap):
        """Previously persisted storage value should be used."""
        client = Mock()

        def _read_config_side_effect(_client, key):
            if key == RABBITMQ_STORAGE_KEY:
                return {"rabbitmq-data": "2G"}
            raise ConfigItemNotFoundException(f"{key} not found")

        read_config.side_effect = _read_config_side_effect
        manifest = Manifest()

        result = get_rabbitmq_storage_tfvars(client, manifest)

        assert result == {"rabbitmq-storage": {"rabbitmq-data": "2G"}}

    def test_manifest_does_not_override_db(self, read_config, snap):
        """Manifest storage value cannot override persisted DB value."""
        client = Mock()

        def _read_config_side_effect(_client, key):
            if key == RABBITMQ_STORAGE_KEY:
                return {"rabbitmq-data": "2G"}
            raise ConfigItemNotFoundException(f"{key} not found")

        read_config.side_effect = _read_config_side_effect
        manifest = Manifest(
            **{
                "core": {
                    "software": {
                        "charms": {"rabbitmq-k8s": {"storage": {"rabbitmq-data": "8G"}}}
                    }
                }
            }
        )

        result = get_rabbitmq_storage_tfvars(client, manifest)

        assert result == {"rabbitmq-storage": {"rabbitmq-data": "2G"}}

    def test_manifest_on_new_deployment(self, read_config, snap):
        """Manifest storage on new deployment should be used."""
        client = Mock()
        read_config.side_effect = ConfigItemNotFoundException("not found")
        manifest = Manifest(
            **{
                "core": {
                    "software": {
                        "charms": {"rabbitmq-k8s": {"storage": {"rabbitmq-data": "8G"}}}
                    }
                }
            }
        )

        result = get_rabbitmq_storage_tfvars(client, manifest)

        assert result == {"rabbitmq-storage": {"rabbitmq-data": "8G"}}

    def test_manifest_on_existing_deployment_ignored(self, read_config, snap):
        """Manifest storage on existing deployment without prior value is ignored."""
        client = Mock()

        def _read_config_side_effect(_client, key):
            if key == CONFIG_KEY:
                return {"some": "data"}
            raise ConfigItemNotFoundException(f"{key} not found")

        read_config.side_effect = _read_config_side_effect
        manifest = Manifest(
            **{
                "core": {
                    "software": {
                        "charms": {"rabbitmq-k8s": {"storage": {"rabbitmq-data": "8G"}}}
                    }
                }
            }
        )

        result = get_rabbitmq_storage_tfvars(client, manifest)

        assert result == {}


# ---------------------------------------------------------------------------
# load_stored_tfvars
# ---------------------------------------------------------------------------


class TestLoadStoredTfvars:
    def test_no_config_found(self, manifest_read_config, snap):
        """Returns empty dict when no config keys exist."""
        client = Mock()
        manifest_read_config.side_effect = ConfigItemNotFoundException("not found")

        result = load_stored_tfvars(client, [CONFIG_KEY])

        assert result == {}

    def test_single_key(self, manifest_read_config, snap):
        """Loads tfvars from a single config key."""
        client = Mock()
        manifest_read_config.return_value = {
            "rabbitmq-storage": {"rabbitmq-data": "4G"},
            "_computed_keys": ["rabbitmq-storage"],
        }

        result = load_stored_tfvars(client, [CONFIG_KEY])

        assert result == {"rabbitmq-storage": {"rabbitmq-data": "4G"}}
        assert "_computed_keys" not in result

    def test_extra_key_adds_new_subkeys(self, manifest_read_config, snap):
        """Extra config key contributes new sub-keys only."""
        client = Mock()

        def _side_effect(_client, key):
            if key == CONFIG_KEY:
                return {"mysql-storage-map": {"nova": {"database": "10G"}}}
            if key == "TerraformVarsDns":
                return {
                    "mysql-storage-map": {
                        "nova": {"database": "10G"},
                        "designate": {"database": "1G"},
                    }
                }
            raise ConfigItemNotFoundException(f"{key} not found")

        manifest_read_config.side_effect = _side_effect

        result = load_stored_tfvars(client, [CONFIG_KEY, "TerraformVarsDns"])

        assert result == {
            "mysql-storage-map": {
                "nova": {"database": "10G"},
                "designate": {"database": "1G"},
            }
        }

    def test_canonical_key_preferred(self, manifest_read_config, snap):
        """CONFIG_KEY (first) values are not overwritten by extra keys."""
        client = Mock()

        def _side_effect(_client, key):
            if key == CONFIG_KEY:
                return {"mysql-storage-map": {"nova": {"database": "10G"}}}
            if key == "TerraformVarsDns":
                return {"mysql-storage-map": {"nova": {"database": "99G"}}}
            raise ConfigItemNotFoundException(f"{key} not found")

        manifest_read_config.side_effect = _side_effect

        result = load_stored_tfvars(client, [CONFIG_KEY, "TerraformVarsDns"])

        assert result["mysql-storage-map"]["nova"] == {"database": "10G"}


class TestUpdateOpenStackModelConfigStep:
    @pytest.fixture
    def tfhelper(self):
        return Mock()

    @pytest.fixture
    def manifest(self):
        manifest = Mock()
        manifest.core.software.juju.bootstrap_model_configs.get.return_value = {}
        return manifest

    @pytest.fixture
    def deployment(self):
        dep = Mock()
        dep.get_proxy_settings.return_value = {}
        return dep

    def test_run_merges_model_config_onto_db_config(
        self, tfhelper, manifest, deployment, step_context, snap_patch, snap_mock
    ):
        """model_config passed to constructor is merged on top of the DB config."""
        snap_mock().config.get.return_value = "k8s"
        db_config = {"workload-storage": "ceph-xfs", "juju-http-proxy": ""}
        extra_config = {"juju-http-proxy": "http://proxy:3128"}

        with (
            patch("sunbeam.steps.openstack.read_config", return_value=db_config),
            patch("sunbeam.steps.openstack.update_config") as mock_update,
        ):
            step = UpdateOpenStackModelConfigStep(
                deployment, tfhelper, manifest, extra_config
            )
            result = step.run(step_context)

        assert result.result_type == ResultType.COMPLETED
        saved = mock_update.call_args[0][2]
        assert saved["workload-storage"] == "ceph-xfs"
        assert saved["juju-http-proxy"] == "http://proxy:3128"

    def test_run_saves_updated_config_to_db(
        self, tfhelper, manifest, deployment, step_context, snap_patch, snap_mock
    ):
        """Updated final_config is persisted back to OPENSTACK_MODEL_CONFIG_KEY."""
        snap_mock().config.get.return_value = "k8s"
        db_config = {"workload-storage": "ceph-xfs"}

        with (
            patch("sunbeam.steps.openstack.read_config", return_value=db_config),
            patch("sunbeam.steps.openstack.update_config") as mock_update,
        ):
            step = UpdateOpenStackModelConfigStep(deployment, tfhelper, manifest)
            step.run(step_context)

        mock_update.assert_called_once_with(
            deployment.get_client(),
            OPENSTACK_MODEL_CONFIG_KEY,
            {"workload-storage": "ceph-xfs"},
        )

    def test_run_tf_apply_failed(
        self, tfhelper, manifest, deployment, step_context, snap_patch, snap_mock
    ):
        """Returns FAILED result when terraform raises TerraformException."""
        snap_mock().config.get.return_value = "k8s"
        tfhelper.update_tfvars_and_apply_tf.side_effect = TerraformException(
            "apply failed"
        )

        with (
            patch("sunbeam.steps.openstack.read_config", return_value={}),
            patch("sunbeam.steps.openstack.update_config"),
        ):
            step = UpdateOpenStackModelConfigStep(deployment, tfhelper, manifest)
            result = step.run(step_context)

        assert result.result_type == ResultType.FAILED
        assert "apply failed" in result.message

    def test_run_backward_compat_key_absent_builds_baseline(
        self, tfhelper, manifest, deployment, step_context, snap_patch, snap_mock
    ):
        """Backward compat: when OPENSTACK_MODEL_CONFIG_KEY is absent, baseline.

        Baseline is built from bootstrap_model_configs + proxy settings
        + workload-storage.
        """
        snap_mock().config.get.return_value = "k8s"
        manifest.core.software.juju.bootstrap_model_configs.get.return_value = {
            "logging-config": "<root>=DEBUG"
        }
        deployment.get_proxy_settings.return_value = {"HTTP_PROXY": "http://p:3128"}

        with (
            patch(
                "sunbeam.steps.openstack.read_config",
                side_effect=ConfigItemNotFoundException("absent"),
            ),
            patch("sunbeam.steps.openstack.update_config") as mock_update,
        ):
            step = UpdateOpenStackModelConfigStep(deployment, tfhelper, manifest)
            result = step.run(step_context)

        assert result.result_type == ResultType.COMPLETED
        saved = mock_update.call_args[0][2]
        assert saved["logging-config"] == "<root>=DEBUG"
        assert saved["juju-http-proxy"] == "http://p:3128"
        assert "workload-storage" in saved

    def test_run_backward_compat_no_proxy(
        self, tfhelper, manifest, deployment, step_context, snap_patch, snap_mock
    ):
        """Backward compat: empty proxy settings are handled gracefully."""
        snap_mock().config.get.return_value = "k8s"
        deployment.get_proxy_settings.return_value = {}

        with (
            patch(
                "sunbeam.steps.openstack.read_config",
                side_effect=ConfigItemNotFoundException("absent"),
            ),
            patch("sunbeam.steps.openstack.update_config"),
        ):
            step = UpdateOpenStackModelConfigStep(deployment, tfhelper, manifest)
            result = step.run(step_context)

        assert result.result_type == ResultType.COMPLETED

    def test_is_skip_plan_not_applied(
        self, tfhelper, manifest, deployment, step_context, snap_patch, snap_mock
    ):
        """is_skip returns SKIPPED when the openstack plan was never applied.

        TerraformVarsOpenstack only exists after DeployControlPlaneStep ran.
        On bootstrapped-but-not-deployed clusters, running the step would
        write a partial TerraformVarsOpenstack entry and break fresh-deployment
        detection in cluster deploy.
        """
        with patch(
            "sunbeam.steps.openstack.read_config",
            side_effect=ConfigItemNotFoundException("absent"),
        ):
            step = UpdateOpenStackModelConfigStep(deployment, tfhelper, manifest)
            result = step.is_skip(step_context)

        assert result.result_type == ResultType.SKIPPED
        assert "not applied yet" in result.message

    def test_is_skip_plan_applied(
        self, tfhelper, manifest, deployment, step_context, snap_patch, snap_mock
    ):
        """is_skip returns COMPLETED when TerraformVarsOpenstack exists."""
        with patch(
            "sunbeam.steps.openstack.read_config",
            return_value={"config": {}},
        ):
            step = UpdateOpenStackModelConfigStep(deployment, tfhelper, manifest)
            result = step.is_skip(step_context)

        assert result.result_type == ResultType.COMPLETED

    def test_is_skip_plan_not_applied_does_not_run_tf(
        self, tfhelper, manifest, deployment, step_context, snap_patch, snap_mock
    ):
        """When skipped, terraform must not be touched at all."""
        with patch(
            "sunbeam.steps.openstack.read_config",
            side_effect=ConfigItemNotFoundException("absent"),
        ):
            step = UpdateOpenStackModelConfigStep(deployment, tfhelper, manifest)
            result = step.is_skip(step_context)

        assert result.result_type == ResultType.SKIPPED
        tfhelper.update_tfvars_and_apply_tf.assert_not_called()


class TestDeployControlPlaneStepModelConfigPersisted:
    """Verifies that DeployControlPlaneStep persists model config to the DB."""

    def test_run_saves_model_config_to_db(
        self,
        deployment_with_client,
        basic_tfhelper,
        basic_jhelper,
        basic_manifest,
        config_mock,
        snap_patch,
        snap_mock,
        step_context,
    ):
        """Verify OPENSTACK_MODEL_CONFIG_KEY is written to DB.

        Checks that DeployControlPlaneStep.run() persists the key.
        """
        snap_mock().config.get.return_value = "k8s"
        basic_jhelper.get_application_names.return_value = []
        deployment_with_client.get_ovn_manager().get_control_plane_tfvars.return_value = {}

        step = DeployControlPlaneStep(
            deployment_with_client,
            basic_tfhelper,
            basic_jhelper,
            basic_manifest,
            TOPOLOGY,
            MODEL,
        )

        with patch("sunbeam.steps.openstack.update_config") as mock_update:
            step.run(step_context)

        saved_keys = [call[0][1] for call in mock_update.call_args_list]
        assert OPENSTACK_MODEL_CONFIG_KEY in saved_keys
        model_config_call = next(
            c
            for c in mock_update.call_args_list
            if c[0][1] == OPENSTACK_MODEL_CONFIG_KEY
        )
        saved_config = model_config_call[0][2]
        assert "workload-storage" in saved_config

    def test_missing_extra_key_ignored(self, manifest_read_config, snap):
        """Missing extra config keys are silently skipped."""
        client = Mock()

        def _side_effect(_client, key):
            if key == CONFIG_KEY:
                return {"rabbitmq-storage": {"rabbitmq-data": "4G"}}
            raise ConfigItemNotFoundException(f"{key} not found")

        manifest_read_config.side_effect = _side_effect

        result = load_stored_tfvars(client, [CONFIG_KEY, "NonExistent"])

        assert result == {"rabbitmq-storage": {"rabbitmq-data": "4G"}}

    def test_non_dict_stored_value_kept(self, manifest_read_config, snap):
        """Non-dict stored values are kept as-is (no merge attempted)."""
        client = Mock()
        manifest_read_config.return_value = {
            "rabbitmq-storage": "corrupted-string",
        }

        result = load_stored_tfvars(client, [CONFIG_KEY])

        assert result == {"rabbitmq-storage": "corrupted-string"}


# ---------------------------------------------------------------------------
# Manifest.find_charm
# ---------------------------------------------------------------------------


class TestGetCharmManifest:
    def test_found_in_core(self, snap):
        """Charm found in core section."""
        manifest = Manifest(
            **{
                "core": {
                    "software": {
                        "charms": {"rabbitmq-k8s": {"storage": {"rabbitmq-data": "4G"}}}
                    }
                }
            }
        )

        result = manifest.find_charm("rabbitmq-k8s")

        assert result is not None
        assert result.model_extra["storage"] == {"rabbitmq-data": "4G"}

    def test_fallback_to_feature(self, snap):
        """Charm not in core falls back to feature sections."""
        manifest = Manifest(
            **{
                "core": {"software": {"charms": {}}},
                "features": {
                    "dns": {
                        "software": {
                            "charms": {
                                "rabbitmq-k8s": {"storage": {"rabbitmq-data": "8G"}}
                            }
                        }
                    }
                },
            }
        )

        result = manifest.find_charm("rabbitmq-k8s")

        assert result is not None
        assert result.model_extra["storage"] == {"rabbitmq-data": "8G"}

    def test_not_found(self, snap):
        """Returns None when charm is not in core or any feature."""
        manifest = Manifest()

        result = manifest.find_charm("nonexistent-k8s")

        assert result is None

    def test_core_preferred_over_feature(self, snap):
        """Core section is used even if feature also defines the charm."""
        manifest = Manifest(
            **{
                "core": {
                    "software": {
                        "charms": {"rabbitmq-k8s": {"storage": {"rabbitmq-data": "4G"}}}
                    }
                },
                "features": {
                    "dns": {
                        "software": {
                            "charms": {
                                "rabbitmq-k8s": {"storage": {"rabbitmq-data": "99G"}}
                            }
                        }
                    }
                },
            }
        )

        result = manifest.find_charm("rabbitmq-k8s")

        assert result is not None
        assert result.model_extra["storage"] == {"rabbitmq-data": "4G"}


# ---------------------------------------------------------------------------
# check_storage_modifications_in_manifest
# ---------------------------------------------------------------------------

TFVAR_MAP_WITH_STORAGE = {
    "charms": {
        "mysql-k8s": {
            "channel": "mysql-channel",
            "storage": "mysql-storage",
            "storage-map": "mysql-storage-map",
        },
        "rabbitmq-k8s": {
            "channel": "rabbitmq-channel",
            "storage": "rabbitmq-storage",
        },
        "glance-k8s": {
            "channel": "glance-channel",
            "storage": "glance-storage",
        },
    },
}


class TestCheckStorageModificationsInManifest:
    def test_no_stored_config(self, manifest_read_config, snap):
        """No previous deployment means no modifications."""
        client = Mock()
        manifest_read_config.side_effect = ConfigItemNotFoundException("not found")
        manifest = Manifest(
            **{
                "core": {
                    "software": {
                        "charms": {"rabbitmq-k8s": {"storage": {"rabbitmq-data": "8G"}}}
                    }
                }
            }
        )

        result = check_storage_modifications_in_manifest(
            client, manifest, TFVAR_MAP_WITH_STORAGE, CONFIG_KEY
        )

        assert result == []

    def test_no_manifest_storage(self, manifest_read_config, snap):
        """No storage in manifest means no modifications."""
        client = Mock()
        manifest_read_config.return_value = {
            "rabbitmq-storage": {"rabbitmq-data": "4G"},
        }
        manifest = Manifest()

        result = check_storage_modifications_in_manifest(
            client, manifest, TFVAR_MAP_WITH_STORAGE, CONFIG_KEY
        )

        assert result == []

    def test_matching_values(self, manifest_read_config, snap):
        """Manifest matches stored values — no modification."""
        client = Mock()
        manifest_read_config.return_value = {
            "rabbitmq-storage": {"rabbitmq-data": "4G"},
            "mysql-storage": {"database": "20G"},
        }
        manifest = Manifest(
            **{
                "core": {
                    "software": {
                        "charms": {
                            "rabbitmq-k8s": {"storage": {"rabbitmq-data": "4G"}},
                            "mysql-k8s": {"storage": {"database": "20G"}},
                        }
                    }
                }
            }
        )

        result = check_storage_modifications_in_manifest(
            client, manifest, TFVAR_MAP_WITH_STORAGE, CONFIG_KEY
        )

        assert result == []

    def test_modified_storage_detected(self, manifest_read_config, snap):
        """Changed storage value is detected."""
        client = Mock()
        manifest_read_config.return_value = {
            "rabbitmq-storage": {"rabbitmq-data": "4G"},
        }
        manifest = Manifest(
            **{
                "core": {
                    "software": {
                        "charms": {"rabbitmq-k8s": {"storage": {"rabbitmq-data": "8G"}}}
                    }
                }
            }
        )

        result = check_storage_modifications_in_manifest(
            client, manifest, TFVAR_MAP_WITH_STORAGE, CONFIG_KEY
        )

        assert result == ["rabbitmq-storage"]

    def test_modified_storage_map_detected(self, manifest_read_config, snap):
        """Changed storage-map entry is detected."""
        client = Mock()
        manifest_read_config.return_value = {
            "mysql-storage-map": {
                "nova": {"database": "10G"},
                "cinder": {"database": "1G"},
            },
        }
        manifest = Manifest(
            **{
                "core": {
                    "software": {
                        "charms": {
                            "mysql-k8s": {
                                "storage-map": {
                                    "nova": {"database": "20G"},
                                    "cinder": {"database": "1G"},
                                }
                            }
                        }
                    }
                }
            }
        )

        result = check_storage_modifications_in_manifest(
            client, manifest, TFVAR_MAP_WITH_STORAGE, CONFIG_KEY
        )

        assert result == ["mysql-storage-map"]

    def test_new_service_in_storage_map_allowed(self, manifest_read_config, snap):
        """Adding a new service to storage-map is allowed."""
        client = Mock()
        manifest_read_config.return_value = {
            "mysql-storage-map": {"nova": {"database": "10G"}},
        }
        manifest = Manifest(
            **{
                "core": {
                    "software": {
                        "charms": {
                            "mysql-k8s": {
                                "storage-map": {
                                    "nova": {"database": "10G"},
                                    "cinder": {"database": "1G"},
                                }
                            }
                        }
                    }
                }
            }
        )

        result = check_storage_modifications_in_manifest(
            client, manifest, TFVAR_MAP_WITH_STORAGE, CONFIG_KEY
        )

        assert result == []

    def test_multiple_charms_modified(self, manifest_read_config, snap):
        """Modifications across multiple charms are all reported."""
        client = Mock()
        manifest_read_config.return_value = {
            "rabbitmq-storage": {"rabbitmq-data": "4G"},
            "mysql-storage": {"database": "20G"},
        }
        manifest = Manifest(
            **{
                "core": {
                    "software": {
                        "charms": {
                            "rabbitmq-k8s": {"storage": {"rabbitmq-data": "8G"}},
                            "mysql-k8s": {"storage": {"database": "40G"}},
                        }
                    }
                }
            }
        )

        result = check_storage_modifications_in_manifest(
            client, manifest, TFVAR_MAP_WITH_STORAGE, CONFIG_KEY
        )

        assert "rabbitmq-storage" in result
        assert "mysql-storage" in result

    def test_first_time_storage_allowed(self, manifest_read_config, snap):
        """Charm with no stored storage allows manifest value."""
        client = Mock()
        manifest_read_config.return_value = {
            "mysql-storage": {"database": "20G"},
        }
        manifest = Manifest(
            **{
                "core": {
                    "software": {
                        "charms": {"rabbitmq-k8s": {"storage": {"rabbitmq-data": "8G"}}}
                    }
                }
            }
        )

        result = check_storage_modifications_in_manifest(
            client, manifest, TFVAR_MAP_WITH_STORAGE, CONFIG_KEY
        )

        assert result == []

    def test_non_dict_manifest_storage_ignored(self, manifest_read_config, snap):
        """Non-dict storage value in manifest is silently skipped."""
        client = Mock()
        manifest_read_config.return_value = {
            "rabbitmq-storage": {"rabbitmq-data": "4G"},
        }
        manifest = Manifest(
            **{
                "core": {
                    "software": {"charms": {"rabbitmq-k8s": {"storage": "not-a-dict"}}}
                }
            }
        )

        result = check_storage_modifications_in_manifest(
            client, manifest, TFVAR_MAP_WITH_STORAGE, CONFIG_KEY
        )

        assert result == []

    def test_non_dict_stored_value_ignored(self, manifest_read_config, snap):
        """Non-dict stored value for a storage key does not crash."""
        client = Mock()
        manifest_read_config.return_value = {
            "rabbitmq-storage": "corrupted-string-value",
        }
        manifest = Manifest(
            **{
                "core": {
                    "software": {
                        "charms": {"rabbitmq-k8s": {"storage": {"rabbitmq-data": "8G"}}}
                    }
                }
            }
        )

        result = check_storage_modifications_in_manifest(
            client, manifest, TFVAR_MAP_WITH_STORAGE, CONFIG_KEY
        )

        assert result == []

    def test_both_storage_and_storage_map_modified(self, manifest_read_config, snap):
        """Both storage and storage-map on same charm are reported."""
        client = Mock()
        manifest_read_config.return_value = {
            "mysql-storage": {"database": "20G"},
            "mysql-storage-map": {"nova": {"database": "10G"}},
        }
        manifest = Manifest(
            **{
                "core": {
                    "software": {
                        "charms": {
                            "mysql-k8s": {
                                "storage": {"database": "40G"},
                                "storage-map": {"nova": {"database": "20G"}},
                            }
                        }
                    }
                }
            }
        )

        result = check_storage_modifications_in_manifest(
            client, manifest, TFVAR_MAP_WITH_STORAGE, CONFIG_KEY
        )

        assert "mysql-storage" in result
        assert "mysql-storage-map" in result

    def test_charm_not_in_manifest(self, manifest_read_config, snap):
        """Charms in tfvar_map but absent from manifest cause no issues."""
        client = Mock()
        manifest_read_config.return_value = {
            "rabbitmq-storage": {"rabbitmq-data": "4G"},
            "mysql-storage": {"database": "20G"},
            "glance-storage": {"local-data": "50G"},
        }
        manifest = Manifest()

        result = check_storage_modifications_in_manifest(
            client, manifest, TFVAR_MAP_WITH_STORAGE, CONFIG_KEY
        )

        assert result == []


class TestValidateInfraAppsStep:
    """Tests for the INFRA_APPS validation gate."""

    @pytest.fixture
    def client(self):
        return Mock()

    @pytest.fixture
    def tfhelper(self):
        return Mock()

    @pytest.fixture
    def manifest(self):
        return Mock()

    @pytest.fixture
    def step(self, client, tfhelper, manifest):
        return ValidateInfraAppsStep(client, tfhelper, manifest)

    def test_run_clean_proceeds(self, step, client, tfhelper, step_context):
        """No INFRA_APP drift means we are good to go."""
        tfhelper.plan_resource_changes.return_value = {
            "juju_application.keystone": {
                "actions": ["update"],
                "type": "juju_application",
                "before": None,
                "after": {
                    "name": "keystone",
                    "charm": [{"name": "keystone-k8s", "channel": "2026.1/edge"}],
                },
            }
        }

        result = step.run(step_context)

        tfhelper.update_tfvars.assert_called_once_with(
            client, step.manifest, tfvar_config=CONFIG_KEY, persist=False
        )
        assert result.result_type == ResultType.COMPLETED

    def test_run_pending_traefik_change_fails(self, step, tfhelper, step_context):
        """A pending traefik channel change fails with the subcommand hint."""
        tfhelper.plan_resource_changes.return_value = {
            "juju_application.traefik": {
                "actions": ["update"],
                "type": "juju_application",
                "before": {
                    "name": "traefik",
                    "charm": [
                        {
                            "name": "traefik-k8s",
                            "channel": "latest/stable",
                            "revision": 418,
                        }
                    ],
                },
                "after": {
                    "name": "traefik",
                    "charm": [{"name": "traefik-k8s", "channel": "latest/candidate"}],
                },
            }
        }

        result = step.run(step_context)

        assert result.result_type == ResultType.FAILED
        assert "sunbeam cluster refresh ingress" in result.message
        assert "latest/stable -> latest/candidate" in result.message

    def test_run_pending_mysql_router_in_module_fails(
        self, step, tfhelper, step_context
    ):
        """mysql-router apps live inside terraform modules but are gated."""
        tfhelper.plan_resource_changes.return_value = {
            'module.single-mysql.juju_application.mysql-router["keystone"]': {
                "actions": ["update"],
                "type": "juju_application",
                "before": {
                    "name": "keystone-mysql-router",
                    "charm": [
                        {
                            "name": "mysql-router-k8s",
                            "channel": "8.0/stable",
                            "revision": 916,
                        }
                    ],
                },
                "after": {
                    "name": "keystone-mysql-router",
                    "charm": [{"name": "mysql-router-k8s", "channel": "8.0/candidate"}],
                },
            }
        }

        result = step.run(step_context)

        assert result.result_type == ResultType.FAILED
        assert "sunbeam cluster refresh mysql" in result.message
        assert "keystone-mysql-router" in result.message

    def test_run_same_channel_config_change_proceeds(
        self, step, tfhelper, step_context
    ):
        """Config-only INFRA_APP changes (same channel/revision) pass."""
        tfhelper.plan_resource_changes.return_value = {
            "juju_application.vault": {
                "actions": ["update"],
                "type": "juju_application",
                "before": {
                    "name": "vault",
                    "charm": [
                        {"name": "vault-k8s", "channel": "2.0/stable", "revision": 565}
                    ],
                    "config": {"a": "old"},
                },
                "after": {
                    "name": "vault",
                    "charm": [
                        {"name": "vault-k8s", "channel": "2.0/stable", "revision": 565}
                    ],
                    "config": {"a": "new"},
                },
            }
        }

        result = step.run(step_context)

        assert result.result_type == ResultType.COMPLETED

    def test_run_terraform_plan_error_fails(self, step, tfhelper, step_context):
        tfhelper.plan_resource_changes.side_effect = TerraformException("boom")

        result = step.run(step_context)

        assert result.result_type == ResultType.FAILED
        assert result.message == "boom"

    def test_run_retries_on_state_lock(self, step, tfhelper, step_context):
        """State lock contention is retried instead of failing the command."""
        import tenacity

        from sunbeam.core.terraform import TerraformStateLockedException

        tfhelper.plan_resource_changes.side_effect = TerraformStateLockedException(
            "state is locked"
        )
        # Bound the retry loop for the unit test: instant sleeps and a
        # small attempt cap instead of the real 60s/300s policy.
        step.run.retry.wait = tenacity.wait_fixed(0)
        step.run.retry.sleep = lambda secs: None
        step.run.retry.stop = tenacity.stop_after_attempt(2)

        result = step.run(step_context)

        assert result.result_type == ResultType.FAILED
        assert "state is locked" in result.message

    def test_run_does_not_persist_tfvars(self, step, client, tfhelper, step_context):
        """The gate leaves the stored tfvars baseline untouched."""
        tfhelper.plan_resource_changes.return_value = {}

        step.run(step_context)

        tfhelper.update_tfvars.assert_called_once_with(
            client, step.manifest, tfvar_config=CONFIG_KEY, persist=False
        )

    def test_run_without_manifest_plans_stored_tfvars(
        self, client, tfhelper, step_context, mocker
    ):
        """Without a manifest the gate plans the stored tfvars as-is.

        Flows that apply exactly the stored tfvars (e.g. the SSO steps)
        are gated on those, not on a manifest merge their apply never
        performs.
        """
        stored = {"some": "tfvars"}
        mocker.patch("sunbeam.steps.openstack.read_config", return_value=stored)
        tfhelper.plan_resource_changes.return_value = {}
        step = ValidateInfraAppsStep(client, tfhelper)

        step.run(step_context)

        tfhelper.write_tfvars.assert_called_once_with(stored)
        tfhelper.update_tfvars.assert_not_called()

    def test_pending_changes_flat_charm_schema(self, tfhelper):
        """The gate also handles the flat charm schema (provider 1.x)."""
        tfhelper.plan_resource_changes.return_value = {
            "juju_application.mysql": {
                "actions": ["update"],
                "type": "juju_application",
                "before": {
                    "name": "mysql",
                    "charm": "mysql-k8s",
                    "channel": "8.0/stable",
                },
                "after": {"name": "mysql", "charm": "mysql-k8s", "channel": "8.0/edge"},
            }
        }

        pending = pending_infra_app_changes(tfhelper)

        assert len(pending) == 1
        assert "sunbeam cluster refresh mysql" in pending[0]

    def test_pending_changes_ignores_non_application_types(self, tfhelper):
        """Only juju_application resources are considered."""
        tfhelper.plan_resource_changes.return_value = {
            "juju_integration.traefik-public-to-tls-provider": {
                "actions": ["update"],
                "type": "juju_integration",
                "before": None,
                "after": None,
            }
        }

        assert pending_infra_app_changes(tfhelper) == []

    def test_pending_changes_ignores_creates(self, tfhelper):
        """Pending creates are new applications, not drift on existing ones.

        E.g. a first storage node join creating traefik-rgw must not trip
        the guard.
        """
        tfhelper.plan_resource_changes.return_value = {
            "juju_application.traefik-rgw[0]": {
                "actions": ["create"],
                "type": "juju_application",
                "before": None,
                "after": {
                    "name": "traefik-rgw",
                    "charm": [{"name": "traefik-k8s", "channel": "latest/stable"}],
                },
            }
        }

        assert pending_infra_app_changes(tfhelper) == []

    def test_pending_changes_skip_charms_are_skipped(self, tfhelper):
        """Charms the calling flow owns (skip_charms) are not reported."""
        tfhelper.plan_resource_changes.return_value = {
            "juju_application.vault[0]": {
                "actions": ["update"],
                "type": "juju_application",
                "before": {
                    "name": "vault",
                    "charm": [{"name": "vault-k8s", "channel": "1.18/stable"}],
                },
                "after": {
                    "name": "vault",
                    "charm": [{"name": "vault-k8s", "channel": "1.18/candidate"}],
                },
            },
            "juju_application.traefik": {
                "actions": ["update"],
                "type": "juju_application",
                "before": {
                    "name": "traefik",
                    "charm": [{"name": "traefik-k8s", "channel": "latest/stable"}],
                },
                "after": {
                    "name": "traefik",
                    "charm": [{"name": "traefik-k8s", "channel": "latest/candidate"}],
                },
            },
        }

        pending = pending_infra_app_changes(tfhelper, skip_charms={"vault-k8s"})

        # Only the traefik drift is reported; the vault drift is owned by
        # the calling flow (e.g. `sunbeam enable vault`).
        assert len(pending) == 1
        assert "traefik" in pending[0]
        assert "vault" not in pending[0]

    def test_pending_changes_ignores_revision_drift_without_pin(self, tfhelper):
        """Revision drift is not reported when the manifest pins no revision.

        Without a pin the plan's after revision is noise: it reads the
        deployed revision (or a replace's "known after apply") because
        the tfvars carry no revision.  E.g. a forced mysql replace with
        unchanged channel must not point at `sunbeam cluster refresh
        mysql`.
        """
        tfhelper.plan_resource_changes.return_value = {
            "module.single-mysql[0].juju_application.mysql": {
                "actions": ["delete", "create"],
                "type": "juju_application",
                "before": {
                    "name": "mysql",
                    "charm": [
                        {
                            "name": "mysql-k8s",
                            "channel": "8.0/candidate",
                            "revision": 459,
                        }
                    ],
                },
                "after": {
                    "name": "mysql",
                    "charm": [{"name": "mysql-k8s", "channel": "8.0/candidate"}],
                },
            }
        }

        assert pending_infra_app_changes(tfhelper) == []

    def test_pending_changes_pinned_revision_drift_fails(self, tfhelper):
        """A manifest-pinned revision the plan would change is reported."""
        tfhelper.plan_resource_changes.return_value = {
            "module.single-mysql[0].juju_application.mysql": {
                "actions": ["update"],
                "type": "juju_application",
                "before": {
                    "name": "mysql",
                    "charm": [
                        {
                            "name": "mysql-k8s",
                            "channel": "8.0/candidate",
                            "revision": 423,
                        }
                    ],
                },
                "after": {
                    "name": "mysql",
                    "charm": [
                        {
                            "name": "mysql-k8s",
                            "channel": "8.0/candidate",
                            "revision": 459,
                        }
                    ],
                },
            }
        }

        pending = pending_infra_app_changes(tfhelper)

        assert len(pending) == 1
        # A pinned-revision-only drift reports no channel entry.
        assert "channel" not in pending[0]
        assert "revision 423 -> 459" in pending[0]
        assert "sunbeam cluster refresh mysql" in pending[0]

    def test_pending_changes_channel_only_drift_reports_no_revision(self, tfhelper):
        """Channel drift with no manifest revision pin reports no revision entry."""
        tfhelper.plan_resource_changes.return_value = {
            "module.single-mysql[0].juju_application.mysql": {
                "actions": ["update"],
                "type": "juju_application",
                "before": {
                    "name": "mysql",
                    "charm": [{"name": "mysql-k8s", "channel": "8.0/candidate"}],
                },
                "after": {
                    "name": "mysql",
                    "charm": [{"name": "mysql-k8s", "channel": "8.0/stable"}],
                },
            }
        }

        pending = pending_infra_app_changes(tfhelper)

        assert len(pending) == 1
        assert "revision" not in pending[0]
        assert "8.0/candidate -> 8.0/stable" in pending[0]

    def test_pending_changes_channel_and_revision_drift_reported(self, tfhelper):
        """Both channel and pinned revision drift are reported together."""
        tfhelper.plan_resource_changes.return_value = {
            "module.single-mysql[0].juju_application.mysql": {
                "actions": ["update"],
                "type": "juju_application",
                "before": {
                    "name": "mysql",
                    "charm": [
                        {
                            "name": "mysql-k8s",
                            "channel": "8.0/candidate",
                            "revision": 423,
                        }
                    ],
                },
                "after": {
                    "name": "mysql",
                    "charm": [
                        {
                            "name": "mysql-k8s",
                            "channel": "8.0/stable",
                            "revision": 459,
                        }
                    ],
                },
            }
        }

        pending = pending_infra_app_changes(tfhelper)

        assert len(pending) == 1
        assert "channel 8.0/candidate -> 8.0/stable" in pending[0]
        assert "revision 423 -> 459" in pending[0]

    def test_pending_changes_revision_drift_on_replace_reported(self, tfhelper):
        """A pinned revision drift on a delete/create replace is reported."""
        tfhelper.plan_resource_changes.return_value = {
            "module.single-mysql[0].juju_application.mysql": {
                "actions": ["delete", "create"],
                "type": "juju_application",
                "before": {
                    "name": "mysql",
                    "charm": [
                        {
                            "name": "mysql-k8s",
                            "channel": "8.0/candidate",
                            "revision": 423,
                        }
                    ],
                },
                "after": {
                    "name": "mysql",
                    "charm": [
                        {
                            "name": "mysql-k8s",
                            "channel": "8.0/candidate",
                            "revision": 459,
                        }
                    ],
                },
            }
        }

        pending = pending_infra_app_changes(tfhelper)

        assert len(pending) == 1
        assert "channel" not in pending[0]
        assert "revision 423 -> 459" in pending[0]

    def test_run_skips_own_charms(self, client, tfhelper, step_context):
        """ValidateInfraAppsStep completes when only owned charms drift.

        A flow that owns an INFRA_APP charm (e.g. the vault feature
        deploying vault-k8s) passes its own charm's channel changes.
        """
        tfhelper.plan_resource_changes.return_value = {
            "juju_application.vault[0]": {
                "actions": ["update"],
                "type": "juju_application",
                "before": {
                    "name": "vault",
                    "charm": [{"name": "vault-k8s", "channel": "1.18/stable"}],
                },
                "after": {
                    "name": "vault",
                    "charm": [{"name": "vault-k8s", "channel": "1.18/candidate"}],
                },
            }
        }

        step = ValidateInfraAppsStep(
            client, tfhelper, Mock(), skip_charms={"vault-k8s"}
        )
        result = step.run(step_context)

        assert result.result_type == ResultType.COMPLETED


class TestEndpointsConfigurationStepPrompt:
    """Tests for the endpoints prompt-skip fix."""

    def _make_step(self, manifest=None, accept_defaults=False, client=None):
        client = client or Mock()
        step = EndpointsConfigurationStep(
            client=client,
            manifest=manifest,
            accept_defaults=accept_defaults,
        )
        return step

    @patch("sunbeam.steps.openstack.INGRESS_ENDPOINT_TYPES", [])
    @patch("sunbeam.steps.openstack.load_answers")
    @patch("sunbeam.steps.openstack.QuestionBank")
    def test_no_manifest_no_accept_defaults_prompts_interactively(
        self, mock_question_bank, mock_load_answers
    ):
        """With no manifest and no --accept-defaults, should prompt."""
        mock_load_answers.return_value = {}
        mock_bank_instance = mock_question_bank.return_value
        mock_bank_instance.configure.ask.return_value = True

        step = self._make_step(manifest=None, accept_defaults=False)
        step.prompt(console=None)

        mock_bank_instance.configure.ask.assert_called_once()
        assert step.variables["configure"] is True

    @patch("sunbeam.steps.openstack.INGRESS_ENDPOINT_TYPES", [])
    @patch("sunbeam.steps.openstack.load_answers")
    @patch("sunbeam.steps.openstack.QuestionBank")
    def test_manifest_without_endpoints_does_not_prompt(
        self, mock_question_bank, mock_load_answers
    ):
        """Manifest provided and no core.config.endpoints, should not prompt."""
        mock_load_answers.return_value = {}
        mock_bank_instance = mock_question_bank.return_value

        manifest = Mock()
        manifest.core.config.endpoints = None

        step = self._make_step(manifest=manifest, accept_defaults=False)
        step.prompt(console=None)

        mock_bank_instance.configure.ask.assert_not_called()
        assert step.variables["configure"] is False

    @patch("sunbeam.steps.openstack.INGRESS_ENDPOINT_TYPES", [])
    @patch("sunbeam.steps.openstack.load_answers")
    @patch("sunbeam.steps.openstack.QuestionBank")
    def test_manifest_with_endpoints_does_not_prompt_uses_value(
        self, mock_question_bank, mock_load_answers
    ):
        """Manifest provided with core.config.endpoints, should not prompt."""
        mock_load_answers.return_value = {}
        mock_bank_instance = mock_question_bank.return_value

        manifest = Mock()
        manifest.core.config.endpoints.model_dump.return_value = {
            "configure": True,
        }

        step = self._make_step(manifest=manifest, accept_defaults=False)
        step.prompt(console=None)

        mock_bank_instance.configure.ask.assert_not_called()
        assert step.variables["configure"] is True

    @patch("sunbeam.steps.openstack.load_answers")
    @patch("sunbeam.steps.openstack.QuestionBank")
    def test_accept_defaults_does_not_prompt_even_without_manifest(
        self, mock_question_bank, mock_load_answers
    ):
        """--accept-defaults set: should not prompt, regardless of the manifest."""
        mock_load_answers.return_value = {}
        mock_bank_instance = mock_question_bank.return_value

        step = self._make_step(manifest=None, accept_defaults=True)
        step.prompt(console=None)

        mock_bank_instance.configure.ask.assert_not_called()
        assert step.variables["configure"] is False

    @patch("sunbeam.steps.openstack.INGRESS_ENDPOINT_TYPES", [])
    @patch("sunbeam.steps.openstack.load_answers")
    @patch("sunbeam.steps.openstack.QuestionBank")
    def test_accept_defaults_keeps_stored_answer(
        self, mock_question_bank, mock_load_answers
    ):
        """--accept defaults should not overwrite a preview configuration."""
        mock_load_answers.return_value = {"configure": True}
        mock_bank_instance = mock_question_bank.return_value

        step = self._make_step(manifest=None, accept_defaults=True)
        step.prompt(console=None)

        mock_bank_instance.configure.ask.assert_not_called()
        assert step.variables["configure"] is True
