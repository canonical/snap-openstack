# SPDX-FileCopyrightText: 2026 - Canonical Ltd
# SPDX-License-Identifier: Apache-2.0

"""Apply or preview the BGP configuration of a deployed cloud."""

import logging
import socket
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

import click
import tenacity
import yaml
from rich.console import Console

from sunbeam.clusterd.client import Client
from sunbeam.clusterd.service import TerraformPlanLockConflictException
from sunbeam.core.checks import (
    Check,
    DaemonGroupCheck,
    VerifyBootstrappedCheck,
    run_preflight_checks,
)
from sunbeam.core.common import (
    BaseStep,
    Result,
    ResultType,
    StepContext,
    SunbeamException,
    run_plan,
    update_config,
)
from sunbeam.core.deployment import Deployment
from sunbeam.core.juju import JujuHelper
from sunbeam.core.manifest import AddManifestStep, Manifest
from sunbeam.core.openstack import OPENSTACK_MODEL
from sunbeam.core.progress import RichProgressReporter
from sunbeam.provider.common.bgp import manifest_intent, stored_intent, validate_intent
from sunbeam.provider.local import bgp as local_bgp
from sunbeam.provider.local.steps import LocalSetOpenStackNetworkAgentsStep
from sunbeam.provider.maas import bgp as maas_bgp
from sunbeam.provider.maas.client import MaasClient
from sunbeam.provider.maas.steps import MaasSetOpenStackNetworkAgentsStep
from sunbeam.steps.bgp import (
    ConfigureBGPIntentStep,
    MarkBGPProviderStep,
    neutron_bgp_enabled,
)
from sunbeam.steps.juju import JujuLoginStep
from sunbeam.utils import click_option_show_hints

LOG = logging.getLogger(__name__)
console = Console()


@click.command("bgp")
@click.option(
    "-m",
    "--manifest",
    "manifest_path",
    help="Manifest file.",
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
)
@click.option("--check", is_flag=True, help="Preview BGP without applying changes.")
@click_option_show_hints
@click.pass_obj
def configure_bgp(
    deployment: Deployment, manifest_path: Path | None, check: bool, show_hints: bool
) -> None:
    """Reconcile BGP on the deployed cloud."""
    if check:
        preview_bgp(deployment, manifest_path)
        return

    client = deployment.get_client()
    is_maas = deployment.type == "maas"
    preflight_checks: list[Check] = [VerifyBootstrappedCheck(client)]
    if not is_maas:
        preflight_checks.insert(0, DaemonGroupCheck())
    run_preflight_checks(preflight_checks, console)

    state_key = maas_bgp.INTENT_KEY if is_maas else local_bgp.INTENT_KEY
    provider = "MAAS" if is_maas else "manual"
    try:
        manifest = deployment.get_manifest(manifest_path)
        if not (intent := manifest_intent(manifest)):
            validate_intent(None, stored_intent(client, state_key), provider)
            raise ValueError(
                "No BGP settings found. Supply a BGP manifest with --manifest."
            )
    except (OSError, SunbeamException, ValueError, yaml.YAMLError) as exc:
        raise click.ClickException(str(exc)) from exc

    login_steps = [JujuLoginStep(deployment.juju_account)]
    if region_controller := deployment.region_ctrl_juju_controller:
        login_steps.append(
            JujuLoginStep(deployment.region_ctrl_juju_account, region_controller.name)
        )
    run_plan(login_steps, console, show_hints)

    juju = deployment.get_juju_helper()
    if not juju.model_exists(OPENSTACK_MODEL):
        raise click.ClickException("Please run `sunbeam cluster bootstrap` first")
    nodes = sorted(
        node["name"] for node in client.cluster.list_nodes_by_role("network")
    )
    if not nodes:
        raise click.ClickException(
            "BGP requires at least one node with the network role"
        )

    settings = _network_settings(deployment, client, juju, manifest, nodes)
    plan: list[BaseStep] = [
        ConfigureBGPIntentStep(
            deployment,
            client,
            manifest,
            juju,
            deployment.get_juju_helper(keystone=True),
            state_key=state_key,
            provider=provider,
            network_settings=settings,
            allow_additions=True,
        ),
        AddManifestStep(deployment, manifest_path),
        settings,
        MarkBGPProviderStep(
            deployment,
            client,
            juju,
            nodes,
            next(iter(intent["external-networks"])),
            settings,
        ),
    ]
    result = run_plan(plan, console, show_hints)[MarkBGPProviderStep.__name__]
    record_bgp_configuration(client, state_key, settings, result)
    console.print(result.message or "BGP configuration reconciled.")


def preview_bgp(deployment: Deployment, manifest_path: Path | None) -> None:
    """Resolve intended uplinks and show the impact without running the apply plan."""
    client = deployment.get_client()
    run_preflight_checks([VerifyBootstrappedCheck(client)], console)
    is_maas = deployment.type == "maas"
    state_key = maas_bgp.INTENT_KEY if is_maas else local_bgp.INTENT_KEY
    provider = "MAAS" if is_maas else "manual"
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
        incomplete_baseline = False
        baseline: dict | None
        if applied is not None:
            baseline = {
                name: applied["nodes"][name]
                for name in nodes
                if name in applied["nodes"]
            }
            missing = sorted(set(nodes) - baseline.keys())
            if missing and previous is not None:
                recovered = _resolve_previous(
                    deployment, client, juju, previous, missing
                )
                if recovered is None:
                    incomplete_baseline = True
                    click.echo(f"No resolved baseline for {', '.join(missing)}.")
                else:
                    baseline.update(recovered)
        elif previous is not None:
            baseline = _resolve_previous(deployment, client, juju, previous, nodes)
        else:
            baseline = {}
        _show_preview(resolved, baseline, incomplete_baseline=incomplete_baseline)
        validate_intent(desired, previous, provider, allow_additions=True)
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
    settings: MaasSetOpenStackNetworkAgentsStep | LocalSetOpenStackNetworkAgentsStep,
    result: Result,
    *,
    merge: bool = False,
) -> None:
    """Record successful BGP registration, retaining other nodes on manual join."""
    if result.result_type != ResultType.COMPLETED:
        return
    key = f"{state_key}Applied"
    try:
        nodes = _snapshot(settings, sorted(settings.bgp_settings))
    except ValueError as exc:
        LOG.warning("Unable to record the applied BGP configuration: %s", exc)
        return
    lock = {
        "ID": str(uuid4()),
        "Operation": "Record applied BGP configuration",
        "Who": socket.gethostname(),
        "Created": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%f001Z"),
    }
    retry = tenacity.Retrying(
        wait=tenacity.wait_fixed(1),
        stop=tenacity.stop_after_attempt(5),
        retry=tenacity.retry_if_exception_type(TerraformPlanLockConflictException),
        reraise=True,
    )
    try:
        retry(client.cluster.lock_terraform_plan, key, lock)
    except TerraformPlanLockConflictException:
        LOG.warning(
            "BGP registration completed but the applied snapshot is locked. "
            "Rerun 'sunbeam configure bgp' to update the snapshot."
        )
        return
    try:
        previous = stored_intent(client, key)
        if merge and previous is not None:
            nodes = previous["nodes"] | nodes
        state = {"nodes": nodes}
        if previous != state:
            update_config(client, key, state)
    finally:
        client.cluster.unlock_terraform_plan(key, lock)


def _network_settings(
    deployment: Deployment,
    client: Client,
    juju: JujuHelper,
    manifest: Manifest,
    nodes: list[str],
) -> MaasSetOpenStackNetworkAgentsStep | LocalSetOpenStackNetworkAgentsStep:
    model = deployment.openstack_machines_model
    if deployment.type == "maas":
        return MaasSetOpenStackNetworkAgentsStep(
            client, MaasClient.from_deployment(deployment), nodes, juju, model, manifest
        )
    return LocalSetOpenStackNetworkAgentsStep(
        client, nodes, juju, model, manifest=manifest
    )


def _snapshot(settings, nodes: list[str]) -> dict:
    if missing := set(nodes) - settings.bgp_settings.keys():
        raise ValueError(
            f"Missing BGP uplink settings for {', '.join(sorted(missing))}"
        )
    if missing := set(nodes) - settings.bridge_mappings.keys():
        raise ValueError(
            f"Missing BGP bridge mappings for {', '.join(sorted(missing))}"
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
        if isinstance(settings, MaasSetOpenStackNetworkAgentsStep):
            result = settings.is_skip(context, reserve_bgp_identities=False)
        else:
            result = settings.is_skip(context)
    if result.result_type != ResultType.COMPLETED:
        scope = ", ".join(nodes) if nodes else "no network nodes in scope"
        raise ValueError(result.message or f"Unable to resolve BGP uplinks ({scope})")
    return _snapshot(settings, nodes)


def _resolve_previous(deployment, client, juju, previous, nodes) -> dict | None:
    try:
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
        return _resolve(
            _network_settings(deployment, client, juju, manifest, nodes), nodes
        )
    except ValueError as exc:
        LOG.warning("Unable to resolve stored BGP uplinks: %s", exc)
        reason = " ".join(str(exc).split())
        message = "Unable to resolve the stored uplinks against the current inventory"
        if reason:
            abbreviated = reason if len(reason) <= 200 else f"{reason[:197]}..."
            message = f"{message}: {abbreviated}"
        click.echo(message)
        return None


def _show_preview(
    desired: dict, baseline: dict | None, *, incomplete_baseline: bool = False
) -> None:
    if not desired and not baseline:
        if baseline is None:
            click.echo("No proposed BGP uplinks and no resolved baseline to compare.")
        else:
            click.echo("No BGP uplinks in scope.")
        return
    if desired:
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
        config = old["config"]
        if name in desired:
            reset = _changed_uplinks(config, desired[name]["config"])
            impact = "may reset or withdraw"
        else:
            reset = [uplink["bridge"] for uplink in config["uplinks"]]
            impact = "would withdraw if applied because the node is omitted"
        if reset:
            affected = True
            remaining = len(config["uplinks"]) - len(reset)
            click.echo(f"  {name}: {', '.join(reset)} {impact}.")
            if remaining == 0:
                click.echo(f"  {name}: no unaffected fabric uplinks during the change.")
            elif remaining == 1:
                click.echo(
                    f"  {name}: one unaffected uplink remains. Redundancy is reduced."
                )
    if not affected and not incomplete_baseline:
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
