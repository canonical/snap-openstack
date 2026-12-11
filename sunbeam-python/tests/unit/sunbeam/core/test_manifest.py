# SPDX-FileCopyrightText: 2024 - Canonical Ltd
# SPDX-License-Identifier: Apache-2.0

from pathlib import Path
from unittest.mock import Mock

import pytest
import yaml
import yaml.scanner
from pydantic import ValidationError

import sunbeam.core.manifest as manifest_mod
from sunbeam.clusterd.service import (
    ClusterServiceUnavailableException,
    ManifestItemNotFoundException,
)
from sunbeam.core.common import ResultType

test_manifest = """
core:
  software:
    juju:
      bootstrap_args:
        - --agent-version=3.2.4
    charms:
      keystone-k8s:
        channel: 2023.1/stable
        revision: 234
        config:
          debug: True
      glance-k8s:
        channel: 2023.1/stable
        revision: 134
    terraform:
      openstack-plan:
        source: /home/ubuntu/openstack-tf
      hypervisor-plan:
        source: /home/ubuntu/hypervisor-tf
"""

malformed_test_manifest = """
core:
  software:
    charms:
      keystone-k8s:
        channel: 2023.1/stable
        revision: 234
        conf
"""

test_manifest_invalid_values = """
core:
  software:
    charms:
      keystone-k8s:
        channel: 2023.1/stable
        revision: 234
        # Config value should be dictionary but provided str
        config: debug
"""

test_manifest_incorrect_terraform_key = {
    "core": {
        "software": {
            "charms": {
                "keystone-k8s": {
                    "channel": "2023.1/stable",
                    "revision": 234,
                    "config": {"debug": True},
                }
            },
            "terraform": {
                "fake-plan": {"source": "/home/ubuntu/tfplan"},
            },
        }
    }
}


@pytest.fixture()
def snap_conf(snap, mocker):
    snap.config.get.side_effect = lambda key: {
        "deployment.risk": "stable",
        "deployment.version": "2024.1",
    }.get(key, None)
    mocker.patch.object(manifest_mod, "Snap", return_value=snap)
    return snap


class TestSoftwareConfig:
    def test_merge(self):
        config1 = manifest_mod.SoftwareConfig(
            charms={"my-charm-1": manifest_mod.CharmManifest()}
        )
        config2 = manifest_mod.SoftwareConfig(
            charms={"my-charm-2": manifest_mod.CharmManifest(channel="37")}
        )
        result = config1.merge(config2)
        assert result.charms == {
            "my-charm-1": manifest_mod.CharmManifest(),
            "my-charm-2": manifest_mod.CharmManifest(channel="37"),
        }


class TestManifest:
    def test_merge(self):
        manifest1 = manifest_mod.Manifest(
            core=manifest_mod.CoreManifest(
                software=manifest_mod.SoftwareConfig(
                    charms={"my-charm-1": manifest_mod.CharmManifest()}
                )
            )
        )
        manifest2 = manifest_mod.Manifest(
            core=manifest_mod.CoreManifest(
                software=manifest_mod.SoftwareConfig(
                    charms={"my-charm-2": manifest_mod.CharmManifest(channel="37")}
                )
            )
        )
        software_merged = manifest1.core.software.merge(manifest2.core.software)
        result = manifest_mod.Manifest.merge(manifest1, manifest2)
        assert result.core.software == software_merged

    def test_load(self, mocker, snap, tmpdir):
        mocker.patch.object(manifest_mod, "Snap", return_value=snap)
        manifest_file = tmpdir.mkdir("manifests").join("test_manifest.yaml")
        manifest_file.write(test_manifest)
        manifest_obj = manifest_mod.Manifest.from_file(manifest_file)
        ks_manifest = manifest_obj.core.software.charms["keystone-k8s"]
        assert ks_manifest.channel == "2023.1/stable"
        assert ks_manifest.revision == 234
        assert ks_manifest.config == {"debug": True}

        # Assert defaults does not exist
        assert "nova" not in manifest_obj.core.software.charms.keys()

        test_manifest_dict = yaml.safe_load(test_manifest)
        assert (
            manifest_obj.core.software.juju.bootstrap_args
            == test_manifest_dict["core"]["software"]["juju"]["bootstrap_args"]  # noqa: W503
        )

    def test_malformed_manifest(self, mocker, snap, tmpdir):
        mocker.patch.object(manifest_mod, "Snap", return_value=snap)
        manifest_file = tmpdir.mkdir("manifests").join("test_manifest.yaml")
        manifest_file.write(malformed_test_manifest)
        with pytest.raises(yaml.scanner.ScannerError):
            manifest_mod.Manifest.from_file(manifest_file)

    def test_load_manifest_invalid_values(self, mocker, snap, tmpdir):
        mocker.patch.object(manifest_mod, "Snap", return_value=snap)
        manifest_file = tmpdir.mkdir("manifests").join("test_manifest.yaml")
        manifest_file.write(test_manifest_invalid_values)
        with pytest.raises(ValidationError):
            manifest_mod.Manifest.from_file(manifest_file)

    def test_validate_terraform_keys(self, snap):
        manifest_ = manifest_mod.Manifest.model_validate(
            test_manifest_incorrect_terraform_key
        )
        with pytest.raises(ValueError, match=r"unknown keys \['fake-plan'\]"):
            manifest_.validate_against_default(
                manifest_mod.Manifest(
                    core=manifest_mod.CoreManifest(
                        software=manifest_mod.SoftwareConfig(
                            terraform={
                                "openstack-plan": manifest_mod.TerraformManifest(
                                    source=Path("...")
                                )
                            }
                        )
                    )
                )
            )

    def test_validate_charm_keys(self):
        software = manifest_mod.SoftwareConfig(
            charms={
                "keystone-k8s": manifest_mod.CharmManifest(),
                "fake-k8s": manifest_mod.CharmManifest(),
            }
        )
        default = manifest_mod.SoftwareConfig(
            charms={"keystone-k8s": manifest_mod.CharmManifest()}
        )
        with pytest.raises(ValueError, match=r"unknown keys \['fake-k8s'\]"):
            software.validate_charm_keys(default)

    def test_find_charm_in_core(self):
        charm = manifest_mod.CharmManifest(channel="2024.1/stable", revision=100)
        manifest = manifest_mod.Manifest(
            core=manifest_mod.CoreManifest(
                software=manifest_mod.SoftwareConfig(charms={"keystone-k8s": charm})
            )
        )
        assert manifest.find_charm("keystone-k8s") is charm

    def test_find_charm_in_feature(self):
        charm = manifest_mod.CharmManifest(channel="2024.1/stable", revision=50)
        manifest = manifest_mod.Manifest(
            features={
                "vault": manifest_mod.FeatureManifest(
                    software=manifest_mod.SoftwareConfig(charms={"vault-k8s": charm})
                )
            }
        )
        assert manifest.find_charm("vault-k8s") is charm

    def test_find_charm_in_feature_group(self):
        charm = manifest_mod.CharmManifest(channel="2024.1/stable")
        manifest = manifest_mod.Manifest(
            features={
                "observability": manifest_mod.FeatureGroupManifest(
                    root={
                        "grafana": manifest_mod.FeatureManifest(
                            software=manifest_mod.SoftwareConfig(
                                charms={"grafana-k8s": charm}
                            )
                        )
                    }
                )
            }
        )
        assert manifest.find_charm("grafana-k8s") is charm

    def test_get_feature_in_feature_group_by_qualified_name(self):
        feature = manifest_mod.FeatureManifest()
        manifest = manifest_mod.Manifest(
            features={
                "observability": manifest_mod.FeatureGroupManifest(
                    root={"embedded": feature}
                )
            }
        )

        assert manifest.get_feature("embedded") is feature
        assert manifest.get_feature("observability.embedded") is feature

    def test_find_charm_not_found(self):
        manifest = manifest_mod.Manifest(
            core=manifest_mod.CoreManifest(
                software=manifest_mod.SoftwareConfig(
                    charms={"keystone-k8s": manifest_mod.CharmManifest()}
                )
            )
        )
        assert manifest.find_charm("not-a-charm-k8s") is None


@pytest.fixture
def edge_manifest(mocker, snap_conf):
    edge_manifest = snap_conf.paths.snap / "etc" / "manifests" / "edge.yml"
    edge_manifest.parent.mkdir(parents=True, exist_ok=True)
    edge_manifest.write_text(test_manifest)
    mocker.patch.object(
        manifest_mod, "embedded_manifest_path", return_value=edge_manifest
    )


class TestAddManifestStep:
    def make_step(self, client, *args, **kwargs):
        deployment = Mock(get_client=Mock(return_value=client))
        return manifest_mod.AddManifestStep(deployment, *args, **kwargs)

    def test_is_skip(self, tmpdir, snap_conf, edge_manifest, step_context):
        # Manifest in cluster DB different from user provided manifest
        client = Mock()
        client.cluster.get_latest_manifest.return_value = {"data": "charms: {}"}
        manifest_file = tmpdir.mkdir("manifests").join("test_manifest.yaml")
        manifest_file.write(test_manifest)
        step = self.make_step(client, manifest_file)
        result = step.is_skip(step_context)

        assert result.result_type == ResultType.COMPLETED

    def test_is_skip_apply_same_manifest(
        self, tmpdir, snap_conf, edge_manifest, step_context
    ):
        # Manifest in cluster DB same as user provided manifest
        client = Mock()
        client.cluster.get_latest_manifest.return_value = {"data": test_manifest}
        manifest_file = tmpdir.mkdir("manifests").join("test_manifest.yaml")
        manifest_file.write(test_manifest)
        step = self.make_step(client, manifest_file)
        result = step.is_skip(step_context)

        assert result.result_type == ResultType.SKIPPED

    def test_is_skip_clear(self, snap_conf, edge_manifest, step_context):
        # Manifest in cluster DB same as user provided manifest
        client = Mock()
        client.cluster.get_latest_manifest.return_value = {"data": test_manifest}
        step = self.make_step(client, clear=True)
        result = step.is_skip(step_context)

        assert step.manifest_content == manifest_mod.EMPTY_MANIFEST
        assert result.result_type == ResultType.COMPLETED

    def test_is_skip_no_manifest_apply_same(
        self, snap_conf, edge_manifest, step_context
    ):
        # Manifest in cluster DB same as user provided manifest
        empty_manifest_str = yaml.safe_dump(manifest_mod.EMPTY_MANIFEST)
        client = Mock()
        client.cluster.get_latest_manifest.return_value = {"data": empty_manifest_str}
        step = self.make_step(client)
        result = step.is_skip(step_context)

        assert result.result_type == ResultType.SKIPPED

    def test_is_skip_no_connection_to_clusterdb(
        self, snap_conf, edge_manifest, step_context
    ):
        client = Mock()
        client.cluster.get_latest_manifest.side_effect = (
            ClusterServiceUnavailableException("Cluster unavailable..")
        )
        step = self.make_step(client, clear=True)
        result = step.is_skip(step_context)

        assert result.result_type == ResultType.FAILED

    def test_is_skip_with_no_manifest_in_db(
        self, snap_conf, edge_manifest, step_context
    ):
        client = Mock()
        client.cluster.get_latest_manifest.side_effect = ManifestItemNotFoundException(
            "Manifest Item not found."
        )
        step = self.make_step(client, clear=True)
        result = step.is_skip(step_context)

        assert result.result_type == ResultType.COMPLETED

    def test_is_skip_no_manifest_risk_edge(
        self, snap_conf, edge_manifest, step_context
    ):
        snap_conf.config.get.side_effect = lambda key: {
            "deployment.risk": "edge",
            "deployment.version": "2024.1",
        }.get(key, None)
        client = Mock()
        client.cluster.get_latest_manifest.side_effect = ManifestItemNotFoundException(
            "Manifest Item not found."
        )
        step = self.make_step(client)
        result = step.is_skip(step_context)

        manifest_mod.embedded_manifest_path.assert_called_once_with(
            snap_conf, "2024.1", "edge"
        )
        assert result.result_type == ResultType.COMPLETED

    def test_run(self, tmpdir, snap_conf, edge_manifest, step_context):
        client = Mock()
        client.cluster.get_latest_manifest.return_value = {"data": "charms: {}"}
        manifest_file = tmpdir.mkdir("manifests").join("test_manifest.yaml")
        manifest_file.write(test_manifest)
        step = self.make_step(client, manifest_file)
        step.manifest_content = yaml.safe_load(test_manifest)
        result = step.run(step_context)

        client.cluster.add_manifest.assert_called_once_with(
            data=yaml.safe_dump(step.manifest_content)
        )
        assert result.result_type == ResultType.COMPLETED

    def test_run_with_no_manifest(self, snap_conf, edge_manifest, step_context):
        client = Mock()
        step = self.make_step(client)
        step.manifest_content = manifest_mod.EMPTY_MANIFEST
        result = step.run(step_context)

        client.cluster.add_manifest.assert_called_once_with(
            data=yaml.safe_dump(manifest_mod.EMPTY_MANIFEST)
        )
        assert result.result_type == ResultType.COMPLETED

    def test_run_with_no_connection_to_clusterdb(
        self, snap_conf, edge_manifest, step_context
    ):
        client = Mock()
        client.cluster.add_manifest.side_effect = ClusterServiceUnavailableException(
            "Cluster unavailable.."
        )
        step = self.make_step(client)
        step.manifest_content = manifest_mod.EMPTY_MANIFEST
        result = step.run(step_context)

        client.cluster.add_manifest.assert_called_once_with(
            data=yaml.safe_dump(manifest_mod.EMPTY_MANIFEST)
        )
        assert result.result_type == ResultType.FAILED


class TestNtpServers:
    def test_omitted_by_default(self):
        assert manifest_mod.CoreConfig().ntp_servers is None

    def test_load_from_alias(self):
        config = manifest_mod.CoreConfig.model_validate(
            {"ntp-servers": ["ntp1.example.com", "192.0.2.1"]}
        )
        assert config.ntp_servers == ["ntp1.example.com", "192.0.2.1"]
        dumped = config.model_dump(by_alias=True, exclude_none=True)
        assert dumped == {"ntp-servers": ["ntp1.example.com", "192.0.2.1"]}

    @pytest.mark.parametrize(
        "server,expected",
        [
            ("NTP1.Example.COM", "ntp1.example.com"),
            ("ntp.example.com.", "ntp.example.com"),
            ("ntp", "ntp"),
            (" 192.0.2.1 ", "192.0.2.1"),
            ("2001:db8::1", "2001:db8::1"),
            ("[2001:db8::1]", "2001:db8::1"),
        ],
    )
    def test_valid(self, server, expected):
        config = manifest_mod.CoreConfig.model_validate({"ntp-servers": [server]})
        assert config.ntp_servers == [expected]

    @pytest.mark.parametrize(
        "servers",
        [
            [],
            [""],
            ["ntp://ntp.example.com"],
            ["ntp.example.com:123"],
            ["ntp.example.com?iburst=true"],
            ["-bad.example.com"],
            ["bad_host.example.com"],
            ["999.1.1.1"],
            ["a" * 64 + ".example.com"],
            ["ntp.example.com", "NTP.example.com"],
            "ntp.example.com",
        ],
    )
    def test_invalid(self, servers):
        with pytest.raises(ValidationError):
            manifest_mod.CoreConfig.model_validate({"ntp-servers": servers})

    def test_merge_override_replaces_list(self):
        software = manifest_mod.SoftwareConfig()
        base = manifest_mod.CoreManifest(
            config=manifest_mod.CoreConfig.model_validate(
                {"ntp-servers": ["a.example.com"]}
            ),
            software=software,
        )
        other = manifest_mod.CoreManifest(
            config=manifest_mod.CoreConfig.model_validate(
                {"ntp-servers": ["b.example.com"]}
            ),
            software=software,
        )
        assert base.merge(other).config.ntp_servers == ["b.example.com"]
