# SPDX-FileCopyrightText: 2023 - Canonical Ltd
# SPDX-License-Identifier: Apache-2.0

import contextlib
import json
import logging
import os
import subprocess
import threading
import uuid
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager
from datetime import datetime, timezone
from enum import StrEnum
from pathlib import Path
from string import Template

from requests.exceptions import RequestException
from snaphelpers import Snap

from sunbeam.clusterd.client import Client
from sunbeam.clusterd.service import ConfigItemNotFoundException, RemoteException
from sunbeam.core.charm_channel import CharmChannelError
from sunbeam.core.common import (
    BaseStep,
    Result,
    ResultType,
    StepContext,
    read_config,
    update_config,
)
from sunbeam.core.manifest import Manifest
from sunbeam.core.progress import ProgressEvent, ProgressReporter
from sunbeam.versions import VarMap

LOG = logging.getLogger(__name__)
TERRAFORM_APPLY_TIMEOUT = 1200  # 20 minutes
_TF_UI_EVENT_TYPES = {
    "apply_start",
    "apply_complete",
    "apply_errored",
    "change_summary",
}
_TF_INIT_DIAGNOSTICS = {
    "Inconsistent dependency lock file",
    "Required plugins are not installed",
    "Module not installed",
}


class DiagnosticSeverity(StrEnum):
    """Terraform diagnostic severity levels."""

    ERROR = "error"
    WARNING = "warning"


http_backend_template = """
terraform {
  backend "http" {
    address                = $address
    update_method          = $update_method
    lock_address           = $lock_address
    lock_method            = $lock_method
    unlock_address         = $unlock_address
    unlock_method          = $unlock_method
    skip_cert_verification = $skip_cert_verification
  }
}
"""

terraform_rc_template = """
disable_checkpoint = true
provider_installation {
  filesystem_mirror {
    path    = "$snap_path/usr/share/terraform-providers"
  }
}
"""


class TerraformException(Exception):
    """Terraform related exceptions."""

    def __init__(self, message):
        super().__init__(message)
        self.message = message


class TerraformStateLockedException(Exception):
    """Terraform Remote State Locked Exception."""

    def __init__(self, message):
        super().__init__(message)
        self.message = message


class _TerraformInitRequired(TerraformException):
    """Terraform rejected the command before applying changes."""


class TerraformHelper:
    """Helper for interaction with Terraform."""

    def __init__(
        self,
        path: Path,
        plan: str,
        tfvar_map: VarMap,
        env: dict | None = None,
        parallelism: int | None = None,
        backend: str | None = None,
        clusterd_address: str | None = None,
        validate_tfvars: Callable[[dict], None] | None = None,
        apply_context: Callable[[], AbstractContextManager[None]] | None = None,
    ):
        self.snap = Snap()
        self.path = path
        self.plan = plan
        self.tfvar_map = tfvar_map
        self.env = env
        self.parallelism = parallelism
        self.backend = backend or "local"
        self.terraform = str(self.snap.paths.snap / "bin" / "terraform")
        self.clusterd_address = clusterd_address
        self.validate_tfvars = validate_tfvars
        self.apply_context = apply_context

    def _validate_tfvars(self, tfvars: dict) -> None:
        if self.validate_tfvars is not None:
            try:
                self.validate_tfvars(tfvars)
            except (
                CharmChannelError,
                RemoteException,
                RequestException,
                ValueError,
            ) as e:
                raise TerraformException(str(e)) from e

    @contextlib.contextmanager
    def _apply_context(self) -> Iterator[None]:
        if self.apply_context is None:
            yield
            return
        try:
            with self.apply_context():
                yield
        except (CharmChannelError, RemoteException, RequestException, ValueError) as e:
            raise TerraformException(str(e)) from e

    def backend_config(self) -> dict:
        """Get backend configuration for terraform."""
        if self.backend == "http" and self.clusterd_address is not None:
            address = self.clusterd_address
            return {
                "address": f"{address}/1.0/terraformstate/{self.plan}",
                "update_method": "PUT",
                "lock_address": f"{address}/1.0/terraformlock/{self.plan}",
                "lock_method": "PUT",
                "unlock_address": f"{address}/1.0/terraformunlock/{self.plan}",
                "unlock_method": "PUT",
                "skip_cert_verification": True,
            }
        return {}

    def write_backend_tf(self) -> bool:
        """Write backend configuration to backend.tf file.

        This is injecting clusterd as http backend for the terraform state.
        """
        backend = self.backend_config()
        if self.backend == "http":
            backend_obj = Template(http_backend_template)
            backend_templated = backend_obj.safe_substitute(
                {key: json.dumps(value) for key, value in backend.items()}
            )
            backend_path = self.path / "backend.tf"
            old_backend = None
            if backend_path.exists():
                old_backend = backend_path.read_text()
            if old_backend != backend_templated:
                with backend_path.open(mode="w") as file:
                    file.write(backend_templated)
                return True
        return False

    def write_tfvars(self, vars: dict, location: Path | None = None) -> None:
        """Write terraform variables file."""
        filepath = location or (self.path / "terraform.tfvars.json")
        with filepath.open("w") as tfvars:
            tfvars.write(json.dumps(vars))

    def write_terraformrc(self) -> None:
        """Write .terraformrc file."""
        terraform_rc = self.snap.paths.user_data / ".terraformrc"
        with terraform_rc.open(mode="w") as file:
            file.write(
                Template(terraform_rc_template).safe_substitute(
                    {"snap_path": self.snap.paths.snap}
                )
            )

    def reload_env(self, env: dict) -> None:
        """Update environment variables."""
        if self.env:
            self.env.update(env)
        else:
            self.env = env

    def init(self) -> None:
        """Terraform init."""
        os_env = os.environ.copy()
        timestamp = datetime.now().strftime("%Y%m%d%H%M%S")
        tf_log = str(self.path / f"terraform-init-{timestamp}.log")
        os_env.update({"TF_LOG_PATH": tf_log})
        os_env.setdefault("TF_LOG", "INFO")
        if self.env:
            os_env.update(self.env)
        backend_updated = False
        if self.backend:
            backend_updated = self.write_backend_tf()
        self.write_terraformrc()

        try:
            cmd = [self.terraform, "init", "-upgrade", "-no-color", "-input=false"]
            if backend_updated:
                LOG.debug("Backend updated, running Terraform init -reconfigure")
                cmd.append("-reconfigure")
            LOG.debug("Running command %s", " ".join(cmd))
            process = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                check=True,
                cwd=self.path,
                env=os_env,
            )
            LOG.debug(
                "Command finished. stdout=%r, stderr=%r", process.stdout, process.stderr
            )
        except subprocess.CalledProcessError as e:
            LOG.exception("Terraform init failed: %s", e.stderr)
            raise TerraformException(f"{e}\nstderr: {e.stderr}")

    def apply(
        self,
        extra_args: list | None = None,
        reporter: ProgressReporter | None = None,
    ):
        """Terraform apply."""
        os_env = os.environ.copy()
        timestamp = datetime.now().strftime("%Y%m%d%H%M%S")
        tf_log = str(self.path / f"terraform-apply-{timestamp}.log")
        os_env.update({"TF_LOG_PATH": tf_log})
        os_env.setdefault("TF_LOG", "INFO")
        if self.env:
            os_env.update(self.env)

        cmd = [self.terraform, "apply"]
        if extra_args:
            cmd.extend(extra_args)
        cmd.extend(["-input=false", "-auto-approve", "-no-color", "-json"])
        if self.parallelism is not None:
            cmd.append(f"-parallelism={self.parallelism}")
        self._run_terraform_command(cmd, os_env, reporter=reporter)

    def destroy(self, reporter: ProgressReporter | None = None):
        """Terraform destroy."""
        os_env = os.environ.copy()
        timestamp = datetime.now().strftime("%Y%m%d%H%M%S")
        tf_log = str(self.path / f"terraform-destroy-{timestamp}.log")
        os_env.update({"TF_LOG_PATH": tf_log})
        os_env.setdefault("TF_LOG", "INFO")
        if self.env:
            os_env.update(self.env)

        cmd = [
            self.terraform,
            "destroy",
            "-auto-approve",
            "-no-color",
            "-input=false",
            "-json",
        ]
        if self.parallelism is not None:
            cmd.append(f"-parallelism={self.parallelism}")
        self._run_terraform_command(cmd, os_env, reporter=reporter)

    def output(self, hide_output: bool = False) -> dict:
        """Terraform output."""
        os_env = os.environ.copy()
        timestamp = datetime.now().strftime("%Y%m%d%H%M%S")
        tf_log = str(self.path / f"terraform-output-{timestamp}.log")
        os_env.update({"TF_LOG_PATH": tf_log})
        os_env.setdefault("TF_LOG", "INFO")
        if self.env:
            os_env.update(self.env)

        try:
            cmd = [self.terraform, "output", "-json", "-no-color"]
            LOG.debug("Running command %s", " ".join(cmd))
            process = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                check=True,
                cwd=self.path,
                env=os_env,
            )
            stdout = process.stdout
            logged_output = ""
            if not hide_output:
                logged_output = f" stdout={stdout!r}, stderr={process.stderr!r}"
            LOG.debug("Command finished. %r", logged_output)
            tf_output = json.loads(stdout)
            output = {}
            for key, value in tf_output.items():
                output[key] = value["value"]
            return output
        except subprocess.CalledProcessError as e:
            LOG.exception("Terraform output failed: %s", e.stderr)
            raise TerraformException(str(e))

    def pull_state(self) -> dict:
        """Pull the Terraform state."""
        os_env = os.environ.copy()
        timestamp = datetime.now().strftime("%Y%m%d%H%M%S")
        tf_log = str(self.path / f"terraform-state-{timestamp}.log")
        os_env.update({"TF_LOG_PATH": tf_log})
        os_env.setdefault("TF_LOG", "INFO")
        if self.env:
            os_env.update(self.env)

        try:
            cmd = [self.terraform, "state", "pull"]
            LOG.debug("Running command %s", " ".join(cmd))
            process = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                check=True,
                cwd=self.path,
                env=os_env,
            )
            # don't log the state as it can be large and contain sensitive data
            LOG.debug("Command finished. stderr=%r", process.stderr)
            return json.loads(process.stdout)
        except subprocess.CalledProcessError as e:
            LOG.exception("Terraform state pull failed: %s", e.stderr)
            raise TerraformException(str(e))

    def state_list(self) -> list:
        """List the Terraform state."""
        os_env = os.environ.copy()
        timestamp = datetime.now().strftime("%Y%m%d%H%M%S")
        tf_log = str(self.path / f"terraform-state-list-{timestamp}.log")
        os_env.update({"TF_LOG_PATH": tf_log})
        os_env.setdefault("TF_LOG", "INFO")
        if self.env:
            os_env.update(self.env)

        try:
            cmd = [self.terraform, "state", "list"]
            LOG.debug("Running command %s", " ".join(cmd))
            process = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                check=True,
                cwd=self.path,
                env=os_env,
            )
            LOG.debug(
                "Command finished. stdout=%r, stderr=%r", process.stdout, process.stderr
            )
            return process.stdout.splitlines()
        except subprocess.CalledProcessError as e:
            LOG.exception("Terraform state list failed: %s", e.stderr)
            raise TerraformException(str(e))

    def state_rm(self, resource: str) -> None:
        """Remove a resource from Terraform state."""
        os_env = os.environ.copy()
        timestamp = datetime.now().strftime("%Y%m%d%H%M%S")
        tf_log = str(self.path / f"terraform-state-rm-{timestamp}.log")
        os_env.update({"TF_LOG_PATH": tf_log})
        os_env.setdefault("TF_LOG", "INFO")
        if self.env:
            os_env.update(self.env)

        try:
            cmd = [self.terraform, "state", "rm", resource]
            LOG.debug("Running command %s", " ".join(cmd))
            process = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                check=True,
                cwd=self.path,
                env=os_env,
            )
            LOG.debug(
                "Command finished. stdout=%r, stderr=%r", process.stdout, process.stderr
            )
        except subprocess.CalledProcessError as e:
            LOG.exception("Terraform state rm failed: %s", e.stderr)
            raise TerraformException(str(e))

    def sync(self, reporter: ProgressReporter | None = None) -> None:
        """Sync the running state back to the Terraform state file."""
        os_env = os.environ.copy()
        timestamp = datetime.now().strftime("%Y%m%d%H%M%S")
        tf_log = str(self.path / f"terraform-sync-{timestamp}.log")
        os_env.update({"TF_LOG_PATH": tf_log})
        os_env.setdefault("TF_LOG", "INFO")
        if self.env:
            os_env.update(self.env)

        cmd = [self.terraform, "apply", "-refresh-only", "-auto-approve", "-json"]
        self._run_terraform_command(cmd, os_env, reporter=reporter)

    def update_partial_tfvars_and_apply_tf(
        self,
        client: Client,
        manifest: Manifest,
        charms: list[str],
        tfvar_config: str | None = None,
        tf_apply_extra_args: list | None = None,
        reporter: ProgressReporter | None = None,
    ) -> None:
        """Updates tfvars for specific charms and apply the plan.

        Uses source tracking to preserve computed values while updating
        only the tfvars related to specified charms from manifest.
        """
        with self._apply_context():
            # Step 1: Load and filter DB values (only refresh charm-specific values)
            computed_keys, updated_tfvars = self._load_and_filter_db_tfvars_for_charms(
                client, tfvar_config, charms
            )

            # Step 2: Apply manifest values for specified charms
            tfvars_from_manifest = self._get_tfvars(manifest, charms)
            self._apply_tfvars(updated_tfvars, tfvars_from_manifest)

            # Step 3: Save and apply
            self._validate_tfvars(updated_tfvars)
            if tfvar_config:
                data_to_save = dict(updated_tfvars)
                data_to_save["_computed_keys"] = list(computed_keys)
                update_config(client, tfvar_config, data_to_save)

            self.write_tfvars(updated_tfvars)
            # Keys only: the merged tfvars can carry credentials (e.g. SSO
            # provider client secrets) and end up in the DEBUG log file.
            LOG.debug(
                "Applying plan %s with tfvars %s", self.plan, list(updated_tfvars)
            )
            self.apply(tf_apply_extra_args, reporter=reporter)

    def plan_resource_changes(self) -> dict[str, dict]:
        """Run terraform plan and return the planned changes per resource.

        The plan is saved to a file and read back with ``terraform show
        -json``: the streaming plan output only carries resource addresses,
        the before/after attribute maps are only available through the
        saved plan.

        The plan refreshes state first, matching the ``terraform apply``
        the callers gate: planning against the stored state alone would
        approve an apply that reverts out-of-band changes (e.g. a
        dedicated refresh that updated Juju but timed out before
        updating Terraform state or the stored manifest).

        :return: Mapping of resource address to its planned change:
            ``{"actions": [...], "before": <attrs or None>, "after": <attrs or None>}``
            for every resource with pending changes (no-ops excluded).
        :raises TerraformException: If terraform plan fails.
        """
        os_env = os.environ.copy()
        timestamp = datetime.now().strftime("%Y%m%d%H%M%S")
        # Fixed name: overwritten each run instead of accumulating one
        # log per invocation in the plan directory.
        tf_log = str(self.path / "terraform-plan.log")
        # The timestamp alone is not unique: concurrent invocations in
        # the same plan directory within one second would overwrite
        # each other's saved plan between `plan` and `show`.
        plan_file = self.path / f"tfplan-{timestamp}-{uuid.uuid4().hex[:8]}"
        os_env.update({"TF_LOG_PATH": tf_log})
        os_env.setdefault("TF_LOG", "INFO")
        if self.env:
            os_env.update(self.env)

        cmd = [
            self.terraform,
            "plan",
            "-input=false",
            "-no-color",
            "-detailed-exitcode",
            # Wait for the shared state lock instead of failing fast:
            # concurrent commands legitimately hold the lock.
            "-lock-timeout=120s",
            f"-out={plan_file}",
        ]
        LOG.debug("Running command %s", " ".join(cmd))
        process = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            cwd=self.path,
            env=os_env,
        )
        if process.returncode == 1 and self._needs_init(process.stderr):
            LOG.info("Reinitializing Terraform plan %s", self.plan)
            self.init()
            process = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                cwd=self.path,
                env=os_env,
            )
        # -detailed-exitcode: 0 = no changes, 1 = error, 2 = changes
        if process.returncode == 1:
            LOG.error("Terraform plan failed: %s", process.stderr)
            plan_file.unlink(missing_ok=True)
            if "state lock" in process.stderr.lower() or "already locked" in (
                process.stderr.lower()
            ):
                raise TerraformStateLockedException(process.stderr)
            raise TerraformException(process.stderr)
        if process.returncode == 0:
            plan_file.unlink(missing_ok=True)
            LOG.debug("Terraform plan has no changes")
            return {}

        try:
            cmd = [self.terraform, "show", "-json", "-no-color", str(plan_file)]
            LOG.debug("Running command %s", " ".join(cmd))
            show = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                cwd=self.path,
                env=os_env,
            )
            if show.returncode != 0:
                LOG.error("Terraform show failed: %s", show.stderr)
                raise TerraformException(show.stderr)
            try:
                plan_json = json.loads(show.stdout)
            except json.JSONDecodeError as e:
                raise TerraformException(
                    f"Could not parse terraform plan output: {e}"
                ) from e
        finally:
            plan_file.unlink(missing_ok=True)

        changes: dict[str, dict] = {}
        for resource_change in plan_json.get("resource_changes", []):
            change = resource_change.get("change", {})
            actions = change.get("actions", [])
            address = resource_change.get("address")
            if not address or actions == ["no-op"]:
                continue
            changes[address] = {
                "actions": actions,
                "type": resource_change.get("type"),
                "before": change.get("before"),
                "after": change.get("after"),
            }

        LOG.debug("Terraform plan resource changes: %s", list(changes))
        return changes

    def update_tfvars(
        self,
        client: Client,
        manifest: Manifest,
        tfvar_config: str | None = None,
        override_tfvars: dict | None = None,
        persist: bool = True,
    ) -> dict:
        """Update terraform vars from DB, manifest and overrides.

        Merges tfvars from three sources with precedence Manifest > Override > DB:
        1. DB: Previously stored values (filtered by source tracking)
        2. Manifest: Values from deployment manifest
        3. Override: Runtime computed values (e.g., from features)

        Source tracking distinguishes computed values (from override_tfvars) from
        manifest-derivable values. Computed values persist across runs.

        Persists the merged tfvars in clusterdb (when tfvar_config is given),
        writes them to the tfvars file and returns them.

        :param tfvar_config: TerraformVar key name used to save tfvar in clusterdb
        :param override_tfvars: Terraform vars to override (computed/runtime)
        :return: The merged tfvars.
        """
        # Step 1: Load and filter DB values
        computed_keys, updated_tfvars = self._load_and_filter_db_tfvars(
            client, tfvar_config
        )

        # Step 2: Apply manifest values (manifest > DB)
        tfvars_from_manifest = self._get_tfvars(manifest)
        self._apply_tfvars(updated_tfvars, tfvars_from_manifest)

        # Step 3: Apply override values and track as computed
        if override_tfvars:
            computed_keys.update(override_tfvars.keys())
            # For charm configs: merge manifest into override (manifest wins)
            # For non-charm configs: override wins (don't merge manifest)
            self._merge_manifest_into_override(override_tfvars, tfvars_from_manifest)
            # Apply override to final result
            self._apply_tfvars(updated_tfvars, override_tfvars)

        # Step 4: Save.  Validation callers pass persist=False: they only
        # need the written tfvars file to plan against and must not
        # overwrite the stored tfvars other validation steps compare
        # against (e.g. the immutable storage checks).
        self._validate_tfvars(updated_tfvars)
        if persist and tfvar_config:
            data_to_save = dict(updated_tfvars)
            data_to_save["_computed_keys"] = list(computed_keys)
            update_config(client, tfvar_config, data_to_save)

        self.write_tfvars(updated_tfvars)
        # Keys only: the merged tfvars can carry credentials (e.g. SSO
        # provider client secrets) and end up in the DEBUG log file.
        LOG.debug("Updated tfvars for plan %s: %s", self.plan, list(updated_tfvars))
        return updated_tfvars

    def plan_json(self, extra_args: list | None = None) -> dict:
        """Run terraform plan and return the planned changes as JSON.

        Saves a plan file so the returned JSON matches what an apply
        with the same extra args would do. Requires tfvars to be
        written already (see update_tfvars).

        :param extra_args: Extra args to terraform plan (e.g. targets).
        :raises TerraformException: If the plan cannot be computed.
        """
        os_env = os.environ.copy()
        timestamp = datetime.now().strftime("%Y%m%d%H%M%S")
        tf_log = str(self.path / f"terraform-plan-{timestamp}.log")
        os_env.update({"TF_LOG_PATH": tf_log})
        os_env.setdefault("TF_LOG", "INFO")
        if self.env:
            os_env.update(self.env)

        plan_path = self.path / f"terraform-plan-{timestamp}.tfplan"
        cmd = [
            self.terraform,
            "plan",
            "-input=false",
            "-no-color",
            "-detailed-exitcode",
            f"-out={plan_path}",
        ]
        if self.parallelism is not None:
            cmd.append(f"-parallelism={self.parallelism}")
        if extra_args:
            cmd.extend(extra_args)
        LOG.debug("Running command %s", " ".join(cmd))
        process = self._run_plan_command(cmd, os_env)
        if process.returncode == 1 and self._needs_init(process.stderr):
            LOG.info("Reinitializing Terraform plan %s", self.plan)
            self.init()
            process = self._run_plan_command(cmd, os_env)
        # Exit codes: 0 = no changes, 2 = changes present; anything else is an error
        if process.returncode not in (0, 2):
            LOG.error("Terraform plan failed: %s", process.stderr)
            raise TerraformException(
                process.stderr.strip()
                or f"terraform plan failed ({process.returncode})"
            )
        try:
            show = subprocess.run(
                [self.terraform, "show", "-json", "-no-color", str(plan_path)],
                capture_output=True,
                text=True,
                check=True,
                env=os_env,
                cwd=self.path,
            )
            return json.loads(show.stdout)
        except (subprocess.CalledProcessError, json.JSONDecodeError) as e:
            LOG.error("Terraform show failed: %s", e)
            raise TerraformException(str(e))
        finally:
            plan_path.unlink(missing_ok=True)

    def _run_plan_command(
        self, cmd: list[str], env: dict
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            cmd, capture_output=True, text=True, env=env, cwd=self.path
        )

    def update_tfvars_and_apply_tf(
        self,
        client: Client,
        manifest: Manifest,
        tfvar_config: str | None = None,
        override_tfvars: dict | None = None,
        tf_apply_extra_args: list | None = None,
        reporter: ProgressReporter | None = None,
    ) -> None:
        """Updates terraform vars and apply the terraform.

        See update_tfvars for how the tfvars are merged.

        :param tfvar_config: TerraformVar key name used to save tfvar in clusterdb
        :param override_tfvars: Terraform vars to override (computed/runtime)
        :param tf_apply_extra_args: Extra args to terraform apply command
        """
        with self._apply_context():
            self.update_tfvars(client, manifest, tfvar_config, override_tfvars)
            LOG.debug("Applying plan %s", self.plan)
            self.apply(tf_apply_extra_args, reporter=reporter)

    def _load_and_filter_db_tfvars(
        self, client: Client, tfvar_config: str | None
    ) -> tuple[set, dict]:
        """Load tfvars from DB and filter based on source tracking.

        Returns tuple of (computed_keys, filtered_tfvars).
        """
        computed_keys: set = set()
        updated_tfvars: dict = {}

        if not tfvar_config:
            return computed_keys, updated_tfvars

        try:
            stored_data = read_config(client, tfvar_config)
            computed_keys = set(stored_data.get("_computed_keys", []))

            # Migration: use preserve list if no computed_keys yet
            if not computed_keys and "_computed_keys" not in stored_data:
                computed_keys = set(self.tfvar_map.get("preserve", []))

            # Filter: keep computed or non-manifest-derivable values
            current_tfvars = {
                k: v for k, v in stored_data.items() if k != "_computed_keys"
            }
            manifest_derivable = set(self._get_tfvar_names())

            for key, value in current_tfvars.items():
                if key in computed_keys or key not in manifest_derivable:
                    updated_tfvars[key] = value

        except ConfigItemNotFoundException:
            pass

        return computed_keys, updated_tfvars

    def _apply_tfvars(self, target: dict, source: dict) -> None:
        """Apply source tfvars to target with charm config merging.

        For charm configs (dicts): merge fields (source wins conflicts).
        For other values: source replaces target.
        Modifies target in place.
        """
        charm_config_keys = self._get_charm_config_keys()

        for key, source_value in source.items():
            if key in charm_config_keys:
                # Charm config: merge dicts, but replace when source is empty
                # (empty dict means "clear this config", not "merge nothing")
                if (
                    key in target
                    and isinstance(target[key], dict)
                    and isinstance(source_value, dict)
                    and source_value
                ):
                    target[key].update(source_value)
                else:
                    target[key] = source_value
            else:
                # Non-charm config: simple replacement
                target[key] = source_value

    def _merge_manifest_into_override(
        self, override_tfvars: dict, manifest_tfvars: dict
    ) -> None:
        """Merge manifest into override for charm configs only.

        For charm configs (dicts): merge manifest fields (manifest wins).
        For non-charm configs: keep override values (don't touch them).
        This ensures manifest precedence for charm configs while preserving
        override precedence for non-charm configs.
        Modifies override_tfvars in place.
        """
        charm_config_keys = self._get_charm_config_keys()

        for key in charm_config_keys:
            if key in override_tfvars and key in manifest_tfvars:
                override_value = override_tfvars[key]
                manifest_value = manifest_tfvars[key]
                if isinstance(override_value, dict) and isinstance(
                    manifest_value, dict
                ):
                    override_value.update(manifest_value)

    def _load_and_filter_db_tfvars_for_charms(
        self, client: Client, tfvar_config: str | None, charms: list[str]
    ) -> tuple[set, dict]:
        """Load tfvars from DB and filter for partial charm updates.

        Only refreshes tfvars related to specified charms from manifest.
        Keeps all computed values and values unrelated to these charms.

        Returns tuple of (computed_keys, filtered_tfvars).
        """
        computed_keys: set = set()
        updated_tfvars: dict = {}

        if not tfvar_config:
            return computed_keys, updated_tfvars

        try:
            stored_data = read_config(client, tfvar_config)
            computed_keys = set(stored_data.get("_computed_keys", []))

            # Migration: use preserve list if no computed_keys yet
            if not computed_keys and "_computed_keys" not in stored_data:
                computed_keys = set(self.tfvar_map.get("preserve", []))

            # Filter: keep computed and non-charm-specific values
            current_tfvars = {
                k: v for k, v in stored_data.items() if k != "_computed_keys"
            }
            charm_tfvar_names = set(self._get_tfvar_names(charms))

            for key, value in current_tfvars.items():
                if key in computed_keys or key not in charm_tfvar_names:
                    updated_tfvars[key] = value

        except ConfigItemNotFoundException:
            pass

        return computed_keys, updated_tfvars

    def _get_charm_config_keys(self) -> set[str]:
        """Get the set of charm config tfvar keys.

        :return: Set of charm config keys defined in tfvar_map
        """
        config_tfvars = set()
        for _, per_charm_tfvar_map in self.tfvar_map.get("charms", {}).items():
            config_key = per_charm_tfvar_map.get("config")
            if config_key:
                config_tfvars.add(config_key)
        return config_tfvars

    def _get_tfvars(self, manifest: Manifest, charms: list | None = None) -> dict:
        """Get tfvars from the manifest.

        MANIFEST_ATTRIBUTES_TFVAR_MAP holds the mapping of Manifest attributes
        and the terraform variable name. For each terraform variable in
        MANIFEST_ATTRIBUTES_TFVAR_MAP, get the corresponding value from Manifest
        and return all terraform variables as dict.

        If charms is passed as input, filter the charms based on the list
        provided.
        """
        tfvars = {}

        charms_tfvar_map = self.tfvar_map.get("charms", {})
        if charms:
            charms_tfvar_map = {
                k: v for k, v in charms_tfvar_map.items() if k in charms
            }

        # handle tfvars for charms section
        for charm, per_charm_tfvar_map in charms_tfvar_map.items():
            charm_manifest = manifest.core.software.charms.get(charm)
            if not charm_manifest:
                for _, feature in manifest.get_features():
                    charm_manifest = feature.software.charms.get(charm)
                    if charm_manifest:
                        break
            if charm_manifest:
                manifest_charm = charm_manifest.model_dump(by_alias=True)
                for charm_attribute_name, tfvar_name in per_charm_tfvar_map.items():
                    charm_attribute_value = manifest_charm.get(charm_attribute_name)
                    # A channel validator resolves omission from live state.
                    # Preserve omitted or invalid values for it to handle.
                    if charm_attribute_value or (
                        self.validate_tfvars is not None
                        and charm_attribute_name == "channel"
                    ):
                        tfvars[tfvar_name] = charm_attribute_value

        return tfvars

    def _get_tfvar_names(self, charms: list | None = None) -> list[str]:
        if charms:
            return [
                tfvar_name
                for charm, per_charm_tfvar_map in self.tfvar_map.get(
                    "charms", {}
                ).items()
                for _, tfvar_name in per_charm_tfvar_map.items()
                if charm in charms
            ]
        else:
            return [
                tfvar_name
                for _, per_charm_tfvar_map in self.tfvar_map.get("charms", {}).items()
                for _, tfvar_name in per_charm_tfvar_map.items()
            ]

    def _parse_terraform_event(
        self,
        line: str,
        state_lock_flag: list[bool] | None = None,
        diagnostics: list[str] | None = None,
    ) -> ProgressEvent | None:
        """Parse a terraform JSON line into a ProgressEvent.

        Returns None for non-UI-relevant events or unparseable lines.
        Sets state_lock_flag[0] = True if a state lock diagnostic is detected.
        Appends error diagnostics to ``diagnostics`` for logging and
        exception messages on failure.
        """
        try:
            data = json.loads(line)
        except (json.JSONDecodeError, TypeError):
            return None

        event_type = data.get("type", "")

        if event_type == "diagnostic":
            diagnostic = data.get("diagnostic", {})
            summary = diagnostic.get("summary", "")
            detail = diagnostic.get("detail", "")
            if "state lock" in summary.lower() or "already locked" in detail.lower():
                if state_lock_flag is not None:
                    state_lock_flag[0] = True
            if diagnostics is not None and (
                diagnostic.get("severity") == DiagnosticSeverity.ERROR
            ):
                diagnostics.append(f"{summary}: {detail}" if detail else summary)
            return None

        if event_type not in _TF_UI_EVENT_TYPES:
            return None

        hook = data.get("hook", {})
        resource = hook.get("resource", {})
        addr = resource.get("addr", "unknown")
        action = hook.get("action", "unknown")
        timestamp_str = data.get("@timestamp", "")

        try:
            timestamp = datetime.fromisoformat(timestamp_str.replace("Z", "+00:00"))
        except (ValueError, AttributeError):
            timestamp = datetime.now(tz=timezone.utc)

        if event_type == "apply_start":
            message = f"{addr}: {action}..."
        elif event_type == "apply_complete":
            elapsed = hook.get("elapsed_seconds", 0)
            message = f"{addr}: {action} complete ({elapsed}s)"
        elif event_type == "apply_errored":
            message = f"{addr}: {action} errored"
        elif event_type == "change_summary":
            message = data.get("@message", "Apply complete.")
        else:
            message = data.get("@message", "")

        return ProgressEvent(
            source="terraform",
            event_type=event_type,
            message=message,
            timestamp=timestamp,
            metadata=data,
        )

    def _run_terraform_command(
        self,
        cmd: list[str],
        env: dict,
        reporter: ProgressReporter | None = None,
        timeout: int = TERRAFORM_APPLY_TIMEOUT,
    ) -> None:
        """Initialize and retry once if Terraform reports missing dependencies."""
        try:
            self._stream_terraform_command(cmd, env, reporter, timeout)
        except _TerraformInitRequired:
            LOG.info("Reinitializing Terraform plan %s", self.plan)
            self.init()
            self._stream_terraform_command(cmd, env, reporter, timeout)

    @staticmethod
    def _needs_init(stderr: str, diagnostics: list[str] | None = None) -> bool:
        summaries = {
            line.removeprefix("Error: ").strip()
            for line in stderr.splitlines()
            if line.startswith("Error: ")
        }
        summaries.update(
            diagnostic.partition(":")[0] for diagnostic in (diagnostics or [])
        )
        return bool(summaries) and summaries <= _TF_INIT_DIAGNOSTICS

    def _stream_terraform_command(
        self,
        cmd: list[str],
        env: dict,
        reporter: ProgressReporter | None = None,
        timeout: int = TERRAFORM_APPLY_TIMEOUT,
    ) -> None:
        """Run a terraform command with JSON streaming.

        Reads stdout line-by-line, parses JSON events, and reports them.
        Reads stderr in a separate thread to avoid pipe buffer deadlock.
        """
        LOG.debug("Running command %s with cwd: %s", " ".join(cmd), self.path)

        process = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            cwd=self.path,
            env=env,
        )

        stderr_lines: list[str] = []

        def _read_stderr():
            if process.stderr is not None:
                stderr_lines.append(process.stderr.read())

        stderr_thread = threading.Thread(target=_read_stderr, daemon=True)
        stderr_thread.start()

        state_lock_flag = [False]
        diagnostics: list[str] = []
        apply_started = False
        if process.stdout is None:
            raise TerraformException("stdout pipe not available")

        with contextlib.ExitStack() as stack:
            if reporter is not None and hasattr(reporter, "__enter__"):
                stack.enter_context(reporter)  # type: ignore[arg-type]
            for line in process.stdout:
                line = line.rstrip("\n")
                if not line:
                    continue
                event = self._parse_terraform_event(line, state_lock_flag, diagnostics)
                apply_started |= event is not None
                if event is not None and reporter is not None:
                    reporter.report(event)

        process.wait(timeout=timeout)
        stderr_thread.join(timeout=10)
        stderr_output = "".join(stderr_lines)

        LOG.debug("Command finished. returncode=%s", process.returncode)
        if stderr_output:
            LOG.debug("stderr: %s", stderr_output)

        if process.returncode != 0:
            self._raise_command_error(
                cmd, diagnostics, stderr_output, state_lock_flag[0], apply_started
            )

    def _raise_command_error(
        self,
        cmd: list[str],
        diagnostics: list[str],
        stderr: str,
        state_locked: bool,
        apply_started: bool,
    ) -> None:
        diagnostic_output = "\n".join(diagnostics)
        if state_locked or "remote state already locked" in stderr:
            message = f"terraform command failed (state locked): {' '.join(cmd)}"
            if diagnostic_output:
                message = f"{message}\n{diagnostic_output}"
            raise TerraformStateLockedException(message)
        message = f"terraform command failed: {' '.join(cmd)}"
        if diagnostic_output:
            message = f"{message}\n{diagnostic_output}"
        elif stderr:
            message = f"{message}\nstderr: {stderr}"
        if not apply_started and self._needs_init(stderr, diagnostics):
            raise _TerraformInitRequired(message)
        if diagnostic_output or stderr:
            LOG.error("Terraform diagnostics: %s", diagnostic_output or stderr)
        raise TerraformException(message)


class TerraformInitStep(BaseStep):
    """Initialize Terraform with required providers."""

    def __init__(self, tfhelper: TerraformHelper):
        super().__init__(
            "Initialize Terraform", "Initializing Terraform from provider mirror"
        )
        self.tfhelper = tfhelper

    def is_skip(self, context: StepContext) -> Result:
        """Determines if the step should be skipped or not.

        :return: ResultType.SKIPPED if the Step should be skipped,
                ResultType.COMPLETED or ResultType.FAILED otherwise
        """
        return Result(ResultType.COMPLETED)

    def run(self, context: StepContext) -> Result:
        """Initialise Terraform configuration from provider mirror,."""
        try:
            self.tfhelper.init()
            return Result(ResultType.COMPLETED)
        except TerraformException as e:
            return Result(ResultType.FAILED, str(e))
