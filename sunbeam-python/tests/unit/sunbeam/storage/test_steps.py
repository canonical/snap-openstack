# SPDX-FileCopyrightText: 2025 - Canonical Ltd
# SPDX-License-Identifier: Apache-2.0

from copy import deepcopy
from types import SimpleNamespace
from typing import Annotated
from unittest.mock import Mock, patch

import pydantic
import pytest
from requests.exceptions import Timeout

from sunbeam.clusterd.service import (
    ClusterServiceUnavailableException,
    ConfigItemNotFoundException,
)
from sunbeam.core.common import ResultType
from sunbeam.core.juju import JujuException
from sunbeam.core.openstack import OPENSTACK_MODEL
from sunbeam.core.questions import PasswordPromptQuestion, PromptQuestion
from sunbeam.core.steps import DeployMachineApplicationStep
from sunbeam.core.terraform import TerraformStateLockedException
from sunbeam.steps.cinder_volume import CINDER_VOLUME_APP_TIMEOUT
from sunbeam.storage.models import BackendValidationException, SecretDictField
from sunbeam.storage.steps import (
    BaseStorageBackendDeployStep,
    DeploySpecificCinderVolumeStep,
    DestroySpecificCinderVolumeStep,
    ReapplyStorageBackendsStep,
    RemoveCinderVolumeSaasStep,
    basemodel_validator,
    generate_questions_from_config,
    prompt_backend_config,
)


class SampleConfig(pydantic.BaseModel):
    required_field: Annotated[
        int,
        pydantic.Field(ge=1, description="A positive integer"),
    ]
    secret_field: Annotated[
        str,
        pydantic.Field(description="A secret value"),
        SecretDictField(field="secret"),
    ]
    optional_field: Annotated[
        int | None,
        pydantic.Field(ge=0, description="Optional value"),
    ] = None

    @pydantic.field_validator("secret_field")
    @classmethod
    def no_digits(cls, value: str) -> str:
        if any(ch.isdigit() for ch in value):
            raise ValueError("must not contain digits")
        return value

    @pydantic.model_validator(mode="after")
    def disallow_thirteen(self):
        if getattr(self, "required_field", None) == 13:
            raise ValueError("thirteen is not allowed")
        return self


@pytest.mark.parametrize(
    "registered, saved, expected, locked",
    [
        ([], [], ResultType.SKIPPED, False),
        (["first", "second"], ["first", "orphan"], ResultType.FAILED, False),
        (["first", "second"], ["first", "second"], ResultType.COMPLETED, False),
        (["first", "second"], ["first", "second"], ResultType.COMPLETED, True),
    ],
)
@patch("sunbeam.storage.steps.read_config")
def test_reapply_shared_storage_plan(
    read_config, step_context, registered, saved, expected, locked
):
    deployment = Mock()
    client = deployment.get_client.return_value
    client.cluster.get_storage_backends.return_value.root = [
        SimpleNamespace(name=name, type="test") for name in registered
    ]
    tfvars = {"backends": {name: {} for name in saved}}
    read_config.return_value = tfvars
    backend = deployment.get_storage_manager.return_value.get_backend.return_value
    helper = deployment.get_tfhelper.return_value
    manifest = Mock()
    step = ReapplyStorageBackendsStep(deployment, Mock(), manifest)
    if locked:
        helper.update_tfvars_and_apply_tf.side_effect = [
            TerraformStateLockedException("state locked"),
            None,
        ]

    with patch.object(ReapplyStorageBackendsStep.run.retry, "sleep") as sleep:
        result = step.run(step_context)
    assert result.result_type == expected
    if expected == ResultType.COMPLETED:
        attempts = 2 if locked else 1
        assert backend.register_terraform_plan.call_count == attempts
        assert helper.init.call_count == attempts
        assert helper.update_tfvars_and_apply_tf.call_count == attempts
        assert sleep.call_count == attempts - 1
        helper.update_tfvars_and_apply_tf.assert_called_with(
            client,
            manifest,
            tfvar_config=backend.tfvar_config_key,
            override_tfvars=tfvars,
            reporter=step_context.reporter,
        )
    else:
        deployment.get_tfhelper.assert_not_called()
        if expected == ResultType.FAILED:
            assert "Missing saved variables for: second" in result.message
            assert "Saved variables without a registration: orphan" in result.message


class TestDestroySpecificCinderVolumeStep:
    """Tests for DestroySpecificCinderVolumeStep principal handling."""

    @pytest.fixture
    def mock_backend_instance(self):
        """Mock storage backend instance."""
        backend = Mock()
        backend.principal_application = "cinder-volume-noha"
        backend.supports_ha = False
        backend.tfvar_config_key = "TerraformVarsStorageBackends"
        return backend

    def test_principal_application_explicit(
        self,
        basic_deployment,
        basic_client,
        basic_tfhelper,
        basic_jhelper,
        basic_manifest,
        test_model,
        mock_backend_instance,
    ):
        """The principal recorded at deploy time is used when given."""
        step = DestroySpecificCinderVolumeStep(
            basic_deployment,
            basic_client,
            basic_tfhelper,
            basic_jhelper,
            basic_manifest,
            "test-backend",
            mock_backend_instance,
            test_model,
            principal_application="cinder-volume",
        )
        assert step.principal_application == "cinder-volume"

    def test_principal_application_defaults_to_backend_property(
        self,
        basic_deployment,
        basic_client,
        basic_tfhelper,
        basic_jhelper,
        basic_manifest,
        test_model,
        mock_backend_instance,
    ):
        """Without an explicit principal, the backend property is used."""
        step = DestroySpecificCinderVolumeStep(
            basic_deployment,
            basic_client,
            basic_tfhelper,
            basic_jhelper,
            basic_manifest,
            "test-backend",
            mock_backend_instance,
            test_model,
        )
        assert step.principal_application == "cinder-volume-noha"

    @pytest.fixture
    def destroy_step(
        self,
        basic_deployment,
        basic_client,
        basic_tfhelper,
        basic_jhelper,
        basic_manifest,
        test_model,
        mock_backend_instance,
    ):
        """Build a destroy step for the recorded non-HA principal."""
        basic_client.cluster.get_storage_backends.return_value.root = []
        return DestroySpecificCinderVolumeStep(
            basic_deployment,
            basic_client,
            basic_tfhelper,
            basic_jhelper,
            basic_manifest,
            "test-backend",
            mock_backend_instance,
            test_model,
            principal_application="cinder-volume-noha",
        )

    def test_other_backend_keeps_principal(self, destroy_step):
        """Do not destroy a principal still serving another backend."""
        destroy_step.client.cluster.get_storage_backends.return_value.root = [
            Mock(principal="cinder-volume-noha")
        ]

        assert destroy_step.is_skip(Mock()).result_type == ResultType.SKIPPED

    def test_regular_cinder_volume_is_protected(self, destroy_step):
        """Do not destroy the regular cinder-volume."""
        destroy_step.principal_application = "cinder-volume"

        assert destroy_step.is_skip(Mock()).result_type == ResultType.SKIPPED


class TestRemoveCinderVolumeSaasStep:
    """Tests for RemoveCinderVolumeSaasStep."""

    @pytest.fixture
    def mock_backend_instance(self):
        backend = Mock()
        backend.principal_application = "cinder-volume-noha"
        return backend

    @pytest.fixture
    def saas_step(self, basic_client, basic_jhelper, test_model, mock_backend_instance):
        """Build a SAAS removal step for the recorded non-HA principal."""
        basic_client.cluster.get_storage_backends.return_value.root = []
        basic_jhelper.get_model_status.return_value.app_endpoints = {
            "cinder-volume-noha": Mock(url=f"admin/{test_model}.cinder-volume-noha"),
            "other-app": Mock(url=f"admin/{test_model}.other-app"),
            "wrong-model": Mock(url="admin/other.cinder-volume-noha"),
        }
        return RemoveCinderVolumeSaasStep(
            basic_client,
            basic_jhelper,
            "test-backend",
            mock_backend_instance,
            test_model,
            principal_application="cinder-volume-noha",
        )

    def test_principal_defaults_to_backend_property(
        self, basic_client, basic_jhelper, test_model, mock_backend_instance
    ):
        step = RemoveCinderVolumeSaasStep(
            basic_client,
            basic_jhelper,
            "test-backend",
            mock_backend_instance,
            test_model,
        )
        assert step.principal_application == "cinder-volume-noha"

    def test_removes_only_intended_saas_and_waits(
        self, saas_step, basic_jhelper, test_model
    ):
        """Remove only the intended SAAS from the openstack model, then wait."""
        context = Mock()
        assert saas_step.is_skip(context).result_type == ResultType.COMPLETED
        result = saas_step.run(context)

        assert result.result_type == ResultType.COMPLETED
        basic_jhelper.remove_saas.assert_called_once_with(
            OPENSTACK_MODEL, "cinder-volume-noha"
        )
        basic_jhelper.wait_app_endpoint_gone.assert_called_once_with(
            ["cinder-volume-noha"],
            OPENSTACK_MODEL,
            timeout=CINDER_VOLUME_APP_TIMEOUT,
        )

    def test_other_backend_keeps_saas(self, saas_step):
        """Do not remove a SAAS still used by another backend."""
        saas_step.client.cluster.get_storage_backends.return_value.root = [
            Mock(principal="cinder-volume-noha")
        ]

        assert saas_step.is_skip(Mock()).result_type == ResultType.SKIPPED

    def test_regular_cinder_volume_is_protected(self, saas_step):
        """Do not remove the regular cinder-volume consumer."""
        saas_step.principal_application = "cinder-volume"

        assert saas_step.is_skip(Mock()).result_type == ResultType.SKIPPED

    def test_remove_saas_failure_fails(self, saas_step, basic_jhelper):
        """A failed SAAS removal fails the step without waiting."""
        basic_jhelper.remove_saas.side_effect = JujuException("remove failed")
        saas_step.is_skip(Mock())

        result = saas_step.run(Mock())

        assert result.result_type == ResultType.FAILED
        assert "remove failed" in result.message
        basic_jhelper.wait_app_endpoint_gone.assert_not_called()

    def test_wait_timeout_fails(self, saas_step, basic_jhelper):
        """A timed-out wait fails the step."""
        basic_jhelper.wait_app_endpoint_gone.side_effect = TimeoutError("timed out")
        saas_step.is_skip(Mock())

        result = saas_step.run(Mock())

        assert result.result_type == ResultType.FAILED


class TestBasemodelValidator:
    def test_valid_and_invalid_values(self):
        field_validator = basemodel_validator(SampleConfig)

        # Valid value should pass without raising
        field_validator("required_field")(10)

        # Root validator error should be surfaced as ValueError
        with pytest.raises(ValueError, match="thirteen is not allowed"):
            field_validator("required_field")(13)

        # Field-level validation should be applied
        with pytest.raises(ValueError, match="must not contain digits"):
            field_validator("secret_field")("password1")

        # Type enforcement should be handled by pydantic
        with pytest.raises(ValueError):
            field_validator("required_field")("not-an-int")

    def test_unknown_field_raises_value_error(self):
        field_validator = basemodel_validator(SampleConfig)
        with pytest.raises(ValueError, match="has no field named"):
            field_validator("missing")


class TestGenerateQuestionsFromConfig:
    def test_required_questions_include_validation(self):
        questions = generate_questions_from_config(SampleConfig)

        assert set(questions.keys()) == {"required_field", "secret_field"}
        assert all(
            isinstance(question, (PromptQuestion, PasswordPromptQuestion))
            for question in questions.values()
        )

        secret_question = questions["secret_field"]
        assert isinstance(secret_question, PasswordPromptQuestion)
        with pytest.raises(ValueError, match="must not contain digits"):
            secret_question.validation_function("password1")  # type: ignore[arg-type]

        required_question = questions["required_field"]
        assert required_question.validation_function is not None
        with pytest.raises(ValueError):
            required_question.validation_function("bad")  # type: ignore[arg-type]

    def test_optional_questions_include_validation(self):
        questions = generate_questions_from_config(SampleConfig, optional=True)

        assert set(questions.keys()) == {"optional_field"}
        optional_question = questions["optional_field"]
        assert optional_question.validation_function is not None
        optional_question.validation_function(5)  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            optional_question.validation_function(-1)  # type: ignore[arg-type]


class TestBaseStorageBackendDeployStep:
    """Tests for the base storage backend deployment step."""

    @pytest.fixture
    def deploy_step(
        self,
        basic_deployment,
        basic_client,
        basic_tfhelper,
        basic_jhelper,
        basic_manifest,
        mock_backend,
        test_model,
    ):
        """Create a base storage backend deployment step."""
        return BaseStorageBackendDeployStep(
            basic_deployment,
            basic_client,
            basic_tfhelper,
            basic_jhelper,
            basic_manifest,
            {
                "required_field": "cli-value",
                "secret_field": "cli-secret",
            },
            "test-backend",
            mock_backend,
            test_model,
        )

    def test_variables_seeded_from_preseed(self, deploy_step):
        """Configuration is carried by the step, not prompted at run time."""
        assert deploy_step.variables == {
            "required_field": "cli-value",
            "secret_field": "cli-secret",
        }

    @patch("sunbeam.storage.steps.read_config")
    def test_reapply_reuses_principal_base_and_keeps_saved_channel(
        self, read_config, deploy_step, step_context
    ):
        read_config.return_value = {
            "cinder-volumes": {"cinder-volume-noha": {"machine_ids": ["1"]}},
            "backends": {"test-backend": {"charm_channel": "2024.1/edge"}},
        }
        deploy_step.jhelper.get_model.return_value = {"model-uuid": "test-uuid"}
        deploy_step.manifest.storage.root = {}
        deploy_step.client.cluster.get_config.return_value = "[]"

        assert deploy_step.run(step_context).result_type == ResultType.COMPLETED

        deploy_step.jhelper.get_deployment_charm_base.assert_called_once_with(
            "test-model", "cinder-volume-noha", machine_ids=["1"]
        )
        apply = deploy_step.tfhelper.update_tfvars_and_apply_tf
        tfvars = apply.call_args.kwargs["override_tfvars"]
        assert tfvars["backends"]["test-backend"]["charm_channel"] == "2024.1/edge"
        assert tfvars["cinder-volumes"]["cinder-volume-noha"]["charm_base"] == (
            "ubuntu@26.04"
        )

    @patch("sunbeam.storage.steps.read_config")
    def test_reapply_names_cinder_volume_when_base_lookup_fails(
        self, read_config, deploy_step, step_context
    ):
        volumes = {
            "cinder-volume-noha": {"machine_ids": ["1"]},
            "cinder-volume": {"machine_ids": ["2"]},
        }
        read_config.return_value = {"cinder-volumes": volumes}
        deploy_step.jhelper.get_model.return_value = {"model-uuid": "test-uuid"}
        deploy_step.jhelper.get_deployment_charm_base.side_effect = [
            "ubuntu@24.04",
            JujuException("Juju did not report the base"),
        ]

        result = deploy_step.run(step_context)

        assert result.result_type == ResultType.FAILED
        assert "Cinder Volume test-model/cinder-volume" in result.message
        assert all("charm_base" not in entry for entry in volumes.values())
        deploy_step.tfhelper.update_tfvars_and_apply_tf.assert_not_called()


class TestPromptBackendConfig:
    """Tests for the prompt_backend_config function."""

    def test_prompt_without_manifest_config(
        self, basic_client, basic_manifest, mock_backend
    ):
        """CLI configuration is used when manifest config is absent."""
        backend_manifest = Mock(config=None)
        basic_manifest.storage.root = {
            mock_backend.backend_type: Mock(root={"test-backend": backend_manifest})
        }

        with (
            patch(
                "sunbeam.storage.steps.load_answers",
                return_value={
                    "required_field": "saved-value",
                    "secret_field": "saved-secret",
                },
            ),
            patch("sunbeam.storage.steps.QuestionBank") as question_bank,
            patch("sunbeam.storage.steps.ConfirmQuestion") as confirm_question,
            patch("sunbeam.storage.steps.write_answers") as mock_write_answers,
        ):
            question_bank.return_value.questions = {}
            confirm_question.return_value.ask.return_value = False

            variables = prompt_backend_config(
                basic_client,
                mock_backend,
                basic_manifest,
                "test-backend",
                {"required_field": "cli-value", "secret_field": "cli-secret"},
            )

        assert question_bank.call_args.kwargs["preseed"] == {
            "required_field": "cli-value",
            "secret_field": "cli-secret",
        }
        assert variables == {
            "required_field": "saved-value",
            "secret_field": "saved-secret",
        }
        mock_write_answers.assert_called_once()

    def test_prompt_cli_config_overrides_manifest_config(
        self, basic_client, basic_manifest, mock_backend
    ):
        """CLI configuration takes precedence over manifest configuration."""
        manifest_config = mock_backend.config_type().model_validate(
            {
                "required-field": "manifest-value",
                "secret-field": "manifest-secret",
                "optional-field": "manifest-optional",
            }
        )
        backend_manifest = Mock(config=manifest_config)
        basic_manifest.storage.root = {
            mock_backend.backend_type: Mock(root={"test-backend": backend_manifest})
        }

        with (
            patch(
                "sunbeam.storage.steps.load_answers",
                return_value={
                    "required_field": "saved-value",
                    "secret_field": "saved-secret",
                },
            ),
            patch("sunbeam.storage.steps.QuestionBank") as question_bank,
            patch("sunbeam.storage.steps.ConfirmQuestion") as confirm_question,
            patch("sunbeam.storage.steps.write_answers"),
        ):
            question_bank.return_value.questions = {}
            confirm_question.return_value.ask.return_value = False

            prompt_backend_config(
                basic_client,
                mock_backend,
                basic_manifest,
                "test-backend",
                {"required_field": "cli-value", "secret_field": "cli-secret"},
            )

        preseed = question_bank.call_args.kwargs["preseed"]
        assert preseed["required_field"] == "cli-value"
        assert preseed["secret_field"] == "cli-secret"
        assert preseed["optional_field"] == "manifest-optional"

    def test_accept_defaults_rejects_empty_required_value(
        self, basic_client, basic_manifest, mock_backend
    ):
        """Blank CLI values must not be treated as present answers."""
        basic_manifest.storage = None

        with (
            patch("sunbeam.storage.steps.load_answers", return_value={}),
            patch("sunbeam.storage.steps.write_answers") as mock_write_answers,
            pytest.raises(BackendValidationException, match="required_field"),
        ):
            prompt_backend_config(
                basic_client,
                mock_backend,
                basic_manifest,
                "test-backend",
                {"required_field": "", "secret_field": "secret"},
                accept_defaults=True,
            )

        mock_write_answers.assert_not_called()

    def test_accept_defaults_rejects_whitespace_and_saved_blank(
        self, basic_client, basic_manifest, mock_backend
    ):
        """Whitespace and a blank saved answer are not usable defaults."""
        basic_manifest.storage = None

        with (
            patch(
                "sunbeam.storage.steps.load_answers",
                return_value={"secret_field": "   "},
            ),
            patch("sunbeam.storage.steps.write_answers"),
            pytest.raises(BackendValidationException, match="required_field"),
        ):
            prompt_backend_config(
                basic_client,
                mock_backend,
                basic_manifest,
                "test-backend",
                {"required_field": "  "},
                accept_defaults=True,
            )

    def test_accept_defaults_keeps_non_empty_required_values(
        self, basic_client, basic_manifest, mock_backend
    ):
        """Non-empty required values still skip interactive prompts."""
        basic_manifest.storage = None

        with (
            patch("sunbeam.storage.steps.load_answers", return_value={}),
            patch("sunbeam.storage.steps.write_answers") as mock_write_answers,
        ):
            variables = prompt_backend_config(
                basic_client,
                mock_backend,
                basic_manifest,
                "test-backend",
                {"required_field": "192.0.2.10", "secret_field": "secret"},
                accept_defaults=True,
            )

        assert variables["required_field"] == "192.0.2.10"
        assert variables["secret_field"] == "secret"
        mock_write_answers.assert_called_once()

    def test_accept_defaults_applies_alias_keys(
        self, basic_client, basic_manifest, mock_backend
    ):
        """Kebab-case config keys are stored under model field names."""
        basic_manifest.storage = None

        with (
            patch("sunbeam.storage.steps.load_answers", return_value={}),
            patch("sunbeam.storage.steps.write_answers"),
        ):
            variables = prompt_backend_config(
                basic_client,
                mock_backend,
                basic_manifest,
                "test-backend",
                {
                    "required-field": "value",
                    "secret-field": "secret",
                    "optional-field": "opt",
                },
                accept_defaults=True,
            )

        assert variables["required_field"] == "value"
        assert variables["secret_field"] == "secret"
        assert variables["optional_field"] == "opt"

    def test_noncompliant_value_is_rejected(
        self, basic_client, basic_manifest, mock_backend
    ):
        """A bad provided value fails the command instead of being dropped."""
        basic_manifest.storage = None

        with (
            patch("sunbeam.storage.steps.load_answers", return_value={}),
            patch("sunbeam.storage.steps.write_answers") as mock_write_answers,
            pytest.raises(BackendValidationException, match="int_field"),
        ):
            prompt_backend_config(
                basic_client,
                mock_backend,
                basic_manifest,
                "test-backend",
                {
                    "required_field": "value",
                    "secret_field": "secret",
                    "int_field": "not-an-int",
                },
                accept_defaults=True,
            )

        mock_write_answers.assert_not_called()


class TestDeploySpecificCinderVolumeStep:
    """Tests for DeploySpecificCinderVolumeStep class."""

    @pytest.fixture(autouse=True)
    def no_recorded_backends(self, basic_client):
        basic_client.cluster.get_storage_backends.return_value.root = []

    @pytest.fixture
    def mock_backend_instance(self):
        """Mock storage backend instance."""
        backend = Mock()
        backend.principal_application = "cinder-volume-noha"
        backend.supports_ha = False
        backend.snap_name = "cinder-volume_noha"
        backend.tfvar_config_key = "TerraformVarsStorageBackends"
        return backend

    @pytest.fixture
    def deploy_specific_cinder_volume_step(
        self,
        basic_deployment,
        basic_client,
        basic_tfhelper,
        basic_jhelper,
        basic_manifest,
        test_model,
        mock_backend_instance,
    ):
        """Create DeploySpecificCinderVolumeStep instance for testing."""
        return DeploySpecificCinderVolumeStep(
            basic_deployment,
            basic_client,
            basic_tfhelper,
            basic_jhelper,
            basic_manifest,
            "test-backend",
            mock_backend_instance,
            test_model,
        )

    def test_supports_ha_explicit_overrides_backend_default(
        self,
        basic_deployment,
        basic_client,
        basic_tfhelper,
        basic_jhelper,
        basic_manifest,
        test_model,
        mock_backend_instance,
    ):
        """Explicit supports_ha wins over the backend static property."""
        step = DeploySpecificCinderVolumeStep(
            basic_deployment,
            basic_client,
            basic_tfhelper,
            basic_jhelper,
            basic_manifest,
            "test-backend",
            mock_backend_instance,
            test_model,
            supports_ha=True,
        )
        assert step.supports_ha is True

    def test_supports_ha_defaults_to_backend_property(
        self,
        basic_deployment,
        basic_client,
        basic_tfhelper,
        basic_jhelper,
        basic_manifest,
        test_model,
        mock_backend_instance,
    ):
        """Without supports_ha, the backend static property is used."""
        step = DeploySpecificCinderVolumeStep(
            basic_deployment,
            basic_client,
            basic_tfhelper,
            basic_jhelper,
            basic_manifest,
            "test-backend",
            mock_backend_instance,
            test_model,
        )
        assert step.supports_ha is mock_backend_instance.supports_ha

    def test_is_skip_when_supports_ha(
        self,
        basic_deployment,
        basic_client,
        basic_tfhelper,
        basic_jhelper,
        basic_manifest,
        test_model,
        mock_backend_instance,
        step_context,
    ):
        """HA backends reuse the main cinder-volume application."""
        basic_client.cluster.list_nodes_by_role.return_value = [{"machineid": "1"}]
        step = DeploySpecificCinderVolumeStep(
            basic_deployment,
            basic_client,
            basic_tfhelper,
            basic_jhelper,
            basic_manifest,
            "test-backend",
            mock_backend_instance,
            test_model,
            supports_ha=True,
        )
        result = step.is_skip(step_context)
        assert result.result_type == ResultType.SKIPPED

    def test_is_skip_completes_when_not_ha(
        self,
        basic_deployment,
        basic_client,
        basic_tfhelper,
        basic_jhelper,
        basic_manifest,
        test_model,
        mock_backend_instance,
        step_context,
    ):
        """Non-HA backends deploy their own cinder-volume application."""
        basic_client.cluster.list_nodes_by_role.return_value = [{"machineid": "1"}]
        step = DeploySpecificCinderVolumeStep(
            basic_deployment,
            basic_client,
            basic_tfhelper,
            basic_jhelper,
            basic_manifest,
            "test-backend",
            mock_backend_instance,
            test_model,
            supports_ha=False,
        )
        result = step.is_skip(step_context)
        assert result.result_type == ResultType.COMPLETED

    def test_init_without_extra_tfvars(
        self,
        basic_deployment,
        basic_client,
        basic_tfhelper,
        basic_jhelper,
        basic_manifest,
        test_model,
        mock_backend_instance,
    ):
        """Test that extra_tfvars defaults to empty dict when not provided."""
        step = DeploySpecificCinderVolumeStep(
            basic_deployment,
            basic_client,
            basic_tfhelper,
            basic_jhelper,
            basic_manifest,
            "test-backend",
            mock_backend_instance,
            test_model,
        )
        assert step.extra_tfvars == {}

    def test_init_with_extra_tfvars(
        self,
        basic_deployment,
        basic_client,
        basic_tfhelper,
        basic_jhelper,
        basic_manifest,
        test_model,
        mock_backend_instance,
    ):
        """Test that extra_tfvars parameter is stored correctly."""
        extra_tfvars = {"enable-telemetry-notifications": True, "custom-key": "value"}
        step = DeploySpecificCinderVolumeStep(
            basic_deployment,
            basic_client,
            basic_tfhelper,
            basic_jhelper,
            basic_manifest,
            "test-backend",
            mock_backend_instance,
            test_model,
            extra_tfvars=extra_tfvars,
        )
        assert step.extra_tfvars == extra_tfvars

    @pytest.mark.parametrize("missing_config", [False, True])
    @patch("sunbeam.storage.steps.read_config")
    @patch("sunbeam.storage.steps.get_optional_control_plane_offers")
    @patch("sunbeam.storage.steps.get_mandatory_control_plane_offers")
    def test_run_applies_extra_tfvars(
        self,
        mock_get_offers,
        mock_get_optional_offers,
        mock_read_config,
        deploy_specific_cinder_volume_step,
        basic_client,
        basic_deployment,
        mock_backend_instance,
        step_context,
        missing_config,
    ):
        """Test that extra_tfvars are applied to terraform vars."""
        # Setup mocks
        mock_read_config.return_value = {
            "model": "test-uuid",
            "cinder-volumes": {
                "cinder-volume": {"machine_ids": ["2"]},
            },
        }
        deploy_specific_cinder_volume_step.jhelper.get_deployment_charm_base.return_value = "ubuntu@24.04"
        if missing_config:
            mock_read_config.side_effect = ConfigItemNotFoundException("missing")
        mock_get_offers.return_value = {
            "keystone-offer-url": "keystone-url",
            "amqp-offer-url": "amqp-url",
            "database-offer-url": "database-url",
        }
        mock_get_optional_offers.return_value = {
            "cert-distributor-offer-url": "cert-distributor-url",
        }
        basic_client.cluster.list_nodes_by_role.return_value = [{"machineid": "1"}]

        # Mock jhelper
        deploy_specific_cinder_volume_step.jhelper.get_model.return_value = {
            "model-uuid": "test-uuid"
        }
        deploy_specific_cinder_volume_step.jhelper.wait_application_ready = Mock()

        # Mock deployment methods
        basic_deployment.get_space.return_value = "test-space"
        basic_deployment.get_tfhelper.return_value = Mock()

        # Mock feature manager to return telemetry disabled
        feature_manager = Mock()
        feature_manager.is_feature_enabled.return_value = False
        basic_deployment.get_feature_manager.return_value = feature_manager

        # Mock manifest
        mock_cinder_volume_charm = Mock()
        mock_cinder_volume_charm.config = {"test": "value"}
        mock_cinder_volume_charm.model_extra = None
        mock_cinder_volume_charm.channel = "2024.1/edge"
        mock_cinder_volume_charm.revision = 123
        deploy_specific_cinder_volume_step.manifest.core.software.charms = {
            "cinder-volume": mock_cinder_volume_charm
        }

        # Mock tfhelper
        deploy_specific_cinder_volume_step.tfhelper.update_tfvars_and_apply_tf = Mock()

        # Set extra_tfvars with telemetry enabled (overriding feature manager)
        deploy_specific_cinder_volume_step.extra_tfvars = {
            "enable-telemetry-notifications": True
        }

        # Run the step
        result = deploy_specific_cinder_volume_step.run(step_context)
        assert result.result_type == ResultType.COMPLETED

        # Verify tfhelper was called with extra_tfvars applied
        assert deploy_specific_cinder_volume_step.tfhelper.update_tfvars_and_apply_tf.called
        call_args = deploy_specific_cinder_volume_step.tfhelper.update_tfvars_and_apply_tf.call_args
        tfvars = call_args[1]["override_tfvars"]
        if not missing_config:
            assert tfvars["cinder-volumes"]["cinder-volume"] == {
                "machine_ids": ["2"],
                "charm_base": "ubuntu@24.04",
            }
            deploy_specific_cinder_volume_step.jhelper.get_deployment_charm_base.assert_any_call(
                "test-model", "cinder-volume", machine_ids=["2"]
            )

        # Verify that extra_tfvars override took precedence
        assert (
            tfvars["cinder-volumes"]["cinder-volume-noha"][
                "enable-telemetry-notifications"
            ]
            is True
        )
        assert (
            tfvars["cinder-volumes"]["cinder-volume-noha"]["cert-distributor-offer-url"]
            == "cert-distributor-url"
        )
        assert any(
            binding.get("endpoint") == "receive-ca-cert"
            for binding in tfvars["cinder-volumes"]["cinder-volume-noha"][
                "endpoint_bindings"
            ]
        )

        # Verify config from manifest is used as base for charm_config
        assert (
            tfvars["cinder-volumes"]["cinder-volume-noha"]["charm_config"].get("test")
            == "value"
        )

    @pytest.mark.parametrize(
        "saved",
        [
            None,
            {},
            {"backends": {}},
            {"backends": None},
            {"backends": []},
            {"backends": {"test-backend": None}},
            {"backends": {"test-backend": {}}},
            {"backends": {"test-backend": "invalid"}},
        ],
    )
    @patch("sunbeam.storage.steps.read_config")
    def test_run_rejects_missing_backend_variables(
        self,
        mock_read_config,
        saved,
        deploy_specific_cinder_volume_step,
        basic_client,
        basic_tfhelper,
        step_context,
    ):
        """Incomplete saved variables must not reach persistence or apply."""
        basic_client.cluster.get_storage_backends.return_value.root = [
            SimpleNamespace(name="test-backend")
        ]
        mock_read_config.return_value = deepcopy(saved)

        result = deploy_specific_cinder_volume_step.run(step_context)

        assert result.result_type == ResultType.FAILED
        assert "Restore the saved variables" in result.message
        assert mock_read_config.return_value == saved
        basic_tfhelper.update_tfvars_and_apply_tf.assert_not_called()
        basic_client.cluster.update_config.assert_not_called()
        basic_client.cluster.add_config.assert_not_called()

    @pytest.mark.parametrize("source", ["backends", "variables"])
    @pytest.mark.parametrize(
        "error",
        [ClusterServiceUnavailableException("unavailable"), Timeout(), ValueError()],
    )
    @patch("sunbeam.storage.steps.read_config")
    def test_run_backend_lookup_failure(
        self,
        mock_read_config,
        source,
        error,
        deploy_specific_cinder_volume_step,
        basic_client,
        basic_tfhelper,
        step_context,
    ):
        """Lookup failures cannot be treated as an empty deployment."""
        if source == "backends":
            basic_client.cluster.get_storage_backends.side_effect = error
        else:
            mock_read_config.side_effect = error

        result = deploy_specific_cinder_volume_step.run(step_context)

        assert result.result_type == ResultType.FAILED
        assert "Unable to read storage backend configuration" in result.message
        basic_tfhelper.update_tfvars_and_apply_tf.assert_not_called()

    @patch("sunbeam.storage.steps.read_config")
    @patch("sunbeam.storage.steps.get_optional_control_plane_offers")
    @patch("sunbeam.storage.steps.get_mandatory_control_plane_offers")
    def test_run_extra_tfvars_precedence(
        self,
        mock_get_offers,
        mock_get_optional_offers,
        mock_read_config,
        basic_deployment,
        basic_client,
        basic_tfhelper,
        basic_jhelper,
        basic_manifest,
        test_model,
        mock_backend_instance,
        step_context,
    ):
        """Test that extra_tfvars values take precedence over defaults."""
        # Setup mocks
        mock_read_config.return_value = {"model": "test-uuid"}
        mock_get_offers.return_value = {
            "keystone-offer-url": "keystone-url",
            "amqp-offer-url": "amqp-url",
            "database-offer-url": "database-url",
        }
        mock_get_optional_offers.return_value = {
            "cert-distributor-offer-url": "cert-distributor-url",
        }
        basic_client.cluster.list_nodes_by_role.return_value = [{"machineid": "1"}]

        # Mock jhelper
        basic_jhelper.get_model.return_value = {"model-uuid": "test-uuid"}
        basic_jhelper.wait_application_ready = Mock()

        # Mock deployment methods
        basic_deployment.get_space.return_value = "test-space"
        basic_deployment.get_tfhelper.return_value = Mock()

        # Mock feature manager to return telemetry DISABLED
        feature_manager = Mock()
        feature_manager.is_feature_enabled.return_value = False
        basic_deployment.get_feature_manager.return_value = feature_manager

        # Mock manifest
        mock_cinder_volume_charm = Mock()
        mock_cinder_volume_charm.config = {}
        mock_cinder_volume_charm.model_extra = None
        mock_cinder_volume_charm.channel = "2024.1/edge"
        mock_cinder_volume_charm.revision = 123
        basic_manifest.core.software.charms = {
            "cinder-volume": mock_cinder_volume_charm
        }

        # Mock tfhelper
        basic_tfhelper.update_tfvars_and_apply_tf = Mock()

        # Create step with extra_tfvars explicitly enabling telemetry
        # (should override the feature manager which says it's disabled)
        extra_tfvars = {"enable-telemetry-notifications": True}
        step = DeploySpecificCinderVolumeStep(
            basic_deployment,
            basic_client,
            basic_tfhelper,
            basic_jhelper,
            basic_manifest,
            "test-backend",
            mock_backend_instance,
            test_model,
            extra_tfvars=extra_tfvars,
        )

        # Run the step
        step.run(step_context)

        # Verify tfhelper was called
        assert basic_tfhelper.update_tfvars_and_apply_tf.called
        call_args = basic_tfhelper.update_tfvars_and_apply_tf.call_args
        tfvars = call_args[1]["override_tfvars"]

        # Verify that extra_tfvars took precedence
        # Feature manager says False, but extra_tfvars says True -> should be True
        assert (
            tfvars["cinder-volumes"]["cinder-volume-noha"][
                "enable-telemetry-notifications"
            ]
            is True
        )

    @patch("sunbeam.storage.steps.read_config")
    @patch("sunbeam.storage.steps.get_optional_control_plane_offers")
    @patch("sunbeam.storage.steps.get_mandatory_control_plane_offers")
    def test_charm_config_from_config_map(
        self,
        mock_get_offers,
        mock_get_optional_offers,
        mock_read_config,
        basic_deployment,
        basic_client,
        basic_tfhelper,
        basic_jhelper,
        basic_manifest,
        test_model,
        mock_backend_instance,
        step_context,
    ):
        """Test that charm_config is populated from config-map, not config."""
        mock_read_config.return_value = {"model": "test-uuid"}
        mock_get_offers.return_value = {
            "keystone-offer-url": "keystone-url",
        }
        mock_get_optional_offers.return_value = {}
        basic_client.cluster.list_nodes_by_role.return_value = [{"machineid": "1"}]

        basic_jhelper.get_model.return_value = {"model-uuid": "test-uuid"}
        basic_jhelper.wait_application_ready = Mock()

        basic_deployment.get_space.return_value = "test-space"
        basic_deployment.get_tfhelper.return_value = Mock()
        basic_deployment.get_feature_manager.return_value = Mock(
            is_feature_enabled=lambda *args: False
        )

        # Set up config-map with per-app entries
        mock_cinder_volume_charm = Mock()
        mock_cinder_volume_charm.config = {"some": "value"}
        mock_cinder_volume_charm.model_extra = {
            "config-map": {
                "cinder-volume-noha": {"noha-key": "noha-val"},
                "cinder-volume": {"ha-key": "ha-val"},
            }
        }
        mock_cinder_volume_charm.channel = "2024.1/edge"
        mock_cinder_volume_charm.revision = 123
        basic_manifest.core.software.charms = {
            "cinder-volume": mock_cinder_volume_charm
        }

        basic_tfhelper.update_tfvars_and_apply_tf = Mock()

        step = DeploySpecificCinderVolumeStep(
            basic_deployment,
            basic_client,
            basic_tfhelper,
            basic_jhelper,
            basic_manifest,
            "test-backend",
            mock_backend_instance,
            test_model,
        )

        step.run(step_context)

        assert basic_tfhelper.update_tfvars_and_apply_tf.called
        tfvars = basic_tfhelper.update_tfvars_and_apply_tf.call_args[1][
            "override_tfvars"
        ]
        charm_config = tfvars["cinder-volumes"]["cinder-volume-noha"]["charm_config"]

        # config is the base — should be present
        assert charm_config.get("some") == "value"
        # config-map entry for the principal app should override on top
        assert charm_config.get("noha-key") == "noha-val"
        # config-map entry for other apps should NOT leak
        assert "ha-key" not in charm_config
        # snap-name is always set by the step
        assert charm_config.get("snap-name") == "cinder-volume_noha"

        def test_deploy_machine_application_step_run_skips_wait(
            basic_deployment,
            basic_client,
            basic_tfhelper,
            basic_jhelper,
            basic_manifest,
            test_model,
            step_context,
        ):
            step = DeployMachineApplicationStep(
                basic_deployment,
                basic_client,
                basic_tfhelper,
                basic_jhelper,
                basic_manifest,
                config="test-config",
                application="test-app",
                model=test_model,
                roles=[],
                wait_for_readiness=False,
            )

            basic_jhelper.get_model_uuid.return_value = "model-uuid"
            basic_client.cluster.list_nodes_by_role.return_value = []

            result = step.run(step_context)

            assert result.result_type == ResultType.COMPLETED
            basic_tfhelper.update_tfvars_and_apply_tf.assert_called_once()
            basic_jhelper.wait_application_ready.assert_not_called()
