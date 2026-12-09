"""Admin policy utils."""
import contextlib
import copy
import dataclasses
import importlib
import typing
from typing import Any, Dict, Iterator, List, Optional, Set, Tuple, Union
from urllib import parse as urlparse

import colorama

from sky import admin_policy
from sky import clouds
from sky import dag as dag_lib
from sky import exceptions
from sky import global_user_state
from sky import sky_logging
from sky import skypilot_config
from sky import task as task_lib
from sky.adaptors import common as adaptors_common
from sky.provision.kubernetes import utils as kubernetes_utils
from sky.server import plugin_hooks
from sky.server import versions
from sky.server.requests import request_names
from sky.skylet import constants
from sky.utils import common_utils
from sky.utils import config_utils
from sky.utils import ux_utils
from sky.workspaces import constants as workspace_constants

logger = sky_logging.init_logger(__name__)

if typing.TYPE_CHECKING:
    from sky import models
    from sky import resources as resources_lib
    from sky.workspaces import core as workspaces_core
else:
    # Server-only, and heavy for the clients that import this module.
    workspaces_core = adaptors_common.LazyImport('sky.workspaces.core')

# Requests whose named volumes are not checked. Controller tasks carry no user
# volumes and run as the server user; controllers relaunch tasks whose volumes
# were checked at submit. Exec and validate mount nothing: the launch that
# follows a validate is checked itself.
_VOLUME_CHECK_EXEMPT_REQUESTS = frozenset({
    request_names.AdminPolicyRequestName.VALIDATE,
    request_names.AdminPolicyRequestName.JOBS_LAUNCH_CONTROLLER,
    request_names.AdminPolicyRequestName.JOBS_LAUNCH_CLUSTER,
    request_names.AdminPolicyRequestName.SERVE_LAUNCH_CONTROLLER,
    request_names.AdminPolicyRequestName.SERVE_LAUNCH_REPLICA,
    request_names.AdminPolicyRequestName.CLUSTER_EXEC,
})

# Requests a controller issues for resources it already placed; they keep
# their workspace. The names are trustworthy: server.py rejects the
# controller-only LaunchBody fields from untrusted callers, and the
# *_controller requests are in-process only.
_CONTROLLER_REQUEST_NAMES = frozenset({
    request_names.AdminPolicyRequestName.JOBS_LAUNCH_CONTROLLER,
    request_names.AdminPolicyRequestName.SERVE_LAUNCH_CONTROLLER,
    request_names.AdminPolicyRequestName.JOBS_LAUNCH_CLUSTER,
    request_names.AdminPolicyRequestName.SERVE_LAUNCH_REPLICA,
})


def _is_url(policy_string: str) -> bool:
    """Check if the policy string is a URL."""
    try:
        parsed = urlparse.urlparse(policy_string)
        return parsed.scheme in ('http', 'https')
    except Exception:  # pylint: disable=broad-except
        return False


def _get_policy_impl(
        policy_location: Optional[str]
) -> Optional[admin_policy.PolicyInterface]:
    """Gets admin-defined policy."""
    if policy_location is None:
        return None

    if _is_url(policy_location):
        # Use the built-in URL policy class when an URL is specified.
        return admin_policy.RestfulAdminPolicy(policy_location)

    # Handle module path format
    try:
        module_path, class_name = policy_location.rsplit('.', 1)
        module = importlib.import_module(module_path)
    except ImportError as e:
        with ux_utils.print_exception_no_traceback():
            raise ImportError(
                f'Failed to import policy module: {policy_location}. '
                'Please check if the module is installed in your Python '
                'environment.') from e

    try:
        policy_cls = getattr(module, class_name)
    except AttributeError as e:
        with ux_utils.print_exception_no_traceback():
            raise AttributeError(
                f'Could not find {class_name} class in module {module_path}. '
                'Please check with your policy admin for details.') from e

    # Currently we only allow users to define subclass of AdminPolicy
    # instead of inheriting from PolicyInterface or PolicyTemplate.
    if not issubclass(policy_cls, admin_policy.AdminPolicy):
        with ux_utils.print_exception_no_traceback():
            raise ValueError(
                f'Policy class {policy_cls!r} does not implement the '
                'AdminPolicy interface. Please check with your policy admin '
                'for details.')
    return policy_cls()


@contextlib.contextmanager
def apply_and_use_config_in_current_request(
    entrypoint: Union['dag_lib.Dag', 'task_lib.Task'],
    request_name: request_names.AdminPolicyRequestName,
    request_options: Optional[admin_policy.RequestOptions] = None,
    at_client_side: bool = False,
) -> Iterator['dag_lib.Dag']:
    """Applies an admin policy and override SkyPilot config for current request

    This is a helper function of `apply()` that applies an admin policy and
    overrides the SkyPilot config for the current request as a context manager.
    The original SkyPilot config will be restored when the context manager is
    exited.

    Refer to `apply()` for more details.
    """
    # Mirror the resolved-workspace injection done in `apply()` so the
    # comparison below only triggers a config replacement when the policy
    # actually mutated the config, not merely because `apply()` surfaced the
    # resolved active workspace.
    original_config = skypilot_config.resolved_config()
    dag, mutated_config = apply(entrypoint, request_name, request_options,
                                at_client_side)
    if mutated_config == original_config:
        yield dag
    elif at_client_side:
        with skypilot_config.replace_skypilot_config(mutated_config):
            yield dag
    else:
        with skypilot_config.replace_skypilot_config(mutated_config):
            with use_policy_workspace(mutated_config['active_workspace']):
                yield dag


@contextlib.contextmanager
def use_policy_workspace(workspace: str) -> Iterator[None]:
    """Runs the body in `workspace`, leaving the rest of the config as is.

    The config is installed before the context, so threads and subprocesses
    see it, and a nested local_active_workspace_ctx (a controller launch in
    'default') really switches. A no-op if the request is in `workspace`.
    """
    if workspace == skypilot_config.get_active_workspace():
        yield
        return
    config = skypilot_config.to_dict()
    config['active_workspace'] = workspace
    # Replaced in this request's scope (its context, or the process), so
    # threads and subprocesses started inside see it.
    with skypilot_config.replace_skypilot_config(config):
        # Overrides a workspace the per-user resolver set in this thread.
        with skypilot_config.local_active_workspace_ctx(workspace):
            yield


def _policy_workspace_id(ref: str) -> str:
    """Returns the id of the workspace a policy's `active_workspace` names.

    Raises:
        exceptions.UserRequestRejectedByPolicy: no such workspace, or more than
            one workspace has that name.
    """
    workspaces = skypilot_config.get_nested(('workspaces',), {})
    try:
        workspace = skypilot_config.resolve_workspace_ref(ref, workspaces)
    except ValueError as e:
        with ux_utils.print_exception_no_traceback():
            raise exceptions.UserRequestRejectedByPolicy(
                f'Workspace {ref} set by the admin policy: {e}') from None
    if (workspace != constants.SKYPILOT_DEFAULT_WORKSPACE and
            workspace not in workspaces):
        with ux_utils.print_exception_no_traceback():
            raise exceptions.UserRequestRejectedByPolicy(
                f'Workspace {ref} set by the admin policy does not exist. '
                'Use `sky check` to see if it is defined on the API server and '
                'try again.')
    return workspace


def _route_workspace(
    mutated_config: config_utils.Config,
    request_name: request_names.AdminPolicyRequestName,
    request_options: Optional[admin_policy.RequestOptions],
    user: 'models.User',
    existing_resource: Optional[Tuple[str, str]],
) -> None:
    """Sets the workspace a server-side request runs in after the policy.

    A user request follows the policy's `active_workspace`. A controller
    request and a request on an existing resource (a cluster, or
    `existing_resource`) keep their workspace unless the policy names the
    resource's. The result is always written back to
    `mutated_config['active_workspace']`.

    Raises:
        exceptions.UserRequestRejectedByPolicy: the policy's workspace does not
            resolve to one workspace, or the request would move to a workspace
            the user cannot access.
    """
    # Controllers call /validate before every relaunch. It never rejects a
    # route; the request it precedes is checked itself.
    precheck = request_name == request_names.AdminPolicyRequestName.VALIDATE
    request_ws = skypilot_config.get_active_workspace()
    policy_ref = mutated_config.get('active_workspace')
    policy_ws: Optional[str] = request_ws
    error = None
    if policy_ref:
        try:
            policy_ws = _policy_workspace_id(policy_ref)
        except exceptions.UserRequestRejectedByPolicy as e:
            # Raised below only if the request would move: a deleted or
            # renamed target must not block what keeps its workspace.
            policy_ws, error = None, e
    workspace = request_ws
    if policy_ws != request_ws:
        cluster_name = (request_options.cluster_name
                        if request_options is not None else None)
        if existing_resource is None and cluster_name:
            cluster_ws = global_user_state.get_cluster_workspace(cluster_name)
            if cluster_ws is not None:
                existing_resource = (f'existing cluster {cluster_name!r}',
                                     cluster_ws)
        source = 'admin policy'
        reason = None
        if request_name in _CONTROLLER_REQUEST_NAMES:
            reason = 'it is issued by a controller'
        elif existing_resource is not None:
            # Don't move a request off a resource's workspace, or onto it unless
            # the policy routes there: a mismatch keeps the usual error.
            resource, resource_ws = existing_resource
            if resource_ws != policy_ws:
                label = workspaces_core.workspace_label_for_caller(resource_ws)
                reason = f'{resource} is in workspace {label!r}'
        elif request_name == request_names.AdminPolicyRequestName.SERVE_UPDATE:
            reason = 'the workspace of the service is unknown'
        if reason is not None:
            # The user never enters policy_ws here and may not be able to read
            # it, so don't leak its name.
            target = (
                'an unknown or ambiguous workspace'
                if policy_ws is None else 'workspace '
                f'{workspaces_core.workspace_label_for_caller(policy_ws)!r}')
            logger.warning(
                f'The admin policy set {target} for request {request_name}, '
                'but it stays in workspace '
                f'{skypilot_config.workspace_label(request_ws)}: {reason}.')
        elif policy_ws is None:
            if not precheck:
                assert error is not None
                with ux_utils.print_exception_no_traceback():
                    raise error
        else:
            workspace = policy_ws
            if not precheck:
                # A policy may route a request, but cannot grant access.
                # Optimize creates nothing, so read access is enough, as for
                # the endpoint itself.
                action = (workspace_constants.WORKSPACE_ACTION_READ
                          if request_name
                          == request_names.AdminPolicyRequestName.OPTIMIZE else
                          workspace_constants.WORKSPACE_ACTION_WRITE)
                try:
                    workspaces_core.check_workspace_permission(user,
                                                               workspace,
                                                               action=action)
                except exceptions.PermissionDeniedError:
                    label = workspaces_core.workspace_label_for_caller(
                        workspace)
                    with ux_utils.print_exception_no_traceback():
                        raise exceptions.UserRequestRejectedByPolicy(
                            f'Cannot run this request in workspace {label!r} '
                            f'(source: {source}): user {user.name!r} has no '
                            f'{action} access to it.') from None
                logger.info('Using workspace '
                            f'{skypilot_config.workspace_label(workspace)} '
                            f'(source: {source}).')
    mutated_config['active_workspace'] = workspace


def _cache_volume(docker_config: Any) -> Optional[str]:
    if isinstance(docker_config, dict):
        return docker_config.get('cache_volume')
    return None


def _user_set_cache_volumes(
        task: 'task_lib.Task',
        submitted_names: Optional[Dict[str, str]] = None) -> Set[str]:
    """Docker cache volumes the requester set, in a task override or their
    own client config, rather than the server's config.

    Resolved per context the way provisioning resolves `enable_docker`, since a
    context's value wins over the top-level one.

    Args:
        task: The task, with its display names resolved.
        submitted_names: What `_resolve_context_display_names` returned for
            the task. A region in it was submitted as a display name, which
            is resolved again in the workspace the admin policy routes the
            request to: every context with that display name is covered.
    """
    submitted_names = submitted_names or {}
    display_names = kubernetes_utils.get_context_display_names()
    configured: Set[Optional[str]] = {None}
    configured.update(
        skypilot_config.get_nested(('kubernetes', 'context_configs'), {}))
    names: Set[str] = set()
    for resources in task.resources:
        # isinstance: SSH node pools read the Kubernetes config too.
        if (resources.cloud is not None and
                not isinstance(resources.cloud, clouds.Kubernetes)):
            continue
        overrides = resources.cluster_config_overrides
        # A resource pinned to a context provisions only there.
        if resources.region is not None:
            contexts: Set[Optional[str]] = {resources.region}
            submitted = submitted_names.get(resources.region)
            if submitted is not None:
                contexts.update(
                    context for context, name in display_names.items()
                    if name == submitted)
        else:
            contexts = configured | set(
                overrides.get('kubernetes', {}).get('context_configs', {}))
        for context in contexts:
            name = _cache_volume(
                skypilot_config.get_effective_region_config(
                    cloud='kubernetes',
                    keys=('enable_docker',),
                    region=context,
                    override_configs=overrides))
            server_name = _cache_volume(
                skypilot_config.get_server_region_config(
                    cloud='kubernetes', keys=('enable_docker',),
                    region=context))
            if name is not None and name != server_name:
                names.add(name)
    return names


def _names_kubernetes_context(resources: 'resources_lib.Resources') -> bool:
    """Whether the region of `resources` names a Kubernetes context."""
    # SSH node pools are Kubernetes contexts without display names.
    return (resources.region is not None and
            isinstance(resources.cloud, clouds.Kubernetes) and
            not isinstance(resources.cloud, clouds.SSH))


def _resolve_context(name: str) -> str:
    """Resolves a context name or a display name in the active workspace."""
    try:
        return clouds.Kubernetes.resolve_context(name)
    except ValueError as e:
        with ux_utils.print_exception_no_traceback():
            raise e


def _resolve_context_display_names(
        entrypoint: Union['dag_lib.Dag',
                          'task_lib.Task']) -> List[Dict[str, str]]:
    """Replaces Kubernetes context display names in the resources, in place.

    A region may name a context by its display name
    (`kubernetes.context_configs.<context>.display_name`). It is resolved
    here, before anything reads the resources, so that the volume and queue
    checks, the admin policy and everything after them see the context name
    on every request, whatever the user typed.

    The display names are those of the contexts allowed in the workspace of
    the request. The admin policy may route the request to another workspace,
    where a display name can stand for another context: see
    `_resolve_context_display_names_after_policy`.

    Returns:
        For each task, in order, the regions that were not submitted as a
        context name: {region now in the resources: submitted name}. The
        region is the context the name resolved to, or the name itself if it
        is not the display name of a context allowed in this workspace.

    Raises:
        ValueError: if a region is the display name of several contexts.
    """
    tasks = ([entrypoint]
             if isinstance(entrypoint, task_lib.Task) else entrypoint.tasks)
    all_contexts: Optional[List[str]] = None
    submitted_names: List[Dict[str, str]] = []
    for task in tasks:
        resolved = []
        changed = False
        names: Dict[str, str] = {}
        context_names: Set[str] = set()
        for resources in task.resources:
            region = resources.region
            if _names_kubernetes_context(resources):
                assert region is not None
                if all_contexts is None:
                    all_contexts = kubernetes_utils.get_all_kube_context_names()
                if region in all_contexts:
                    # A context name is never a display name.
                    context_names.add(region)
                else:
                    context = _resolve_context(region)
                    names[context] = region
                    if context != region:
                        resources = resources.copy(region=context)
                        changed = True
            resolved.append(resources)
        if changed:
            task.set_resources(type(task.resources)(resolved))
        # A context the task also names itself is what the user asked for: it
        # is not resolved again after the policy.
        submitted_names.append({
            region: name
            for region, name in names.items()
            if region not in context_names
        })
    return submitted_names


def _resolve_context_display_names_after_policy(
        dag: 'dag_lib.Dag', submitted_names: List[Dict[str, str]]) -> None:
    """Resolves display names in the workspace the request runs in, in place.

    Called in that workspace, after the admin policy. The policy saw the
    display names resolved in the workspace the request came from, which is
    final unless the policy routed the request to another workspace or set a
    display name itself:

    - A region that was submitted as a display name and that the policy left
      as it was is resolved again from the submitted name. In this workspace
      the name can stand for another context, and the context it stood for
      may not be allowed. If no context allowed here has that display name,
      the region is kept, for validation to accept or reject.
    - Any other region that is a display name is resolved: one the policy
      set, or one that only resolves in this workspace.

    A region the policy changed is the policy's choice, and is not resolved
    from the submitted name. Context names are left unchanged, so this changes
    nothing on a request that stays in its workspace.

    The policy does not see the context a display name stands for in the
    workspace it routes to. A policy that both routes requests and restricts
    contexts by name should set the region itself, or leave the restriction
    to the `allowed_contexts` of the workspace.

    Args:
        dag: The dag the policy returned.
        submitted_names: What `_resolve_context_display_names` returned for
            the dag given to the policy.

    Raises:
        ValueError: if a region is the display name of several contexts.
    """
    for task, names in zip(dag.tasks, submitted_names):
        resolved = []
        changed = False
        for resources in task.resources:
            region = resources.region
            if _names_kubernetes_context(resources):
                assert region is not None
                name = names.get(region, region)
                context = _resolve_context(name)
                # `context == name`: a context name, or a name that is not a
                # display name here.
                if context not in (name, region):
                    resources = resources.copy(region=context)
                    changed = True
            resolved.append(resources)
        if changed:
            task.set_resources(type(task.resources)(resolved))


def _check_user_named_volumes(
        entrypoint: Union['dag_lib.Dag', 'task_lib.Task'],
        submitted_names: Optional[List[Dict[str, str]]] = None) -> None:
    """Refuses a request naming a volume the user cannot write to.

    Runs before the policy: volumes an admin adds, through a policy or the
    server config, are the admin's choice and are not checked.

    Args:
        entrypoint: The dag or task of the request.
        submitted_names: What `_resolve_context_display_names` returned for
            `entrypoint`, if it was called.

    Raises:
        PermissionDeniedError: If the user cannot write to the workspace of a
            volume they named.
    """
    tasks = ([entrypoint]
             if isinstance(entrypoint, task_lib.Task) else entrypoint.tasks)
    names: Set[str] = set()
    for i, task in enumerate(tasks):
        # Already-resolved mounts skip name resolution entirely, so their
        # names are not looked up either.
        if task.volume_mounts is None:
            names.update(task.named_volumes())
        names.update(
            _user_set_cache_volumes(
                task, submitted_names[i] if submitted_names else None))
    if not names:
        return
    user = common_utils.get_current_user()
    for name in sorted(names):
        workspaces_core.check_volume_write_permission(user, name)


def _requested_queues(
    entrypoint: Union['dag_lib.Dag', 'task_lib.Task']
) -> List[Tuple[Optional[str], str, Optional[str]]]:
    """(task name, cloud, queue) for each task's resources and cloud."""
    tasks = ([entrypoint]
             if isinstance(entrypoint, task_lib.Task) else entrypoint.tasks)
    queues = []
    for task in tasks:
        for resources in task.resources:
            job_config = resources.cluster_config_overrides or {}
            for cloud in ('kubernetes', 'slurm'):
                queue = ((job_config.get(cloud) or {}).get('quota') or
                         {}).get('queue')
                queues.append((task.name, cloud, queue))
    return queues


def _check_requested_queues(
        queues: List[Tuple[Optional[str], str, Optional[str]]]) -> None:
    """Checks that each queue is allowed in the active workspace."""
    for task_name, cloud, queue in queues:
        try:
            skypilot_config.check_active_workspace_queue(cloud, queue)
        except ValueError as e:
            with ux_utils.print_exception_no_traceback():
                raise exceptions.QueueNotAllowedError(
                    f'Task {task_name or ""!r}: {e}') from None


def apply(
    entrypoint: Union['dag_lib.Dag', 'task_lib.Task'],
    request_name: request_names.AdminPolicyRequestName,
    request_options: Optional[admin_policy.RequestOptions] = None,
    at_client_side: bool = False,
    existing_resource: Optional[Tuple[str, str]] = None,
) -> Tuple['dag_lib.Dag', config_utils.Config]:
    """Applies an admin policy (if registered) to a DAG or a task.

    It mutates a Dag by applying any registered admin policy and also
    potentially updates (controlled by `use_mutated_config_in_current_request`)
    the global SkyPilot config if there is any changes made by the policy.

    Args:
        dag: The dag to be mutated by the policy.
        use_mutated_config_in_current_request: Whether to use the mutated
            config in the current request.
        request_options: Additional options user passed for the current request.
        existing_resource: (description, workspace) of an existing resource
            the request acts on, e.g. ("parent job 3", "team-a"). At server
            side, the request keeps that workspace.

    Returns:
        - The new copy of dag after applying the policy
        - The new copy of skypilot config after applying the policy. At server
          side, its `active_workspace` is the workspace the request runs in.
    """
    # Only new submissions are checked; relaunches and recoveries were
    # checked when submitted.
    check = (not at_client_side and
             request_name not in _VOLUME_CHECK_EXEMPT_REQUESTS)
    queues = []
    submitted_names: List[Dict[str, str]] = []
    if not at_client_side:
        # A client has no kubeconfig of the server to resolve against.
        submitted_names = _resolve_context_display_names(entrypoint)
    if check:
        _check_user_named_volumes(entrypoint, submitted_names)
        # Read before the policy, which may change the tasks in place: queues
        # an admin sets are not checked.
        queues = _requested_queues(entrypoint)
    dag, config = _apply(entrypoint, request_name, request_options,
                         at_client_side, existing_resource)
    if not at_client_side:
        # Queues and hooks see the workspace the request runs in.
        routed_ws = config.get('active_workspace')
        with (skypilot_config.local_active_workspace_ctx(routed_ws)
              if routed_ws else contextlib.nullcontext()):
            # The policy may have routed the request to another workspace, or
            # set a display name. Resolved here, so that every caller has the
            # final contexts before it validates volumes and places the task.
            # The config is the one the policy returned, which the request or
            # its controller runs with from here on.
            with skypilot_config.replace_skypilot_config_in_process(config):
                _resolve_context_display_names_after_policy(
                    dag, submitted_names)
            _check_requested_queues(queues)
            plugin_hooks.fire_admin_policy_applied(dag, config, request_name,
                                                   request_options)
    return dag, config


def _apply(
    entrypoint: Union['dag_lib.Dag', 'task_lib.Task'],
    request_name: request_names.AdminPolicyRequestName,
    request_options: Optional[admin_policy.RequestOptions],
    at_client_side: bool,
    existing_resource: Optional[Tuple[str, str]],
) -> Tuple['dag_lib.Dag', config_utils.Config]:
    """Applies the registered admin policy, if any. See `apply()`."""
    if isinstance(entrypoint, task_lib.Task):
        dag = dag_lib.Dag()
        dag.add(entrypoint)
    else:
        dag = entrypoint

    policy_location = skypilot_config.get_nested(('admin_policy',), None)
    policy = _get_policy_impl(policy_location)
    if policy is None:
        return dag, skypilot_config.resolved_config()

    user = None
    client_api_version = None
    client_version = None
    if at_client_side:
        logger.info(f'Applying client admin policy: {policy}')
    else:
        # When being called by the server, the middleware has set the
        # current user and this information is available at this point.
        user = common_utils.get_current_user()
        # Retrieve client version info from context vars (set by middleware)
        client_api_version = versions.get_remote_api_version()
        client_version = versions.get_remote_version()
        logger.info(f'Applying server admin policy: {policy}')
    config = copy.deepcopy(skypilot_config.resolved_config())
    mutated_dag = dag_lib.Dag()
    mutated_dag.name = dag.name
    # Preserve DAG execution properties if set
    if dag.is_job_group():
        assert dag.execution is not None
        mutated_dag.set_execution(dag.execution)
        # Preserve the rest of the JobGroup header: these live on the Dag,
        # not on the tasks the policy mutates, so a fresh Dag would
        # silently drop them (e.g., an explicit `inter_connection: false`
        # would revert to unset, which behaves as enabled).
        mutated_dag.inter_connection = dag.inter_connection
        mutated_dag.primary_tasks = dag.primary_tasks
        mutated_dag.termination_delay = dag.termination_delay

    mutated_config = None
    for task in dag.tasks:
        user_request = admin_policy.UserRequest(
            task,
            config,
            request_name,
            request_options,
            at_client_side,
            user,
            client_api_version=client_api_version,
            client_version=client_version,
        )
        try:
            mutated_user_request = policy.apply(user_request)
        # Avoid duplicate exception wrapping.
        except exceptions.UserRequestRejectedByPolicy as e:
            with ux_utils.print_exception_no_traceback():
                raise e
        except Exception as e:  # pylint: disable=broad-except
            with ux_utils.print_exception_no_traceback():
                raise exceptions.UserRequestRejectedByPolicy(
                    f'{colorama.Fore.RED}User request rejected by policy '
                    f'{policy!r}{colorama.Fore.RESET}: '
                    f'{common_utils.format_exception(e, use_bracket=True)}'
                ) from None
        if mutated_config is None:
            mutated_config = mutated_user_request.skypilot_config
        else:
            if mutated_config != mutated_user_request.skypilot_config:
                # In the case of a pipeline of tasks, the mutated config
                # generated should remain the same for all tasks for now for
                # simplicity.
                # TODO(zhwu): We should support per-task mutated config or
                # allowing overriding required global config in task YAML.
                with ux_utils.print_exception_no_traceback():
                    raise exceptions.UserRequestRejectedByPolicy(
                        'All tasks must have the same SkyPilot config after '
                        'applying the policy. Please check with your policy '
                        'admin for details.')
        mutated_dag.add(mutated_user_request.task)
    assert mutated_config is not None, dag
    if not at_client_side:
        assert user is not None
        _route_workspace(mutated_config, request_name, request_options, user,
                         existing_resource)

    # Update the new_dag's graph with the old dag's graph
    for u, v in dag.graph.edges:
        u_idx = dag.tasks.index(u)
        v_idx = dag.tasks.index(v)
        mutated_dag.graph.add_edge(mutated_dag.tasks[u_idx],
                                   mutated_dag.tasks[v_idx])

    # MutatedUserRequest carries the whole SkyPilot config, so its repr would
    # print api_server.service_account_token and any docker-login password in
    # full. Log a copy whose config is redacted; dataclasses.replace keeps the
    # repr shape, so this keeps working if the request grows a field.
    logger.debug(
        'Mutated user request: %s',
        dataclasses.replace(mutated_user_request,
                            skypilot_config=config_utils.Config(
                                config_utils.redact_sensitive_values(
                                    mutated_user_request.skypilot_config))))
    mutated_dag.policy_applied = True
    return mutated_dag, mutated_config
