# SPDX-FileCopyrightText: 2026 - Canonical Ltd
# SPDX-License-Identifier: Apache-2.0

import copy
import json
from unittest.mock import Mock

import click
import pytest
import yaml
from click.testing import CliRunner

from sunbeam.clusterd.service import ConfigItemNotFoundException
from sunbeam.commands import bgp, configure
from sunbeam.core.common import Result, ResultType
from sunbeam.core.deployment import Deployment
from sunbeam.provider.common.bgp import manifest_intent
from sunbeam.provider.local import commands as local_commands
from sunbeam.provider.maas import commands as maas_commands

PROVIDERS = {"local": local_commands, "maas": maas_commands}


@pytest.fixture
def deployment_for_bgp(mocker):
    def make(provider):
        host = {
            "rack": "rack-a",
            "uplink": "leaf-a",
            "bridge": "br-bgp",
            "interface": "ens8",
            "router-id": "10.0.0.1",
        }
        config = {
            "peering-mode": "unnumbered",
            "local-asn-range": [4200010000, 4200010001],
            "racks": {
                "rack-a": {
                    "uplinks": {
                        "leaf-a": {
                            "peer-asn": 4200000000,
                            "peer-address": "fe80::a",
                        }
                    }
                }
            },
        }
        if provider == "local":
            config["hosts"] = {"node-1": host}
        else:
            machine = {
                "hostname": "node-1",
                "system_id": "abcd",
                "zone": "rack-a",
                "nics": [
                    {
                        "id": 1,
                        "type": "physical",
                        "name": "ens8",
                        "tags": ["bgp:leaf-a"],
                    }
                ],
            }
            mocker.patch.object(bgp.MaasClient, "from_deployment")
            mocker.patch.object(bgp.maas_bgp, "list_machines", return_value=[machine])
            mocker.patch(
                "sunbeam.provider.maas.steps.maas_client.list_machines",
                return_value=[machine],
            )
        data = {
            "core": {
                "config": {
                    "bgp": config,
                    "external-networks": {
                        "physnet1": {"network_type": "flat", "routing": "bgp-unicast"},
                    },
                }
            }
        }
        deployment = Mock(
            type=provider,
            openstack_machines_model="machines",
            region_ctrl_juju_controller=None,
        )
        deployment.parse_manifest.side_effect = Deployment.parse_manifest.__get__(
            deployment
        )
        deployment.get_juju_helper.return_value.get_app_config.return_value = {
            "enable-ovn-bgp": False
        }
        cluster = deployment.get_client.return_value.cluster
        cluster.check_sunbeam_bootstrapped.return_value = True
        cluster.list_nodes_by_role.return_value = [{"name": "node-1"}]
        cluster.get_node_info.return_value = {"role": ["network"]}
        cluster.get_latest_manifest.return_value = {
            "data": yaml.safe_dump({"core": {"config": {"region": "lab"}}})
        }
        deployment.get_manifest.side_effect = lambda path=None: (
            deployment.parse_manifest(
                yaml.safe_load(
                    path.read_text()
                    if path
                    else cluster.get_latest_manifest.return_value["data"]
                )
            )
        )
        state = {}

        def get_config(key):
            if key not in state:
                raise ConfigItemNotFoundException
            return json.dumps(state[key])

        cluster.get_config.side_effect = get_config
        cluster.update_config.side_effect = lambda key, value: state.update(
            {key: json.loads(value)}
        )
        return deployment, data, state

    return make


def write_manifest(tmp_path, data):
    path = tmp_path / "bgp.yaml"
    path.write_text(yaml.safe_dump(data))
    return path


@pytest.mark.parametrize("provider", ["maas", "local"])
def test_check_resolves_uplinks_without_writes(deployment_for_bgp, provider, tmp_path):
    deployment, data, state = deployment_for_bgp(provider)
    cluster = deployment.get_client.return_value.cluster
    juju = deployment.get_juju_helper.return_value
    path = write_manifest(tmp_path, data)

    result = CliRunner().invoke(
        bgp.configure_bgp,
        ["--check", "-m", str(path)],
        obj=deployment,
        catch_exceptions=False,
    )

    assert result.exit_code == 0, result.output
    assert "ens8 via br-bgp" in result.output
    assert "4200000000@fe80::a" in result.output
    assert "No configured sessions would reset" in result.output
    assert state == {}
    cluster.lock_terraform_plan.assert_not_called()
    cluster.add_manifest.assert_not_called()
    juju.set_app_config.assert_not_called()
    juju.run_action.assert_not_called()


def test_check_reports_reset_for_unsupported_peer_replacement(
    deployment_for_bgp, tmp_path
):
    deployment, data, state = deployment_for_bgp("local")
    intent = manifest_intent(deployment.parse_manifest(data))
    state[bgp.local_bgp.INTENT_KEY] = intent
    changed = copy.deepcopy(data)
    changed["core"]["config"]["bgp"]["racks"]["rack-a"]["uplinks"]["leaf-a"][
        "peer-address"
    ] = "fe80::b"
    path = write_manifest(tmp_path, changed)

    result = CliRunner().invoke(
        bgp.configure_bgp,
        ["--check", "-m", str(path)],
        obj=deployment,
        catch_exceptions=False,
    )

    assert result.exit_code == 1
    assert "br-bgp may reset or withdraw" in result.output
    assert "no unaffected fabric uplinks" in result.output
    assert "is not supported" in result.output
    deployment.get_client.return_value.cluster.update_config.assert_not_called()


def test_check_explains_unresolvable_stored_uplinks(deployment_for_bgp, caplog):
    deployment, data, state = deployment_for_bgp("local")
    state[bgp.local_bgp.INTENT_KEY] = manifest_intent(deployment.parse_manifest(data))
    cluster = deployment.get_client.return_value.cluster
    cluster.list_nodes_by_role.return_value = [{"name": "node-2"}]

    result = CliRunner().invoke(bgp.configure_bgp, ["--check"], obj=deployment)

    assert result.exit_code == 1
    reason = "node-2: missing manual BGP host settings"
    assert reason in result.output
    assert reason in caplog.text
    assert "no resolved baseline to compare" in result.output
    assert "is not supported" in result.output
    cluster.update_config.assert_not_called()


@pytest.mark.parametrize(
    ("applied", "expected"),
    [
        ({}, "No BGP uplinks in scope."),
        (
            {"node-1": {"config": {"uplinks": [{"bridge": "br-bgp"}]}}},
            "node-1: br-bgp would withdraw if applied because the node is omitted.",
        ),
    ],
)
def test_check_reports_omitted_uplinks(deployment_for_bgp, applied, expected):
    deployment, data, state = deployment_for_bgp("local")
    key = bgp.local_bgp.INTENT_KEY
    state[key] = manifest_intent(deployment.parse_manifest(data))
    state[f"{key}Applied"] = {"nodes": applied}
    if not applied:
        deployment.get_client.return_value.cluster.list_nodes_by_role.return_value = []

    result = CliRunner().invoke(bgp.configure_bgp, ["--check"], obj=deployment)

    assert result.exit_code == 1
    assert expected in result.output
    assert "Resolved BGP uplinks" not in result.output
    assert "is not supported" in result.output
    deployment.get_client.return_value.cluster.update_config.assert_not_called()


def test_check_includes_nodes_in_fallback_resolution_error(
    deployment_for_bgp, mocker, tmp_path
):
    deployment, data, _ = deployment_for_bgp("local")
    path = write_manifest(tmp_path, data)
    mocker.patch.object(
        bgp.LocalSetOpenStackNetworkAgentsStep,
        "is_skip",
        return_value=Result(ResultType.FAILED),
    )

    result = CliRunner().invoke(
        bgp.configure_bgp, ["--check", "-m", str(path)], obj=deployment
    )

    assert result.exit_code == 1
    assert "Unable to resolve BGP uplinks (node-1)" in result.output
    deployment.get_client.return_value.cluster.update_config.assert_not_called()


def test_record_bgp_configuration_preserves_snapshot_when_mapping_is_missing(
    deployment_for_bgp, caplog
):
    deployment, _, state = deployment_for_bgp("local")
    key = bgp.local_bgp.INTENT_KEY
    baseline = {"nodes": {"node-1": {"mapping": "br-bgp:physnet1"}}}
    state[f"{key}Applied"] = baseline
    client = deployment.get_client()
    settings = Mock(bgp_settings={"node-1": {}}, bridge_mappings={})

    bgp.record_bgp_configuration(client, key, settings, Result(ResultType.COMPLETED))

    assert state[f"{key}Applied"] == baseline
    assert "Missing BGP bridge mappings for node-1" in caplog.text
    client.cluster.update_config.assert_not_called()


def test_manual_join_merges_applied_snapshot_and_preview_sees_joined_node(
    deployment_for_bgp, tmp_path
):
    deployment, data, state = deployment_for_bgp("local")
    key = bgp.local_bgp.INTENT_KEY
    client = deployment.get_client()
    client.cluster.list_nodes_by_role.return_value = [
        {"name": "node-1"},
        {"name": "node-2"},
    ]
    config = data["core"]["config"]["bgp"]
    config["hosts"]["node-2"] = {
        **config["hosts"]["node-1"],
        "rack": "rack-b",
        "uplink": "leaf-b",
        "router-id": "10.0.0.2",
    }
    config["racks"]["rack-b"] = {
        "uplinks": {"leaf-b": {"peer-asn": 4200000002, "peer-address": "fe80::b"}}
    }
    manifest = deployment.parse_manifest(data)
    state[key] = manifest_intent(manifest)
    for name in ("node-1", "node-2"):
        settings = bgp._network_settings(
            deployment, client, deployment.get_juju_helper(), manifest, [name]
        )
        bgp._resolve(settings, [name])
        bgp.record_bgp_configuration(
            client, key, settings, Result(ResultType.COMPLETED), merge=name == "node-2"
        )

    applied_key = f"{key}Applied"
    assert set(state[applied_key]["nodes"]) == {"node-1", "node-2"}
    assert client.cluster.lock_terraform_plan.call_count == 2
    assert client.cluster.lock_terraform_plan.call_args_list == (
        client.cluster.unlock_terraform_plan.call_args_list
    )
    # Earlier builds could have captured only the bootstrap host. Resolve the rest
    # from the stored intent until the next successful reconciliation records them.
    client.cluster.update_config.reset_mock()
    config["racks"]["rack-b"]["uplinks"]["leaf-b"]["peer-address"] = "fe80::c"
    path = write_manifest(tmp_path, data)
    for has_complete_snapshot in (True, False):
        if not has_complete_snapshot:
            state[applied_key]["nodes"].pop("node-2")
        result = CliRunner().invoke(
            bgp.configure_bgp, ["--check", "-m", str(path)], obj=deployment
        )
        assert result.exit_code == 1
        assert "node-2: br-bgp may reset or withdraw" in result.output
        assert "node-1: br-bgp may reset or withdraw" not in result.output
        assert "is not supported" in result.output
    client.cluster.update_config.assert_not_called()


def test_check_accepts_additive_intent_without_resetting_existing_sessions(
    deployment_for_bgp, tmp_path
):
    deployment, data, state = deployment_for_bgp("local")
    state[bgp.local_bgp.INTENT_KEY] = manifest_intent(deployment.parse_manifest(data))
    data["core"]["config"]["bgp"]["racks"]["rack-b"] = {
        "uplinks": {"leaf-b": {"peer-asn": 4200000001, "peer-address": "fe80::b"}}
    }
    path = write_manifest(tmp_path, data)

    result = CliRunner().invoke(
        bgp.configure_bgp,
        ["--manifest", str(path), "--check"],
        obj=deployment,
    )

    assert result.exit_code == 0, result.output
    assert "No configured sessions would reset" in result.output
    deployment.get_client.return_value.cluster.update_config.assert_not_called()


@pytest.mark.parametrize("provider", ["maas", "local"])
@pytest.mark.parametrize("arguments", [[], ["deployment"]], ids=["bare", "explicit"])
def test_configure_workflow_runs_demo_and_bgp(
    deployment_for_bgp, mocker, tmp_path, provider, arguments
):
    deployment, data, _ = deployment_for_bgp(provider)
    module = PROVIDERS[provider]
    cluster = deployment.get_client.return_value.cluster
    cluster.get_latest_manifest.return_value = {"data": yaml.safe_dump(data)}
    deployment.get_tfhelper.return_value = Mock(path=tmp_path, env={})
    mocker.patch.object(module, "run_preflight_checks")
    mocker.patch.object(
        module, "retrieve_dashboard_url", return_value="https://horizon.lab"
    )
    mocker.patch.object(
        module,
        "retrieve_admin_credentials",
        return_value={"OS_AUTH_URL": "https://keystone.lab", "OS_AUTH_VERSION": "3"},
    )
    if provider == "local":
        mocker.patch.object(module.utils, "get_fqdn", return_value="node-1")
        mocker.patch.object(module, "DaemonGroupCheck")
    else:
        mocker.patch.object(module, "JujuHelper")
    run_plan = mocker.patch.object(
        module,
        "run_plan",
        return_value={
            "MarkBGPProviderStep": Result(ResultType.SKIPPED, "Provider is pending")
        },
    )

    @click.command("dpdk")
    def dpdk():
        assert run_plan.called
        click.echo("DPDK configuration ran")

    mocker.patch.object(configure.configure, "commands", {"dpdk": dpdk})
    configure.configure.add_command(module.configure_cmd)
    configure.configure.add_command(bgp.configure_bgp)
    runner = CliRunner()

    result = runner.invoke(configure.configure, arguments, obj=deployment)
    assert result.exit_code == 0, result.exception
    plan = [type(step).__name__ for step in run_plan.call_args.args[0]]
    login_plan = run_plan.call_args_list[0].args[0]
    assert [type(step).__name__ for step in login_plan] == ["JujuLoginStep"]
    assert plan.index("ConfigureBGPIntentStep") < plan.index("AddManifestStep")
    assert plan.index("DemoSetup") < plan.index("MarkBGPProviderStep")
    assert "UserOpenRCStep" in plan
    assert "Provider is pending" in result.output
    assert ("DPDK configuration ran" in result.output) == (not arguments)
    assert run_plan.call_count == 2

    data["core"]["config"]["bgp"]["racks"]["rack-b"] = copy.deepcopy(
        data["core"]["config"]["bgp"]["racks"]["rack-a"]
    )
    path = write_manifest(tmp_path, data)
    retry_arguments = [*arguments, "-m", str(path)]
    result = runner.invoke(configure.configure, retry_arguments, obj=deployment)

    assert result.exit_code == 0, result.exception
    assert run_plan.call_count == 4
    plan = run_plan.call_args.args[0]
    intent_step = next(
        step for step in plan if isinstance(step, bgp.ConfigureBGPIntentStep)
    )
    assert "rack-b" in intent_step.manifest.core.config.active_bgp.racks
    assert sum(type(step).__name__ == "MarkBGPProviderStep" for step in plan) == 1


@pytest.mark.parametrize("provider", ["maas", "local"])
def test_bgp_apply_only_runs_bgp_plan(deployment_for_bgp, mocker, tmp_path, provider):
    deployment, data, _ = deployment_for_bgp(provider)
    path = write_manifest(tmp_path, data)
    mocker.patch.object(bgp, "run_preflight_checks")
    mocker.patch.object(bgp, "DaemonGroupCheck")
    pending = Result(ResultType.SKIPPED, "BGP provider registration is pending")
    run_plan = mocker.patch.object(
        bgp, "run_plan", return_value={"MarkBGPProviderStep": pending}
    )

    result = CliRunner().invoke(bgp.configure_bgp, ["-m", str(path)], obj=deployment)

    assert result.exit_code == 0, result.exception
    assert "BGP provider registration is pending" in result.output
    login_plan, plan = [entry.args[0] for entry in run_plan.call_args_list]
    assert [type(step).__name__ for step in login_plan] == ["JujuLoginStep"]
    assert [type(step).__name__ for step in plan] == [
        "ConfigureBGPIntentStep",
        "AddManifestStep",
        f"{'Maas' if provider == 'maas' else 'Local'}SetOpenStackNetworkAgentsStep",
        "MarkBGPProviderStep",
    ]
    assert plan[1].manifest_file == path
    assert plan[3].network_settings is plan[2]
    deployment.get_tfhelper.assert_not_called()
    deployment.get_client.return_value.cluster.update_config.assert_not_called()
