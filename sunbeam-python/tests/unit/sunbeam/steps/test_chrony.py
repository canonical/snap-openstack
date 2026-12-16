# SPDX-FileCopyrightText: 2026 - Canonical Ltd
# SPDX-License-Identifier: Apache-2.0

from unittest.mock import MagicMock, Mock

import pytest

from sunbeam import versions
from sunbeam.core.common import Result, ResultType
from sunbeam.core.juju import (
    ApplicationNotFoundException,
    JujuException,
    ModelNotFoundException,
)
from sunbeam.core.manifest import CharmManifest
from sunbeam.steps.chrony import (
    APPLICATION,
    CHRONY_CLIENT_APP_TIMEOUT,
    DeployChronyClientInfraStep,
    chrony_client_config,
    ntp_servers_to_sources,
)
from sunbeam.steps.sunbeam_machine import (
    SUBORDINATE_APPLICATIONS,
    DeploySunbeamMachineApplicationStep,
)

INFRA_MODEL = "openstack-infra"


def _manifest(ntp_servers=None, charm_manifest=None):
    manifest = MagicMock()
    manifest.core.config.ntp_servers = ntp_servers
    manifest.core.software.charms = (
        {APPLICATION: charm_manifest} if charm_manifest else {}
    )
    return manifest


def test_chrony_client_is_a_default_machine_charm():
    assert versions.MACHINE_CHARMS[APPLICATION] == versions.CHRONY_CLIENT_CHANNEL
    assert versions.DEPLOY_SUNBEAM_MACHINE_TFVAR_MAP["charms"][APPLICATION] == {
        "channel": "charm_chrony_client_channel",
        "revision": "charm_chrony_client_revision",
        "config": "charm_chrony_client_config",
    }


def test_chrony_client_destroyed_with_sunbeam_machine():
    assert APPLICATION in SUBORDINATE_APPLICATIONS


@pytest.mark.parametrize(
    "servers,expected",
    [
        (["ntp1.example.com"], "ntp://ntp1.example.com"),
        (
            ["ntp1.example.com", "ntp2.example.com"],
            "ntp://ntp1.example.com,ntp://ntp2.example.com",
        ),
        (["192.0.2.10"], "ntp://192.0.2.10"),
        (["2001:db8::1"], "ntp://[2001:db8::1]"),
    ],
)
def test_ntp_servers_to_sources(servers, expected):
    assert ntp_servers_to_sources(servers) == expected


class TestChronyClientConfig:
    def test_no_override_keeps_charm_defaults(self):
        assert chrony_client_config(_manifest(None)) == {}

    def test_override(self):
        manifest = _manifest(["ntp1.example.com", "ntp2.example.com"])
        assert chrony_client_config(manifest) == {
            "sources": "ntp://ntp1.example.com,ntp://ntp2.example.com"
        }


class TestDeploySunbeamMachineChronyTfvars:
    def _step(self, manifest):
        return DeploySunbeamMachineApplicationStep(
            MagicMock(), Mock(), Mock(), Mock(), manifest, "openstack-machines"
        )

    def test_null_sources_without_override(self):
        manifest = _manifest(None)
        tfvars = self._step(manifest).extra_tfvars()
        # Always present: None clears a previous override on reapply.
        assert "chrony_ntp_sources" in tfvars
        assert tfvars["chrony_ntp_sources"] is None
        # sources must not go through the charm config map, which is merged
        # (not replaced) when it is not empty and would keep a stale value.
        assert "charm_chrony_client_config" not in tfvars

    def test_sources_with_override(self):
        manifest = _manifest(["ntp1.example.com"])
        tfvars = self._step(manifest).extra_tfvars()
        assert tfvars["chrony_ntp_sources"] == "ntp://ntp1.example.com"


class TestDeploySunbeamMachineWaitsForChrony:
    """sunbeam-machine reports success only once chrony-client is active."""

    @pytest.fixture
    def jhelper(self):
        jhelper = Mock()
        jhelper.get_application.return_value = Mock(units={"sunbeam-machine/0": Mock()})
        return jhelper

    @pytest.fixture
    def base_run(self, mocker):
        return mocker.patch(
            "sunbeam.core.steps.DeployMachineApplicationStep.run",
            return_value=Result(ResultType.COMPLETED),
        )

    def _step(self, jhelper):
        return DeploySunbeamMachineApplicationStep(
            MagicMock(), Mock(), Mock(), jhelper, _manifest(), "openstack-machines"
        )

    def test_waits_for_chrony_client_active(self, jhelper, base_run, step_context):
        result = self._step(jhelper).run(step_context)

        assert result.result_type == ResultType.COMPLETED
        jhelper.wait_application_ready.assert_called_once_with(
            APPLICATION,
            "openstack-machines",
            accepted_status=["active"],
            timeout=CHRONY_CLIENT_APP_TIMEOUT,
        )

    def test_chrony_client_not_ready_fails(self, jhelper, base_run, step_context):
        jhelper.wait_application_ready.side_effect = TimeoutError("timed out")

        result = self._step(jhelper).run(step_context)

        assert result.result_type == ResultType.FAILED
        assert "chrony-client is not ready" in result.message
        assert "core.software.charms.chrony-client" in result.message

    def test_no_principal_units_skips_wait(self, jhelper, base_run, step_context):
        jhelper.get_application.return_value = Mock(units={})

        result = self._step(jhelper).run(step_context)

        assert result.result_type == ResultType.COMPLETED
        jhelper.wait_application_ready.assert_not_called()

    def test_base_failure_skips_wait(self, jhelper, base_run, step_context):
        base_run.return_value = Result(ResultType.FAILED, "terraform failed")

        result = self._step(jhelper).run(step_context)

        assert result.result_type == ResultType.FAILED
        assert result.message == "terraform failed"
        jhelper.get_application.assert_not_called()
        jhelper.wait_application_ready.assert_not_called()

    def test_wait_disabled_skips_wait(self, jhelper, base_run, step_context):
        step = self._step(jhelper)
        step.wait_for_readiness = False

        assert step.run(step_context).result_type == ResultType.COMPLETED
        jhelper.wait_application_ready.assert_not_called()


class TestDeployChronyClientInfraStep:
    @pytest.fixture
    def jhelper(self):
        jhelper = Mock()
        principal = Mock(base=Mock(channel="26.04"))
        principal.base.name = "ubuntu"

        def get_application(name, model):
            if name == APPLICATION:
                raise ApplicationNotFoundException("chrony-client not found")
            return principal

        jhelper.get_application.side_effect = get_application
        jhelper.are_integrated.return_value = False
        return jhelper

    def test_is_skip_missing_model(self, jhelper, step_context):
        jhelper.get_application.side_effect = ModelNotFoundException("missing")
        step = DeployChronyClientInfraStep(jhelper, _manifest(), INFRA_MODEL)
        assert step.is_skip(step_context).result_type == ResultType.FAILED

    def test_is_skip_missing_principal(self, jhelper, step_context):
        jhelper.get_application.side_effect = ApplicationNotFoundException("x")
        step = DeployChronyClientInfraStep(jhelper, _manifest(), INFRA_MODEL)
        assert step.is_skip(step_context).result_type == ResultType.FAILED

    def test_is_skip_never_skips(self, jhelper, step_context):
        jhelper.get_application.side_effect = None
        step = DeployChronyClientInfraStep(jhelper, _manifest(), INFRA_MODEL)
        assert step.is_skip(step_context).result_type == ResultType.COMPLETED

    def test_run_fresh_deploy_default_sources(self, jhelper, step_context):
        step = DeployChronyClientInfraStep(jhelper, _manifest(), INFRA_MODEL)

        result = step.run(step_context)

        assert result.result_type == ResultType.COMPLETED
        jhelper.deploy.assert_called_once_with(
            APPLICATION,
            APPLICATION,
            INFRA_MODEL,
            channel=versions.CHRONY_CLIENT_CHANNEL,
            revision=None,
            config=None,
            base="ubuntu@26.04",
            subordinate=True,
        )
        jhelper.integrate.assert_called_once_with(
            INFRA_MODEL, APPLICATION, "sunbeam-clusterd", "juju-info"
        )
        jhelper.set_app_config.assert_not_called()
        jhelper.reset_app_config.assert_called_once_with(
            APPLICATION, INFRA_MODEL, ["sources"]
        )
        jhelper.wait_application_ready.assert_called_once()

    def test_run_deploys_subordinate_without_units(self, jhelper, step_context):
        """Regression: chrony-client must be deployed with no units/placement."""
        step = DeployChronyClientInfraStep(jhelper, _manifest(), INFRA_MODEL)

        assert step.run(step_context).result_type == ResultType.COMPLETED
        kwargs = jhelper.deploy.call_args.kwargs
        assert kwargs["subordinate"] is True
        assert "num_units" not in kwargs
        assert "to" not in kwargs

    def test_run_fresh_deploy_with_override(self, jhelper, step_context):
        manifest = _manifest(
            ["ntp1.example.com"],
            CharmManifest(channel="latest/edge", revision=150),
        )
        step = DeployChronyClientInfraStep(jhelper, manifest, INFRA_MODEL)

        assert step.run(step_context).result_type == ResultType.COMPLETED
        jhelper.deploy.assert_called_once_with(
            APPLICATION,
            APPLICATION,
            INFRA_MODEL,
            channel="latest/edge",
            revision=150,
            config={"sources": "ntp://ntp1.example.com"},
            base="ubuntu@26.04",
            subordinate=True,
        )
        jhelper.set_app_config.assert_called_once_with(
            APPLICATION, INFRA_MODEL, {"sources": "ntp://ntp1.example.com"}
        )
        jhelper.reset_app_config.assert_not_called()

    def test_run_is_idempotent(self, jhelper, step_context):
        """Existing application and relation are kept, config re-applied."""
        jhelper.get_application.side_effect = None
        jhelper.are_integrated.return_value = True
        step = DeployChronyClientInfraStep(
            jhelper, _manifest(["ntp1.example.com"]), INFRA_MODEL
        )

        assert step.run(step_context).result_type == ResultType.COMPLETED
        jhelper.deploy.assert_not_called()
        jhelper.integrate.assert_not_called()
        jhelper.set_app_config.assert_called_once_with(
            APPLICATION, INFRA_MODEL, {"sources": "ntp://ntp1.example.com"}
        )

    def test_run_removed_override_resets_sources(self, jhelper, step_context):
        jhelper.get_application.side_effect = None
        jhelper.are_integrated.return_value = True
        step = DeployChronyClientInfraStep(jhelper, _manifest(None), INFRA_MODEL)

        assert step.run(step_context).result_type == ResultType.COMPLETED
        jhelper.reset_app_config.assert_called_once_with(
            APPLICATION, INFRA_MODEL, ["sources"]
        )

    def test_run_removed_override_resets_sources_with_other_config(
        self, jhelper, step_context
    ):
        """Regression: other chrony-client config must not keep old sources."""
        jhelper.get_application.side_effect = None
        jhelper.are_integrated.return_value = True
        manifest = _manifest(None, CharmManifest(config={"log-level": "debug"}))
        step = DeployChronyClientInfraStep(jhelper, manifest, INFRA_MODEL)

        assert step.run(step_context).result_type == ResultType.COMPLETED
        jhelper.set_app_config.assert_called_once_with(
            APPLICATION, INFRA_MODEL, {"log-level": "debug"}
        )
        jhelper.reset_app_config.assert_called_once_with(
            APPLICATION, INFRA_MODEL, ["sources"]
        )

    def test_run_override_with_other_config_keeps_sources(self, jhelper, step_context):
        jhelper.get_application.side_effect = None
        jhelper.are_integrated.return_value = True
        manifest = _manifest(
            ["ntp1.example.com"], CharmManifest(config={"log-level": "debug"})
        )
        step = DeployChronyClientInfraStep(jhelper, manifest, INFRA_MODEL)

        assert step.run(step_context).result_type == ResultType.COMPLETED
        jhelper.set_app_config.assert_called_once_with(
            APPLICATION,
            INFRA_MODEL,
            {"sources": "ntp://ntp1.example.com", "log-level": "debug"},
        )
        jhelper.reset_app_config.assert_not_called()

    def test_run_manifest_charm_config_wins(self, jhelper, step_context):
        manifest = _manifest(
            ["ntp1.example.com"],
            CharmManifest(config={"sources": "nts://time.example.com"}),
        )
        step = DeployChronyClientInfraStep(jhelper, manifest, INFRA_MODEL)

        assert step.run(step_context).result_type == ResultType.COMPLETED
        jhelper.set_app_config.assert_called_once_with(
            APPLICATION, INFRA_MODEL, {"sources": "nts://time.example.com"}
        )
        jhelper.reset_app_config.assert_not_called()

    def test_run_juju_error_fails(self, jhelper, step_context):
        jhelper.deploy.side_effect = JujuException("boom")
        step = DeployChronyClientInfraStep(jhelper, _manifest(), INFRA_MODEL)

        result = step.run(step_context)

        assert result.result_type == ResultType.FAILED
        assert "boom" in result.message
        assert "core.software.charms.chrony-client" in result.message
        jhelper.wait_application_ready.assert_not_called()

    def test_run_not_ready_fails(self, jhelper, step_context):
        jhelper.wait_application_ready.side_effect = TimeoutError("timed out")
        step = DeployChronyClientInfraStep(jhelper, _manifest(), INFRA_MODEL)

        result = step.run(step_context)

        assert result.result_type == ResultType.FAILED
        assert result.message == "timed out"
