# SPDX-FileCopyrightText: 2026 - Canonical Ltd
# SPDX-License-Identifier: Apache-2.0

import json
from unittest.mock import Mock, call, patch

import pytest
from click.testing import CliRunner
from maas.client.bones import CallError
from pydantic import ValidationError

from sunbeam.clusterd.service import ConfigItemNotFoundException
from sunbeam.core.common import Result, ResultType
from sunbeam.core.juju import ActionFailedException, UnitNotFoundException
from sunbeam.core.manifest import CharmManifest, CoreConfig, Manifest
from sunbeam.provider.maas import bgp, commands
from sunbeam.provider.maas.steps import (
    MaasDeployMachinesStep,
    MaasMarkBGPProviderStep,
    MaasSetOpenStackNetworkAgentsStep,
)


@pytest.fixture
def config():
    return {
        "external-networks": {
            "physnet1": {"network_type": "flat", "routing": "bgp-unicast"}
        },
        "bgp": {
            "peering-mode": "unnumbered",
            "local-asn-range": [4200010000, 4200010002],
            "racks": {
                "rack-a": {
                    "uplinks": {
                        "leaf-a": {"peer-asn": 4200000001, "peer-address": "fe80::a"},
                    }
                }
            },
        },
    }


@pytest.fixture
def machine():
    return {
        "hostname": "compute-1",
        "system_id": "abcd12",
        "zone": "rack-a",
        "nics": [
            {"id": 5, "name": "ens8", "type": "physical", "tags": ["bgp:leaf-a"]},
            {
                "id": 6,
                "name": "br-bgp",
                "type": "bridge",
                "tags": [],
                "parents": ["ens8"],
                "params": {"bridge_type": "ovs"},
            },
        ],
    }


@pytest.fixture
def cluster():
    client = Mock()
    state = {}

    def get_config(key):
        if key not in state:
            raise ConfigItemNotFoundException()
        return state[key]

    def update(key, value):
        state[key] = value

    client.cluster.get_config.side_effect = get_config
    client.cluster.update_config.side_effect = update
    return client


@pytest.mark.parametrize(
    ("bgp_enabled", "registration_status"),
    [
        (False, ResultType.SKIPPED),
        (True, ResultType.SKIPPED),
        (True, ResultType.COMPLETED),
    ],
)
def test_deploy_reconciles_bgp_after_control_plane(
    config, mocker, bgp_enabled, registration_status
):
    deployment = Mock(openstack_machines_model="machines")
    manifest = (
        Manifest.model_validate({"core": {"config": config}})
        if bgp_enabled
        else Manifest()
    )
    deployment.get_manifest.return_value = manifest
    deployment.get_ovn_manager.return_value.get_roles_for_microovn.return_value = [
        "compute",
        "control",
        "network",
    ]
    deployment.get_client.return_value.cluster.list_nodes_by_role.side_effect = (
        lambda role: [
            {"name": name}
            for name in {
                "control": ["control"],
                "compute": ["control", "compute"],
                "network": ["existing", "new"],
                "storage": ["control"],
            }.get(role, [])
        ]
    )
    mocker.patch.object(commands, "run_preflight_checks")
    mocker.patch.object(commands, "DeploymentsConfig")
    mocker.patch.object(commands.MaasClient, "from_deployment")
    mocker.patch.object(commands, "JujuHelper")
    mocker.patch.object(commands, "read_config", return_value={})
    mocker.patch.object(commands, "prepare_bgp_deployment")
    record = mocker.patch.object(commands, "record_bgp_configuration")
    registration_result = Result(
        registration_status,
        "Provider is pending" if registration_status == ResultType.SKIPPED else None,
    )
    run_plan = mocker.patch.object(
        commands,
        "run_plan",
        side_effect=lambda plan, *_: {
            type(step).__name__: registration_result
            for step in plan
            if isinstance(step, MaasMarkBGPProviderStep)
        },
    )

    result = CliRunner().invoke(commands.deploy, obj=deployment, catch_exceptions=False)

    assert result.exit_code == 0, result.exception
    plan = run_plan.call_args.args[0]
    steps = [type(step) for step in plan]
    if not bgp_enabled:
        assert MaasSetOpenStackNetworkAgentsStep not in steps
        assert MaasMarkBGPProviderStep not in steps
        record.assert_not_called()
        return
    settings_index = steps.index(MaasSetOpenStackNetworkAgentsStep)
    registration_index = steps.index(MaasMarkBGPProviderStep)
    assert (
        steps.index(commands.DeployControlPlaneStep)
        < settings_index
        < registration_index
        < steps.index(commands.SetBootstrapped)
    )
    settings = plan[settings_index]
    registration = plan[registration_index]
    assert settings.names == ["existing", "new", "control", "compute"]
    assert registration.network_nodes == ["existing", "new"]
    assert registration.network_settings is settings
    assert registration.physnet == "physnet1"
    assert ("Provider is pending" in result.output) == (
        registration_status == ResultType.SKIPPED
    )
    record.assert_called_once_with(
        deployment.get_client.return_value,
        bgp.INTENT_KEY,
        settings,
        registration_result,
    )


def test_reject_vlan_in_bgp_deployment(config):
    config["external-networks"]["other"] = {"network_type": "vlan"}
    with pytest.raises(ValidationError, match="exactly one flat"):
        CoreConfig.model_validate(config)


def test_reject_non_link_local_peer(config):
    config["bgp"]["racks"]["rack-a"]["uplinks"]["leaf-a"]["peer-address"] = (
        "2001:db8::1"
    )
    with pytest.raises(ValidationError, match="IPv6 link-local"):
        CoreConfig.model_validate(config)


@pytest.mark.parametrize(
    ("address", "subnet", "peer_address", "expected"),
    [
        ("192.0.2.1", "192.0.2.0/30", None, "192.0.2.2"),
        ("192.0.2.4", "192.0.2.4/31", None, "192.0.2.5"),
        ("192.0.2.9", "192.0.2.0/26", None, "192.0.2.2"),
        ("192.0.2.9", "192.0.2.0/26", "192.0.2.2", "192.0.2.2"),
        ("192.0.2.9", "192.0.2.9/32", "192.0.2.2", "192.0.2.2"),
    ],
)
def test_numbered_resolves_static_bridge_transit(
    config, machine, address, subnet, peer_address, expected
):
    config["bgp"]["peering-mode"] = "numbered"
    peer = config["bgp"]["racks"]["rack-a"]["uplinks"]["leaf-a"]
    if peer_address is None:
        del peer["peer-address"]
        peer["peer-address-source"] = "derived"
    else:
        peer["peer-address"] = peer_address
    machine["nics"][1]["links"] = [
        {"mode": "static", "ip_address": address, "subnet": {"cidr": subnet}}
    ]

    (uplink,) = bgp.resolve_uplinks(
        CoreConfig.model_validate(config).bgp, machine, physnet="physnet1"
    )
    assert uplink == {
        "bridge": "br-bgp",
        "interface": "ens8",
        "local-address": f"{address}/{subnet.split('/')[-1]}",
        "peer": f"4200000001@{expected}",
    }


def test_numbered_requires_maas_static_bridge_allocation(config, machine):
    config["bgp"]["peering-mode"] = "numbered"
    config["bgp"]["racks"]["rack-a"]["uplinks"]["leaf-a"]["peer-address"] = "192.0.2.2"
    fabric = CoreConfig.model_validate(config).bgp
    machine["nics"][1]["links"] = [
        {"mode": "dhcp", "ip_address": "192.0.2.1", "subnet": {"cidr": "192.0.2.0/30"}}
    ]
    with pytest.raises(ValueError, match="exactly one static IPv4"):
        bgp.resolve_uplinks(fabric, machine, physnet="physnet1")
    del machine["nics"][1]
    with pytest.raises(ValueError, match="requires a MAAS OVS bridge"):
        bgp.resolve_uplinks(fabric, machine, physnet="physnet1")


def test_numbered_rejects_link_local_ipv6_peer(config):
    config["bgp"]["peering-mode"] = "numbered"
    with pytest.raises(ValidationError, match="requires an IPv4 peer"):
        CoreConfig.model_validate(config)


def test_reject_multiple_matching_nics(config, machine):
    machine["nics"].append({**machine["nics"][0], "id": 6, "name": "ens9"})
    with pytest.raises(ValueError, match="exactly one physical interface"):
        bgp.resolve_uplinks(
            CoreConfig.model_validate(config).bgp, machine, physnet="physnet1"
        )


def test_configures_neutron_only_for_greenfield(config, cluster):
    manifest = Manifest.model_validate({"core": {"config": config}})
    with pytest.raises(ValueError, match="existing deployment"):
        bgp.prepare_deployment(cluster, manifest, control_plane_exists=True)

    bgp.prepare_deployment(cluster, manifest, control_plane_exists=False)
    assert bgp.read_config(cluster, bgp.INTENT_KEY)["fabric"] == config["bgp"]
    bgp.prepare_deployment(cluster, manifest, control_plane_exists=True)
    assert manifest.core.software.charms["neutron-k8s"].config == {
        "enable-ovn-bgp": True
    }
    with pytest.raises(ValueError, match="existing deployment"):
        bgp.prepare_deployment(cluster, Manifest(), control_plane_exists=True)


def test_preserves_legacy_bgp_plugin_config(config, cluster):
    manifest = Manifest.model_validate({"core": {"config": config}})
    neutron = CharmManifest(config={"enable-dynamic-routing": True})
    manifest.core.software.charms["neutron-k8s"] = neutron

    bgp.prepare_deployment(cluster, manifest, control_plane_exists=False)

    assert neutron.config == {"enable-dynamic-routing": True, "enable-ovn-bgp": True}


def test_bridge_assignment_keeps_maas_identity_stable(config, machine, cluster):
    fabric = CoreConfig.model_validate(config).active_bgp
    with patch.object(bgp, "list_machines", return_value=[machine]):
        params = bgp.bridge_settings(
            cluster, Mock(), fabric, ["compute-1"], physnet="physnet1"
        )
        assert (
            bgp.bridge_settings(
                cluster, Mock(), fabric, ["compute-1"], physnet="physnet1"
            )
            == params
        )

    assert params["compute-1"] == {
        "rack": "rack-a",
        "peering-mode": "unnumbered",
        "uplinks": [
            {"bridge": "br-bgp", "interface": "ens8", "peer": "4200000001@fe80::a"}
        ],
        "local-asn": 4200010000,
        "router-id": "10.0.0.1",
    }
    assert cluster.cluster.update_config.call_count == 1
    assert json.loads(cluster.cluster.update_config.call_args.args[1])[
        "identities"
    ].keys() == {"abcd12"}


def test_resolves_multiple_uplinks(config, machine):
    config["bgp"]["racks"]["rack-a"]["uplinks"]["leaf-b"] = {
        "peer-asn": 4200000002,
        "peer-address": "fe80::b",
    }
    machine["nics"].extend(
        [
            {"id": 7, "name": "ens9", "type": "physical", "tags": ["bgp:leaf-b"]},
            {**machine["nics"][1], "id": 8, "name": "br-leaf-b", "parents": [7]},
        ]
    )
    fabric = CoreConfig.model_validate(config).active_bgp
    result = bgp.resolve_uplinks(fabric, machine, physnet="physnet1")
    assert len({uplink["bridge"] for uplink in result}) == 2
    assert [(uplink["interface"], uplink["peer"]) for uplink in result] == [
        ("ens8", "4200000001@fe80::a"),
        ("ens9", "4200000002@fe80::b"),
    ]


def test_reuses_maas_ovs_bridge(config, machine):
    machine["nics"][1]["name"] = "br-leaf-a"
    fabric = CoreConfig.model_validate(config).active_bgp
    assert (
        bgp.resolve_uplinks(fabric, machine, physnet="physnet1")[0]["bridge"]
        == "br-leaf-a"
    )


def test_rejects_linux_bridge_before_machine_deploy(config, machine, cluster):
    machine["nics"][1]["params"]["bridge_type"] = "standard"
    machine["nics"][0]["tags"].append("neutron:physnet1")
    cluster.cluster.list_nodes.return_value = [
        {"name": "compute-1", "role": ["network"]},
    ]
    juju = Mock()
    step = MaasDeployMachinesStep(
        Mock(),
        cluster,
        juju,
        "machines",
        Manifest.model_validate({"core": {"config": config}}),
    )
    with (
        patch("sunbeam.provider.maas.steps.maas_client.MaasClient.from_deployment"),
        patch.object(bgp, "list_machines", return_value=[machine]),
    ):
        result = step.is_skip(Mock())
    assert result.result_type == ResultType.FAILED
    assert "dedicated MAAS OVS bridge" in result.message
    juju.get_machines.assert_not_called()


@pytest.mark.parametrize("http_error", [False, True])
def test_maas_connection_failure_stops_machine_deploy(
    config, cluster, mocker, http_error
):
    cluster.cluster.list_nodes.return_value = [
        {"name": "compute-1", "role": ["network"]},
    ]
    juju = Mock()
    step = MaasDeployMachinesStep(
        Mock(),
        cluster,
        juju,
        "machines",
        Manifest.model_validate({"core": {"config": config}}),
    )
    if http_error:
        maas = mocker.patch.object(commands.MaasClient, "from_deployment").return_value
        maas.list_machines.side_effect = CallError(
            {"method": "GET", "uri": "/machines"},
            Mock(status=403, reason="Forbidden"),
            b"Forbidden",
            None,
        )
    else:
        mocker.patch.object(
            commands.MaasClient, "from_deployment", side_effect=ConnectionError
        )

    result = step.is_skip(Mock())

    assert result.result_type == ResultType.FAILED
    assert "Unable to read MAAS inventory for BGP" in result.message
    juju.get_machines.assert_not_called()


@pytest.mark.parametrize("index, kind", [(0, "uplink"), (1, "bridge")])
def test_rejects_invalid_maas_bgp_interface_names(config, machine, index, kind):
    machine["nics"][index]["name"] = "bad:name"
    machine["nics"][1]["parents"] = [machine["nics"][0]["id"]]
    fabric = CoreConfig.model_validate(config).active_bgp
    with pytest.raises(ValueError, match=f"invalid BGP {kind} name"):
        bgp.resolve_uplinks(fabric, machine, physnet="physnet1")


def test_rejects_linux_bridge(config, machine):
    machine["nics"][1]["params"]["bridge_type"] = "standard"
    fabric = CoreConfig.model_validate(config).active_bgp
    with pytest.raises(ValueError, match="dedicated MAAS OVS bridge"):
        bgp.resolve_uplinks(fabric, machine, physnet="physnet1")


@pytest.mark.parametrize("tag", ["neutron:other", "bgp:other"])
def test_rejects_conflicting_uplink_tags(config, machine, tag):
    machine["nics"][0]["tags"].append(tag)
    fabric = CoreConfig.model_validate(config).active_bgp
    with pytest.raises(ValueError, match="conflicting networking tags"):
        bgp.resolve_uplinks(fabric, machine, physnet="physnet1")


def test_numbered_peer_cannot_be_another_nodes_transit_address():
    with pytest.raises(ValueError, match="peer addresses are assigned to nodes"):
        bgp.validate_numbered_allocations(
            {
                "node-1": [
                    {"local-address": "192.0.2.1/26", "peer": "4200000001@192.0.2.2"}
                ],
                "node-2": [
                    {"local-address": "192.0.2.2/26", "peer": "4200000001@192.0.2.3"}
                ],
            }
        )


@pytest.mark.parametrize(
    "shared_uplink, managed, provider_mapping, fabric_mapping",
    [
        (False, False, "br-physnet1:physnet1:ens4", "br-bgp:br-bgp:ens8:existing"),
        (True, False, "br-physnet1:physnet1", "br-bgp:br-bgp:ens8:existing"),
        (True, True, "br-physnet1:physnet1", "br-bgp-ens8:br-bgp-ens8:ens8"),
        (None, True, "br-physnet1:physnet1", "br-bgp-ens8:br-bgp-ens8:ens8"),
    ],
)
def test_network_role_gets_bridge_settings_and_compute_only_does_not(
    config, machine, cluster, shared_uplink, managed, provider_mapping, fabric_mapping
):
    manifest = Manifest.model_validate({"core": {"config": config}})
    if managed:
        machine["nics"].pop()
    if shared_uplink:
        machine["nics"][0]["tags"].append("neutron:physnet1")
    elif shared_uplink is False:
        machine["nics"].append(
            {"id": 7, "name": "ens4", "type": "physical", "tags": ["neutron:physnet1"]}
        )
    compute_only = {"hostname": "compute-2", "nics": []}
    cluster.cluster.get_node_info.side_effect = lambda name: (
        {"machineid": 1, "role": ["network", "compute"]}
        if name == "compute-1"
        else {"machineid": 2, "role": ["compute"]}
    )
    juju = Mock()
    step = MaasSetOpenStackNetworkAgentsStep(
        cluster, Mock(), ["compute-1", "compute-2"], juju, "machines", manifest
    )
    with (
        patch(
            "sunbeam.provider.maas.steps.maas_client.list_machines",
            return_value=[machine, compute_only],
        ),
        patch.object(bgp, "list_machines", return_value=[machine]),
        patch.object(
            step,
            "get_unit",
            side_effect=["openstack-network-agents/0", "openstack-network-agents/1"],
        ),
        patch.object(step, "update_status"),
    ):
        assert step.is_skip(Mock()).result_type == ResultType.COMPLETED
        assert step.run(Mock()).result_type == ResultType.COMPLETED

    calls = juju.run_action.call_args_list
    network_params = calls[0].kwargs["action_params"]
    assert network_params["bridge-mapping"] == f"{provider_mapping} {fabric_mapping}"
    assert network_params["enable-chassis-as-gw"] is True
    uplink = json.loads(network_params["bgp-bridge-config"])["uplinks"][0]
    assert uplink["bridge"] == fabric_mapping.split(":")[0]
    assert (uplink.get("mode") == "managed") is managed
    assert calls[1].kwargs["action_params"] == {"enable-chassis-as-gw": False}


def test_skipped_maas_network_settings_are_empty(cluster):
    step = MaasSetOpenStackNetworkAgentsStep(cluster, Mock(), [], Mock(), "machines")

    assert step.is_skip(Mock()).result_type == ResultType.SKIPPED
    assert step.bgp_settings == {}


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        ("registered", ResultType.COMPLETED),
        ("pending", ResultType.SKIPPED),
        (None, ResultType.FAILED),
    ],
)
@pytest.mark.parametrize("peering_mode", ["unnumbered", "numbered"])
def test_marks_provider_switch_for_configured_physnet(
    cluster, status, expected, peering_mode
):
    deployment = Mock(openstack_machines_model="machines")
    juju = Mock()
    settings = {"uplinks": [{"bridge": "br-bgp", "peer": "4200000001@fe80::a"}]}
    action = "attach"
    if peering_mode == "numbered":
        settings["peering-mode"] = peering_mode
        action = "bridge-peering"
    network_settings = Mock(bgp_settings={"compute-1": settings})
    juju.run_action.side_effect = [
        {"provider-status": status},
        {f"{action}-status": "pending"},
        {f"{action}-status": "registered"},
    ]
    step = MaasMarkBGPProviderStep(
        deployment, cluster, juju, ["compute-1"], "external", network_settings
    )

    with (
        patch.object(step, "get_unit", return_value="openstack-network-agents/0"),
        patch.object(MaasMarkBGPProviderStep._register_peering.retry, "sleep"),
    ):
        result = step.run(Mock())

    assert result.result_type == expected
    if status == "pending":
        assert (
            "after the flat provider network on 'external' is ready" in result.message
        )
    assert juju.run_action.call_count == (3 if status == "registered" else 1)
    assert juju.run_action.call_args_list[0] == call(
        "openstack-network-agents/0",
        "machines",
        "set-bgp-provider-network",
        action_params={"physnet": "external"},
    )
    if status == "registered":
        assert juju.run_action.call_args_list[1] == juju.run_action.call_args_list[2]
        assert juju.run_action.call_args_list[2] == call(
            "openstack-network-agents/0",
            "machines",
            f"set-bgp-{action}",
            action_params={"bgp-bridge-config": json.dumps(settings)},
        )


def test_provider_registration_tries_another_node_and_reports_peering_progress(
    cluster, mocker
):
    juju = Mock()
    juju.run_action.side_effect = [
        ActionFailedException("unit unavailable"),
        {"provider-status": "registered"},
        {"attach-status": "registered"},
        ActionFailedException("attach failed"),
    ]
    names = ["compute-1", "compute-2"]
    settings = Mock(bgp_settings=dict.fromkeys(names, {"peering-mode": "unnumbered"}))
    step = MaasMarkBGPProviderStep(
        Mock(openstack_machines_model="machines"),
        cluster,
        juju,
        names,
        "external",
        settings,
    )
    mocker.patch.object(step, "get_unit", side_effect=lambda name: f"agents/{name[-1]}")
    mocker.patch.object(step, "update_status")

    result = step.run(Mock())

    assert result.result_type == ResultType.FAILED
    assert "compute-2 (1/2 nodes registered)" in result.message
    assert [action.args[::2] for action in juju.run_action.call_args_list] == [
        ("agents/1", "set-bgp-provider-network"),
        ("agents/2", "set-bgp-provider-network"),
        ("agents/1", "set-bgp-attach"),
        ("agents/2", "set-bgp-attach"),
    ]


def test_reports_when_no_node_can_register_provider(cluster, mocker):
    juju = Mock()
    step = MaasMarkBGPProviderStep(
        Mock(openstack_machines_model="machines"),
        cluster,
        juju,
        ["compute-1", "compute-2"],
        "external",
        Mock(),
    )
    mocker.patch.object(step, "get_unit", side_effect=UnitNotFoundException)

    result = step.run(Mock())

    assert result.result_type == ResultType.FAILED
    assert "Unable to register the BGP provider network" in result.message
    assert "compute-1" in result.message and "compute-2" in result.message
    juju.run_action.assert_not_called()
