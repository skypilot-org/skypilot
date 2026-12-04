"""Kubernetes-specific configuration for the provisioner."""
import copy
import logging
import math
import os
from typing import (Any, Callable, Dict, List, NamedTuple, Optional, Set, Tuple,
                    Union)

from sky.adaptors import kubernetes
from sky.provision import common
from sky.provision import constants as provision_constants
from sky.provision.kubernetes import reads
from sky.provision.kubernetes import utils as kubernetes_utils
from sky.utils import common as common_lib
from sky.utils import yaml_utils

logger = logging.getLogger(__name__)

# Timeout for deleting a Kubernetes resource (in seconds).
DELETION_TIMEOUT = 90


def bootstrap_instances(
        region: str, cluster_name: str,
        config: common.ProvisionConfig) -> common.ProvisionConfig:
    del region  # unused
    namespace = kubernetes_utils.get_namespace_from_config(
        config.provider_config)
    context = kubernetes_utils.get_context_from_config(config.provider_config)

    _configure_services(namespace, context, config.provider_config)

    requested_service_account = config.node_config['spec']['serviceAccountName']
    if config.provider_config.get('remote_identity_none', False):
        # Keyed on the identity, not the account name: NONE keeps SkyPilot's
        # account name, and binding roles to it would hand them back.
        logger.info(f'remote_identity is NONE: ensuring service account '
                    f'{requested_service_account!r} exists, binding no roles.')
        _configure_autoscaler_service_account(namespace, context,
                                              config.provider_config)
        if config.provider_config.get('fuse_device_required', False):
            # Creates only the namespace the FUSE daemonset lives in: its
            # role and binding are rendered for controllers, never for NONE.
            _configure_skypilot_system_namespace(config.provider_config)
            _configure_fuse_mounting(config.provider_config)
        return config
    # Both of SkyPilot's own accounts are reconciled here. Which roles exist
    # to bind is decided in the template: a controller cluster renders the
    # provisioner-only ones, a workload cluster does not, and the configurers
    # below no-op on a field the template left out.
    if (requested_service_account
            in kubernetes_utils.MANAGED_SERVICE_ACCOUNT_NAMES):
        # If the user has requested a different service account (via pod_config
        # in ~/.sky/config.yaml), we assume they have already set up the
        # necessary roles and role bindings.
        # If not, set up the roles and bindings for skypilot-service-account
        # here.
        _configure_autoscaler_service_account(namespace, context,
                                              config.provider_config)
        # Set when the workload Role could not be created: the legacy
        # bindings are then all the pods have, so none is removed.
        rbac_fallback = False
        try:
            _configure_autoscaler_role(namespace,
                                       context,
                                       config.provider_config,
                                       resource_field='autoscaler_role')
            _configure_autoscaler_role_binding(
                namespace,
                context,
                config.provider_config,
                resource_field='autoscaler_role_binding')
        except kubernetes.api_exception() as e:
            if not _workload_role_forbidden_with_legacy_binding(
                    e, namespace, context, config.provider_config):
                raise
            rbac_fallback = True
        _configure_autoscaler_cluster_role(namespace, context,
                                           config.provider_config)
        _configure_autoscaler_cluster_role_binding(namespace, context,
                                                   config.provider_config)
        # SkyPilot system namespace is required for FUSE mounting. Here we just
        # create the namespace and set up the necessary permissions.
        #
        # We need to setup the namespace outside the
        # if config.provider_config.get('fuse_device_required') block below
        # because if we put in the if block, the following happens:
        # 1. User launches job controller on Kubernetes with SERVICE_ACCOUNT. No
        #    namespace is created at this point since the controller does not
        #    require FUSE.
        # 2. User submits a job requiring FUSE.
        # 3. The namespace is created here, but since the job controller is
        #    using DEFAULT_SERVICE_ACCOUNT_NAME, it does not have the necessary
        #    permissions to create a role for itself to create the FUSE manager.
        # 4. The job fails to launch.
        _configure_skypilot_system_namespace(config.provider_config)
        if config.provider_config.get('port_mode', 'loadbalancer') == 'ingress':
            logger.info('Port mode is set to ingress, setting up ingress role '
                        'and role binding.')
            try:
                _configure_autoscaler_role(
                    namespace,
                    context,
                    config.provider_config,
                    resource_field='autoscaler_ingress_role')
                _configure_autoscaler_role_binding(
                    namespace,
                    context,
                    config.provider_config,
                    resource_field='autoscaler_ingress_role_binding')
            except kubernetes.api_exception() as e:
                # If namespace is not found, we will ignore the error
                if e.status == 404:
                    logger.info(
                        'Namespace not found - is your nginx ingress installed?'
                        ' Skipping ingress role and role binding setup.')
                else:
                    raise e
        # Last: a relaunch restoring an older provider block re-creates
        # legacy bindings above. A controller (re)launched as the workload
        # account is itself a legacy controller and still needs them.
        if not rbac_fallback and not (
                requested_service_account
                == kubernetes_utils.DEFAULT_SERVICE_ACCOUNT_NAME and
                common_lib.is_controller_name(cluster_name)):
            remove_legacy_workload_bindings(namespace, context)

    elif requested_service_account != 'default':
        logger.info(f'Using service account {requested_service_account!r}, '
                    'skipping role and role binding setup.')
    if config.provider_config.get('fuse_device_required', False):
        _configure_fuse_mounting(config.provider_config)
    return config


def _workload_role_forbidden_with_legacy_binding(
        e: Any, namespace: str, context: Optional[str],
        provider_config: Dict[str, Any]) -> bool:
    """Whether a 403 on the workload Role may fall back to the legacy binding.

    A provisioner that cannot create Roles used to launch by reusing the
    legacy Role and binding an administrator pre-created; keep that working.
    """
    role_name = provider_config.get('autoscaler_role', {}).get('metadata',
                                                               {}).get('name')
    if e.status != 403 or role_name != kubernetes_utils.WORKLOAD_ROLE_NAME:
        return False
    # Only SkyPilot's own binding for this namespace's account; one changed
    # since may not grant pods what autodown needs.
    legacy = _LegacyBinding(namespace, _LEGACY_ROLE_BINDING, 'Role',
                            _LEGACY_ROLE)
    if _read_legacy_binding(context, namespace, legacy) is None:
        return False
    _warn_once(
        context, f'Role {namespace}/{kubernetes_utils.WORKLOAD_ROLE_NAME}',
        f'Cannot create Role {kubernetes_utils.WORKLOAD_ROLE_NAME} or '
        f'RoleBinding {kubernetes_utils.WORKLOAD_ROLE_BINDING_NAME} in '
        f'namespace {namespace} ({e.status} {e.reason}). Pods keep the '
        f'permissions of the legacy RoleBinding {_LEGACY_ROLE_BINDING} until '
        'an administrator creates both. See https://docs.skypilot.co/en/latest/'
        'cloud-setup/cloud-permissions/kubernetes.html'
        '#k8s-workload-sa-permissions')
    return True


class InvalidNamespaceError(ValueError):

    def __init__(self, field_name: str, namespace: str):
        super().__init__(
            f'Namespace of {field_name} config does not match provided '
            f'namespace "{namespace}". Either set it to {namespace} or remove '
            'the field')


def using_existing_msg(resource_type: str, name: str) -> str:
    return f'using existing {resource_type} "{name}"'


def updating_existing_msg(resource_type: str, name: str) -> str:
    return f'updating existing {resource_type} "{name}"'


def _format_rules(rules: Optional[List[Any]]) -> List[str]:
    """Render policy rules compactly, for logs.

    Tolerant by design: this only ever runs inside a warning that exists to
    say what is being overwritten, so an unfamiliar rule shape must degrade to
    something readable rather than raise and lose the whole message.
    """

    def _field(rule: Any, *names: str) -> Any:
        for name in names:
            value = (rule.get(name) if isinstance(rule, dict) else getattr(
                rule, name, None))
            if value:
                return value
        return None

    out = []
    for rule in rules or []:
        if not isinstance(rule, str):
            groups = _field(rule, 'api_groups', 'apiGroups') or ['']
            resources = _field(rule, 'resources') or []
            verbs = _field(rule, 'verbs') or []
            if resources or verbs:
                out.append(f'{list(groups)}/{list(resources)}: {list(verbs)}')
                continue
        out.append(str(rule))
    return out


def overwriting_rules_msg(resource_type: str, name: str, existing: Any,
                          new: Any) -> str:
    """Warning shown when SkyPilot rewrites the rules of an existing role.

    SkyPilot cannot tell a narrowing an administrator applied on purpose
    from a role left behind by an older version, so it says what it is
    doing and points at the supported way to keep a narrowed set.
    """
    return (f'overwriting the rules of {resource_type} "{name}" with '
            f'SkyPilot\'s own.\n'
            f'  currently on the cluster: {_format_rules(existing)}\n'
            f'  replacing with:           {_format_rules(new)}\n'
            'If these rules were narrowed deliberately, that change is undone '
            'on every launch. To run with a permission set SkyPilot does not '
            'manage, create your own service account and point '
            'kubernetes.remote_identity at it instead.')


def not_found_msg(resource_type: str, name: str) -> str:
    return f'{resource_type} "{name}" not found, attempting to create it'


def not_checking_msg(resource_type: str, name: str) -> str:
    return f'not checking if {resource_type} "{name}" exists'


def created_msg(resource_type: str, name: str) -> str:
    return f'successfully created {resource_type} "{name}"'


def not_provided_msg(resource_type: str) -> str:
    return f'no {resource_type} config provided, must already exist'


def fillout_resources_kubernetes(config: Dict[str, Any]) -> Dict[str, Any]:
    """Fills CPU and GPU resources in the ray cluster config.

    For each node type and each of CPU/GPU, looks at container's resources
    and limits, takes min of the two.
    """
    if 'available_node_types' not in config:
        return config
    node_types = copy.deepcopy(config['available_node_types'])
    head_node_type = config['head_node_type']
    for node_type in node_types:

        node_config = node_types[node_type]['node_config']
        # The next line is for compatibility with configs which define pod specs
        # cf.create_node().
        pod = node_config.get('pod', node_config)
        container_data = pod['spec']['containers'][0]

        autodetected_resources = get_autodetected_resources(container_data)
        if node_types == head_node_type:
            # we only autodetect worker type node memory resource
            autodetected_resources.pop('memory')
        if 'resources' not in config['available_node_types'][node_type]:
            config['available_node_types'][node_type]['resources'] = {}
        autodetected_resources.update(
            config['available_node_types'][node_type]['resources'])
        config['available_node_types'][node_type][
            'resources'] = autodetected_resources
        logger.debug(f'Updating the resources of node type {node_type} '
                     f'to include {autodetected_resources}.')
    return config


def get_autodetected_resources(
        container_data: Dict[str, Any]) -> Dict[str, Any]:
    container_resources = container_data.get('resources', None)
    if container_resources is None:
        return {'CPU': 0, 'GPU': 0}

    node_type_resources = {
        resource_name.upper(): get_resource(container_resources, resource_name)
        for resource_name in ['cpu', 'gpu']
    }

    memory_limits = get_resource(container_resources, 'memory')
    node_type_resources['memory'] = memory_limits

    return node_type_resources


def get_resource(container_resources: Dict[str, Any],
                 resource_name: str) -> int:
    request = _get_resource(container_resources,
                            resource_name,
                            field_name='requests')
    limit = _get_resource(container_resources,
                          resource_name,
                          field_name='limits')
    # Use request if limit is not set, else use limit.
    # float('inf') means there's no limit set
    res_count = request if limit == float('inf') else limit
    # Convert to int since Ray autoscaler expects int.
    # We also round up the resource count to the nearest integer to provide the
    # user at least the amount of resource they requested.
    rounded_count = math.ceil(res_count)
    if resource_name == 'cpu':
        # For CPU, we set minimum count to 1 because if CPU count is set to 0,
        # (e.g. when the user sets --cpu 0.5), ray will not be able to schedule
        # any tasks.
        return max(1, rounded_count)
    else:
        # For GPU and memory, return the rounded count.
        return rounded_count


def _get_resource(container_resources: Dict[str, Any], resource_name: str,
                  field_name: str) -> Union[int, float]:
    """Returns the resource quantity.

    The amount of resource is rounded up to nearest integer.
    Returns float("inf") if the resource is not present.

    Args:
        container_resources: Container's resource field.
        resource_name: One of 'cpu', 'gpu' or 'memory'.
        field_name: One of 'requests' or 'limits'.

    Returns:
        Union[int, float]: Detected resource quantity.
    """
    if field_name not in container_resources:
        # No limit/resource field.
        return float('inf')
    resources = container_resources[field_name]
    # Look for keys containing the resource_name. For example,
    # the key 'nvidia.com/gpu' contains the key 'gpu'.
    matching_keys = [key for key in resources if resource_name in key.lower()]
    if not matching_keys:
        return float('inf')
    if len(matching_keys) > 1:
        # Should have only one match -- mostly relevant for gpu.
        raise ValueError(f'Multiple {resource_name} types not supported.')
    # E.g. 'nvidia.com/gpu' or 'cpu'.
    resource_key = matching_keys.pop()
    resource_quantity = resources[resource_key]
    if resource_name == 'memory':
        return kubernetes_utils.parse_memory_resource(resource_quantity)
    else:
        return kubernetes_utils.parse_cpu_or_gpu_resource(resource_quantity)


def _create_or_patch_resource(
    log_prefix: str,
    resource_field: str,
    name: str,
    create_fn: Callable[[], Any],
    list_fn: Callable[[], Any],
    patch_fn: Optional[Callable[[], None]],
    needs_update_fn: Optional[Callable[[Any], bool]],
    new_rules: Optional[List[Any]] = None,
) -> None:
    """Creates a K8s resource with upsert semantics and 409 race handling.

    If the resource doesn't exist, tries to create it. On 409 (concurrent
    creation), re-reads and falls through to compare/patch. If the resource
    exists (found initially or after 409), compares and patches if needed.
    """
    items = list_fn().items
    existing = items[0] if items else None

    if existing is None:
        logger.info(f'{log_prefix}: '
                    f'{not_found_msg(resource_field, name)}')
        try:
            create_fn()
        except kubernetes.api_exception() as e:
            if e.status != 409:
                raise
            # Concurrently created by another process; re-read
            # and fall through to compare/patch below.
            existing = list_fn().items[0]
        else:
            logger.info(f'{log_prefix}: '
                        f'{created_msg(resource_field, name)}')
            return

    # Resource exists (found initially or re-read after 409).
    # Compare and patch if needed.
    if needs_update_fn is None or not needs_update_fn(existing):
        logger.info(f'{log_prefix}: '
                    f'{using_existing_msg(resource_field, name)}')
        return
    if new_rules is not None:
        # Rewriting an existing role's rules is the one update that can
        # silently undo an operator's change, so it is a warning rather
        # than a debug-level breadcrumb.
        msg = overwriting_rules_msg(resource_field, name,
                                    getattr(existing, 'rules', None), new_rules)
        logger.warning(f'{log_prefix}: {msg}')
    else:
        logger.info(f'{log_prefix}: '
                    f'{updating_existing_msg(resource_field, name)}')
    assert patch_fn is not None, ('patch_fn must be provided when '
                                  'needs_update_fn is provided')
    patch_fn()


def _configure_autoscaler_service_account(
        namespace: str, context: Optional[str],
        provider_config: Dict[str, Any]) -> None:
    log_prefix = '_configure_autoscaler_service_account'
    resource_field = 'autoscaler_service_account'
    if resource_field not in provider_config:
        logger.info(f'{log_prefix}: '
                    f'{not_provided_msg(resource_field)}')
        return

    account = provider_config[resource_field]
    if 'namespace' not in account['metadata']:
        account['metadata']['namespace'] = namespace
    elif account['metadata']['namespace'] != namespace:
        raise InvalidNamespaceError(resource_field, namespace)

    name = account['metadata']['name']
    field_selector = f'metadata.name={name}'

    _create_or_patch_resource(
        log_prefix=log_prefix,
        resource_field=resource_field,
        name=name,
        create_fn=lambda: kubernetes.core_api(
            context).create_namespaced_service_account(namespace, account),
        list_fn=lambda: reads.core_api(context, consistency=reads.FRESH).
        list_namespaced_service_account(namespace,
                                        field_selector=field_selector),
        # Nothing to compare/patch for service accounts.
        patch_fn=None,
        needs_update_fn=None,
    )


def _configure_autoscaler_role(namespace: str, context: Optional[str],
                               provider_config: Dict[str, Any],
                               resource_field: str) -> None:
    """ Reads the role from the provider config, creates if it does not exist.

    Args:
        namespace: The namespace to create the role in.
        provider_config: The provider config.
        role_field: The field in the provider config that contains the role.
    """
    log_prefix = '_configure_autoscaler_role'
    if resource_field not in provider_config:
        logger.info(f'{log_prefix}: '
                    f'{not_provided_msg(resource_field)}')
        return

    resource = provider_config[resource_field]
    if 'namespace' not in resource['metadata']:
        resource['metadata']['namespace'] = namespace
    else:
        namespace = resource['metadata']['namespace']

    name = resource['metadata']['name']
    field_selector = f'metadata.name={name}'
    new_role = kubernetes_utils.dict_to_k8s_object(resource, 'V1Role')

    _create_or_patch_resource(
        log_prefix=log_prefix,
        resource_field=resource_field,
        name=name,
        create_fn=lambda: kubernetes.auth_api(context).create_namespaced_role(
            namespace, resource),
        list_fn=lambda: reads.auth_api(context, consistency=reads.FRESH).
        list_namespaced_role(namespace, field_selector=field_selector),
        patch_fn=lambda: kubernetes.auth_api(context).patch_namespaced_role(
            name, namespace, resource),
        needs_update_fn=lambda existing: new_role.rules != existing.rules,
        new_rules=new_role.rules,
    )


def _configure_autoscaler_role_binding(
        namespace: str,
        context: Optional[str],
        provider_config: Dict[str, Any],
        resource_field: str,
        override_name: Optional[str] = None,
        override_subject_namespace: Optional[str] = None) -> None:
    """ Reads the role binding from the config, creates if it does not exist.

    Args:
        namespace: The namespace to create the role binding in.
        provider_config: The provider config.
        binding_field: The field in the provider config that contains the role
    """
    log_prefix = '_configure_autoscaler_role_binding'
    if resource_field not in provider_config:
        logger.info(f'{log_prefix}: '
                    f'{not_provided_msg(resource_field)}')
        return

    resource = provider_config[resource_field]
    if 'namespace' not in resource['metadata']:
        resource['metadata']['namespace'] = namespace
        rb_namespace = namespace
    else:
        rb_namespace = resource['metadata']['namespace']

    # If override_subject_namespace is provided, we will use that
    # namespace for the subject. Otherwise, we will raise an error.
    subject_namespace = override_subject_namespace or namespace
    for subject in resource['subjects']:
        if 'namespace' not in subject:
            subject['namespace'] = subject_namespace
        elif subject['namespace'] != subject_namespace:
            subject_name = subject['name']
            raise InvalidNamespaceError(
                resource_field + f' subject {subject_name}', namespace)

    # Override name if provided
    resource['metadata']['name'] = override_name or resource['metadata']['name']
    name = resource['metadata']['name']
    field_selector = f'metadata.name={name}'
    new_rb = kubernetes_utils.dict_to_k8s_object(resource, 'V1RoleBinding')

    _create_or_patch_resource(
        log_prefix=log_prefix,
        resource_field=resource_field,
        name=name,
        create_fn=lambda: kubernetes.auth_api(
            context).create_namespaced_role_binding(rb_namespace, resource),
        list_fn=lambda: reads.auth_api(
            context, consistency=reads.FRESH).list_namespaced_role_binding(
                rb_namespace, field_selector=field_selector),
        patch_fn=lambda: kubernetes.auth_api(context).
        patch_namespaced_role_binding(name, rb_namespace, resource),
        needs_update_fn=lambda existing:
        (new_rb.role_ref != existing.role_ref or new_rb.subjects != existing.
         subjects),
    )


def _configure_autoscaler_cluster_role(namespace, context,
                                       provider_config: Dict[str, Any]) -> None:
    log_prefix = '_configure_autoscaler_cluster_role'
    resource_field = 'autoscaler_cluster_role'
    if resource_field not in provider_config:
        logger.info(f'{log_prefix}: '
                    f'{not_provided_msg(resource_field)}')
        return

    resource = provider_config[resource_field]
    if 'namespace' not in resource['metadata']:
        resource['metadata']['namespace'] = namespace
    elif resource['metadata']['namespace'] != namespace:
        raise InvalidNamespaceError(resource_field, namespace)

    name = resource['metadata']['name']
    field_selector = f'metadata.name={name}'
    new_cr = kubernetes_utils.dict_to_k8s_object(resource, 'V1ClusterRole')

    _create_or_patch_resource(
        log_prefix=log_prefix,
        resource_field=resource_field,
        name=name,
        create_fn=lambda: kubernetes.auth_api(context).create_cluster_role(
            resource),
        list_fn=lambda: reads.auth_api(context, consistency=reads.FRESH).
        list_cluster_role(field_selector=field_selector),
        patch_fn=lambda: kubernetes.auth_api(context).patch_cluster_role(
            name, resource),
        needs_update_fn=lambda existing: new_cr.rules != existing.rules,
        new_rules=new_cr.rules,
    )


def _configure_autoscaler_cluster_role_binding(
        namespace, context, provider_config: Dict[str, Any]) -> None:
    log_prefix = '_configure_autoscaler_cluster_role_binding'
    resource_field = 'autoscaler_cluster_role_binding'
    if resource_field not in provider_config:
        logger.info(f'{log_prefix}: '
                    f'{not_provided_msg(resource_field)}')
        return

    resource = provider_config[resource_field]
    if 'namespace' not in resource['metadata']:
        resource['metadata']['namespace'] = namespace
    elif resource['metadata']['namespace'] != namespace:
        raise InvalidNamespaceError(resource_field, namespace)
    for subject in resource['subjects']:
        if 'namespace' not in subject:
            subject['namespace'] = namespace
        elif subject['namespace'] != namespace:
            subject_name = subject['name']
            raise InvalidNamespaceError(
                resource_field + f' subject {subject_name}', namespace)

    name = resource['metadata']['name']
    field_selector = f'metadata.name={name}'
    new_binding = kubernetes_utils.dict_to_k8s_object(resource,
                                                      'V1ClusterRoleBinding')

    _create_or_patch_resource(
        log_prefix=log_prefix,
        resource_field=resource_field,
        name=name,
        create_fn=lambda: kubernetes.auth_api(
            context).create_cluster_role_binding(resource),
        list_fn=lambda: reads.auth_api(context, consistency=reads.FRESH).
        list_cluster_role_binding(field_selector=field_selector),
        patch_fn=lambda: kubernetes.auth_api(
            context).patch_cluster_role_binding(name, resource),
        needs_update_fn=lambda existing:
        (new_binding.role_ref != existing.role_ref or new_binding.subjects !=
         existing.subjects),
    )


# Bindings older releases gave skypilot-service-account. Only the bindings are
# removed: the roles are inert without them, and operator-created accounts
# still bind skypilot-system-service-account-role.
_LEGACY_ROLE_BINDING = (
    f'{kubernetes_utils.DEFAULT_SERVICE_ACCOUNT_NAME}-role-binding')
_LEGACY_ROLE = 'skypilot-service-account-role'
_LEGACY_SYSTEM_NAMESPACE = 'skypilot-system'
_LEGACY_SYSTEM_ROLE_BINDING_PREFIX = (
    'skypilot-system-service-account-role-binding-')
_LEGACY_SYSTEM_ROLE = 'skypilot-system-service-account-role'
_LEGACY_CLUSTER_ROLE_BINDING = 'skypilot-service-account-cluster-role-binding'
_LEGACY_CLUSTER_ROLE = 'skypilot-service-account-cluster-role'
_LEGACY_INGRESS_NAMESPACE = 'ingress-nginx'
_LEGACY_INGRESS_ROLE_BINDING = 'skypilot-service-account-ingress-role-binding'
_LEGACY_INGRESS_ROLE = 'skypilot-service-account-ingress-role'


def find_legacy_controllers(namespace: str,
                            context: Optional[str]) -> List[str]:
    """Controller pods and Deployments running as the workload account.

    Controllers started before v0.14.3, or whose remote_identity named
    skypilot-service-account before v1.0.0, run as that account and get their
    permissions from the legacy bindings, which must stay until such a
    controller is recreated. Reads FRESH: a cached list can miss a
    just-created controller pod.

    Returns:
        '<kind>/<name>' for each one found.

    Raises:
        ApiException: if the pods or Deployments cannot be listed.
    """
    account = kubernetes_utils.DEFAULT_SERVICE_ACCOUNT_NAME
    label = provision_constants.TAG_SKYPILOT_CLUSTER_NAME
    pods = reads.core_api(context, consistency=reads.FRESH).list_namespaced_pod(
        namespace,
        label_selector=label,
        field_selector=f'spec.serviceAccountName={account}').items
    deployments = reads.apps_api(
        context, consistency=reads.FRESH).list_namespaced_deployment(
            namespace, label_selector=label).items
    found = []
    for kind, obj, spec in (
        [('pod', p, p.spec) for p in pods] +
        [('deployment', d, d.spec.template.spec) for d in deployments]):
        # The label is name_on_cloud. On Kubernetes its 42-character limit
        # leaves a controller's display name, and so its prefix, untruncated.
        # A look-alike user cluster from before such names were refused
        # (e.g. `sky_jobs_controller_x`) also counts: it only defers the
        # cleanup until it is torn down.
        cluster = (obj.metadata.labels or {}).get(label, '')
        if (spec.service_account_name == account and
                common_lib.is_controller_name(cluster)):
            found.append(f'{kind}/{obj.metadata.name}')
    return found


class _LegacyBinding(NamedTuple):
    """A binding an older release gave the workload account."""
    namespace: Optional[str]  # None for a ClusterRoleBinding.
    name: str
    role_kind: str
    role_name: str
    # Many provisioners cannot read these; the docs carry the commands.
    quiet_forbidden_read: bool = False

    def describe(self, context: Optional[str]) -> Tuple[str, str]:
        """The binding for a log line, and the command that deletes it."""
        if self.namespace is None:
            desc = f'ClusterRoleBinding {self.name}'
            cmd = f'kubectl delete clusterrolebinding {self.name}'
        else:
            desc = f'RoleBinding {self.namespace}/{self.name}'
            cmd = (f'kubectl delete rolebinding {self.name} '
                   f'-n {self.namespace}')
        if context is not None:
            cmd += f' --context {context}'
        return desc, cmd


# (context, binding) pairs already warned about: the condition usually
# persists, and repeating it on every launch is noise.
_warned_legacy_bindings: Set[Tuple[Optional[str], str]] = set()


def _warn_once(context: Optional[str], desc: str, msg: str) -> None:
    key = (context, desc)
    if key in _warned_legacy_bindings:
        logger.debug(msg)
        return
    _warned_legacy_bindings.add(key)
    logger.warning(msg)


def remove_legacy_workload_bindings(namespace: str,
                                    context: Optional[str]) -> None:
    """Deletes the bindings that gave the workload account broad access.

    Best-effort and never raises: a binding is deleted only if it still has
    the roleRef and the single subject SkyPilot gave it, and nothing is
    deleted while a controller in the namespace still runs as the workload
    account, or while the provisioner may be that account itself. Anything
    left behind is reported with the command to remove it. Once none are
    left, this costs one read per binding.
    """
    legacy = [
        _LegacyBinding(namespace, _LEGACY_ROLE_BINDING, 'Role', _LEGACY_ROLE),
        _LegacyBinding(_LEGACY_SYSTEM_NAMESPACE,
                       f'{_LEGACY_SYSTEM_ROLE_BINDING_PREFIX}{namespace}',
                       'Role',
                       _LEGACY_SYSTEM_ROLE,
                       quiet_forbidden_read=True),
        _LegacyBinding(None,
                       _LEGACY_CLUSTER_ROLE_BINDING,
                       'ClusterRole',
                       _LEGACY_CLUSTER_ROLE,
                       quiet_forbidden_read=True),
        _LegacyBinding(_LEGACY_INGRESS_NAMESPACE,
                       _LEGACY_INGRESS_ROLE_BINDING,
                       'Role',
                       _LEGACY_INGRESS_ROLE,
                       quiet_forbidden_read=True),
    ]
    found = []
    for spec in legacy:
        binding = _read_legacy_binding(context, namespace, spec)
        if binding is None:
            continue
        # Running workload pods autodown through the legacy binding until
        # the new binding and its Role exist; a controller launch creates
        # neither.
        if (spec.name == _LEGACY_ROLE_BINDING and
                not _workload_rbac_exists(namespace, context)):
            continue
        found.append((spec, binding))
    if not found:
        return

    try:
        controllers = find_legacy_controllers(namespace, context)
    except Exception as e:  # pylint: disable=broad-except
        logger.warning(f'Not removing the legacy bindings of service account '
                       f'{namespace}/'
                       f'{kubernetes_utils.DEFAULT_SERVICE_ACCOUNT_NAME}: '
                       f'could not check for controllers still using them: '
                       f'{e}')
        return
    if controllers:
        logger.warning(
            f'Not removing the legacy bindings of service account '
            f'{namespace}/{kubernetes_utils.DEFAULT_SERVICE_ACCOUNT_NAME}: '
            f'{", ".join(controllers)} still runs as it. Pods in this '
            'namespace keep broad permissions until that controller is '
            'recreated: tear it down (sky down <controller>) when idle.')
        return

    if not _provisioner_is_not_the_workload_account(
            context, namespace, [spec for spec, _ in found]):
        return
    for spec, binding in found:
        _delete_legacy_binding(context, spec, binding)


def _workload_rbac_exists(namespace: str, context: Optional[str]) -> bool:
    """Whether the workload RoleBinding and the Role it names both exist."""
    api = reads.auth_api(context, consistency=reads.FRESH)
    try:
        api.read_namespaced_role_binding(
            kubernetes_utils.WORKLOAD_ROLE_BINDING_NAME, namespace)
        api.read_namespaced_role(kubernetes_utils.WORKLOAD_ROLE_NAME, namespace)
    except Exception as e:  # pylint: disable=broad-except
        logger.debug(f'Keeping {namespace}/{_LEGACY_ROLE_BINDING}: workload '
                     f'Role or RoleBinding not readable: {e}')
        return False
    return True


def _provisioner_is_not_the_workload_account(
        context: Optional[str], namespace: str,
        specs: List[_LegacyBinding]) -> bool:
    """Whether the legacy bindings may go, warning once if not.

    A provisioner authenticating as skypilot-service-account (e.g. via
    generate_kubeconfig.sh) relies on them; deleting them revokes its own
    access mid-launch. Unless SelfSubjectReview says otherwise, all are kept.
    """
    descs, cmds = zip(*(spec.describe(context) for spec in specs))
    desc = ', '.join(descs)
    cmd = '; '.join(cmds)
    workload = (f'system:serviceaccount:{namespace}:'
                f'{kubernetes_utils.DEFAULT_SERVICE_ACCOUNT_NAME}')
    problem = None
    try:
        api = kubernetes.authentication_api(context)
        if getattr(api, 'create_self_subject_review', None) is None:
            problem = ('SelfSubjectReview API unavailable in the kubernetes '
                       'Python client')
        else:
            review = api.create_self_subject_review(
                body=kubernetes.kubernetes.client.V1SelfSubjectReview(),
                _request_timeout=kubernetes.API_TIMEOUT)
            user_info = getattr(getattr(review, 'status', None), 'user_info',
                                None)
            username = getattr(user_info, 'username', None)
            if username is None:
                problem = 'SelfSubjectReview returned no user'
            elif username == workload:
                _warn_once(
                    context, desc,
                    f'Not removing legacy {desc}: the provisioner itself '
                    f'runs as {workload}. Pods share the provisioner\'s '
                    'identity, so their permissions cannot be narrowed.')
                return False
    except kubernetes.api_exception() as e:
        if e.status == 404:
            problem = ('SelfSubjectReview API unavailable (Kubernetes older '
                       'than 1.28)')
        else:
            problem = f'SelfSubjectReview failed ({e.status} {e.reason})'
    except Exception as e:  # pylint: disable=broad-except
        problem = f'SelfSubjectReview failed ({e})'
    if problem is not None:
        _warn_once(
            context, desc, f'Not removing legacy {desc}: cannot check who the '
            f'provisioner is: {problem}. If pods should not hold them and the '
            f'provisioner is not {workload}, remove them with: {cmd}')
        return False
    return True


def _read_legacy_binding(context: Optional[str], subject_namespace: str,
                         spec: _LegacyBinding) -> Optional[Any]:
    """The binding if it is still exactly as SkyPilot made it, else None."""
    desc, cmd = spec.describe(context)
    read_api = reads.auth_api(context, consistency=reads.FRESH)
    try:
        if spec.namespace is None:
            binding = read_api.read_cluster_role_binding(spec.name)
        else:
            binding = read_api.read_namespaced_role_binding(
                spec.name, spec.namespace)
    except kubernetes.api_exception() as e:
        if e.status == 404:
            return None
        if e.status == 403 and spec.quiet_forbidden_read:
            logger.debug(f'Cannot read legacy {desc}: {e.reason}')
            return None
        _warn_once(
            context, desc, f'Cannot read legacy {desc} to remove it '
            f'({e.status} {e.reason}). If it exists, remove it with: {cmd}')
        return None
    except Exception as e:  # pylint: disable=broad-except
        _warn_once(
            context, desc, f'Cannot read legacy {desc} to remove it ({e}). '
            f'If it exists, remove it with: {cmd}')
        return None

    role_ref = binding.role_ref
    subjects = binding.subjects or []
    ours = (len(subjects) == 1 and subjects[0].kind == 'ServiceAccount' and
            subjects[0].name == kubernetes_utils.DEFAULT_SERVICE_ACCOUNT_NAME
            and role_ref.kind == spec.role_kind and
            role_ref.name == spec.role_name)
    if ours and subjects[0].namespace != subject_namespace:
        # A fixed-name binding last bootstrapped from another namespace; that
        # namespace's next launch removes it.
        logger.debug(f'Not removing legacy {desc}: it binds namespace '
                     f'{subjects[0].namespace!r}.')
        return None
    if not ours:
        _warn_once(
            context, desc, f'Not removing legacy {desc}: its roleRef or '
            'subjects were changed after SkyPilot created it. If pods should '
            f'not hold it, remove it with: {cmd}')
        return None
    return binding


def _delete_legacy_binding(context: Optional[str], spec: _LegacyBinding,
                           binding: Any) -> None:
    """Deletes a binding read earlier, only if it is unchanged since."""
    desc, cmd = spec.describe(context)
    k8s_client = kubernetes.kubernetes.client
    body = k8s_client.V1DeleteOptions(preconditions=k8s_client.V1Preconditions(
        uid=binding.metadata.uid,
        resource_version=binding.metadata.resource_version))
    try:
        if spec.namespace is None:
            kubernetes.auth_api(context).delete_cluster_role_binding(
                spec.name, body=body, _request_timeout=kubernetes.API_TIMEOUT)
        else:
            kubernetes.auth_api(context).delete_namespaced_role_binding(
                spec.name,
                spec.namespace,
                body=body,
                _request_timeout=kubernetes.API_TIMEOUT)
    except kubernetes.api_exception() as e:
        if e.status == 404:
            return
        if e.status == 409:
            _warn_once(
                context, desc, f'Not removing legacy {desc}: it changed while '
                f'being removed. If pods should not hold it, remove it with: '
                f'{cmd}')
            return
        _warn_once(
            context, desc, f'Could not remove legacy {desc}, which grants '
            f'pods broad permissions ({e.status} {e.reason}). Remove it with: '
            f'{cmd}')
        return
    except Exception as e:  # pylint: disable=broad-except
        _warn_once(
            context, desc, f'Could not remove legacy {desc}, which grants '
            f'pods broad permissions ({e}). Remove it with: {cmd}')
        return
    logger.info(f'Removed legacy {desc}.')


def _configure_skypilot_system_namespace(
        provider_config: Dict[str, Any]) -> None:
    """Creates the namespace for skypilot-system mounting if it does not exist.

    Also patches the SkyPilot service account to have the necessary permissions
    to manage resources in the namespace.
    """
    svc_account_namespace = provider_config['namespace']
    skypilot_system_namespace = provider_config['skypilot_system_namespace']
    context = kubernetes_utils.get_context_from_config(provider_config)
    kubernetes_utils.create_namespace(skypilot_system_namespace, context)

    # Only a controller cluster is granted a role here -- it bootstraps the
    # FUSE device manager for the clusters it launches. A workload cluster
    # still wants the namespace to exist (_configure_fuse_mounting creates the
    # daemonset in it), so the namespace creation above is unconditional and
    # only the role and its binding are skipped.
    if 'autoscaler_skypilot_system_role_binding' not in provider_config:
        logger.info(
            '_configure_skypilot_system_namespace: '
            f'{not_provided_msg("autoscaler_skypilot_system_role_binding")}')
        return

    # Note - this must be run only after the service account has been
    # created in the cluster (in bootstrap_instances).
    # Create the role in the skypilot-system namespace if it does not exist.
    _configure_autoscaler_role(skypilot_system_namespace,
                               context,
                               provider_config,
                               resource_field='autoscaler_skypilot_system_role')
    # We must create a unique role binding per-namespace that SkyPilot is
    # running in, so we override the name with a unique name identifying
    # the namespace. This is required for multi-tenant setups where
    # different SkyPilot instances may be running in different namespaces.
    override_name = provider_config['autoscaler_skypilot_system_role_binding'][
        'metadata']['name'] + '-' + svc_account_namespace

    # Create the role binding in the skypilot-system namespace, and have
    # the subject namespace be the namespace that the SkyPilot service
    # account is created in.
    _configure_autoscaler_role_binding(
        skypilot_system_namespace,
        context,
        provider_config,
        resource_field='autoscaler_skypilot_system_role_binding',
        override_name=override_name,
        override_subject_namespace=svc_account_namespace)


def _configure_fuse_mounting(provider_config: Dict[str, Any]) -> None:
    """Creates the privileged daemonset required for FUSE mounting.

    FUSE mounting in Kubernetes without privileged containers requires us to
    run a privileged daemonset which accepts fusermount requests via unix
    domain socket and perform the mount/unmount operations on the host /dev/fuse
    device.

    We create this daemonset in the skypilot_system_namespace, which is
    configurable in the provider config. This allows the daemonset to be
    shared across multiple tenants. The default namespace is
    'skypilot-system' (populated in clouds.Kubernetes).

    For legacy smarter-device-manager daemonset, we keep it as is since it may
    still be used by other tenants.
    """

    logger.info(
        '_configure_fuse_mounting: Setting up fusermount-server daemonset.')

    fuse_proxy_namespace = provider_config['skypilot_system_namespace']
    context = kubernetes_utils.get_context_from_config(provider_config)

    # Read the YAMLs from the manifests directory
    root_dir = os.path.dirname(os.path.dirname(__file__))

    # Load and create the DaemonSet
    # TODO(aylei): support customize and upgrade the fusermount-server image
    logger.info('_configure_fuse_mounting: Creating daemonset.')
    daemonset_path = os.path.join(
        root_dir, 'kubernetes/manifests/fusermount-server-daemonset.yaml')
    with open(daemonset_path, 'r', encoding='utf-8') as file:
        daemonset = yaml_utils.safe_load(file)
    kubernetes_utils.merge_custom_metadata(daemonset['metadata'])
    try:
        kubernetes.apps_api(context).create_namespaced_daemon_set(
            fuse_proxy_namespace, daemonset)
    except kubernetes.api_exception() as e:
        if e.status == 409:
            logger.info('_configure_fuse_mounting: DaemonSet already exists '
                        f'in namespace {fuse_proxy_namespace!r}')
            existing_ds = reads.apps_api(
                context, consistency=reads.FRESH).read_namespaced_daemon_set(
                    daemonset['metadata']['name'], fuse_proxy_namespace)
            ds_image = daemonset['spec']['template']['spec']['containers'][0][
                'image']
            if existing_ds.spec.template.spec.containers[0].image != ds_image:
                logger.info(
                    '_configure_fuse_mounting: Updating DaemonSet image.')
                kubernetes.apps_api(context).patch_namespaced_daemon_set(
                    daemonset['metadata']['name'], fuse_proxy_namespace,
                    daemonset)
        elif e.status == 403 or e.status == 401:
            logger.error('SkyPilot does not have permission to create '
                         'fusermount-server DaemonSet in namespace '
                         f'{fuse_proxy_namespace!r}, Error: {e.reason}. '
                         'Please check the permissions of the SkyPilot service '
                         'account or contact your cluster admin to create the '
                         'DaemonSet manually. '
                         'Reference: https://docs.skypilot.co/reference/kubernetes/kubernetes-setup.html#kubernetes-setup-fuse')  # pylint: disable=line-too-long
            raise
        else:
            raise
    else:
        logger.info('_configure_fuse_mounting: DaemonSet created '
                    f'in namespace {fuse_proxy_namespace!r}')

    logger.info('fusermount-server daemonset setup complete '
                f'in namespace {fuse_proxy_namespace!r}')


def _configure_services(namespace: str, context: Optional[str],
                        provider_config: Dict[str, Any]) -> None:
    service_field = 'services'
    if service_field not in provider_config:
        logger.info(f'_configure_services: {not_provided_msg(service_field)}')
        return

    services = provider_config[service_field]
    for service in services:
        if 'namespace' not in service['metadata']:
            service['metadata']['namespace'] = namespace
        elif service['metadata']['namespace'] != namespace:
            raise InvalidNamespaceError(service_field, namespace)

        name = service['metadata']['name']
        field_selector = f'metadata.name={name}'
        services = (reads.core_api(
            context, consistency=reads.FRESH).list_namespaced_service(
                namespace, field_selector=field_selector).items)
        if services:
            assert len(services) == 1
            existing_service = services[0]
            # Convert to k8s object to compare
            new_svc = kubernetes_utils.dict_to_k8s_object(service, 'V1Service')
            if new_svc.spec.ports == existing_service.spec.ports:
                logger.info('_configure_services: '
                            f'{using_existing_msg("service", name)}')
                return
            else:
                logger.info('_configure_services: '
                            f'{updating_existing_msg("service", name)}')
                kubernetes.core_api(context).patch_namespaced_service(
                    name, namespace, service)
        else:
            logger.info(
                f'_configure_services: {not_found_msg("service", name)}')
            kubernetes.core_api(context).create_namespaced_service(
                namespace, service)
            logger.info(f'_configure_services: {created_msg("service", name)}')


class KubernetesError(Exception):

    def __init__(self,
                 *args,
                 insufficent_resources: Optional[List[str]] = None):
        self.insufficent_resources = insufficent_resources
        super().__init__(*args)
