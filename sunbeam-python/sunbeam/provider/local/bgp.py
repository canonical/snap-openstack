# SPDX-FileCopyrightText: 2026 - Canonical Ltd
# SPDX-License-Identifier: Apache-2.0

"""Resolve BGP settings for operator-provisioned manual uplinks."""

from sunbeam.core.manifest import BGPConfig

INTENT_KEY = "LocalBGPIntent"


def resolve_hosts(config: BGPConfig) -> dict[str, dict]:
    """Resolve and validate explicit per-host uplinks and session identities."""
    if not config.hosts:
        raise ValueError("Manual BGP requires core.config.bgp.hosts")
    start, end = config.local_asn_range
    settings: dict[str, dict] = {}
    router_ids = set()
    asns = set()
    for name, host in config.hosts.items():
        rack = config.racks.get(host.rack)
        if rack is None or host.uplink not in rack.uplinks:
            raise ValueError(f"{name}: unknown BGP rack or uplink")
        if host.bridge in {host.interface, "microovn-ic"}:
            raise ValueError(f"{name}: invalid BGP bridge {host.bridge!r}")
        asn = host.local_asn or (start if end - start == 1 else None)
        if asn is None or not start <= asn < end:
            raise ValueError(f"{name}: specify local-asn in the configured range")
        if end - start > 1 and asn in asns:
            raise ValueError(f"{name}: duplicate BGP local-asn {asn}")
        asns.add(asn)
        if host.router_id.is_unspecified or host.router_id in router_ids:
            raise ValueError(f"{name}: invalid or duplicate BGP router-id")
        router_ids.add(host.router_id)

        peer = rack.uplinks[host.uplink]
        uplink = {
            "bridge": host.bridge,
            "interface": host.interface,
            "mode": "existing",
        }
        peer_address = peer.peer_address
        uplink["peer"] = f"{peer.peer_asn}@{peer_address}"
        settings[name] = {
            "rack": host.rack,
            "local-asn": asn,
            "router-id": str(host.router_id),
            "peering-mode": config.peering_mode,
            "uplinks": [uplink],
        }
    return settings
