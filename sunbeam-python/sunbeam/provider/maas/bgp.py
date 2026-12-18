# SPDX-FileCopyrightText: 2026 - Canonical Ltd
# SPDX-License-Identifier: Apache-2.0

"""Resolve the MAAS BGP bridge configuration."""

from __future__ import annotations

import hashlib
import re
import socket
from datetime import UTC, datetime
from ipaddress import IPv4Address, IPv4Interface, ip_interface, ip_network
from uuid import uuid4

from sunbeam.clusterd.client import Client
from sunbeam.clusterd.service import (
    ConfigItemNotFoundException,
    TerraformPlanLockConflictException,
)
from sunbeam.core.common import read_config, update_config
from sunbeam.core.manifest import BGP_INTERFACE_PATTERN, BGPConfig, BGPPeer, Manifest
from sunbeam.provider.common.bgp import numbered_peer, prepare_intent
from sunbeam.provider.maas.client import MaasClient, list_machines

STATE_KEY = "MaasBGP"
INTENT_KEY = "MaasBGPIntent"


def resolve_uplinks(
    config: BGPConfig, machine: dict, *, physnet: str
) -> list[dict[str, str]]:
    """Resolve each tagged physical NIC and its adopted or managed OVS bridge."""
    hostname = machine["hostname"]
    zone = machine["zone"]
    if zone not in config.racks:
        raise ValueError(f"{hostname}: MAAS zone {zone!r} has no BGP rack")

    uplinks = config.racks[zone].uplinks
    nics = machine["nics"]
    bridges = []
    for uplink, peer in sorted(uplinks.items()):
        tag = f"bgp:{uplink}"
        matched = [nic for nic in nics if tag in nic["tags"]]
        if len(matched) != 1 or matched[0].get("type") != "physical":
            raise ValueError(
                f"{hostname}: tag exactly one physical interface with {tag!r}"
            )
        nic = matched[0]
        if not re.fullmatch(BGP_INTERFACE_PATTERN, nic["name"]):
            raise ValueError(f"{hostname}: invalid BGP uplink name {nic['name']!r}")
        allowed_tags = {tag, f"neutron:{physnet}"}
        if any(
            t.startswith(("bgp:", "neutron:")) and t not in allowed_tags
            for t in nic["tags"]
        ):
            raise ValueError(
                f"{hostname}: conflicting networking tags on {nic['name']}"
            )
        bridge, attached = _resolve_bridge(hostname, nic, nics)
        settings = {
            "bridge": bridge,
            "interface": nic["name"],
            "peer": f"{peer.peer_asn}@{peer.peer_address}",
        }
        if config.peering_mode == "numbered":
            settings.update(_numbered_uplink(hostname, nic["name"], attached, peer))
        elif not attached:
            settings["mode"] = "managed"
        bridges.append(settings)
    if len({bridge["bridge"] for bridge in bridges}) != len(bridges):
        raise ValueError(f"{hostname}: BGP uplinks must use distinct OVS bridges")
    if config.peering_mode == "numbered":
        local_ips = {IPv4Interface(bridge["local-address"]).ip for bridge in bridges}
        peer_ips = {bridge["peer"].split("@")[1] for bridge in bridges}
        if min(len(local_ips), len(peer_ips)) != len(bridges):
            raise ValueError(
                f"{hostname}: numbered uplinks must use distinct local and peer IPs"
            )
    return bridges


def _resolve_bridge(
    hostname: str, nic: dict, nics: list[dict]
) -> tuple[str, list[dict]]:
    interface = nic["name"]
    parents = {nic["id"], interface}
    attached = [
        device for device in nics if parents.intersection(device.get("parents", []))
    ]
    if attached:
        device = attached[0]
        if (
            len(attached) != 1
            or device.get("type") != "bridge"
            or device.get("params", {}).get("bridge_type") != "ovs"
            or len(device["parents"]) != 1
            or any(tag.startswith("neutron:") for tag in device["tags"])
        ):
            raise ValueError(
                f"{hostname}: {interface} must be the single uplink of a "
                "dedicated MAAS OVS bridge"
            )
        bridge = device["name"]
        if not re.fullmatch(BGP_INTERFACE_PATTERN, bridge):
            raise ValueError(f"{hostname}: invalid BGP bridge name {bridge!r}")
        if bridge == "microovn-ic":
            raise ValueError(f"{hostname}: {bridge} is reserved for MicroOVN")
        return bridge, attached

    bridge = f"br-bgp-{interface}"
    if len(bridge) > 15:
        bridge = f"br-bgp-{hashlib.sha256(interface.encode()).hexdigest()[:8]}"
    if any(device["name"] == bridge for device in nics):
        raise ValueError(f"{hostname}: generated BGP bridge {bridge!r} already exists")
    return bridge, []


def _numbered_uplink(
    hostname: str, interface: str, bridges: list[dict], peer: BGPPeer
) -> dict[str, str]:
    if not bridges:
        raise ValueError(
            f"{hostname}: numbered BGP requires a MAAS OVS bridge with "
            f"a static IPv4 transit address on {interface}"
        )
    bridge = bridges[0]
    try:
        local, peer_address = _numbered_addresses(bridge, peer)
    except ValueError as exc:
        raise ValueError(f"{hostname}: {bridge['name']}: {exc}") from exc
    return {"local-address": local, "peer": f"{peer.peer_asn}@{peer_address}"}


def _numbered_addresses(bridge: dict, peer: BGPPeer) -> tuple[str, str]:
    """Resolve a MAAS static bridge address and its IPv4 ToR peer."""
    addresses: set[IPv4Interface] = set()
    for link in bridge.get("links", []):
        if link.get("mode") != "static" or not (address := link.get("ip_address")):
            continue
        subnet = (link.get("subnet") or {}).get("cidr")
        if not subnet:
            raise ValueError("A MAAS static transit address needs a subnet")
        from_subnet = ip_network(subnet)
        interface = ip_interface(f"{address}/{from_subnet.prefixlen}")
        if isinstance(interface, IPv4Interface):
            if interface.network != from_subnet:
                raise ValueError(
                    "Static IPv4 address does not belong to its MAAS subnet"
                )
            addresses.add(interface)
    if len(addresses) != 1:
        raise ValueError(
            "Assign exactly one static IPv4 transit address to the MAAS bridge"
        )
    local = addresses.pop()
    return numbered_peer(local, peer)


def prepare_deployment(
    client: Client, manifest: Manifest, *, control_plane_exists: bool
) -> None:
    """Check greenfield intent and select the companion Neutron charm option."""
    prepare_intent(
        client,
        manifest,
        control_plane_exists=control_plane_exists,
        state_key=INTENT_KEY,
        provider="MAAS",
    )


def resolve_maas_bridges(
    maas: MaasClient, config: BGPConfig, names: list[str], *, physnet: str
) -> tuple[dict[str, dict], dict[str, list[dict[str, str]]]]:
    """Validate participating nodes against the MAAS inventory."""
    machines = {m["hostname"]: m for m in list_machines(maas, hostname=names)}
    if missing := set(names) - machines.keys():
        raise ValueError(f"No MAAS inventory for {', '.join(sorted(missing))}")
    uplinks = {
        name: resolve_uplinks(config, machines[name], physnet=physnet) for name in names
    }
    if config.peering_mode == "numbered":
        validate_numbered_allocations(uplinks)
    return machines, uplinks


def validate_numbered_allocations(uplinks: dict[str, list[dict[str, str]]]) -> None:
    """Keep all chassis transit addresses distinct from each other and peers."""
    local_ips = [
        IPv4Interface(uplink["local-address"]).ip
        for settings in uplinks.values()
        for uplink in settings
    ]
    if len(local_ips) != len(set(local_ips)):
        raise ValueError("MAAS BGP nodes must have distinct transit IPv4 addresses")
    peers = {
        IPv4Address(uplink["peer"].partition("@")[2])
        for settings in uplinks.values()
        for uplink in settings
    }
    if collisions := peers.intersection(local_ips):
        addresses = ", ".join(map(str, sorted(collisions)))
        raise ValueError(f"MAAS BGP peer addresses are assigned to nodes: {addresses}")


def bridge_settings(
    client: Client,
    maas: MaasClient,
    config: BGPConfig,
    names: list[str],
    *,
    physnet: str,
    reserve: bool = True,
) -> dict[str, dict]:
    """Resolve and reserve settings for all participating nodes before wiring any."""
    if not names:
        return {}
    machines, uplinks = resolve_maas_bridges(maas, config, names, physnet=physnet)
    system_ids = [machines[name]["system_id"] for name in sorted(names)]
    if reserve:
        identities = _reserve_identities(client, config, system_ids)
    else:
        identities = _resolve_identities(client, config, system_ids)[0]["identities"]

    return {
        name: {
            "rack": machines[name]["zone"],
            "uplinks": uplinks[name],
            "peering-mode": config.peering_mode,
            **identities[machines[name]["system_id"]],
        }
        for name in names
    }


def _reserve_identities(
    client: Client, config: BGPConfig, system_ids: list[str]
) -> dict:
    lock = {
        "ID": str(uuid4()),
        "Operation": "Reserve MAAS BGP identities",
        "Who": socket.gethostname(),
        "Created": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%f001Z"),
    }
    try:
        client.cluster.lock_terraform_plan(STATE_KEY, lock)
    except TerraformPlanLockConflictException as exc:
        raise ValueError("Another MAAS BGP identity allocation is in progress") from exc
    try:
        state, changed = _resolve_identities(client, config, system_ids)
        if changed:
            update_config(client, STATE_KEY, state)
        return state["identities"]
    finally:
        client.cluster.unlock_terraform_plan(STATE_KEY, lock)


def _resolve_identities(
    client: Client, config: BGPConfig, system_ids: list[str]
) -> tuple[dict, bool]:
    try:
        saved = read_config(client, STATE_KEY)
    except ConfigItemNotFoundException:
        saved = {}

    start, end = config.local_asn_range
    if saved and saved["asn-range"] != [start, end]:
        raise ValueError("Changing MAAS BGP local-asn-range is not supported")
    original = saved.get("identities", {})
    identities = original.copy()
    used_asns = {identity["local-asn"] for identity in identities.values()}
    next_asn = start
    router_id_start = int(IPv4Address("10.0.0.1"))
    for system_id in system_ids:
        if system_id in identities:
            continue
        if end - start > 1:
            while next_asn in used_asns:
                next_asn += 1
            if next_asn >= end:
                raise ValueError("MAAS BGP local ASN allocation is exhausted")
        identities[system_id] = {
            "local-asn": next_asn,
            "router-id": str(IPv4Address(router_id_start + len(identities))),
        }
        used_asns.add(next_asn)
    return {"asn-range": [start, end], "identities": identities}, identities != original
