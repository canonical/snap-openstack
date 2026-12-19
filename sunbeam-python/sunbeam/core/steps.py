# SPDX-FileCopyrightText: 2023 - Canonical Ltd
# SPDX-License-Identifier: Apache-2.0

import abc
import logging
import typing

import tenacity

from sunbeam.clusterd.client import Client
from sunbeam.clusterd.service import (
    ConfigItemNotFoundException,
)
from sunbeam.core.common import (
    BaseStep,
    Result,
    ResultType,
    Role,
    StepContext,
    convert_retry_failure_as_result,
    exclude_ips_from_ranges,
    read_config,
    roles_to_str_list,
)
from sunbeam.core.deployment import Deployment
from sunbeam.core.juju import (
    ApplicationNotFoundException,
    JujuException,
    JujuHelper,
    ModelNotFoundException,
)
from sunbeam.core.k8s import K8SHelper
from sunbeam.core.manifest import Manifest
from sunbeam.core.openstack import get_pinned_endpoint_ips
from sunbeam.core.terraform import (
    TerraformException,
    TerraformHelper,
    TerraformStateLockedException,
)
from sunbeam.lazy import LazyImport

if typing.TYPE_CHECKING:
    import lightkube.config.kubeconfig as l_kubeconfig
    import lightkube.core.client as l_client
    import lightkube.core.exceptions as l_exceptions
    import lightkube.types as l_patch_type
    from lightkube.models import meta_v1
    from lightkube.resources import core_v1
else:
    l_kubeconfig = LazyImport("lightkube.config.kubeconfig")
    l_client = LazyImport("lightkube.core.client")
    l_exceptions = LazyImport("lightkube.core.exceptions")
    meta_v1 = LazyImport("lightkube.models.meta_v1")
    core_v1 = LazyImport("lightkube.resources.core_v1")
    l_patch_type = LazyImport("lightkube.types")


LOG = logging.getLogger(__name__)


def _get_lb_service(
    kube: "l_client.Client", service_name: str, find_lb: bool = True
) -> "core_v1.Service":
    """Look up a service by name, optionally preferring its LoadBalancer service.

    With find_lb, ``<service_name>-lb`` is tried first and ``service_name`` is
    the fallback. Callers pass the base service name (e.g. ``traefik``).

    :raises ApiError: the last 404 if no candidate exists, or any non-404 error.
    """
    candidates = [f"{service_name}-lb", service_name] if find_lb else [service_name]

    for candidate in candidates[:-1]:
        try:
            return kube.get(core_v1.Service, candidate)
        except l_exceptions.ApiError as e:
            if e.status.code != 404:
                raise
            LOG.debug("Service %r not found, trying next candidate", candidate)
    return kube.get(core_v1.Service, candidates[-1])


def _ignored_services_result(services: list[str], skipped: int) -> Result:
    """Result of a LoadBalancer patch run that skipped some services.

    SKIPPED when every service was skipped under ignore_errors, matching
    is_skip(), so the plan does not report a step that patched nothing as
    completed. COMPLETED otherwise.
    """
    if services and skipped == len(services):
        return Result(
            ResultType.SKIPPED,
            "No LoadBalancer service found, skipping as ignore_errors is set",
        )
    return Result(ResultType.COMPLETED)


class DeployMachineApplicationStep(BaseStep):
    """Base class to deploy machine application using Terraform cloud."""

    uses_target_charm_base = False

    def __init__(
        self,
        deployment: Deployment,
        client: Client,
        tfhelper: TerraformHelper,
        jhelper: JujuHelper,
        manifest: Manifest,
        config: str,
        application: str,
        model: str,
        roles: list[Role] | list[list[Role]] | None = None,
        banner: str = "",
        description: str = "",
        wait_for_readiness: bool = True,
    ):
        super().__init__(banner, description)
        self.deployment = deployment
        self.client = client
        self.tfhelper = tfhelper
        self.jhelper = jhelper
        self.manifest = manifest
        self.config = config
        self.application = application
        self.model = model
        self.roles = roles or []
        self.wait_for_readiness = wait_for_readiness

    def extra_tfvars(self) -> dict:
        """Extra terraform vars to pass to terraform apply."""
        return {}

    def tf_apply_extra_args(self) -> list:
        """Extra args for the terraform apply command."""
        return []

    def get_application_timeout(self) -> int:
        """Application timeout in seconds."""
        return 600

    def get_accepted_application_status(self) -> list[str]:
        """Accepted status to pass wait_application_ready function."""
        return ["active", "unknown"]

    @tenacity.retry(
        wait=tenacity.wait_fixed(60),
        stop=tenacity.stop_after_delay(300),
        retry=tenacity.retry_if_exception_type(TerraformStateLockedException),
        retry_error_callback=convert_retry_failure_as_result,
    )
    def run(self, context: StepContext) -> Result:
        """Apply terraform configuration to deploy sunbeam machine."""
        try:
            extra_tfvars = self.extra_tfvars()

            # Add Juju model details
            extra_tfvars["machine_model_uuid"] = self.jhelper.get_model_uuid(self.model)

            if "machine_ids" not in extra_tfvars:
                machine_ids: set[str] = set()
                nodes: list[dict] = []

                for role in self.roles:
                    if isinstance(role, Role):
                        role = [role]
                    nodes = self.client.cluster.list_nodes_by_role(
                        roles_to_str_list(role)
                    )
                    machine_ids.update(
                        {
                            node["machineid"]
                            for node in nodes
                            if node.get("machineid", -1) != -1
                        }
                    )

                extra_tfvars["machine_ids"] = sorted(machine_ids)

            if self.uses_target_charm_base:
                extra_tfvars["charm_base"] = self.jhelper.get_deployment_charm_base(
                    self.model,
                    self.application,
                    machine_ids=extra_tfvars["machine_ids"],
                )

            self.tfhelper.update_tfvars_and_apply_tf(
                self.client,
                self.manifest,
                tfvar_config=self.config,
                override_tfvars=extra_tfvars,
                tf_apply_extra_args=self.tf_apply_extra_args(),
                reporter=context.reporter,
            )
        except (JujuException, TerraformException) as e:
            return Result(ResultType.FAILED, str(e))

        # Note(gboutry): application is in state unknown when it's deployed
        # without units
        if self.wait_for_readiness:
            try:
                self.jhelper.wait_application_ready(
                    self.application,
                    self.model,
                    accepted_status=self.get_accepted_application_status(),
                    timeout=self.get_application_timeout(),
                )
            except TimeoutError as e:
                LOG.warning("Application %r is not ready: %r", self.application, e)
                return Result(ResultType.FAILED, str(e))

        return Result(ResultType.COMPLETED)


class RemoveMachineUnitsStep(BaseStep):
    """Base class to remove unit of machine application."""

    units_to_remove: set[str]

    def __init__(
        self,
        client: Client,
        names: list[str] | str,
        jhelper: JujuHelper,
        config: str,
        application: str,
        model: str,
        banner: str = "",
        description: str = "",
    ):
        super().__init__(banner, description)
        self.client = client
        if isinstance(names, str):
            names = [names]
        self.names = names
        self.jhelper = jhelper
        self.config = config
        self.application = application
        self.model = model
        self.machine_id = ""
        self.unit = None
        self.units_to_remove = set()

    def get_unit_timeout(self) -> int:
        """Return unit timeout in seconds."""
        return 600  # 10 minutes

    def is_skip(self, context: StepContext) -> Result:
        """Determines if the step should be skipped or not.

        :return: ResultType.SKIPPED if the Step should be skipped,
                ResultType.COMPLETED or ResultType.FAILED otherwise
        """
        if len(self.names) == 0:
            return Result(ResultType.SKIPPED)
        nodes: list[dict] = self.client.cluster.list_nodes()

        filtered_nodes = list(filter(lambda node: node["name"] in self.names, nodes))
        if len(filtered_nodes) != len(self.names):
            filtered_node_names = [node["name"] for node in filtered_nodes]
            missing_nodes = set(self.names) - set(filtered_node_names)
            LOG.debug(
                "Nodes do not exist in cluster database: %s", ",".join(missing_nodes)
            )

        try:
            app = self.jhelper.get_application(self.application, self.model)
        except ApplicationNotFoundException:
            LOG.debug("Failed to get application", exc_info=True)
            return Result(
                ResultType.SKIPPED,
                f"Application {self.application} has not been deployed yet",
            )

        to_remove_node_ids = {str(node["machineid"]) for node in filtered_nodes}

        for name, unit in app.units.items():
            if unit.machine in to_remove_node_ids:
                LOG.debug("Unit %s is deployed on machine: %s", name, self.machine_id)
                self.units_to_remove.add(name)

        if len(self.units_to_remove) == 0:
            return Result(ResultType.SKIPPED)

        return Result(ResultType.COMPLETED)

    def run(self, context: StepContext) -> Result:
        """Remove unit from machine application on Juju model."""
        try:
            self.update_status(context, "Removing units")
            for unit in self.units_to_remove:
                LOG.debug(
                    "Removing unit %s from application %s", unit, self.application
                )
                self.jhelper.remove_unit(self.application, unit, self.model)
            self.update_status(context, "Waiting for units to be removed")
            self.jhelper.wait_units_gone(
                list(self.units_to_remove), self.model, self.get_unit_timeout()
            )
            self.jhelper.wait_application_ready(
                self.application,
                self.model,
                accepted_status=["active", "unknown"],
                timeout=self.get_unit_timeout(),
            )
        except (ApplicationNotFoundException, TimeoutError) as e:
            LOG.warning("Failed to remove application %s: %r", self.application, e)
            return Result(ResultType.FAILED, str(e))

        return Result(ResultType.COMPLETED)


class DestroyMachineApplicationStep(BaseStep):
    """Base class to destroy machine application using Terraform."""

    def __init__(
        self,
        client: Client,
        tfhelper: TerraformHelper,
        jhelper: JujuHelper,
        manifest: Manifest,
        config: str,
        applications: list[str],
        model: str,
        banner: str = "",
        description: str = "",
    ):
        super().__init__(banner, description)
        self.client = client
        self.tfhelper = tfhelper
        self.jhelper = jhelper
        self.manifest = manifest
        self.config = config
        self.applications = applications
        self.model = model
        self._has_tf_resources = False

    def get_application_timeout(self) -> int:
        """Application timeout in seconds."""
        return 600

    def _list_applications(self, model: str) -> list[str]:
        """List applications managed by this step."""
        apps = []
        _model = self.jhelper.get_model_status(model)

        for app in self.applications:
            if app in _model.apps:
                apps.append(app)
                LOG.debug("Found application %s", app)

        return apps

    def _wait_applications_gone(self, timeout: int) -> None:
        """Wait for applications to be removed."""
        self.jhelper.wait_application_gone(
            self.applications, self.model, timeout=timeout
        )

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

        try:
            _has_juju_resources = len(self._list_applications(self.model)) > 0
        except ModelNotFoundException:
            LOG.debug("Model not found", exc_info=True)
            _has_juju_resources = False

        if not self._has_tf_resources and not _has_juju_resources:
            return Result(ResultType.SKIPPED)

        return Result(ResultType.COMPLETED)

    @tenacity.retry(
        wait=tenacity.wait_fixed(60),
        stop=tenacity.stop_after_delay(300),
        retry=tenacity.retry_if_exception_type(TerraformStateLockedException),
        retry_error_callback=convert_retry_failure_as_result,
    )
    def run(self, context: StepContext) -> Result:
        """Destroy machine application using Terraform."""
        if self._has_tf_resources:
            try:
                self.tfhelper.update_tfvars_and_apply_tf(
                    self.client,
                    self.manifest,
                    tfvar_config=self.config,
                    override_tfvars={
                        "machine_model_uuid": self.jhelper.get_model_uuid(self.model),
                    },
                    tf_apply_extra_args=["-destroy"],
                    reporter=context.reporter,
                )
            except TerraformException as e:
                return Result(ResultType.FAILED, str(e))

        timeout_factor = 0.8

        try:
            self._wait_applications_gone(
                int(self.get_application_timeout() * timeout_factor)
            )
        except TimeoutError:
            LOG.warning("Failed to destroy applications, trying through provider sdk")
            apps = self._list_applications(self.model)
            try:
                self.jhelper.remove_application(
                    *apps, model=self.model, destroy_storage=True, force=True
                )
            except JujuException:
                LOG.debug("Failed to destroy applications", exc_info=True)
            try:
                self._wait_applications_gone(
                    int(self.get_application_timeout() * (1 - timeout_factor))
                )
            except TimeoutError:
                return Result(
                    ResultType.FAILED, "Timed out destroying applications, try manually"
                )

        return Result(ResultType.COMPLETED)


class PatchLoadBalancerServicesIPStep(BaseStep, abc.ABC):
    def __init__(
        self,
        client: Client,
        pool_name: str | None = None,
        # Ignore errors if service of type LoadBalancer is not found
        ignore_errors: bool = False,
    ):
        super().__init__(
            "Patch LoadBalancer services",
            "Patch LoadBalancer service IP annotation",
        )
        self.client = client
        self.pool_name = pool_name
        self.ignore_errors = ignore_errors
        self.lb_ip_annotation = K8SHelper.get_loadbalancer_ip_annotation()

    def _check_ippool_exists(self, kube_client: "l_client.Client") -> Result:
        """Check if the specified IP pool exists.

        :param kube_client: Kubernetes client instance
        :return: Result with SKIPPED if pool doesn't exist, COMPLETED if it exists,
                 or FAILED on error
        """
        if not self.pool_name:
            return Result(ResultType.COMPLETED)

        lbpool_resource = K8SHelper.get_lightkube_loadbalancer_resource()
        lbpool_model = K8SHelper.get_loadbalancer_namespace()
        try:
            pools = kube_client.list(lbpool_resource, namespace=lbpool_model)
            pool_names = [pool.metadata.name for pool in pools if pool.metadata]
            if self.pool_name not in pool_names:
                LOG.debug("IPAddresspool %s does not exist, skipping", self.pool_name)
                return Result(ResultType.SKIPPED)
        except l_exceptions.ApiError as e:
            LOG.debug("Error listing load balancer pools", exc_info=True)
            return Result(ResultType.FAILED, str(e))

        return Result(ResultType.COMPLETED)

    @abc.abstractmethod
    def services(self) -> list[str]:
        """List of services to patch."""
        pass

    @abc.abstractmethod
    def model(self) -> str:
        """Name of the model to use.

        This must resolve to a namespaces in the cluster.
        """
        pass

    def _get_service(
        self, service_name: str, find_lb: bool = True
    ) -> "core_v1.Service":
        """Look up a service by name, optionally looking for a LoadBalancer service."""
        return _get_lb_service(self.kube, service_name, find_lb=find_lb)

    def is_skip(self, context: StepContext) -> Result:
        """Determines if the step should be skipped or not.

        :return: ResultType.SKIPPED if the Step should be skipped,
                ResultType.COMPLETED or ResultType.FAILED otherwise
        """
        try:
            self.kubeconfig = read_config(self.client, K8SHelper.get_kubeconfig_key())
        except ConfigItemNotFoundException:
            LOG.debug("K8S kubeconfig not found", exc_info=True)
            return Result(ResultType.FAILED, "K8S kubeconfig not found")

        kubeconfig = l_kubeconfig.KubeConfig.from_dict(self.kubeconfig)
        try:
            self.kube = l_client.Client(kubeconfig, self.model(), trust_env=False)
        except l_exceptions.ConfigError as e:
            LOG.debug("Error creating k8s client", exc_info=True)
            return Result(ResultType.FAILED, str(e))

        # Skip if pool does not exist
        pool_check_result = self._check_ippool_exists(self.kube)
        if pool_check_result.result_type != ResultType.COMPLETED:
            return pool_check_result

        LOG.info(
            "PatchLoadBalancerServicesIP checking services: %s",
            self.services(),
        )

        for service_name in self.services():
            try:
                service = self._get_service(service_name, find_lb=True)
            except l_exceptions.ApiError as e:
                if self.ignore_errors and e.status.code == 404:
                    message = (
                        f"Service {service_name!r} of type LoadBalancer not found, "
                        "skipping as ignore_errors is set"
                    )
                    LOG.debug(message)
                    continue
                return Result(ResultType.FAILED, str(e))

            if (
                self.ignore_errors
                and service.spec
                and service.spec.type != "LoadBalancer"
            ):
                message = (
                    f"Service {service_name!r} is not of type LoadBalancer, skipping "
                    "as ignore_errors is set"
                )
                LOG.debug(message)
                continue

            if not service.metadata:
                return Result(
                    ResultType.FAILED, f"k8s service {service_name!r} has no metadata"
                )

            resolved_name = service.metadata.name or service_name
            service_annotations = service.metadata.annotations or {}
            has_ip_annotation = self.lb_ip_annotation in service_annotations
            ingress = (
                service.status.loadBalancer.ingress
                if service.status and service.status.loadBalancer
                else None
            )
            allocated_ip = ingress[0].ip if ingress else None
            LOG.info(
                "is_skip check for service %r: lb_ip_annotation=%r, allocated_ip=%r",
                resolved_name,
                service_annotations.get(self.lb_ip_annotation),
                allocated_ip,
            )

            if not has_ip_annotation:
                LOG.info(
                    "Service %r has no %r annotation — step will run",
                    resolved_name,
                    self.lb_ip_annotation,
                )
                return Result(ResultType.COMPLETED)

            # Annotation is present but service is still pending (no allocated IP).
            # The annotation holds a stale IP that MetalLB cannot assign, so the
            # step must run to clear it.
            if not allocated_ip:
                LOG.info(
                    "Service %r has stale annotation %r=%r but no allocated IP "
                    "— step will run to clear it",
                    resolved_name,
                    self.lb_ip_annotation,
                    service_annotations[self.lb_ip_annotation],
                )
                return Result(ResultType.COMPLETED)

        LOG.info("All services already have IP annotations — skipping step")
        return Result(ResultType.SKIPPED)

    def run(self, context: StepContext) -> Result:
        """Patch LoadBalancer services annotations with LB IP."""
        services = self.services()
        skipped = 0
        for service_name in services:
            try:
                service = self._get_service(service_name, find_lb=True)
            except l_exceptions.ApiError as e:
                if self.ignore_errors and e.status.code == 404:
                    LOG.debug(
                        "Service %r of type LoadBalancer not found, "
                        "skipping as ignore_errors is set",
                        service_name,
                    )
                    skipped += 1
                    continue
                return Result(ResultType.FAILED, str(e))
            if not service.metadata:
                return Result(
                    ResultType.FAILED, f"k8s service {service_name!r} has no metadata"
                )
            service_name = str(service.metadata.name)
            service_annotations = service.metadata.annotations
            if service_annotations is None:
                service_annotations = {}
            ingress = (
                service.status.loadBalancer.ingress
                if service.status and service.status.loadBalancer
                else None
            )
            allocated_ip = ingress[0].ip if ingress else None
            LOG.info(
                "run: service %r — lb_ip_annotation=%r, allocated_ip=%r",
                service_name,
                service_annotations.get(self.lb_ip_annotation),
                allocated_ip,
            )
            if self.lb_ip_annotation not in service_annotations:
                if not allocated_ip:
                    # No annotation and no IP yet — MetalLB hasn't allocated yet
                    # (e.g. annotation was just cleared on a previous step run).
                    # Skip this service; MetalLB will assign from the pool.
                    LOG.info(
                        "Service %r has no IP annotation and no allocated IP yet"
                        " — skipping (MetalLB will allocate from pool)",
                        service_name,
                    )
                    continue
                service_annotations[self.lb_ip_annotation] = allocated_ip
                service.metadata.annotations = service_annotations
                LOG.info(
                    "Pinning %r IP annotation to allocated IP %r",
                    service_name,
                    allocated_ip,
                )
                # Some services like consul have Nodeport for protocol TCP and UDP
                # defined with same port number and so kubernetes cannot patch the
                # file with a strategic merge. So we use apply here.
                # https://github.com/kubernetes/kubernetes/issues/105610
                service.metadata.managedFields = None
                self.kube.apply(service, field_manager="sunbeam")
            elif not allocated_ip:
                # Annotation is present but the service is still pending — the
                # stored IP is stale (e.g. reallocated to another service after a
                # pool recreation). Remove the annotation so MetalLB can assign a
                # fresh IP from the pool.
                stale_ip = service_annotations[self.lb_ip_annotation]
                # Log all field-manager names so ownership conflicts are visible.
                owners = [
                    e.manager
                    for e in (service.metadata.managedFields or [])
                    if e.manager
                ]
                LOG.info(
                    "Service %r has stale IP annotation %r (no allocated IP)"
                    " — removing annotation so MetalLB can re-allocate"
                    " (field managers: %r)",
                    service_name,
                    stale_ip,
                    owners,
                )
                # Use a JSON merge patch with null to remove the annotation.
                # SSA (apply) cannot delete a field owned by another manager;
                # merge patch bypasses field-manager ownership and always wins.
                self.kube.patch(
                    core_v1.Service,
                    service_name,
                    {"metadata": {"annotations": {self.lb_ip_annotation: None}}},
                    patch_type=l_patch_type.PatchType.MERGE,
                    namespace=self.model(),
                )
            else:
                LOG.info(
                    "Service %r already has IP annotation %r — no change needed",
                    service_name,
                    service_annotations[self.lb_ip_annotation],
                )

        return _ignored_services_result(services, skipped)


class PatchLoadBalancerServicesIPPoolStep(BaseStep, abc.ABC):
    def __init__(
        self,
        client: Client,
        pool_name: str,
        # Ignore errors if service of type LoadBalancer is not found
        ignore_errors: bool = False,
    ):
        super().__init__(
            "Patch LoadBalancer services",
            "Patch LoadBalancer service IP pool annotation",
        )
        self.client = client
        self.pool_name = pool_name
        self.ignore_errors = ignore_errors
        self.lb_pool_annotation = K8SHelper.get_loadbalancer_address_pool_annotation()
        self.lb_ip_annotation = K8SHelper.get_loadbalancer_ip_annotation()
        self.lb_allocated_pool_annotation = (
            K8SHelper.get_loadbalancer_allocated_pool_annotation()
        )

    def _check_ippool_exists(self, kube_client: "l_client.Client") -> Result:
        """Check if the specified IP pool exists.

        :param kube_client: Kubernetes client instance
        :return: Result with SKIPPED if pool doesn't exist, COMPLETED if it exists,
                 or FAILED on error
        """
        lbpool_resource = K8SHelper.get_lightkube_loadbalancer_resource()
        lbpool_model = K8SHelper.get_loadbalancer_namespace()
        try:
            pools = kube_client.list(lbpool_resource, namespace=lbpool_model)
            pool_names = [pool.metadata.name for pool in pools if pool.metadata]
            if self.pool_name not in pool_names:
                LOG.debug("IPAddresspool %s does not exist, skipping", self.pool_name)
                return Result(ResultType.SKIPPED)
        except l_exceptions.ApiError as e:
            LOG.debug("Error listing load balancer pools", exc_info=True)
            return Result(ResultType.FAILED, str(e))

        return Result(ResultType.COMPLETED)

    @abc.abstractmethod
    def services(self) -> list[str]:
        """List of services to patch."""
        pass

    @abc.abstractmethod
    def model(self) -> str:
        """Name of the model to use.

        This must resolve to a namespaces in the cluster.
        """
        pass

    def _get_service(
        self, service_name: str, find_lb: bool = True
    ) -> "core_v1.Service":
        """Look up a service by name, optionally looking for a LoadBalancer service."""
        return _get_lb_service(self.kube, service_name, find_lb=find_lb)

    def check_lb_pool_exists_in_annotations(
        self, service_annotations: dict, lb_pool: str
    ) -> bool:
        """Check if loadbalancer pool is already in annotations.

        Also check if ip address is allocated from same pool.
        """
        if (
            service_annotations.get(self.lb_pool_annotation) == lb_pool
            and service_annotations.get(self.lb_allocated_pool_annotation) == lb_pool
        ):
            return True

        return False

    @tenacity.retry(
        wait=tenacity.wait_fixed(10),
        stop=tenacity.stop_after_delay(300),
        retry=tenacity.retry_if_exception_type(ValueError),
        reraise=True,
    )
    def _wait_for_ip_allocated_from_pool_annotation_update(
        self, service_name: str, pool_name: str
    ):
        """Wait until metallb.io/ip-allocated-from-pool is updated.

        Wait until the ip-allocated-from-pool annotation is updated to pool_name
        for the service
        Raises ApiError from lightkube if not connected to k8s
        """
        service = self._get_service(service_name, find_lb=False)
        LOG.debug("Waiting for service %s annotations to get updated", service)

        if not service.metadata:
            raise ValueError(f"Service {service_name} has no metadata")

        service_annotations = service.metadata.annotations
        if service_annotations is None:
            service_annotations = {}

        if service_annotations.get(self.lb_allocated_pool_annotation) != pool_name:
            raise ValueError(
                f"Service {service_name} annotation {self.lb_allocated_pool_annotation}"
                f" is not updated to {pool_name}"
            )

    def is_skip(self, context: StepContext) -> Result:
        """Determines if the step should be skipped or not.

        :return: ResultType.SKIPPED if the Step should be skipped,
                ResultType.COMPLETED or ResultType.FAILED otherwise
        """
        try:
            self.kubeconfig = read_config(self.client, K8SHelper.get_kubeconfig_key())
        except ConfigItemNotFoundException:
            LOG.debug("K8S kubeconfig not found", exc_info=True)
            return Result(ResultType.FAILED, "K8S kubeconfig not found")

        kubeconfig = l_kubeconfig.KubeConfig.from_dict(self.kubeconfig)
        try:
            self.kube = l_client.Client(kubeconfig, self.model(), trust_env=False)
        except l_exceptions.ConfigError as e:
            LOG.debug("Error creating k8s client", exc_info=True)
            return Result(ResultType.FAILED, str(e))

        # Check if pool exists
        pool_check_result = self._check_ippool_exists(self.kube)
        if pool_check_result.result_type != ResultType.COMPLETED:
            return pool_check_result

        return Result(ResultType.COMPLETED)

    def run(self, context: StepContext) -> Result:  # noqa: C901
        """Patch LoadBalancer services annotations with LB IP pool."""
        services = self.services()
        skipped = 0
        for service_name in services:
            try:
                service = self._get_service(service_name, find_lb=True)
            except l_exceptions.ApiError as e:
                if self.ignore_errors and e.status.code == 404:
                    message = (
                        f"Service {service_name!r} of type LoadBalancer not found, "
                        "skipping as ignore_errors is set"
                    )
                    LOG.debug(message)
                    skipped += 1
                    continue
                return Result(ResultType.FAILED, str(e))

            if (
                self.ignore_errors
                and service.spec
                and service.spec.type != "LoadBalancer"
            ):
                message = (
                    f"Service {service_name!r} is not of type LoadBalancer, "
                    "skipping as ignore_errors is set"
                )
                LOG.debug(message)
                skipped += 1
                continue

            if not service.metadata:
                return Result(
                    ResultType.FAILED, f"k8s service {service_name!r} has no metadata"
                )
            service_name = str(service.metadata.name)
            service_annotations = service.metadata.annotations
            if service_annotations is None:
                service_annotations = {}

            allocated_pool = service_annotations.get(self.lb_allocated_pool_annotation)
            if allocated_pool == K8SHelper.get_pinned_pool_name(self.pool_name):
                # The service requested an IP configured for its endpoint,
                # moving it to the pool would drop that IP.
                LOG.debug(
                    "Service %r uses an IP pinned from pool %r, skipping",
                    service_name,
                    self.pool_name,
                )
                continue

            if not self.check_lb_pool_exists_in_annotations(
                service_annotations, self.pool_name
            ):
                if not service.status:
                    return Result(
                        ResultType.FAILED, f"k8s service {service_name!r} has no status"
                    )
                if not service.status.loadBalancer:
                    return Result(
                        ResultType.FAILED,
                        f"k8s service {service_name!r} has no loadBalancer status",
                    )
                if not service.status.loadBalancer.ingress:
                    return Result(
                        ResultType.FAILED,
                        f"k8s service {service_name!r} has no loadBalancer ingress",
                    )

                service_annotations[self.lb_pool_annotation] = self.pool_name
                if self.lb_ip_annotation in service_annotations:
                    LOG.debug(
                        "Removing %r for service %r",
                        self.lb_ip_annotation,
                        service_name,
                    )
                    service_annotations.pop(self.lb_ip_annotation)
                if self.lb_allocated_pool_annotation in service_annotations:
                    LOG.debug(
                        "Removing %r for service %r",
                        self.lb_allocated_pool_annotation,
                        service_name,
                    )
                    service_annotations.pop(self.lb_allocated_pool_annotation)
                LOG.debug(
                    "Updating %r to use annotation %r with value %r",
                    service_name,
                    self.lb_pool_annotation,
                    self.pool_name,
                )
                # Some services like consul have Nodeport for protocol TCP and UDP
                # defined with same port number and so kubernetes cannot patch the
                # file with a strategic merge. So we use apply here.
                # https://github.com/kubernetes/kubernetes/issues/105610
                service.metadata.managedFields = None
                self.kube.apply(service, field_manager="sunbeam")

                try:
                    self._wait_for_ip_allocated_from_pool_annotation_update(
                        service_name, self.pool_name
                    )
                except ValueError as e:
                    return Result(ResultType.FAILED, str(e))

        return _ignored_services_result(services, skipped)


class CreateLoadBalancerIPPoolsStep(BaseStep, abc.ABC):
    """Ensure the configured MetalLB IP pools exist."""

    def __init__(
        self,
        client: Client,
    ):
        super().__init__(
            "Create LoadBalancer pool",
            "Creating LoadBalancer pool",
        )
        self.client = client
        self.lbpool_resource = K8SHelper.get_lightkube_loadbalancer_resource()
        self.model = K8SHelper.get_loadbalancer_namespace()

    @abc.abstractmethod
    def ippools(self) -> dict[str, list[str]]:
        """IPAddress pools.

        Pools should be in format of
        {<pool name>: <List of ipaddresses>}
        """
        pass

    def handle_lb_pools(self, name: str, addresses: list[str]):
        """Manage Loadbalancer IP Address pool."""
        pool = None
        try:
            pool = self.kube.get(self.lbpool_resource, name=name, namespace=self.model)
        except l_exceptions.ApiError as e:
            if e.status.code != 404:
                raise e

        # Pool already exists in k8s, replace the pool if addresses vary
        if pool:
            if pool.spec["addresses"] != addresses:
                LOG.debug(
                    "Update IP Address pool %s addresses with %s", name, addresses
                )
                pool.spec["addresses"] = addresses
                self.kube.replace(pool)
        else:
            LOG.debug(
                "Create new IP Address Pool %s with addresses %s", name, addresses
            )
            new_ippool = self.lbpool_resource(
                metadata=meta_v1.ObjectMeta(name=name),
                spec={"addresses": addresses, "autoAssign": False},
            )
            self.kube.create(new_ippool)

    def run(self, context: StepContext) -> Result:
        """Create Loadbalancer IPPool."""
        try:
            self.kubeconfig = read_config(self.client, K8SHelper.get_kubeconfig_key())
        except ConfigItemNotFoundException:
            LOG.debug("K8S kubeconfig not found", exc_info=True)
            return Result(ResultType.FAILED, "K8S kubeconfig not found")

        kubeconfig = l_kubeconfig.KubeConfig.from_dict(self.kubeconfig)
        try:
            self.kube = l_client.Client(kubeconfig, self.model, trust_env=False)
        except l_exceptions.ConfigError as e:
            LOG.debug("Error creating k8s client", exc_info=True)
            return Result(ResultType.FAILED, str(e))

        # IPs pinned to ingress endpoints are served by a dedicated pool
        # (see EnsurePinnedEndpointIPPoolsStep), keep them out of this one.
        pinned_ips = list(get_pinned_endpoint_ips(self.client).values())
        for name, addresses in self.ippools().items():
            try:
                self.handle_lb_pools(
                    name, exclude_ips_from_ranges(addresses, pinned_ips)
                )
            except l_exceptions.ApiError as e:
                return Result(
                    ResultType.FAILED,
                    f"Error in processing LoadBalancer pool {name}: {str(e)}",
                )

        return Result(ResultType.COMPLETED)
