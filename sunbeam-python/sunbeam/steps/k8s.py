# SPDX-FileCopyrightText: 2024 - Canonical Ltd
# SPDX-License-Identifier: Apache-2.0

import ipaddress
import logging
import subprocess
import time
import typing
import uuid

import jubilant
import tenacity
import yaml
from requests.models import HTTPError
from rich.console import Console

from sunbeam.clusterd.client import Client
from sunbeam.clusterd.service import (
    ClusterServiceUnavailableException,
    ConfigItemNotFoundException,
    NodeNotExistInClusterException,
    TerraformPlanLockConflictException,
)
from sunbeam.core.common import (
    AnyAddress,
    BaseStep,
    Result,
    ResultType,
    Role,
    Status,
    StepContext,
    SunbeamException,
    exclude_ips_from_ranges,
    ip_in_ranges,
    read_config,
    split_ip_ranges,
    update_config,
    validate_cidr_or_ip_ranges,
)
from sunbeam.core.deployment import Deployment, Networks
from sunbeam.core.juju import (
    ActionFailedException,
    ApplicationNotFoundException,
    JujuException,
    JujuHelper,
    JujuStepHelper,
    LeaderNotFoundException,
    MachineNotFoundException,
    ModelNotFoundException,
    UnsupportedKubeconfigException,
)
from sunbeam.core.k8s import (
    CREDENTIAL_SUFFIX,
    DEPLOYMENT_LABEL,
    HOSTNAME_LABEL,
    K8S_CLOUD_SUFFIX,
    K8S_KUBECONFIG_KEY,
    LOADBALANCER_QUESTION_DESCRIPTION,
    PINNED_POOL_SOURCE_LABEL,
    K8SError,
    K8SHelper,
    K8SNodeNotFoundError,
    cordon,
    drain,
    fetch_pods,
    fetch_pods_for_eviction,
    find_node,
    list_nodes,
    uncordon,
)
from sunbeam.core.manifest import Manifest
from sunbeam.core.openstack import (
    INGRESS_ENDPOINT_APPLICATION_MAP,
    OPENSTACK_MODEL,
    get_pinned_endpoint_ips,
)
from sunbeam.core.questions import (
    PromptQuestion,
    QuestionBank,
    load_answers,
    write_answers,
)
from sunbeam.core.steps import (
    DeployMachineApplicationStep,
    DestroyMachineApplicationStep,
    RemoveMachineUnitsStep,
)
from sunbeam.core.terraform import TerraformHelper
from sunbeam.lazy import LazyImport

if typing.TYPE_CHECKING:
    import lightkube.config.kubeconfig as l_kubeconfig
    import lightkube.core.client as l_client
    import lightkube.core.exceptions as l_exceptions
    import lightkube.types as l_patch_type
    from lightkube.models import meta_v1
    from lightkube.resources import apps_v1, autoscaling_v2, core_v1
else:
    l_kubeconfig = LazyImport("lightkube.config.kubeconfig")
    l_client = LazyImport("lightkube.core.client")
    l_exceptions = LazyImport("lightkube.core.exceptions")
    l_patch_type = LazyImport("lightkube.types")
    meta_v1 = LazyImport("lightkube.models.meta_v1")
    apps_v1 = LazyImport("lightkube.resources.apps_v1")
    autoscaling_v2 = LazyImport("lightkube.resources.autoscaling_v2")
    core_v1 = LazyImport("lightkube.resources.core_v1")


LOG = logging.getLogger(__name__)
K8S_CONFIG_KEY = "TerraformVarsK8S"
K8S_ADDONS_CONFIG_KEY = "TerraformVarsK8SAddons"
APPLICATION = "k8s"
K8S_APP_TIMEOUT = 1800  # 30 minutes, step includes adding / removing units
K8S_DESTROY_TIMEOUT = 900
K8S_UNIT_TIMEOUT = 1800  # 30 minutes, adding / removing units can take a long time
K8S_ENABLE_ADDONS_TIMEOUT = 300  # 5 minutes
K8SD_SNAP_SOCKET = "/var/snap/k8s/common/var/lib/k8sd/state/control.socket"
# Toleration seconds for node failure recovery k8s default of 5 min to 1 min
DEFAULT_NOT_READY_TOLERATION_SECONDS = 60
DEFAULT_UNREACHABLE_TOLERATION_SECONDS = 60


def validate_cidrs(ip_ranges: str, separator: str = ","):
    for ip_cidr in ip_ranges.split(separator):
        ipaddress.ip_network(ip_cidr)


def shared_endpoint_pool_questions():
    return {
        "addresses": PromptQuestion(
            "OpenStack APIs IP ranges",
            default_value="172.16.1.201-172.16.1.240",
            validation_function=validate_cidr_or_ip_ranges,
            description=LOADBALANCER_QUESTION_DESCRIPTION,
        ),
    }


class KubeClientError(K8SError):
    pass


def get_kube_client(client: Client, namespace: str | None = None) -> "l_client.Client":
    try:
        kubeconfig_raw = read_config(client, K8SHelper.get_kubeconfig_key())
    except ConfigItemNotFoundException as e:
        LOG.debug("K8S kubeconfig not found")
        raise KubeClientError("K8S kubeconfig not found") from e

    kubeconfig = l_kubeconfig.KubeConfig.from_dict(kubeconfig_raw)
    try:
        return l_client.Client(
            kubeconfig,
            namespace,  # type: ignore
            trust_env=False,
        )
    except l_exceptions.ConfigError as e:
        LOG.debug("Error creating k8s client")
        raise KubeClientError("Error creating k8s client") from e


def load_addons_config(client: Client) -> dict:
    """Load K8S addons configuration."""
    return read_config(client, K8S_ADDONS_CONFIG_KEY)


def get_loadbalancer_config(client: Client) -> str | None:
    """Get the load balancer configuration."""
    addons_config = load_addons_config(client)
    return addons_config.get("k8s-addons", {}).get("loadbalancer")


def exclude_pinned_ips_from_loadbalancer_range(
    lb_range: str, pinned_ips: typing.Iterable[AnyAddress]
) -> str:
    """Return the k8s load-balancer-cidrs value without the pinned IPs.

    The value is returned untouched when no pinned IP falls in the range, so
    deployments without pinned endpoint IPs keep their current configuration.
    Otherwise the remaining ranges are space separated, as expected by the
    k8s charm.
    """
    ranges = split_ip_ranges(lb_range)
    remaining = exclude_ips_from_ranges(ranges, pinned_ips)
    if remaining == ranges:
        return lb_range
    return " ".join(remaining)


class DeployK8SApplicationStep(DeployMachineApplicationStep):
    """Deploy K8S application using Terraform."""

    uses_target_charm_base = True

    _ADDONS_CONFIG = K8S_ADDONS_CONFIG_KEY

    def __init__(
        self,
        deployment: Deployment,
        client: Client,
        tfhelper: TerraformHelper,
        jhelper: JujuHelper,
        manifest: Manifest,
        model: str,
        accept_defaults: bool = False,
        refresh: bool = False,
    ):
        super().__init__(
            deployment,
            client,
            tfhelper,
            jhelper,
            manifest,
            K8S_CONFIG_KEY,
            APPLICATION,
            model,
            [Role.CONTROL, Role.REGION_CONTROLLER],
            "Deploy K8S",
            "Deploying K8S",
        )

        self.accept_defaults = accept_defaults
        self.refresh = refresh
        self.variables: dict = {}
        self.ranges: str | None = None
        self.traefik_variables: dict = {}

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
        self.variables = load_answers(self.client, self._ADDONS_CONFIG)
        # Older revisions read this stored answer during refresh and revert.
        stored_answers = self.variables.setdefault("k8s-addons", {})
        endpoints = self.manifest.core.config.endpoints
        pools = endpoints.pools if endpoints else None
        shared = pools.shared if pools else None

        pool_bank = QuestionBank(
            questions=shared_endpoint_pool_questions(),
            console=console,  # type: ignore
            preseed=shared.model_dump(exclude_none=True) if shared else {},
            previous_answers={"addresses": stored_answers.get("loadbalancer")},
            accept_defaults=self.accept_defaults,
            show_hint=show_hint,
        )
        stored_answers["loadbalancer"] = pool_bank.addresses.ask()
        write_answers(self.client, self._ADDONS_CONFIG, self.variables)

    def has_prompts(self) -> bool:
        """Returns true if the step has prompts that it can ask the user.

        :return: True if the step can ask the user for prompts,
                 False otherwise
        """
        # No need to prompt for questions in case of refresh
        if self.refresh:
            return False

        return True

    def get_application_timeout(self) -> int:
        """Return application timeout."""
        return K8S_APP_TIMEOUT

    def _get_loadbalancer_range(self) -> str | None:
        """Return loadbalancer range stored in cluster db."""
        variables = load_answers(self.client, self._ADDONS_CONFIG)
        return variables.get("k8s-addons", {}).get("loadbalancer")

    def _get_k8s_config_tfvars(self) -> dict:
        config_tfvars: dict[str, bool | str | None] = {
            "load-balancer-enabled": True,
            "load-balancer-l2-mode": True,
        }

        charm_manifest = self.manifest.core.software.charms.get("k8s")
        if charm_manifest and charm_manifest.config:
            config_tfvars.update(charm_manifest.config)

        lb_range = self._get_loadbalancer_range()
        if lb_range:
            # IPs pinned to ingress endpoints must not be auto-assigned by the
            # k8s pool, they are served by a dedicated pool instead
            # (see EnsurePinnedEndpointIPPoolsStep).
            config_tfvars["load-balancer-cidrs"] = (
                exclude_pinned_ips_from_loadbalancer_range(
                    lb_range,
                    get_pinned_endpoint_ips(self.client, self.manifest).values(),
                )
            )

        node_labels = str(config_tfvars.get("node-labels", "")).split(" ")
        node_labels.append("=".join((DEPLOYMENT_LABEL, self.deployment.name)))
        config_tfvars["node-labels"] = " ".join(
            node_label for node_label in node_labels if node_label
        )
        toleration_settings = {
            "default-not-ready-toleration-seconds": str(
                DEFAULT_NOT_READY_TOLERATION_SECONDS
            ),
            "default-unreachable-toleration-seconds": str(
                DEFAULT_UNREACHABLE_TOLERATION_SECONDS
            ),
        }
        existing_apiserver_args = [
            arg
            for arg in str(config_tfvars.get("kube-apiserver-extra-args", "")).split()
            if arg.split("=")[0] not in toleration_settings
        ]
        for key, value in toleration_settings.items():
            existing_apiserver_args.append(f"{key}={value}")
        config_tfvars["kube-apiserver-extra-args"] = " ".join(existing_apiserver_args)

        return config_tfvars

    def extra_tfvars(self) -> dict:
        """Extra terraform vars to pass to terraform apply."""
        tfvars = {
            "endpoint_bindings": [
                {"space": self.deployment.get_space(Networks.MANAGEMENT)},
                {
                    "endpoint": "cluster",
                    "space": self.deployment.get_space(Networks.INTERNAL),
                },
            ],
            "k8s_config": self._get_k8s_config_tfvars(),
        }
        return tfvars


def _get_machines_space_ips(
    interfaces: dict[str, "jubilant.statustypes.NetworkInterface"],
    space: str,
    networks: list[ipaddress.IPv4Network | ipaddress.IPv6Network],
) -> list[str]:
    ips = []
    for iface in interfaces.values():
        if (spaces := iface.space) and space in spaces.split():
            for ip in iface.ip_addresses:
                try:
                    ip_parsed = ipaddress.ip_address(ip)
                except ValueError:
                    LOG.debug("Invalid IP address %s", ip)
                    continue
                for network in networks:
                    if ip_parsed in network:
                        ips.append(ip)
    return ips


class EnsureK8SUnitsTaggedStep(BaseStep):
    """Ensure K8S units get properly tagged.

    This step ensures that every k8s node is tagged with the
    HOSTNAME_LABEL, to ensure sunbeam can query the correct nodes
    afterwards.
    Match is done on the IP addresses from the space configured as
    Networks.INTERNAL. Node IP in k8s is guaranteed by the cluster
    space binding.
    """

    def __init__(
        self,
        deployment: Deployment,
        client: Client,
        jhelper: JujuHelper,
        model: str,
        fqdn: str | None = None,
    ):
        super().__init__(
            "Ensure K8S units tagged", "Ensuring K8S units are properly tagged"
        )
        self.deployment = deployment
        self.client = client
        self.jhelper = jhelper
        self.model = model
        self.fqdn = fqdn
        self.to_update: dict[str, str] = {}

    def _get_cluster_ips(
        self, juju_machine: "jubilant.statustypes.MachineStatus"
    ) -> list[str]:
        cluster_space = self.deployment.get_space(Networks.INTERNAL)
        cluster_networks = self.jhelper.get_space_networks(self.model, cluster_space)

        return _get_machines_space_ips(
            juju_machine.network_interfaces,
            cluster_space,
            cluster_networks,
        )

    @tenacity.retry(
        wait=tenacity.wait_fixed(30),
        stop=tenacity.stop_after_delay(600),
        retry=tenacity.retry_if_exception_type(ValueError),
        reraise=True,
    )
    def _find_matching_k8s_node(
        self,
        hostname: str,
        ips: list[str],
    ) -> "core_v1.Node":
        """Return matching k8s node.

        Match k8s node with the hostname and IP.
        Raises ValueError if no match for k8s node.

        Raises K8SError if client not able to get nodes
        from k8s.
        """
        LOG.debug("Matching K8S Node with name %s and IPs %s", hostname, ips)
        hostname_without_domain = hostname.split(".")[0]
        k8s_nodes = list_nodes(
            self.kube, labels={DEPLOYMENT_LABEL: self.deployment.name}
        )
        LOG.debug("K8S nodes filtered by deployment label: %s", k8s_nodes)

        for k8s_node in k8s_nodes:
            if k8s_node.metadata is None:
                LOG.debug("K8S node has no metadata, %s", k8s_node)
                continue

            # Check for hostname with and without fqdn
            if k8s_node.metadata.name in [hostname, hostname_without_domain]:
                return k8s_node

            # Label should be always what is present in sunbeamd, so just
            # use hostname to filter
            if (
                k8s_node.metadata.labels
                and k8s_node.metadata.labels.get(HOSTNAME_LABEL) == hostname
            ):
                return k8s_node

            if k8s_node.status is None or k8s_node.status.addresses is None:
                LOG.debug("K8S node has no status nor addresses, %s", k8s_node)
                continue

            for ip in ips:
                for address in k8s_node.status.addresses:
                    if address.type == "InternalIP":
                        if address.address == ip:
                            return k8s_node
                    if address.type == "Hostname":
                        if address.address in [hostname, hostname_without_domain]:
                            return k8s_node

        raise ValueError("No K8s node matched")

    def _get_k8s_node_to_update(
        self,
        nodes: list[dict],
        machines: dict[str, "jubilant.statustypes.MachineStatus"],
    ) -> dict[str, str]:
        to_update = {}
        for node in nodes:
            sunbeam_name = node["name"]
            machine_id = str(node["machineid"])
            juju_machine = machines.get(machine_id)
            if juju_machine is None:
                LOG.debug("Machine %s not found in Juju", machine_id)
                raise SunbeamException(
                    f"{sunbeam_name!r} not found in Juju, expected id {machine_id!r}"
                )
            cluster_ips = self._get_cluster_ips(juju_machine)
            if not cluster_ips:
                LOG.debug("No cluster IPs found for machine %s", machine_id)
                raise SunbeamException(f"{sunbeam_name!r} has no cluster IPs")

            try:
                k8s_node = self._find_matching_k8s_node(sunbeam_name, cluster_ips)
            except ValueError:
                LOG.debug(
                    "No matching k8s node found for %s, cluster IPs %s",
                    sunbeam_name,
                    cluster_ips,
                )
                raise SunbeamException(f"{sunbeam_name} has no matching k8s node")
            except K8SError as e:
                LOG.debug("Failed to fetch k8s nodes", exc_info=True)
                raise SunbeamException("Failed to list nodes from K8S") from e

            if not k8s_node.metadata:
                LOG.debug("K8S node %s has no metadata", sunbeam_name)
                continue
            if not (
                k8s_node.metadata.labels
                and k8s_node.metadata.labels.get(HOSTNAME_LABEL) == sunbeam_name
            ):
                LOG.debug("K8S node %s missing tags", sunbeam_name)
                to_update[sunbeam_name] = str(k8s_node.metadata.name)

        return to_update

    def is_skip(self, context: StepContext) -> Result:
        """Determines if the step should be skipped or not.

        :return: ResultType.SKIPPED if the Step should be skipped,
                ResultType.COMPLETED or ResultType.FAILED otherwise
        """
        control = Role.CONTROL.name.lower()
        region_controller = Role.REGION_CONTROLLER.name.lower()
        if self.fqdn:
            node = self.client.cluster.get_node_info(self.fqdn)
            node_roles = node.get("role", [])
            if control not in node_roles and region_controller not in node_roles:
                return Result(ResultType.FAILED, f"{self.fqdn} is not a control node")
            control_nodes = [node]
        else:
            control_nodes = self.client.cluster.list_nodes_by_role(control)
        try:
            self.kube = get_kube_client(
                self.client,
            )
        except KubeClientError as e:
            LOG.debug("Failed to create k8s client", exc_info=True)
            return Result(ResultType.FAILED, str(e))

        machines = self.jhelper.get_machines(self.model)

        try:
            self.to_update = self._get_k8s_node_to_update(control_nodes, machines)
        except SunbeamException:
            LOG.debug("Failed to get k8s nodes to update", exc_info=True)
            return Result(
                ResultType.FAILED,
                "Failed to get k8s nodes to update",
            )

        if not self.to_update:
            LOG.debug("No nodes to update")
            return Result(ResultType.SKIPPED)

        return Result(ResultType.COMPLETED)

    def run(self, context: StepContext) -> Result:
        """Run the step to completion.

        Invoked when the step is run and returns a ResultType to indicate

        :return:
        """
        for sunbeam_name, k8s_name in self.to_update.items():
            try:
                self.kube.apply(
                    core_v1.Node(
                        metadata=meta_v1.ObjectMeta(
                            name=k8s_name,
                            labels={
                                HOSTNAME_LABEL: sunbeam_name,
                            },
                        )
                    ),
                    field_manager=self.deployment.name,
                    force=True,
                )
            except l_exceptions.ApiError:
                LOG.debug("Failed to update node labels", exc_info=True)
                return Result(
                    ResultType.FAILED,
                    f"Failed to update node labels for {sunbeam_name}",
                )

        return Result(ResultType.COMPLETED)


class RemoveK8SUnitsStep(RemoveMachineUnitsStep):
    """Remove K8S Unit."""

    _APPLICATION = APPLICATION
    _K8S_CONFIG_KEY = K8S_CONFIG_KEY
    _K8S_UNIT_TIMEOUT = K8S_UNIT_TIMEOUT

    def __init__(
        self,
        client: Client,
        names: list[str] | str,
        jhelper: JujuHelper,
        model: str,
    ):
        super().__init__(
            client,
            names,
            jhelper,
            self._K8S_CONFIG_KEY,
            self._APPLICATION,
            model,
            f"Remove {self._APPLICATION} unit",
            f"Removing {self._APPLICATION} unit from machine",
        )

    def get_unit_timeout(self) -> int:
        """Return unit timeout in seconds."""
        return self._K8S_UNIT_TIMEOUT


class AddK8SCloudStep(BaseStep, JujuStepHelper):
    _KUBECONFIG = K8S_KUBECONFIG_KEY

    def __init__(self, deployment: Deployment, jhelper: JujuHelper):
        super().__init__("Add K8S cloud", "Adding K8S cloud to Juju controller")
        self.client = deployment.get_client()
        self.jhelper = jhelper
        self.cloud_name = f"{deployment.name}{K8S_CLOUD_SUFFIX}"
        self.credential_name = f"{self.cloud_name}{CREDENTIAL_SUFFIX}"

    def is_skip(self, context: StepContext) -> Result:
        """Determines if the step should be skipped or not.

        :return: ResultType.SKIPPED if the Step should be skipped,
                ResultType.COMPLETED or ResultType.FAILED otherwise
        """
        clouds = self.jhelper.get_clouds()
        LOG.debug("Clouds registered in the controller: %s", clouds)
        # TODO(hemanth): Need to check if cloud credentials are also created?
        if self.cloud_name in clouds.keys():
            return Result(ResultType.SKIPPED)

        return Result(ResultType.COMPLETED)

    def run(self, context: StepContext) -> Result:
        """Add k8s cloud to Juju controller."""
        try:
            kubeconfig = read_config(self.client, self._KUBECONFIG)
            self.jhelper.add_k8s_cloud(
                self.cloud_name, self.credential_name, kubeconfig
            )
        except (ConfigItemNotFoundException, UnsupportedKubeconfigException) as e:
            LOG.debug("Failed to add k8s cloud to Juju controller", exc_info=True)
            return Result(ResultType.FAILED, str(e))

        return Result(ResultType.COMPLETED)


class AddK8SCloudInClientStep(BaseStep, JujuStepHelper):
    _KUBECONFIG = K8S_KUBECONFIG_KEY

    def __init__(self, deployment: Deployment):
        super().__init__("Add K8S cloud in client", "Adding K8S cloud to Juju client")
        self.client = deployment.get_client()
        self.cloud_name = f"{deployment.name}{K8S_CLOUD_SUFFIX}"
        self.credential_name = f"{self.cloud_name}{CREDENTIAL_SUFFIX}"

    def is_skip(self, context: StepContext) -> Result:
        """Determines if the step should be skipped or not.

        :return: ResultType.SKIPPED if the Step should be skipped,
                ResultType.COMPLETED or ResultType.FAILED otherwise
        """
        clouds = self.get_clouds("k8s", local=True)
        LOG.debug("Clouds registered in the client: %s", clouds)
        if self.cloud_name in clouds:
            return Result(ResultType.SKIPPED)

        return Result(ResultType.COMPLETED)

    def run(self, context: StepContext) -> Result:
        """Add microk8s clouds to Juju controller."""
        try:
            kubeconfig = read_config(self.client, self._KUBECONFIG)
            self.add_k8s_cloud_in_client(self.cloud_name, kubeconfig)
        except (ConfigItemNotFoundException, UnsupportedKubeconfigException) as e:
            LOG.debug("Failed to add k8s cloud to Juju client", exc_info=True)
            return Result(ResultType.FAILED, str(e))

        return Result(ResultType.COMPLETED)


class UpdateK8SCloudStep(BaseStep, JujuStepHelper):
    _KUBECONFIG = K8S_KUBECONFIG_KEY

    def __init__(self, deployment: Deployment, jhelper: JujuHelper):
        super().__init__("Update K8S cloud", "Updating K8S cloud in Juju controller")
        self.client = deployment.get_client()
        self.jhelper = jhelper
        self.cloud_name = f"{deployment.name}{K8S_CLOUD_SUFFIX}"
        self.credential_name = f"{self.cloud_name}{CREDENTIAL_SUFFIX}"

    def is_skip(self, context: StepContext) -> Result:
        """Determines if the step should be skipped or not.

        :return: ResultType.SKIPPED if the Step should be skipped,
                ResultType.COMPLETED or ResultType.FAILED otherwise
        """
        clouds = self.jhelper.get_clouds()
        LOG.debug("Clouds registered in the controller: %s", clouds)
        if self.cloud_name not in clouds.keys():
            return Result(
                ResultType.SKIPPED,
                f"Cloud {self.cloud_name} is not found in the controller",
            )

        return Result(ResultType.COMPLETED)

    def run(self, context: StepContext) -> Result:
        """Add k8s cloud to Juju controller."""
        try:
            kubeconfig = read_config(self.client, self._KUBECONFIG)
            self.jhelper.update_k8s_cloud(self.cloud_name, kubeconfig)
        except (ConfigItemNotFoundException, UnsupportedKubeconfigException) as e:
            LOG.debug("Failed to add k8s cloud to Juju controller", exc_info=True)
            return Result(ResultType.FAILED, str(e))

        return Result(ResultType.COMPLETED)


class AddK8SCredentialStep(BaseStep, JujuStepHelper):
    _KUBECONFIG = K8S_KUBECONFIG_KEY

    def __init__(self, deployment: Deployment, jhelper: JujuHelper):
        super().__init__(
            "Add k8s Credential", "Adding k8s credential to juju controller"
        )
        self.client = deployment.get_client()
        self.jhelper = jhelper
        self.cloud_name = f"{deployment.name}{K8S_CLOUD_SUFFIX}"
        self.credential_name = f"{self.cloud_name}{CREDENTIAL_SUFFIX}"

    def is_skip(self, context: StepContext) -> Result:
        """Determines if the step should be skipped or not.

        :return: ResultType.SKIPPED if the Step should be skipped,
                ResultType.COMPLETED or ResultType.FAILED otherwise
        """
        try:
            credentials = self.get_credentials(cloud=self.cloud_name)
        except subprocess.CalledProcessError as e:
            if "not found" in e.stderr:
                return Result(ResultType.COMPLETED)

            LOG.debug("%s: %s", e, e.stderr)
            LOG.warning("Error retrieving Juju credentials from controller: %r", e)
            return Result(ResultType.FAILED, str(e))

        if self.credential_name in credentials.get("controller-credentials", {}).keys():
            return Result(ResultType.SKIPPED)

        return Result(ResultType.COMPLETED)

    def run(self, context: StepContext) -> Result:
        """Add k8s credential to Juju controller."""
        try:
            kubeconfig = read_config(self.client, self._KUBECONFIG)
            self.jhelper.add_k8s_credential(
                self.cloud_name, self.credential_name, kubeconfig
            )
        except (ConfigItemNotFoundException, UnsupportedKubeconfigException) as e:
            LOG.debug("Failed to add k8s cloud to Juju controller", exc_info=True)
            return Result(ResultType.FAILED, str(e))

        return Result(ResultType.COMPLETED)


class StoreK8SKubeConfigStep(BaseStep, JujuStepHelper):
    _KUBECONFIG = K8S_KUBECONFIG_KEY

    def __init__(
        self, deployment: Deployment, client: Client, jhelper: JujuHelper, model: str
    ):
        super().__init__(
            "Store K8S kubeconfig",
            "Storing K8S configuration in sunbeam database",
        )
        self.client = client
        self.jhelper = jhelper
        self.model = model
        self.deployment = deployment

    def is_skip(self, context: StepContext) -> Result:
        """Determines if the step should be skipped or not.

        :return: ResultType.SKIPPED if the Step should be skipped,
                ResultType.COMPLETED or ResultType.FAILED otherwise
        """
        try:
            read_config(self.client, self._KUBECONFIG)
        except ConfigItemNotFoundException:
            return Result(ResultType.COMPLETED)

        return Result(ResultType.SKIPPED)

    def run(self, context: StepContext) -> Result:
        """Store K8S config in clusterd."""
        try:
            unit = self.jhelper.get_leader_unit(APPLICATION, self.model)
            machine = self.jhelper.get_leader_unit_machine(APPLICATION, self.model)

            LOG.debug("Leader unit: %s", unit)
            leader_unit_management_ip = self._get_management_server_ip(machine)
            LOG.debug("Leader unit management IP: %s", leader_unit_management_ip)
            run_action_kwargs = (
                {"server": leader_unit_management_ip}
                if leader_unit_management_ip
                else {}
            )
            result = self.jhelper.run_action(
                unit,
                self.model,
                "get-kubeconfig",
                run_action_kwargs,
            )

            LOG.debug("Result from getting kubeconfig for %s: %s", unit, result)
            if not result.get("kubeconfig"):
                return Result(
                    ResultType.FAILED,
                    "ERROR: Failed to retrieve kubeconfig",
                )
            kubeconfig = yaml.safe_load(result["kubeconfig"])
            update_config(self.client, self._KUBECONFIG, kubeconfig)
        except (
            MachineNotFoundException,
            ApplicationNotFoundException,
            LeaderNotFoundException,
            ActionFailedException,
        ) as e:
            LOG.debug("Failed to store k8s config", exc_info=True)
            return Result(ResultType.FAILED, str(e))

        return Result(ResultType.COMPLETED)

    def _get_management_server_ip(self, machine_id: str) -> str | None:
        """API server endpoint for the Kubernetes cluster."""
        machine_interfaces = self.jhelper.get_machine_interfaces(self.model, machine_id)

        LOG.debug("Machine %r interfaces: %r", machine_id, machine_interfaces)
        management_space = self.deployment.get_space(Networks.MANAGEMENT)
        management_networks = self.jhelper.get_space_networks(
            self.model, management_space
        )

        for ip in _get_machines_space_ips(
            machine_interfaces, management_space, management_networks
        ):
            return ip + ":6443"
        return None


class _CommonK8SStepMixin:
    _SUBSTRATE: str = APPLICATION
    client: Client
    jhelper: JujuHelper
    model: str
    node: str
    k8s_node_name: str = ""

    def skip_checks(self, status: Status | None = None) -> Result:
        """Determines if the step should be skipped or not.

        This method will:
        - Check if the node is a control node
        - Check if the application has been deployed
        - Find if a matching unit is running on the node
        - Define a kubeclient
        - Check if the node is present in the k8s cluster

        :return: ResultType.SKIPPED if the Step should be skipped,
                ResultType.COMPLETED or ResultType.FAILED otherwise
        """
        try:
            node_info = self.client.cluster.get_node_info(self.node)
        except NodeNotExistInClusterException:
            return Result(
                ResultType.SKIPPED,
                f"Node {self.node} not found in cluster",
            )

        control = Role.CONTROL.name.lower()
        region_controller = Role.REGION_CONTROLLER.name.lower()
        node_roles = node_info.get("role", "")
        if control not in node_roles and region_controller not in node_roles:
            LOG.debug("Node %s is not a control node", self.node)
            return Result(ResultType.SKIPPED)
        try:
            app = self.jhelper.get_application(self._SUBSTRATE, self.model)
        except ApplicationNotFoundException:
            LOG.debug("Failed to get application", exc_info=True)
            return Result(
                ResultType.SKIPPED,
                f"Application {self._SUBSTRATE} has not been deployed yet",
            )

        for unit_name, unit in app.units.items():
            if unit.machine == str(node_info.get("machineid")):
                LOG.debug("Unit %s is running on node %s", unit_name, self.node)
                self.unit = unit_name
                break
        else:
            LOG.debug("No %s units found on %s", self._SUBSTRATE, self.node)
            return Result(ResultType.SKIPPED)

        try:
            kubeconfig = read_config(self.client, K8SHelper.get_kubeconfig_key())
        except ConfigItemNotFoundException:
            LOG.debug("K8S kubeconfig not found", exc_info=True)
            return Result(ResultType.FAILED, "K8S kubeconfig not found")

        self.kubeconfig = l_kubeconfig.KubeConfig.from_dict(kubeconfig)
        try:
            self.kube = l_client.Client(self.kubeconfig, self.model, trust_env=False)
        except l_exceptions.ConfigError as e:
            LOG.debug("Error creating k8s client", exc_info=True)
            return Result(ResultType.FAILED, str(e))

        try:
            node = find_node(self.kube, self.node)
        except K8SNodeNotFoundError as e:
            LOG.debug("Node not found in k8s cluster")
            return Result(ResultType.SKIPPED, str(e))
        except K8SError as e:
            LOG.debug("Failed to find node in k8s cluster", exc_info=True)
            return Result(ResultType.FAILED, str(e))
        if node.metadata and node.metadata.name:
            # The k8s node name can differ from the name clusterd knows the
            # node by (short hostname vs FQDN); run() must act on the
            # resolved k8s name, not on self.node.
            self.k8s_node_name = node.metadata.name

        return Result(ResultType.COMPLETED)

    def _k8s_node_unresolved_result(self) -> Result | None:
        """FAILED Result when the k8s node name was not resolved.

        run_plan() runs is_skip() (which calls skip_checks()) before run(),
        so the name is always resolved on the normal path; a direct run()
        call must not cordon or drain an empty node name.
        """
        if not self.k8s_node_name:
            return Result(
                ResultType.FAILED,
                f"k8s node name for '{self.node}' was not resolved",
            )
        return None


class MigrateK8SKubeconfigStep(BaseStep, _CommonK8SStepMixin):
    _SUBSTRATE: str = APPLICATION
    _KUBECONFIG: str = K8S_KUBECONFIG_KEY
    _ACTION: str = "get-kubeconfig"

    def __init__(
        self,
        client: Client,
        name: str,
        jhelper: JujuHelper,
        model: str,
    ):
        super().__init__(
            "Migrate kubeconfig definition",
            "Migrate kubeconfig to another node",
        )
        self.client = client
        self.node = name
        self.jhelper = jhelper
        self.model = model

    def _get_endpoint_from_kubeconfig(
        self, kubeconfig: "l_kubeconfig.KubeConfig"
    ) -> str:
        current_context = kubeconfig.current_context
        if current_context is None:
            raise K8SError("Current context not found in kubeconfig")

        context = kubeconfig.contexts.get(current_context)
        if context is None:
            raise K8SError("Context not found in kubeconfig")

        cluster = kubeconfig.clusters.get(context.cluster)
        if cluster is None:
            raise K8SError("Cluster not found in kubeconfig")
        return cluster.server

    def _extract_action_result(self, action_result: dict) -> str | None:
        return action_result.get("kubeconfig")

    def is_skip(self, context: StepContext) -> Result:
        """Determines if the step should be skipped or not.

        :return: ResultType.SKIPPED if the Step should be skipped,
                ResultType.COMPLETED or ResultType.FAILED otherwise
        """
        result = self.skip_checks()
        if result.result_type != ResultType.COMPLETED:
            return result

        try:
            current_endpoint = self._get_endpoint_from_kubeconfig(self.kubeconfig)
        except K8SError as e:
            return Result(ResultType.FAILED, str(e))

        action_result = self.jhelper.run_action(self.unit, self.model, self._ACTION)

        kubeconfig = self._extract_action_result(action_result)
        if not kubeconfig:
            return Result(
                ResultType.FAILED,
                "ERROR: Failed to retrieve kubeconfig",
            )
        current_node_kubeconfig = l_kubeconfig.KubeConfig.from_dict(
            yaml.safe_load(kubeconfig)
        )
        try:
            node_endpoint = self._get_endpoint_from_kubeconfig(current_node_kubeconfig)
        except K8SError as e:
            return Result(ResultType.FAILED, str(e))

        if current_endpoint != node_endpoint:
            # k8s endpoint register in k8s cloud is hosted on another node
            return Result(ResultType.SKIPPED)

        return Result(ResultType.COMPLETED)

    def run(self, context: StepContext) -> Result:
        """Migrate kubeconfig to another node."""
        try:
            app = self.jhelper.get_application(self._SUBSTRATE, self.model)
        except ApplicationNotFoundException:
            LOG.debug("Failed to get application", exc_info=True)
            return Result(
                ResultType.SKIPPED,
                f"Application {self._SUBSTRATE} has not been deployed yet",
            )
        other_k8s = None
        for unit in app.units:
            if unit != self.unit:
                other_k8s = unit
                break
        if other_k8s is None:
            return Result(
                ResultType.FAILED,
                "No other k8s unit found to migrate kubeconfig",
            )
        try:
            action_result = self.jhelper.run_action(other_k8s, self.model, self._ACTION)
            kubeconfig = self._extract_action_result(action_result)
            if not kubeconfig:
                return Result(
                    ResultType.FAILED,
                    "ERROR: Failed to retrieve kubeconfig",
                )
            loaded_kubeconfig = yaml.safe_load(kubeconfig)
            update_config(self.client, self._KUBECONFIG, loaded_kubeconfig)
        except JujuException as e:
            LOG.debug("Failed to migrate kubeconfig", exc_info=True)
            return Result(ResultType.FAILED, str(e))

        return Result(ResultType.COMPLETED)


class CheckApplicationK8SDistributionStep(BaseStep, _CommonK8SStepMixin):
    _CHARM: str
    _SUBSTRATE: str = APPLICATION

    def __init__(
        self,
        client: Client,
        name: str,
        jhelper: JujuHelper,
        model: str,
        force: bool = False,
    ):
        if not hasattr(self, "_CHARM"):
            raise NotImplementedError("Subclasses must define _CHARM")
        super().__init__(
            f"Check {self._CHARM} distribution",
            f"Check if node is hosting units of {self._CHARM}",
        )
        self.client = client
        self.node = name
        self.jhelper = jhelper
        self.model = model
        self.force = force

    def _fetch_apps(self) -> list[str]:
        try:
            model = self.jhelper.get_model_status(OPENSTACK_MODEL)
        except ModelNotFoundException:
            LOG.debug("Model not found, skipping")
            return []
        except JujuException as e:
            LOG.debug("Failed to get application names", exc_info=True)
            raise e

        app_names = []

        for name, app in model.apps.items():
            if not app:
                continue
            if app.charm_name == self._CHARM:
                app_names.append(name)

        return app_names

    def is_skip(self, context: StepContext) -> Result:
        """Determines if the step should be skipped or not.

        :return: ResultType.SKIPPED if the Step should be skipped,
                ResultType.COMPLETED or ResultType.FAILED otherwise
        """
        result = self.skip_checks()
        if result.result_type != ResultType.COMPLETED:
            return result

        try:
            apps = self._fetch_apps()
        except JujuException as e:
            return Result(ResultType.FAILED, str(e))

        for app in apps:
            app_label = {"app.kubernetes.io/name": app}
            pods = fetch_pods_for_eviction(
                self.kube, self.k8s_node_name, labels=app_label
            )
            nb_pods = len(pods)
            LOG.debug("Node %s has %d %s pods", self.node, nb_pods, app)
            if nb_pods > 0:
                total_pods = fetch_pods(self.kube, labels=app_label)
                if nb_pods == len(total_pods):
                    LOG.debug("All %s pods are on node %s", app, self.node)
                    if not self.force:
                        return Result(
                            ResultType.FAILED,
                            f"Node {self.node} has {nb_pods} {app} units, this will"
                            " lead to data loss and cluster failure if the units are "
                            " removed, use --force if you want to proceed",
                        )
                    LOG.warning(
                        "Node %s has %d %s pods, force flag is set, proceeding,"
                        " data loss and cluster failure may occur",
                        self.node,
                        nb_pods,
                        app,
                    )

        return Result(ResultType.COMPLETED)


class CheckMysqlK8SDistributionStep(CheckApplicationK8SDistributionStep):
    _CHARM = "mysql-k8s"
    _SUBSTRATE = APPLICATION


class CheckRabbitmqK8SDistributionStep(CheckApplicationK8SDistributionStep):
    _CHARM = "rabbitmq-k8s"
    _SUBSTRATE = APPLICATION


class CordonK8SUnitStep(BaseStep, _CommonK8SStepMixin):
    _SUBSTRATE: str = APPLICATION

    def __init__(self, client: Client, name: str, jhelper: JujuHelper, model: str):
        super().__init__("Cordon unit", "Prevent node from receiving new pods")
        self.client = client
        self.node = name
        self.jhelper = jhelper
        self.model = model

    def is_skip(self, context: StepContext) -> Result:
        """Determines if the step should be skipped or not.

        :return: ResultType.SKIPPED if the Step should be skipped,
                ResultType.COMPLETED or ResultType.FAILED otherwise
        """
        return self.skip_checks()

    def run(self, context: StepContext) -> Result:
        """Cordon the unit."""
        if failed := self._k8s_node_unresolved_result():
            return failed
        self.update_status(context, "Cordoning unit")
        try:
            cordon(self.kube, self.k8s_node_name)
        except K8SError as e:
            LOG.debug("Failed to cordon unit", exc_info=True)
            return Result(ResultType.FAILED, str(e))

        return Result(ResultType.COMPLETED)


class UncordonK8SUnitStep(BaseStep, _CommonK8SStepMixin):
    _SUBSTRATE: str = APPLICATION

    def __init__(self, client: Client, name: str, jhelper: JujuHelper, model: str):
        super().__init__("Uncordon unit", "Allow node to receive new pods")
        self.client = client
        self.node = name
        self.jhelper = jhelper
        self.model = model

    def is_skip(self, context: StepContext) -> Result:
        """Determines if the step should be skipped or not.

        :return: ResultType.SKIPPED if the Step should be skipped,
                ResultType.COMPLETED or ResultType.FAILED otherwise
        """
        return self.skip_checks()

    def run(self, context: StepContext) -> Result:
        """Uncordon the unit."""
        if failed := self._k8s_node_unresolved_result():
            return failed
        self.update_status(context, "Uncordoning unit")
        try:
            uncordon(self.kube, self.k8s_node_name)
        except K8SError as e:
            LOG.debug("Failed to cordon unit", exc_info=True)
            return Result(ResultType.FAILED, str(e))

        return Result(ResultType.COMPLETED)


class DrainK8SUnitStep(BaseStep, _CommonK8SStepMixin):
    _SUBSTRATE: str = APPLICATION

    def __init__(
        self,
        client: Client,
        name: str,
        jhelper: JujuHelper,
        model: str,
        remove_pvc: bool = False,
    ):
        super().__init__("Drain unit", "Drain node workloads")
        self.client = client
        self.node = name
        self.jhelper = jhelper
        self.model = model
        self.remove_pvc = remove_pvc

    def is_skip(self, context: StepContext) -> Result:
        """Determines if the step should be skipped or not.

        :return: ResultType.SKIPPED if the Step should be skipped,
                ResultType.COMPLETED or ResultType.FAILED otherwise
        """
        return self.skip_checks()

    @tenacity.retry(
        wait=tenacity.wait_fixed(20),
        stop=tenacity.stop_after_delay(600),
        retry=tenacity.retry_if_exception_type(ValueError),
        reraise=True,
    )
    def _wait_for_evicted_pods(self, kube: "l_client.Client", name: str):
        """Wait for pods to be evicted."""
        pods_for_eviction = fetch_pods_for_eviction(kube, name)
        LOG.debug("Pods for eviction: %d", len(pods_for_eviction))
        if pods_for_eviction:
            raise ValueError("Pods are still evicting")

    def run(self, context: StepContext) -> Result:
        """Drain the unit."""
        if failed := self._k8s_node_unresolved_result():
            return failed
        self.update_status(context, "Evicting workloads")
        try:
            drain(self.kube, self.k8s_node_name, remove_pvc=self.remove_pvc)
        except K8SError as e:
            LOG.debug("Failed to drain unit", exc_info=True)
            return Result(ResultType.FAILED, str(e))

        self.update_status(context, "Waiting for workloads to leave")
        self._wait_for_evicted_pods(self.kube, self.k8s_node_name)

        return Result(ResultType.COMPLETED)


class DestroyK8SApplicationStep(DestroyMachineApplicationStep):
    """Destroy K8S application using Terraform."""

    _APPLICATION = APPLICATION
    _CONFIG_KEY = K8S_CONFIG_KEY

    def __init__(
        self,
        client: Client,
        tfhelper: TerraformHelper,
        jhelper: JujuHelper,
        manifest: Manifest,
        model: str,
    ):
        super().__init__(
            client,
            tfhelper,
            jhelper,
            manifest,
            self._CONFIG_KEY,
            [self._APPLICATION],
            model,
            f"Destroy {self._APPLICATION}",
            f"Destroying {self._APPLICATION}",
        )

    def get_application_timeout(self) -> int:
        """Return application timeout in seconds."""
        return K8S_DESTROY_TIMEOUT


class _PerHostK8SResourceStep(BaseStep):
    """Base class for steps that manage per-host k8s resources.

    Provides common logic for looking up control nodes, creating a kube client,
    finding the juju-space interface for each node, and determining which nodes
    have outdated resources.

    Subclasses must implement:
      - _get_outdated_resources(nodes, kube) -> (outdated, deleted)
      - run(context) -> Result
    """

    class _InterfaceError(SunbeamException):
        pass

    def __init__(
        self,
        name: str,
        description: str,
        deployment: Deployment,
        client: Client,
        jhelper: JujuHelper,
        model: str,
        network: Networks,
        kube_namespace: str | None = None,
        fqdn: str | None = None,
    ):
        super().__init__(name, description)
        self.deployment = deployment
        self.client = client
        self.jhelper = jhelper
        self.model = model
        self.network = network
        self.kube_namespace = kube_namespace
        self.fqdn = fqdn
        self.to_update: list[dict] = []
        self.to_delete: list[dict] = []
        self._machine_interfaces: dict[
            str, dict[str, "jubilant.statustypes.NetworkInterface"]
        ] = {}

    def _get_interface(self, node: dict) -> str:
        """Get the node's interface in the configured space."""
        machine_id = str(node["machineid"])
        if machine_id not in self._machine_interfaces:
            interfaces = self.jhelper.get_machine_interfaces(self.model, machine_id)
            LOG.debug("Machine %r interfaces: %r", machine_id, interfaces)
            self._machine_interfaces[machine_id] = interfaces
        network_space = self.deployment.get_space(self.network)
        for ifname, iface in self._machine_interfaces[machine_id].items():
            if (spaces := iface.space) and network_space in spaces.split():
                return ifname
        raise self._InterfaceError(
            f"Node {node['name']} has no interface in {self.network.name} space"
        )

    def _get_outdated_resources(
        self, nodes: list[dict], kube: "l_client.Client"
    ) -> tuple[list[str], list[str]]:
        """Return (outdated, deleted) node name lists.

        Must be implemented by subclasses.
        """
        raise NotImplementedError

    def _select_control_nodes(self, nodes: list[dict]) -> list[dict]:
        """Return control nodes eligible for this resource."""
        return nodes

    def is_skip(self, context: StepContext) -> Result:
        """Determines if the step should be skipped or not."""
        self.to_update = []
        self.to_delete = []
        self._machine_interfaces.clear()
        control = Role.CONTROL.name.lower()
        region_controller = Role.REGION_CONTROLLER.name.lower()
        if self.fqdn:
            node = self.client.cluster.get_node_info(self.fqdn)
            node_roles = node.get("role", [])
            if control not in node_roles and region_controller not in node_roles:
                return Result(ResultType.FAILED, f"{self.fqdn} is not a control node")
            self.control_nodes = [node]
        else:
            self.control_nodes = self.client.cluster.list_nodes_by_role(control)

        juju_machines = set(self.jhelper.get_machines(self.model).keys())

        try:
            self.kube = get_kube_client(self.client, self.kube_namespace)
        except KubeClientError as e:
            LOG.debug("Failed to create k8s client", exc_info=True)
            return Result(ResultType.FAILED, str(e))

        try:
            self.control_nodes = self._select_control_nodes(self.control_nodes)
        except K8SError as e:
            LOG.debug("Failed to select K8S nodes", exc_info=True)
            return Result(ResultType.FAILED, str(e))

        # Skip control nodes whose machines are not yet in juju. This can
        # happen during node removal (machine removed before clusterd cleanup)
        # or during concurrent joins (machine not yet provisioned). Skipping
        # is safe: stale resources are cleaned up later when the node is
        # removed from clusterd, at which point it won't appear in
        # control_nodes and _get_outdated_resources will report it as deleted.
        self.control_nodes = [
            node
            for node in self.control_nodes
            if str(node.get("machineid", "")) in juju_machines
        ]

        try:
            outdated, deleted = self._get_outdated_resources(
                self.control_nodes, self.kube
            )
        except (
            l_exceptions.ApiError,
            self._InterfaceError,
            MachineNotFoundException,
        ) as e:
            LOG.debug("Failed to get outdated resources", exc_info=True)
            return Result(ResultType.FAILED, str(e))

        if self.fqdn:
            # FQDN-scoped runs only update selected nodes. Full reconciliation
            # removes stale resources.
            deleted = []

        if not (outdated or deleted):
            LOG.debug("No resources to update")
            return Result(ResultType.SKIPPED)

        for node in self.control_nodes:
            if node["name"] in outdated:
                self.to_update.append(node)

        # Deleted hostnames correspond to nodes no longer in control_nodes,
        # so we build synthetic entries with just the name for cleanup.
        for hostname in deleted:
            self.to_delete.append({"name": hostname})

        return Result(ResultType.COMPLETED)


class EnsureCiliumDeviceByHostStep(_PerHostK8SResourceStep):
    """Ensure each control node has Cilium device config for its Sunbeam networks."""

    _CILIUM_NAMESPACE = "kube-system"
    _RESTART_TIMEOUT = 300
    _RESTART_POLL_INTERVAL = 5
    _LOCK_TIMEOUT = 300
    _LOCK_RETRY_INTERVAL = 5
    _RESTART_PENDING_ANNOTATION = "sunbeam/restart-pending"
    _TERRAFORM_PLAN = "k8s-plan"

    def __init__(
        self,
        deployment: Deployment,
        client: Client,
        jhelper: JujuHelper,
        model: str,
        fqdn: str | None = None,
        reconcile_existing: bool = False,
    ):
        super().__init__(
            "Ensure Cilium device config",
            "Ensuring Cilium device config per host",
            deployment,
            client,
            jhelper,
            model,
            Networks.INTERNAL,
            kube_namespace=self._CILIUM_NAMESPACE,
            fqdn=fqdn,
        )
        self._reconcile_existing = reconcile_existing
        self._kube_proxy_replacement: bool | None = None
        self.cilium_node_config_resource = (
            K8SHelper.get_lightkube_cilium_node_config_resource()
        )
        self._reconciliation_lock = {
            "ID": str(uuid.uuid4()),
            "Operation": "Cilium reconciliation",
            "Who": fqdn or deployment.name,
        }

    @tenacity.retry(
        wait=tenacity.wait_fixed(_LOCK_RETRY_INTERVAL),
        stop=tenacity.stop_after_delay(_LOCK_TIMEOUT),
        retry=tenacity.retry_if_exception_type(
            (
                ClusterServiceUnavailableException,
                TerraformPlanLockConflictException,
            )
        ),
        reraise=True,
    )
    def _acquire_reconciliation_lock(self) -> None:
        self.client.cluster.lock_terraform_plan(
            self._TERRAFORM_PLAN,
            self._reconciliation_lock,
        )

    def _release_reconciliation_lock(self) -> bool:
        try:
            self.client.cluster.unlock_terraform_plan(
                self._TERRAFORM_PLAN,
                self._reconciliation_lock,
            )
        except (ClusterServiceUnavailableException, HTTPError):
            LOG.debug("Failed to release Cilium reconciliation lock", exc_info=True)
            return False
        return True

    def is_skip(self, context: StepContext) -> Result:
        """Defer change detection until the k8s plan lock is held in run."""
        return Result(ResultType.COMPLETED)

    def _select_control_nodes(self, nodes: list[dict]) -> list[dict]:
        """Include tagged control nodes when reconciling during join."""
        if not (self.fqdn and self._reconcile_existing):
            return nodes

        target_node = nodes[0]
        k8s_nodes = list_nodes(
            self.kube,
            labels={DEPLOYMENT_LABEL: self.deployment.name},
        )
        tagged_node_names = set()
        for k8s_node in k8s_nodes:
            if k8s_node.metadata and k8s_node.metadata.labels:
                hostname = k8s_node.metadata.labels.get(HOSTNAME_LABEL)
                if hostname:
                    tagged_node_names.add(hostname)

        eligible_nodes = [target_node]
        for control_node in self.client.cluster.list_nodes_by_role(
            Role.CONTROL.name.lower()
        ):
            name = control_node["name"]
            if name == target_node["name"]:
                continue
            if name in tagged_node_names:
                eligible_nodes.append(control_node)
            else:
                LOG.debug(
                    "Skipping control node %s without %s label",
                    name,
                    HOSTNAME_LABEL,
                )
        return eligible_nodes

    def run(self, context: StepContext) -> Result:
        """Recalculate and apply Cilium changes under the k8s plan lock."""
        self._kube_proxy_replacement = None
        try:
            self._acquire_reconciliation_lock()
        except (
            ClusterServiceUnavailableException,
            HTTPError,
            TerraformPlanLockConflictException,
        ) as e:
            LOG.debug("Failed to acquire Cilium reconciliation lock", exc_info=True)
            return Result(ResultType.FAILED, str(e))

        try:
            result = super().is_skip(context)
            if result.result_type == ResultType.COMPLETED:
                result = self._apply_changes(context)
        finally:
            lock_released = self._release_reconciliation_lock()

        if not lock_released and result.result_type != ResultType.FAILED:
            return Result(
                ResultType.FAILED,
                "Failed to release Cilium reconciliation lock",
            )
        return result

    def _cilium_node_config_name(self, hostname: str) -> str:
        return f"cilium-devices-{hostname}"

    def _labels(self, hostname: str) -> dict[str, str]:
        return {
            "app.kubernetes.io/managed-by": self.deployment.name,
            HOSTNAME_LABEL: hostname,
        }

    def _cilium_defaults(self, node: dict) -> dict[str, str]:
        """Select explicit service-facing devices for the active datapath.

        Kubernetes 1.36 uses Cilium's kube-proxy replacement. Restricting BPF
        to the internal interface would leave VIPs on other API networks
        unreachable. Include only interfaces in Sunbeam's API/management
        spaces, preserving the exclusion of OVS/physnet uplinks. Keep direct
        routing on the internal interface even when multiple devices match.

        Read the running configuration rather than infer capabilities from
        the charm track: same-track risk changes may change the datapath too.
        """
        internal = self._get_interface(node)
        if self._kube_proxy_replacement is None:
            config = self.kube.get(
                core_v1.ConfigMap, "cilium-config", namespace=self._CILIUM_NAMESPACE
            )
            self._kube_proxy_replacement = (config.data or {}).get(
                "kube-proxy-replacement", "false"
            ) in ("true", "strict")
        if not self._kube_proxy_replacement:
            return {"devices": internal}

        service_spaces = {
            self.deployment.get_space(network)
            for network in (
                Networks.INTERNAL,
                Networks.MANAGEMENT,
                Networks.PUBLIC,
            )
        }
        try:
            service_spaces.add(self.deployment.get_space(Networks.STORAGE))
        except ValueError:
            # A deployment consisting of region controllers need not have storage.
            LOG.debug("No storage space configured for Cilium devices")
        interfaces = self.jhelper.get_machine_interfaces(
            self.model, str(node["machineid"])
        )
        devices = {internal}
        devices.update(
            name
            for name, interface in interfaces.items()
            if interface.space and service_spaces.intersection(interface.space.split())
        )
        return {"devices": ",".join(sorted(devices)), "direct-routing-device": internal}

    def _get_outdated_resources(
        self, nodes: list[dict], kube: "l_client.Client"
    ) -> tuple[list[str], list[str]]:
        node_names = {node["name"] for node in nodes}
        outdated: list[str] = [node["name"] for node in nodes]
        deleted: list[str] = []

        configs = kube.list(
            self.cilium_node_config_resource,
            namespace=self._CILIUM_NAMESPACE,
            labels={"app.kubernetes.io/managed-by": self.deployment.name},
        )

        for config in configs:
            if config.metadata is None or config.metadata.labels is None:
                LOG.debug("CiliumNodeConfig has no metadata or labels")
                continue
            hostname = config.metadata.labels.get(HOSTNAME_LABEL)
            if hostname is None:
                LOG.debug(
                    "CiliumNodeConfig %s has no hostname label",
                    config.metadata.name,
                )
                continue
            if config.spec is None:
                LOG.debug("CiliumNodeConfig %r has no spec", hostname)
                continue
            if hostname not in node_names:
                LOG.debug(
                    "CiliumNodeConfig %s has no matching node",
                    config.metadata.name,
                )
                deleted.append(hostname)
                continue

            # Validate nodeSelector
            node_selector = config.spec.get("nodeSelector", {})
            match_labels = node_selector.get("matchLabels", {})
            if match_labels.get(HOSTNAME_LABEL) != hostname:
                LOG.debug(
                    "CiliumNodeConfig %s has wrong nodeSelector",
                    config.metadata.name,
                )
                continue

            # Validate device selection and the direct-routing interface.
            defaults = config.spec.get("defaults", {})
            expected_defaults = None
            for node in nodes:
                if node["name"] == hostname:
                    expected_defaults = self._cilium_defaults(node)
            if not expected_defaults:
                LOG.debug(
                    "CiliumNodeConfig %s: no interface for node",
                    config.metadata.name,
                )
                continue
            if any(
                defaults.get(key) != expected_defaults.get(key)
                for key in ("devices", "direct-routing-device")
            ):
                LOG.debug(
                    "CiliumNodeConfig %s has wrong defaults (got %s, want %s)",
                    config.metadata.name,
                    defaults,
                    expected_defaults,
                )
                continue

            # Check if a previous restart failed and needs retry
            annotations = (
                config.metadata.annotations if config.metadata.annotations else {}
            )
            if annotations.get(self._RESTART_PENDING_ANNOTATION) == "true":
                LOG.debug(
                    "CiliumNodeConfig %s has pending restart",
                    config.metadata.name,
                )
                continue

            outdated.remove(hostname)
        return outdated, deleted

    def _resolve_k8s_node_name(self, sunbeam_name: str) -> str:
        """Resolve the K8s node name from the sunbeam hostname label.

        Sunbeam identifies nodes by FQDN while Kubernetes may use a short
        hostname for ``metadata.name`` and ``spec.nodeName``.  Look up the
        K8s node by its ``sunbeam/hostname`` label (set by
        ``EnsureK8SUnitsTaggedStep``) and return the authoritative
        ``metadata.name``.
        """
        try:
            nodes = list_nodes(self.kube, labels={HOSTNAME_LABEL: sunbeam_name})
        except K8SError as e:
            raise SunbeamException(
                f"Failed to resolve K8s node name for {sunbeam_name}"
            ) from e
        if not nodes:
            raise SunbeamException(
                f"No K8s node found with label {HOSTNAME_LABEL}={sunbeam_name}"
            )
        if len(nodes) > 1:
            names = [
                str(n.metadata.name) if n.metadata else "<no metadata>" for n in nodes
            ]
            raise SunbeamException(
                f"Multiple K8s nodes found with label "
                f"{HOSTNAME_LABEL}={sunbeam_name}: {names}"
            )
        node = nodes[0]
        if node.metadata is None or node.metadata.name is None:
            raise SunbeamException(f"K8s node for {sunbeam_name} has no metadata.name")
        return str(node.metadata.name)

    def _find_cilium_pod(self, k8s_node_name: str) -> "core_v1.Pod":
        pods = list(
            self.kube.list(
                core_v1.Pod,
                namespace=self._CILIUM_NAMESPACE,
                labels={"k8s-app": "cilium"},
            )
        )
        for pod in pods:
            if pod.spec and pod.spec.nodeName == k8s_node_name:
                return pod
        raise SunbeamException(f"No cilium pod found on node {k8s_node_name}")

    def _wait_for_cilium_ready(self, k8s_node_name: str, deleted_pod_name: str) -> None:
        """Wait until a NEW Ready cilium pod exists on the given node.

        Skips pods matching ``deleted_pod_name`` so the terminating pod
        cannot satisfy the readiness check.
        """
        deadline = time.monotonic() + self._RESTART_TIMEOUT
        while time.monotonic() < deadline:
            try:
                pods = list(
                    self.kube.list(
                        core_v1.Pod,
                        namespace=self._CILIUM_NAMESPACE,
                        labels={"k8s-app": "cilium"},
                    )
                )
            except l_exceptions.ApiError as e:
                raise SunbeamException(
                    f"Failed to list cilium pods during restart wait: {e}"
                ) from e

            for pod in pods:
                if pod.spec and pod.spec.nodeName == k8s_node_name:
                    pod_name = (
                        pod.metadata.name
                        if pod.metadata and pod.metadata.name
                        else None
                    )
                    if pod_name == deleted_pod_name:
                        continue  # skip the terminating pod
                    if pod.status and pod.status.conditions:
                        for condition in pod.status.conditions:
                            if condition.type == "Ready" and condition.status == "True":
                                LOG.debug(
                                    "New cilium pod %s on %s is Ready",
                                    pod_name,
                                    k8s_node_name,
                                )
                                return
            LOG.debug("Waiting for cilium pod on %s to be Ready", k8s_node_name)
            time.sleep(self._RESTART_POLL_INTERVAL)

        raise SunbeamException(
            f"Cilium pod on {k8s_node_name} did not become Ready "
            f"within {self._RESTART_TIMEOUT}s"
        )

    def _restart_cilium_on_node(self, sunbeam_node_name: str) -> None:
        k8s_node_name = self._resolve_k8s_node_name(sunbeam_node_name)
        pod = self._find_cilium_pod(k8s_node_name)
        pod_name = (
            pod.metadata.name if pod.metadata and pod.metadata.name else "unknown"
        )
        LOG.debug("Deleting cilium pod %s on node %s", pod_name, k8s_node_name)
        self.kube.delete(core_v1.Pod, pod_name, namespace=self._CILIUM_NAMESPACE)
        self._wait_for_cilium_ready(k8s_node_name, deleted_pod_name=pod_name)

    def _apply_changes(self, context: StepContext) -> Result:
        """Apply or delete CiliumNodeConfig resources and restart cilium pods."""
        for node in self.to_update:
            name = node["name"]
            try:
                defaults = self._cilium_defaults(node)
            except (
                MachineNotFoundException,
                self._InterfaceError,
                l_exceptions.ApiError,
            ) as e:
                LOG.debug(
                    "Failed to get machine for CiliumNodeConfig on %s",
                    name,
                    exc_info=True,
                )
                return Result(
                    ResultType.FAILED,
                    f"Failed to determine Cilium device configuration for {name}: {e}",
                )

            try:
                self.kube.apply(
                    self.cilium_node_config_resource(
                        metadata=meta_v1.ObjectMeta(
                            name=self._cilium_node_config_name(name),
                            labels=self._labels(name),
                            annotations={
                                self._RESTART_PENDING_ANNOTATION: "true",
                            },
                        ),
                        spec={
                            "nodeSelector": {
                                "matchLabels": {
                                    HOSTNAME_LABEL: name,
                                },
                            },
                            "defaults": defaults,
                        },
                    ),
                    field_manager=self.deployment.name,
                    force=True,
                )
            except l_exceptions.ApiError:
                LOG.debug("Failed to apply CiliumNodeConfig", exc_info=True)
                return Result(
                    ResultType.FAILED,
                    f"Failed to apply CiliumNodeConfig for {name}",
                )

            try:
                self._restart_cilium_on_node(name)
            except SunbeamException as e:
                return Result(ResultType.FAILED, str(e))

            # Clear restart-pending after successful restart
            try:
                self.kube.patch(
                    self.cilium_node_config_resource,
                    self._cilium_node_config_name(name),
                    {
                        "metadata": {
                            "annotations": {
                                self._RESTART_PENDING_ANNOTATION: "false",
                            }
                        }
                    },
                    namespace=self._CILIUM_NAMESPACE,
                    patch_type=l_patch_type.PatchType.MERGE,
                )
            except l_exceptions.ApiError:
                LOG.debug(
                    "Failed to clear restart-pending annotation for %s",
                    name,
                    exc_info=True,
                )

        for node in self.to_delete:
            name = node["name"]
            try:
                self.kube.delete(
                    self.cilium_node_config_resource,
                    self._cilium_node_config_name(name),
                    namespace=self._CILIUM_NAMESPACE,
                )
            except l_exceptions.ApiError:
                LOG.debug(
                    "Failed to delete CiliumNodeConfig for %s",
                    name,
                    exc_info=True,
                )
                continue

            try:
                self._restart_cilium_on_node(name)
            except SunbeamException:
                LOG.debug(
                    "Failed to restart cilium on %s after config deletion",
                    name,
                    exc_info=True,
                )
                continue

        return Result(ResultType.COMPLETED)


class EnsureL2AdvertisementByHostStep(_PerHostK8SResourceStep):
    """Ensure IP Pool is advertised by L2Advertisement resources."""

    _APPLICATION = APPLICATION

    def __init__(
        self,
        deployment: Deployment,
        client: Client,
        jhelper: JujuHelper,
        model: str,
        network: Networks,
        pool: str,
        fqdn: str | None = None,
        optional_if_pool_missing: bool = False,
        remove_legacy: bool = False,
    ):
        super().__init__(
            "Ensure L2 advertisement",
            "Ensuring L2 advertisement",
            deployment,
            client,
            jhelper,
            model,
            network,
            kube_namespace=K8SHelper.get_loadbalancer_namespace(),
            fqdn=fqdn,
        )
        self.pool = pool
        self.optional_if_pool_missing = optional_if_pool_missing
        self.remove_legacy = remove_legacy
        self._legacy_to_remove = False
        self._has_replacement_nodes = False
        self.lbpool_resource = K8SHelper.get_lightkube_loadbalancer_resource()
        self.l2_advertisement_resource = (
            K8SHelper.get_lightkube_l2_advertisement_resource()
        )
        self.l2_advertisement_namespace = K8SHelper.get_loadbalancer_namespace()
        self._ip_address_pools = [pool]

    def _get_ip_address_pools(self, kube: "l_client.Client") -> list[str]:
        """Return the pools to advertise: the pool and its pinned IPs pool."""
        pinned_pool = K8SHelper.get_pinned_pool_name(self.pool)
        try:
            kube.get(
                self.lbpool_resource,
                name=pinned_pool,
                namespace=self.l2_advertisement_namespace,
            )
        except l_exceptions.ApiError as e:
            if e.status.code == 404:
                return [self.pool]
            raise
        return [self.pool, pinned_pool]

    def is_skip(self, context: StepContext) -> Result:
        """Check for per-host changes and a legacy advertisement to retire."""
        self.to_update = []
        self.to_delete = []
        self._legacy_to_remove = False
        self._has_replacement_nodes = False
        if self.optional_if_pool_missing:
            try:
                kube = get_kube_client(self.client, self.kube_namespace)
                kube.get(
                    self.lbpool_resource,
                    name=self.pool,
                    namespace=self.l2_advertisement_namespace,
                )
            except KubeClientError as e:
                LOG.debug("Failed to create k8s client", exc_info=True)
                return Result(ResultType.FAILED, str(e))
            except l_exceptions.ApiError as e:
                if e.status.code == 404:
                    LOG.debug(
                        "Skipping L2 advertisement for missing optional pool %s",
                        self.pool,
                    )
                    return Result(ResultType.SKIPPED)
                LOG.debug("Failed to get ipaddresspool %s", self.pool, exc_info=True)
                return Result(ResultType.FAILED, str(e))

        result = super().is_skip(context)
        if (
            result.result_type == ResultType.FAILED
            or not self.remove_legacy
            or self.fqdn
            or not self._has_replacement_nodes
        ):
            return result
        try:
            self.kube.get(
                self.l2_advertisement_resource,
                name=self.pool,
                namespace=self.l2_advertisement_namespace,
            )
        except l_exceptions.ApiError as e:
            if e.status.code == 404:
                return result
            return Result(ResultType.FAILED, str(e))
        self._legacy_to_remove = True
        return Result(ResultType.COMPLETED)

    def _labels(self, name: str, space: str) -> dict[str, str]:
        """Return labels for the L2 advertisement."""
        return {
            "app.kubernetes.io/managed-by": self.deployment.name,
            "app.kubernetes.io/instance": self._instance_label(
                self.network.value.lower(), name
            ),
            "app.kubernetes.io/name": self._name_label(self.network.value.lower()),
            HOSTNAME_LABEL: name,
            "sunbeam/space": space,
            "sunbeam/network": self.network.value.lower(),
        }

    def _l2_advertisement_name(self, node: str) -> str:
        """Return L2 advertisement name for the node."""
        return f"{self.network.value.lower()}-{node}"

    def _name_label(self, network: str):
        """Return name label for the L2 advertisement."""
        return f"{network}-l2"

    def _instance_label(self, network: str, name: str):
        """Return instance label for the L2 advertisement."""
        return self._name_label(network) + "-" + name

    def _node_selectors(self, hostname: str) -> list[dict]:
        return [{"matchLabels": {HOSTNAME_LABEL: hostname}}]

    def _has_public_interface(self, node: dict) -> bool:
        try:
            self._get_interface(node)
        except self._InterfaceError as e:
            LOG.debug("%s", e)
            return False
        return True

    def _get_outdated_resources(
        self, nodes: list[dict], kube: "l_client.Client"
    ) -> tuple[list[str], list[str]]:
        """Get outdated L2 advertisement."""
        if self.network == Networks.PUBLIC:
            nodes = [node for node in nodes if self._has_public_interface(node)]
        self._has_replacement_nodes = bool(nodes)
        self._ip_address_pools = self._get_ip_address_pools(kube)
        node_names = {node["name"] for node in nodes}
        outdated: list[str] = [node["name"] for node in nodes]
        deleted: list[str] = []

        l2_advertisements = kube.list(
            self.l2_advertisement_resource,
            namespace=self.l2_advertisement_namespace,
            labels={
                "app.kubernetes.io/managed-by": self.deployment.name,
                "app.kubernetes.io/name": self._name_label(self.network.value.lower()),
            },
        )

        for l2_ad in l2_advertisements:
            if l2_ad.metadata is None or l2_ad.metadata.labels is None:
                LOG.debug("L2 advertisement has no metadata nor labels")
                continue
            hostname = l2_ad.metadata.labels.get(HOSTNAME_LABEL)

            if hostname is None:
                LOG.debug(
                    "L2 advertisement %s has no hostname label",
                    l2_ad.metadata.name,
                )
                continue
            if l2_ad.spec is None:
                LOG.debug("L2 advertisement %r has no spec", hostname)
                continue
            if hostname not in node_names:
                LOG.debug(
                    "L2 advertisement %s has no matching node",
                    l2_ad.metadata.name,
                )
                deleted.append(hostname)
                continue
            if l2_ad.spec.get("ipAddressPools", []) != self._ip_address_pools:
                LOG.debug(
                    "L2 advertisement %s has wrong allocated ip pool",
                    l2_ad.metadata.name,
                )
                continue
            interface = None
            for node in nodes:
                if node["name"] == hostname:
                    interface = self._get_interface(node)
            if not interface:
                LOG.debug(
                    "L2 advertisement %s has no allocated interface",
                    l2_ad.metadata.name,
                )
                continue
            if l2_ad.spec.get("interfaces") != [interface]:
                LOG.debug(
                    "L2 advertisement %s has wrong allocated interface",
                    l2_ad.metadata.name,
                )
                continue
            if l2_ad.spec.get("nodeSelectors") != self._node_selectors(hostname):
                LOG.debug(
                    "L2 advertisement %s does not select node %s",
                    l2_ad.metadata.name,
                    hostname,
                )
                continue
            outdated.remove(hostname)
        return outdated, deleted

    @tenacity.retry(
        wait=tenacity.wait_fixed(15),
        stop=tenacity.stop_after_delay(600),
        retry=tenacity.retry_if_exception_type(tenacity.TryAgain),
        reraise=True,
    )
    def _ensure_l2_advertisement(self, name: str, interface: str):
        try:
            self.kube.apply(
                self.l2_advertisement_resource(
                    metadata=meta_v1.ObjectMeta(
                        name=self._l2_advertisement_name(name),
                        labels=self._labels(
                            name, self.deployment.get_space(self.network)
                        ),
                    ),
                    spec={
                        "ipAddressPools": self._ip_address_pools,
                        "interfaces": [interface],
                        "nodeSelectors": self._node_selectors(name),
                    },
                ),
                field_manager=self.deployment.name,
                force=True,
            )
        except l_exceptions.ApiError as e:
            if e.status.code == 500 and "failed calling webhook" in str(e.status):
                raise tenacity.TryAgain("Trying to patch again")
            raise

    def run(self, context: StepContext) -> Result:
        """Run the step to completion.

        Invoked when the step is run and returns a ResultType to indicate

        :return:
        """
        node_not_found = []

        for node in self.to_update:
            name = node["name"]
            try:
                interface = self._get_interface(node)
            except MachineNotFoundException:
                LOG.debug(
                    "Failed to get the machine for L2 advertisement on %s",
                    name,
                    exc_info=True,
                )
                node_not_found.append(name)
                continue

            try:
                self._ensure_l2_advertisement(name, interface)
            except l_exceptions.ApiError:
                LOG.debug("Failed to update L2 advertisement", exc_info=True)
                return Result(
                    ResultType.FAILED, f"Failed to update L2 advertisement for {name}"
                )

        if node_not_found:
            return Result(
                ResultType.SKIPPED,
                "Failed to get machines for L2 advertisement on nodes: "
                + ", ".join(node_not_found),
            )

        for node in self.to_delete:
            try:
                self.kube.delete(
                    self.l2_advertisement_resource,
                    self._l2_advertisement_name(node["name"]),
                    namespace=self.l2_advertisement_namespace,
                )
            except l_exceptions.ApiError:
                LOG.debug("Failed to delete L2 advertisement", exc_info=True)
                continue

        if self._legacy_to_remove:
            try:
                self.kube.delete(
                    self.l2_advertisement_resource,
                    self.pool,
                    namespace=self.l2_advertisement_namespace,
                )
            except l_exceptions.ApiError as e:
                if e.status.code != 404:
                    return Result(
                        ResultType.FAILED,
                        f"Failed to delete legacy L2 advertisement {self.pool}: {e}",
                    )

        return Result(ResultType.COMPLETED)


class EnsureDefaultL2AdvertisementMutedStep(BaseStep):
    """Ensure default l2 advertisement is muted."""

    _APPLICATION = APPLICATION

    def __init__(
        self,
        deployment: Deployment,
        client: Client,
        jhelper: JujuHelper,
    ):
        super().__init__(
            "Mute default L2 advertisement",
            "Ensuring default L2 advertisement is muted",
        )
        self.deployment = deployment
        self.client = client
        self.jhelper = jhelper
        self.l2_advertisement_resource = (
            K8SHelper.get_lightkube_l2_advertisement_resource()
        )
        self.l2_advertisement_namespace = K8SHelper.get_loadbalancer_namespace()
        # Default l2 advertisement has the name of the pool
        self.default_l2_advertisement = K8SHelper.get_internal_pool_name()
        self.node_selectors = [
            {
                "matchLabels": {
                    "kubernetes.io/hostname": "not-existing.sunbeam",
                }
            }
        ]

    def is_skip(self, context: StepContext) -> Result:
        """Determines if the step should be skipped or not.

        :return: ResultType.SKIPPED if the Step should be skipped,
                 ResultType.COMPLETED or ResultType.FAILED otherwise
        """
        try:
            self.kube = get_kube_client(
                self.client,
                self.l2_advertisement_namespace,
            )
        except KubeClientError as e:
            LOG.debug("Failed to create k8s client", exc_info=True)
            return Result(ResultType.FAILED, str(e))

        try:
            l2_advertisement = self.kube.get(
                self.l2_advertisement_resource,
                self.default_l2_advertisement,
                namespace=self.l2_advertisement_namespace,
            )
        except l_exceptions.ApiError as e:
            if e.status.code == 404:
                LOG.debug("L2 advertisement not found, skipping")
                return Result(ResultType.SKIPPED)
            LOG.debug("Failed to get default L2 advertisement", exc_info=True)
            return Result(ResultType.FAILED, str(e))

        if (
            l2_advertisement.spec
            and l2_advertisement.spec.get("nodeSelectors") == self.node_selectors
        ):
            return Result(ResultType.SKIPPED)

        return Result(ResultType.COMPLETED)

    def run(self, context: StepContext) -> Result:
        """Run the step to completion.

        Invoked when the step is run and returns a ResultType to indicate

        :return:
        """
        try:
            self.kube.apply(
                self.l2_advertisement_resource(
                    metadata=meta_v1.ObjectMeta(
                        name=self.default_l2_advertisement,
                    ),
                    spec={
                        "nodeSelectors": self.node_selectors,
                    },
                ),
                field_manager=self.deployment.name,
                force=True,
            )
        except l_exceptions.ApiError:
            LOG.debug("Failed to update default L2 advertisement", exc_info=True)
            return Result(
                ResultType.FAILED, "Failed to update L2 default advertisement"
            )

        return Result(ResultType.COMPLETED)


class PatchServiceExternalTrafficStep(BaseStep):
    """Patch service external traffic policy to Local.

    This is a workaround for LP#2111922.
    Using externalTrafficPolicy will force metallb to announce
    from nodes hosting the pods of the deployment. Since Juju does
    not support HA on k8s, only the node hosting the Juju pod will be
    eligible to announce the service IP. This will that the connection
    isn't broken when new k8s node join, as the mac address will not change
    uncontrollably.
    """

    def __init__(
        self,
        deployment: Deployment,
        service_name: str,
        namespace: str,
    ):
        super().__init__(
            "Patch Service Traffic announcement",
            "Patching Service Traffic announcement",
        )
        self.deployment = deployment
        self.client = deployment.get_client()
        self.service_name = service_name
        self.namespace = namespace

    def is_skip(self, context: StepContext) -> Result:
        """Determines if the step should be skipped or not.

        :return: ResultType.SKIPPED if the Step should be skipped,
                 ResultType.COMPLETED or ResultType.FAILED otherwise
        """
        try:
            self.kube = get_kube_client(
                self.client,
                self.namespace,
            )
        except KubeClientError as e:
            LOG.debug("Failed to create k8s client", exc_info=True)
            return Result(ResultType.FAILED, str(e))

        try:
            service = self.kube.get(core_v1.Service, name=self.service_name)
            if service.spec is None or service.spec.externalTrafficPolicy == "Local":
                return Result(ResultType.SKIPPED)
        except l_exceptions.ApiError as e:
            LOG.debug("Failed to get service", exc_info=True)
            return Result(ResultType.FAILED, str(e))
        return Result(ResultType.COMPLETED)

    def run(self, context: StepContext) -> Result:
        """Run the step to completion."""
        try:
            service = self.kube.get(core_v1.Service, name=self.service_name)
            if service.spec is None:
                LOG.debug("Service has no spec")
                return Result(ResultType.FAILED, "Service has no spec")

            service.spec.externalTrafficPolicy = "Local"
            self.kube.patch(
                core_v1.Service,
                name=self.service_name,
                namespace=self.namespace,
                obj={
                    "spec": {
                        "externalTrafficPolicy": "Local",
                    }
                },
            )
        except (l_exceptions.ApiError, K8SError) as e:
            LOG.debug("Failed to patch service", exc_info=True)
            return Result(ResultType.FAILED, str(e))

        return Result(ResultType.COMPLETED)


class EnsurePinnedEndpointIPPoolsStep(BaseStep):
    """Keep IPs configured for ingress endpoints out of automatic allocation.

    MetalLB hands a pool's addresses to any LoadBalancer service that does
    not request a specific IP, so a pinned endpoint IP can be taken by
    another service before traefik requests it (LP: #2150204). For every
    pool that should hold a pinned IP, this step removes it from the pool
    (the k8s charm's pool, or a pool sunbeam manages directly) and moves it
    to a companion pool that is never used for automatic allocation,
    advertised wherever the source pool is. IPs no longer pinned are given
    back.

    Reconciliation is incremental and based on live state (the pool's
    current addresses and the companion pool's current contents), not on
    the pool's originally configured range: a pool is only touched when a
    pin actually needs to move in or out of it, so unrelated live changes
    to a pool (e.g. a widened range) are preserved. This step is idempotent
    and must run after every step that (re)configures the pools it manages,
    including on refresh, join and upgrade paths, not just on first deploy.
    """

    _POOL_UPDATE_TIMEOUT = 600
    _POOL_UPDATE_INTERVAL = 10

    @staticmethod
    def _pool_address(ip: AnyAddress) -> str:
        return f"{ip}/{ip.max_prefixlen}"

    @staticmethod
    def _parse_pool_address(address: str) -> AnyAddress:
        return ipaddress.ip_network(address, strict=False).network_address

    def __init__(
        self,
        deployment: Deployment,
        client: Client,
        jhelper: JujuHelper,
        model: str,
    ):
        super().__init__(
            "Reserve endpoint IPs",
            "Reserving IPs configured for ingress endpoints",
        )
        self.deployment = deployment
        self.client = client
        self.jhelper = jhelper
        self.model = model
        self.k8s_pool = deployment.internal_ip_pool
        self.namespace = K8SHelper.get_loadbalancer_namespace()
        self.lbpool_resource = K8SHelper.get_lightkube_loadbalancer_resource()
        self.l2_advertisement_resource = (
            K8SHelper.get_lightkube_l2_advertisement_resource()
        )
        self.pinned_ips: dict[str, AnyAddress] = {}
        self.existing_pinned_pools: list = []

    def k8s_loadbalancer_range(self) -> str | None:
        """Return the range configured for the k8s charm's pool.

        Used only to classify which pool a pinned IP belongs to; the actual
        live contents of the pool are read separately, so a live change to
        this range unrelated to pinning is never overwritten.
        """
        return get_loadbalancer_config(self.client)

    def extra_pool_ranges(self) -> dict[str, list[str]]:
        """Return the configured ranges of the pools managed by sunbeam.

        Same classification role as ``k8s_loadbalancer_range``, for pools
        other than the k8s charm's one (e.g. MAAS public/storage pools).
        """
        return {}

    def source_ranges(self) -> dict[str, list[str]]:
        """Return the classification ranges of every pool this step manages."""
        ranges: dict[str, list[str]] = {}
        if k8s_range := self.k8s_loadbalancer_range():
            ranges[self.k8s_pool] = split_ip_ranges(k8s_range)
        ranges.update(self.extra_pool_ranges())
        return ranges

    def _list_existing_pinned_pools(self) -> list:
        pools = self.kube.list(
            self.lbpool_resource,
            namespace=self.namespace,
            labels={"app.kubernetes.io/managed-by": self.deployment.name},
        )
        return [
            pool
            for pool in pools
            if pool.metadata
            and pool.metadata.labels
            and PINNED_POOL_SOURCE_LABEL in pool.metadata.labels
        ]

    def is_skip(self, context: StepContext) -> Result:
        """Skip when no IP is pinned and no pinned IPs pool is left over."""
        self.pinned_ips = get_pinned_endpoint_ips(self.client)
        try:
            self.kube = get_kube_client(self.client, self.namespace)
            self.existing_pinned_pools = self._list_existing_pinned_pools()
        except KubeClientError as e:
            return Result(ResultType.FAILED, str(e))
        except l_exceptions.ApiError as e:
            LOG.debug("Failed to list IP address pools", exc_info=True)
            return Result(ResultType.FAILED, str(e))

        if not self.pinned_ips and not self.existing_pinned_pools:
            return Result(ResultType.SKIPPED)
        return Result(ResultType.COMPLETED)

    def _find_conflicts(self) -> list[str]:
        """Return the pinned IPs already used by another LoadBalancer service."""
        conflicts = []
        services = self.kube.list(core_v1.Service, namespace="*")
        for service in services:
            if not service.spec or service.spec.type != "LoadBalancer":
                continue
            if not service.metadata or not service.status:
                continue
            load_balancer = service.status.loadBalancer
            ingresses = load_balancer.ingress if load_balancer else None
            for ingress in ingresses or []:
                if not ingress.ip:
                    continue
                for endpoint, ip in self.pinned_ips.items():
                    if ingress.ip != str(ip):
                        continue
                    application = INGRESS_ENDPOINT_APPLICATION_MAP[endpoint]
                    if service.metadata.namespace == OPENSTACK_MODEL and (
                        service.metadata.name in (application, f"{application}-lb")
                    ):
                        continue
                    conflicts.append(
                        f"IP {ip} configured for the {endpoint} endpoint is "
                        "already used by LoadBalancer service "
                        f"{service.metadata.namespace}/{service.metadata.name}"
                    )
        return conflicts

    def _get_pool(self, name: str):
        try:
            return self.kube.get(
                self.lbpool_resource, name=name, namespace=self.namespace
            )
        except l_exceptions.ApiError as e:
            if e.status.code == 404:
                return None
            raise

    def _set_pool_addresses(self, pool, addresses: list[str]) -> None:
        if pool.spec.get("addresses") == addresses:
            return
        pool.spec["addresses"] = addresses
        self.kube.replace(pool)

    def _get_live_ranges(self, source: str) -> list[str] | None:
        """Return the current live addresses of ``source``.

        None if the pool does not exist yet (nothing to reconcile there
        until the step that creates it has run).
        """
        if source == self.k8s_pool:
            config = self.jhelper.get_app_config(APPLICATION, self.model)
            cidrs = config.get("load-balancer-cidrs")
            return split_ip_ranges(cidrs) if cidrs else []
        pool = self._get_pool(source)
        if pool is None:
            return None
        return list(pool.spec.get("addresses", []))

    def _set_live_ranges(self, source: str, ranges: list[str]) -> None:
        """Write new live addresses to ``source``."""
        if source == self.k8s_pool:
            cidrs = " ".join(ranges)
            config = self.jhelper.get_app_config(APPLICATION, self.model)
            if config.get("load-balancer-cidrs") != cidrs:
                self.jhelper.set_app_config(
                    APPLICATION, self.model, {"load-balancer-cidrs": cidrs}
                )
            return
        pool = self._get_pool(source)
        if pool is not None:
            self._set_pool_addresses(pool, ranges)

    def _wait_for_pool_without(
        self, name: str, ips: typing.Iterable[AnyAddress]
    ) -> None:
        """Wait until the pool no longer holds any of ``ips``."""
        ips = list(ips)
        if not ips:
            return
        for attempt in tenacity.Retrying(
            wait=tenacity.wait_fixed(self._POOL_UPDATE_INTERVAL),
            stop=tenacity.stop_after_delay(self._POOL_UPDATE_TIMEOUT),
            retry=tenacity.retry_if_exception_type(tenacity.TryAgain),
            reraise=True,
        ):
            with attempt:
                ranges = self._get_live_ranges(name)
                if ranges is None:
                    return
                if any(ip_in_ranges(ip, ranges) for ip in ips):
                    raise tenacity.TryAgain()

    def _reconcile_companion_pool(self, source: str, ips: set[AnyAddress]) -> None:
        """Create, update or delete the companion pool of ``source``."""
        name = K8SHelper.get_pinned_pool_name(source)
        if not ips:
            if self._get_pool(name) is not None:
                self.kube.delete(self.lbpool_resource, name, namespace=self.namespace)
            return
        self.kube.apply(
            self.lbpool_resource(
                metadata=meta_v1.ObjectMeta(
                    name=name,
                    namespace=self.namespace,
                    labels={
                        "app.kubernetes.io/managed-by": self.deployment.name,
                        PINNED_POOL_SOURCE_LABEL: source,
                    },
                ),
                spec={
                    "addresses": sorted(self._pool_address(ip) for ip in ips),
                    "autoAssign": False,
                },
            ),
            field_manager=self.deployment.name,
            force=True,
        )

    def _update_l2_advertisements(self, has_companion: dict[str, bool]) -> None:
        """Advertise each pinned IPs pool wherever its source pool is."""
        l2_advertisements = self.kube.list(
            self.l2_advertisement_resource,
            namespace=self.namespace,
            labels={"app.kubernetes.io/managed-by": self.deployment.name},
        )
        for l2_ad in l2_advertisements:
            if not l2_ad.metadata or not l2_ad.metadata.name or not l2_ad.spec:
                continue
            pools = l2_ad.spec.get("ipAddressPools", [])
            for source, companion_exists in has_companion.items():
                if source not in pools:
                    continue
                expected = [source]
                if companion_exists:
                    expected.append(K8SHelper.get_pinned_pool_name(source))
                if pools != expected:
                    self.kube.patch(
                        self.l2_advertisement_resource,
                        l2_ad.metadata.name,
                        {"spec": {"ipAddressPools": expected}},
                        namespace=self.namespace,
                        patch_type=l_patch_type.PatchType.MERGE,
                    )
                break

    def _reconcile_pool(
        self,
        source: str,
        desired: set[AnyAddress],
        existing: set[AnyAddress],
    ) -> bool | None:
        """Move pins in/out of ``source`` as needed.

        Returns whether a companion pool exists for ``source`` afterwards,
        or None if ``source`` does not exist yet.
        """
        to_carve_out = desired - existing
        to_restore = existing - desired
        if not to_carve_out and not to_restore:
            return bool(existing)

        live_ranges = self._get_live_ranges(source)
        if live_ranges is None:
            LOG.debug("Pool %s not found yet, skipping", source)
            return None

        # Safe ordering under MetalLB's no-overlap rule, so an IP is never
        # claimed by two pools at once: shrink the source first (dropping
        # the newly pinned IPs), only then let the companion pool claim
        # them; only then widen the source back for the released IPs (the
        # companion pool has already dropped them by that point).
        intermediate = live_ranges
        if to_carve_out:
            intermediate = exclude_ips_from_ranges(live_ranges, to_carve_out)
            self._set_live_ranges(source, intermediate)
            if source == self.k8s_pool:
                self._wait_for_pool_without(source, to_carve_out)

        new_companion = (existing - to_restore) | to_carve_out
        self._reconcile_companion_pool(source, new_companion)

        if to_restore:
            final = [*intermediate, *(self._pool_address(ip) for ip in to_restore)]
            self._set_live_ranges(source, final)

        return bool(new_companion)

    def run(self, context: StepContext) -> Result:
        """Move pinned IPs to dedicated pools, incrementally."""
        try:
            source_ranges = self.source_ranges()
        except ValueError as e:
            LOG.debug("Failed to get load balancer ranges", exc_info=True)
            return Result(ResultType.FAILED, str(e))

        pinned = list(dict.fromkeys(self.pinned_ips.values()))
        companion_by_source: dict[str, set[AnyAddress]] = {}
        for pool in self.existing_pinned_pools:
            source = pool.metadata.labels[PINNED_POOL_SOURCE_LABEL]
            companion_by_source[source] = {
                self._parse_pool_address(address)
                for address in pool.spec.get("addresses", [])
            }

        try:
            conflicts = self._find_conflicts()
            if conflicts:
                return Result(
                    ResultType.FAILED,
                    "; ".join(conflicts)
                    + ". Configure another IP for the endpoint, or free this IP"
                    " first.",
                )

            has_companion: dict[str, bool] = {}
            for source, ranges in source_ranges.items():
                desired = {ip for ip in pinned if ip_in_ranges(ip, ranges)}
                existing = companion_by_source.get(source, set())
                if ranges and desired and not exclude_ips_from_ranges(ranges, desired):
                    return Result(
                        ResultType.FAILED,
                        f"All addresses of the {source} load balancer pool are "
                        "configured for ingress endpoints, at least one must "
                        "be left for the other LoadBalancer services",
                    )
                companion_exists = self._reconcile_pool(source, desired, existing)
                if companion_exists is not None:
                    has_companion[source] = companion_exists

            self._update_l2_advertisements(has_companion)
        except (l_exceptions.ApiError, JujuException) as e:
            LOG.debug("Failed to reserve endpoint IPs", exc_info=True)
            return Result(ResultType.FAILED, str(e))
        except tenacity.TryAgain:
            return Result(
                ResultType.FAILED,
                "Timed out waiting for a pinned IP to be removed from its "
                "load balancer pool",
            )

        return Result(ResultType.COMPLETED)
