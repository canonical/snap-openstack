# SPDX-FileCopyrightText: 2026 - Canonical Ltd
# SPDX-License-Identifier: Apache-2.0

from unittest.mock import Mock

import pytest

from sunbeam.core.common import ResultType
from sunbeam.core.juju import ApplicationReadiness, JujuException
from sunbeam.steps.readiness import WaitForFeatureReadyStep, application_readiness


def test_application_readiness_uses_deployment_status_exceptions():
    assert application_readiness(["ceilometer", "traefik-public", "nova-mysql"]) == {
        "ceilometer": ApplicationReadiness(),
        "traefik-public": ApplicationReadiness(
            status=["active", "maintenance"], agent_status=["idle", "executing"]
        ),
        "nova-mysql": ApplicationReadiness(
            status=["active"], agent_status=["idle", "executing"]
        ),
    }


def test_final_step_reports_progress_and_completes(mocker, step_context):
    jhelper = Mock()
    requirements = {"machines": {"collector": ApplicationReadiness()}}
    step = WaitForFeatureReadyStep(jhelper, requirements, 60)
    update = mocker.patch.object(step, "update_status")

    def wait(requirements, timeout, *, progress):
        progress("Confirming feature readiness (1/3)")

    jhelper.wait_until_models_ready.side_effect = wait
    result = step.run(step_context)

    assert result.result_type == ResultType.COMPLETED
    assert jhelper.wait_until_models_ready.call_args.args == (requirements, 60)
    update.assert_called_once_with(step_context, "Confirming feature readiness (1/3)")


@pytest.mark.parametrize(
    "error",
    [
        TimeoutError("collector/2 executing"),
        JujuException("machines: controller unavailable"),
        ValueError("no readiness targets"),
    ],
)
def test_final_step_propagates_failure(error, step_context):
    jhelper = Mock()
    requirements = {"machines": {"collector": ApplicationReadiness()}}
    jhelper.wait_until_models_ready.side_effect = error
    result = WaitForFeatureReadyStep(jhelper, requirements, 60).run(step_context)
    assert result.result_type == ResultType.FAILED
    assert result.message == str(error)
