# SPDX-FileCopyrightText: 2024 - Canonical Ltd
# SPDX-License-Identifier: Apache-2.0

import copy
import ipaddress
import logging
import re
import typing
from pathlib import Path
from typing import Any

import pydantic
import yaml
from pydantic import AliasChoices, Field
from requests.exceptions import RequestException
from snaphelpers import Snap

from sunbeam import utils
from sunbeam.clusterd.client import Client
from sunbeam.clusterd.service import (
    ClusterServiceUnavailableException,
    ConfigItemNotFoundException,
    ManifestItemNotFoundException,
    RemoteException,
)
from sunbeam.core.charm_channel import CharmChannelError
from sunbeam.core.common import (
    BaseStep,
    Result,
    ResultType,
    StepContext,
    infer_risk,
    infer_version,
    read_config,
)

if typing.TYPE_CHECKING:
    from sunbeam.core.deployment import Deployment

# from sunbeam.feature_manager import FeatureManager
from sunbeam.versions import MANIFEST_CHARM_VERSIONS, TERRAFORM_DIR_NAMES, VarMap

LOG = logging.getLogger(__name__)
EMPTY_MANIFEST: dict[str, dict] = {"core": {"charms": {}, "terraform": {}}}


def embedded_manifest_path(snap: Snap, version: str, risk: str) -> Path:
    return snap.paths.snap / "etc" / "manifests" / version / f"{risk}.yml"


class ManifestModel(pydantic.BaseModel):
    """Base model for fixed manifest schemas.

    Unknown keys are rejected rather than ignored: a misspelled or misplaced
    field would otherwise be silently dropped, leaving configuration that is
    hard to detect and clean up later.
    """

    model_config = pydantic.ConfigDict(extra="forbid")


class JujuManifest(ManifestModel):
    # Setting Field alias not supported in pydantic 1.10.0
    # Old version of pydantic is used due to dependencies
    # with older version of paramiko from python-libjuju
    # Newer version of pydantic can be used once the below
    # PR is released
    # https://github.com/juju/python-libjuju/pull/1005
    bootstrap_args: list[str] = Field(
        default=[], description="Extra args for juju bootstrap"
    )
    scale_args: list[str] = Field(
        default=[], description="Extra args for juju enable-ha"
    )
    destroy_args: list[str] = Field(
        default=[], description="Extra args for juju destroy-controller"
    )
    bootstrap_model_configs: dict[str, dict[str, Any]] = Field(
        default={},
        description="""Mapping of model to model configuration.

        This model configuration are guaranteed to be applied at model creation
        only. Only, and only if, they are not overriden by Sunbeam.
        This is offered as a convenience to allow users an easy way to
        pass initial model configuration.
        """,
    )


class CharmManifest(pydantic.BaseModel):
    model_config = pydantic.ConfigDict(extra="allow")

    channel: str | None = Field(default=None, description="Channel for the charm")
    revision: int | None = Field(
        default=None, description="Revision number of the charm"
    )
    # rocks: dict[str, str] | None = Field(
    #     default=None, description="Rock images for the charm"
    # )
    config: dict[str, Any] | None = Field(
        default=None, description="Config options of the charm"
    )
    # source: Path | None = Field(
    #     default=None, description="Local charm bundle path"
    # )


class TerraformManifest(ManifestModel):
    source: Path = Field(description="Path to Terraform plan")

    @pydantic.field_serializer("source")
    def _serialize_source(self, value: Path) -> str:
        return str(value)


class SoftwareConfig(ManifestModel):
    juju: JujuManifest = JujuManifest()
    charms: dict[str, CharmManifest] = {}
    terraform: dict[str, TerraformManifest] = {}

    def validate_terraform_keys(self, default_software_config: "SoftwareConfig"):
        """Validate the terraform keys provided are expected."""
        if self.terraform:
            all_tfplans = default_software_config.terraform.keys()
            unknown_keys = set(self.terraform.keys()) - all_tfplans
            if unknown_keys:
                raise ValueError(
                    "Manifest Software Terraform has unknown keys "
                    f"{sorted(unknown_keys)}, keys should be one of "
                    f"{sorted(all_tfplans)}"
                )

    def validate_charm_keys(self, default_software_config: "SoftwareConfig"):
        """Validate the charm keys provided are expected."""
        if self.charms:
            all_charms = default_software_config.charms.keys()
            unknown_keys = set(self.charms.keys()) - all_charms
            if unknown_keys:
                raise ValueError(
                    "Manifest Software charms has unknown keys "
                    f"{sorted(unknown_keys)}, keys should be one of "
                    f"{sorted(all_charms)}"
                )

    def validate_against_default(
        self, default_software_config: "SoftwareConfig"
    ) -> None:
        """Validate the software config against the default software config."""
        self.validate_terraform_keys(default_software_config)
        self.validate_charm_keys(default_software_config)

    def merge(self, other: "SoftwareConfig") -> "SoftwareConfig":
        """Return a merged version of the software config."""
        juju = JujuManifest.model_validate(
            utils.merge_dict(
                self.juju.model_dump(by_alias=True),
                other.juju.model_dump(by_alias=True),
            )
        )
        charms: dict[str, CharmManifest] = utils.merge_dict(
            copy.deepcopy(self.charms), copy.deepcopy(other.charms)
        )
        terraform: dict[str, TerraformManifest] = utils.merge_dict(
            copy.deepcopy(self.terraform), copy.deepcopy(other.terraform)
        )
        return SoftwareConfig(juju=juju, charms=charms, terraform=terraform)


class FeatureConfig(ManifestModel):
    pass


class StorageBackendConfig(pydantic.BaseModel):
    """Base configuration model for storage backends."""

    model_config = pydantic.ConfigDict(
        alias_generator=pydantic.AliasGenerator(
            validation_alias=utils.to_kebab,
            serialization_alias=utils.to_kebab,
        ),
    )

    @pydantic.field_serializer("*", check_fields=False)
    def serialize_address_value(self, value: Any) -> Any:
        """Keep typed addresses compatible with YAML and Terraform."""
        if isinstance(value, (ipaddress.IPv4Address, ipaddress.IPv6Address)):
            return str(value)
        return value

    volume_backend_name: typing.Annotated[
        str | None,
        Field(description="Name that Cinder will report for this backend"),
    ] = None
    backend_availability_zone: typing.Annotated[
        str | None,
        Field(description="Availability zone to associate with this backend"),
    ] = None


def _default_software_config() -> SoftwareConfig:
    snap = Snap()
    return SoftwareConfig(
        charms={
            # The Kubernetes track guard resolves omitted channels when the
            # selection is applied, using the recorded and observed tracks.
            charm: CharmManifest(channel=None if charm == "k8s" else channel)
            for charm, channel in MANIFEST_CHARM_VERSIONS.items()
        },
        terraform={
            tfplan: TerraformManifest(source=snap.paths.snap / "etc" / tfplan_dir)
            for tfplan, tfplan_dir in TERRAFORM_DIR_NAMES.items()
        },
    )


_HOSTNAME_LABEL = re.compile(r"^(?!-)[A-Za-z0-9-]{1,63}(?<!-)$")


def validate_ntp_server(server: str) -> str:
    """Validate a single NTP server entry and return it normalised.

    Accepts an IPv4 address, an IPv6 address (with or without brackets)
    or an RFC 1123 hostname. Ports, schemes and chrony options are not
    accepted: advanced chrony settings are out of scope for the manifest.
    """
    if not isinstance(server, str):
        raise ValueError(f"Invalid NTP server {server!r}: must be a string")
    value = server.strip()
    candidate = value[1:-1] if value.startswith("[") and value.endswith("]") else value
    try:
        return str(ipaddress.ip_address(candidate))
    except ValueError:
        pass
    hostname = value.rstrip(".")
    if (
        hostname
        and len(hostname) <= 253
        and all(_HOSTNAME_LABEL.match(label) for label in hostname.split("."))
        # A purely numeric dotted name is a malformed IPv4 address, not a host.
        and not hostname.replace(".", "").isdigit()
    ):
        return hostname.lower()
    raise ValueError(
        f"Invalid NTP server {server!r}: expected a hostname or an IP address"
    )


def _str_serialize(value: Any | None) -> str | None:
    if value is not None:
        return str(value)
    return None


BGPASN = typing.Annotated[int, Field(strict=True, ge=1, le=4294967294)]
BGPASNEnd = typing.Annotated[int, Field(strict=True, le=4294967295)]


class BGPPeer(ManifestModel):
    peer_asn: BGPASN = Field(alias="peer-asn")
    peer_address: str | None = Field(default=None, alias="peer-address")
    peer_address_source: typing.Literal["explicit", "derived"] | None = Field(
        default=None, alias="peer-address-source"
    )

    @pydantic.field_validator("peer_address")
    @classmethod
    def validate_peer_address(cls, value: str | None) -> str | None:
        """Validate and normalize an explicit peer address."""
        return str(ipaddress.ip_address(value)) if value is not None else None


class BGPRack(ManifestModel):
    uplinks: dict[str, BGPPeer] = Field(min_length=1)


BGP_INTERFACE_PATTERN = r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,14}$"
BGPInterfaceName = typing.Annotated[str, Field(pattern=BGP_INTERFACE_PATTERN)]


class BGPHost(ManifestModel):
    """Manual network-role host with an operator-provisioned OVS uplink."""

    rack: str
    uplink: str
    bridge: BGPInterfaceName
    interface: BGPInterfaceName
    local_asn: BGPASN | None = Field(default=None, alias="local-asn")
    router_id: ipaddress.IPv4Address = Field(alias="router-id")
    local_address: ipaddress.IPv4Interface | None = Field(
        default=None, alias="local-address"
    )


class BGPConfig(ManifestModel):
    enabled: bool = True
    peering_mode: typing.Literal["unnumbered", "numbered"] = Field(alias="peering-mode")
    local_asn_range: tuple[BGPASN, BGPASNEnd] = Field(alias="local-asn-range")
    racks: dict[str, BGPRack] = Field(min_length=1)
    hosts: dict[str, BGPHost] | None = None

    @pydantic.model_validator(mode="after")
    def validate_fabric(self) -> typing.Self:
        """Validate the ASN interval and the peer declarations for this mode."""
        start, end = self.local_asn_range
        if start >= end:
            raise ValueError(
                "local-asn-range must be a non-empty end-exclusive interval"
            )
        if any(
            start <= peer.peer_asn < end
            for rack in self.racks.values()
            for peer in rack.uplinks.values()
        ):
            raise ValueError("local-asn-range must not overlap a ToR peer ASN")
        if any(
            not rack or not all(rack_config.uplinks)
            for rack, rack_config in self.racks.items()
        ):
            raise ValueError("BGP rack and uplink names must be non-empty")
        for rack in self.racks.values():
            for peer in rack.uplinks.values():
                if self.peering_mode == "unnumbered":
                    if not peer.peer_address or peer.peer_address_source == "derived":
                        raise ValueError(
                            "Unnumbered BGP requires an explicit IPv6 link-local peer"
                        )
                    address = ipaddress.ip_address(peer.peer_address)
                    if not isinstance(address, ipaddress.IPv6Address) or (
                        not address.is_link_local or address.scope_id
                    ):
                        raise ValueError(
                            "Use an IPv6 link-local peer address without a zone suffix"
                        )
                elif peer.peer_address_source == "derived":
                    if peer.peer_address is not None:
                        raise ValueError(
                            "A derived numbered peer cannot specify peer-address"
                        )
                elif not peer.peer_address or not isinstance(
                    ipaddress.ip_address(peer.peer_address), ipaddress.IPv4Address
                ):
                    raise ValueError(
                        "Numbered BGP requires an IPv4 peer address or derivation"
                    )
        return self


class CoreConfig(ManifestModel):
    class _ProxyConfig(ManifestModel):
        proxy_required: bool | None = None
        http_proxy: str | None = None
        https_proxy: str | None = None
        no_proxy: str | None = None

    class _BootstrapConfig(ManifestModel):
        management_cidr: str | None = pydantic.Field(
            default=None, description="Management network CIDR"
        )

    class _Addons(ManifestModel):
        metallb: str | None = None

    class _LegacyK8sAddons(ManifestModel):
        loadbalancer: str | None = None

    class _User(ManifestModel):
        run_demo_setup: bool | None = None
        username: str | None = None
        password: str | None = None
        cidr: str | None = None
        nameservers: str | None = None
        security_group_rules: bool | None = None
        remote_access_location: typing.Literal["local", "remote"] | None = None
        # Default physnet for user demo network
        physnet: str | None = None

    class _ExternalNetwork(ManifestModel):
        nic: str | None = pydantic.Field(
            None, deprecated="Deprecated. Use `nics` instead."
        )
        nics: dict[str, str] | None = pydantic.Field(
            None, description="Mapping of key hostname to nic name."
        )
        cidr: str | None = None
        gateway: str | None = None
        range: str | None = None
        network_type: typing.Literal["vlan", "flat"] | None = None
        segmentation_id: int | None = None
        routing: typing.Literal["bgp-unicast"] | None = None

    class _HostMicroCephConfig(ManifestModel):
        osd_devices: list[str] | None = None
        dangerous_i_acknowledge_i_will_lose_data_wipe_disks: bool = False

        @pydantic.field_validator("osd_devices", mode="before")
        @classmethod
        def _validate_osd_devices(cls, v):
            if isinstance(v, str):
                return v.split(",")
            return v

    class _Identity(ManifestModel):
        class _IdentitySAML2KeyAndCert(ManifestModel):
            certificate: str
            key: str

        class _IdentityProfile(ManifestModel):
            provider: str
            protocol: str
            config: dict[str, str]

        profiles: dict[str, _IdentityProfile]
        saml2_x509: _IdentitySAML2KeyAndCert

    class _PCI(ManifestModel):
        # Source: https://docs.openstack.org/nova/latest/configuration/config.html#pci.device_spec
        device_specs: list[dict[str, Any]] | None = None
        # https://docs.openstack.org/nova/latest/configuration/config.html#pci.alias
        aliases: list[dict[str, Any]] | None = None
        # Excluded PCI addresses per node.
        excluded_devices: dict[str, list[str]] | None = None

    class _HorizonConfig(ManifestModel):
        class _Resources(ManifestModel):
            custom_theme: Path | None = None

            @pydantic.field_validator("custom_theme", mode="before")
            @classmethod
            def _validate_custom_theme(cls, v):
                if isinstance(v, str) and not v.strip():
                    return None
                return v

        resources: _Resources | None = None

    class _Endpoints(ManifestModel):
        class _Endpoint(ManifestModel):
            hostname: str | None = None
            ip: pydantic.IPvAnyAddress | None = Field(default=None, alias="address")
            legacy_ip: pydantic.IPvAnyAddress | None = Field(
                default=None, validation_alias="ip", exclude=True
            )

            @pydantic.model_validator(mode="after")
            def _normalize_legacy_ip(self) -> typing.Self:
                if "legacy_ip" not in self.model_fields_set:
                    return self
                if self.ip is not None and self.legacy_ip not in (None, self.ip):
                    raise ValueError(
                        "conflicting ingress endpoint values for ip and address"
                    )
                if self.ip is None:
                    self.ip = self.legacy_ip
                self.legacy_ip = None
                self.model_fields_set.discard("legacy_ip")
                LOG.warning(
                    "Ingress endpoint field 'ip' is deprecated. Use 'address' instead."
                )
                return self

        class _Pools(ManifestModel):
            class _Shared(ManifestModel):
                addresses: str | None = None

            shared: _Shared | None = None

        ingress_internal: _Endpoint | None = pydantic.Field(
            None, alias="ingress-internal"
        )
        ingress_public: _Endpoint | None = pydantic.Field(None, alias="ingress-public")
        ingress_rgw: _Endpoint | None = pydantic.Field(None, alias="ingress-rgw")
        pools: _Pools | None = None

    class _DPDK(ManifestModel):
        enabled: bool = False
        datapath_cores: int = 0
        control_plane_cores: int = 0
        # MB
        memory: int = 0
        driver: str = "vfio-pci"
        ports: dict[str, list[str]] | None = None

    proxy: _ProxyConfig | None = None
    bootstrap: _BootstrapConfig | None = None
    maas_base: typing.Literal["ubuntu@24.04", "ubuntu@26.04"] | None = Field(
        default=None,
        description="Ubuntu base for MAAS provisioning (defaults to ubuntu@26.04)",
    )
    database: str | None = None
    region: str | None = None
    addons: _Addons | None = None
    legacy_k8s_addons: _LegacyK8sAddons | None = Field(
        default=None, validation_alias="k8s-addons", exclude=True
    )
    identity: _Identity | None = None
    endpoints: _Endpoints | None = None
    user: _User | None = None
    external_network: _ExternalNetwork | None = pydantic.Field(
        default=None,
        validation_alias=AliasChoices("external-network", "external_network"),
        serialization_alias="external-network",
        alias="external-network",
        description="Deprecated, use `external-networks` instead.",
    )
    external_networks: dict[str, _ExternalNetwork] | None = pydantic.Field(
        default=None,
        alias="external-networks",
        description="Mapping of physnet to external network.",
    )
    bgp: BGPConfig | None = None
    microceph_config: pydantic.RootModel[dict[str, _HostMicroCephConfig]] | None = None
    pci: _PCI | None = None
    horizon: _HorizonConfig | None = None
    dpdk: _DPDK | None = None
    ntp_servers: list[str] | None = pydantic.Field(
        default=None,
        validation_alias=AliasChoices("ntp-servers", "ntp_servers"),
        serialization_alias="ntp-servers",
        alias="ntp-servers",
        description=(
            "Cloud-wide NTP servers (hostnames or IP addresses) used by every"
            " chrony-client unit. Omit to use the charm's Ubuntu defaults."
        ),
    )

    @pydantic.field_validator("ntp_servers")
    @classmethod
    def _validate_ntp_servers(cls, v: list[str] | None) -> list[str] | None:
        if v is None:
            return v
        if not v:
            raise ValueError(
                "ntp-servers must not be empty, omit it to use the default sources"
            )
        servers = [validate_ntp_server(server) for server in v]
        if len(set(servers)) != len(servers):
            raise ValueError("ntp-servers must not contain duplicate entries")
        return servers

    @pydantic.model_validator(mode="after")
    def _normalize_legacy_endpoint_pool(self) -> typing.Self:
        if "legacy_k8s_addons" not in self.model_fields_set:
            return self
        if (
            self.legacy_k8s_addons
            and (addresses := self.legacy_k8s_addons.loadbalancer) is not None
        ):
            endpoints = (
                self.endpoints.model_copy(deep=True)
                if self.endpoints is not None
                else self._Endpoints.model_validate({})
            )
            pools = endpoints.pools or self._Endpoints._Pools()
            shared = pools.shared or self._Endpoints._Pools._Shared()
            if shared.addresses not in (None, addresses):
                raise ValueError(
                    "conflicting address pools in k8s-addons.loadbalancer and "
                    "endpoints.pools.shared.addresses"
                )
            shared.addresses = addresses
            pools.shared = shared
            endpoints.pools = pools
            self.endpoints = endpoints
        self.legacy_k8s_addons = None
        self.model_fields_set.discard("legacy_k8s_addons")
        LOG.warning(
            "k8s-addons.loadbalancer is deprecated. "
            "Use endpoints.pools.shared.addresses instead."
        )
        return self

    @property
    def active_bgp(self) -> BGPConfig | None:
        """Return the configuration when BGP is enabled."""
        return self.bgp if self.bgp and self.bgp.enabled else None

    @pydantic.model_validator(mode="after")
    def validate_bgp_external_network(self) -> typing.Self:
        """Require a single flat external network for BGP."""
        networks = self.external_networks or {}
        bgp_networks = [network for network in networks.values() if network.routing]
        legacy = self.external_network
        if legacy and legacy.routing:
            raise ValueError("Declare BGP routing under external-networks")
        if self.active_bgp is None and not bgp_networks:
            return self
        if (
            self.active_bgp is None
            or len(bgp_networks) != 1
            or len(networks) != 1
            or bgp_networks[0].network_type != "flat"
            or legacy is not None
        ):
            raise ValueError(
                "BGP requires core.config.bgp and exactly one flat external network "
                "with routing: bgp-unicast"
            )
        if bgp_networks[0].cidr:
            ipaddress.IPv4Network(bgp_networks[0].cidr)
        return self


class CoreManifest(ManifestModel):
    config: CoreConfig = CoreConfig()
    software: SoftwareConfig = pydantic.Field(default_factory=_default_software_config)

    def merge(self, other: "CoreManifest") -> "CoreManifest":
        """Merge the core manifest with the provided manifest."""
        config = CoreConfig.model_validate(
            utils.merge_dict(
                self.config.model_dump(by_alias=True),
                other.config.model_dump(by_alias=True),
            )
        )
        software = self.software.merge(other.software)
        return type(self)(config=config, software=software)


T = typing.TypeVar("T", bound=pydantic.BaseModel)


class _AddonManifest(ManifestModel, typing.Generic[T]):
    config: pydantic.SerializeAsAny[T] | None = None
    software: SoftwareConfig = SoftwareConfig()

    def merge(self, other: "typing.Self") -> "typing.Self":
        """Merge the addon manifest with the provided manifest."""
        if self.config and other.config:
            if type(self.config) is not type(other.config):
                raise ValueError("Config types do not match")
            config = type(self.config).model_validate(
                utils.merge_dict(
                    self.config.model_dump(by_alias=True),
                    other.config.model_dump(by_alias=True),
                )
            )
        elif other.config:
            config = other.config
        elif self.config:
            config = self.config
        else:
            config = None
        software = self.software.merge(other.software)
        return type(self)(config=config, software=software)


class FeatureManifest(_AddonManifest[FeatureConfig]):
    pass


class StorageInstanceManifest(_AddonManifest[StorageBackendConfig]):
    pass


class StorageBackendManifests(pydantic.RootModel[dict[str, StorageInstanceManifest]]):
    """Storage backend manifests.

    Key: Instance name
    Value: Storage backend manifest
    """


class StorageManifest(pydantic.RootModel[dict[str, StorageBackendManifests]]):
    """Storage manifest containing all storage backends.

    Key: Storage type
    Value: Storage backend manifests
    """


class FeatureGroupManifest(pydantic.RootModel[dict[str, FeatureManifest]]):
    def merge(self, other: "FeatureGroupManifest") -> "FeatureGroupManifest":
        """Merge the feature group manifest with the provided manifest."""
        features = {}
        for feature, feature_manifest in self.root.items():
            if other_manifest := other.root.get(feature):
                features[feature] = feature_manifest.merge(other_manifest)
            else:
                features[feature] = feature_manifest

        return type(self)(root=features)

    def validate_againt_default(self, default_manifest: "FeatureGroupManifest") -> None:
        """Validate the feature group manifest against the default manifest."""
        for feature, feature_manifest in self.root.items():
            if other_manifest := default_manifest.root.get(feature):
                feature_manifest.software.validate_against_default(
                    other_manifest.software
                )


class Manifest(ManifestModel):
    core: CoreManifest = pydantic.Field(default_factory=CoreManifest)
    features: dict[str, FeatureManifest | FeatureGroupManifest] = {}
    storage: StorageManifest = StorageManifest(root={})

    def get_features(self) -> typing.Generator[tuple[str, FeatureManifest], None, None]:
        """Return all the features."""
        for name, feature in self.features.items():
            if isinstance(feature, FeatureGroupManifest):
                yield from feature.root.items()
            else:
                yield name, feature

    def find_charm(self, charm_name: str) -> CharmManifest | None:
        """Look up a charm in core software, then feature manifests.

        :param charm_name: Name of the charm to find.
        :return: CharmManifest if found, None otherwise.
        """
        charm_manifest = self.core.software.charms.get(charm_name)
        if charm_manifest:
            return charm_manifest
        for _, feature in self.get_features():
            charm_manifest = feature.software.charms.get(charm_name)
            if charm_manifest:
                return charm_manifest
        return None

    def get_feature(self, name: str) -> FeatureManifest | None:
        """Return the feature."""
        for f_o_g_name, feature_or_group_manifest in self.features.items():
            if f_o_g_name == name and isinstance(
                feature_or_group_manifest, FeatureManifest
            ):
                return feature_or_group_manifest
            if isinstance(feature_or_group_manifest, FeatureGroupManifest):
                for (
                    feature_name,
                    feature_manifest,
                ) in feature_or_group_manifest.root.items():
                    if feature_name == name or f"{f_o_g_name}.{feature_name}" == name:
                        return feature_manifest
        return None

    @classmethod
    def from_file(cls, file: Path) -> "Manifest":
        """Load manifest from file."""
        with file.open() as f:
            return cls.model_validate(yaml.safe_load(f))

    def merge(self, other: "Manifest") -> "Manifest":
        """Merge the manifest with the provided manifest."""
        core = self.core.merge(other.core)
        # Storage has no defaults, and will be fully replaced
        storage = other.storage
        features: dict[str, FeatureManifest | FeatureGroupManifest] = {}
        for feature, feature_or_group_manifest in self.features.items():
            if other_manifest := other.features.get(feature):
                if isinstance(feature_or_group_manifest, FeatureGroupManifest):
                    if not isinstance(other_manifest, FeatureGroupManifest):
                        raise ValueError("Feature group and feature do not match")
                    features[feature] = feature_or_group_manifest.merge(other_manifest)
                elif isinstance(feature_or_group_manifest, FeatureManifest):
                    if not isinstance(other_manifest, FeatureManifest):
                        raise ValueError("Feature and feature group do not match")
                    features[feature] = feature_or_group_manifest.merge(other_manifest)
            else:
                features[feature] = feature_or_group_manifest

        return type(self)(core=core, features=features, storage=storage)

    def validate_against_default(self, default_manifest: "Manifest") -> None:
        """Validate the manifest against the default manifest."""
        self.core.software.validate_against_default(default_manifest.core.software)
        for feature, feature_or_group_manifest in self.features.items():
            if other_manifest := default_manifest.features.get(feature):
                if isinstance(feature_or_group_manifest, FeatureGroupManifest):
                    if not isinstance(other_manifest, FeatureGroupManifest):
                        raise ValueError("Feature group and feature do not match")
                    feature_or_group_manifest.validate_againt_default(other_manifest)
                elif isinstance(feature_or_group_manifest, FeatureManifest):
                    if not isinstance(other_manifest, FeatureManifest):
                        raise ValueError("Feature and feature group do not match")
                    feature_or_group_manifest.software.validate_against_default(
                        other_manifest.software
                    )


NEUTRON_OVN_BGP_OPTION = "enable-ovn-bgp"


def enable_neutron_bgp(manifest: Manifest) -> None:
    """Keep the server plugin enabled whenever BGP intent is applied."""
    charm = manifest.core.software.charms.setdefault("neutron-k8s", CharmManifest())
    charm.config = {**(charm.config or {}), NEUTRON_OVN_BGP_OPTION: True}


def load_stored_tfvars(client: Client, config_keys: list[str]) -> dict:
    """Load and merge stored tfvars from multiple config keys.

    The first key in *config_keys* is treated as the canonical source.
    Extra sources only contribute new sub-keys (e.g. a feature config
    may have service entries not yet in the canonical config).
    """
    stored_tfvars: dict = {}
    for key in config_keys:
        try:
            config = read_config(client, key)
        except ConfigItemNotFoundException:
            continue
        for k, v in config.items():
            if k == "_computed_keys":
                continue
            if k not in stored_tfvars:
                stored_tfvars[k] = v
            elif isinstance(v, dict) and isinstance(stored_tfvars[k], dict):
                for sub_k, sub_v in v.items():
                    if sub_k not in stored_tfvars[k]:
                        stored_tfvars[k][sub_k] = sub_v
    return stored_tfvars


def check_storage_modifications_in_manifest(
    client: Client,
    manifest: Manifest,
    tfvar_map: VarMap,
    tfvar_config_key: str,
    extra_tfvar_config_keys: list[str] | None = None,
) -> list[str]:
    """Check for immutable storage size modifications in manifest.

    Due to Juju limitations, PVC sizes cannot be resized after deployment.
    This function checks all charms' ``storage`` and ``storage-map`` fields
    in the manifest against previously stored tfvar values.

    Stored values are read from *tfvar_config_key* and any additional config
    keys provided by the caller (e.g. a feature's own tfvar config key).

    Only keys present in **both** the manifest and the stored config are
    compared, so adding storage for a newly enabled service is allowed.

    Note: this check can only protect against modifications to values that
    were previously persisted. If a charm's storage was never stored (e.g.
    an old deployment predating storage tracking for that charm), changes
    to that charm's storage in the manifest will not be caught here.

    Returns a list of modified tfvar names (empty means no modifications).
    """
    config_keys = [tfvar_config_key]
    if extra_tfvar_config_keys:
        config_keys.extend(extra_tfvar_config_keys)

    stored_tfvars = load_stored_tfvars(client, config_keys)
    if not stored_tfvars:
        return []

    modified = []
    charms_map = tfvar_map.get("charms", {})

    for charm_name, attr_map in charms_map.items():
        charm_manifest = manifest.find_charm(charm_name)
        if not charm_manifest or not charm_manifest.model_extra:
            continue

        for attr_name in ("storage", "storage-map"):
            tfvar_name = attr_map.get(attr_name)
            if not tfvar_name:
                continue

            manifest_value = charm_manifest.model_extra.get(attr_name)
            if not manifest_value or not isinstance(manifest_value, dict):
                continue

            stored_value = stored_tfvars.get(tfvar_name)
            if not stored_value or not isinstance(stored_value, dict):
                continue

            for key, val in manifest_value.items():
                if key in stored_value and stored_value[key] != val:
                    modified.append(tfvar_name)
                    break

    return modified


class AddManifestStep(BaseStep):
    """Add Manifest file to cluster database.

    This step writes the manifest file to cluster database if:
    - The user provides a manifest file.
    - The user clears the manifest.
    - The risk level is not stable.
    Any other reason will be skipped.
    """

    manifest_content: dict[str, dict] | None

    def __init__(
        self,
        deployment: "Deployment",
        manifest_file: Path | None = None,
        clear: bool = False,
    ):
        super().__init__("Write Manifest to database", "Writing Manifest to database")
        self.deployment = deployment
        self.client = deployment.get_client()
        self.manifest_file = manifest_file
        self.clear = clear
        self.manifest_content = None
        self.snap = Snap()

    def is_skip(self, context: StepContext) -> Result:
        """Skip if the user provided manifest and the latest from db are same."""
        risk = infer_risk(self.snap)
        version = infer_version(self.snap)
        try:
            embedded_manifest = yaml.safe_load(
                embedded_manifest_path(self.snap, version, risk).read_bytes()
            )
            if self.manifest_file:
                with self.manifest_file.open("r") as file:
                    self.manifest_content = yaml.safe_load(file)
            elif self.clear:
                self.manifest_content = EMPTY_MANIFEST
        except (yaml.YAMLError, IOError) as e:
            LOG.debug("Failed to load manifest", exc_info=True)
            return Result(ResultType.FAILED, str(e))

        latest_manifest = None
        try:
            latest_manifest = self.client.cluster.get_latest_manifest()
        except ManifestItemNotFoundException:
            if self.manifest_content is None:
                self.manifest_content = embedded_manifest
        except ClusterServiceUnavailableException as e:
            LOG.debug("Failed to fetch latest manifest from clusterd", exc_info=True)
            return Result(ResultType.FAILED, str(e))

        # Check unchanged manifests for drift without initializing cluster state.
        try:
            latest_content = (
                yaml.safe_load(latest_manifest["data"]) if latest_manifest else None
            )
            content = (
                self.manifest_content
                if self.manifest_content is not None
                else latest_content
            )
            self.deployment.validate_manifest_for_infra(content or {})
        except (
            CharmChannelError,
            RemoteException,
            RequestException,
            ValueError,
            yaml.YAMLError,
        ) as e:
            LOG.debug("Failed to validate manifest infrastructure", exc_info=True)
            return Result(ResultType.FAILED, str(e))

        if self.manifest_content is None:
            return Result(ResultType.SKIPPED)

        if latest_manifest and latest_content == self.manifest_content:
            return Result(ResultType.SKIPPED)

        return Result(ResultType.COMPLETED)

    def run(self, context: StepContext) -> Result:
        """Write manifest to cluster db."""
        try:
            self.deployment.validate_manifest_for_infra(self.manifest_content or {})
            id = self.client.cluster.add_manifest(
                data=yaml.safe_dump(self.manifest_content)
            )
            self.deployment._manifest = None
            return Result(ResultType.COMPLETED, id)
        except (
            CharmChannelError,
            RemoteException,
            RequestException,
            ValueError,
            yaml.YAMLError,
        ) as e:
            LOG.debug("Failed to add manifest to cluster db", exc_info=True)
            return Result(ResultType.FAILED, str(e))
