# SPDX-FileCopyrightText: 2023 - Canonical Ltd
# SPDX-License-Identifier: Apache-2.0

import copy
import json
import logging
import math
import queue
import typing

import tenacity
from rich.console import Console

import sunbeam.steps.microceph as microceph
from sunbeam.clusterd.client import Client
from sunbeam.clusterd.service import ConfigItemNotFoundException
from sunbeam.core.common import (
    RAM_32_GB_IN_KB,
    BaseStep,
    Result,
    ResultType,
    StepContext,
    SunbeamException,
    convert_proxy_to_model_configs,
    convert_retry_failure_as_result,
    get_host_total_cores,
    get_host_total_ram,
    read_config,
    update_config,
    update_status_background,
)
from sunbeam.core.deployment import Deployment
from sunbeam.core.juju import (
    ApplicationNotFoundException,
    ApplicationStatusOverlay,
    JujuException,
    JujuHelper,
    JujuStepHelper,
    JujuWaitException,
    build_pre_status_overlay,
)
from sunbeam.core.k8s import CREDENTIAL_SUFFIX, K8SHelper
from sunbeam.core.manifest import Manifest, check_storage_modifications_in_manifest
from sunbeam.core.openstack import (
    DEFAULT_REGION,
    ENDPOINTS_CONFIG_KEY,
    INGRESS_ENDPOINT_TERRAFORM_MAP,
    INGRESS_ENDPOINT_TYPES,
    OPENSTACK_MODEL,
    REGION_CONFIG_KEY,
    get_ingress_endpoint_key,
)
from sunbeam.core.questions import (
    ConfirmQuestion,
    PromptQuestion,
    QuestionBank,
    load_answers,
    write_answers,
)
from sunbeam.core.steps import (
    PatchLoadBalancerServicesIPPoolStep,
    PatchLoadBalancerServicesIPStep,
)
from sunbeam.core.terraform import (
    TerraformException,
    TerraformHelper,
    TerraformStateLockedException,
)

LOG = logging.getLogger(__name__)
OPENSTACK_DEPLOY_TIMEOUT = 3600  # 60 minutes
OPENSTACK_DESTROY_TIMEOUT = 1800  # 30 minutes

CONFIG_KEY = "TerraformVarsOpenstack"
TOPOLOGY_KEY = "Topology"
OPENSTACK_MODEL_CONFIG_KEY = "OpenStackModelConfig"
DATABASE_MEMORY_KEY = "DatabaseMemory"
DATABASE_STORAGE_KEY = "DatabaseStorage"
DEFAULT_DATABASE_TOPOLOGY = "single"

DATABASE_MAX_POOL_SIZE = 2
DATABASE_ADDITIONAL_BUFFER_SIZE = 600
DATABASE_OVERSIZE_FACTOR = 1.2
MB_BYTES_PER_CONNECTION = 12
MULTI_MYSQL_CORE_THRESHOLD = 16

# Typically the applications will be in active state when feature
# is enabled. However some applications require manual intervention
# or running more configuration steps to make the application active.
# List of all the apps that will be blocked when corresponding
# feature is enabled.
APPS_BLOCKED_WHEN_FEATURE_ENABLED = ["barbican", "vault"]

# Charms in the openstack plan that are upgraded by dedicated
# `sunbeam cluster refresh <subcommand>` flows.  The full plan apply
# refuses to proceed while any of them has an update available
# (see ReapplyOpenStackTerraformPlanStep).
INFRA_APP_SUBCOMMANDS = {
    "mysql-k8s": "mysql",
    "mysql-router-k8s": "mysql",
    "vault-k8s": "vault",
    "traefik-k8s": "ingress",
}


def _charm_identity(attrs: dict | None) -> tuple[str | None, ...]:
    """Extract (charm name, channel, revision) from a juju_application map.

    Handles both terraform-provider-juju schemas: flat (charm as string,
    provider 1.x) and nested (charm as a list of objects, provider >= 2.x).
    """
    if not attrs:
        return None, None, None
    charm = attrs.get("charm")
    if isinstance(charm, str):
        return charm, attrs.get("channel"), attrs.get("revision")
    if isinstance(charm, list) and charm:
        nested = charm[0] or {}
        return nested.get("name"), nested.get("channel"), nested.get("revision")
    if isinstance(charm, dict):
        return charm.get("name"), charm.get("channel"), charm.get("revision")
    return None, None, None


def pending_infra_app_changes(
    tfhelper: TerraformHelper, skip_charms: typing.Collection[str] | None = None
) -> list[str]:
    """List pending openstack plan changes that would alter an INFRA_APP.

    Runs terraform plan against the written tfvars and returns a message
    per INFRA_APP application whose channel the plan would change, or
    whose manifest-pinned revision it would change, pointing at the
    dedicated `sunbeam cluster refresh <subcommand>` flow.  Revision
    drift with no manifest pin is not reported: the plan carries no
    revision for such applications and reads the deployed revision (or
    a replace's "known after apply") as noise.  Returns an empty list
    when nothing is pending.

    :param skip_charms: INFRA_APP charms to skip: flows that own a charm
        (e.g. `sunbeam enable vault` deploying vault-k8s) manage its
        channel on purpose and must not be gated on it.
    :raises TerraformException: If the terraform plan fails.
    """
    skip = skip_charms or ()
    pending = []
    for address, change in tfhelper.plan_resource_changes().items():
        if change.get("type") != "juju_application":
            continue
        if change.get("actions") == ["create"]:
            # A pending create is a new application, not drift on an
            # existing one (e.g. a first storage node join creating
            # traefik-rgw); nothing for a refresh subcommand to do.
            continue
        after_charm, after_channel, after_revision = _charm_identity(change["after"])
        if after_charm in skip:
            continue
        subcommand = INFRA_APP_SUBCOMMANDS.get(after_charm or "")
        if not subcommand:
            continue
        _, before_channel, before_revision = _charm_identity(change["before"])
        # The after values come from the merged tfvars: after_revision
        # carries the manifest pin when the user set one, and is None
        # otherwise.  Without a pin the plan reports the deployed
        # revision (or a replace's "known after apply") as revision
        # noise, so revisions are only drift when a pin exists.
        channel_changed = before_channel != after_channel
        revision_changed = (
            after_revision is not None and before_revision != after_revision
        )
        if not channel_changed and not revision_changed:
            continue
        changes = []
        if channel_changed:
            changes.append(f"channel {before_channel} -> {after_channel}")
        if revision_changed:
            changes.append(f"revision {before_revision} -> {after_revision}")
        pending.append(
            f"{(change['after'] or {}).get('name')}"
            f" (charm {after_charm}):"
            f" {', '.join(changes)}"
            f" [{address}] — run `sunbeam cluster refresh {subcommand}`"
        )
    return pending


class ValidateInfraAppsStep(BaseStep):
    """Validate that reapplying the openstack plan is safe.

    INFRA_APPS (mysql-k8s, mysql-router-k8s, vault-k8s, traefik-k8s) are
    upgraded by dedicated `sunbeam cluster refresh <subcommand>` flows:
    refuse to reapply the openstack plan while it would change their
    channel or manifest-pinned revision, pointing at the subcommand
    instead.  Must run at the start of every command that reapplies the
    openstack plan, after the plan is initialized and before anything
    is changed.

    With a manifest, the gate plans against the tfvars merged from it
    and the stored values.  Without one (``manifest=None``), it plans
    against the stored tfvars as-is: flows that apply exactly the
    stored tfvars (e.g. the SSO steps) must be gated on those, not on
    a manifest merge their apply never performs.
    """

    def __init__(
        self,
        client: Client,
        tfhelper: TerraformHelper,
        manifest: Manifest | None = None,
        skip_charms: typing.Collection[str] | None = None,
    ):
        super().__init__(
            "Validating infra applications",
            "Checking mysql, mysql-router, vault and traefik applications"
            " are up to date",
        )
        self.client = client
        self.tfhelper = tfhelper
        self.manifest = manifest
        # INFRA_APP charms the calling flow owns (e.g. the vault feature
        # deploying vault-k8s): their channel changes are intended.
        self.skip_charms = skip_charms

    @tenacity.retry(
        wait=tenacity.wait_fixed(60),
        stop=tenacity.stop_after_delay(300),
        retry=tenacity.retry_if_exception_type(TerraformStateLockedException),
        retry_error_callback=convert_retry_failure_as_result,
    )
    def run(self, context: StepContext) -> Result:
        """Fail when the openstack plan would change an INFRA_APP."""
        try:
            self.update_status(context, "checking for pending changes")
            if self.manifest is None:
                # Plan against the stored tfvars exactly as the calling
                # flow will apply them (see class docstring).
                try:
                    stored = read_config(self.client, CONFIG_KEY)
                except ConfigItemNotFoundException:
                    stored = {}
                self.tfhelper.write_tfvars(stored)
            else:
                # Write the tfvars merged from the manifest and stored
                # values (the overrides a specific flow adds do not
                # change INFRA_APP channels or revisions), then plan
                # against them.  persist=False: the stored tfvars are
                # the baseline other validation steps compare against
                # (e.g. the immutable storage checks) and must stay
                # untouched until this validation passes.
                self.tfhelper.update_tfvars(
                    self.client, self.manifest, tfvar_config=CONFIG_KEY, persist=False
                )
            pending = pending_infra_app_changes(self.tfhelper, self.skip_charms)
        except TerraformException as e:
            LOG.warning("Error validating infra applications: %r", e)
            return Result(ResultType.FAILED, str(e))

        if pending:
            LOG.debug("Pending infra app changes: %s", pending)
            return Result(
                ResultType.FAILED,
                "The openstack Terraform plan has pending changes for"
                " applications upgraded by dedicated subcommands:\n  "
                + "\n  ".join(pending),
            )

        return Result(ResultType.COMPLETED)


def remove_blocked_apps_from_features(jhelper: JujuHelper, model: str) -> list[str]:
    """Apps that are in blocked state from features.

    Only consider the apps that will be in blocked state after enabling the
    feature.
    """
    apps_to_remove = []
    for app_name in APPS_BLOCKED_WHEN_FEATURE_ENABLED:
        try:
            app = jhelper.get_application(app_name, model)
            LOG.debug("Application status for %s: %s", app_name, app.app_status.current)
            if app.app_status.current != "active":
                apps_to_remove.append(app_name)
        except ApplicationNotFoundException:
            pass
    return apps_to_remove


def remove_blocked_apps_from_role(
    external_keystone_model: str | None,
    is_region_controller: bool,
) -> list[str]:
    """Juju apps that are in blocked state because of the node role.

    Some OpenStack services may be disabled based on the node role.  For
    example, Keystone and Horizon will be the only services running on region
    controllers.

    Unfortunately we have to avoid Terraform schema changes, so the
    corresponding Juju applications will still be deployed, however the scale
    will be set to 0.
    """
    apps: list[str] = []
    if external_keystone_model:
        # Secondary region — Horizon and Keystone will be disabled.
        apps += [
            "keystone",
            "keystone-mysql",
            "keystone-mysql-router",
            "horizon",
            "horizon-mysql",
            "horizon-mysql-router",
        ]
    if is_region_controller:
        apps += [
            "cinder-mysql-router",
            "glance",
            "glance-mysql",
            "glance-mysql-router",
            "neutron",
            "neutron-mysql",
            "neutron-mysql-router",
            "nova",
            "nova-mysql",
            "nova-mysql-router",
            "nova-api-mysql",
            "nova-api-mysql-router",
            "nova-cell-mysql",
            "nova-cell-mysql-router",
            "placement",
            "placement-mysql",
            "placement-mysql-router",
        ]
    return apps


# This dict maps every databases that can be used by OpenStack services
# to the number of processes each service needs to the database.
CONNECTIONS = {
    "cinder": {
        "cinder-volume": 4,
        "cinder-k8s": 5,
    },
    "glance": {"glance-k8s": 5},
    # Horizon does not pool connections, actual value is 40
    # but set it to 20 because of max_pool_size multiplier
    "horizon": {"horizon-k8s": 20},
    "keystone": {"keystone-k8s": 5},
    "neutron": {"neutron-k8s": 8 * 2},
    # Nova k8s as multiple mysql routers
    # that also need to be factored in
    "nova": {"nova-k8s": 11 * 3},
    "placement": {"placement-k8s": 4},
}

DEFAULT_STORAGE_SINGLE_DATABASE = "20G"
# This dict holds default storage values for multi mysql mode
# If a service not specified, defaults to 1G
DEFAULT_STORAGE_MULTI_DATABASE = {"nova": "10G"}

RABBITMQ_STORAGE_KEY = "RabbitmqStorage"
DEFAULT_RABBITMQ_STORAGE = "4G"

# wait_until_desired_status overlays
# Traefik is very chatty on every update status hooks, making
# the wait_until_desired_status very hard to settle.
TRAEFIK_OVERLAY: ApplicationStatusOverlay = {
    "status": ["active", "maintenance"],
    "agent_status": ["idle", "executing"],
}
# Same for MySQL, but MySQL only changes agent_status, not
# status, making it more likely to be active.
MYSQL_OVERLAY: ApplicationStatusOverlay = {
    "status": ["active"],
    "agent_status": ["idle", "executing"],
}


def build_overlay_dict(apps: list[str]) -> dict[str, ApplicationStatusOverlay]:
    """Build the overlay dict for wait_until_desired_status."""
    overlay: dict[str, ApplicationStatusOverlay] = {}
    for app in apps:
        if app.startswith("traefik"):
            overlay[app] = TRAEFIK_OVERLAY
        elif app.endswith("mysql"):
            overlay[app] = MYSQL_OVERLAY
    return overlay


def endpoints_questions():
    return {
        "configure": ConfirmQuestion(
            "Configure endpoint services?",
            default_value=False,
        ),
    }


def endpoint_questions(endpoint: str):
    return {
        "configure_ip": ConfirmQuestion(
            f"Configure IP address for {endpoint} endpoint?",
            default_value=False,
        ),
        "ip": PromptQuestion(
            f"IP address for {endpoint} endpoint",
            description=(
                "The load-balancer IP address used by the service,"
                " it must match the network definition. Leave empty if not needed."
            ),
        ),
        "configure_hostname": ConfirmQuestion(
            f"Configure hostname for {endpoint} endpoint?",
            default_value=False,
        ),
        "hostname": PromptQuestion(
            f"Hostname for {endpoint} endpoint",
            description=(
                "The load-balancer hostname used by the service,"
                " it must match the network definition."
            ),
        ),
    }


def determine_target_topology(client: Client) -> str:
    """Determines the target topology.

    Use information from clusterdb to infer deployment
    topology.
    """
    control_nodes = client.cluster.list_nodes_by_role("control")
    compute_nodes = client.cluster.list_nodes_by_role("compute")
    region_controllers = client.cluster.list_nodes_by_role("region_controller")
    combined = {
        node["name"] for node in control_nodes + compute_nodes + region_controllers
    }
    host_total_ram = get_host_total_ram()
    host_cores = get_host_total_cores()
    if len(combined) == 1 and (
        host_cores < MULTI_MYSQL_CORE_THRESHOLD or host_total_ram < RAM_32_GB_IN_KB
    ):
        topology = "single"
    elif len(combined) < 10:
        topology = "multi"
    else:
        topology = "large"
    LOG.debug("Auto-detected topology: %s", topology)
    return topology


def compute_ha_scale(topology: str, control_nodes: int) -> int:
    if topology == "single" or control_nodes < 3:
        return 1
    return 3


def compute_os_api_scale(topology: str, control_nodes: int) -> int:
    if topology == "single":
        return 1
    if topology == "multi" or control_nodes < 3:
        return min(control_nodes, 3)
    if topology == "large":
        return min(control_nodes + 2, 7)
    raise ValueError(f"Unknown topology {topology}")


def compute_ingress_scale(topology: str, control_nodes: int) -> int:
    if topology == "single":
        return 1
    return min(control_nodes, 3)


def compute_resources_for_service(
    database: dict[str, int], max_pool_size: int
) -> tuple[int, int]:
    """Compute resources needed for a single unit service."""
    memory_needed = 0
    total_connections = 0
    for process in database.values():
        # each service needs, in the worst case, max_pool_size connections
        # per process, plus 1 for its mysql router, 1 for mysql router charm
        # 1 for the db charm
        nb_connections = max_pool_size * process + 3
        total_connections += nb_connections
        memory_needed += nb_connections * MB_BYTES_PER_CONNECTION
    return total_connections, memory_needed


def get_database_resource_dict(client: Client) -> dict[str, tuple[int, int]]:
    """Returns a dict containing the resource allocation for each database service.

    Resource allocation is only for a single unit service.
    """
    try:
        resource_dict = read_config(client, DATABASE_MEMORY_KEY)
    except ConfigItemNotFoundException:
        resource_dict = {}
    resource_dict.update(
        {
            service: compute_resources_for_service(connection, DATABASE_MAX_POOL_SIZE)
            for service, connection in CONNECTIONS.items()
        }
    )

    return resource_dict


def write_database_resource_dict(
    client: Client, resource_dict: dict[str, tuple[int, int]]
):
    """Write the resource allocation for each database service."""
    update_config(client, DATABASE_MEMORY_KEY, resource_dict)


def _calculate_mysql_tfvars(
    connections: int, memory: int, scale: int
) -> dict[str, int]:
    """Return the mysql-k8s tfvars for given resources."""
    return {
        "profile-limit-memory": math.ceil(memory * scale * DATABASE_OVERSIZE_FACTOR)
        + DATABASE_ADDITIONAL_BUFFER_SIZE,
        "experimental-max-connections": math.floor(
            connections * scale * DATABASE_OVERSIZE_FACTOR
        ),
    }


def get_database_resource_tfvars(
    many_mysql: bool,
    resource_dict: dict[str, tuple[int, int]],
    service_scale: typing.Callable[[str], int],
) -> dict[str, bool | dict]:
    """Create terraform variables related to database."""
    tfvars: dict[str, bool | dict] = {"many-mysql": many_mysql}

    if many_mysql:
        tfvars["mysql-config-map"] = {
            service: _calculate_mysql_tfvars(
                connections, memory, service_scale(service)
            )
            for service, (connections, memory) in resource_dict.items()
        }
    else:
        total_memory_needed = 0
        total_connections_needed = 0
        for service, (connections, memory) in resource_dict.items():
            scale_service_factor = service_scale(service)
            total_memory_needed += memory * scale_service_factor
            total_connections_needed += connections * scale_service_factor
        tfvars["mysql-config"] = _calculate_mysql_tfvars(
            total_connections_needed,
            total_memory_needed,
            1,  # Scale already accounted for in total computing
        )

    return tfvars


def get_database_storage_from_manifest(
    manifest: Manifest, many_mysql: bool
) -> dict[str, str]:
    """Get mysql-k8s storage from manifest file.

    For single mysql, return {"mysql": <size>}
    For multi mysql, return {"nova": <size>, "neutron": <size>,...}

    Raises ValueError if storage or storage-map are not in dict format.
    """
    mysql_k8s_from_manifest = manifest.core.software.charms.get("mysql-k8s")
    if not mysql_k8s_from_manifest:
        return {}

    # mysql-k8s storage/storage-map are extra fields not defined in
    # Manifest pydantic model.
    if not mysql_k8s_from_manifest.model_extra:
        return {}

    # Key will be storage for single mysql and storage-map for multi-mysql
    if not many_mysql and "storage" in mysql_k8s_from_manifest.model_extra:
        storage = mysql_k8s_from_manifest.model_extra.get("storage")
        if not isinstance(storage, dict):
            raise ValueError(
                "Incorrect mysql-k8s storage field in manifest, expected dict"
            )

        if storage_ := storage.get("database"):
            return {"mysql": storage_}

    elif many_mysql and "storage-map" in mysql_k8s_from_manifest.model_extra:
        storage_map = mysql_k8s_from_manifest.model_extra.get("storage-map")
        if not isinstance(storage_map, dict):
            raise ValueError(
                "Incorrect mysql-k8s storage-map field in manifest, expected dict"
            )

        storages = {
            service: storage_
            for service, storage in storage_map.items()
            if (storage_ := storage.get("database"))
        }
        return storages

    return {}


def get_database_default_storage_dict(many_mysql: bool) -> dict:
    """Get default storage values based on database topology."""
    if many_mysql:
        return DEFAULT_STORAGE_MULTI_DATABASE
    else:
        return {"mysql": DEFAULT_STORAGE_SINGLE_DATABASE}


def get_database_storage_dict(
    client: Client, many_mysql: bool, manifest: Manifest, default_storages: dict
) -> dict[str, str]:
    """Returns a dict containing the database storage.

    In single database, storage is retrieved for mysql.
    In multi-mysql, storage is retrieved for each service.
    """
    try:
        storage_dict_from_db = read_config(client, DATABASE_STORAGE_KEY)
    except ConfigItemNotFoundException:
        storage_dict_from_db = {}

    storage_from_manifest = get_database_storage_from_manifest(manifest, many_mysql)

    storage_dict = copy.deepcopy(default_storages)
    storage_dict.update(storage_dict_from_db)
    storage_dict.update(storage_from_manifest)

    return storage_dict


def write_database_storage_dict(client: Client, storage_dict: dict[str, str]):
    """Write the storage dict for each database."""
    update_config(client, DATABASE_STORAGE_KEY, storage_dict)


def get_rabbitmq_storage_from_manifest(manifest: Manifest) -> dict | None:
    """Extract rabbitmq-k8s storage from manifest if present."""
    rabbitmq_manifest = manifest.core.software.charms.get("rabbitmq-k8s")
    if not rabbitmq_manifest:
        return None
    if not rabbitmq_manifest.model_extra:
        return None
    storage = rabbitmq_manifest.model_extra.get("storage")
    if isinstance(storage, dict):
        return storage
    return None


def get_rabbitmq_storage_tfvars(client: Client, manifest: Manifest) -> dict:
    """Get terraform variables for rabbitmq storage.

    Returns the rabbitmq-storage tfvar based on priority:
    1. Previously persisted value from DB (if exists, manifest cannot change it
       due to the immutability check in is_skip)
    2. Manifest value for new deployments
    3. Default for new deployments only

    For existing deployments without previously configured storage,
    returns empty dict to avoid destructive PVC changes on upgrade.
    """
    try:
        storage_from_db = read_config(client, RABBITMQ_STORAGE_KEY)
    except ConfigItemNotFoundException:
        storage_from_db = None

    if storage_from_db:
        storage = storage_from_db
    else:
        # No previously stored value.  Only set storage for new clusters.
        # Existing clusters (CONFIG_KEY exists) must not receive a storage
        # value to avoid destructive PVC resize.
        try:
            read_config(client, CONFIG_KEY)
            return {}
        except ConfigItemNotFoundException:
            storage_from_manifest = get_rabbitmq_storage_from_manifest(manifest)
            storage = storage_from_manifest or {
                "rabbitmq-data": DEFAULT_RABBITMQ_STORAGE
            }

    update_config(client, RABBITMQ_STORAGE_KEY, storage)
    return {"rabbitmq-storage": storage}


def service_scale_function(
    os_api_scale: int, storage_scale: int
) -> typing.Callable[[str], int]:
    """Return a function that returns the scale for a service."""

    def service_scale(service: str) -> int:
        if service == "cinder":
            return os_api_scale + storage_scale
        return os_api_scale

    return service_scale


class DeployControlPlaneStep(BaseStep, JujuStepHelper):
    """Deploy OpenStack using Terraform cloud."""

    _CONFIG = CONFIG_KEY

    def __init__(
        self,
        deployment: Deployment,
        tfhelper: TerraformHelper,
        jhelper: JujuHelper,
        manifest: Manifest,
        topology: str,
        machine_model: str,
        proxy_settings: dict | None = None,
        is_region_controller: bool = False,
    ):
        super().__init__(
            "Deploying OpenStack Control Plane",
            "Deploying OpenStack Control Plane to Kubernetes (this may take a while)",
        )
        self.deployment = deployment
        self.client = deployment.get_client()
        self.storage_manager = deployment.get_storage_manager()
        self.ovn_manager = deployment.get_ovn_manager()
        self.tfhelper = tfhelper
        self.jhelper = jhelper
        self.manifest = manifest
        self.topology = topology
        self.machine_model = machine_model
        self.proxy_settings = proxy_settings or {}
        self.model = OPENSTACK_MODEL
        self.cloud = K8SHelper.get_cloud(deployment.name)
        self.database = DEFAULT_DATABASE_TOPOLOGY
        self.external_keystone_model = deployment.external_keystone_model
        self.is_region_controller = is_region_controller

    def get_storage_tfvars(self, storage_nodes: list[dict]) -> dict:
        """Create terraform variables related to storage."""
        tfvars: dict[str, str | bool | int | list[str]] = {}
        if storage_nodes:
            model_with_owner = self.get_model_name_with_owner(self.machine_model)
            tfvars["enable-ceph"] = True
            tfvars["ceph-offer-url"] = f"{model_with_owner}.{microceph.APPLICATION}"
            tfvars["ceph-nfs-offer-url"] = (
                f"{model_with_owner}.{microceph.NFS_OFFER_NAME}"
            )
            tfvars["ceph-rgw-offer-url"] = (
                f"{model_with_owner}.{microceph.RGW_OFFER_NAME}"
            )
            tfvars["ceph-osd-replication-count"] = microceph.ceph_replica_scale(
                len(storage_nodes)
            )
            tfvars["enable-cinder-volume"] = True
            urls = [f"{model_with_owner}.cinder-volume"]
            principal_apps = self.storage_manager.list_principal_applications(
                self.deployment
            )
            for model, app in principal_apps:
                model_with_owner = self.get_model_name_with_owner(model)
                url = f"{model_with_owner}.{app}"
                if url not in urls:
                    urls.append(url)

            tfvars["cinder-volume-offer-urls"] = urls
        else:
            tfvars["enable-ceph"] = False
            tfvars["enable-cinder-volume"] = False

        return tfvars

    def get_network_tfvars(self) -> dict:
        """Create terraform variables related to network."""
        return self.ovn_manager.get_control_plane_tfvars(self.deployment, self.jhelper)

    def _get_database_resource_tfvars(
        self, service_scale: typing.Callable[[str], int]
    ) -> dict:
        """Create terraform variables related to database resources."""
        many_mysql = self.database == "multi"
        resource_dict = get_database_resource_dict(self.client)
        write_database_resource_dict(self.client, resource_dict)
        return get_database_resource_tfvars(many_mysql, resource_dict, service_scale)

    def _get_database_storage_map_tfvars(self) -> dict:
        """Create terraform variables related to database storage."""
        many_mysql = self.database == "multi"
        storage_defaults = get_database_default_storage_dict(many_mysql)
        storage_dict = get_database_storage_dict(
            self.client, many_mysql, self.manifest, storage_defaults
        )
        write_database_storage_dict(self.client, storage_dict)

        if many_mysql:
            storage_map = {
                service: {"database": storage}
                for service, storage in storage_dict.items()
            }
            return {"mysql-storage-map": storage_map}
        else:
            return {"mysql-storage": {"database": storage_dict.get("mysql")}}

    def get_database_tfvars(self, service_scale: typing.Callable[[str], int]) -> dict:
        """Create terraform variables related to database."""
        database_tfvars = self._get_database_resource_tfvars(service_scale)
        database_tfvars.update(self._get_database_storage_map_tfvars())
        return database_tfvars

    def get_region_tfvars(self) -> dict:
        """Create terraform variables related to region."""
        return {"region": read_config(self.client, REGION_CONFIG_KEY)["region"]}

    def get_endpoints_tfvars(self) -> dict:
        """Create terraform variables related to endpoints."""
        try:
            endpoints_config = read_config(self.client, ENDPOINTS_CONFIG_KEY)
        except ConfigItemNotFoundException:
            return {}

        if not endpoints_config.get("configure", False):
            # No endpoints configured, explicitly clear traefik configs
            # to remove any previously computed values from source tracking
            return {
                "traefik-public-config": None,
                "traefik-config": None,
                "traefik-rgw-config": None,
            }

        tfvars: dict[str, dict] = {}

        for endpoint in INGRESS_ENDPOINT_TYPES:
            config_name = INGRESS_ENDPOINT_TERRAFORM_MAP[endpoint]
            endpoint_config = endpoints_config.get(get_ingress_endpoint_key(endpoint))
            if not endpoint_config:
                continue
            hostname = endpoint_config.get("hostname")
            ip = endpoint_config.get("ip")
            config = tfvars.setdefault(config_name, {})
            if endpoint_config.get("configure_hostname") and hostname:
                config["external_hostname"] = hostname
            if endpoint_config.get("configure_ip") and ip:
                config["loadbalancer_annotations"] = "metallb.io/loadBalancerIPs=" + ip
        return tfvars

    def remove_blocked_apps_from_features(self) -> list:
        """Apps that are in blocked state from features."""
        return remove_blocked_apps_from_features(self.jhelper, self.model)

    def remove_blocked_apps_from_role(self) -> list:
        """Juju apps that are in blocked state because of the node role."""
        return remove_blocked_apps_from_role(
            self.external_keystone_model, self.is_region_controller
        )

    def is_skip(self, context: StepContext) -> Result:
        """Determines if the step should be skipped or not.

        :return: ResultType.SKIPPED if the Step should be skipped,
                ResultType.COMPLETED or ResultType.FAILED otherwise
        """
        self.update_status(context, "determining appropriate configuration")
        try:
            previous_config = read_config(self.client, TOPOLOGY_KEY)
            self.database = previous_config.get("database", DEFAULT_DATABASE_TOPOLOGY)
            LOG.debug("Database topology: %s", self.database)
        except ConfigItemNotFoundException:
            # Config was never registered in database
            previous_config = {}

        determined_topology = determine_target_topology(self.client)

        if self.topology == "auto":
            self.topology = determined_topology
        LOG.debug("Topology: %s", self.topology)

        # Check for storage size modifications in manifest
        # TODO: Force flag to update storage sizes once resize on k8s
        # is figured out
        modified = check_storage_modifications_in_manifest(
            self.client, self.manifest, self.tfhelper.tfvar_map, CONFIG_KEY
        )
        if modified:
            return Result(
                ResultType.FAILED,
                "Storage sizes are immutable and cannot be modified"
                f" in manifest: {', '.join(modified)}",
            )

        return Result(ResultType.COMPLETED)

    @tenacity.retry(
        wait=tenacity.wait_fixed(60),
        stop=tenacity.stop_after_delay(300),
        retry=tenacity.retry_if_exception_type(TerraformStateLockedException),
        retry_error_callback=convert_retry_failure_as_result,
    )
    def run(self, context: StepContext) -> Result:
        """Execute configuration using terraform."""
        # TODO(jamespage):
        # This needs to evolve to add support for things like:
        # - Enabling/disabling specific services
        update_config(
            self.client,
            TOPOLOGY_KEY,
            {"topology": self.topology, "database": self.database},
        )

        self.update_status(context, "fetching cluster nodes")
        control_nodes = self.client.cluster.list_nodes_by_role("control")
        storage_nodes = self.client.cluster.list_nodes_by_role("storage")
        region_controllers = self.client.cluster.list_nodes_by_role("region_controller")

        self.update_status(context, "computing deployment sizing")
        model_config = dict(
            self.manifest.core.software.juju.bootstrap_model_configs.get(
                OPENSTACK_MODEL, {}
            )
        )
        model_config.update(convert_proxy_to_model_configs(self.proxy_settings))
        model_config.update({"workload-storage": K8SHelper.get_default_storageclass()})
        update_config(self.client, OPENSTACK_MODEL_CONFIG_KEY, model_config)
        os_api_scale = compute_os_api_scale(
            self.topology, len(control_nodes) or len(region_controllers)
        )
        extra_tfvars = self.get_storage_tfvars(storage_nodes)
        try:
            charm_base = self.jhelper.get_deployment_charm_base(
                self.machine_model, "cinder", application_model=self.model
            )
        except JujuException as e:
            return Result(ResultType.FAILED, str(e))
        extra_tfvars["base"] = charm_base
        extra_tfvars.update(self.get_network_tfvars())
        extra_tfvars.update(self.get_region_tfvars())

        # This is used to calculate the "experimental-max-connections" mysql setting.
        extra_tfvars.update(
            self.get_database_tfvars(
                service_scale_function(os_api_scale, len(storage_nodes))
            )
        )
        extra_tfvars.update(self.get_endpoints_tfvars())
        extra_tfvars.update(get_rabbitmq_storage_tfvars(self.client, self.manifest))
        extra_tfvars.update(
            {
                "model": self.model,
                "cloud": self.cloud,
                "credential": f"{self.cloud}{CREDENTIAL_SUFFIX}",
                "config": model_config,
                "ha-scale": compute_ha_scale(
                    self.topology, len(control_nodes) or len(region_controllers)
                ),
                "os-api-scale": os_api_scale,
                "ingress-scale": compute_ingress_scale(
                    self.topology, len(control_nodes) or len(region_controllers)
                ),
                "is-region-controller": bool(region_controllers),
            }
        )
        if self.external_keystone_model:
            # The model name is expected to contain the controller and owner, e.g.:
            #   controller:owner/model
            m = self.external_keystone_model
            LOG.info(
                "The Terraform Juju provider does not currently support "
                "cross-controller relations: "
                "https://github.com/juju/terraform-provider-juju/issues/805"
            )
            LOG.info(
                "The following offers must be consumed manually: "
                "%s.keystone-credentials, %s.keystone-endpoints "
                "%s.keystone-ops, %s.cert-distributor",
                m,
                m,
                m,
                m,
            )
            extra_tfvars.update(
                {
                    "is-secondary-region": True,
                    # TODO: Uncomment the following lines when cross-controller
                    # relation support gets added to the Terraform Juju provider:
                    #   https://github.com/juju/terraform-provider-juju/issues/805
                    # The relations must be defined manually in the meantime.
                    #
                    # "external-keystone-offer-url":
                    #   f"{m}.keystone-credentials",
                    # "external-keystone-endpoints-offer-url":
                    #   f"{m}.keystone-endpoints",
                    # "external-keystone-ops-offer-url":
                    #   f"{m}.keystone-ops",
                    # "external-cert-distributor-offer-url":
                    #   f"{m}.cert-distributor",
                }
            )
        self.update_status(context, "deploying services")
        try:
            self.tfhelper.update_tfvars_and_apply_tf(
                self.client,
                self.manifest,
                tfvar_config=self._CONFIG,
                override_tfvars=extra_tfvars,
                reporter=context.reporter,
            )
        except TerraformException as e:
            LOG.warning("Error configuring cloud: %r", e)
            return Result(ResultType.FAILED, str(e))

        apps = self.jhelper.get_application_names(self.model)
        if not extra_tfvars.get("enable-cinder-volume") and "cinder" in apps:
            # Cinder will be blocked in this case
            apps.remove("cinder")
        apps = list(set(apps) - set(self.remove_blocked_apps_from_features()))
        apps = list(set(apps) - set(self.remove_blocked_apps_from_role()))
        # Neutron remains blocked until the MicroOVN relation is established.
        apps = list(set(apps) - {"neutron"})

        LOG.debug("Applications monitored for readiness: %s", apps)
        status_queue: queue.Queue[str] = queue.Queue()
        task = update_status_background(self, apps, status_queue, context.status)
        try:
            self.jhelper.wait_until_active(
                self.model,
                apps,
                timeout=OPENSTACK_DEPLOY_TIMEOUT,
                queue=status_queue,
                overlay=build_overlay_dict(apps),
            )
        except (JujuWaitException, TimeoutError) as e:
            LOG.warning("Timed out waiting to deploy OpenStack control plane: %r", e)
            return Result(ResultType.FAILED, str(e))
        finally:
            task.stop()

        return Result(ResultType.COMPLETED)


class OpenStackPatchLoadBalancerServicesIPStep(PatchLoadBalancerServicesIPStep):
    def services(self):
        """List of services to patch."""
        services = ["traefik", "traefik-public", "rabbitmq"]
        if self.client.cluster.list_nodes_by_role("storage"):
            services.append("traefik-rgw")
        return services

    def model(self):
        """Name of the model to use."""
        return OPENSTACK_MODEL


class OpenStackPatchLoadBalancerServicesIPPoolStep(PatchLoadBalancerServicesIPPoolStep):
    def __init__(
        self,
        client: Client,
        pool_name: str,
    ):
        super().__init__(client, pool_name)

    def services(self):
        """List of services to patch."""
        services = ["traefik-public"]
        if self.client.cluster.list_nodes_by_role("storage"):
            services.append("traefik-rgw")
        return services

    def model(self):
        """Name of the model to use."""
        return OPENSTACK_MODEL


class ReapplyOpenStackTerraformPlanStep(BaseStep, JujuStepHelper):
    """Reapply OpenStack Terraform plan."""

    _CONFIG = CONFIG_KEY

    def __init__(
        self,
        deployment: Deployment,
        client: Client,
        tfhelper: TerraformHelper,
        jhelper: JujuHelper,
        manifest: Manifest,
        machine_model: str,
    ):
        super().__init__(
            "Applying Control plane Terraform plan",
            "Applying Control plane Terraform plan (this may take a while)",
        )
        self.deployment = deployment
        self.client = client
        self.storage_manager = deployment.get_storage_manager()
        self.tfhelper = tfhelper
        self.jhelper = jhelper
        self.manifest = manifest
        self.model = OPENSTACK_MODEL
        self.machine_model = machine_model
        self.external_keystone_model = deployment.external_keystone_model

    def get_storage_tfvars(self, storage_nodes: list[dict]) -> dict:
        """Create terraform variables related to storage."""
        tfvars: dict[str, str | bool | int | list[str]] = {}
        if storage_nodes:
            model_with_owner = self.get_model_name_with_owner(self.machine_model)
            tfvars["enable-ceph"] = True
            tfvars["ceph-offer-url"] = f"{model_with_owner}.{microceph.APPLICATION}"
            tfvars["ceph-nfs-offer-url"] = (
                f"{model_with_owner}.{microceph.NFS_OFFER_NAME}"
            )
            tfvars["ceph-rgw-offer-url"] = (
                f"{model_with_owner}.{microceph.RGW_OFFER_NAME}"
            )
            tfvars["ceph-osd-replication-count"] = microceph.ceph_replica_scale(
                len(storage_nodes)
            )
            tfvars["enable-cinder-volume"] = True
            urls = [f"{model_with_owner}.cinder-volume"]
            principal_apps = self.storage_manager.list_principal_applications(
                self.deployment
            )
            for model, app in principal_apps:
                model_with_owner = self.get_model_name_with_owner(model)
                url = f"{model_with_owner}.{app}"
                if url not in urls:
                    urls.append(url)

            tfvars["cinder-volume-offer-urls"] = urls
        else:
            tfvars["enable-ceph"] = False
            tfvars["enable-cinder-volume"] = False

        return tfvars

    def _get_extra_tfvars_from_manifest(self) -> dict:
        updates: dict = {}
        if not self.manifest:
            return updates

        if self.manifest.core.config.pci and self.manifest.core.config.pci.aliases:
            updates["nova-config"] = {
                "pci-aliases": json.dumps(self.manifest.core.config.pci.aliases),
            }

        return updates

    def run(self, context: StepContext) -> Result:
        """Reapply Terraform plan if there are changes in tfvars."""
        try:
            self.update_status(context, "deploying services")
            override_tfvars = self._get_extra_tfvars_from_manifest()

            # Add storage tfvars for backward compatiblity
            storage_nodes = self.client.cluster.list_nodes_by_role("storage")
            override_tfvars.update(self.get_storage_tfvars(storage_nodes))

            self.tfhelper.update_tfvars_and_apply_tf(
                self.client,
                self.manifest,
                tfvar_config=self._CONFIG,
                override_tfvars=override_tfvars,
                reporter=context.reporter,
            )
        except TerraformException as e:
            LOG.warning("Error reconfiguring cloud: %r", e)
            return Result(ResultType.FAILED, str(e))

        storage_nodes = self.client.cluster.list_nodes_by_role("storage")
        # Remove cinder from apps to wait on if no storage nodes
        apps = self.jhelper.get_application_names(self.model)
        if not storage_nodes and "cinder" in apps:
            apps.remove("cinder")
        apps = list(
            set(apps) - set(remove_blocked_apps_from_features(self.jhelper, self.model))
        )
        apps = list(
            set(apps)
            - set(
                remove_blocked_apps_from_role(
                    self.external_keystone_model,
                    bool(self.client.cluster.list_nodes_by_role("region_controller")),
                )
            )
        )
        # Neutron remains blocked until the MicroOVN relation is established.
        apps = list(set(apps) - {"neutron"})
        LOG.debug("Application monitored for readiness: %s", apps)
        pre_status: dict[str, str] = {}
        try:
            pre_status = self.jhelper.snapshot_workload_status(self.model, apps)
        except Exception:
            LOG.debug("Could not fetch pre-wait status", exc_info=True)
        LOG.debug("Pre-wait workload status for %s: %s", self.model, pre_status)
        status_queue: queue.Queue[str] = queue.Queue()
        task = update_status_background(self, apps, status_queue, context.status)
        try:
            self.jhelper.wait_until_active(
                self.model,
                apps,
                timeout=OPENSTACK_DEPLOY_TIMEOUT,
                queue=status_queue,
                overlay=build_pre_status_overlay(
                    apps, pre_status, build_overlay_dict(apps)
                ),
            )
        except (JujuWaitException, TimeoutError) as e:
            LOG.debug("Timed out waiting for reapplying OpenStack control plane: %r", e)
            return Result(ResultType.FAILED, str(e))
        finally:
            task.stop()

        return Result(ResultType.COMPLETED)


class UpdateOpenStackModelConfigStep(BaseStep):
    """Update OpenStack ModelConfig via Terraform plan."""

    _CONFIG = CONFIG_KEY

    def __init__(
        self,
        deployment: Deployment,
        tfhelper: TerraformHelper,
        manifest: Manifest,
        model_config: dict | None = None,
    ):
        super().__init__(
            "Update OpenStack model config",
            "Updating OpenStack model config related to proxy",
        )
        self.client = deployment.get_client()
        self.tfhelper = tfhelper
        self.manifest = manifest
        self.deployment = deployment
        self.model_config = model_config or {}

    def is_skip(self, context: StepContext) -> Result:
        """Determines if the step should be skipped or not.

        The openstack terraform plan only exists once the control plane has
        been deployed. On bootstrapped-but-not-deployed clusters (e.g. MAAS
        where bootstrap and deploy are separate commands), running this step
        would create a partial TerraformVarsOpenstack entry that lacks values
        computed by DeployControlPlaneStep (model, cloud, credential, offer
        URLs) and would make cluster deploy treat the cluster as deployed.
        The proxy is picked up by DeployControlPlaneStep at deploy time.

        :return: ResultType.SKIPPED if the openstack plan was never applied,
                ResultType.COMPLETED otherwise
        """
        try:
            read_config(self.client, self._CONFIG)
        except ConfigItemNotFoundException:
            return Result(ResultType.SKIPPED, "OpenStack plan not applied yet")
        return Result(ResultType.COMPLETED)

    def run(self, context: StepContext) -> Result:
        """Apply model configs to openstack terraform plan."""
        try:
            try:
                final_config = dict(
                    read_config(self.client, OPENSTACK_MODEL_CONFIG_KEY)
                )
            except ConfigItemNotFoundException:
                # Backward compatibility: OPENSTACK_MODEL_CONFIG_KEY is absent on
                # deployments predating this change. Reconstruct the baseline
                # following the same priority order as DeployControlPlaneStep:
                # manifest bootstrap_model_configs → proxy settings → workload-storage.
                # This ensures the targeted terraform apply doesn't drop existing
                # model config keys. The key will be persisted after this run so
                # subsequent calls take the fast path.
                final_config = dict(
                    self.manifest.core.software.juju.bootstrap_model_configs.get(
                        OPENSTACK_MODEL, {}
                    )
                )
                final_config.update(
                    convert_proxy_to_model_configs(self.deployment.get_proxy_settings())
                )
                final_config["workload-storage"] = K8SHelper.get_default_storageclass()
            final_config.update(self.model_config)
            update_config(self.client, OPENSTACK_MODEL_CONFIG_KEY, final_config)
            override_tfvars = {"config": final_config}
            self.tfhelper.update_tfvars_and_apply_tf(
                self.client,
                self.manifest,
                tfvar_config=self._CONFIG,
                override_tfvars=override_tfvars,
                tf_apply_extra_args=["-target=juju_model.sunbeam"],
                reporter=context.reporter,
            )
            return Result(ResultType.COMPLETED)
        except TerraformException as e:
            LOG.warning("Error updating modelconfigs for OpenStack plan: %r", e)
            return Result(ResultType.FAILED, str(e))


def region_questions():
    return {
        "region": PromptQuestion(
            "Enter a region name (cannot be changed later)",
            default_value=DEFAULT_REGION,
            description=(
                "A region is general division of OpenStack services. It cannot"
                " be changed once set."
            ),
        )
    }


class PromptRegionStep(BaseStep):
    """Prompt user for region."""

    def __init__(
        self,
        client: Client,
        manifest: Manifest | None = None,
        accept_defaults: bool = False,
    ):
        super().__init__("Region", "Query user for region")
        self.client = client
        self.manifest = manifest
        self.accept_defaults = accept_defaults
        self.variables: dict = {}

    def prompt(
        self,
        console: Console | None = None,
        show_hint: bool = False,
    ) -> None:
        """Determines if the step can take input from the user.

        Prompts are used by Steps to gather the necessary input prior to
        running the step. Steps should not expect that the prompt will be
        available and should provide a reasonable default where possible.
        """
        self.variables = load_answers(self.client, REGION_CONFIG_KEY)

        if region := self.variables.get("region"):
            # Region cannot be modified once set
            LOG.debug("Region is already set to %s", region)
            return
        preseed = {}
        if self.manifest:
            preseed["region"] = self.manifest.core.config.region

        region_bank = QuestionBank(
            questions=region_questions(),
            console=console,
            preseed=preseed,
            previous_answers=self.variables,
            accept_defaults=self.accept_defaults,
            show_hint=show_hint,
        )
        self.variables["region"] = region_bank.region.ask()
        write_answers(self.client, REGION_CONFIG_KEY, self.variables)

    def has_prompts(self) -> bool:
        """Returns true if the step has prompts that it can ask the user.

        :return: True if the step can ask the user for prompts,
                 False otherwise
        """
        return True

    def run(self, context: StepContext) -> Result:
        """Run the step to completion.

        Invoked when the step is run and returns a ResultType to indicate
        :return:
        """
        return Result(ResultType.COMPLETED, f"Region set to {self.variables['region']}")


class EndpointsConfigurationStep(BaseStep):
    """Prompt user for endpoints configuration."""

    def __init__(
        self,
        client: Client,
        manifest: Manifest | None = None,
        accept_defaults: bool = False,
    ):
        super().__init__("Endpoints", "Query user for endpoints configuration")
        self.client = client
        self.manifest = manifest
        self.accept_defaults = accept_defaults
        self.variables: dict = {}

    def prompt(
        self,
        console: Console | None = None,
        show_hint: bool = False,
    ) -> None:
        """Determines if the step can take input from the user.

        Prompts are used by Steps to gather the necessary input prior to
        running the step. Steps should not expect that the prompt will be
        available and should provide a reasonable default where possible.
        """
        self.variables = load_answers(self.client, ENDPOINTS_CONFIG_KEY)

        preseed = {}
        if self.manifest and (endpoints := self.manifest.core.config.endpoints):
            preseed = {
                name: values
                for name, values in endpoints.model_dump(
                    exclude={"pools"}, exclude_none=True
                ).items()
                if values
            }

        manifest_configured = False

        if preseed:
            preseed["configure"] = True
            manifest_configured = True

        configure_endpoint_bank = QuestionBank(
            questions=endpoints_questions(),
            console=console,
            preseed=preseed,
            previous_answers=self.variables,
            accept_defaults=self.accept_defaults,
            show_hint=show_hint,
        )

        if self.manifest is None and not self.accept_defaults:
            self.variables["configure"] = configure_endpoint_bank.configure.ask()
        else:
            self.variables["configure"] = preseed.get(
                "configure", self.variables.get("configure", False)
            )

        if not self.variables["configure"]:
            # Clear all endpoint data when user chooses not to configure endpoints
            self.variables = {"configure": False}
            write_answers(self.client, ENDPOINTS_CONFIG_KEY, self.variables)
            return

        for endpoint in INGRESS_ENDPOINT_TYPES:
            self._configure_endpoint(
                endpoint, preseed, manifest_configured, console, show_hint
            )

        write_answers(self.client, ENDPOINTS_CONFIG_KEY, self.variables)

    def _validate_endpoint(self, endpoint: str, ip: str) -> bool:
        """Validate the endpoint IP address is part of the expected space."""
        raise NotImplementedError

    def _configure_endpoint(
        self,
        endpoint: str,
        preseed: dict,
        manifest_configured: bool,
        console: Console | None,
        show_hint: bool,
    ) -> None:
        """Configure a single endpoint with IP and hostname settings."""
        key = get_ingress_endpoint_key(endpoint)
        endpoint_question = endpoint_questions(endpoint)
        endpoint_preseed = self._prepare_endpoint_preseed(
            preseed, key, endpoint_question, manifest_configured
        )

        endpoint_bank = QuestionBank(
            questions=endpoint_question,
            console=console,
            preseed=endpoint_preseed,
            previous_answers=self.variables.get(key, {}),
            accept_defaults=self.accept_defaults,
            show_hint=show_hint,
        )

        self.variables[key] = {}
        self._configure_endpoint_ip(endpoint, endpoint_bank, key, manifest_configured)
        self._configure_endpoint_hostname(endpoint_bank, key)

    def _prepare_endpoint_preseed(
        self,
        preseed: dict,
        key: str,
        endpoint_question: dict,
        manifest_configured: bool,
    ) -> dict:
        """Prepare preseed data for endpoint configuration."""
        endpoint_preseed = preseed.get(key.replace("-", "_")) or {}
        if manifest_configured:
            for question in endpoint_question:
                if question.startswith("configure"):
                    continue
                endpoint_preseed["configure_" + question] = bool(
                    endpoint_preseed.get(question)
                )
        return endpoint_preseed

    def _configure_endpoint_ip(
        self,
        endpoint: str,
        endpoint_bank: QuestionBank,
        key: str,
        manifest_configured: bool,
    ) -> None:
        """Configure IP address for an endpoint with validation."""
        configure_ip = endpoint_bank.configure_ip.ask()
        self.variables[key]["configure_ip"] = configure_ip

        if not configure_ip:
            self.variables[key]["ip"] = None
            return

        ip = self._get_valid_ip(endpoint, endpoint_bank, manifest_configured)
        self.variables[key]["ip"] = str(ip) if ip else None

    def _get_valid_ip(
        self, endpoint: str, endpoint_bank: QuestionBank, manifest_configured: bool
    ) -> str | None:
        """Get a valid IP address from user input with validation loop."""
        ip = endpoint_bank.ip.ask()

        while ip:
            try:
                if self._validate_endpoint(endpoint, ip):
                    return ip

                if manifest_configured:
                    raise SunbeamException(
                        f"Invalid IP address for {endpoint} endpoint: {ip}"
                    )

                LOG.warning(
                    "Invalid IP address for %s endpoint: %s, "
                    "IP is not in the configured load balancer range",
                    endpoint,
                    ip,
                )
                ip = endpoint_bank.ip.ask()

            except (ValueError, SunbeamException) as e:
                if manifest_configured:
                    raise e

                LOG.warning(
                    "Invalid IP address for %s endpoint: %s, error: %r",
                    endpoint,
                    ip,
                    e,
                )
                ip = endpoint_bank.ip.ask()

        return ip

    def _configure_endpoint_hostname(
        self, endpoint_bank: QuestionBank, key: str
    ) -> None:
        """Configure hostname for an endpoint."""
        configure_hostname = endpoint_bank.configure_hostname.ask()
        self.variables[key]["configure_hostname"] = configure_hostname

        if not configure_hostname:
            return

        hostname = self._get_valid_hostname(endpoint_bank)
        self.variables[key]["hostname"] = hostname

    def _get_valid_hostname(self, endpoint_bank: QuestionBank) -> str:
        """Get a valid hostname from user input with validation loop."""
        hostname = endpoint_bank.hostname.ask()

        while not hostname:
            LOG.warning("Hostname cannot be empty, please enter a valid hostname")
            hostname = endpoint_bank.hostname.ask()

        return hostname

    def has_prompts(self) -> bool:
        """Returns true if the step has prompts that it can ask the user.

        :return: True if the step can ask the user for prompts,
                 False otherwise
        """
        return True


def validate_database_topologies(database: str):
    """Checkf if topology is either single or multi."""
    if database not in ["single", "multi"]:
        raise ValueError("Database topology should be single or multi.")


def database_topology_questions():
    return {
        "database": PromptQuestion(
            "Enter database topology: single/multi (cannot be changed later)",
            default_value=DEFAULT_DATABASE_TOPOLOGY,
            validation_function=validate_database_topologies,
            description=(
                "This will configure number of databases, single for entire cluster "
                "or multiple databases with one per openstack service."
            ),
        )
    }


class PromptDatabaseTopologyStep(BaseStep):
    """Prompt user for database topology."""

    def __init__(
        self,
        client: Client,
        manifest: Manifest | None = None,
        accept_defaults: bool = False,
    ):
        super().__init__("Database", "Query user for database topology")
        self.client = client
        self.manifest = manifest
        self.accept_defaults = accept_defaults
        self.variables: dict = {}

    def prompt(
        self,
        console: Console | None = None,
        show_hint: bool = False,
    ) -> None:
        """Determines if the step can take input from the user.

        Prompts are used by Steps to gather the necessary input prior to
        running the step. Steps should not expect that the prompt will be
        available and should provide a reasonable default where possible.
        """
        self.variables = load_answers(self.client, TOPOLOGY_KEY)

        if database := self.variables.get("database"):
            # Region cannot be modified once set
            LOG.debug("Database topology is already set to %s", database)
            return

        preseed = {}
        if self.manifest:
            preseed["database"] = self.manifest.core.config.database

        database_topology_bank = QuestionBank(
            questions=database_topology_questions(),
            console=console,
            preseed=preseed,
            previous_answers=self.variables,
            accept_defaults=self.accept_defaults,
            show_hint=show_hint,
        )
        self.variables["database"] = database_topology_bank.database.ask()
        write_answers(self.client, TOPOLOGY_KEY, self.variables)

    def has_prompts(self) -> bool:
        """Returns true if the step has prompts that it can ask the user.

        :return: True if the step can ask the user for prompts,
                 False otherwise
        """
        return True

    def run(self, context: StepContext) -> Result:
        """Run the step to completion.

        Invoked when the step is run and returns a ResultType to indicate
        :return:
        """
        return Result(
            ResultType.COMPLETED,
            f"Database topology set to {self.variables['database']}",
        )


class DestroyControlPlaneStep(BaseStep):
    _MODEL = OPENSTACK_MODEL

    def __init__(
        self,
        deployment: Deployment,
        tfhelper: TerraformHelper,
        jhelper: JujuHelper,
    ):
        super().__init__(
            "Destroying OpenStack Control Plane", "Destroying OpenStack Control Plane"
        )
        self.deployment = deployment
        self.tfhelper = tfhelper
        self.jhelper = jhelper
        self._has_tf_resources = False
        self._has_juju_resources = False

    def is_skip(self, context: StepContext) -> Result:
        """Determines if the step should be skipped or not.

        :return: ResultType.SKIPPED if the Step should be skipped,
                ResultType.COMPLETED or ResultType.FAILED otherwise
        """
        try:
            state = self.tfhelper.pull_state()
            self._has_tf_resources = bool(state.get("resources"))
        except TerraformException:
            LOG.debug("Failed to pull state", exc_info=True)

        self._has_juju_resources = self.jhelper.model_exists(self._MODEL)

        if not self._has_tf_resources and not self._has_juju_resources:
            return Result(ResultType.SKIPPED)

        return Result(ResultType.COMPLETED)

    def run(self, context: StepContext) -> Result:
        """Run the step to completion.

        Invoked when the step is run and returns a ResultType to indicate

        :return:
        """
        if self._has_tf_resources:
            try:
                self.tfhelper.destroy(reporter=context.reporter)
            except TerraformException as e:
                LOG.warning("Error destroying cloud: %r", e)
                return Result(ResultType.FAILED, str(e))

        timeout_factor = 0.8

        try:
            self.jhelper.wait_model_gone(
                OPENSTACK_MODEL, int(OPENSTACK_DESTROY_TIMEOUT * timeout_factor)
            )
        except TimeoutError:
            LOG.debug(
                "Timeout waiting for model to be removed, trying through provider sdk"
            )
            if not self.jhelper.model_exists(self._MODEL):
                return Result(ResultType.COMPLETED)
            self.jhelper.destroy_model(self._MODEL, destroy_storage=True, force=True)
            try:
                self.jhelper.wait_model_gone(
                    OPENSTACK_MODEL,
                    int(OPENSTACK_DESTROY_TIMEOUT * (1 - timeout_factor)),
                )
            except TimeoutError:
                return Result(
                    ResultType.FAILED,
                    "Timeout waiting for model to be removed, please check manually",
                )
        return Result(ResultType.COMPLETED)
