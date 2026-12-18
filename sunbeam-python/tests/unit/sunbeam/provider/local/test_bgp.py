# SPDX-FileCopyrightText: 2026 - Canonical Ltd
# SPDX-License-Identifier: Apache-2.0

import json
from unittest.mock import MagicMock, Mock

import pytest
import tenacity
from openstack.exceptions import HttpException
from openstack.network.v2.network import Network
from requests import Response

from sunbeam.clusterd.service import ConfigItemNotFoundException
from sunbeam.core.common import Result, ResultType
from sunbeam.core.manifest import Manifest
from sunbeam.provider.local.bgp import INTENT_KEY, resolve_hosts
from sunbeam.provider.local.steps import LocalSetOpenStackNetworkAgentsStep
from sunbeam.steps.bgp import ConfigureBGPIntentStep

HOST = "node1.lab"


def make_manifest(mode, local_address=None):
    peer = (
        {"peer-address-source": "derived"}
        if mode == "numbered"
        else {"peer-address": "fe80::a"}
    )
    host = {
        "rack": "rack-a",
        "uplink": "leaf-a",
        "bridge": "br-bgp",
        "interface": "fabric0",
        "router-id": "10.77.42.11",
    }
    if local_address:
        host["local-address"] = local_address
    return Manifest.model_validate(
        {
            "core": {
                "config": {
                    "external-networks": {
                        "physnet1": {
                            "network_type": "flat",
                            "routing": "bgp-unicast",
                        }
                    },
                    "bgp": {
                        "peering-mode": mode,
                        "local-asn-range": [4200010000, 4200010001],
                        "racks": {
                            "rack-a": {
                                "uplinks": {"leaf-a": {"peer-asn": 4200000001, **peer}}
                            }
                        },
                        "hosts": {HOST: host},
                    },
                }
            }
        }
    )


@pytest.mark.parametrize(
    "mode,address,expected_peer",
    [
        ("numbered", "198.18.1.1/30", "4200000001@198.18.1.2"),
        ("unnumbered", None, "4200000001@fe80::a"),
    ],
)
def test_network_agent_uses_existing_bridge(mode, address, expected_peer):
    manifest = make_manifest(mode, address)
    client = Mock()
    client.cluster.get_node_info.side_effect = lambda name: {
        "role": ["network"] if name == HOST else ["compute"]
    }
    step = LocalSetOpenStackNetworkAgentsStep(
        client, [HOST, "compute-only.lab"], Mock(), "machines", manifest=manifest
    )
    assert not step.has_prompts()
    assert step.is_skip(Mock()).result_type == ResultType.COMPLETED
    assert step.bridge_mappings == {
        HOST: "br-physnet1:physnet1 br-bgp:br-bgp:fabric0:existing"
    }
    assert step._network_action_parameters("compute-only.lab") == {}
    [uplink] = json.loads(step._network_action_parameters(HOST)["bgp-bridge-config"])[
        "uplinks"
    ]
    assert uplink["mode"] == "existing"
    assert uplink["peer"] == expected_peer
    assert uplink.get("local-address") == address


@pytest.mark.parametrize(
    "mode,address,error",
    [
        ("numbered", None, "requires local-address"),
        ("numbered", "198.18.1.2/30", "first usable address"),
        ("unnumbered", "198.18.1.1/30", "cannot specify local-address"),
    ],
)
def test_rejects_inconsistent_operator_addresses(mode, address, error):
    config = make_manifest(mode, address).core.config.active_bgp
    with pytest.raises(ValueError, match=error):
        resolve_hosts(config)


@pytest.fixture
def late_bgp(mocker):
    manifest = make_manifest("unnumbered")
    read_intent = mocker.patch("sunbeam.provider.common.bgp.read_config")
    read_intent.side_effect = ConfigItemNotFoundException
    save_intent = mocker.patch("sunbeam.provider.common.bgp.update_config")
    connection = MagicMock()
    connection.network.networks.return_value = [
        Network(id="tenant", provider_network_type="geneve", is_router_external=False)
    ]
    connection.network.extensions.return_value = [Mock(alias="ovn-bgp")]
    connect = mocker.patch("sunbeam.steps.bgp.get_admin_connection")
    connect.return_value.__enter__.return_value = connection
    juju = Mock()
    juju.get_app_config.return_value = {"enable-ovn-bgp": False}
    network_settings = Mock()
    network_settings.is_skip.return_value = Result(ResultType.COMPLETED)
    step = ConfigureBGPIntentStep(
        Mock(),
        Mock(),
        manifest,
        juju,
        juju,
        state_key=INTENT_KEY,
        provider="manual",
        network_settings=network_settings,
    )
    return step, connection, read_intent, save_intent


def test_late_enablement_activates_neutron_and_records_intent(late_bgp):
    step, connection, read_intent, save_intent = late_bgp
    calls = Mock()
    calls.attach_mock(step.network_settings.is_skip, "validate")
    calls.attach_mock(connection.network.networks, "check_networks")
    calls.attach_mock(step.jhelper.set_app_config, "enable_neutron")
    calls.attach_mock(connection.network.extensions, "verify_api")
    calls.attach_mock(save_intent, "save")

    assert step.run(Mock()).result_type == ResultType.COMPLETED
    assert [call[0] for call in calls.mock_calls] == [
        "validate",
        "check_networks",
        "enable_neutron",
        "verify_api",
        "save",
    ]
    step.jhelper.set_app_config.assert_called_once_with(
        "neutron", "openstack", {"enable-ovn-bgp": True}
    )
    assert step.manifest.core.software.charms["neutron-k8s"].config == {
        "enable-ovn-bgp": True
    }

    # A retry after provider creation must use the persisted intent.
    read_intent.side_effect = None
    read_intent.return_value = save_intent.call_args.args[2]
    connection.network.networks.reset_mock()
    assert step.run(Mock()).result_type == ResultType.COMPLETED
    connection.network.networks.assert_not_called()
    save_intent.assert_called_once()


@pytest.mark.parametrize(
    "provider_fields",
    [
        {"is_router_external": True},
        {"provider_physical_network": "other-physnet"},
        {"segments": [{"provider:physical_network": "physnet1"}]},
    ],
)
def test_late_enablement_rejects_existing_provider_networks(late_bgp, provider_fields):
    step, connection, _, save_intent = late_bgp
    connection.network.networks.return_value = [
        Network(id="provider", name="external-network", **provider_fields)
    ]
    result = step.run(Mock())
    assert result.result_type == ResultType.FAILED
    assert "external-network" in result.message
    step.jhelper.set_app_config.assert_not_called()
    save_intent.assert_not_called()


def test_late_enablement_waits_for_extension_after_neutron_reload(late_bgp, mocker):
    step, connection, _, save_intent = late_bgp
    mocker.patch(
        "sunbeam.steps.bgp.tenacity.wait_fixed", return_value=tenacity.wait_none()
    )
    unavailable = Response()
    unavailable.status_code = 503
    connection.network.extensions.side_effect = [
        HttpException(response=unavailable),
        [],
        [Mock(alias="ovn-bgp")],
    ]
    assert step.run(Mock()).result_type == ResultType.COMPLETED
    assert connection.network.extensions.call_count == 3
    save_intent.assert_called_once()


def test_late_enablement_does_not_store_intent_on_neutron_failure(late_bgp, mocker):
    step, connection, _, save_intent = late_bgp
    mocker.patch(
        "sunbeam.steps.bgp.tenacity.stop_after_delay",
        return_value=tenacity.stop_after_attempt(1),
    )
    connection.network.extensions.return_value = []
    result = step.run(Mock())
    assert result.result_type == ResultType.FAILED
    assert "retry" in result.message
    save_intent.assert_not_called()

    step.jhelper.get_app_config.return_value = {"enable-ovn-bgp": True}
    connection.network.extensions.return_value = [Mock(alias="ovn-bgp")]
    assert step.run(Mock()).result_type == ResultType.COMPLETED
    save_intent.assert_called_once()
    step.jhelper.set_app_config.assert_called_once()
