# SPDX-FileCopyrightText: 2023 - Canonical Ltd
# SPDX-License-Identifier: Apache-2.0

import json
import sys
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

import pytest
from requests.exceptions import Timeout

from sunbeam import versions
from sunbeam.clusterd.service import (
    ClusterServiceUnavailableException,
    ConfigItemNotFoundException,
)
from sunbeam.core.common import Result, ResultType, Role, SunbeamException
from sunbeam.core.juju import (
    ActionFailedException,
    ApplicationNotFoundException,
    JujuException,
    JujuWaitException,
)
from sunbeam.core.manifest import CharmManifest
from sunbeam.core.openstack import OPENSTACK_MODEL
from sunbeam.core.terraform import TerraformInitStep
from sunbeam.steps.chrony import DeployChronyClientInfraStep
from sunbeam.steps.cinder_volume import DeployCinderVolumeApplicationStep
from sunbeam.steps.hypervisor import ReapplyHypervisorTerraformPlanStep
from sunbeam.steps.k8s import (
    EnsureCiliumDeviceByHostStep,
    EnsureDefaultL2AdvertisementMutedStep,
    EnsureL2AdvertisementByHostStep,
)
from sunbeam.steps.microovn import DeployMicroOVNApplicationStep
from sunbeam.steps.mysql import MySQLCharmUpgradeStep, MySQLRouterCharmRefreshStep
from sunbeam.steps.openstack import (
    OpenStackPatchLoadBalancerServicesIPPoolStep,
    ValidateInfraAppsStep,
)
from sunbeam.steps.role_distributor import DeployRoleDistributorApplicationStep
from sunbeam.steps.sunbeam_machine import DeploySunbeamMachineApplicationStep
from sunbeam.steps.upgrades.base import UpgradeFeatures
from sunbeam.steps.upgrades.intra_channel import (
    SNAP_APPS_INFRA_MODEL,
    SNAP_APPS_MACHINE_MODEL,
    LatestInChannel,
    LatestInChannelCoordinator,
    MySQLInChannelUpgradeCoordinator,
    ReapplyInfraModelConfigStep,
    RefreshSnapStep,
)
from sunbeam.storage.steps import (
    DeploySpecificCinderVolumeStep,
    ReapplyStorageBackendsStep,
)

_INTRA_CHANNEL = "sunbeam.steps.upgrades.intra_channel"


class TestLatestInChannel:
    def setup_method(self):
        """Set up test fixtures."""
        self.deployment = Mock()
        self.jhelper = Mock()
        self.manifest = Mock()

        # Set up default manifest structure
        self.manifest.find_charm = Mock(return_value=None)

        self.upgrader = LatestInChannel(self.deployment, self.jhelper, self.manifest)

    def test_refresh_apps_no_manifest_entry(self):
        """Test refresh when charm has no manifest entry."""
        # Setup
        apps = {
            "nova": ("nova-k8s", "2024.1/stable", 123),
        }
        model = "openstack"

        # Mock wait methods
        self.jhelper.wait_until_active = Mock()

        # Execute
        result = self.upgrader.refresh_apps(apps, model)

        # Verify charm_refresh was called without channel/revision, trust=False
        self.jhelper.charm_refresh.assert_called_once_with("nova", model, trust=False)
        assert result.result_type == ResultType.COMPLETED

    def test_refresh_apps_with_manifest_channel_and_revision(self):
        """Test refresh when manifest has channel and revision."""
        # Setup
        apps = {
            "nova": ("nova-k8s", "2024.1/stable", 123),
        }
        model = "openstack"

        # Manifest charm with channel and revision
        manifest_charm = Mock()
        manifest_charm.channel = "2024.1/stable"
        manifest_charm.revision = 150
        self.manifest.find_charm.return_value = manifest_charm

        # Mock wait methods
        self.jhelper.wait_until_active = Mock()

        # Execute
        result = self.upgrader.refresh_apps(apps, model)

        # Verify charm_refresh was called with channel and revision, trust=False
        self.jhelper.charm_refresh.assert_called_once_with(
            "nova",
            model,
            channel="2024.1/stable",
            revision=150,
            trust=False,
        )
        assert result.result_type == ResultType.COMPLETED

    def test_refresh_apps_with_manifest_channel_only(self):
        """Test refresh when manifest has only channel (no revision)."""
        # Setup
        apps = {
            "nova": ("nova-k8s", "2024.1/stable", 123),
        }
        model = "openstack"

        # Manifest charm with channel but no revision
        manifest_charm = Mock()
        manifest_charm.channel = "2024.1/stable"
        manifest_charm.revision = None
        self.manifest.find_charm.return_value = manifest_charm

        # Mock wait methods
        self.jhelper.wait_until_active = Mock()

        # Execute
        result = self.upgrader.refresh_apps(apps, model)

        # Verify charm_refresh was called with channel but None revision, trust=False
        self.jhelper.charm_refresh.assert_called_once_with(
            "nova",
            model,
            channel="2024.1/stable",
            revision=None,
            trust=False,
        )
        assert result.result_type == ResultType.COMPLETED

    def test_refresh_apps_multiple_apps_mixed_manifest(self):
        """Test refresh with multiple apps, some in manifest, some not."""
        # Setup
        apps = {
            "nova": ("nova-k8s", "2024.1/stable", 123),
            "neutron": ("neutron-k8s", "2024.1/stable", 456),
            "cinder": ("cinder-k8s", "2024.1/stable", 789),
        }
        model = "openstack"

        # Only nova in manifest
        manifest_charm = Mock()
        manifest_charm.channel = "2024.1/candidate"
        manifest_charm.revision = 200

        self.manifest.find_charm.side_effect = lambda name: (
            manifest_charm if name == "nova-k8s" else None
        )

        # Mock wait methods
        self.jhelper.wait_until_active = Mock()

        # Execute
        result = self.upgrader.refresh_apps(apps, model)

        # Verify charm_refresh was called for all apps
        assert self.jhelper.charm_refresh.call_count == 3

        # Check calls — all non-octavia charms get trust=False
        calls = self.jhelper.charm_refresh.call_args_list
        assert (
            call("nova", model, channel="2024.1/candidate", revision=200, trust=False)
            in calls
        )
        assert call("neutron", model, trust=False) in calls
        assert call("cinder", model, trust=False) in calls

        assert result.result_type == ResultType.COMPLETED

    def test_refresh_apps_octavia_passes_trust_true(self):
        """octavia-k8s is in CHARMS_REQUIRING_TRUST so trust=True must be passed."""
        apps = {
            "octavia": ("octavia-k8s", "2024.1/stable", 157),
        }
        model = "openstack"

        self.jhelper.wait_until_active = Mock()

        result = self.upgrader.refresh_apps(apps, model)

        self.jhelper.charm_refresh.assert_called_once_with("octavia", model, trust=True)
        assert result.result_type == ResultType.COMPLETED

    def test_refresh_apps_octavia_with_manifest_passes_trust_true(self):
        """octavia-k8s with manifest entry still gets trust=True."""
        apps = {
            "octavia": ("octavia-k8s", "2024.1/stable", 157),
        }
        model = "openstack"

        manifest_charm = Mock()
        manifest_charm.channel = "2024.1/beta"
        manifest_charm.revision = 204
        self.manifest.find_charm.return_value = manifest_charm

        self.jhelper.wait_until_active = Mock()

        result = self.upgrader.refresh_apps(apps, model)

        self.jhelper.charm_refresh.assert_called_once_with(
            "octavia",
            model,
            channel="2024.1/beta",
            revision=204,
            trust=True,
        )
        assert result.result_type == ResultType.COMPLETED

    def test_refresh_apps_mixed_trust_and_non_trust_charms(self):
        """Octavia gets trust=True; other charms get trust=False in the same batch."""
        apps = {
            "nova": ("nova-k8s", "2024.1/stable", 123),
            "octavia": ("octavia-k8s", "2024.1/stable", 157),
        }
        model = "openstack"

        self.manifest.find_charm.return_value = None
        self.jhelper.wait_until_active = Mock()

        result = self.upgrader.refresh_apps(apps, model)

        calls = self.jhelper.charm_refresh.call_args_list
        assert call("nova", model, trust=False) in calls
        assert call("octavia", model, trust=True) in calls
        assert result.result_type == ResultType.COMPLETED

    def test_refresh_apps_machine_model(self):
        """Test refresh for machine model apps."""
        # Setup
        apps = {
            "nova-compute": ("nova-compute", "2024.1/stable", 123),
        }
        model = "openstack-machines"

        # Mock wait methods
        self.jhelper.wait_application_ready = Mock()

        # Execute
        result = self.upgrader.refresh_apps(apps, model)

        # Verify charm_refresh was called with trust=False
        self.jhelper.charm_refresh.assert_called_once_with(
            "nova-compute", model, trust=False
        )

        # Verify wait_application_ready was called (not wait_until_active)
        self.jhelper.wait_application_ready.assert_called_once()
        assert result.result_type == ResultType.COMPLETED

    def test_refresh_apps_timeout_k8s_model(self):
        """Test refresh fails when timeout occurs for k8s apps."""
        # Setup
        apps = {
            "nova": ("nova-k8s", "2024.1/stable", 123),
        }
        model = OPENSTACK_MODEL

        # Mock wait to timeout
        self.jhelper.wait_until_desired_status = Mock(
            side_effect=TimeoutError("timed out")
        )

        with patch(f"{_INTRA_CHANNEL}.update_status_background"):
            result = self.upgrader.refresh_apps(apps, model)

        # Verify failed result
        assert result.result_type == ResultType.FAILED
        assert "timed out" in result.message

    def test_refresh_apps_timeout_machine_model(self):
        """Test refresh fails when timeout occurs for machine apps."""
        # Setup
        apps = {
            "nova-compute": ("nova-compute", "2024.1/stable", 123),
        }
        model = "openstack-machines"

        # Mock wait to timeout
        self.jhelper.wait_application_ready = Mock(
            side_effect=TimeoutError("timed out")
        )

        # Execute
        result = self.upgrader.refresh_apps(apps, model)

        # Verify failed result
        assert result.result_type == ResultType.FAILED
        assert "timed out" in result.message

    def test_refresh_apps_pre_refresh_status_fetched(self):
        """Test that pre-refresh status is fetched before charm_refresh calls."""
        apps = {"nova": ("nova-k8s", "2024.1/stable", 123)}
        model = OPENSTACK_MODEL

        # snapshot_workload_status returns nova as "waiting"
        self.jhelper.snapshot_workload_status.return_value = {"nova": "waiting"}

        captured_overlay = {}

        def capture_overlay(*args, **kwargs):
            captured_overlay.update(kwargs.get("overlay", {}))

        self.jhelper.wait_until_desired_status.side_effect = capture_overlay

        with patch(f"{_INTRA_CHANNEL}.update_status_background"):
            result = self.upgrader.refresh_apps(apps, model)

        # snapshot_workload_status must be called before charm_refresh
        assert self.jhelper.snapshot_workload_status.call_count == 1
        assert result.result_type == ResultType.COMPLETED
        # "waiting" must appear in the accepted statuses for nova
        nova_overlay = captured_overlay.get("nova", {})
        accepted = nova_overlay.get("status", [])
        assert "waiting" in accepted
        assert "active" in accepted

    def test_refresh_apps_status_snapshot_exception_graceful(self):
        """Test graceful degradation when snapshot_workload_status raises."""
        apps = {"nova": ("nova-k8s", "2024.1/stable", 123)}
        model = OPENSTACK_MODEL

        # snapshot raises — should not propagate
        self.jhelper.snapshot_workload_status.side_effect = Exception(
            "connection error"
        )

        with patch(f"{_INTRA_CHANNEL}.update_status_background"):
            result = self.upgrader.refresh_apps(apps, model)

        # charm_refresh still called, result still COMPLETED
        self.jhelper.charm_refresh.assert_called_once_with("nova", model, trust=False)
        assert result.result_type == ResultType.COMPLETED


class TestWaitAfterRefresh:
    """Unit tests for LatestInChannel._wait_after_refresh."""

    def setup_method(self):
        """Set up test fixtures."""
        self.deployment = Mock()
        self.jhelper = Mock()
        self.manifest = Mock()
        self.manifest.core.software.charms = {}
        self.manifest.get_features.return_value = []
        self.upgrader = LatestInChannel(self.deployment, self.jhelper, self.manifest)

    def test_empty_refreshed_apps_returns_completed(self):
        """Empty refreshed_apps list short-circuits to COMPLETED."""
        result = self.upgrader._wait_after_refresh([], OPENSTACK_MODEL, {})

        assert result.result_type == ResultType.COMPLETED
        self.jhelper.wait_until_desired_status.assert_not_called()
        self.jhelper.wait_application_ready.assert_not_called()

    def test_k8s_model_app_was_active(self):
        """K8s path: app previously active → overlay status is ['active']."""
        pre = {"nova": "active"}
        captured = {}

        def capture(*args, **kwargs):
            captured.update(kwargs.get("overlay", {}))

        self.jhelper.wait_until_desired_status.side_effect = capture

        with patch(f"{_INTRA_CHANNEL}.update_status_background"):
            with patch(f"{_INTRA_CHANNEL}.build_overlay_dict", return_value={}):
                result = self.upgrader._wait_after_refresh(
                    ["nova"], OPENSTACK_MODEL, pre
                )

        assert result.result_type == ResultType.COMPLETED
        assert set(captured["nova"]["status"]) == {"active"}

    def test_k8s_model_app_was_waiting(self):
        """K8s path: app previously waiting → overlay accepts waiting and active."""
        pre = {"nova": "waiting"}
        captured = {}

        def capture(*args, **kwargs):
            captured.update(kwargs.get("overlay", {}))

        self.jhelper.wait_until_desired_status.side_effect = capture

        with patch(f"{_INTRA_CHANNEL}.update_status_background"):
            with patch(f"{_INTRA_CHANNEL}.build_overlay_dict", return_value={}):
                result = self.upgrader._wait_after_refresh(
                    ["nova"], OPENSTACK_MODEL, pre
                )

        assert result.result_type == ResultType.COMPLETED
        accepted = set(captured["nova"]["status"])
        assert "waiting" in accepted
        assert "active" in accepted

    def test_k8s_model_app_not_in_pre_refresh_defaults_to_active(self):
        """K8s path: app absent from pre_refresh_status defaults to 'active'."""
        captured = {}

        def capture(*args, **kwargs):
            captured.update(kwargs.get("overlay", {}))

        self.jhelper.wait_until_desired_status.side_effect = capture

        with patch(f"{_INTRA_CHANNEL}.update_status_background"):
            with patch(f"{_INTRA_CHANNEL}.build_overlay_dict", return_value={}):
                result = self.upgrader._wait_after_refresh(
                    ["nova"], OPENSTACK_MODEL, {}
                )

        assert result.result_type == ResultType.COMPLETED
        assert set(captured["nova"]["status"]) == {"active"}

    def test_k8s_model_build_overlay_dict_merged_with_pre_status(self):
        """K8s path: build_overlay_dict statuses are merged with pre-refresh status.

        If traefik was 'blocked' before the refresh, 'blocked' must appear in
        the accepted statuses alongside the base overlay's values so that the
        wait does not time-out when the charm is still blocked after refresh.
        """
        # build_overlay_dict returns a "status" for traefik
        traefik_overlay = {
            "status": ["active", "maintenance"],
            "agent_status": ["idle"],
        }
        captured = {}

        def capture(*args, **kwargs):
            captured.update(kwargs.get("overlay", {}))

        self.jhelper.wait_until_desired_status.side_effect = capture

        with patch(f"{_INTRA_CHANNEL}.update_status_background"):
            with patch(
                f"{_INTRA_CHANNEL}.build_overlay_dict",
                return_value={"traefik": traefik_overlay},
            ):
                result = self.upgrader._wait_after_refresh(
                    ["traefik"], OPENSTACK_MODEL, {"traefik": "blocked"}
                )

        assert result.result_type == ResultType.COMPLETED
        # pre-refresh 'blocked' must be merged in, not dropped
        assert set(captured["traefik"]["status"]) == {
            "active",
            "maintenance",
            "blocked",
        }
        # non-status keys from build_overlay_dict must be preserved
        assert captured["traefik"]["agent_status"] == ["idle"]

    def test_k8s_model_juju_wait_exception_returns_failed(self):
        """K8s path: JujuWaitException propagates as FAILED result."""
        self.jhelper.wait_until_desired_status.side_effect = JujuWaitException(
            "charm error"
        )

        with patch(f"{_INTRA_CHANNEL}.update_status_background"):
            with patch(f"{_INTRA_CHANNEL}.build_overlay_dict", return_value={}):
                result = self.upgrader._wait_after_refresh(
                    ["nova"], OPENSTACK_MODEL, {}
                )

        assert result.result_type == ResultType.FAILED
        assert "charm error" in result.message

    def test_k8s_model_timeout_returns_failed(self):
        """K8s path: TimeoutError propagates as FAILED result."""
        self.jhelper.wait_until_desired_status.side_effect = TimeoutError("timeout!")

        with patch(f"{_INTRA_CHANNEL}.update_status_background"):
            with patch(f"{_INTRA_CHANNEL}.build_overlay_dict", return_value={}):
                result = self.upgrader._wait_after_refresh(
                    ["nova"], OPENSTACK_MODEL, {}
                )

        assert result.result_type == ResultType.FAILED
        assert "timeout!" in result.message

    def test_machine_model_app_was_active(self):
        """Machine path: app previously active → accepted includes active/unknown."""
        captured_calls = []
        self.jhelper.wait_application_ready.side_effect = lambda *a, **kw: (
            captured_calls.append(kw.get("accepted_status", []))
        )

        result = self.upgrader._wait_after_refresh(
            ["nova-compute"], "openstack-machines", {"nova-compute": "active"}
        )

        assert result.result_type == ResultType.COMPLETED
        assert len(captured_calls) == 1
        accepted = set(captured_calls[0])
        assert "active" in accepted
        assert "unknown" in accepted

    def test_machine_model_app_was_blocked(self):
        """Machine path: app previously blocked → blocked in accepted statuses."""
        captured_calls = []
        self.jhelper.wait_application_ready.side_effect = lambda *a, **kw: (
            captured_calls.append(kw.get("accepted_status", []))
        )

        result = self.upgrader._wait_after_refresh(
            ["nova-compute"], "openstack-machines", {"nova-compute": "blocked"}
        )

        assert result.result_type == ResultType.COMPLETED
        accepted = set(captured_calls[0])
        assert "blocked" in accepted
        assert "active" in accepted
        assert "unknown" in accepted

    def test_machine_model_app_not_in_pre_status_defaults_to_active(self):
        """Machine path: app absent from pre_refresh_status defaults to 'active'."""
        captured_calls = []
        self.jhelper.wait_application_ready.side_effect = lambda *a, **kw: (
            captured_calls.append(kw.get("accepted_status", []))
        )

        result = self.upgrader._wait_after_refresh(
            ["nova-compute"], "openstack-machines", {}
        )

        assert result.result_type == ResultType.COMPLETED
        accepted = set(captured_calls[0])
        assert "active" in accepted
        assert "unknown" in accepted

    def test_machine_model_timeout_returns_failed(self):
        """Machine path: TimeoutError propagates as FAILED result."""
        self.jhelper.wait_application_ready.side_effect = TimeoutError("too slow")

        result = self.upgrader._wait_after_refresh(
            ["nova-compute"], "openstack-machines", {}
        )

        assert result.result_type == ResultType.FAILED
        assert "too slow" in result.message

    def test_machine_model_multiple_apps_each_waited_individually(self):
        """Machine path: each app is waited on individually."""
        self.jhelper.wait_application_ready.return_value = None

        result = self.upgrader._wait_after_refresh(
            ["nova-compute", "cinder"], "openstack-machines", {}
        )

        assert result.result_type == ResultType.COMPLETED
        assert self.jhelper.wait_application_ready.call_count == 2
        apps_waited = {
            c.args[0] for c in self.jhelper.wait_application_ready.call_args_list
        }
        assert apps_waited == {"nova-compute", "cinder"}


class TestIsTrackChanged:
    """Unit tests for LatestInChannel.is_track_changed_for_any_charm."""

    def setup_method(self):
        """Set up test fixtures."""
        self.deployment = Mock()
        self.jhelper = Mock()
        self.manifest = Mock()
        self.manifest.core.software.charms = {}
        self.manifest.get_features.return_value = []
        self.upgrader = LatestInChannel(self.deployment, self.jhelper, self.manifest)

    def test_same_track_returns_false(self):
        """Returns False when manifest and deployed tracks match."""
        charm_manifest = Mock()
        charm_manifest.channel = "2024.1/stable"
        self.manifest.core.software.charms = {"nova-k8s": charm_manifest}

        apps = {"nova": ("nova-k8s", "2024.1/edge", 123)}
        result = self.upgrader.is_track_changed_for_any_charm(apps)

        assert result is False

    def test_different_track_returns_true(self):
        """Returns True when manifest track differs from deployed track."""
        charm_manifest = Mock()
        charm_manifest.channel = "2025.1/stable"
        self.manifest.core.software.charms = {"nova-k8s": charm_manifest}

        apps = {"nova": ("nova-k8s", "2024.1/stable", 123)}
        result = self.upgrader.is_track_changed_for_any_charm(apps)

        assert result is True

    def test_charm_not_in_manifest_skipped(self):
        """Charms absent from manifest are skipped; returns False if none differ."""
        self.manifest.core.software.charms = {}
        self.manifest.get_features.return_value = []

        apps = {"nova": ("nova-k8s", "2024.1/stable", 123)}
        result = self.upgrader.is_track_changed_for_any_charm(apps)

        assert result is False

    def test_charm_in_feature_manifest_track_differs(self):
        """Detects track change when charm is in a feature manifest."""
        self.manifest.core.software.charms = {}

        feature_manifest = Mock()
        charm_manifest = Mock()
        charm_manifest.channel = "2025.1/stable"
        feature_manifest.software.charms = {"barbican-k8s": charm_manifest}
        self.manifest.get_features.return_value = [("barbican", feature_manifest)]

        apps = {"barbican": ("barbican-k8s", "2024.1/stable", 123)}
        result = self.upgrader.is_track_changed_for_any_charm(apps)

        assert result is True

    def test_one_app_differs_returns_true(self):
        """Returns True on first track mismatch even if others are the same."""
        nova_charm = Mock()
        nova_charm.channel = "2024.1/stable"
        glance_charm = Mock()
        glance_charm.channel = "2025.1/stable"  # different track
        self.manifest.core.software.charms = {
            "nova-k8s": nova_charm,
            "glance-k8s": glance_charm,
        }

        apps = {
            "nova": ("nova-k8s", "2024.1/stable", 1),
            "glance": ("glance-k8s", "2024.1/stable", 2),
        }
        result = self.upgrader.is_track_changed_for_any_charm(apps)

        assert result is True

    def test_no_channel_revision_only_returns_false(self):
        """Returns False when manifest has only a revision (no channel).

        A manifest entry with a pinned revision but no channel should not
        trigger the track-change check; there is no track to compare.
        """
        charm_manifest = Mock()
        charm_manifest.channel = None
        charm_manifest.revision = 275
        self.manifest.core.software.charms = {"traefik-k8s": charm_manifest}

        apps = {"traefik": ("traefik-k8s", "1/stable", 275)}
        result = self.upgrader.is_track_changed_for_any_charm(apps)

        assert result is False

    def test_no_channel_no_revision_returns_false(self):
        """Returns False when manifest entry has neither channel nor revision."""
        charm_manifest = Mock()
        charm_manifest.channel = None
        charm_manifest.revision = None
        self.manifest.core.software.charms = {"traefik-k8s": charm_manifest}

        apps = {"traefik": ("traefik-k8s", "1/stable", 275)}
        result = self.upgrader.is_track_changed_for_any_charm(apps)

        assert result is False

    def test_mixed_revision_only_and_track_change(self):
        """Track change is detected even if another app has revision-only manifest.

        When one app has only a revision and another has a mismatched track,
        the mismatch must still be caught.
        """
        traefik_charm = Mock()
        traefik_charm.channel = None
        traefik_charm.revision = 275
        nova_charm = Mock()
        nova_charm.channel = "2025.1/stable"  # different track from deployed
        self.manifest.core.software.charms = {
            "traefik-k8s": traefik_charm,
            "nova-k8s": nova_charm,
        }

        apps = {
            "traefik": ("traefik-k8s", "1/stable", 275),
            "nova": ("nova-k8s", "2024.1/stable", 100),
        }
        result = self.upgrader.is_track_changed_for_any_charm(apps)

        assert result is True

    @patch(f"{_INTRA_CHANNEL}.is_maas_deployment")
    def test_refresh_apps_skips_traefik_apps(self, mock_is_maas, step_context):
        """traefik-k8s applications are not refreshed by sunbeam cluster refresh.

        traefik-k8s is upgraded via `sunbeam cluster refresh ingress`.
        """
        mock_is_maas.return_value = False

        apps = {
            "keystone": ("keystone-k8s", "2024.1/stable", 123),
            "traefik": ("traefik-k8s", "latest/stable", 200),
            "traefik-public": ("traefik-k8s", "latest/stable", 200),
        }
        self.upgrader.jhelper = Mock()
        self.upgrader.refresh_apps(apps, OPENSTACK_MODEL)

        refreshed = [
            c.args[0] for c in self.upgrader.jhelper.charm_refresh.call_args_list
        ]
        assert refreshed == ["keystone"]


class TestLatestInChannelRun:
    """Tests for LatestInChannel.run(step_context), including MAAS infra model."""

    def setup_method(self):
        """Set up test fixtures."""
        self.deployment = Mock()
        self.deployment.openstack_machines_model = "openstack-machines"
        self.jhelper = Mock()
        self.manifest = Mock()
        self.manifest.core.software.charms = {}
        self.manifest.get_features.return_value = []

        self.upgrader = LatestInChannel(self.deployment, self.jhelper, self.manifest)

    @patch(f"{_INTRA_CHANNEL}.is_maas_deployment")
    def test_run_local_deployment_does_not_refresh_infra_model(
        self, mock_is_maas, step_context
    ):
        """Local deployment should NOT discover or refresh infra model apps."""
        mock_is_maas.return_value = False

        k8s_apps = {"nova": ("nova-k8s", "2024.1/stable", 123)}
        machine_apps = {"sunbeam-machine": ("sunbeam-machine", "2024.1/stable", 10)}

        # Call order: k8s, machines (no infra for local)
        self.upgrader.get_charm_deployed_versions = Mock(
            side_effect=[k8s_apps, machine_apps]
        )
        self.upgrader.refresh_apps = Mock(return_value=Result(ResultType.COMPLETED))

        result = self.upgrader.run(step_context)

        assert result.result_type == ResultType.COMPLETED
        # get_charm_deployed_versions called only for k8s and machines models
        assert self.upgrader.get_charm_deployed_versions.call_count == 2
        # refresh_apps called only for k8s and machines models
        assert self.upgrader.refresh_apps.call_count == 2
        self.upgrader.refresh_apps.assert_any_call(k8s_apps, "openstack", step_context)
        self.upgrader.refresh_apps.assert_any_call(
            machine_apps, "openstack-machines", step_context
        )

    @patch(f"{_INTRA_CHANNEL}.is_maas_deployment")
    def test_refresh_apps_skips_infra_apps(self, mock_is_maas, step_context):
        """INFRA_APPS are not refreshed by sunbeam cluster refresh.

        mysql-router-k8s is upgraded via `sunbeam cluster refresh mysql`.
        """
        mock_is_maas.return_value = False

        apps = {
            "keystone": ("keystone-k8s", "2024.1/stable", 123),
            "vault": ("vault-k8s", "1/stable", 50),
            "keystone-mysql-router": ("mysql-router-k8s", "8.0/stable", 900),
        }
        self.upgrader.jhelper = Mock()
        self.upgrader.refresh_apps(apps, "openstack")

        refreshed = [
            c.args[0] for c in self.upgrader.jhelper.charm_refresh.call_args_list
        ]
        assert refreshed == ["keystone"]

    @patch(f"{_INTRA_CHANNEL}.is_maas_deployment")
    def test_run_maas_deployment_discovers_and_refreshes_infra_model(
        self,
        mock_is_maas,
        step_context,
    ):
        """MAAS deployment should discover and refresh infra model apps."""
        mock_is_maas.return_value = True
        self.deployment.infra_model = "openstack-infra"

        k8s_apps = {"nova": ("nova-k8s", "2024.1/stable", 123)}
        machine_apps = {"sunbeam-machine": ("sunbeam-machine", "2024.1/stable", 10)}
        infra_apps = {
            "sunbeam-clusterd": ("sunbeam-clusterd", "2024.1/stable", 5),
            "tls-operator": ("self-signed-certificates", "latest/stable", 20),
        }

        # Call order: infra, k8s, machines
        self.upgrader.get_charm_deployed_versions = Mock(
            side_effect=[infra_apps, k8s_apps, machine_apps]
        )
        self.upgrader.refresh_apps = Mock(return_value=Result(ResultType.COMPLETED))

        result = self.upgrader.run(step_context)

        assert result.result_type == ResultType.COMPLETED
        # get_charm_deployed_versions called for infra, k8s, AND machines models
        assert self.upgrader.get_charm_deployed_versions.call_count == 3
        self.upgrader.get_charm_deployed_versions.assert_any_call("openstack-infra")
        # refresh_apps called for all 3 models: infra, k8s, machines
        assert self.upgrader.refresh_apps.call_count == 3
        self.upgrader.refresh_apps.assert_any_call(
            infra_apps, "openstack-infra", step_context
        )
        self.upgrader.refresh_apps.assert_any_call(k8s_apps, "openstack", step_context)
        self.upgrader.refresh_apps.assert_any_call(
            machine_apps, "openstack-machines", step_context
        )

    @patch(f"{_INTRA_CHANNEL}.is_maas_deployment")
    def test_run_maas_infra_apps_included_in_track_check(
        self, mock_is_maas, step_context
    ):
        """MAAS infra model apps should be included in track change detection."""
        mock_is_maas.return_value = True
        self.deployment.infra_model = "openstack-infra"

        k8s_apps = {"nova": ("nova-k8s", "2024.1/stable", 123)}
        machine_apps = {}
        infra_apps = {
            "sunbeam-clusterd": ("sunbeam-clusterd", "2025.1/stable", 5),
        }

        # Call order: infra, k8s, machines
        self.upgrader.get_charm_deployed_versions = Mock(
            side_effect=[infra_apps, k8s_apps, machine_apps]
        )

        # Simulate track change detected (manifest track differs from deployed)
        manifest_charm = Mock()
        manifest_charm.channel = "2024.1/stable"
        self.manifest.core.software.charms = {"sunbeam-clusterd": manifest_charm}

        result = self.upgrader.run(step_context)

        assert result.result_type == ResultType.FAILED
        assert "upgrade-release" in result.message

    @patch(f"{_INTRA_CHANNEL}.is_maas_deployment")
    def test_run_maas_infra_refresh_failure_halts_execution(
        self, mock_is_maas, step_context
    ):
        """If infra model refresh fails, the run should return failure."""
        mock_is_maas.return_value = True
        self.deployment.infra_model = "openstack-infra"

        k8s_apps = {"nova": ("nova-k8s", "2024.1/stable", 123)}
        machine_apps = {"sunbeam-machine": ("sunbeam-machine", "2024.1/stable", 10)}
        infra_apps = {
            "sunbeam-clusterd": ("sunbeam-clusterd", "2024.1/stable", 5),
        }

        # Call order: infra, k8s, machines
        self.upgrader.get_charm_deployed_versions = Mock(
            side_effect=[infra_apps, k8s_apps, machine_apps]
        )

        # Refresh order: infra fails immediately
        self.upgrader.refresh_apps = Mock(
            return_value=Result(ResultType.FAILED, "infra refresh timed out")
        )

        result = self.upgrader.run(step_context)

        assert result.result_type == ResultType.FAILED
        assert "infra refresh timed out" in result.message
        # Only infra refresh attempted before halting
        assert self.upgrader.refresh_apps.call_count == 1

    @patch(f"{_INTRA_CHANNEL}.is_maas_deployment")
    def test_run_maas_k8s_failure_skips_machines_refresh(
        self, mock_is_maas, step_context
    ):
        """If k8s model refresh fails, machines refresh is skipped."""
        mock_is_maas.return_value = True
        self.deployment.infra_model = "openstack-infra"

        k8s_apps = {"nova": ("nova-k8s", "2024.1/stable", 123)}
        machine_apps = {"sunbeam-machine": ("sunbeam-machine", "2024.1/stable", 10)}
        infra_apps = {
            "sunbeam-clusterd": ("sunbeam-clusterd", "2024.1/stable", 5),
        }

        # Call order: infra, k8s, machines
        self.upgrader.get_charm_deployed_versions = Mock(
            side_effect=[infra_apps, k8s_apps, machine_apps]
        )

        # Refresh order: infra succeeds, k8s fails
        self.upgrader.refresh_apps = Mock(
            side_effect=[
                Result(ResultType.COMPLETED),  # infra
                Result(ResultType.FAILED, "k8s refresh failed"),  # k8s
            ]
        )

        result = self.upgrader.run(step_context)

        assert result.result_type == ResultType.FAILED
        # refresh_apps called for infra (ok) then k8s (fail), machines skipped
        assert self.upgrader.refresh_apps.call_count == 2

    @patch(f"{_INTRA_CHANNEL}.is_maas_deployment")
    def test_run_maas_empty_infra_model_is_handled(self, mock_is_maas, step_context):
        """MAAS with no apps in infra model should still succeed."""
        mock_is_maas.return_value = True
        self.deployment.infra_model = "openstack-infra"

        k8s_apps = {"nova": ("nova-k8s", "2024.1/stable", 123)}
        machine_apps = {}
        infra_apps = {}  # empty infra model

        # Call order: infra, k8s, machines
        self.upgrader.get_charm_deployed_versions = Mock(
            side_effect=[infra_apps, k8s_apps, machine_apps]
        )
        self.upgrader.refresh_apps = Mock(return_value=Result(ResultType.COMPLETED))

        result = self.upgrader.run(step_context)

        assert result.result_type == ResultType.COMPLETED
        # refresh_apps called for infra (empty), k8s, machines
        assert self.upgrader.refresh_apps.call_count == 3


class TestLatestInChannelCoordinator:
    """Tests for the LatestInChannelCoordinator.get_plan() method."""

    def setup_method(self):
        """Set up test fixtures."""
        self.deployment = Mock()
        self.deployment.openstack_machines_model = "openstack-machines"
        self.deployment.get_tfhelper = Mock(return_value=Mock())
        self.deployment.get_ovn_manager = Mock(return_value=Mock())
        ovn_manager = self.deployment.get_ovn_manager()
        ovn_manager.get_roles_for_microovn.return_value = []
        self.client = Mock()
        self.client.cluster.list_nodes_by_role.return_value = []
        self.client.cluster.get_storage_backends.return_value.root = []
        self.jhelper = Mock()
        self.manifest = Mock()

    @patch(f"{_INTRA_CHANNEL}.is_maas_deployment")
    def test_get_plan_local_excludes_lb_ip_pool_step(self, mock_is_maas):
        """Local deployment plan should NOT include LB IP pool step."""
        mock_is_maas.return_value = False

        coordinator = LatestInChannelCoordinator(
            self.deployment, self.client, self.jhelper, self.manifest
        )
        plan = coordinator.get_plan()

        step_types = [type(step) for step in plan]
        assert OpenStackPatchLoadBalancerServicesIPPoolStep not in step_types

    @patch(f"{_INTRA_CHANNEL}.is_maas_deployment")
    def test_get_plan_reapplies_features_after_chrony_client(self, mock_is_maas):
        """Feature hooks (observability cos-agent relations) run after chrony.

        UpgradeFeatures re-runs the observability enable plans, which relate
        chrony-client to the collector; it must come after chrony is deployed.
        """
        mock_is_maas.return_value = False

        plan = LatestInChannelCoordinator(
            self.deployment, self.client, self.jhelper, self.manifest
        ).get_plan()

        step_types = [type(step) for step in plan]
        assert step_types.index(DeploySunbeamMachineApplicationStep) < (
            step_types.index(UpgradeFeatures)
        )

    @patch(f"{_INTRA_CHANNEL}.is_maas_deployment")
    def test_get_plan_maas_includes_lb_ip_pool_step(self, mock_is_maas):
        """MAAS deployment plan should include LB IP pool and pool management steps."""
        mock_is_maas.return_value = True
        self.deployment.public_api_label = "test-public-api"
        self.deployment.storage_ip_pool = "test-storage-ippool"

        mock_maas_client = Mock()
        mock_maas_client_module = Mock()
        mock_maas_client_module.MaasClient.from_deployment.return_value = (
            mock_maas_client
        )

        mock_maas_steps_module = Mock()

        with patch.dict(
            sys.modules,
            {
                "sunbeam.provider.maas.client": mock_maas_client_module,
                "sunbeam.provider.maas.steps": mock_maas_steps_module,
            },
        ):
            coordinator = LatestInChannelCoordinator(
                self.deployment, self.client, self.jhelper, self.manifest
            )
            plan = coordinator.get_plan()

        step_types = [type(step) for step in plan]
        cilium_index = step_types.index(EnsureCiliumDeviceByHostStep)
        assert (
            plan.index(
                mock_maas_steps_module.MaasCreateLoadBalancerIPPoolsStep.return_value
            )
            < cilium_index
        )
        assert OpenStackPatchLoadBalancerServicesIPPoolStep in step_types
        assert EnsureDefaultL2AdvertisementMutedStep in step_types
        l2_steps = [
            step for step in plan if isinstance(step, EnsureL2AdvertisementByHostStep)
        ]
        assert len(l2_steps) == 3
        mute_index = step_types.index(EnsureDefaultL2AdvertisementMutedStep)
        assert all(cilium_index < plan.index(step) < mute_index for step in l2_steps)
        assert not l2_steps[0].remove_legacy
        assert all(step.remove_legacy for step in l2_steps[1:])
        storage_l2_steps = [step for step in l2_steps if step.network.name == "STORAGE"]
        assert len(storage_l2_steps) == 1
        assert storage_l2_steps[0].pool == "test-storage-ippool"
        assert storage_l2_steps[0].optional_if_pool_missing is True
        # k8s charm refresh is handled by `sunbeam cluster refresh k8s`, not here
        assert (
            mock_maas_steps_module.MaasDeployK8SApplicationStep.return_value not in plan
        )
        # Infra chrony-client is reconciled before feature hooks re-relate it
        # to the observability collector.
        assert step_types.index(DeployChronyClientInfraStep) < step_types.index(
            UpgradeFeatures
        )

    @patch(f"{_INTRA_CHANNEL}.is_maas_deployment")
    def test_get_plan_always_includes_core_steps(self, mock_is_maas):
        """Both local and MAAS plans should include all core refresh steps."""
        mock_is_maas.return_value = False

        coordinator = LatestInChannelCoordinator(
            self.deployment, self.client, self.jhelper, self.manifest
        )
        plan = coordinator.get_plan()

        step_types = [type(step) for step in plan]
        assert LatestInChannel in step_types
        assert EnsureCiliumDeviceByHostStep in step_types
        assert ReapplyInfraModelConfigStep in step_types
        assert UpgradeFeatures in step_types

    @patch(f"{_INTRA_CHANNEL}.is_maas_deployment")
    def test_get_plan_deploys_role_distributor_before_microovn(self, mock_is_maas):
        """MicroOVN upgrade path must create role-distributor first."""
        mock_is_maas.return_value = False
        role_distributor_tfhelper = Mock()
        microovn_tfhelper = Mock()

        def get_tfhelper(plan_name):
            if plan_name == "role-distributor-plan":
                return role_distributor_tfhelper
            if plan_name == "microovn-plan":
                return microovn_tfhelper
            return Mock()

        self.deployment.get_tfhelper.side_effect = get_tfhelper
        ovn_manager = self.deployment.get_ovn_manager()
        ovn_manager.get_roles_for_microovn.return_value = {Role.NETWORK}
        self.client.cluster.list_nodes_by_role.return_value = [
            {"machineid": "0", "role": ["network"]}
        ]

        coordinator = LatestInChannelCoordinator(
            self.deployment, self.client, self.jhelper, self.manifest
        )
        plan = coordinator.get_plan()

        role_distributor_init_index = next(
            i
            for i, step in enumerate(plan)
            if isinstance(step, TerraformInitStep)
            and step.tfhelper is role_distributor_tfhelper
        )
        role_distributor_deploy_index = next(
            i
            for i, step in enumerate(plan)
            if isinstance(step, DeployRoleDistributorApplicationStep)
        )
        microovn_init_index = next(
            i
            for i, step in enumerate(plan)
            if isinstance(step, TerraformInitStep)
            and step.tfhelper is microovn_tfhelper
        )
        microovn_deploy_index = next(
            i
            for i, step in enumerate(plan)
            if isinstance(step, DeployMicroOVNApplicationStep)
        )

        assert (
            role_distributor_init_index
            < role_distributor_deploy_index
            < microovn_init_index
            < microovn_deploy_index
        )

    @patch(f"{_INTRA_CHANNEL}.is_maas_deployment", return_value=False)
    def test_refresh_snap_step_precedes_core_terraform(self, mock_is_maas):
        """RefreshSnapStep stays after charm refresh and before core Terraform."""
        self.deployment.get_ovn_manager().get_roles_for_microovn.return_value = []
        plan = LatestInChannelCoordinator(
            self.deployment, self.client, self.jhelper, self.manifest
        ).get_plan()
        step_types = [type(step) for step in plan]
        refresh_index = step_types.index(RefreshSnapStep)
        assert step_types.count(RefreshSnapStep) == 1
        assert (
            step_types.index(LatestInChannel)
            < step_types.index(ReapplyInfraModelConfigStep)
            < refresh_index
        )
        assert step_types[refresh_index + 1] is TerraformInitStep
        for step_type in (
            DeployCinderVolumeApplicationStep,
            ReapplyHypervisorTerraformPlanStep,
            DeploySunbeamMachineApplicationStep,
            UpgradeFeatures,
        ):
            assert refresh_index < step_types.index(step_type), step_type.__name__

    @pytest.mark.parametrize("snap_channel", [None, "2024.1/stable/fixed-branch"])
    @patch(f"{_INTRA_CHANNEL}.is_maas_deployment", return_value=False)
    def test_recover_stale_snap_channel(self, mock_is_maas, snap_channel, step_context):
        """Early refresh-snap passes the manifest channel to recover stale config."""
        config = {"snap-channel": snap_channel} if snap_channel else {}
        self.manifest.core.software.charms = {
            "cinder-volume": CharmManifest(config=config)
        }
        plan = LatestInChannelCoordinator(
            self.deployment, self.client, self.jhelper, self.manifest
        ).get_plan()
        deployed = {"snap-channel": "2024.1/not-a-risk/lp2172372"}
        expected = snap_channel or versions.OPENSTACK_CHANNEL

        def get_app(name, model):
            if name != "cinder-volume":
                raise ApplicationNotFoundException(name)
            return SimpleNamespace(units=["cinder-volume/0"])

        def refresh_snap(*args, **kwargs):
            effective = (kwargs.get("action_params") or {}).get(
                "channel", deployed["snap-channel"]
            )
            if effective != expected:
                raise ActionFailedException("stale snap-channel")

        self.jhelper.get_application.side_effect = get_app
        self.jhelper.run_action.side_effect = refresh_snap
        for step in plan:
            if isinstance(step, RefreshSnapStep):
                assert step.run(step_context).result_type == ResultType.COMPLETED
            elif isinstance(step, DeployCinderVolumeApplicationStep):
                deployed.update(step.extra_tfvars()["charm_cinder_volume_config"])
        assert deployed["snap-channel"] == expected
        self.jhelper.run_action.assert_called_once_with(
            "cinder-volume/0",
            "openstack-machines",
            "refresh-snap",
            timeout=600,
            action_params={"channel": expected},
        )

    @pytest.mark.parametrize("principal", [None, "cinder-volume"])
    @patch(f"{_INTRA_CHANNEL}.StorageBackendManager")
    @patch(f"{_INTRA_CHANNEL}.is_maas_deployment", return_value=False)
    def test_no_non_ha_backend(self, mock_is_maas, manager, principal):
        """Empty and HA-only deployments need no non-HA config reapply."""
        if principal:
            self.client.cluster.get_storage_backends.return_value.root = [
                SimpleNamespace(principal=principal)
            ]
        plan = LatestInChannelCoordinator(
            self.deployment, self.client, self.jhelper, self.manifest
        ).get_plan()

        assert not any(isinstance(s, DeploySpecificCinderVolumeStep) for s in plan)
        assert sum(isinstance(s, ReapplyStorageBackendsStep) for s in plan) == 1
        manager.assert_not_called()

    @pytest.mark.parametrize("backend_count", [1, 2])
    @pytest.mark.parametrize("app_channel", [None, "2024.1/edge"])
    @patch(f"{_INTRA_CHANNEL}.StorageBackendManager")
    @patch(f"{_INTRA_CHANNEL}.is_maas_deployment", return_value=False)
    def test_non_ha_config_applied_before_snap_refresh(
        self, mock_is_maas, manager, backend_count, app_channel, step_context
    ):
        """Refresh the shared non-HA snap using the effective manifest config."""
        self.client.cluster.get_storage_backends.return_value.root = [
            SimpleNamespace(
                name=f"infini{i}", type="infinidat", principal="cinder-volume-noha"
            )
            for i in range(backend_count)
        ] + [SimpleNamespace(name="ha0", type="ceph", principal="cinder-volume")]
        backend = manager.return_value.get_backend.return_value
        backend.tfplan = "storage-backend-plan"
        backend.tfvar_config_key = "TerraformVarsStorageBackends"
        charm = CharmManifest(
            channel="2024.1/stable", config={"snap-channel": "2024.1/candidate"}
        )
        if app_channel:
            charm = CharmManifest.model_validate(
                {
                    **charm.model_dump(),
                    "config-map": {"cinder-volume-noha": {"snap-channel": app_channel}},
                }
            )
        self.manifest.core.software.charms = {"cinder-volume": charm}
        self.deployment.get_tfhelper.return_value.output.return_value = {}
        plan = LatestInChannelCoordinator(
            self.deployment, self.client, self.jhelper, self.manifest
        ).get_plan()
        deploy_steps = [
            s for s in plan if isinstance(s, DeploySpecificCinderVolumeStep)
        ]
        assert len(deploy_steps) == 1
        assert not any(isinstance(s, ReapplyStorageBackendsStep) for s in plan)
        backend.register_terraform_plan.assert_called_once_with(self.deployment)
        deploy = deploy_steps[0]
        refresh = next(s for s in plan if isinstance(s, RefreshSnapStep))
        assert plan.index(deploy) < plan.index(refresh)
        assert not deploy.supports_ha

        saved = {
            "model": "model-uuid",
            "backends": {
                b.name: {"principal_application": b.principal}
                for b in self.client.cluster.get_storage_backends.return_value.root
            },
            "cinder-volumes": {"cinder-volume-noha": {"machine_ids": ["7"]}},
        }
        events = []

        def apply_config(*args, **kwargs):
            variables = kwargs["override_tfvars"]
            principal = variables["cinder-volumes"]["cinder-volume-noha"]
            assert principal["charm_config"] == {
                "snap-channel": app_channel or "2024.1/candidate",
                "snap-name": "cinder-volume_noha",
            }
            assert principal["machine_ids"] == ["7"]
            assert variables["backends"] == saved["backends"]
            events.append("config")

        deploy.tfhelper.update_tfvars_and_apply_tf.side_effect = apply_config
        with patch("sunbeam.storage.steps.read_config", return_value=deepcopy(saved)):
            assert deploy.run(step_context).result_type == ResultType.COMPLETED

        def get_app(name, model):
            if name in ("cinder-volume", "cinder-volume-noha"):
                return SimpleNamespace(units=[f"{name}/0"])
            raise ApplicationNotFoundException(name)

        self.jhelper.get_application.side_effect = get_app
        self.jhelper.run_action.side_effect = lambda *a, **k: events.append(a[0])
        assert refresh.run(step_context).result_type == ResultType.COMPLETED
        assert events == ["config", "cinder-volume/0", "cinder-volume-noha/0"]
        self.jhelper.run_action.assert_any_call(
            "cinder-volume-noha/0", "openstack-machines", "refresh-snap", timeout=600
        )

    @pytest.mark.parametrize("missing_backend", [None, "infini0", "infini1", "ha0"])
    @patch(f"{_INTRA_CHANNEL}.StorageBackendManager")
    @patch(f"{_INTRA_CHANNEL}.is_maas_deployment", return_value=False)
    def test_incomplete_backend_variables_prevent_reapply(
        self, mock_is_maas, manager, missing_backend, step_context
    ):
        """The shared plan needs variables for every recorded backend."""
        records = [
            SimpleNamespace(
                name="infini0", type="infinidat", principal="cinder-volume-noha"
            ),
            SimpleNamespace(
                name="infini1", type="infinidat", principal="cinder-volume-noha"
            ),
            SimpleNamespace(name="ha0", type="ceph", principal="cinder-volume"),
        ]
        self.client.cluster.get_storage_backends.return_value.root = records
        backend = manager.return_value.get_backend.return_value
        backend.tfplan = "storage-backend-plan"
        backend.tfvar_config_key = "TerraformVarsStorageBackends"
        plan = LatestInChannelCoordinator(
            self.deployment, self.client, self.jhelper, self.manifest
        ).get_plan()
        deploy = next(s for s in plan if isinstance(s, DeploySpecificCinderVolumeStep))
        saved = {
            "model": "model-uuid",
            "backends": {
                b.name: {"principal_application": b.principal}
                for b in records
                if b.name != missing_backend
            },
            "cinder-volumes": {"cinder-volume-noha": {"machine_ids": ["7"]}},
        }
        with patch("sunbeam.storage.steps.read_config") as read_config:
            if missing_backend is None:
                read_config.side_effect = ConfigItemNotFoundException("missing")
            else:
                read_config.return_value = deepcopy(saved)
            result = deploy.run(step_context)

        assert result.result_type == ResultType.FAILED
        assert "TerraformVarsStorageBackends" in result.message
        assert (missing_backend or "infini0") in result.message
        if missing_backend is not None:
            assert read_config.return_value == saved
        deploy.tfhelper.update_tfvars_and_apply_tf.assert_not_called()
        self.client.cluster.update_config.assert_not_called()
        self.client.cluster.add_config.assert_not_called()
        self.jhelper.wait_application_ready.assert_not_called()

    @pytest.mark.parametrize(
        "error",
        [ClusterServiceUnavailableException("unavailable"), Timeout(), ValueError()],
    )
    @patch(f"{_INTRA_CHANNEL}.is_maas_deployment", return_value=False)
    def test_backend_lookup_failure_aborts_refresh(self, mock_is_maas, error):
        """Lookup failures must not allow refresh against stale config."""
        self.client.cluster.get_storage_backends.side_effect = error
        coordinator = LatestInChannelCoordinator(
            self.deployment, self.client, self.jhelper, self.manifest
        )
        with pytest.raises(SunbeamException, match="Check clusterd connectivity"):
            coordinator.run_plan()
        self.jhelper.charm_refresh.assert_not_called()
        self.jhelper.run_action.assert_not_called()

    @patch(f"{_INTRA_CHANNEL}.StorageBackendManager")
    @patch(f"{_INTRA_CHANNEL}.is_maas_deployment", return_value=False)
    def test_unregistered_backend_aborts_refresh(self, mock_is_maas, manager):
        """Missing backend support must not silently skip manifest config."""
        self.client.cluster.get_storage_backends.return_value.root = [
            SimpleNamespace(
                name="infini0", type="infinidat", principal="cinder-volume-noha"
            )
        ]
        manager.return_value.get_backend.side_effect = ValueError("not registered")
        coordinator = LatestInChannelCoordinator(
            self.deployment, self.client, self.jhelper, self.manifest
        )
        with pytest.raises(
            SunbeamException, match="infinidat.*infini0.*not registered"
        ):
            coordinator.run_plan()
        self.jhelper.charm_refresh.assert_not_called()
        self.jhelper.run_action.assert_not_called()


class TestMySQLInChannelUpgradeCoordinator:
    def test_get_plan_refreshes_router_before_mysql(self):
        """mysql-router must be refreshed before mysql-k8s"""
        jhelper = Mock()
        jhelper.get_model_status.return_value.apps = {
            "mysql": Mock(charm_name="mysql-k8s")
        }
        coordinator = MySQLInChannelUpgradeCoordinator(
            Mock(), Mock(), jhelper, Mock(), reset_mysql_upgrade_state=False
        )
        step_types = [type(step) for step in coordinator.get_plan()]

        assert step_types.index(MySQLRouterCharmRefreshStep) < step_types.index(
            MySQLCharmUpgradeStep
        )

    def test_get_plan_refreshes_all_mysql_apps_with_in_progress_first(self):
        """Resume an interrupted database before refreshing the others."""
        client = Mock()
        client.cluster.get_config.return_value = json.dumps(
            {"application": "nova-mysql", "state": "SCALED_UP"}
        )
        jhelper = Mock()
        jhelper.get_model_status.return_value.apps = {
            "keystone-mysql": Mock(charm_name="mysql-k8s"),
            "nova-mysql": Mock(charm_name="mysql-k8s"),
            "nova-mysql-router": Mock(charm_name="mysql-router-k8s"),
        }
        coordinator = MySQLInChannelUpgradeCoordinator(
            Mock(), client, jhelper, Mock(), reset_mysql_upgrade_state=False
        )

        plan = coordinator.get_plan()
        upgrades = [step for step in plan if isinstance(step, MySQLCharmUpgradeStep)]

        assert [step.application for step in upgrades] == [
            "nova-mysql",
            "keystone-mysql",
        ]
        assert isinstance(plan[0], MySQLRouterCharmRefreshStep)

    @pytest.mark.parametrize("mysql_apps", [[], ["keystone-mysql"]])
    def test_get_plan_reports_saved_application_not_deployed(self, mysql_apps):
        """Reject a saved upgrade if its database is absent from Juju status."""
        client = Mock()
        client.cluster.get_config.return_value = json.dumps(
            {"application": "nova-mysql", "state": "SCALED_UP"}
        )
        jhelper = Mock()
        jhelper.get_model_status.return_value.apps = {
            name: Mock(charm_name="mysql-k8s") for name in mysql_apps
        }
        coordinator = MySQLInChannelUpgradeCoordinator(
            Mock(), client, jhelper, Mock(), reset_mysql_upgrade_state=False
        )

        with pytest.raises(SunbeamException, match="nova-mysql.*not found"):
            coordinator.get_plan()

    def test_get_plan_reports_model_status_failure(self):
        """Report Juju discovery failures before constructing the plan."""
        client = Mock()
        jhelper = Mock()
        jhelper.get_model_status.side_effect = JujuException("status unavailable")
        coordinator = MySQLInChannelUpgradeCoordinator(
            Mock(), client, jhelper, Mock(), reset_mysql_upgrade_state=False
        )

        with pytest.raises(
            SunbeamException,
            match="Failed to discover MySQL applications.*status unavailable",
        ):
            coordinator.get_plan()

        client.cluster.get_config.assert_not_called()

    def test_get_plan_resets_state_only_for_first_mysql_app(self):
        """A reset clears shared state once, before building later upgrade steps."""
        client = Mock()
        jhelper = Mock()
        jhelper.get_model_status.return_value.apps = {
            "nova-mysql": Mock(charm_name="mysql-k8s"),
            "keystone-mysql": Mock(charm_name="mysql-k8s"),
        }
        coordinator = MySQLInChannelUpgradeCoordinator(
            Mock(), client, jhelper, Mock(), reset_mysql_upgrade_state=True
        )

        plan = coordinator.get_plan()
        upgrades = [step for step in plan if isinstance(step, MySQLCharmUpgradeStep)]

        assert [step.application for step in upgrades] == [
            "keystone-mysql",
            "nova-mysql",
        ]
        client.cluster.delete_config.assert_called_once_with("mysql_k8s_upgrade_state")
        client.cluster.get_config.assert_not_called()


class TestReapplyInfraModelConfigStep:
    """Tests for ReapplyInfraModelConfigStep."""

    def setup_method(self):
        """Set up test fixtures."""
        self.deployment = Mock()
        self.deployment.infra_model = "openstack-infra"
        self.jhelper = Mock()
        self.manifest = Mock()

    @patch(f"{_INTRA_CHANNEL}.is_maas_deployment")
    def test_is_skip_local_deployment(self, mock_is_maas, step_context):
        """Local deployment should skip this step."""
        mock_is_maas.return_value = False
        step = ReapplyInfraModelConfigStep(self.deployment, self.jhelper, self.manifest)
        result = step.is_skip(step_context)
        assert result.result_type == ResultType.SKIPPED

    @patch(f"{_INTRA_CHANNEL}.is_maas_deployment")
    def test_is_skip_maas_deployment(self, mock_is_maas, step_context):
        """MAAS deployment should not skip this step."""
        mock_is_maas.return_value = True
        step = ReapplyInfraModelConfigStep(self.deployment, self.jhelper, self.manifest)
        result = step.is_skip(step_context)
        assert result.result_type == ResultType.COMPLETED

    def test_run_applies_manifest_config(self, step_context):
        """Config from manifest is applied to infra model apps."""
        clusterd_manifest = Mock()
        clusterd_manifest.config = {"snap-channel": "2024.1/stable", "debug": "true"}

        certs_manifest = Mock()
        certs_manifest.config = {"ca-common-name": "sunbeam"}

        def get_charm(name):
            if name == "sunbeam-clusterd":
                return clusterd_manifest
            if name == "self-signed-certificates":
                return certs_manifest
            return None

        self.manifest.core.software.charms.get = Mock(side_effect=get_charm)

        step = ReapplyInfraModelConfigStep(self.deployment, self.jhelper, self.manifest)
        result = step.run(step_context)

        assert result.result_type == ResultType.COMPLETED
        assert self.jhelper.set_app_config.call_count == 2
        self.jhelper.set_app_config.assert_any_call(
            "sunbeam-clusterd",
            "openstack-infra",
            {"snap-channel": "2024.1/stable", "debug": "true"},
        )
        self.jhelper.set_app_config.assert_any_call(
            "tls-operator",
            "openstack-infra",
            {"ca-common-name": "sunbeam"},
        )

    def test_run_skips_app_with_no_manifest_config(self, step_context):
        """Apps without manifest config are skipped."""
        clusterd_manifest = Mock()
        clusterd_manifest.config = None  # No config

        certs_manifest = Mock()
        certs_manifest.config = {"ca-common-name": "sunbeam"}

        def get_charm(name):
            if name == "sunbeam-clusterd":
                return clusterd_manifest
            if name == "self-signed-certificates":
                return certs_manifest
            return None

        self.manifest.core.software.charms.get = Mock(side_effect=get_charm)

        step = ReapplyInfraModelConfigStep(self.deployment, self.jhelper, self.manifest)
        result = step.run(step_context)

        assert result.result_type == ResultType.COMPLETED
        # Only tls-operator config applied
        self.jhelper.set_app_config.assert_called_once_with(
            "tls-operator",
            "openstack-infra",
            {"ca-common-name": "sunbeam"},
        )

    def test_run_skips_app_not_in_manifest(self, step_context):
        """Apps not in manifest are skipped."""
        self.manifest.core.software.charms.get = Mock(return_value=None)

        step = ReapplyInfraModelConfigStep(self.deployment, self.jhelper, self.manifest)
        result = step.run(step_context)

        assert result.result_type == ResultType.COMPLETED
        self.jhelper.set_app_config.assert_not_called()

    def test_run_empty_config_dict_skipped(self, step_context):
        """Apps with empty config dict are skipped."""
        clusterd_manifest = Mock()
        clusterd_manifest.config = {}  # Empty dict is falsy

        self.manifest.core.software.charms.get = Mock(return_value=clusterd_manifest)

        step = ReapplyInfraModelConfigStep(self.deployment, self.jhelper, self.manifest)
        result = step.run(step_context)

        assert result.result_type == ResultType.COMPLETED
        self.jhelper.set_app_config.assert_not_called()


class TestRefreshSnapStep:
    """Tests for RefreshSnapStep."""

    def setup_method(self):
        self.deployment = Mock()
        self.deployment.openstack_machines_model = "openstack-machines"
        self.jhelper = Mock()
        self.manifest = Mock()
        self.manifest.core.software.charms = {}
        self.manifest.find_charm.return_value = None

    def _make_application(self, unit_names: list[str]) -> Mock:
        """Return a Mock application whose .units dict maps names to Mock units."""
        app = Mock()
        app.units = {name: Mock() for name in unit_names}
        return app

    # ------------------------------------------------------------------
    # _refresh_snap_for_apps
    # ------------------------------------------------------------------

    def test_skips_app_not_deployed(self, step_context):
        """Application not found in model is silently skipped."""
        self.jhelper.get_application.side_effect = ApplicationNotFoundException(
            "not found"
        )
        step = RefreshSnapStep(self.deployment, self.jhelper, self.manifest)

        result = step._refresh_snap_for_apps(
            ["openstack-hypervisor"], "openstack-machines", step_context
        )

        assert result.result_type == ResultType.COMPLETED
        self.jhelper.run_action.assert_not_called()

    def test_runs_action_on_all_units(self, step_context):
        """refresh-snap is called once per unit for each app."""
        self.jhelper.get_application.return_value = self._make_application(
            ["openstack-hypervisor/0", "openstack-hypervisor/1"]
        )
        step = RefreshSnapStep(self.deployment, self.jhelper, self.manifest)

        result = step._refresh_snap_for_apps(
            ["openstack-hypervisor"], "openstack-machines", step_context
        )

        assert result.result_type == ResultType.COMPLETED
        assert self.jhelper.run_action.call_count == 2
        for unit in ("openstack-hypervisor/0", "openstack-hypervisor/1"):
            self.jhelper.run_action.assert_any_call(
                unit,
                "openstack-machines",
                "refresh-snap",
                timeout=600,
                action_params={"channel": versions.OPENSTACK_CHANNEL},
            )

    def test_returns_failed_when_action_fails(self, step_context):
        """A failed action on any unit returns FAILED immediately."""
        self.jhelper.get_application.return_value = self._make_application(
            ["openstack-hypervisor/0", "openstack-hypervisor/1"]
        )
        self.jhelper.run_action.side_effect = ActionFailedException("snap error")
        step = RefreshSnapStep(self.deployment, self.jhelper, self.manifest)

        result = step._refresh_snap_for_apps(
            ["openstack-hypervisor"], "openstack-machines", step_context
        )

        assert result.result_type == ResultType.FAILED
        assert "snap error" in result.message
        # Stopped after first unit failure
        assert self.jhelper.run_action.call_count == 1

    def test_multiple_apps_all_refreshed(self, step_context):
        """All apps in the list have refresh-snap run on their units."""

        def get_app(name, model):
            return self._make_application([f"{name}/0"])

        self.jhelper.get_application.side_effect = get_app
        step = RefreshSnapStep(self.deployment, self.jhelper, self.manifest)

        result = step._refresh_snap_for_apps(
            ["openstack-hypervisor", "cinder-volume"],
            "openstack-machines",
            step_context,
        )

        assert result.result_type == ResultType.COMPLETED
        assert self.jhelper.run_action.call_count == 2

    def test_partial_deployment_skips_missing_apps(self, step_context):
        """Apps not deployed are skipped; deployed apps are still refreshed."""

        def get_app(name, model):
            if name == "cinder-volume":
                raise ApplicationNotFoundException("not deployed")
            return self._make_application([f"{name}/0"])

        self.jhelper.get_application.side_effect = get_app
        step = RefreshSnapStep(self.deployment, self.jhelper, self.manifest)

        result = step._refresh_snap_for_apps(
            ["openstack-hypervisor", "cinder-volume"],
            "openstack-machines",
            step_context,
        )

        assert result.result_type == ResultType.COMPLETED
        # Only openstack-hypervisor/0 should be refreshed
        self.jhelper.run_action.assert_called_once_with(
            "openstack-hypervisor/0",
            "openstack-machines",
            "refresh-snap",
            timeout=600,
            action_params={"channel": versions.OPENSTACK_CHANNEL},
        )

    def test_empty_app_list_returns_completed(self, step_context):
        """Empty app list does nothing and returns COMPLETED."""
        step = RefreshSnapStep(self.deployment, self.jhelper, self.manifest)

        result = step._refresh_snap_for_apps([], "openstack-machines", step_context)

        assert result.result_type == ResultType.COMPLETED
        self.jhelper.get_application.assert_not_called()

    @pytest.mark.parametrize(
        "app_name",
        [
            "cinder-volume",
            "openstack-hypervisor",
            "openstack-network-agents",
            "epa-orchestrator",
            "manila-data",
        ],
    )
    @pytest.mark.parametrize("config", [{"snap-channel": "2026.1/candidate"}, {}, None])
    def test_explicit_channel_for_supported_machine_apps(
        self, app_name, config, step_context
    ):
        """Supported machine charms receive the manifest or release-default channel."""
        self.jhelper.get_application.return_value = self._make_application(
            [f"{app_name}/0"]
        )
        charm = CharmManifest(config=config) if config is not None else None
        if charm is not None:
            self.manifest.core.software.charms = {app_name: charm}
        self.manifest.find_charm.return_value = charm
        expected = (config or {}).get("snap-channel", versions.OPENSTACK_CHANNEL)
        step = RefreshSnapStep(self.deployment, self.jhelper, self.manifest)

        result = step._refresh_snap_for_apps(
            [app_name], "openstack-machines", step_context
        )

        assert result.result_type == ResultType.COMPLETED
        self.jhelper.run_action.assert_called_once_with(
            f"{app_name}/0",
            "openstack-machines",
            "refresh-snap",
            timeout=600,
            action_params={"channel": expected},
        )

    @pytest.mark.parametrize(
        "app_name",
        [
            "cinder-volume-noha",
            "sunbeam-clusterd",
            "consul-client-management",
            "consul-client-tenant",
            "consul-client-storage",
        ],
    )
    def test_other_apps_omit_channel_param(self, app_name, step_context):
        """Apps configured early or without a channel param omit action_params."""
        self.jhelper.get_application.return_value = self._make_application(
            [f"{app_name}/0"]
        )
        step = RefreshSnapStep(self.deployment, self.jhelper, self.manifest)

        result = step._refresh_snap_for_apps(
            [app_name], "openstack-machines", step_context
        )

        assert result.result_type == ResultType.COMPLETED
        self.jhelper.run_action.assert_called_once_with(
            f"{app_name}/0",
            "openstack-machines",
            "refresh-snap",
            timeout=600,
        )

    # ------------------------------------------------------------------
    # run()
    # ------------------------------------------------------------------

    @patch(f"{_INTRA_CHANNEL}.is_maas_deployment")
    def test_run_local_refreshes_machine_model_only(self, mock_is_maas, step_context):
        """Local deployment refreshes only the machines model."""
        mock_is_maas.return_value = False
        self.jhelper.get_application.side_effect = ApplicationNotFoundException("x")
        step = RefreshSnapStep(self.deployment, self.jhelper, self.manifest)

        result = step.run(step_context)

        assert result.result_type == ResultType.COMPLETED
        # All calls are for the machines model
        for c in self.jhelper.get_application.call_args_list:
            assert c.args[1] == "openstack-machines"

    @patch(f"{_INTRA_CHANNEL}.is_maas_deployment")
    def test_run_maas_also_refreshes_infra_model(self, mock_is_maas, step_context):
        """MAAS deployment also refreshes the infra model apps."""
        mock_is_maas.return_value = True
        self.deployment.infra_model = "openstack-infra"

        called_models: list[str] = []

        def get_app(name, model):
            called_models.append(model)
            raise ApplicationNotFoundException("not deployed")

        self.jhelper.get_application.side_effect = get_app
        step = RefreshSnapStep(self.deployment, self.jhelper, self.manifest)

        result = step.run(step_context)

        assert result.result_type == ResultType.COMPLETED
        assert "openstack-machines" in called_models
        assert "openstack-infra" in called_models

    @patch(f"{_INTRA_CHANNEL}.is_maas_deployment")
    def test_run_machine_failure_halts_before_infra(self, mock_is_maas, step_context):
        """Failure in machines model prevents infra model refresh."""
        mock_is_maas.return_value = True
        self.deployment.infra_model = "openstack-infra"

        self.jhelper.get_application.return_value = self._make_application(
            ["openstack-hypervisor/0"]
        )
        self.jhelper.run_action.side_effect = ActionFailedException("disk full")
        step = RefreshSnapStep(self.deployment, self.jhelper, self.manifest)

        result = step.run(step_context)

        assert result.result_type == ResultType.FAILED
        assert "disk full" in result.message
        # No infra-model get_application calls should have happened
        infra_calls = [
            c
            for c in self.jhelper.get_application.call_args_list
            if c.args[1] == "openstack-infra"
        ]
        assert infra_calls == []

    @patch(f"{_INTRA_CHANNEL}.is_maas_deployment")
    def test_run_uses_correct_snap_app_lists(self, mock_is_maas, step_context):
        """run() passes SNAP_APPS_MACHINE_MODEL and SNAP_APPS_INFRA_MODEL."""
        mock_is_maas.return_value = True
        self.deployment.infra_model = "openstack-infra"

        queried: dict[str, list[str]] = {
            "openstack-machines": [],
            "openstack-infra": [],
        }

        def get_app(name, model):
            queried[model].append(name)
            raise ApplicationNotFoundException("not deployed")

        self.jhelper.get_application.side_effect = get_app
        step = RefreshSnapStep(self.deployment, self.jhelper, self.manifest)
        step.run(step_context)

        assert set(queried["openstack-machines"]) == set(SNAP_APPS_MACHINE_MODEL)
        assert set(queried["openstack-infra"]) == set(SNAP_APPS_INFRA_MODEL)

    @patch(f"{_INTRA_CHANNEL}.is_maas_deployment")
    def test_get_plan_includes_refresh_snap_step(self, mock_is_maas):
        """LatestInChannelCoordinator plan includes RefreshSnapStep."""
        mock_is_maas.return_value = False

        deployment = Mock()
        deployment.openstack_machines_model = "openstack-machines"
        deployment.get_tfhelper = Mock(return_value=Mock())
        ovn_manager = Mock()
        ovn_manager.get_roles_for_microovn.return_value = []
        deployment.get_ovn_manager = Mock(return_value=ovn_manager)
        client = Mock()
        client.cluster.list_nodes_by_role.return_value = []
        client.cluster.get_storage_backends.return_value.root = []
        jhelper = Mock()
        manifest = Mock()

        coordinator = LatestInChannelCoordinator(deployment, client, jhelper, manifest)
        plan = coordinator.get_plan()

        step_types = [type(s) for s in plan]
        assert RefreshSnapStep in step_types
        assert ValidateInfraAppsStep in step_types
        # Validation runs before the charm refresh
        assert step_types.index(ValidateInfraAppsStep) < step_types.index(
            LatestInChannel
        )

    @patch(f"{_INTRA_CHANNEL}.is_maas_deployment")
    def test_refresh_snap_step_placed_after_charm_refresh(self, mock_is_maas):
        """RefreshSnapStep must appear after LatestInChannel in the plan."""
        mock_is_maas.return_value = False

        deployment = Mock()
        deployment.openstack_machines_model = "openstack-machines"
        deployment.get_tfhelper = Mock(return_value=Mock())
        ovn_manager = Mock()
        ovn_manager.get_roles_for_microovn.return_value = []
        deployment.get_ovn_manager = Mock(return_value=ovn_manager)
        client = Mock()
        client.cluster.list_nodes_by_role.return_value = []
        client.cluster.get_storage_backends.return_value.root = []
        jhelper = Mock()
        manifest = Mock()

        coordinator = LatestInChannelCoordinator(deployment, client, jhelper, manifest)
        plan = coordinator.get_plan()

        step_types = [type(s) for s in plan]
        assert step_types.index(RefreshSnapStep) > step_types.index(LatestInChannel)
