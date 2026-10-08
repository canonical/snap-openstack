# SPDX-FileCopyrightText: 2025 - Canonical Ltd
# SPDX-License-Identifier: Apache-2.0

"""Tests for Pure Storage FlashArray backend."""

from unittest.mock import patch

import pytest

from sunbeam.storage.steps import prompt_backend_config
from tests.unit.sunbeam.storage.backends.test_common import BaseBackendTests


class TestPureStorageBackend(BaseBackendTests):
    """Tests for Pure Storage FlashArray backend.

    Inherits all generic tests from BaseBackendTests and adds
    backend-specific tests.
    """

    @pytest.fixture
    def backend(self, purestorage_backend):
        """Provide Pure Storage backend instance."""
        return purestorage_backend

    # Backend-specific tests

    def test_backend_type_is_purestorage(self, backend):
        """Test that backend type is 'purestorage'."""
        assert backend.backend_type == "purestorage"

    def test_display_name_mentions_pure(self, backend):
        """Test that display name mentions Pure Storage."""
        assert "pure" in backend.display_name.lower()

    def test_charm_name_is_purestorage_charm(self, backend):
        """Test that charm name is cinder-volume-purestorage."""
        assert backend.charm_name == "cinder-volume-purestorage"

    def test_purestorage_config_has_required_fields(self, backend):
        """Test that Pure Storage config has all required fields."""
        config_class = backend.config_type()
        fields = config_class.model_fields

        # Verify Pure Storage-specific required fields
        required_fields = [
            "san_ip",
            "pure_api_token",
        ]
        for field in required_fields:
            assert field in fields, f"Required field {field} not found in config"

    def test_purestorage_protocol_is_optional_literal(self, backend):
        """Test that protocol field accepts iscsi, fc, or nvme."""
        config_class = backend.config_type()
        protocol_field = config_class.model_fields.get("protocol")
        assert protocol_field is not None

        # Test config without protocol (optional)
        config_no_protocol = config_class.model_validate(
            {
                "san-ip": "192.168.1.1",
                "pure-api-token": "secret-token",
            }
        )
        assert config_no_protocol.protocol is None

        # Test valid config with iscsi
        valid_config_iscsi = config_class.model_validate(
            {
                "san-ip": "192.168.1.1",
                "pure-api-token": "secret-token",
                "protocol": "iscsi",
            }
        )
        assert valid_config_iscsi.protocol == "iscsi"

        # Test valid config with fc
        valid_config_fc = config_class.model_validate(
            {
                "san-ip": "192.168.1.1",
                "pure-api-token": "secret-token",
                "protocol": "fc",
            }
        )
        assert valid_config_fc.protocol == "fc"

        # Test valid config with nvme
        valid_config_nvme = config_class.model_validate(
            {
                "san-ip": "192.168.1.1",
                "pure-api-token": "secret-token",
                "protocol": "nvme",
            }
        )
        assert valid_config_nvme.protocol == "nvme"

    def test_purestorage_api_token_is_secret(self, backend):
        """Test that API token is properly marked as secret."""
        from sunbeam.storage.models import SecretDictField

        config_class = backend.config_type()

        # Check pure_api_token is marked as secret
        token_field = config_class.model_fields.get("pure_api_token")
        assert token_field is not None
        has_secret_marker = any(
            isinstance(m, SecretDictField) for m in token_field.metadata
        )
        assert has_secret_marker, "pure_api_token should be marked as secret"

    def test_purestorage_config_optional_fields_work(self, backend):
        """Test that optional fields can be omitted."""
        config_class = backend.config_type()

        # Create config with only required fields
        config = config_class.model_validate(
            {
                "san-ip": "192.168.1.1",
                "pure-api-token": "secret-token",
            }
        )

        # Verify optional fields default to None
        assert config.protocol is None
        assert config.pure_iscsi_cidr is None
        assert config.pure_nvme_cidr is None
        assert config.pure_host_personality is None
        assert config.pure_eradicate_on_delete is None

    def test_purestorage_personality_enum(self, backend):
        """Test that host personality accepts valid enum values."""
        config_class = backend.config_type()

        # Test with valid personality
        config = config_class.model_validate(
            {
                "san-ip": "192.168.1.1",
                "pure-api-token": "secret-token",
                "pure-host-personality": "esxi",
            }
        )
        assert config.pure_host_personality == "esxi"

    def test_purestorage_replication_fields_exist(self, backend):
        """Test that replication-related fields exist."""
        config_class = backend.config_type()
        fields = config_class.model_fields

        replication_fields = [
            "pure_replica_interval_default",
            "pure_replica_retention_short_term_default",
            "pure_replication_pg_name",
            "pure_replication_pod_name",
            "pure_trisync_enabled",
            "replication_target_name",
            "replication_target_address",
            "replication_target_api_token",
            "replication_type",
            "replication_sync_uniform",
            "replication_driver_ssl_cert",
        ]
        for field in replication_fields:
            assert field in fields, f"Replication field {field} not found"

    def test_purestorage_iscsi_fields_exist(self, backend):
        """Test that iSCSI-related fields exist."""
        config_class = backend.config_type()
        fields = config_class.model_fields

        iscsi_fields = [
            "pure_iscsi_cidr",
            "pure_iscsi_cidr_list",
        ]
        for field in iscsi_fields:
            assert field in fields, f"iSCSI field {field} not found"

    def test_purestorage_nvme_fields_exist(self, backend):
        """Test that NVMe-related fields exist."""
        config_class = backend.config_type()
        fields = config_class.model_fields

        nvme_fields = [
            "pure_nvme_cidr",
            "pure_nvme_cidr_list",
            "pure_nvme_transport",
        ]
        for field in nvme_fields:
            assert field in fields, f"NVMe field {field} not found"


class TestPureStorageConfigValidation:
    """Test Pure Storage config validation behavior."""

    @pytest.mark.parametrize(
        "preseed",
        [{}, {"backend_availability_zone": "updated-az"}],
        ids=["saved-defaults", "partial-override"],
    )
    def test_accept_defaults_preserves_saved_optional_config(
        self, purestorage_backend, mock_deployment, mock_manifest, preseed
    ):
        """Retries retain saved settings in persistence and deployment inputs."""
        backend_name = "owned-array"
        saved = {
            "san_ip": "192.0.2.10",
            "pure_api_token": "test-token",
            "protocol": "iscsi",
            "backend_availability_zone": "owned-az",
            "pure_iscsi_cidr": "192.0.2.0/24",
            "pure_eradicate_on_delete": False,
        }
        expected = {**saved, **preseed}
        client = mock_deployment.get_client()
        with (
            patch("sunbeam.storage.steps.load_answers", return_value=saved.copy()),
            patch("sunbeam.storage.steps.write_answers") as write_answers,
            patch(
                "sunbeam.core.questions.Prompt.ask",
                side_effect=AssertionError("Accepting defaults must not prompt"),
            ),
        ):
            answers = prompt_backend_config(
                client,
                purestorage_backend,
                mock_manifest,
                backend_name,
                preseed,
                accept_defaults=True,
            )

        assert answers == expected
        write_answers.assert_called_once_with(
            client, purestorage_backend.config_key(backend_name), expected
        )
        config = purestorage_backend.config_type().model_validate(answers, by_name=True)
        tfvars = purestorage_backend.build_terraform_vars(
            mock_deployment, mock_manifest, backend_name, config
        )
        charm_config = tfvars["charm_config"]
        for field in (
            "protocol",
            "backend_availability_zone",
            "pure_iscsi_cidr",
            "pure_eradicate_on_delete",
        ):
            assert charm_config[field.replace("_", "-")] == expected[field]

    def test_invalid_config_log_omits_tokens(
        self, purestorage_backend, mock_deployment, mock_manifest, caplog
    ):
        """A rejected config is logged as the formatted message, never raw input."""
        from sunbeam.storage.models import BackendValidationException

        # Short and last, so it survives the truncation pydantic applies to
        # input_value and a leak shows up whole.
        target_token = "LEAK-TGT"
        saved = {
            "san_ip": "192.0.2.10",
            "pure_api_token": "LEAK-PRI",
            "replication_target_address": "192.0.2.1",
            "replication_target_api_token": target_token,
        }
        with (
            patch("sunbeam.storage.steps.load_answers", return_value=saved.copy()),
            patch("sunbeam.storage.steps.write_answers") as write_answers,
            caplog.at_level("DEBUG", logger="sunbeam.storage.steps"),
            pytest.raises(BackendValidationException, match="must be set together"),
        ):
            prompt_backend_config(
                mock_deployment.get_client(),
                purestorage_backend,
                mock_manifest,
                "owned-array",
                {},
                accept_defaults=True,
            )

        assert "must be set together" in caplog.text
        assert "input_value" not in caplog.text
        for token in (target_token, saved["pure_api_token"]):
            assert token not in caplog.text
        write_answers.assert_not_called()

    BASE = {"san-ip": "192.168.1.1", "pure-api-token": "secret-token"}
    TARGET = {
        "replication-target-name": "joule",
        "replication-target-address": "10.240.1.53",
        "replication-target-api-token": "target-token",
    }

    @pytest.mark.parametrize("with_target", [False, True], ids=["no-target", "target"])
    def test_trisync_enabled_rejected(self, purestorage_backend, with_target):
        """TriSync needs two replication targets, which are not supported."""
        from pydantic import ValidationError

        config = {**self.BASE, "pure-trisync-enabled": True}
        if with_target:
            config.update(self.TARGET)
        with pytest.raises(ValidationError, match="two replication targets"):
            purestorage_backend.config_type().model_validate(config)

    def test_trisync_enabled_rejected_at_prompt(self, purestorage_backend):
        """Answering yes to the TriSync prompt is rejected immediately."""
        from sunbeam.storage.steps import basemodel_validator

        validate = basemodel_validator(purestorage_backend.config_type())
        with pytest.raises(ValueError, match="two replication targets"):
            validate("pure_trisync_enabled")(True)

    def test_trisync_disabled_accepted_with_target(self, purestorage_backend):
        """An explicit false is still accepted alongside a target."""
        cfg = purestorage_backend.config_type().model_validate(
            {**self.BASE, **self.TARGET, "pure-trisync-enabled": False}
        )
        assert cfg.pure_trisync_enabled is False

    def test_validation_error_hides_input(self, purestorage_backend):
        """Validation errors must not echo the config, which holds API tokens."""
        from pydantic import ValidationError

        target = {k: v for k, v in self.TARGET.items() if "address" not in k}
        with pytest.raises(ValidationError, match="must be set together") as exc:
            purestorage_backend.config_type().model_validate({**self.BASE, **target})
        assert "input_value" not in str(exc.value)

    def test_replication_fields_accepted_in_prompt_order(self, purestorage_backend):
        """Per-field prompt validation accepts each target field in turn.

        The CLI validates every answer against one shared, partially populated
        model, asking required fields (san_ip, pure_api_token) first.
        """
        from sunbeam.storage.steps import basemodel_validator

        validate = basemodel_validator(purestorage_backend.config_type())
        validate("san_ip")("192.0.2.10")
        validate("pure_api_token")("secret-token")
        validate("replication_target_name")("joule")
        validate("replication_target_address")("10.240.1.53")
        validate("replication_target_api_token")("target-token")

    def test_replication_target_full(self, purestorage_backend):
        cfg = purestorage_backend.config_type().model_validate(
            {**self.BASE, **self.TARGET, "replication-type": "sync"}
        )
        assert cfg.replication_target_name == "joule"
        assert cfg.replication_type == "sync"

    @pytest.mark.parametrize("missing", list(TARGET))
    def test_replication_target_partial_rejected(self, purestorage_backend, missing):
        from pydantic import ValidationError

        partial = {k: v for k, v in self.TARGET.items() if k != missing}
        with pytest.raises(ValidationError, match="must be set together"):
            purestorage_backend.config_type().model_validate({**self.BASE, **partial})

    @pytest.mark.parametrize(
        "option",
        [
            {"replication-type": "sync"},
            {"replication-sync-uniform": False},
            {"replication-driver-ssl-cert": "ca"},
        ],
        ids=["type", "sync-uniform", "ssl-cert"],
    )
    def test_replication_options_require_target(
        self, purestorage_backend, option, pem_certificates
    ):
        """Options that only act through the replication device need a target."""
        from pydantic import ValidationError

        if "replication-driver-ssl-cert" in option:
            option = {"replication-driver-ssl-cert": pem_certificates[1]}
        with pytest.raises(ValidationError, match="require a replication target"):
            purestorage_backend.config_type().model_validate({**self.BASE, **option})

    @pytest.mark.parametrize("replication_type", ["async", None])
    def test_sync_uniform_requires_sync(self, purestorage_backend, replication_type):
        """Uniform access is a sync-only setting; async (the default) rejects it."""
        from pydantic import ValidationError

        config = {**self.BASE, **self.TARGET, "replication-sync-uniform": True}
        if replication_type:
            config["replication-type"] = replication_type
        with pytest.raises(
            ValidationError, match="only applies to replication-type sync"
        ):
            purestorage_backend.config_type().model_validate(config)

    def test_sync_uniform_accepted_with_sync(self, purestorage_backend):
        """The supported combination still validates."""
        cfg = purestorage_backend.config_type().model_validate(
            {
                **self.BASE,
                **self.TARGET,
                "replication-type": "sync",
                "replication-sync-uniform": True,
            }
        )
        assert cfg.replication_sync_uniform is True

    def test_replication_options_skipped_at_prompt(self, purestorage_backend):
        """Per-field prompts accept dependent options before the target is known."""
        from sunbeam.storage.steps import basemodel_validator

        validate = basemodel_validator(purestorage_backend.config_type())
        validate("san_ip")("192.0.2.10")
        validate("replication_type")("async")
        validate("replication_sync_uniform")(True)

    def test_replication_type_rejects_invalid(self, purestorage_backend):
        from pydantic import ValidationError

        with pytest.raises(ValidationError):
            purestorage_backend.config_type().model_validate(
                {**self.BASE, **self.TARGET, "replication-type": "both"}
            )

    def test_replication_token_secret_key_is_distinct(self, purestorage_backend):
        from sunbeam.storage.models import SecretDictField

        fields = purestorage_backend.config_type().model_fields
        keys = {
            m.field
            for f in ("pure_api_token", "replication_target_api_token")
            for m in fields[f].metadata
            if isinstance(m, SecretDictField)
        }
        assert keys == {"token", "replication-target-api-token"}

    def test_protocol_accepts_only_valid_values(self, purestorage_backend):
        """Test that protocol field rejects invalid values."""
        from pydantic import ValidationError

        config_class = purestorage_backend.config_type()

        # Should reject invalid protocol
        with pytest.raises(ValidationError) as exc_info:
            config_class.model_validate(
                {
                    "san-ip": "192.168.1.1",
                    "pure-api-token": "secret-token",
                    "protocol": "INVALID",
                }
            )

        assert "protocol" in str(exc_info.value).lower()

    def test_nvme_transport_accepts_only_tcp(self, purestorage_backend):
        """Test that NVMe transport only accepts tcp."""
        from pydantic import ValidationError

        config_class = purestorage_backend.config_type()

        # Valid transport
        config = config_class.model_validate(
            {
                "san-ip": "192.168.1.1",
                "pure-api-token": "secret-token",
                "pure-nvme-transport": "tcp",
            }
        )
        assert config.pure_nvme_transport == "tcp"

        # Should reject invalid transport
        with pytest.raises(ValidationError) as exc_info:
            config_class.model_validate(
                {
                    "san-ip": "192.168.1.1",
                    "pure-api-token": "secret-token",
                    "pure-nvme-transport": "roce",  # Not supported yet
                }
            )

        assert (
            "pure_nvme_transport" in str(exc_info.value).lower()
            or "nvme" in str(exc_info.value).lower()
        )

    def test_boolean_fields_accept_boolean_values(self, purestorage_backend):
        """Test that boolean fields accept boolean values."""
        config_class = purestorage_backend.config_type()

        config = config_class.model_validate(
            {
                "san-ip": "192.168.1.1",
                "pure-api-token": "secret-token",
                "pure-automatic-max-oversubscription-ratio": True,
                "pure-eradicate-on-delete": False,
                "pure-trisync-enabled": False,
            }
        )
        assert config.pure_automatic_max_oversubscription_ratio is True
        assert config.pure_eradicate_on_delete is False
        assert config.pure_trisync_enabled is False

    def test_integer_fields_accept_integer_values(self, purestorage_backend):
        """Test that integer fields accept integer values."""
        config_class = purestorage_backend.config_type()

        config = config_class.model_validate(
            {
                "san-ip": "192.168.1.1",
                "pure-api-token": "secret-token",
                "pure-replica-interval-default": 3600,
                "pure-replica-retention-short-term-default": 86400,
                "pure-replica-retention-long-term-per-day-default": 3,
                "pure-replica-retention-long-term-default": 7,
            }
        )
        assert config.pure_replica_interval_default == 3600
        assert config.pure_replica_retention_short_term_default == 86400
        assert config.pure_replica_retention_long_term_per_day_default == 3
        assert config.pure_replica_retention_long_term_default == 7
