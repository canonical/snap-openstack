# SPDX-FileCopyrightText: 2026 - Canonical Ltd
# SPDX-License-Identifier: Apache-2.0

import json
from unittest.mock import Mock

import pytest
import yaml
from click.testing import CliRunner

from sunbeam.clusterd.service import ConfigItemNotFoundException
from sunbeam.commands.manifest import generate
from sunbeam.core.manifest import Manifest
from sunbeam.core.openstack import ENDPOINTS_CONFIG_KEY
from sunbeam.provider.local.deployment import LocalDeployment
from sunbeam.provider.maas.client import MaasClient
from sunbeam.provider.maas.deployment import MaasDeployment
from sunbeam.steps.k8s import K8S_ADDONS_CONFIG_KEY
from sunbeam.steps.openstack import EndpointsConfigurationStep


@pytest.mark.parametrize("provider", [LocalDeployment, MaasDeployment])
@pytest.mark.parametrize("configured", [False, True])
def test_generate_endpoint_manifest_round_trip(tmp_path, mocker, provider, configured):
    addresses = "192.0.2.25-192.0.2.40"
    public_ingress = {"hostname": "api.example.test", "ip": "192.0.2.26"}
    answers = (
        {
            K8S_ADDONS_CONFIG_KEY: {"k8s-addons": {"loadbalancer": addresses}},
            ENDPOINTS_CONFIG_KEY: {"ingress-public": public_ingress},
        }
        if configured
        else {}
    )

    def get_config(key):
        if key not in answers:
            raise ConfigItemNotFoundException(key)
        return json.dumps(answers[key])

    deployment = provider.model_construct(name="test", juju_controller=None)
    deployment._manifest = Manifest()
    client = Mock()
    client.cluster.get_config.side_effect = get_config
    deployment._client = client
    if provider is LocalDeployment:
        deployment._management_cidr = "192.0.2.0/24"
        mocker.patch(
            "sunbeam.provider.local.deployment.utils.get_fqdn",
            return_value="beam.example.test",
        )
    else:
        maas = Mock()
        maas.get_http_proxy.return_value = None
        maas.get_dns_servers.return_value = ["192.0.2.53"]
        mocker.patch.object(MaasClient, "from_deployment", return_value=maas)
        if configured:
            deployment.clusterd_address = "https://192.0.2.11"
            deployment.clusterd_certificate_authority = "test-ca"
            deployment.clusterd_certpair = Mock()

    manager = Mock()
    manager.features.return_value = {}
    manager.get_preseed_questions_content.return_value = []
    mocker.patch.object(provider, "get_feature_manager", return_value=manager)
    output = tmp_path / "manifest.yaml"

    result = CliRunner().invoke(
        generate, ["--manifest-file", str(output)], obj=deployment
    )

    assert result.exit_code == 0, result.exception
    content = output.read_text()
    assert content.count("\n    endpoints:\n") == 1
    manifest_data = yaml.safe_load(content)
    config = manifest_data["core"]["config"]
    assert "k8s-addons" not in config
    endpoints = config["endpoints"]
    if provider is LocalDeployment:
        expected_pool = addresses if configured else "172.16.1.201-172.16.1.240"
        assert endpoints["pools"]["shared"]["addresses"] == expected_pool
    else:
        assert "pools" not in endpoints
    if configured:
        assert endpoints["ingress-public"] == {
            "hostname": public_ingress["hostname"],
            "address": public_ingress["ip"],
        }

    manifest = deployment.parse_manifest(manifest_data)
    step = EndpointsConfigurationStep(client, manifest, accept_defaults=True)
    mocker.patch.object(step, "_validate_endpoint", return_value=True)
    step.prompt()

    assert step.variables["configure"] is configured
    if configured:
        assert step.variables["ingress-public"]["ip"] == public_ingress["ip"]
