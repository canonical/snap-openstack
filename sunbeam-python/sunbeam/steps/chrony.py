# SPDX-FileCopyrightText: 2026 - Canonical Ltd
# SPDX-License-Identifier: Apache-2.0

"""Time synchronization (chrony-client) helpers and steps.

The chrony-client subordinate is deployed next to every host principal:

* ``sunbeam-machine`` in the machine model, through the sunbeam-machine
  Terraform plan (all deployments).
* ``sunbeam-clusterd`` in the infra model, through
  :class:`DeployChronyClientInfraStep` (MAAS only, governor/infra hosts).

Both applications take their ``sources`` from the cloud-wide
``core.config.ntp-servers`` manifest setting. When the setting is omitted
the charm keeps its own Ubuntu defaults.
"""

import ipaddress
import logging

from sunbeam import versions
from sunbeam.core.common import BaseStep, Result, ResultType, StepContext
from sunbeam.core.juju import (
    ApplicationNotFoundException,
    JujuException,
    JujuHelper,
    JujuWaitException,
    ModelNotFoundException,
)
from sunbeam.core.manifest import CharmManifest, Manifest

LOG = logging.getLogger(__name__)

APPLICATION = versions.CHRONY_CLIENT_CHARM
SOURCES_OPTION = "sources"
JUJU_INFO_RELATION = "juju-info"
CHRONY_CLIENT_APP_TIMEOUT = 600  # 10 minutes, subordinates on every infra host
# chrony-client comes from Charmhub, so a deploy can fail if the channel or
# revision is unavailable. The step is idempotent: fix and re-run.
RECOVERY_HINT = (
    "Set the chrony-client channel or revision under"
    " core.software.charms.chrony-client in the manifest if needed, then"
    " re-run the command"
)


def ntp_servers_to_sources(servers: list[str]) -> str:
    """Translate validated NTP servers into the charm ``sources`` format.

    ``["ntp1.example.com", "2001:db8::1"]`` becomes
    ``"ntp://ntp1.example.com,ntp://[2001:db8::1]"``.
    """
    urls = []
    for server in servers:
        try:
            host = (
                f"[{server}]" if ipaddress.ip_address(server).version == 6 else server
            )
        except ValueError:
            host = server
        urls.append(f"ntp://{host}")
    return ",".join(urls)


def chrony_ntp_sources(manifest: Manifest) -> str | None:
    """Return the ``sources`` value for ``core.config.ntp-servers``, if set.

    ``None`` means "no override": the charm uses its Ubuntu default sources.
    """
    servers = manifest.core.config.ntp_servers
    if not servers:
        return None
    return ntp_servers_to_sources(list(servers)) or None


def chrony_client_config(manifest: Manifest) -> dict[str, str]:
    """Return the chrony-client charm config derived from ``ntp-servers``.

    An empty dict means "no override": Sunbeam leaves (or resets) the charm
    on its Ubuntu default sources.
    """
    sources = chrony_ntp_sources(manifest)
    return {SOURCES_OPTION: sources} if sources else {}


class DeployChronyClientInfraStep(BaseStep):
    """Deploy and configure chrony-client on the infra (governor) hosts.

    MAAS only: infra hosts run ``sunbeam-clusterd`` instead of
    ``sunbeam-machine``, so they need their own subordinate application.
    The step is idempotent: it only deploys / integrates what is missing
    and re-applies the configuration on every run.
    """

    def __init__(
        self,
        jhelper: JujuHelper,
        manifest: Manifest,
        model: str,
        principal: str = "sunbeam-clusterd",
    ):
        super().__init__(
            "Deploy chrony-client (infra)",
            "Deploying time synchronization on infra hosts",
        )
        self.jhelper = jhelper
        self.manifest = manifest
        self.model = model
        self.principal = principal

    def is_skip(self, context: StepContext) -> Result:
        """Fail early when the infra model or its principal is missing."""
        try:
            self.jhelper.get_application(self.principal, self.model)
        except ModelNotFoundException:
            return Result(ResultType.FAILED, f"Model {self.model} not found")
        except ApplicationNotFoundException:
            return Result(
                ResultType.FAILED,
                f"Principal {self.principal!r} not found in model {self.model}",
            )
        return Result(ResultType.COMPLETED)

    def run(self, context: StepContext) -> Result:
        """Ensure application, relation and configuration."""
        config = chrony_client_config(self.manifest)
        try:
            self._ensure_application(context, config)
            self._ensure_relation(context)
            self._apply_config(context, config)
        except JujuException as e:
            LOG.warning("Failed to deploy chrony-client in %s: %r", self.model, e)
            return Result(ResultType.FAILED, f"{e}. {RECOVERY_HINT}")

        try:
            self.jhelper.wait_application_ready(
                APPLICATION,
                self.model,
                accepted_status=["active"],
                timeout=CHRONY_CLIENT_APP_TIMEOUT,
            )
        except (JujuWaitException, TimeoutError) as e:
            LOG.warning("chrony-client is not ready in %s: %r", self.model, e)
            return Result(ResultType.FAILED, str(e))

        return Result(ResultType.COMPLETED)

    def _ensure_application(self, context: StepContext, config: dict) -> None:
        try:
            self.jhelper.get_application(APPLICATION, self.model)
            return
        except ApplicationNotFoundException:
            pass
        self.update_status(context, "deploying application")
        charm_manifest: CharmManifest | None = self.manifest.core.software.charms.get(
            APPLICATION
        )
        channel = versions.CHRONY_CLIENT_CHANNEL
        revision = None
        if charm_manifest:
            channel = charm_manifest.channel or channel
            revision = charm_manifest.revision
        # A subordinate must run on the same Ubuntu base as its principal.
        principal = self.jhelper.get_application(self.principal, self.model)
        principal_base = principal.base
        base = (
            f"{principal_base.name}@{principal_base.channel}"
            if principal_base
            else versions.JUJU_BASE
        )
        # Subordinate: Juju adds units through the juju-info relation.
        self.jhelper.deploy(
            APPLICATION,
            APPLICATION,
            self.model,
            channel=channel,
            revision=revision,
            config=config or None,
            base=base,
            subordinate=True,
        )

    def _ensure_relation(self, context: StepContext) -> None:
        if self.jhelper.are_integrated(
            self.model, APPLICATION, self.principal, JUJU_INFO_RELATION
        ):
            return
        self.update_status(context, f"integrating with {self.principal}")
        self.jhelper.integrate(
            self.model, APPLICATION, self.principal, JUJU_INFO_RELATION
        )

    def _apply_config(self, context: StepContext, config: dict) -> None:
        """Set the manifest config, and reset ``sources`` when nothing sets it."""
        # Charm config from the manifest software section wins, as it does
        # for the Terraform-managed chrony-client in the machine model.
        charm_manifest = self.manifest.core.software.charms.get(APPLICATION)
        if charm_manifest and charm_manifest.config:
            config = {**config, **charm_manifest.config}
        self.update_status(context, "configuring time sources")
        if config:
            self.jhelper.set_app_config(APPLICATION, self.model, config)
        # Reset even when other charm config keys are set: otherwise a removed
        # ntp-servers override would stay in place.
        if SOURCES_OPTION not in config:
            self.jhelper.reset_app_config(APPLICATION, self.model, [SOURCES_OPTION])
