# SPDX-FileCopyrightText: 2026 - Canonical Ltd
# SPDX-License-Identifier: Apache-2.0

"""Preview the BGP portion of the provider configure workflow."""

from pathlib import Path

import click
import yaml
from rich.console import Console

from sunbeam.clusterd.client import Client
from sunbeam.core.checks import VerifyBootstrappedCheck, run_preflight_checks
from sunbeam.core.common import (
    Result,
    ResultType,
    StepContext,
    SunbeamException,
    update_config,
)
from sunbeam.core.deployment import Deployment
from sunbeam.core.juju import JujuHelper
from sunbeam.core.manifest import Manifest
from sunbeam.core.progress import RichProgressReporter
from sunbeam.provider.common.bgp import manifest_intent, stored_intent, validate_intent
from sunbeam.provider.maas import bgp as maas_bgp
from sunbeam.provider.maas.client import MaasClient
from sunbeam.provider.maas.steps import MaasSetOpenStackNetworkAgentsStep
from sunbeam.steps.bgp import neutron_bgp_enabled

console = Console()


def preview_bgp(deployment: Deployment, manifest_path: Path | None) -> None:
    """Resolve intended uplinks and show the impact without running the apply plan."""
    client = deployment.get_client()
    run_preflight_checks([VerifyBootstrappedCheck(client)], console)
    state_key = maas_bgp.INTENT_KEY
    try:
        manifest = deployment.get_manifest(manifest_path)
        desired = manifest_intent(manifest)
        previous = stored_intent(client, state_key)
        if desired is None and previous is None:
            raise ValueError("No BGP settings found. Supply --manifest to preview BGP.")

        juju = deployment.get_juju_helper()
        nodes = sorted(
            node["name"] for node in client.cluster.list_nodes_by_role("network")
        )
        if desired is not None:
            settings = _network_settings(deployment, client, juju, manifest, nodes)
            resolved = _resolve(settings, nodes)
            physnet = next(iter(desired["external-networks"]))
            mode = desired["fabric"]["peering-mode"]
            click.echo(f"BGP intent for {physnet} ({mode})")
        else:
            resolved = {}

        applied = stored_intent(client, f"{state_key}Applied")
        if applied is not None:
            baseline = applied["nodes"]
        elif previous is not None:
            baseline = _resolve_previous(deployment, client, juju, previous, nodes)
        else:
            baseline = {}
        _show_preview(resolved, baseline)
        validate_intent(desired, previous, "MAAS", allow_additions=True)
        if previous is None:
            neutron_bgp_enabled(juju)
            click.echo(
                "Apply will verify existing Neutron provider and external networks "
                "before enabling BGP."
            )
    except (OSError, SunbeamException, ValueError, yaml.YAMLError) as exc:
        raise click.ClickException(str(exc)) from exc


def record_bgp_configuration(
    client: Client,
    state_key: str,
    settings: MaasSetOpenStackNetworkAgentsStep,
    result: Result,
) -> None:
    """Record resolved uplinks once provider and chassis registration complete."""
    if result.result_type != ResultType.COMPLETED:
        return
    key = f"{state_key}Applied"
    nodes = _snapshot(settings, sorted(settings.bgp_settings))
    state = {"nodes": nodes}
    if stored_intent(client, key) != state:
        update_config(client, key, state)


def _network_settings(
    deployment: Deployment,
    client: Client,
    juju: JujuHelper,
    manifest: Manifest,
    nodes: list[str],
) -> MaasSetOpenStackNetworkAgentsStep:
    return MaasSetOpenStackNetworkAgentsStep(
        client,
        MaasClient.from_deployment(deployment),
        nodes,
        juju,
        deployment.openstack_machines_model,
        manifest,
    )


def _snapshot(settings, nodes: list[str]) -> dict:
    if missing := set(nodes) - settings.bgp_settings.keys():
        raise ValueError(
            f"Missing BGP uplink settings for {', '.join(sorted(missing))}"
        )
    return {
        name: {
            "config": settings.bgp_settings[name],
            "mapping": settings.bridge_mappings[name],
        }
        for name in nodes
    }


def _resolve(settings, nodes: list[str]) -> dict:
    with console.status("Resolving BGP uplinks") as status:
        context = StepContext(
            status, RichProgressReporter(status, "Resolving BGP uplinks")
        )
        result = settings.is_skip(context, reserve_bgp_identities=False)
    if result.result_type != ResultType.COMPLETED:
        raise ValueError(result.message or "Unable to resolve BGP uplinks")
    return _snapshot(settings, nodes)


def _resolve_previous(deployment, client, juju, previous, nodes) -> dict | None:
    manifest = deployment.parse_manifest(
        {
            "core": {
                "config": {
                    "bgp": previous["fabric"],
                    "external-networks": previous["external-networks"],
                }
            }
        }
    )
    try:
        return _resolve(
            _network_settings(deployment, client, juju, manifest, nodes), nodes
        )
    except ValueError:
        click.echo(
            "Unable to resolve the stored uplinks against the current inventory."
        )
        return None


def _show_preview(desired: dict, baseline: dict | None) -> None:
    click.echo("Resolved BGP uplinks")
    for name, settings in sorted(desired.items()):
        config = settings["config"]
        for uplink in config["uplinks"]:
            address = uplink.get("local-address", "IPv6 link-local")
            click.echo(
                f"  {name} ({config['rack']}): {uplink['interface']} via "
                f"{uplink['bridge']}, local {address}, peer {uplink['peer']}, "
                f"ASN {config['local-asn']}, router ID {config['router-id']}"
            )
    click.echo("Potential session resets and redundancy impact")
    if baseline is None:
        click.echo("  No resolved baseline is available to compare.")
        return
    affected = False
    for name, old in sorted(baseline.items()):
        reset = _changed_uplinks(old["config"], desired.get(name, {}).get("config", {}))
        if reset:
            affected = True
            remaining = len(old["config"]["uplinks"]) - len(reset)
            click.echo(f"  {name}: {', '.join(reset)} may reset or withdraw.")
            if remaining == 0:
                click.echo(f"  {name}: no unaffected fabric uplinks during the change.")
            elif remaining == 1:
                click.echo(
                    f"  {name}: one unaffected uplink remains. Redundancy is reduced."
                )
    if not affected:
        click.echo("  No configured sessions would reset. No redundancy loss expected.")


def _changed_uplinks(old: dict, new: dict) -> list[str]:
    new_uplinks = {uplink["bridge"]: uplink for uplink in new.get("uplinks", [])}
    same_identity = all(
        old[key] == new.get(key)
        for key in ("rack", "local-asn", "router-id", "peering-mode")
    )
    return [
        uplink["bridge"]
        for uplink in old["uplinks"]
        if not same_identity or uplink != new_uplinks.get(uplink["bridge"])
    ]
