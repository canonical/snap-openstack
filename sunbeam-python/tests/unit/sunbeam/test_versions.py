# SPDX-FileCopyrightText: 2026 - Canonical Ltd
# SPDX-License-Identifier: Apache-2.0

import pytest
from snaphelpers import NotASnapError

from sunbeam.versions import _deployment_openstack_channel


@pytest.mark.parametrize("risk", ["stable", "candidate", "beta", "edge"])
def test_openstack_channel_uses_configured_deployment_risk(mocker, risk):
    snap = mocker.patch("snaphelpers.Snap").return_value
    snap.config.get.return_value = risk

    assert _deployment_openstack_channel("2026.1") == f"2026.1/{risk}"
    snap.config.get.assert_called_once_with("deployment.risk")


def test_openstack_channel_defaults_to_stable_outside_snap(mocker):
    mocker.patch("snaphelpers.Snap", side_effect=NotASnapError)

    assert _deployment_openstack_channel("2026.1") == "2026.1/stable"
