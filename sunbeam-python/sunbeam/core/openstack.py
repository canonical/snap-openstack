# SPDX-FileCopyrightText: 2024 - Canonical Ltd
# SPDX-License-Identifier: Apache-2.0

import typing

from rich.console import Console

from sunbeam.core.questions import QuestionBank, show_questions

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


def get_ingress_endpoint_key(endpoint_type: str) -> str:
    """Get the config key for an ingress endpoint type."""
    return f"ingress-{endpoint_type}"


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
