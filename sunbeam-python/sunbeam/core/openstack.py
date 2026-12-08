# SPDX-FileCopyrightText: 2024 - Canonical Ltd
# SPDX-License-Identifier: Apache-2.0

import ipaddress
import logging
import typing

from rich.console import Console

from sunbeam.clusterd.client import Client
from sunbeam.clusterd.service import ConfigItemNotFoundException
from sunbeam.core.common import AnyAddress, read_config
from sunbeam.core.questions import QuestionBank, show_questions

if typing.TYPE_CHECKING:
    from sunbeam.core.manifest import Manifest

LOG = logging.getLogger(__name__)

OPENSTACK_MODEL = "openstack"
REGION_CONFIG_KEY = "Region"
DEFAULT_REGION = "RegionOne"
ENDPOINTS_CONFIG_KEY = "Endpoints"

INGRESS_ENDPOINT_TYPES = ["internal", "public", "rgw"]


INGRESS_ENDPOINT_TERRAFORM_MAP = {
    "internal": "traefik-config",
    "public": "traefik-public-config",
    "rgw": "traefik-rgw-config",
}


# Traefik application serving each ingress endpoint.
INGRESS_ENDPOINT_APPLICATION_MAP = {
    "internal": "traefik",
    "public": "traefik-public",
    "rgw": "traefik-rgw",
}


def get_ingress_endpoint_key(endpoint_type: str) -> str:
    """Get the config key for an ingress endpoint type."""
    return f"ingress-{endpoint_type}"


def _parse_ip(endpoint: str, ip: str) -> AnyAddress | None:
    try:
        return ipaddress.ip_address(ip)
    except ValueError:
        LOG.debug("Ignoring invalid IP %r for %s endpoint", ip, endpoint)
        return None


def _pinned_endpoint_ips_from_manifest(
    manifest: "Manifest | None",
) -> dict[str, AnyAddress]:
    endpoints = manifest.core.config.endpoints if manifest else None
    if not endpoints:
        return {}
    pinned: dict[str, AnyAddress] = {}
    for endpoint in INGRESS_ENDPOINT_TYPES:
        endpoint_config = getattr(endpoints, f"ingress_{endpoint}", None)
        if endpoint_config and endpoint_config.ip:
            if ip := _parse_ip(endpoint, str(endpoint_config.ip)):
                pinned[endpoint] = ip
    return pinned


def get_pinned_endpoint_ips(
    client: Client, manifest: "Manifest | None" = None
) -> dict[str, AnyAddress]:
    """Return the IP addresses explicitly configured for ingress endpoints.

    Mirrors what is rendered in the traefik loadbalancer annotations: an IP is
    pinned only when endpoints are configured and the endpoint has
    ``configure_ip`` set with an ``ip``.

    The endpoints are only stored in the cluster once they are configured,
    after k8s is deployed. Until then, the IPs defined in ``manifest`` are
    used, so they are kept out of automatic allocation from the start.

    :return: mapping of endpoint type (internal, public, rgw) to IP address
    """
    try:
        endpoints_config = read_config(client, ENDPOINTS_CONFIG_KEY)
    except ConfigItemNotFoundException:
        return _pinned_endpoint_ips_from_manifest(manifest)

    if not endpoints_config.get("configure", False):
        return {}

    pinned: dict[str, AnyAddress] = {}
    for endpoint in INGRESS_ENDPOINT_TYPES:
        endpoint_config = endpoints_config.get(get_ingress_endpoint_key(endpoint))
        if not endpoint_config or not endpoint_config.get("configure_ip"):
            continue
        ip = endpoint_config.get("ip")
        if ip and (address := _parse_ip(endpoint, ip)):
            pinned[endpoint] = address
    return pinned


def generate_endpoint_preseed_questions(
    endpoint_questions_func: typing.Callable[[str], dict],
    console: Console,
    variables: dict,
    shared_pool_bank: QuestionBank | None = None,
) -> list[str]:
    """Generate preseed questions for endpoint configuration.

    Args:
        endpoint_questions_func: Function that takes endpoint type and returns questions
        console: Rich console for output
        variables: Previous answers/variables
        shared_pool_bank: Questions for the Manual deployment's shared address pool

    Returns:
        List of preseed content lines
    """
    preseed_content = ["    endpoints:"]

    for endpoint in INGRESS_ENDPOINT_TYPES:
        endpoint_key = get_ingress_endpoint_key(endpoint)
        answers = variables.get(endpoint_key) or {}
        questions = {
            "address" if name == "ip" else name: question
            for name, question in endpoint_questions_func(endpoint).items()
            if not name.startswith("configure")
        }
        endpoint_bank = QuestionBank(
            questions=questions,
            console=console,
            previous_answers={**answers, "address": answers.get("ip")},
        )
        preseed_content.extend(
            show_questions(
                endpoint_bank,
                section=endpoint_key,
                section_description=f"{endpoint.title()} Endpoint",
                initial_indent=6,
            )
        )

    if shared_pool_bank is not None:
        preseed_content.extend(
            show_questions(
                shared_pool_bank, section="pools", subsection="shared", initial_indent=6
            )
        )

    return preseed_content
