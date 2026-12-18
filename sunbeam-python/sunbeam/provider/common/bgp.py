# SPDX-FileCopyrightText: 2026 - Canonical Ltd
# SPDX-License-Identifier: Apache-2.0

"""Shared OVN BGP manifest and peer handling."""

from collections.abc import Callable
from ipaddress import IPv4Address, IPv4Interface

from sunbeam.clusterd.client import Client
from sunbeam.clusterd.service import ConfigItemNotFoundException
from sunbeam.core.common import read_config, update_config
from sunbeam.core.manifest import BGPPeer, Manifest, enable_neutron_bgp


def numbered_peer(local: IPv4Interface, peer: BGPPeer) -> tuple[str, str]:
    """Validate the local transit address and resolve its on-link peer."""
    network = local.network
    if (
        local.ip.is_multicast
        or local.ip.is_unspecified
        or local.ip.is_loopback
        or (
            network.prefixlen < 31
            and local.ip in (network.network_address, network.broadcast_address)
        )
    ):
        raise ValueError(f"{local.ip} is not a usable transit address")

    if peer.peer_address_source == "derived":
        if network.prefixlen == 32:
            raise ValueError("A /32 requires an explicit IPv4 peer")
        first = next(network.hosts())
        address = first + 1
        if network.prefixlen in (30, 31) and local.ip != first:
            raise ValueError(
                "Peer derivation requires the first usable address on the bridge"
            )
    elif peer.peer_address:
        address = IPv4Address(peer.peer_address)
    else:
        raise ValueError("Numbered BGP requires an explicit or derived IPv4 peer")
    if (
        address == local.ip
        or address.is_multicast
        or address.is_unspecified
        or (address.is_loopback or address.is_reserved)
    ):
        raise ValueError(f"{address} is not a valid distinct IPv4 peer")
    if network.prefixlen < 32 and (
        address not in network
        or (
            network.prefixlen < 31
            and address in (network.network_address, network.broadcast_address)
        )
    ):
        raise ValueError(f"Peer {address} is not a usable address on {network}")
    return str(local), str(address)


def prepare_intent(
    client: Client,
    manifest: Manifest,
    *,
    control_plane_exists: bool,
    state_key: str,
    provider: str,
    activate_existing: Callable[[], None] | None = None,
    allow_additions: bool = False,
) -> None:
    """Validate BGP intent and record it after any required activation."""
    intent = manifest_intent(manifest)
    previous = stored_intent(client, state_key)
    validate_intent(intent, previous, provider, allow_additions=allow_additions)
    if intent is None:
        return
    if control_plane_exists and previous is None:
        if activate_existing is None:
            raise ValueError(
                f"To enable {provider} BGP on an existing deployment, run "
                "'sunbeam configure bgp'"
            )
        activate_existing()

    enable_neutron_bgp(manifest)
    if intent != previous:
        update_config(client, state_key, intent)


def manifest_intent(manifest: Manifest) -> dict | None:
    """Return the BGP settings that are persisted for the deployment."""
    core = manifest.core.config
    fabric = core.active_bgp
    return (
        {
            "fabric": fabric.model_dump(
                mode="json", by_alias=True, exclude={"enabled"}, exclude_none=True
            ),
            "external-networks": {
                physnet: network.model_dump(mode="json")
                for physnet, network in (core.external_networks or {}).items()
            },
        }
        if fabric
        else None
    )


def stored_intent(client: Client, state_key: str) -> dict | None:
    """Read the saved deployment intent without initializing cluster state."""
    try:
        return read_config(client, state_key)
    except ConfigItemNotFoundException:
        return None


def validate_intent(
    intent: dict | None,
    previous: dict | None,
    provider: str,
    *,
    allow_additions: bool = False,
) -> None:
    """Reject live intent changes that this backend cannot reconcile."""
    if previous is not None and previous != intent:
        if allow_additions and intent is not None and _extends_intent(previous, intent):
            return
        raise ValueError(
            f"Disabling or changing {provider} BGP on an existing deployment "
            "is not supported"
        )


def _extends_intent(previous: dict, desired: dict) -> bool:
    if previous["external-networks"] != desired["external-networks"]:
        return False
    old = previous["fabric"]
    new = desired["fabric"]
    if any(old[key] != new[key] for key in ("peering-mode", "local-asn-range")):
        return False
    if any(
        new.get("hosts", {}).get(name) != host
        for name, host in old.get("hosts", {}).items()
    ):
        return False
    for name, rack in old["racks"].items():
        uplinks = new["racks"].get(name, {}).get("uplinks", {})
        if any(uplinks.get(name) != peer for name, peer in rack["uplinks"].items()):
            return False
    return True
