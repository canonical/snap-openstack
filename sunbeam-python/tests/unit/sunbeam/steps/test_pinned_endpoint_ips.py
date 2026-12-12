# SPDX-FileCopyrightText: 2026 - Canonical Ltd
# SPDX-License-Identifier: Apache-2.0

"""Tests for keeping ingress endpoint IPs out of automatic allocation."""

import ipaddress
import json
from unittest.mock import Mock

import pytest
from lightkube.core.exceptions import ApiError
from lightkube.models.core_v1 import (
    LoadBalancerIngress,
    LoadBalancerStatus,
    ServiceSpec,
    ServiceStatus,
)
from lightkube.models.meta_v1 import ObjectMeta
from lightkube.resources import core_v1

from sunbeam.clusterd.service import ConfigItemNotFoundException
from sunbeam.core.common import ResultType, exclude_ips_from_ranges
from sunbeam.core.k8s import (
    METALLB_ALLOCATED_POOL_ANNOTATION,
    PINNED_POOL_SOURCE_LABEL,
    K8SHelper,
)
from sunbeam.core.manifest import Manifest
from sunbeam.core.openstack import get_pinned_endpoint_ips
from sunbeam.core.steps import CreateLoadBalancerIPPoolsStep
from sunbeam.steps.k8s import (
    EnsureL2AdvertisementByHostStep,
    EnsurePinnedEndpointIPPoolsStep,
    exclude_pinned_ips_from_loadbalancer_range,
)
from sunbeam.steps.openstack import OpenStackPatchLoadBalancerServicesIPPoolStep

ip = ipaddress.ip_address
LBPOOL = K8SHelper.get_lightkube_loadbalancer_resource()
L2AD = K8SHelper.get_lightkube_l2_advertisement_resource()
MANAGED = {"app.kubernetes.io/managed-by": "dep"}


def _api_error(code: int) -> ApiError:
    error = ApiError.__new__(ApiError)
    error.status = Mock(code=code)
    return error


@pytest.mark.parametrize(
    "ranges,ips,expected",
    [
        (["10.0.0.10-10.0.0.20"], [ip("10.0.1.1")], ["10.0.0.10-10.0.0.20"]),
        (["10.0.0.10-10.0.0.20"], [ip("10.0.0.10")], ["10.0.0.11-10.0.0.20"]),
        (["10.0.0.10-10.0.0.20"], [ip("10.0.0.20")], ["10.0.0.10-10.0.0.19"]),
        (
            ["10.0.0.10-10.0.0.20"],
            [ip("10.0.0.15"), ip("10.0.0.12")],
            ["10.0.0.10-10.0.0.11", "10.0.0.13-10.0.0.14", "10.0.0.16-10.0.0.20"],
        ),
        (
            ["10.0.0.0/30", "fd00::1-fd00::3"],
            [ip("10.0.0.0"), ip("fd00::2")],
            ["10.0.0.1-10.0.0.3", "fd00::1-fd00::1", "fd00::3-fd00::3"],
        ),
    ],
)
def test_exclude_ips_from_ranges(ranges, ips, expected):
    assert exclude_ips_from_ranges(ranges, ips) == expected


@pytest.mark.parametrize(
    "pinned,expected",
    [
        # untouched, so clouds without pinned IPs keep their config
        ([ip("10.0.2.1")], "10.0.0.10-10.0.0.20,10.0.1.0/28"),
        ([ip("10.0.0.10")], "10.0.0.11-10.0.0.20 10.0.1.0/28"),
    ],
)
def test_exclude_pinned_ips_from_loadbalancer_range(pinned, expected):
    lb_range = "10.0.0.10-10.0.0.20,10.0.1.0/28"
    assert exclude_pinned_ips_from_loadbalancer_range(lb_range, pinned) == expected


def test_get_pinned_endpoint_ips_from_cluster():
    client = Mock()
    client.cluster.get_config.return_value = json.dumps(
        {
            "configure": True,
            "ingress-internal": {"configure_ip": True, "ip": "10.0.0.10"},
            "ingress-public": {"configure_ip": False, "ip": "10.0.0.11"},
        }
    )
    assert get_pinned_endpoint_ips(client) == {"internal": ip("10.0.0.10")}


def test_get_pinned_endpoint_ips_falls_back_to_manifest():
    manifest = Manifest.model_validate(
        {"core": {"config": {"endpoints": {"ingress-internal": {"ip": "10.0.0.10"}}}}}
    )
    client = Mock()
    client.cluster.get_config.side_effect = ConfigItemNotFoundException("missing")
    assert get_pinned_endpoint_ips(client, manifest) == {"internal": ip("10.0.0.10")}


def test_create_lb_pools_excludes_pinned_ips(mocker):
    class _Step(CreateLoadBalancerIPPoolsStep):
        def ippools(self):
            return {"public": ["10.1.0.10-10.1.0.20"]}

    mocker.patch("sunbeam.core.steps.read_config", return_value={})
    mocker.patch("sunbeam.core.steps.l_kubeconfig.KubeConfig")
    mocker.patch("sunbeam.core.steps.l_client.Client")
    mocker.patch(
        "sunbeam.core.steps.get_pinned_endpoint_ips",
        return_value={"public": ip("10.1.0.20")},
    )
    step = _Step(Mock())
    step.handle_lb_pools = Mock()
    assert step.run(Mock()).result_type == ResultType.COMPLETED
    step.handle_lb_pools.assert_called_once_with("public", ["10.1.0.10-10.1.0.19"])


def test_patch_ip_pool_keeps_service_using_pinned_ip(step_context):
    client = Mock()
    client.cluster.list_nodes_by_role.return_value = []
    step = OpenStackPatchLoadBalancerServicesIPPoolStep(client, "public")
    step.kube = Mock()
    step.kube.get.return_value = Mock(
        metadata=Mock(annotations={METALLB_ALLOCATED_POOL_ANNOTATION: "public-pinned"})
    )
    assert step.run(step_context).result_type == ResultType.COMPLETED
    step.kube.apply.assert_not_called()


def test_l2_advertisement_includes_pinned_pool_when_present():
    step = EnsureL2AdvertisementByHostStep(
        Mock(), Mock(), Mock(), "model", Mock(), "internal"
    )
    kube = Mock()
    assert step._get_ip_address_pools(kube) == ["internal", "internal-pinned"]
    kube.get.side_effect = _api_error(404)
    assert step._get_ip_address_pools(kube) == ["internal"]


class FakeKube:
    """In-memory kube client for pools, L2 advertisements and services."""

    def __init__(self, pools, l2_ads, services):
        self.pools = {pool.metadata.name: pool for pool in pools}
        self.l2_ads = l2_ads
        self.services = services
        self.calls: list[str] = []

    def list(self, resource, namespace=None, labels=None):
        if resource is core_v1.Service:
            return self.services
        items = list(self.pools.values()) if resource is LBPOOL else self.l2_ads
        return [
            item
            for item in items
            if (labels or {}).items() <= (item.metadata.labels or {}).items()
        ]

    def get(self, resource, name, namespace=None):
        if name not in self.pools:
            raise _api_error(404)
        return self.pools[name]

    def replace(self, obj):
        self.calls.append(f"replace {obj.metadata.name}")
        self.pools[obj.metadata.name] = obj

    def apply(self, obj, field_manager=None, force=False):
        self.calls.append(f"apply {obj.metadata.name}")
        self.pools[obj.metadata.name] = obj

    def delete(self, resource, name, namespace=None):
        self.calls.append(f"delete {name}")
        del self.pools[name]

    def patch(self, resource, name, obj, namespace=None, patch_type=None):
        self.calls.append(f"patch {name}")
        next(ad for ad in self.l2_ads if ad.metadata.name == name).spec.update(
            obj["spec"]
        )


def _pool(name, addresses, labels=None):
    return LBPOOL(
        metadata=ObjectMeta(name=name, labels=labels), spec={"addresses": addresses}
    )


def _l2_ad(name, pools):
    return L2AD(
        metadata=ObjectMeta(name=name, labels=MANAGED), spec={"ipAddressPools": pools}
    )


def _service(name, lb_ip):
    return core_v1.Service(
        metadata=ObjectMeta(name=name, namespace="openstack"),
        spec=ServiceSpec(type="LoadBalancer"),
        status=ServiceStatus(
            loadBalancer=LoadBalancerStatus(ingress=[LoadBalancerIngress(ip=lb_ip)])
        ),
    )


class TestEnsurePinnedEndpointIPPoolsStep:
    LB_RANGE = "10.0.0.10-10.0.0.20"

    @pytest.fixture
    def kube(self):
        return FakeKube(
            pools=[_pool("internal", [self.LB_RANGE])],
            l2_ads=[_l2_ad("management-node1", ["internal"])],
            services=[_service("rabbitmq-lb", "10.0.0.11")],
        )

    @pytest.fixture
    def jhelper(self, kube):
        config = {"load-balancer-cidrs": self.LB_RANGE}

        def _set_app_config(app, model, new_config):
            config.update(new_config)
            # the k8s charm renders load-balancer-cidrs into its pool
            cidrs = new_config["load-balancer-cidrs"].split()
            kube.pools["internal"].spec["addresses"] = cidrs
            kube.calls.append("set-config")

        return Mock(
            get_app_config=Mock(side_effect=lambda app, model: dict(config)),
            set_app_config=Mock(side_effect=_set_app_config),
        )

    @pytest.fixture
    def make_step(self, mocker, kube, jhelper, step_context):
        def _make(pinned, extra_pool_ranges=None):
            mocker.patch("sunbeam.steps.k8s.get_kube_client", return_value=kube)
            mocker.patch(
                "sunbeam.steps.k8s.get_pinned_endpoint_ips", return_value=pinned
            )
            deployment = Mock(internal_ip_pool="internal")
            deployment.name = "dep"
            step = EnsurePinnedEndpointIPPoolsStep(
                deployment, Mock(), jhelper, "machines"
            )
            step._POOL_UPDATE_INTERVAL = 0
            step.k8s_loadbalancer_range = Mock(return_value=self.LB_RANGE)
            step.extra_pool_ranges = Mock(return_value=extra_pool_ranges or {})
            step.is_skip(step_context)
            return step

        return _make

    def test_skip_without_pinned_ips(self, make_step, step_context):
        assert make_step({}).is_skip(step_context).result_type == ResultType.SKIPPED

    def test_first_address_can_be_pinned(self, make_step, kube, jhelper, step_context):
        step = make_step({"internal": ip("10.0.0.10"), "public": ip("10.0.0.15")})

        assert step.run(step_context).result_type == ResultType.COMPLETED

        jhelper.set_app_config.assert_called_once_with(
            "k8s",
            "machines",
            {"load-balancer-cidrs": "10.0.0.11-10.0.0.14 10.0.0.16-10.0.0.20"},
        )
        pinned_pool = kube.pools["internal-pinned"]
        assert pinned_pool.spec == {
            "addresses": ["10.0.0.10/32", "10.0.0.15/32"],
            "autoAssign": False,
        }
        assert pinned_pool.metadata.labels[PINNED_POOL_SOURCE_LABEL] == "internal"
        assert kube.l2_ads[0].spec["ipAddressPools"] == ["internal", "internal-pinned"]
        # the source pool is shrunk before the pinned pool is created
        assert kube.calls == [
            "set-config",
            "apply internal-pinned",
            "patch management-node1",
        ]

    def test_pinned_ip_used_by_another_service(
        self, make_step, kube, jhelper, step_context
    ):
        result = make_step({"internal": ip("10.0.0.11")}).run(step_context)

        assert result.result_type == ResultType.FAILED
        assert "10.0.0.11" in result.message
        assert "openstack/rabbitmq-lb" in result.message
        assert kube.calls == []

    def test_unpinned_ips_are_given_back(self, make_step, kube, jhelper, step_context):
        kube.pools["internal"].spec["addresses"] = ["10.0.0.11-10.0.0.20"]
        kube.pools["internal-pinned"] = _pool(
            "internal-pinned",
            ["10.0.0.10/32"],
            labels={**MANAGED, PINNED_POOL_SOURCE_LABEL: "internal"},
        )
        kube.l2_ads[0].spec["ipAddressPools"] = ["internal", "internal-pinned"]
        jhelper.get_app_config.side_effect = lambda app, model: {
            "load-balancer-cidrs": "10.0.0.11-10.0.0.20"
        }

        assert make_step({}).run(step_context).result_type == ResultType.COMPLETED

        # the pinned pool is dropped before the source pool grows back
        assert kube.calls[:2] == ["delete internal-pinned", "set-config"]
        # the IP is appended as its own entry, not coalesced back into a
        # contiguous range; harmless for MetalLB
        assert kube.pools["internal"].spec["addresses"] == [
            "10.0.0.11-10.0.0.20",
            "10.0.0.10/32",
        ]
        assert kube.l2_ads[0].spec["ipAddressPools"] == ["internal"]

    def test_sunbeam_managed_pool(self, make_step, kube, jhelper, step_context):
        """A MAAS-style extra pool (public/storage) is reconciled too."""
        kube.pools["public"] = _pool("public", ["10.1.0.10-10.1.0.20"])
        kube.l2_ads.append(_l2_ad("public-node1", ["public"]))
        step = make_step(
            {"public": ip("10.1.0.12")},
            extra_pool_ranges={"public": ["10.1.0.10-10.1.0.20"]},
        )

        assert step.run(step_context).result_type == ResultType.COMPLETED

        jhelper.set_app_config.assert_not_called()
        assert kube.pools["public"].spec["addresses"] == [
            "10.1.0.10-10.1.0.11",
            "10.1.0.13-10.1.0.20",
        ]
        assert kube.pools["public-pinned"].spec["addresses"] == ["10.1.0.12/32"]
        assert kube.l2_ads[1].spec["ipAddressPools"] == ["public", "public-pinned"]

    def test_unrelated_pool_pin_does_not_touch_other_pools(
        self, make_step, kube, jhelper, step_context
    ):
        """Pinning in one pool must not rewrite an unrelated pool's live state.

        Regression test: even if the k8s pool's live range has drifted from
        its classification range (e.g. widened out of band), a pin that
        belongs to a different (e.g. public) pool must not trigger any
        write to the k8s pool.
        """
        kube.pools["internal"].spec["addresses"] = ["10.0.0.10-10.0.0.40"]
        jhelper.get_app_config.side_effect = lambda app, model: {
            "load-balancer-cidrs": "10.0.0.10-10.0.0.40"
        }
        kube.pools["public"] = _pool("public", ["10.1.0.10-10.1.0.20"])
        kube.l2_ads.append(_l2_ad("public-node1", ["public"]))

        step = make_step(
            {"public": ip("10.1.0.12")},
            extra_pool_ranges={"public": ["10.1.0.10-10.1.0.20"]},
        )
        assert step.run(step_context).result_type == ResultType.COMPLETED

        # the k8s pool's live (drifted) range is untouched
        jhelper.set_app_config.assert_not_called()
        assert kube.pools["internal"].spec["addresses"] == ["10.0.0.10-10.0.0.40"]
        # only the public pool and its companion were touched
        assert kube.pools["public"].spec["addresses"] == [
            "10.1.0.10-10.1.0.11",
            "10.1.0.13-10.1.0.20",
        ]

    def test_resumes_after_partial_failure(
        self, make_step, kube, jhelper, step_context
    ):
        """Resuming after a crash between writes completes the handoff."""
        # Simulate the first run's source-pool write having already
        # succeeded, leaving the IP in neither pool.
        kube.pools["internal"].spec["addresses"] = ["10.0.0.11-10.0.0.20"]
        jhelper.get_app_config.side_effect = lambda app, model: {
            "load-balancer-cidrs": "10.0.0.11-10.0.0.20"
        }
        step = make_step({"internal": ip("10.0.0.10")})

        assert step.run(step_context).result_type == ResultType.COMPLETED

        assert kube.pools["internal-pinned"].spec["addresses"] == ["10.0.0.10/32"]
        assert kube.l2_ads[0].spec["ipAddressPools"] == ["internal", "internal-pinned"]
        # the source pool did not need a (redundant) write this time
        jhelper.set_app_config.assert_not_called()

    def test_steady_state_touches_nothing(self, make_step, kube, jhelper, step_context):
        """No pins changed: no write to any pool, Juju config or L2 ad."""
        kube.pools["internal"].spec["addresses"] = ["10.0.0.11-10.0.0.20"]
        kube.pools["internal-pinned"] = _pool(
            "internal-pinned",
            ["10.0.0.10/32"],
            labels={**MANAGED, PINNED_POOL_SOURCE_LABEL: "internal"},
        )
        kube.l2_ads[0].spec["ipAddressPools"] = ["internal", "internal-pinned"]
        jhelper.get_app_config.side_effect = lambda app, model: {
            "load-balancer-cidrs": "10.0.0.11-10.0.0.20"
        }
        step = make_step({"internal": ip("10.0.0.10")})

        assert step.run(step_context).result_type == ResultType.COMPLETED

        jhelper.set_app_config.assert_not_called()
        assert kube.calls == []
