# SPDX-FileCopyrightText: 2023 - Canonical Ltd
# SPDX-License-Identifier: Apache-2.0

import base64
import contextlib
import dataclasses
import functools
import ipaddress
import json
import logging
import os
import queue
import subprocess
import tempfile
import time
import typing
from collections.abc import Collection, Generator, Mapping
from pathlib import Path
from typing import (
    Callable,
    TypedDict,
    TypeVar,
)

import jubilant
import jubilant.statustypes
import pydantic
import tenacity
import yaml
from packaging import version
from snaphelpers import Snap

from sunbeam import utils
from sunbeam.clusterd.client import Client
from sunbeam.core.common import STATUS_NOT_READY, STATUS_READY, SunbeamException
from sunbeam.versions import JUJU_BASE, SUPPORTED_RELEASE_BASES

LOG = logging.getLogger(__name__)
CONTROLLER_MODEL = "admin/controller"
CONTROLLER_APPLICATION = "controller"
CONTROLLER = "sunbeam-controller"
JUJU_CONTROLLER_KEY = "JujuController"
ACCOUNT_FILE = "account.yaml"
OWNER_TAG_PREFIX = "user-"

MODEL_DELAY = 10

T = TypeVar("T")


class JujuException(SunbeamException):
    """Main juju exception, to be subclassed."""

    pass


class ControllerNotFoundException(JujuException):
    """Raised when controller is missing."""

    pass


class ControllerNotReachableException(JujuException):
    """Raised when controller is not reachable."""

    pass


class ModelNotFoundException(JujuException):
    """Raised when model is missing."""

    pass


class MachineNotFoundException(JujuException):
    """Raised when machine is missing from model."""

    pass


class JujuAccountNotFound(JujuException):
    """Raised when account in snap's user_data is missing."""

    pass


class ApplicationNotFoundException(JujuException):
    """Raised when application is missing from model."""

    pass


class UnitNotFoundException(JujuException):
    """Raised when unit is missing from model."""

    pass


class LeaderNotFoundException(JujuException):
    """Raised when no unit is designated as leader."""

    pass


class ActionFailedException(JujuException):
    """Raised when Juju run failed."""

    def __init__(self, action_result):
        self.action_result = action_result


class ExecFailedException(JujuException):
    """Raised when Juju exec failed."""


class CmdFailedException(JujuException):
    """Raised when Juju run cmd failed."""

    pass


class JujuWaitException(JujuException):
    """Raised for any errors during wait."""

    pass


class UnsupportedKubeconfigException(JujuException):
    """Raised when kubeconfig have unsupported config."""

    pass


class JujuSecretNotFound(JujuException):
    """Raised when secret is missing from model."""

    pass


class ChannelUpdate(TypedDict):
    """Channel Update step.

    Defines a channel that needs updating to and the expected
    state of the charm afterwards.

    channel: Channel to upgrade to
    expected_status: map of accepted statuses for "workload" and "agent"
    """

    channel: str
    expected_status: dict[str, list[str]]


class ApplicationStatusOverlay(TypedDict, total=False):
    """Per-application status override for wait_until_desired_status.

    All keys are optional. Only provided keys override the global defaults.
    """

    status: list[str] | None
    agent_status: list[str] | None
    units: list[str] | None
    workload_status_message: list[str] | None
    allow_zero_scale: bool


def application_scale(app: jubilant.statustypes.AppStatus) -> int | None:
    """Return the reported scale, or None for a Juju status-error."""
    # Jubilant leaves scale at zero when it cannot read an application's status.
    if app.app_status.current == "failed":
        return None
    return app.scale


@dataclasses.dataclass
class ApplicationReadiness:
    """Expected state of a workload changed by feature enablement."""

    status: Collection[str] = ("active",)
    agent_status: Collection[str] = ("idle",)
    units: int | None = None
    machines: Collection[str] | None = None
    principals: dict[str, int] = dataclasses.field(default_factory=dict)
    relations: dict[str, set[str]] = dataclasses.field(default_factory=dict)
    offer_relations: dict[str, str] = dataclasses.field(default_factory=dict)

    def pending(self, model_status: "jubilant.Status", app: str) -> list[str]:
        """Describe missing coverage or unsatisfied status without relation data."""
        application = model_status.apps.get(app)
        if application is None:
            return [f"{app}: application missing"]
        if application.app_status.current == "failed":
            return [f"{app}: status unavailable"]
        try:
            units = model_status.get_units(app)
        except KeyError:
            return [f"{app}: principal application missing"]

        pending = []
        expected = self.units
        if self.machines is not None:
            expected_machines = set(self.machines)
            expected = len(expected_machines)
            actual = {unit.machine for unit in units.values()}
            if actual != expected_machines:
                pending.append(
                    f"{app}: expected machines {sorted(expected_machines)}, "
                    f"observed {sorted(actual)}"
                )
        elif expected is None and model_status.model.type == "caas":
            # Feature-owned Kubernetes workloads must have at least one unit.
            expected = application.scale or 1

        if (expected is not None and len(units) != expected) or (
            expected is None and not units
        ):
            pending.append(
                f"{app}: expected {expected if expected is not None else 'at least 1'} "
                f"units, observed {len(units)}"
            )
        elif expected == 0 and not self.principals:
            # A zero-scale application still needs its requested relations.
            return self._pending_relations(model_status, app)

        pending.extend(self._pending_principals(model_status, app))
        if application.app_status.current not in self.status:
            pending.append(
                f"{app}: workload {application.app_status.current!r} "
                f"({application.app_status.message})"
            )
        for name, unit in units.items():
            if unit.workload_status.current not in self.status:
                pending.append(
                    f"{name}: workload {unit.workload_status.current!r} "
                    f"({unit.workload_status.message})"
                )
            if unit.juju_status.current not in self.agent_status:
                pending.append(
                    f"{name}: agent {unit.juju_status.current!r} "
                    f"({unit.juju_status.message})"
                )
        pending.extend(self._pending_relations(model_status, app))
        return pending

    def _pending_relations(
        self, model_status: "jubilant.Status", app: str
    ) -> list[str]:
        relations = model_status.apps[app].relations
        pending = []
        for endpoint, peers in self.relations.items():
            observed = {
                relation.related_app for relation in relations.get(endpoint, [])
            }
            for peer in sorted(peers - observed):
                pending.append(f"{app}:{endpoint}: relation to {peer} missing")

        controller_prefix = f"{model_status.model.controller}:"
        for endpoint, offer in self.offer_relations.items():
            # Canonical offers include the owner before the slash. An endpoint
            # suffix can only appear after that slash.
            _, _, model_offer = offer.partition("/")
            remote_endpoint = ""
            if ":" in model_offer:
                offer, _, remote_endpoint = offer.rpartition(":")
            expected = offer.removeprefix(controller_prefix)
            for relation in relations.get(endpoint, []):
                remote = model_status.app_endpoints.get(relation.related_app)
                if (
                    remote is None
                    or remote.url.removeprefix(controller_prefix) != expected
                ):
                    continue
                if not remote_endpoint or app in remote.relations.get(
                    remote_endpoint, []
                ):
                    break
            else:
                pending.append(
                    f"{app}:{endpoint}: relation to the configured offer missing"
                )
        return pending

    def _pending_principals(
        self, model_status: "jubilant.Status", app: str
    ) -> list[str]:
        """Check attachments under each live unit and detect missing principals."""
        pending = []
        for principal, minimum in self.principals.items():
            principal_app = model_status.apps.get(principal)
            if principal_app is None or principal_app.app_status.current == "failed":
                pending.append(f"{app}: principal {principal} unavailable")
                continue
            if len(principal_app.units) < minimum:
                pending.append(f"{app}: expected at least {minimum} {principal} units")
            if (
                principal_app.units
                and principal not in model_status.apps[app].subordinate_to
            ):
                pending.append(f"{app}: principal {principal} not registered")
            for name, unit in principal_app.units.items():
                attachments = sum(
                    sub.startswith(f"{app}/") for sub in unit.subordinates
                )
                if attachments != 1:
                    pending.append(
                        f"{app}: expected one subordinate under {name}, "
                        f"observed {attachments}"
                    )
        return pending


def build_pre_status_overlay(
    apps: list[str],
    pre_status: dict[str, str],
    base_overlay: dict[str, ApplicationStatusOverlay] | None = None,
) -> dict[str, ApplicationStatusOverlay]:
    """Build a per-app wait overlay that accepts pre-operation status OR active.

    For each app the accepted workload statuses are set to the union of the
    app's entry in *pre_status* (defaulting to "active"), "active", and any
    statuses already present in *base_overlay*.  This ensures that apps which
    were already in a non-active state (e.g. "blocked") before the operation
    are not held against an impossible condition, even for apps with special-
    case overlays (e.g. traefik, mysql).

    :param apps: Applications to build the overlay for.
    :param pre_status: Mapping of app-name → workload-status captured before
        the operation (e.g. from JujuHelper.snapshot_workload_status).
    :param base_overlay: Optional starting overlay; "status" entries are merged
        with the pre-refresh status rather than replaced.
    :returns: A per-application ApplicationStatusOverlay dict.
    """
    overlay: dict[str, ApplicationStatusOverlay] = dict(base_overlay or {})
    for app_name in apps:
        app_overlay = overlay.get(app_name, {})
        prior = pre_status.get(app_name, "active")
        existing_statuses = app_overlay.get("status") or ["active"]
        overlay[app_name] = {
            **app_overlay,
            "status": list(set(existing_statuses) | {prior, "active"}),
        }
    return overlay


class JujuAccount(pydantic.BaseModel):
    user: str
    password: str

    def to_dict(self):
        """Return self as dict."""
        return self.model_dump(by_alias=True)

    @classmethod
    def load(
        cls, data_location: Path, account_file: str = ACCOUNT_FILE
    ) -> "JujuAccount":
        """Load account from file."""
        data_file = data_location / account_file
        try:
            with data_file.open() as file:
                return JujuAccount(**yaml.safe_load(file))
        except FileNotFoundError as e:
            raise JujuAccountNotFound(
                "Juju user account not found, is node part of sunbeam "
                f"cluster yet? {data_file}"
            ) from e

    def write(self, data_location: Path, account_file: str = ACCOUNT_FILE):
        """Dump self to file."""
        data_file = data_location / account_file
        if not data_file.exists():
            data_file.touch()
        data_file.chmod(0o660)
        with data_file.open("w") as file:
            yaml.safe_dump(self.to_dict(), file)


class JujuController(pydantic.BaseModel):
    name: str
    api_endpoints: list[str]
    ca_cert: str
    is_external: bool

    def to_dict(self):
        """Return self as dict."""
        return self.model_dump(by_alias=True)

    @classmethod
    def load(cls, client: Client) -> "JujuController":
        """Load controller from clusterd."""
        controller = client.cluster.get_config(JUJU_CONTROLLER_KEY)
        return JujuController(**json.loads(controller))

    def write(self, client: Client):
        """Dump self to clusterd."""
        client.cluster.update_config(JUJU_CONTROLLER_KEY, json.dumps(self.to_dict()))


class JujuHelper:
    """Helper function to manage Juju apis through pylibjuju."""

    def __init__(self, controller: JujuController | None):
        if controller is None:
            raise ValueError("Controller cannot be None")
        self.controller: str = controller.name
        self._juju = jubilant.Juju()
        self._readiness_model_names: dict[str, str] = {}

    def cli(
        self,
        *args: str,
        include_controller: bool = True,
        json_format: bool = True,
        juju: "jubilant.Juju | None" = None,
        **kwargs,
    ):
        """Run juju cli command."""
        control_args: list[str] = []

        juju = juju or self._juju

        if include_controller:
            control_args.extend(("--controller", self.controller))
        if json_format:
            control_args.extend(("--format", "json"))
        args = (args[0],) + tuple(control_args) + args[1:]
        ret = juju.cli(*args, **kwargs)
        if json_format:
            try:
                return json.loads(ret)
            except json.JSONDecodeError as e:
                raise CmdFailedException(f"Failed to parse JSON output: {e}") from e
        return ret

    @contextlib.contextmanager
    def _model(self, model: str) -> Generator["jubilant.Juju"]:
        """Context manager to set model for juju commands."""
        _model = self.get_model(model)["name"]  # ensure model is long name
        if self.controller:
            _model = f"{self.controller}:{_model}"
        old_model = self._juju.model
        self._juju.model = _model
        try:
            yield self._juju
        finally:
            self._juju.model = old_model

    def get_clouds(self) -> dict:
        """Return clouds available on controller."""
        return typing.cast(dict, self.cli("clouds", include_model=False))

    def models(self) -> list[dict]:
        """Return list of models on controller."""
        try:
            models: dict = self.cli("models", "--all", include_model=False)
        except jubilant.CLIError as e:
            raise JujuException(e.stderr)
        return models.get("models", [])

    @functools.cache
    def get_model(self, model: str) -> "dict":
        """Fetch model.

        :model: Name of the model
        """
        for m in self.models():
            if model in (m["short-name"], m["name"], m["model-uuid"]):
                return m
        raise ModelNotFoundException(f"Model {model!r} not found")

    def model_exists(self, model: str) -> bool:
        """Check if model exists.

        :model: Name of the model
        """
        try:
            self.get_model(model)
        except JujuException:
            return False
        return True

    def add_model(
        self,
        model: str,
        cloud: str | None = None,
        credential: str | None = None,
        config: dict | None = None,
    ):
        """Add a model.

        :model: Name of the model
        :cloud: Name of the cloud
        :credential: Name of the credential
        :config: model configuration
        """
        self._juju.add_model(model, cloud=cloud, credential=credential, config=config)

    def destroy_model(
        self, model: str, destroy_storage: bool = False, force: bool = False
    ):
        """Destroy model.

        :model: Name of the model
        :destroy_storage: Whether to destroy storage
        :force: Whether to force destroy the model
        """
        try:
            _model = self.get_model(model)
            self._juju.destroy_model(
                _model["name"], destroy_storage=destroy_storage, force=force
            )
        except ModelNotFoundException:
            LOG.debug("Model %s not found", model)

    def integrate(
        self,
        model: str,
        provider: str,
        requirer: str,
        relation: str,
    ):
        """Integrate two applications.

        Does not support different relation names on provider and requirer.

        :model: Name of the model
        :provider: Name of the application providing the relation
        :requirer: Name of the application requiring the relation
        :relation: Name of the relation
        """
        with self._model(model) as juju:
            status = juju.status()
            if requirer not in status.apps:
                raise ApplicationNotFoundException(
                    f"Application {requirer!r} is missing from model {model!r}"
                )
            if provider not in status.apps:
                raise ApplicationNotFoundException(
                    f"Application {provider!r} is missing from model {model!r}"
                )
            juju.integrate(provider + ":" + relation, requirer + ":" + relation)

    def are_integrated(
        self, model: str, provider: str, requirer: str, relation: str
    ) -> bool:
        """Check if two applications are integrated.

        Only check using the relation name on the provider side.

        :model: Name of the model of the providing app
        :provider: Name of the application providing the relation
        :requirer: Name of the application requiring the relation
        :relation: Name of the relation
        """
        app = self.get_application(provider, model)
        relations = app.relations.get(relation)
        if not relations:
            return False
        for rel in relations:
            if rel.related_app == requirer:
                return True

        return False

    def get_model_name_with_owner(self, model: str) -> str:
        """Get juju model full name along with owner."""
        return self.get_model(model)["name"]

    def get_model_uuid(self, model: str) -> str:
        """Get juju model UUID."""
        return self.get_model(model)["model-uuid"]

    def get_model_short_name(self, model: str) -> str:
        """Get juju model short name."""
        return self.get_model(model)["short-name"]

    def get_model_owner(self, model: str) -> str:
        """Get juju model owner."""
        return self.get_model(model)["owner"]

    @tenacity.retry(
        retry=tenacity.retry_if_exception_type(ControllerNotReachableException),
        wait=tenacity.wait_exponential(multiplier=1, min=4, max=10),
        stop=tenacity.stop_after_attempt(8),
    )
    def get_model_status(self, model: str) -> "jubilant.Status":
        """Get juju filtered status."""
        with self._model(model) as juju:
            try:
                return juju.status()
            except jubilant.CLIError as e:
                if "not found" in e.stderr:
                    raise ModelNotFoundException(f"Model {model!r} not found")
                if "connection is shut down" in e.stderr:
                    raise ControllerNotReachableException(
                        f"Controller {self.controller!r} is not reachable, "
                    ) from e
                raise JujuException(e.stderr)

    def get_application_names(self, model: str) -> list[str]:
        """Get Application names in the model.

        :model: Name of the model
        """
        return list(self.get_model_status(model).apps.keys())

    def snapshot_workload_status(self, model: str, apps: list[str]) -> dict[str, str]:
        """Return the current workload status for each of the given apps.

        Queries the model once and extracts app_status.current for every app
        that is present.  Raises on model connectivity errors; callers that
        want graceful degradation should catch exceptions themselves.

        :param model: Name of the Juju model.
        :param apps: Application names to snapshot.
        :returns: Mapping of app-name → workload-status string.
        """
        result: dict[str, str] = {}
        model_status = self.get_model_status(model)
        for app_name in apps:
            app_info = model_status.apps.get(app_name)
            if app_info:
                result[app_name] = app_info.app_status.current
        return result

    def get_application(
        self, name: str, model: str
    ) -> "jubilant.statustypes.AppStatus":
        """Fetch application in model.

        :name: Application name
        :model: Name of the model where the application is located
        """
        application = self.get_model_status(model).apps.get(name)
        if application is None:
            raise ApplicationNotFoundException(
                f"Application missing from model: {model!r}"
            )
        return application

    def get_machines(
        self, model: str
    ) -> "dict[str, jubilant.statustypes.MachineStatus]":
        """Fetch machines in model.

        :model: Name of the model where the machines are located
        """
        return self.get_model_status(model).machines

    def get_deployment_charm_base(
        self,
        machine_model: str,
        application: str,
        *,
        application_model: str | None = None,
        machine_ids: Collection[str] | None = None,
    ) -> str:
        """Keep an existing app's base or select the target machines' Ubuntu base."""
        try:
            app = self.get_application(application, application_model or machine_model)
        except (ApplicationNotFoundException, ModelNotFoundException):
            app = None
        if app is not None and app.base:
            return f"{app.base.name}@{app.base.channel}"

        machines = self.get_machines(machine_model)
        selected = set(map(str, machine_ids or []))
        if app is not None and (application_model or machine_model) == machine_model:
            # Prefer machines already hosting the application on reapply.
            placed = {unit.machine for unit in app.units.values() if unit.machine}
            selected = placed or selected
        selected = selected or set(machines)
        bases = {
            f"{machine.base.name}@{machine.base.channel}"
            for machine_id, machine in machines.items()
            if machine_id in selected and machine.base
        }
        if len(bases) > 1:
            raise JujuException(
                f"Cannot choose one charm base for {application}: "
                f"{', '.join(sorted(bases))}"
            )
        if app is not None and (
            not bases
            or any(
                machine_id not in machines or not machines[machine_id].base
                for machine_id in selected
            )
        ):
            raise JujuException(
                f"Cannot determine the deployed charm base for {application} in "
                f"{application_model or machine_model}: Juju did not report "
                "the application base or all target machine bases"
            )
        base = next(iter(bases), JUJU_BASE)
        if base not in SUPPORTED_RELEASE_BASES.values():
            raise JujuException(f"Unsupported machine base {base!r} for {application}")
        return base

    def get_machine_interfaces(
        self, model: str, machine: str
    ) -> dict[str, "jubilant.statustypes.NetworkInterface"]:
        """Fetch machine interfaces.

        :model: Name of the model where the machine is located
        :machine: id of the machine
        """
        machines = self.get_machines(model)
        machine_status = machines.get(machine)
        if machine_status is None:
            raise MachineNotFoundException(
                f"Machine {machine!r} is missing from model {model!r}"
            )
        return machine_status.network_interfaces

    def set_model_config(self, model: str, config: dict) -> None:
        """Set model config for the given model."""
        with self._model(model) as juju:
            juju.model_config(config)

    def deploy(
        self,
        name: str,
        charm: str,
        model: str,
        num_units: int = 1,
        channel: str | None = None,
        revision: int | None = None,
        to: list[str] | None = None,
        config: dict | None = None,
        base: str = JUJU_BASE,
        *,
        subordinate: bool = False,
    ):
        """Deploy an application.

        :subordinate: Deploy a subordinate charm. Juju creates its units when it
            is integrated with a principal, and rejects any unit count or
            placement for it: ``--num-units 0`` fails with "must be a positive
            integer", and any explicit ``--num-units``/``--to`` fails with
            "cannot use --num-units or --to with subordinate application". The
            deploy command is therefore sent with neither flag.
        """
        if subordinate:
            if to or num_units != 1:
                raise ValueError(
                    f"Subordinate application {name!r} cannot be deployed with"
                    " units or placement"
                )
            # jubilant only emits --num-units when the value is not 1.
            num_units = 1
        with self._model(model) as juju:
            juju.deploy(
                charm,
                app=name,
                channel=channel,
                revision=revision,
                config=config,
                num_units=num_units,
                base=base,
                to=to,
            )

    def remove_application(
        self, *name: str, model: str, destroy_storage: bool = False, force: bool = False
    ) -> None:
        """Destroy application in model."""
        with self._model(model) as juju:
            juju.remove_application(*name, destroy_storage=destroy_storage, force=force)

    def add_machine(
        self,
        name: str,
        model: str,
        base: str = JUJU_BASE,
        constraints: list[str] | None = None,
    ) -> str:
        """Add machine to model.

        Workaround for https://github.com/juju/python-libjuju/issues/1229
        """
        with self._model(model) as juju:
            cmd = ["add-machine", "--base", base]
            if constraints:
                cmd.extend(["--constraints", " ".join(constraints)])
            cmd.append(name)
            output, stderr = juju._cli(*cmd)
            machine_id = stderr.strip().split(" ")[-1]
            LOG.debug("Added new machine %s", machine_id)
            return machine_id

    def get_unit(self, name: str, model: str) -> "jubilant.statustypes.UnitStatus":
        """Fetch an application's unit in model.

        :name: Name of the unit to wait for, name format is application/id
        :model: Name of the model where the unit is located
        """
        self._validate_unit(name)
        status = self.get_model_status(model)  # Ensure model exists
        app = status.apps.get(name.split("/")[0])
        if app is None:
            raise ApplicationNotFoundException(
                f"Application {name!r} is missing from model {model!r}"
            )
        unit = app.units.get(name)

        if unit is None:
            raise UnitNotFoundException(
                f"Unit {name!r} is missing from model {model!r}"
            )
        return unit

    def get_unit_from_machine(
        self, application: str, machine_id: str, model: str
    ) -> str:
        """Fetch a application's unit in model on a specific machine.

        :application: application name of the unit to look for
        :machine_id: Id of machine unit is on
        :model: Name of the model where the unit is located
        """
        app = self.get_application(application, model)
        unit = None
        for name, u in app.units.items():
            if machine_id == u.machine:
                unit = name
        if unit is None:
            raise UnitNotFoundException(
                f"Unit for application {application!r} on machine {machine_id!r} "
                f"is missing from model {model!r}"
            )
        return unit

    def _validate_unit(self, unit: str):
        """Validate unit name."""
        parts = unit.split("/")
        if len(parts) != 2:
            raise ValueError(
                f"Name {unit!r} has invalid format, "
                "should be a valid unit of format application/id"
            )

    def add_unit(
        self,
        model: str,
        application: str,
        machines: list[str],
    ) -> list[str]:
        """Add unit to application placed on a machine.

        :model: Name of the model where the application is located
        :name: Application name
        :machines: Machine ID to place the unit on
        """
        if not machines:
            raise ValueError("Machine cannot be empty")
        num_units = len(machines)

        old_app = self.get_application(application, model)
        with self._model(model) as juju:
            juju.add_unit(application, num_units=num_units, to=machines)
        new_app = self.get_application(application, model)

        # note(gboutry): Since Jubilant, we don't know which unit was added
        # by the call
        # Diff the previous application units status
        # Also match on the machine ID in case of multiple nodes
        # joining in local mode
        new_units = []
        for unit, unit_stat in new_app.units.items():
            if unit not in old_app.units and unit_stat.machine in machines:
                LOG.debug(
                    "Added new unit %s for application %s on machine %s",
                    unit,
                    application,
                    unit_stat.machine,
                )
                new_units.append(unit)
        if len(new_units) != num_units:
            raise JujuException(
                f"Failed to add {num_units} units "
                f"to application {application!r} in model "
                f"{model!r}, only {len(new_units)} were added"
            )
        return new_units

    def remove_unit(self, name: str, unit: str, model: str):
        """Remove unit from application.

        :name: Application name
        :unit: Unit tag
        :model: Name of the model where the application is located
        """
        self._validate_unit(unit)
        with self._model(model) as juju:
            juju.remove_unit(unit)

    def show_unit(self, model: str, unit_name: str) -> dict:
        """Show information about a unit.

        :model: Name of the model
        :unit_name: Name of the unit
        """
        with self._model(model) as juju:
            try:
                unit_data = juju.cli("show-unit", "--format", "json", unit_name)
            except jubilant.CLIError as e:
                if "not found" in e.stderr:
                    raise UnitNotFoundException(f"Unit {unit_name!r} not found") from e
                raise JujuException(
                    f"Failed to get unit {unit_name!r} from model {model!r}"
                ) from e
        return json.loads(unit_data)[unit_name]

    def scale_application(self, model: str, application: str, scale: int) -> None:
        """Scale application to the desired number of k8s application units.

        :model: Name of the model where the application is located
        :application: Application name
        :scale: Desired scale for the application
        """
        with self._model(model) as juju:
            try:
                juju.cli("scale-application", application, str(scale))
            except jubilant.CLIError as e:
                raise JujuException(
                    f"Failed to scale app {application!r} in model {model!r} "
                    f"to {scale}: {e.stderr}"
                ) from e

    def _get_leader_unit(
        self, name: str, model: str
    ) -> tuple[str, "jubilant.statustypes.UnitStatus"]:
        """Get leader unit.

        :name: Application name
        :model: Model object
        :returns: Leader Unit name and object
        :raises: LeaderNotFoundException if no leader is found
        """
        application = self.get_application(name, model)

        for unit, status in application.units.items():
            if status.leader:
                return unit, status

        raise LeaderNotFoundException(
            f"Leader for application {name!r} is missing from model {model!r}"
        )

    def get_leader_unit(self, name: str, model: str) -> str:
        """Get leader unit.

        :name: Application name
        :model: Name of the model where the application is located
        :returns: Unit name
        """
        return self._get_leader_unit(name, model)[0]

    def get_leader_unit_machine(self, name: str, model: str) -> str:
        """Get leader unit machine id.

        :name: Application name
        :model: Name of the model where the application is located
        :returns: Machine entity id
        """
        return self._get_leader_unit(name, model)[1].machine

    def run_cmd_on_machine_unit_payload(
        self,
        name: str,
        model: str,
        cmd: str,
        timeout: int | None = None,
    ) -> "jubilant.Task":
        """Run a shell command on a machine unit.

        :name: unit name
        :model: Name of the model where the application is located
        :cmd: Command to run
        :timeout: Timeout in seconds
        :returns: Command results
        :raises: ExecFailedException if command execution fails
        """
        with self._model(model) as juju:
            try:
                task = juju.exec(cmd, unit=name, wait=timeout)
            except (
                jubilant.TaskError,
                jubilant.CLIError,
                TimeoutError,
                ValueError,
            ) as e:
                raise ExecFailedException(
                    f"Failed to run command {cmd!r} on unit"
                    f" {name!r} in model {model!r}: {e}"
                ) from e
        return task

    def run_cmd_on_unit_payload(
        self,
        name: str,
        model: str,
        cmd: str,
        container: str,
        env: dict[str, str] | None = None,
        timeout: int | None = None,
    ) -> dict:
        """Run a shell command on an unit's payload container.

        Returns action results irrespective of the return-code
        in action results.

        :name: unit name
        :model: Name of the model where the application is located
        :cmd: Command to run
        :env: Environment variables to set for the pebble command
        :container: Name of the payload container to run on
        :timeout: Timeout in seconds
        :returns: Command results

        Command execution failures are part of the results with
        return-code, stdout, stderr.
        """
        self._validate_unit(name)
        args: list[str] = []

        args.extend(("exec", "--format", "json", "--unit", name))

        if timeout:
            args.extend(("--wait", f"{timeout}s"))
        args.append("--")
        pebble_socket = f"PEBBLE_SOCKET=/charm/containers/{container}/pebble.socket"
        pebble_path = "/charm/bin/pebble"
        args.extend(("env", pebble_socket, pebble_path, "exec"))
        if env:
            args.extend(f"--env={k}={v}" for k, v in env.items())

        stderr = ""
        with self._model(model) as juju:
            try:
                stdout, _ = juju._cli(*args, "--", *(cmd.split()), log=False)
            except jubilant.CLIError as e:
                stdout, stderr = e.stdout, e.stderr or ""
        try:
            return json.loads(stdout)[name]["results"]
        except (json.JSONDecodeError, KeyError, TypeError) as e:
            raise ExecFailedException(
                f"Failed to parse command result for unit {name!r}: "
                f"{stderr.strip() or e}"
            ) from e

    def run_action(
        self,
        name: str,
        model: str,
        action_name: str,
        action_params: dict | None = None,
        timeout: int | None = None,
    ) -> dict:
        """Run action and return the response.

        :name: Unit name
        :model: Name of the model where the application is located
        :action: Action name
        :action_params: Arguments to action
        :timeout: Timeout in seconds
        :returns: Action results
        :raises: UnitNotFoundException, ActionFailedException,
                 Exception when action not defined
        """
        if timeout is None:
            timeout = 1800
        with self._model(model) as juju:
            try:
                task = juju.run(name, action_name, action_params, wait=timeout)
            except jubilant.CLIError as e:
                raise ActionFailedException(str(e))
        if not task.success:
            raise ActionFailedException(str(task))
        return task.results

    def get_application_endpoints(
        self, applications: list[str], model: str
    ) -> dict[str, set[str]]:
        """Return declared endpoint names, including those with no relation."""
        with self._model(model) as juju:
            try:
                details = self.cli(
                    "show-application",
                    *applications,
                    include_controller=False,
                    juju=juju,
                )
            except jubilant.CLIError as error:
                raise JujuException(str(error)) from error
        return {
            name: set(info.get("endpoint-bindings", {}))
            for name, info in details.items()
        }

    def get_application_actions(self, application: str, model: str) -> list[str]:
        """Return action names available for an application in a model."""
        with self._model(model) as juju:
            try:
                actions = self.cli(
                    "actions",
                    application,
                    include_controller=False,
                    juju=juju,
                )
            except jubilant.CLIError as e:
                raise JujuException(str(e)) from e

        if not isinstance(actions, dict):
            return []
        return sorted(actions.keys())

    def add_secret(self, model: str, name: str, data: dict, info: str) -> str:
        """Add secret to the model.

        :model: Name of the model.
        :name: Name of the secret.
        :data: Content to save in the secret.
        ":info: Information about the secret, e.g. "password for db".
        """
        with self._model(model) as juju:
            return juju.add_secret(name, data, info=info).unique_identifier

    def update_secret(self, model: str, name: str, data: dict) -> None:
        """Update secret content in the model.

        :model: Name of the model.
        :name: Name of the secret.
        :data: New content for the secret.
        """
        with self._model(model) as juju:
            juju.update_secret(name, data)

    def grant_secret(self, model: str, name: str, application: str):
        """Grant secret access to application.

        :model: Name of the model.
        :name: Name of the secret.
        :application: Name of the application.
        """
        with self._model(model) as juju:
            try:
                juju.cli("grant-secret", name, application)
            except jubilant.CLIError as e:
                raise JujuException(
                    f"Failed to grant secret {name!r} to application {application!r} "
                    f"in model {model!r}: {e.stderr}"
                ) from e

    def get_secret(self, model: str, secret_id: str) -> dict:
        """Get secret from model.

        :model: Name of the model
        :secret_id: Secret ID
        """
        with self._model(model) as juju:
            try:
                secrets: dict = json.loads(
                    juju.cli("show-secret", "--format", "json", "--reveal", secret_id)
                )
            except jubilant.CLIError as e:
                if "not found" in e.stderr:
                    raise JujuSecretNotFound(f"Secret {secret_id!r} not found") from e
                raise JujuException(
                    f"Failed to get secret {secret_id!r} from model {model!r}"
                ) from e
        return list(secrets.values())[0]["content"]["Data"]

    def get_secret_by_name(self, model: str, secret_name: str) -> dict:
        """Get secret from model.

        :model: Name of the model
        :secret_name: Secret Name
        """
        return self.get_secret(model, secret_name)

    def get_secret_id(self, model: str, secret_name: str) -> str:
        """Get secret uri from the secret name.

        :model: Name of the model
        : secret_name: Secret Name
        """
        secret = self.show_secret(model, secret_name)
        return secret.uri.unique_identifier

    def show_secret(self, model: str, secret_name: str) -> jubilant.Secret:
        """Show secret from the secret name.

        :model: Name of the model
        :secret_name: Secret Name
        """
        with self._model(model) as juju:
            try:
                return juju.show_secret(secret_name)
            except jubilant.CLIError as e:
                if "not found" in e.stderr:
                    raise JujuSecretNotFound(f"Secret {secret_name!r} not found") from e
                raise JujuException(
                    f"Failed to get secret {secret_name!r} from model {model!r}"
                ) from e

    def secret_exists(self, model: str, name: str) -> bool:
        """Returns whether the given secret exists in the model.

        :model: Name of the model
        :name: Secret Name
        """
        try:
            self.get_secret(model, name)
        except JujuSecretNotFound:
            return False

        return True

    def remove_secret(self, model: str, name: str):
        """Remove secret in the model.

        :model: Name of the model.
        :name: Name of the secret.
        """
        with self._model(model) as juju:
            try:
                juju.cli("remove-secret", name)
            except jubilant.CLIError as e:
                raise JujuException(
                    f"Failed to remove secret {name!r} from model {model!r}"
                ) from e

    def get_app_config(self, app: str, model: str) -> Mapping:
        """Get the config vaule for an application.

        :app: Name of the application.
        :model: Name of the model.
        """
        with self._model(model) as juju:
            try:
                config_value: Mapping = juju.config(app)
            except jubilant.CLIError as e:
                if "not found" in e.stderr:
                    raise ApplicationNotFoundException(f"App {app!r} not found") from e
                raise JujuException(
                    f"Failed to get config from application {app!r}"
                ) from e
        return config_value

    def set_app_config(self, app: str, model: str, config: dict) -> None:
        """Set charm config for an application.

        The values are sent as YAML on stdin (`juju config <app> --file -`),
        not as command-line arguments, so they don't show in the process
        list or in jubilant's command log.

        :app: Name of the application.
        :model: Name of the model.
        :config: Dictionary of config key-value pairs to set.
        """
        with self._model(model) as juju:
            try:
                juju.cli(
                    "config", app, "--file", "-", stdin=yaml.safe_dump({app: config})
                )
            except jubilant.CLIError as e:
                if "not found" in e.stderr:
                    raise ApplicationNotFoundException(f"App {app!r} not found") from e
                raise JujuException(
                    f"Failed to set config on application {app!r} in model {model!r}"
                ) from e

    def reset_app_config(self, app: str, model: str, keys: list[str]) -> None:
        """Reset charm config keys of an application to their defaults.

        :app: Name of the application.
        :model: Name of the model.
        :keys: Config keys to reset.
        """
        if not keys:
            return
        with self._model(model) as juju:
            try:
                juju.cli("config", app, "--reset", ",".join(keys))
            except jubilant.CLIError as e:
                if "not found" in e.stderr:
                    raise ApplicationNotFoundException(f"App {app!r} not found") from e
                raise JujuException(
                    f"Failed to reset config on application {app!r} in model {model!r}"
                ) from e

    def _generate_juju_credential(self, user: dict) -> dict:
        """Generate juju credential object from kubeconfig user."""
        if "token" in user:
            cred = {
                "auth-type": "oauth2",
                "Token": user["token"],
            }
        elif "client-certificate-data" in user and "client-key-data" in user:
            client_certificate_data = base64.b64decode(
                user["client-certificate-data"]
            ).decode("utf-8")
            client_key_data = base64.b64decode(user["client-key-data"]).decode("utf-8")
            cred = {
                "auth-type": "clientcertificate",
                "ClientCertificateData": client_certificate_data,
                "ClientKeyData": client_key_data,
            }
        else:
            LOG.error("No credentials found for user in config")
            raise UnsupportedKubeconfigException(
                "Unsupported user credentials, only OAuth token and ClientCertificate "
                "are supported"
            )

        return cred

    def add_k8s_cloud(self, cloud_name: str, credential_name: str, kubeconfig: dict):
        """Add k8s cloud to controller."""
        contexts = {v["name"]: v["context"] for v in kubeconfig["contexts"]}
        clusters = {v["name"]: v["cluster"] for v in kubeconfig["clusters"]}
        users = {v["name"]: v["user"] for v in kubeconfig["users"]}

        # TODO(gboutry): parse context with lightkube for better handling
        ctx = contexts.get(kubeconfig.get("current-context", {}), {})
        cluster = clusters.get(ctx.get("cluster", {}), {})
        user = users.get(ctx.get("user"), {})

        if user is None:
            raise UnsupportedKubeconfigException(
                "No user found in current kubeconfig context, cannot add credential"
            )

        ep = cluster["server"]
        ca_cert = base64.b64decode(cluster["certificate-authority-data"]).decode(
            "utf-8"
        )

        cloud = {
            "auth-types": ["oauth2", "clientcertificate"],
            "ca-certificates": [ca_cert],
            "endpoint": ep,
            "host-cloud-region": "k8s/localhost",
            "regions": {
                "localhost": {
                    "endpoint": ep,
                }
            },
            "type": "kubernetes",
        }
        with tempfile.NamedTemporaryFile(mode="w", suffix=".yaml") as cloud_file:
            cloud_file.write(yaml.safe_dump({"clouds": {cloud_name: cloud}}))
            cloud_file.flush()
            self.cli(
                "add-cloud",
                cloud_name,
                "-f",
                cloud_file.name,
                include_model=False,
                json_format=False,
            )

        cred = self._generate_juju_credential(user)

        with tempfile.NamedTemporaryFile(mode="w", suffix=".yaml") as cred_file:
            cred_file.write(
                yaml.safe_dump({"credentials": {cloud_name: {credential_name: cred}}})
            )
            cred_file.flush()
            self.cli(
                "add-credential",
                cloud_name,
                "-f",
                cred_file.name,
                include_model=False,
                json_format=False,
            )

    def update_k8s_cloud(self, cloud_name: str, kubeconfig: dict):
        """Update K8S cloud endpoint."""
        contexts = {v["name"]: v["context"] for v in kubeconfig["contexts"]}
        clusters = {v["name"]: v["cluster"] for v in kubeconfig["clusters"]}

        ctx = contexts.get(kubeconfig.get("current-context", {}), {})
        cluster = clusters.get(ctx.get("cluster", {}), {})

        ep = cluster["server"]
        ca_cert = base64.b64decode(cluster["certificate-authority-data"]).decode(
            "utf-8"
        )

        clouds = {
            cloud_name: {
                "type": "kubernetes",
                "auth-types": ["oauth2", "clientcertificate"],
                "ca_certificates": [ca_cert],
                "endpoint": ep,
                "host_cloud_region": "k8s/localhost",
                "regions": {
                    "localhost": {
                        "endpoint": ep,
                    }
                },
            }
        }
        with tempfile.NamedTemporaryFile(mode="w", suffix=".yaml") as cloud_file:
            cloud_file.write(yaml.safe_dump(clouds))
            cloud_file.flush()
            self.cli(
                "update-cloud",
                cloud_name,
                "-f",
                cloud_file.name,
                include_model=False,
                json_format=False,
            )

    def add_k8s_credential(
        self, cloud_name: str, credential_name: str, kubeconfig: dict
    ):
        """Add K8S Credential to controller."""
        contexts = {v["name"]: v["context"] for v in kubeconfig["contexts"]}
        users = {v["name"]: v["user"] for v in kubeconfig["users"]}
        ctx = contexts.get(kubeconfig.get("current-context"), {})
        user = users.get(ctx.get("user"), {})

        if user is None:
            raise UnsupportedKubeconfigException(
                "No user found in current kubeconfig context, cannot add credential"
            )
        cred = self._generate_juju_credential(user)

        with tempfile.NamedTemporaryFile(mode="w", suffix=".yaml") as cred_file:
            cred_file.write(
                yaml.safe_dump({"credentials": {cloud_name: {credential_name: cred}}})
            )
            cred_file.flush()
            self.cli(
                "add-credential",
                cloud_name,
                "-f",
                cred_file.name,
                include_model=False,
                json_format=False,
            )

    def _wait(
        self,
        ready: Callable[["jubilant.statustypes.Status"], bool],
        juju: "jubilant.Juju",
        *,
        error: Callable[["jubilant.statustypes.Status"], bool] | None = None,
        delay: float = 1.0,
        timeout: float | None = None,
        successes: int = 3,
    ):
        """Retry status until ready or timeout.

        Juju CLI can lose connection to the controller, especially in local mode
        embedded controller, while joining multiple nodes at the same time.
        """
        if timeout is None:
            timeout = 300
        start = time.monotonic()

        while (time.monotonic() - start) < timeout:
            time_elapsed = time.monotonic() - start
            try:
                juju.wait(
                    ready,
                    error=error,
                    delay=delay,
                    timeout=timeout - time_elapsed,
                    successes=successes,
                )
                break
            except jubilant.CLIError as e:
                LOG.error("Error occurred while waiting: %r", e)
        else:
            raise TimeoutError(
                f"Timed out after {timeout} seconds while waiting for status"
            )

    def wait_application_ready(
        self,
        name: str,
        model: str,
        accepted_status: list[str] | None = None,
        timeout: int | None = None,
    ):
        """Block execution until application is ready.

        The function early exits if the application is missing from the model.

        :name: Name of the application to wait for
        :model: Name of the model where the application is located
        :accepted status: List of status acceptable to exit the waiting loop, default:
            ["active"]
        :timeout: Waiting timeout in seconds
        """
        if accepted_status is None:
            accepted_status = ["active"]

        def _ready_callback(status: "jubilant.statustypes.Status") -> bool:
            app = status.apps[name]
            return app.app_status.current in accepted_status

        with self._model(model) as juju:
            app = juju.status().apps.get(name)
            if not app:
                return
            LOG.debug("Application %r is in status: %r", name, app.app_status.current)
            LOG.debug(
                "Waiting for app status %r to be %r",
                app.app_status.current,
                accepted_status,
            )
            self._wait(_ready_callback, juju, delay=MODEL_DELAY, timeout=timeout)

    def wait_app_endpoint_gone(
        self,
        names: list[str],
        model: str,
        timeout: int | None = None,
    ):
        """Block execution until an application endpoint is gone.

        This function can be used to wait for an application endpoint to be
        removed when a SAAS app is removed from a model. When removing a SAAS,
        if there are any integration to it, it might take a while for those
        relations to be removed, in which time the application endpoint may
        still be present in the model.

        :names: List of application endpoints to wait for to dissapear
        :model: Name of the model where the application endpoint is located
        :timeout: Waiting timeout in seconds
        """
        name_set = set(names)

        def _gone(status: "jubilant.statustypes.Status") -> bool:
            """Check if applications are gone."""
            return len(name_set.intersection(status.app_endpoints)) == 0

        with self._model(model) as juju:
            self._wait(_gone, juju, delay=MODEL_DELAY, timeout=timeout)

    def wait_application_gone(
        self,
        names: list[str],
        model: str,
        timeout: int | None = None,
    ):
        """Block execution until application is gone.

        :names: List of application to wait for departure
        :model: Name of the model where the application is located
        :timeout: Waiting timeout in seconds
        """
        name_set = set(names)

        def _gone(status: "jubilant.statustypes.Status") -> bool:
            """Check if applications are gone."""
            return len(name_set.intersection(status.apps)) == 0

        with self._model(model) as juju:
            self._wait(_gone, juju, delay=MODEL_DELAY, timeout=timeout)

    def wait_model_gone(
        self,
        model: str,
        timeout: int | None = None,
    ):
        """Block execution until model is gone.

        :model: Name of the model
        :timeout: Waiting timeout in seconds
        """
        if timeout is None:
            timeout = 60 * 15

        start = time.monotonic()
        while self.model_exists(model):
            if time.monotonic() - start > timeout:
                raise TimeoutError(
                    f"Timed out while waiting for model {model!r} to be gone"
                )
            time.sleep(MODEL_DELAY)

    def wait_units_gone(
        self,
        names: typing.Sequence[str],
        model: str,
        timeout: int | None = None,
    ):
        """Block execution until units are gone.

        :names: List of units to wait for departure
        :model: Name of the model where the units are located
        :timeout: Waiting timeout in seconds
        """
        app_units: dict[str, list[str]] = {}
        for name in names:
            app_units.setdefault(name.split("/")[0], []).append(name)

        def _unit_gones(
            status: "jubilant.statustypes.Status",
        ) -> bool:
            """Check if units are gone."""
            for app, units in app_units.items():
                if app not in status.apps:
                    continue
                name_set = set(units)
                if len(name_set.intersection(status.apps[app].units)) > 0:
                    return False
            return True

        with self._model(model) as juju:
            self._wait(_unit_gones, juju, delay=MODEL_DELAY, timeout=timeout)

    def wait_all_machines_deployed(self, model: str, timeout: int | None = None):
        """Block execution until all machines in model are deployed.

        :model: Name of the model to wait for readiness
        :timeout: Waiting timeout in seconds
        """

        def _machines_deployed(status: "jubilant.statustypes.Status") -> bool:
            """Computes readiness for machine."""
            for machine in status.machines.values():
                if machine.machine_status.message != "Deployed":
                    return False
            return True

        with self._model(model) as juju:
            self._wait(
                _machines_deployed,
                juju,
                delay=MODEL_DELAY,
                timeout=timeout,
            )

    def wait_until_active(
        self,
        model: str,
        apps: list[str] | None = None,
        timeout: int = 10 * 60,
        queue: queue.Queue | None = None,
        overlay: dict[str, ApplicationStatusOverlay] | None = None,
    ) -> None:
        """Wait for all agents in model to reach idle status.

        :model: Name of the model to wait for readiness
        :apps: Name of the appplication to wait for, if None, wait for all apps
        :timeout: Waiting timeout in seconds
        :queue: Queue to put application names in when they are ready, optional, must
            be sized for the number of applications
        :overlay: Per-application status overrides.
        """
        with self._model(model) as juju:
            if apps is None:
                apps = list(juju.status().apps.keys())
            self.wait_until_desired_status(
                model,
                apps,
                status=["active"],
                timeout=timeout,
                queue=queue,
                overlay=overlay,
            )

    @staticmethod
    def _is_desired_status_achieved(
        application_status: "jubilant.statustypes.AppStatus",
        unit_list: Collection[str],
        expected_status: Collection[str],
        expected_agent_status: Collection[str] | None = None,
        expected_workload_status_message: Collection[str] | None = None,
        allow_zero_scale: bool = False,
    ):
        """Check if the desired status is achieved for the given application.

        :application_status: The status of the application.
        :unit_list: List of unit names to check.
        :expected_status: Expected workload status values.
        :expected_agent_status: Expected agent status values.
        :expected_workload_status_message: Expected workload status messages.
        :allow_zero_scale: Whether a non-subordinate application with scale
            zero is considered settled once it has no units. Only for
            Kubernetes models, where scale is the desired unit count. Ignored
            when specific units are requested.
        """
        units = application_status.units
        if (
            allow_zero_scale
            and not unit_list
            and not application_status.subordinate_to
            and application_scale(application_status) == 0
        ):
            # Scaling to zero is complete once the last unit is gone.
            return not units

        app_status: set[str] = set()
        agent_status: set[str] = set()
        workload_status_message: set[str] = set()
        # Application is a subordinate, collect status from app instead of units
        # as units is empty dictionary.
        if application_status.subordinate_to:
            app_status = {str(application_status.app_status.current)}
        else:
            for name, unit in units.items():
                if len(unit_list) == 0 or name in unit_list:
                    if unit.workload_status.current:
                        app_status.add(unit.workload_status.current)
                    if unit.workload_status.message:
                        workload_status_message.add(unit.workload_status.message)
                    if unit.juju_status.current:
                        agent_status.add(unit.juju_status.current)

        if len(unit_list) == 0:
            # scale is 0 on machine models
            expected_unit_count = application_status.scale
            unit_count = len(units)
        else:
            expected_unit_count = len(unit_list)
            unit_count = len([unit for unit in units if unit in unit_list])

        has_expected_unit_count = (
            expected_unit_count == 0 or expected_unit_count == unit_count
        )
        has_expected_app_status = len(app_status) > 0 and app_status.issubset(
            expected_status
        )
        has_expected_agent_status = (
            expected_agent_status is None
            or agent_status.issubset(expected_agent_status)
        )
        has_expected_workload_status_message = (
            expected_workload_status_message is None
            or len(workload_status_message) == 0  # No status message on workload
            or workload_status_message.issubset(expected_workload_status_message)
        )
        return (
            has_expected_unit_count
            and has_expected_app_status
            and has_expected_agent_status
            and has_expected_workload_status_message
        )

    def wait_until_desired_status(
        self,
        model: str,
        apps: list[str],
        units: list[str] | None = None,
        status: list[str] | None = None,
        agent_status: list[str] | None = None,
        workload_status_message: list[str] | None = None,
        timeout: int = 10 * 60,
        queue: queue.Queue | None = None,
        overlay: dict[str, ApplicationStatusOverlay] | None = None,
    ) -> None:
        """Wait for all workloads in the specified model to reach the desired status.

        :model: Name of the model to wait for readiness.
        :apps: Applications to check the status for.
        :units: Units to check the status for. If None, all units of the
                app will be checked.
        :status: Desired workload status list. If None, defaults to {"active"}.
        :agent_status: Desired agent status list.
        :workload_status_message: List of desired workload status messages.
        :timeout: Waiting timeout in seconds.
        :queue: An queue to use for status updates.
        :overlay: Per-application status overrides.
        """
        if status is None:
            wl_status = {"active"}
        else:
            wl_status = set(status)
        LOG.debug("Waiting for apps %r to be %r", apps, wl_status)

        if overlay is None:
            overlay = {}

        unused_overlay_keys = set(overlay.keys()) - set(apps)
        if unused_overlay_keys:
            LOG.debug(
                "Overlay keys %r are not in apps list and will be ignored",
                unused_overlay_keys,
            )

        app_params = {}
        for app in apps:
            app_overlay = overlay.get(app, {})
            unit_list: list[str] | None = None
            # Resolve units: overlay takes precedence
            if "units" in app_overlay:
                overlay_units = app_overlay["units"]
                unit_list = (
                    []
                    if overlay_units is None
                    else [u for u in overlay_units if app in u]
                )
            else:
                unit_list = (
                    None if units is None else [unit for unit in units if app in unit]
                )

            # Resolve status
            if "status" in app_overlay and app_overlay["status"] is not None:
                app_wl_status = set(app_overlay["status"])
            else:
                app_wl_status = wl_status

            # Resolve agent_status
            app_agent_status = app_overlay.get("agent_status", agent_status)

            # Resolve workload_status_message
            app_wl_msg = app_overlay.get(
                "workload_status_message", workload_status_message
            )

            if unit_list:
                LOG.debug(
                    "Waiting for units %r of app %r to be %r",
                    unit_list,
                    app,
                    app_wl_status,
                )

            app_params[app] = (
                unit_list or [],
                app_wl_status,
                app_agent_status,
                app_wl_msg,
                app_overlay.get("allow_zero_scale", False),
            )

        def _wait_until_status(status: "jubilant.statustypes.Status"):
            """Check if all applications are in the desired status."""
            ready = True
            # Machine models report scale 0 for every application.
            k8s_model = status.model.type == "caas"
            for app, (
                unit_list,
                expected_status,
                expected_agent_status,
                expected_workload_status_message,
                allow_zero_scale,
            ) in app_params.items():
                if JujuHelper._is_desired_status_achieved(
                    status.apps[app],
                    unit_list,
                    expected_status,
                    expected_agent_status,
                    expected_workload_status_message,
                    allow_zero_scale and k8s_model,
                ):
                    if queue is not None:
                        queue.put_nowait((STATUS_READY, app))
                else:
                    if queue is not None:
                        queue.put_nowait((STATUS_NOT_READY, app))
                    ready = False
            return ready

        with self._model(model) as juju:
            self._wait(
                _wait_until_status,
                juju,
                delay=MODEL_DELAY,
                timeout=timeout,
            )

    @staticmethod
    def _pending_subordinate_units(
        status: "jubilant.statustypes.Status",
        principal_app: str,
        subordinate_app: str,
        expected_status: Collection[str],
        expected_workload_status_message: Collection[str] | None = None,
    ) -> dict[str, str]:
        """Return the subordinate units not yet in the expected workload status.

        Subordinate units are listed under their principal unit, not under
        the subordinate application, so they are collected from there. While
        the subordinate is related to the principal, every principal unit
        must have one; a principal unit without it is pending.

        :return: Mapping of unit name to its current "status: message".
        :raises JujuException: if the principal application is not in the status.
        """
        subordinate = status.apps.get(subordinate_app)
        if subordinate is None or principal_app not in subordinate.subordinate_to:
            # Not deployed, or not related: there are no subordinate units.
            return {}

        principal = status.apps.get(principal_app)
        if principal is None:
            raise JujuException(
                f"Application {principal_app!r} not found, cannot check the "
                f"{subordinate_app!r} units"
            )

        pending: dict[str, str] = {}
        for principal_name, unit in principal.units.items():
            subs = {
                name: sub
                for name, sub in unit.subordinates.items()
                if name.startswith(f"{subordinate_app}/")
            }
            if not subs:
                pending[principal_name] = f"no {subordinate_app} unit"
            for name, sub in subs.items():
                current = sub.workload_status.current
                message = sub.workload_status.message
                if current not in expected_status or (
                    expected_workload_status_message is not None
                    and message not in expected_workload_status_message
                ):
                    pending[name] = f"{current}: {message}" if message else current
        return pending

    def wait_subordinate_units_status(
        self,
        model: str,
        principal_app: str,
        subordinate_app: str,
        status: list[str],
        workload_status_message: list[str] | None = None,
        timeout: int = 10 * 60,
    ) -> None:
        """Wait for every unit of a subordinate app to reach a workload status.

        The status of a subordinate application only reflects the most severe
        status among its units, so every subordinate unit is checked instead.
        While the subordinate is related to the principal, a principal unit
        without the subordinate is waited for too.

        :model: Name of the model.
        :principal_app: Principal application the subordinate is related to.
        :subordinate_app: Subordinate application to check the units of.
        :status: Accepted workload status values.
        :workload_status_message: Accepted workload status messages, any if None.
        :timeout: Waiting timeout in seconds.
        :raises TimeoutError: naming the units not in the expected status.
        :raises JujuException: if the principal application is missing.
        """
        last_pending: dict[str, str] = {}

        def _ready(juju_status: "jubilant.statustypes.Status") -> bool:
            nonlocal last_pending
            last_pending = self._pending_subordinate_units(
                juju_status,
                principal_app,
                subordinate_app,
                status,
                workload_status_message,
            )
            return not last_pending

        LOG.debug(
            "Waiting for %r units under %r to be %r with message %r",
            subordinate_app,
            principal_app,
            status,
            workload_status_message,
        )
        with self._model(model) as juju:
            try:
                self._wait(_ready, juju, delay=MODEL_DELAY, timeout=timeout)
            except TimeoutError as e:
                units = ", ".join(f"{u} ({s})" for u, s in sorted(last_pending.items()))
                raise TimeoutError(
                    f"Timed out after {timeout} seconds waiting for {subordinate_app} "
                    f"units: {units or 'status unknown'}"
                ) from e

    def _readiness_cli(self, args: list[str], timeout: float) -> dict:
        """Run one bounded Juju JSON command without logging its payload."""
        try:
            process = subprocess.run(
                [self._juju.cli_binary, *args, "--format", "json"],
                check=True,
                capture_output=True,
                encoding="utf-8",
                timeout=timeout,
            )
        except subprocess.TimeoutExpired as exc:
            raise JujuException(f"{args[0]} request timed out") from exc
        except subprocess.CalledProcessError as exc:
            raise JujuException(
                exc.stderr.strip() or f"{args[0]} request failed"
            ) from exc
        try:
            result = json.loads(process.stdout)
        except ValueError as exc:
            raise JujuException(f"invalid Juju {args[0]} response") from exc
        if not isinstance(result, dict):
            raise JujuException(f"invalid Juju {args[0]} response")
        return result

    def _readiness_status(self, model: str, timeout: float) -> "jubilant.Status":
        """Resolve the model owner and sample status within the same deadline."""
        deadline = time.monotonic() + timeout
        if "/" not in model and model not in self._readiness_model_names:
            args = ["models", "--all"]
            if self.controller:
                args.extend(["--controller", self.controller])
            listing = self._readiness_cli(args, timeout)
            for entry in listing.get("models") or []:
                if not isinstance(entry, dict):
                    continue
                name = entry.get("name")
                if isinstance(name, str) and model in (
                    entry.get("short-name"),
                    entry.get("model-uuid"),
                ):
                    self._readiness_model_names[model] = name
                    break
            else:
                raise JujuException(f"model {model!r} not found")

        model = self._readiness_model_names.get(model, model)
        model_ref = f"{self.controller}:{model}" if self.controller else model
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise JujuException("status request timed out")
        result = self._readiness_cli(["status", "--model", model_ref], remaining)
        try:
            # Use Jubilant's private parser for the same payload as status().
            return jubilant.Status._from_dict(result)
        except (AttributeError, KeyError, TypeError, ValueError) as exc:
            raise JujuException("invalid Juju status response") from exc

    def wait_until_models_ready(
        self,
        requirements: dict[str, dict[str, ApplicationReadiness]],
        timeout: int,
        progress: Callable[[str], None] | None = None,
    ) -> None:
        """Wait for three complete passing rounds with stable unit membership.

        All status requests and sleeps use the same polling budget.
        """
        if not requirements or any(not apps for apps in requirements.values()):
            raise ValueError("No application readiness targets supplied")
        start = time.monotonic()
        deadline = start + timeout
        successes = 0
        previous_membership = None
        pending: list[str] = []
        while time.monotonic() < deadline:
            pending = []
            membership: list[tuple[str, str, str, str]] = []
            for model, apps in requirements.items():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    pending.append(f"{model}: readiness budget exhausted")
                    break
                try:
                    status = self._readiness_status(model, min(30, remaining))
                except JujuException as exc:
                    pending.append(f"{model}: status unavailable ({exc})")
                    continue
                for app, requirement in apps.items():
                    pending.extend(
                        f"{model}/{item}" for item in requirement.pending(status, app)
                    )
                    try:
                        units = status.get_units(app)
                    except KeyError:
                        units = {}
                    membership.extend(
                        (model, app, name, unit.machine) for name, unit in units.items()
                    )
            fingerprint = tuple(sorted(membership))
            if pending:
                successes = 0
                elapsed = time.monotonic() - start
                LOG.debug(
                    "Readiness pending after %.0fs/%ss: %s",
                    elapsed,
                    timeout,
                    "; ".join(pending),
                )
                if progress is not None:
                    progress(
                        f"waiting ({elapsed:.0f}s/{timeout}s): {'; '.join(pending[:3])}"
                    )
            else:
                successes = successes + 1 if fingerprint == previous_membership else 1
                if successes >= 3:
                    if time.monotonic() < deadline:
                        return
                    pending.append("readiness budget exhausted during the final round")
                    break
                if progress is not None:
                    progress(f"Confirming feature readiness ({successes}/3)")
            previous_membership = fingerprint
            remaining = deadline - time.monotonic()
            if remaining > 0:
                time.sleep(min(MODEL_DELAY, remaining))
        detail = "; ".join(pending) or "unit membership did not settle for three rounds"
        raise TimeoutError(
            f"Timed out after {timeout}s waiting for feature readiness: {detail}"
        )

    def is_k8s_model(self, model: str) -> bool:
        """Return True if the model is a k8s (CAAS) model.

        :param model: Name of the model
        """
        return self.get_model(model).get("model-type") == "caas"

    def charm_trust(self, application_name: str, model: str) -> None:
        """Grant cluster-scoped trust to a k8s charm application.

        On k8s models, ``juju refresh --trust`` does not create a
        ClusterRoleBinding. Only ``juju trust <app> --scope=cluster``
        creates the binding required for hooks that access the k8s API
        (e.g. patching StatefulSets).

        :param application_name: Name of application
        :param model: Model containing the application
        """
        with self._model(model) as juju:
            juju.trust(application_name, scope="cluster")

    def attach_resource(
        self,
        application_name: str,
        model: str,
        resource_name: str,
        resource_path: str,
    ) -> None:
        """Upload a file resource to a deployed application.

        :param application_name: Name of the application
        :param model: Name of the model
        :param resource_name: Name of the resource as defined in the charm metadata
        :param resource_path: Local path to the resource file to upload
        """
        with self._model(model) as juju:
            juju.cli(
                "attach-resource",
                application_name,
                f"{resource_name}={resource_path}",
            )

    def get_application_resources(
        self,
        application_name: str,
        model: str,
    ) -> list[dict]:
        """Return the resources defined for a deployed application.

        :param application_name: Name of the application
        :param model: Name of the model
        :returns: List of resource dicts sorted by name, each containing at
            minimum the keys ``name``, ``type``, and ``description``.
        """
        with self._model(model) as juju:
            raw = juju.cli("resources", "--format", "json", application_name)
        data = json.loads(raw)
        return sorted(data.get("resources", []), key=lambda r: r["name"])

    def charm_refresh(
        self,
        application_name: str,
        model: str,
        channel: str | None = None,
        revision: int | None = None,
        base: str | None = None,
        trust: bool = False,
    ):
        """Update application to latest charm revision in current channel.

        :param application_name: Name of application
        :param model: Model object
        :param channel: Channel to refresh to, if None uses current channel
        :param revision: Revision to refresh to, if None uses latest revision
        :param base: Select a different base than is currently running
        :param trust: If true, grants cluster-scoped k8s RBAC trust before
            refresh so that upgrade-charm hooks can access the k8s API.
            On non-k8s models, trust is passed directly to juju refresh.
        """
        if trust and self.is_k8s_model(model):
            self.charm_trust(application_name, model)
        with self._model(model) as juju:
            juju.refresh(
                application_name,
                channel=channel,
                revision=revision,
                base=base,
                trust=trust,
            )

    def get_available_charm_revisions(
        self,
        charm_name: str,
        channel: str,
        base: str = JUJU_BASE,
    ) -> dict[str, int]:
        """Return a mapping of architecture to revision for a channel+base.

        Each entry in the juju info channel listing may cover one or more
        architectures, or have a different revision per architecture.  This
        method expands the list into an ``{arch: revision}`` dict so callers
        can do either an arch-aware lookup (``revisions.get("amd64")``) or a
        simple membership check across all architectures
        (``app.charm_rev in revisions.values()``).

        When no architectures are listed for an entry, the key ``"all"`` is
        used as a fallback.

        :param charm_name: Name of charm to look up
        :param channel: Channel to lookup charm in
        :param base: Base to lookup charm in, default is JUJU_BASE
        :raises JujuException: if the channel/base combination is not found
        """
        parts = channel.split("/")
        if len(parts) < 2:
            raise JujuException(
                f"Invalid channel format {channel!r}: expected track/risk[/branch]"
            )
        track, risk = parts[0], parts[1]
        _, base_channel = base.split("@")
        output = json.loads(
            self._juju.cli(
                "info",
                "--format",
                "json",
                "--channel",
                channel,
                charm_name,
                include_model=False,
            )
        )

        revisions: dict[str, int] = {}
        try:
            channel_entries = output["channels"][track][risk]
        except KeyError:
            raise JujuException(
                f"Could not find charm {charm_name!r} in channel {channel!r} "
                f"with base {base!r}"
            )
        for risk_info in channel_entries:
            for base_info in risk_info["bases"]:
                if base_info["channel"] == base_channel:
                    archs = risk_info.get("architectures") or ["all"]
                    for arch in archs:
                        revisions[arch] = risk_info["revision"]

        if not revisions:
            raise JujuException(
                f"Could not find charm {charm_name!r} in channel {channel!r} "
                f"with base {base!r}"
            )
        return revisions

    def get_charm_channel_for_revision(
        self,
        charm_name: str,
        revision: int,
    ) -> str | None:
        """Return the first channel (track/risk) that publishes a given revision.

        Scans all channels returned by ``juju info`` for *charm_name* and returns
        the channel name (e.g. ``"1.32/stable"``) for the first entry whose
        revision number matches *revision*.  Returns ``None`` if the revision is
        not found in any channel.

        :param charm_name: Name of charm to look up
        :param revision: Charm revision number to find
        """
        channels = self.get_charm_channels_for_revision(charm_name, revision)
        return channels[0] if channels else None

    @staticmethod
    def get_charm_channels_for_revision(charm_name: str, revision: int) -> list[str]:
        """Return the channels publishing a revision without contacting a controller."""
        try:
            output = json.loads(
                jubilant.Juju().cli(
                    "info",
                    "--format",
                    "json",
                    charm_name,
                    include_model=False,
                )
            )
        except (jubilant.CLIError, json.JSONDecodeError) as e:
            raise JujuException(f"Cannot look up channels for {charm_name}: {e}") from e
        channels = []
        for track, risks in output.get("channels", {}).items():
            for risk, entries in risks.items():
                for entry in entries:
                    if entry.get("revision") == revision:
                        channels.append(f"{track}/{risk}")
        return channels

    @staticmethod
    def manual_cloud(cloud_name: str, ip_address: str) -> dict[str, dict]:
        """Create manual cloud definition."""
        cloud_yaml: dict[str, dict] = {"clouds": {}}
        cloud_yaml["clouds"][cloud_name] = {
            "type": "manual",
            "endpoint": ip_address,
            "auth-types": ["empty"],
        }
        return cloud_yaml

    @staticmethod
    def maas_cloud(cloud: str, endpoint: str) -> dict[str, dict]:
        """Create maas cloud definition."""
        clouds: dict[str, dict] = {"clouds": {}}
        clouds["clouds"][cloud] = {
            "type": "maas",
            "auth-types": ["oauth1"],
            "endpoint": endpoint,
        }
        return clouds

    @staticmethod
    def maas_credential(cloud: str, credential: str, maas_apikey: str):
        """Create maas credential definition."""
        credentials: dict[str, dict] = {"credentials": {}}
        credentials["credentials"][cloud] = {
            credential: {
                "auth-type": "oauth1",
                "maas-oauth": maas_apikey,
            }
        }
        return credentials

    @staticmethod
    def empty_credential(cloud: str):
        """Create empty credential definition."""
        credentials: dict[str, dict] = {"credentials": {}}
        credentials["credentials"][cloud] = {
            "empty-creds": {
                "auth-type": "empty",
            }
        }
        return credentials

    def get_spaces(self, model: str) -> list[dict]:
        """Get spaces in model."""
        with self._model(model) as juju:
            return json.loads(juju.cli("spaces", "--format", "json"))["spaces"]

    def add_space(self, model: str, space: str, subnets: list[str]):
        """Add a space to the model."""
        with self._model(model) as juju:
            try:
                juju.cli("add-space", space, *subnets)
            except jubilant.CLIError as e:
                raise JujuException(f"Failed to add space {space!r}: {str(e)}") from e

    def get_space_networks(
        self, model: str, space: str
    ) -> list[ipaddress.IPv4Network | ipaddress.IPv6Network]:
        """Get networks in a space."""
        with self._model(model) as juju:
            try:
                space_def: dict = json.loads(
                    juju.cli("show-space", "--format", "json", space)
                )
            except jubilant.CLIError as e:
                if "not found" in e.stderr:
                    raise JujuException(f"Space {space!r} not found in model {model!r}")
                raise JujuException(f"Failed to get space {space!r}: {str(e)}") from e

        cidrs = []

        for subnet in space_def["space"]["subnets"]:
            try:
                cidrs.append(ipaddress.ip_network(subnet["cidr"]))
            except ValueError as e:
                raise JujuException(
                    f"Invalid network {subnet['cidr']!r} in space {space!r}: {str(e)}"
                ) from e

        return cidrs

    def consume_offer(self, model: str, offer_url: str, alias: str = ""):
        """Consume an offer.

        This function allows the consumtion of an offer with an alias.
        """
        args = [
            offer_url,
        ]
        if alias:
            args.append(alias)
        with self._model(model) as juju:
            try:
                juju.cli("consume", *args)
            except jubilant.CLIError as e:
                raise JujuException(
                    f"Failed to consume oofer {offer_url}: {str(e)}"
                ) from e

    def remove_saas(self, model: str, *saas_name: str):
        """Remove a SaaS application from the model."""
        with self._model(model) as juju:
            try:
                juju.cli("remove-saas", *saas_name)
            except jubilant.CLIError as e:
                raise JujuException(
                    f"Failed to remove SaaS {saas_name!r}: {str(e)}"
                ) from e

    def get_relation_map(
        self, provider_app: str, interface: str, model: str
    ) -> dict[str, str]:
        """Get mapping of relation ids and consumer apps.

        Given a provider application and interface, return a mapping of relation ids and
        consumer apps from the leader unit of provider application.

        :provider_app: Provider application name
        :interface: Interface name
        :returns: Mapping of relation id and consumer app name
        :raises: JujuException
        """
        try:
            provider_leader_unit = self.get_leader_unit(provider_app, model)
        except (ApplicationNotFoundException, LeaderNotFoundException) as e:
            raise JujuException(
                f"Failed to get leader unit for {provider_app!r} in model {model!r}"
            ) from e

        cmd = f"relation-ids {interface}"
        try:
            result = self.run_cmd_on_machine_unit_payload(
                provider_leader_unit, model, cmd, timeout=60
            )
        except ExecFailedException as e:
            raise JujuException(
                f"Failed to get relation ids for interface {interface!r} "
                f"on provider application {provider_app!r} in model {model!r}: {e}"
            ) from e
        if result.return_code != 0:
            raise JujuException(
                f"Failed to get relation ids for interface {interface!r} "
                f"on provider application {provider_app!r} in model {model!r}: "
                f"{result.stderr}"
            )

        relation_map = {}
        relation_ids = result.stdout.strip().splitlines()
        LOG.debug(
            "Relation IDs for interface %r on provider application %r in model %r: %r",
            interface,
            provider_app,
            model,
            relation_ids,
        )
        for relation_id in relation_ids:
            cmd = f"relation-list -r {relation_id} --app"
            try:
                result = self.run_cmd_on_machine_unit_payload(
                    provider_leader_unit, model, cmd, timeout=60
                )
            except ExecFailedException as e:
                raise JujuException(
                    f"Failed to get relation list for relation id {relation_id!r} "
                    f"on provider application {provider_app!r} in model {model!r}: {e}"
                ) from e
            if result.return_code != 0:
                raise JujuException(
                    f"Failed to get relation list for relation id {relation_id!r} "
                    f"on provider application {provider_app!r} in model {model!r}: "
                    f"{result.stderr}"
                )
            app_name = result.stdout.strip()
            relation_map[relation_id] = app_name

        LOG.debug(
            "Relation map for interface %r on provider application %r in model %r: %r",
            interface,
            provider_app,
            model,
            relation_map,
        )
        return relation_map


class JujuStepHelper:
    """Base class for Juju step."""

    jhelper: JujuHelper

    def _get_juju_binary(self) -> str:
        """Get juju binary path."""
        snap = Snap()
        juju_binary = snap.paths.snap / "juju" / "bin" / "juju"
        return str(juju_binary)

    def _juju_cmd(self, *args, json_format=True, env=None, cwd=None, timeout=None):
        """Runs the specified juju command line command.

        The command will be run using the json formatter by default. Invoking
        functions do not need to worry about the format or the juju command
        that should be used.

        For example, to run the juju bootstrap k8s, this method should
        be invoked as:

          self._juju_cmd('bootstrap', 'k8s')

        Any results from running with json are returned after being parsed.
        When json_format is False, the subprocess.CompletedProcess output is returned.

        Subprocess execution errors are raised to the calling code.

        :param args: command to run
        :param json_format: if True, add ``--format json`` and parse output
        :param env: optional environment variables for the subprocess
        :param cwd: optional working directory for the subprocess
        :param timeout: optional timeout in seconds for the subprocess
        :return: parsed JSON (dict/list) if json_format, else CompletedProcess
        """
        cmd = [self._get_juju_binary()]
        cmd.extend(args)
        if json_format:
            cmd.extend(["--format", "json"])

        LOG.debug("Running command %s", " ".join(cmd))
        process = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            check=True,
            env=env,
            cwd=cwd,
            timeout=timeout,
        )
        LOG.debug(
            "Command finished. stdout=%r, stderr=%r", process.stdout, process.stderr
        )

        if json_format:
            return json.loads(process.stdout.strip())
        return process

    def get_clouds(
        self, cloud_type: str, local: bool = False, controller: str | None = None
    ) -> list:
        """Get clouds based on cloud type.

        If local is True, return clouds registered in client.
        If local is False, return clouds registered in client and controller.
        If local is False and controller specified, return clouds registered
        in controller.
        """
        clouds = []
        cmd = ["clouds"]
        if local:
            cmd.append("--client")
        else:
            if controller:
                cmd.extend(["--controller", controller])
        clouds_from_juju_cmd = self._juju_cmd(*cmd)
        LOG.debug("Available clouds in Juju are %s", list(clouds_from_juju_cmd.keys()))

        for name, details in clouds_from_juju_cmd.items():
            if details["type"] == cloud_type:
                clouds.append(name)

        LOG.debug(
            "There are %d %s clouds available: %s", len(clouds), cloud_type, clouds
        )

        return clouds

    def get_credentials(
        self, cloud: str | None = None, local: bool = False
    ) -> dict[str, dict]:
        """Get credentials."""
        cmd = ["credentials"]
        if local:
            cmd.append("--client")
        if cloud:
            cmd.append(cloud)
        return self._juju_cmd(*cmd)

    def get_controllers(self, clouds: list | None = None) -> list:
        """Get controllers hosted on given clouds.

        if clouds is None, return all the controllers.
        """
        controllers = self._juju_cmd("controllers")
        controllers = controllers.get("controllers", {}) or {}
        if clouds is None:
            return list(controllers.keys())

        existing_controllers = [
            name for name, details in controllers.items() if details["cloud"] in clouds
        ]
        LOG.debug(
            "There are %d existing %s controllers running: %s",
            len(existing_controllers),
            clouds,
            existing_controllers,
        )
        return existing_controllers

    def get_external_controllers(self) -> list:
        """Get all external controllers registered."""
        snap = Snap()
        data_location = snap.paths.user_data
        external_controllers = []

        controllers = self.get_controllers()
        for controller in controllers:
            account_file = data_location / f"{controller}.yaml"
            if account_file.exists():
                external_controllers.append(controller)

        return external_controllers

    def get_controller(self, controller: str) -> dict:
        """Get controller definition."""
        try:
            return self._juju_cmd("show-controller", controller)[controller]
        except subprocess.CalledProcessError as e:
            LOG.debug("%s: %s", e, e.stderr)
            raise ControllerNotFoundException() from e

    def get_controller_ip(self, controller: str) -> str:
        """Get Controller IP of given juju controller.

        Returns Juju Controller IP.
        Raises ControllerNotFoundException or ControllerNotReachableException.
        """
        controller_details = self.get_controller(controller)
        endpoints = controller_details.get("details", {}).get("api-endpoints", [])
        controller_ip_port = utils.first_connected_server(endpoints)
        if not controller_ip_port:
            raise ControllerNotReachableException(
                f"Juju Controller {controller} not reachable"
            )

        controller_ip = controller_ip_port.rsplit(":", 1)[0]
        return controller_ip

    def add_cloud(self, name: str, cloud: dict, controller: str | None) -> bool:
        """Add cloud to client clouds.

        If controller is specified, add cloud to both client
        and given controller.
        """
        if cloud["clouds"][name]["type"] not in ("manual", "maas"):
            return False

        with tempfile.NamedTemporaryFile() as temp:
            temp.write(yaml.dump(cloud).encode("utf-8"))
            temp.flush()
            args = ["add-cloud", name, "--file", temp.name, "--client"]
            if controller:
                args.extend(["--controller", controller, "--force"])
            self._juju_cmd(*args, json_format=False)

        return True

    def add_k8s_cloud_in_client(self, name: str, kubeconfig: dict):
        """Add k8s cloud in juju client."""
        with tempfile.NamedTemporaryFile() as temp:
            temp.write(yaml.dump(kubeconfig).encode("utf-8"))
            temp.flush()
            env = os.environ.copy()
            env.update({"KUBECONFIG": temp.name})
            self._juju_cmd(
                "add-k8s",
                name,
                "--client",
                "--region=localhost/localhost",
                json_format=False,
                env=env,
            )

    def add_credential(self, cloud: str, credential: dict, controller: str | None):
        """Add credentials to client or controller.

        If controller is specidifed, credential is added to controller.
        If controller is None, credential is added to client.
        """
        with tempfile.NamedTemporaryFile() as temp:
            temp.write(yaml.dump(credential).encode("utf-8"))
            temp.flush()
            args = ["add-credential", cloud, "--file", temp.name]
            if controller:
                args.extend(["--controller", controller])
            else:
                args.extend(["--client"])
            self._juju_cmd(*args, json_format=False)

    def integrate(
        self,
        model: str,
        provider: str,
        requirer: str,
        ignore_error_if_exists: bool = True,
    ):
        """Juju integrate applications."""
        try:
            self._juju_cmd(
                "integrate", "-m", model, provider, requirer, json_format=False
            )
        except subprocess.CalledProcessError as e:
            LOG.debug("%s: %s", e, e.stderr)
            if ignore_error_if_exists and "already exists" not in e.stderr:
                raise e

    def remove_relation(self, model: str, provider: str, requirer: str):
        """Juju remove relation."""
        self._juju_cmd(
            "remove-relation", "-m", model, provider, requirer, json_format=False
        )

    def get_charm_deployed_versions(self, model: str) -> dict:
        """Return charm deployed info for all the applications in model.

        For each application, return a tuple of charm name, channel and revision.
        Example output:
        {"keystone": ("keystone-k8s", "2023.2/stable", 234)}
        """
        status = self.jhelper.get_model_status(model)

        apps = {}
        for app_name, app_status in status.apps.items():
            charm_name = app_status.charm_name
            deployed_channel = self.normalise_channel(app_status.charm_channel)
            deployed_revision = app_status.charm_rev
            apps[app_name] = (charm_name, deployed_channel, deployed_revision)

        return apps

    def get_apps_filter_by_charms(self, model: str, charms: list) -> list:
        """Return apps filtered by given charms.

        Get all apps from the model and return only the apps deployed with
        charms in the provided list.
        """
        deployed_all_apps = self.get_charm_deployed_versions(model)
        return [
            app_name
            for app_name, (charm, channel, revision) in deployed_all_apps.items()
            if charm in charms
        ]

    def normalise_channel(self, channel: str) -> str:
        """Expand channel if it is using abbreviation.

        Juju supports abbreviating latest/{risk} to {risk}. This expands it.

        :param channel: Channel string to normalise
        """
        if channel in ["stable", "candidate", "beta", "edge"]:
            channel = f"latest/{channel}"
        return channel

    def channel_update_needed(self, channel: str, new_channel: str) -> bool:
        """Compare two channels and see if the second is 'newer'.

        :param current_channel: Current channel
        :param new_channel: Proposed new channel
        """
        risks = ["stable", "candidate", "beta", "edge"]
        current_channel = self.normalise_channel(channel)
        current_parts = current_channel.split("/")
        if len(current_parts) < 2:
            LOG.error("Invalid channel format %r", channel)
            return False
        current_track, current_risk = current_parts[0], current_parts[1]
        new_channel = self.normalise_channel(new_channel)
        new_parts = new_channel.split("/")
        if len(new_parts) < 2:
            LOG.error("Invalid channel format %r", new_channel)
            return False
        new_track, new_risk = new_parts[0], new_parts[1]
        if current_track != new_track:
            try:
                return version.parse(current_track) < version.parse(new_track)
            except version.InvalidVersion:
                LOG.error(
                    "Could not compare tracks between %r and %r channels",
                    current_track,
                    new_track,
                )
                return False
        if risks.index(current_risk) < risks.index(new_risk):
            return True
        else:
            return False

    def get_model_name_with_owner(self, model: str) -> str:
        """Return model name with owner name.

        :param model: Model name

        Raises ModelNotFoundException if model does not exist.
        """
        model_with_owner = self.jhelper.get_model_name_with_owner(model)

        return model_with_owner

    def check_secret_exists(self, model_name, secret_name) -> bool:
        """Check if secret exists.

        :return: True if secret exists in the model, False otherwise
        """
        try:
            self.jhelper.get_secret_by_name(model_name, secret_name)
            return True
        except JujuSecretNotFound:
            return False

    def find_subordinate_unit_for(
        self, principal_unit: str, subordinate_app: str, model: str
    ) -> str:
        """Find subordinate unit for the given principal unit."""
        status = self.jhelper.get_model_status(model)

        principal_app = principal_unit.split("/")[0]
        principal_app_status = status.apps.get(principal_app)
        if not principal_app_status:
            raise ApplicationNotFoundException(
                f"Principal application {principal_app!r} not found in model {model!r}"
            )

        principal_unit_status = principal_app_status.units.get(principal_unit)
        if not principal_unit_status:
            raise UnitNotFoundException(
                f"Principal unit {principal_unit!r} not found in model {model!r}"
            )

        subs = getattr(principal_unit_status, "subordinates", {}) or {}
        for sub_name in subs.keys():
            if sub_name.startswith(f"{subordinate_app}/"):
                return sub_name

        raise UnitNotFoundException(
            f"Subordinate unit for {subordinate_app!r} not found for"
            f"principal unit {principal_unit!r}"
        )


class JujuActionHelper:
    @staticmethod
    def get_unit(
        client: Client, jhelper: JujuHelper, model: str, node: str, app: str
    ) -> "str":
        """Retrieve the unit associated with the given node.

        Args:
            client: The Juju client instance.
            jhelper: The JujuHelper instance.
            model: The model name.
            node: The node name.
            app: The application name.

        Returns:
            Unit: The unit associated with the node.
        """
        node_info = client.cluster.get_node_info(node)
        machine_id = str(node_info.get("machineid"))

        return jhelper.get_unit_from_machine(app, machine_id, model)

    @staticmethod
    def run_action(
        client: Client,
        jhelper: JujuHelper,
        model: str,
        node: str,
        app: str,
        action_name: str,
        action_params: dict[str, typing.Any],
    ) -> dict:
        """Run the specified action on the unit and return the result.

        Args:
            client: The Juju client instance.
            jhelper: The JujuHelper instance.
            model: The model name.
            node: The node name.
            app: The application name.
            action_name: The name of the action to run.
            action_params: Parameters to pass to the action.

        Returns:
            dict: The result of the action.

        Raises:
            UnitNotFoundException: If the unit cannot be found.
            ActionFailedException: If the action execution fails.
        """
        try:
            unit = JujuActionHelper.get_unit(client, jhelper, model, node, app)
            LOG.debug(
                "Running action %r on unit %r, params: %s",
                action_name,
                unit,
                action_params,
            )

            action_result = jhelper.run_action(
                unit,
                model,
                action_name,
                action_params=action_params,
            )
            return action_result
        except UnitNotFoundException as e:
            LOG.debug("Application %r is not found on node %r: %r", app, node, e)
            raise e
        except ActionFailedException as e:
            LOG.debug("Action %r failed on node %r: %r", action_name, node, e)
            raise e
