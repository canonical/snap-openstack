# SPDX-FileCopyrightText: 2026 - Canonical Ltd
# SPDX-License-Identifier: Apache-2.0

"""Dell PowerFlex backend implementation using base step classes."""

import logging
from typing import Annotated, Literal

from pydantic import Field, IPvAnyAddress, field_validator, model_validator

from sunbeam.core.manifest import StorageBackendConfig
from sunbeam.storage.base import StorageBackendBase
from sunbeam.storage.models import PEMCertificates, SecretDictField

LOG = logging.getLogger(__name__)


class PowerFlexConfig(StorageBackendConfig):
    """Configuration model for Dell PowerFlex backend.

    This model includes the essential configuration options for deploying
    a Dell PowerFlex backend. Additional configuration can be managed dynamically
    through the charm configuration system.
    """

    # Mandatory connection parameters
    san_ip: Annotated[
        IPvAnyAddress,
        Field(description="IP address of the PowerFlex Gateway server"),
    ]
    san_login: Annotated[
        str,
        Field(
            description="Username for PowerFlex Gateway with administrative privileges"
        ),
        SecretDictField(field="san-login"),
    ]
    san_password: Annotated[
        str,
        Field(description="Password for PowerFlex Gateway authentication"),
        SecretDictField(field="san-password"),
    ]
    powerflex_storage_pools: Annotated[
        str,
        Field(
            description="Comma-separated list of storage pools in format "
            "protection_domain_name:storage_pool_name"
        ),
    ]

    # Protocol selection
    protocol: Annotated[
        Literal["scaleio", "nvme-tcp"],
        Field(
            description="Dell PowerFlex protocol selector: scaleio (PowerFlexDriver) "
            "or nvme-tcp (PowerFlexNVMeDriver)"
        ),
    ] = "scaleio"

    # PowerFlex Gateway configuration
    powerflex_rest_server_port: Annotated[
        int | None,
        Field(description="Secured port to use when connecting to PowerFlex Manager"),
    ] = None

    # Storage management
    powerflex_max_over_subscription_ratio: Annotated[
        float | None,
        Field(description="Maximum oversubscription ratio allowed"),
    ] = None

    # Volume management
    powerflex_round_volume_capacity: Annotated[
        bool | None,
        Field(
            description="Round volume sizes up to 8GB boundaries. "
            "PowerFlex OS requires volumes to be sized in multiples of 8GB"
        ),
    ] = None

    # Advanced configuration
    powerflex_allow_non_padded_volumes: Annotated[
        bool | None,
        Field(
            description="Allow volumes to be created in Storage Pools when zero "
            "padding is disabled. Should not be enabled if multiple tenants use "
            "volumes from a shared Storage Pool"
        ),
    ] = None
    powerflex_allow_migration_during_rebuild: Annotated[
        bool | None,
        Field(description="Allow volume migration during rebuild operation"),
    ] = None

    # REST API timeouts
    rest_api_connect_timeout: Annotated[
        int | None,
        Field(description="Connection timeout value (in seconds) for REST calls"),
    ] = None
    rest_api_read_timeout: Annotated[
        int | None,
        Field(description="Read timeout value (in seconds) for REST calls"),
    ] = None

    # Image cache configuration
    powerflex_max_image_cache_vtree_size: Annotated[
        int | None,
        Field(
            description="Maximum size of the vTree associated with an entry in the "
            "image volume cache"
        ),
    ] = None

    # Performance options
    use_multipath_for_image_xfer: Annotated[
        bool | None,
        Field(description="Enable multipathing for image transfer operations"),
    ] = None

    # Replication configuration
    replication_device: Annotated[
        str | None,
        Field(
            description="Specific replication configuration settings. Must define "
            "backend_id, san_ip, san_login, and san_password. Optional settings are "
            "powerflex_rest_server_port, driver_ssl_cert_verify, and "
            "driver_ssl_cert_path"
        ),
        SecretDictField(field="replication-details"),
    ] = None

    # SSL and security
    driver_ssl_cert: Annotated[
        PEMCertificates | None,
        Field(description="PEM-encoded SSL certificate to use for HTTPS connections"),
    ] = None

    @field_validator("powerflex_storage_pools")
    @classmethod
    def validate_powerflex_storage_pools(cls, value: str) -> str:
        """Validate PowerFlex storage pool mappings."""
        mappings = value.split(",")
        if not mappings or any(
            len(mapping.split(":")) != 2
            or not all(part.strip() for part in mapping.split(":"))
            for mapping in mappings
        ):
            raise ValueError(
                "must be a comma-separated list of "
                "protection_domain_name:storage_pool_name mappings"
            )
        return value

    @field_validator("replication_device")
    @classmethod
    def validate_replication_device(cls, value: str | None) -> str | None:
        """Validate PowerFlex replication settings."""
        if value is None:
            return value
        try:
            items = [item.strip().split(":", maxsplit=1) for item in value.split(",")]
            settings = dict(items)
        except ValueError:
            raise ValueError(
                "must contain comma-separated key:value settings"
            ) from None
        required = {"backend_id", "san_ip", "san_login", "san_password"}
        optional = {
            "powerflex_rest_server_port",
            "driver_ssl_cert_verify",
            "driver_ssl_cert_path",
        }
        if (
            not required <= set(settings) <= required | optional
            or len(items) != len(settings)
            or any(not setting.strip() for setting in settings.values())
        ):
            raise ValueError(
                "must define backend_id, san_ip, san_login, and san_password, "
                "with only supported optional settings"
            )
        if settings["backend_id"].strip() == "default":
            raise ValueError("backend_id must not be default")
        return value

    @model_validator(mode="after")
    def validate_replication_protocol(self) -> "PowerFlexConfig":
        """Reject replication settings for protocols that do not support them."""
        if self.protocol == "nvme-tcp" and self.replication_device is not None:
            raise ValueError("replication-device is not supported with nvme-tcp")
        return self


class PowerFlexBackend(StorageBackendBase):
    """Dell PowerFlex backend implementation.

    NOTE: The cinder-volume-dellpowerflex charm must implement
    secret_validator("replication-device") to unwrap the replication-device
    secret, matching how it handles san-login and san-password. Without this
    override, the charm receives an ops.Secret object into a plain string
    field and configuration validation fails.
    """

    backend_type = "dellpowerflex"
    display_name = "Dell PowerFlex"
    generally_available = False

    @property
    def charm_name(self) -> str:
        """Return the charm name for this backend."""
        return "cinder-volume-dellpowerflex"

    @property
    def charm_channel(self) -> str:
        """Return the charm channel for this backend."""
        return "2026.2/edge"

    @property
    def charm_revision(self) -> str | None:
        """Return the charm revision for this backend."""
        return None

    @property
    def charm_base(self) -> str:
        """Return the charm base for this backend."""
        return "ubuntu@26.04"

    @property
    def supports_ha(self) -> bool:
        """Return whether this backend supports HA deployments."""
        return True

    def config_type(self) -> type[StorageBackendConfig]:
        """Return the configuration class for Dell PowerFlex backend."""
        return PowerFlexConfig
