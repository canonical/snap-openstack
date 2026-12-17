# SPDX-FileCopyrightText: 2026 - Canonical Ltd
# SPDX-License-Identifier: Apache-2.0

"""Final readiness checks for feature enablement."""

from collections.abc import Collection

from sunbeam.core.common import BaseStep, Result, ResultType, StepContext
from sunbeam.core.juju import ApplicationReadiness, JujuException, JujuHelper
from sunbeam.steps.openstack import build_overlay_dict


def application_readiness(apps: Collection[str]) -> dict[str, ApplicationReadiness]:
    """Reuse the deployment status exceptions for the named applications."""
    overlays = build_overlay_dict(list(apps))
    return {
        app: ApplicationReadiness(
            status=overlays.get(app, {}).get("status") or ("active",),
            agent_status=overlays.get(app, {}).get("agent_status") or ("idle",),
        )
        for app in apps
    }


class WaitForFeatureReadyStep(BaseStep):
    """Check the complete affected scope after all enablement mutations."""

    def __init__(
        self,
        jhelper: JujuHelper,
        requirements: dict[str, dict[str, ApplicationReadiness]],
        timeout: int,
    ):
        super().__init__("Wait for feature readiness", "Waiting for feature readiness")
        self.jhelper = jhelper
        self.requirements = requirements
        self.timeout = timeout

    def run(self, context: StepContext) -> Result:
        """Freeze intended targets and wait for complete passing rounds."""
        try:
            self.jhelper.wait_until_models_ready(
                self.requirements,
                self.timeout,
                progress=lambda message: self.update_status(context, message),
            )
        except (JujuException, TimeoutError, ValueError) as exc:
            return Result(ResultType.FAILED, str(exc))
        return Result(ResultType.COMPLETED)
