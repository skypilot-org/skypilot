"""Payloads for the Sky API requests.

All the payloads that will be used between the client and server communication
must be defined here to make sure it get covered by our API compatbility tests.

Compatibility note:
- Adding a new body for new API is compatible as long as the SDK method using
  the new API is properly decorated with `versions.minimal_api_version`.
- Adding a new field with default value to an existing body is compatible at
  API level, but the business logic must handle the case where the field is
  not proccessed by an old version of remote client/server. This can usually
  be done by checking `versions.get_remote_api_version()`.
- Other changes are not compatible at API level, so must be handled specially.
  A common pattern is to keep both the old and new version of the body and
  checking `versions.get_remote_api_version()` to decide which body to use. For
  example, say we refactor the `LaunchBody`, the original `LaunchBody` must be
  kept in the codebase and the new body should be added via `LaunchBodyV2`.
  Then if the remote runs in an old version, the local code should still send
  `LaunchBody` to keep the backward compatibility. `LaunchBody` can be removed
  later when constants.MIN_COMPATIBLE_API_VERSION is updated to a version that
  supports `LaunchBodyV2`

Also refer to sky.server.constants.MIN_COMPATIBLE_API_VERSION and the
sky.server.versions module for more details.
"""
import os
import typing
from typing import Any, Dict, List, Optional, Tuple, Union

from sky import admin_policy
from sky import serve
from sky import sky_logging
from sky import skypilot_config
from sky.adaptors import common as adaptors_common
from sky.adaptors import kubernetes as kubernetes_adaptor
from sky.server import common
from sky.server import constants as server_constants
from sky.server import versions
from sky.skylet import autostop_lib
from sky.skylet import constants
from sky.usage import constants as usage_constants
from sky.usage import usage_lib
from sky.utils import annotations
from sky.utils import common as common_lib
from sky.utils import common_utils
from sky.utils import registry

if typing.TYPE_CHECKING:
    import pydantic
else:
    pydantic = adaptors_common.LazyImport('pydantic')

logger = sky_logging.init_logger(__name__)

# These non-skypilot environment variables will be updated from the local
# environment on each request when running a local API server.
# We should avoid adding variables here, but we should include credential-
# related variables.
EXTERNAL_LOCAL_ENV_VARS = [
    # Allow overriding the AWS authentication.
    'AWS_PROFILE',
    'AWS_DEFAULT_PROFILE',
    'AWS_ACCESS_KEY_ID',
    'AWS_SECRET_ACCESS_KEY',
    'AWS_SESSION_TOKEN',
    # Allow overriding the Azure authentication.
    'AZURE_CLIENT_ID',
    'AZURE_CLIENT_SECRET',
    'AZURE_TENANT_ID',
    'AZURE_SUBSCRIPTION_ID',
    # Allow overriding the GCP authentication.
    'GOOGLE_APPLICATION_CREDENTIALS',
    # Allow overriding the kubeconfig.
    'KUBECONFIG',
]


def request_body_env_vars() -> dict:
    env_vars = {}
    for env_var in os.environ:
        if (env_var.startswith(constants.SKYPILOT_ENV_VAR_PREFIX) and
                not env_var.startswith(
                    constants.SKYPILOT_SERVER_ENV_VAR_PREFIX)):
            env_vars[env_var] = os.environ[env_var]
        if common.is_api_server_local() and env_var in EXTERNAL_LOCAL_ENV_VARS:
            env_vars[env_var] = os.environ[env_var]
    env_vars[constants.USER_ID_ENV_VAR] = common_utils.get_user_hash()
    env_vars[constants.USER_ENV_VAR] = common_utils.get_local_user_name()
    env_vars[
        usage_constants.USAGE_RUN_ID_ENV_VAR] = usage_lib.messages.usage.run_id
    # Send client user hash for basic auth at API server case, so the server
    # can include it in its own usage report.
    if common.basic_auth_enabled and common.client_user_hash is not None:
        env_vars[constants.CLIENT_USER_HASH_ENV_VAR] = common.client_user_hash
    if not common.is_api_server_local():
        # Used in job controller, for local API server, keep the
        # SKYPILOT_CONFIG env var to use the config for the managed job.
        env_vars.pop(skypilot_config.ENV_VAR_SKYPILOT_CONFIG, None)
    # Remove the path to config file, as the config content is included in the
    # request body and will be merged with the config on the server side.
    env_vars.pop(skypilot_config.ENV_VAR_GLOBAL_CONFIG, None)
    env_vars.pop(skypilot_config.ENV_VAR_PROJECT_CONFIG, None)
    # Remove the config related env vars, as the client config override
    # should be passed in the request body.
    # Any new environment variables that are server-specific should
    # use SKYPILOT_SERVER_ENV_VAR_PREFIX.
    env_vars.pop(constants.ENV_VAR_DB_CONNECTION_URI, None)
    # The auth DB deadline is a server-side setting: the server derives the
    # timeouts it puts on its own users upsert from it, so a client must not
    # be able to supply it.
    env_vars.pop(constants.ENV_VAR_AUTH_DB_TIMEOUT_SECONDS, None)
    # The user to act as is sent in a header and only applies to this client's
    # own requests. Forwarded, it would make any request the server or a
    # controller later sends with a service account token act as that user.
    env_vars.pop(constants.IMPERSONATE_USER_ENV_VAR, None)
    # Remove the in-cluster context name - this is only meaningful for the
    # local Kubernetes environment and should not be forwarded to the server,
    # which has its own cluster context configuration.
    env_vars.pop(kubernetes_adaptor.IN_CLUSTER_CONTEXT_NAME_ENV_VAR, None)
    return env_vars


def get_override_skypilot_config_from_client() -> Dict[str, Any]:
    """Returns the override configs from the client."""
    if annotations.is_on_api_server:
        return {}
    config = skypilot_config.to_dict()
    # Remove the API server config, as we should not specify the SkyPilot
    # server endpoint on the server side. This avoids the warning at
    # server-side.
    config.pop_nested(('api_server',), default_value=None)
    # Remove the admin policy, as the policy has been applied on the client
    # side.
    config.pop_nested(('admin_policy',), default_value=None)
    interval_key = ('jobs', 'status_check', 'interval_seconds')
    if config.get_nested(interval_key, default_value=None) is not None:
        remote_api_version = versions.get_remote_api_version()
        min_version = (
            server_constants.MIN_JOBS_STATUS_CHECK_INTERVAL_API_VERSION)
        if remote_api_version is None or remote_api_version < min_version:
            # to_dict() returns a deep copy. Empty nested dicts left by
            # pop_nested() preserve the server's settings when merged.
            config.pop_nested(interval_key, default_value=None)
            logger.warning(
                '`jobs.status_check.interval_seconds` is ignored because '
                f'the API server does not support it (requires API_VERSION '
                f'>= {min_version}). Falling back to the server default '
                'status-check interval.')
    return config


def get_override_skypilot_config_path_from_client() -> Optional[str]:
    """Returns the override config path from the client."""
    if annotations.is_on_api_server:
        return None
    # Currently, we don't need to check if the client-side config
    # has been overridden because we only deal with cases where
    # client has a project-level config/changed config and the
    # api server has a different config.
    return skypilot_config.loaded_config_path_serialized()


class BasePayload(pydantic.BaseModel):
    """The base payload for the SkyPilot API."""
    # Ignore extra fields in the request body, which is useful for backward
    # compatibility. The difference with `allow` is that `ignore` will not
    # include the unknown fields when dump the model, i.e., we can add new
    # fields to the request body without breaking the existing old API server
    # where the handler function does not accept the new field in function
    # signature.
    model_config = pydantic.ConfigDict(extra='ignore')


class RequestBody(BasePayload):
    """The request body for the SkyPilot API."""
    env_vars: Dict[str, str] = {}
    entrypoint: str = ''
    entrypoint_command: str = ''
    using_remote_api_server: bool = False
    override_skypilot_config: Optional[Dict[str, Any]] = {}
    override_skypilot_config_path: Optional[str] = None
    # Blob ID for uploaded file mounts
    file_mounts_blob_id: Optional[str] = None
    # The client's API_VERSION as captured server-side from the
    # `X-SkyPilot-API-Version` request header in `prepare_request_async`
    # (the FastAPI dispatch context, where the `_remote_api_version`
    # ContextVar set by APIVersionMiddleware is visible). The field
    # exists because the worker process that later runs the request
    # cannot see that ContextVar — it crosses a process boundary via
    # the persisted request body. Clients themselves do NOT populate
    # this field; the server fills it in from the wire header so any
    # client that already sets the header (Python SDK already does; the
    # dashboard apiClient also sets it) gets the right value without
    # client-specific code. `None` means the request arrived without
    # the header — i.e. an old client.
    client_api_version: Optional[int] = None
    # The client's version string as captured server-side from the
    # `X-SkyPilot-Version` request header in `prepare_request_async` (same
    # reason as `client_api_version` above: the worker process cannot see the
    # dispatch-context ContextVar). Overwritten server-side; clients do not
    # populate it.
    client_version: Optional[str] = None
    # The HTTP route the request was submitted through (e.g. '/status'),
    # captured server-side in `prepare_request_async` for the same reason as
    # `client_version` above. Overwritten server-side; clients do not
    # populate it. None for requests with no route (e.g. internal daemons).
    request_path: Optional[str] = None
    # The access level this request needs on the caller's *active* workspace
    # ('read' or 'write', or 'none' for delegated admin work that skips the
    # workspace check), classified server-side in `prepare_request_async`
    # from the dispatched endpoint. Like `client_api_version` above, it exists
    # because the worker process that runs the request cannot see the
    # dispatch-context ContextVar it is derived from. Clients do NOT populate
    # this field — whatever they send is overwritten server-side. `None` means
    # the request was not classified (e.g. an internal daemon tick); the
    # worker-side gate then requires 'write'. See
    # `sky.server.requests.workspace_access`.
    workspace_access: Optional[str] = None
    # Whether the request is trusted as local: the server's own process tree,
    # or a loopback caller of a local-only server. Set server-side in
    # `stamp_request_body`, like `workspace_access`; a client-sent value is
    # overwritten. The default is False, so a body that is constructed but
    # never stamped (a future code path) is treated as remote (fail closed). A
    # body pickled before this field existed has no such attribute, so a reader
    # using `getattr(body, 'from_loopback', None)` sees None, not this default,
    # and keeps the pre-upgrade (loopback) behavior; see `stamp_request_body`
    # and the override logic in `executor.py`.
    from_loopback: bool = False
    # The account that made an impersonated call, which usage metrics
    # attribute the request to. Set server-side in `stamp_request_body`; a
    # client-sent value is overwritten.
    impersonator_id: Optional[str] = None
    impersonator_name: Optional[str] = None
    # Whether the server authenticated the caller, so the users row and its
    # role exist and the worker need not upsert them. Set server-side in
    # `stamp_request_body`; a client-sent value is overwritten. Relies on every
    # middleware that sets `request.state.auth_user` ensuring both first.
    authenticated: bool = False
    # The state a paused run left for the re-run of the request; see
    # `exceptions.ExecutionPausedError`. The re-run may unpickle it, so it is a
    # private attribute: pydantic never fills it from client input.
    _resume_state: Optional[str] = pydantic.PrivateAttr(default=None)

    def __init__(self, **data):
        data['env_vars'] = data.get('env_vars', request_body_env_vars())
        usage_lib_entrypoint = usage_lib.messages.usage.entrypoint
        if usage_lib_entrypoint is None:
            usage_lib_entrypoint = ''
        data['entrypoint'] = data.get('entrypoint', usage_lib_entrypoint)
        data['entrypoint_command'] = data.get(
            'entrypoint_command', common_utils.get_pretty_entrypoint_cmd())
        data['using_remote_api_server'] = data.get(
            'using_remote_api_server', not common.is_api_server_local())
        data['override_skypilot_config'] = data.get(
            'override_skypilot_config',
            get_override_skypilot_config_from_client())
        data['override_skypilot_config_path'] = data.get(
            'override_skypilot_config_path',
            get_override_skypilot_config_path_from_client())
        super().__init__(**data)

    def to_kwargs(self) -> Dict[str, Any]:
        """Convert the request body to a kwargs dictionary on API server.

        This converts the request body into kwargs for the underlying SkyPilot
        backend's function.
        """
        kwargs = self.model_dump()
        kwargs.pop('env_vars')
        kwargs.pop('entrypoint')
        kwargs.pop('entrypoint_command')
        kwargs.pop('using_remote_api_server')
        kwargs.pop('override_skypilot_config')
        kwargs.pop('override_skypilot_config_path')
        kwargs.pop('file_mounts_blob_id')
        kwargs.pop('client_api_version', None)
        kwargs.pop('client_version', None)
        kwargs.pop('request_path', None)
        kwargs.pop('workspace_access', None)
        kwargs.pop('from_loopback', None)
        kwargs.pop('authenticated', None)
        kwargs.pop('impersonator_id', None)
        kwargs.pop('impersonator_name', None)
        return kwargs

    @property
    def user_hash(self) -> Optional[str]:
        return self.env_vars.get(constants.USER_ID_ENV_VAR)

    @property
    def resume_state(self) -> Optional[str]:
        try:
            return self._resume_state
        except (AttributeError, TypeError):
            # The body was pickled by a server without this attribute.
            return None

    def set_resume_state(self, resume_state: Optional[str]) -> None:
        if self.__pydantic_private__ is None:
            # The body was pickled by a server without private attributes, and
            # pydantic 2.11.0 and 2.11.1 cannot set one on it.
            object.__setattr__(self, '__pydantic_private__', {})
        self._resume_state = resume_state


class CheckBody(RequestBody):
    """The request body for the check endpoint."""
    clouds: Optional[Tuple[str, ...]] = None
    verbose: bool = False
    workspace: Optional[str] = None


class EnabledCloudsBody(RequestBody):
    """The request body for the enabled clouds endpoint."""
    workspace: Optional[str] = None
    expand: bool = False


class EnabledCloudsBatchBody(RequestBody):
    """The request body for the batch enabled clouds endpoint."""
    # None: every workspace visible to the caller.
    workspaces: Optional[List[str]] = None
    expand: bool = False


class KubernetesLabelGpusBody(RequestBody):
    """The request body for the GPU labeling endpoint."""
    context: Optional[str] = None
    cleanup_only: bool = False
    wait_for_completion: bool = True


class DagRequestBody(RequestBody):
    """Request body base class for endpoints with a dag."""
    dag: str

    def to_kwargs(self) -> Dict[str, Any]:
        # Import here to avoid requirement of the whole SkyPilot dependency on
        # local clients.
        # pylint: disable=import-outside-toplevel
        from sky.utils import dag_utils

        kwargs = super().to_kwargs()

        dag = dag_utils.load_dag_from_yaml_str(self.dag)
        # We should not validate the dag here, as the file mounts are not
        # processed yet, but we need to validate the resources during the
        # optimization to make sure the resources are available.
        kwargs['dag'] = dag
        return kwargs


class DagRequestBodyWithRequestOptions(DagRequestBody):
    """Request body base class for endpoints with a dag and request options."""
    request_options: Optional[admin_policy.RequestOptions]

    def get_request_options(self) -> Optional[admin_policy.RequestOptions]:
        """Get the request options."""
        if self.request_options is None:
            return None
        if isinstance(self.request_options, dict):
            return admin_policy.RequestOptions(**self.request_options)
        return self.request_options

    def to_kwargs(self) -> Dict[str, Any]:
        kwargs = super().to_kwargs()
        kwargs['request_options'] = self.get_request_options()
        return kwargs


class ValidateBody(DagRequestBodyWithRequestOptions):
    """The request body for the validate endpoint."""
    dag: str


class OptimizeBody(DagRequestBodyWithRequestOptions):
    """The request body for the optimize endpoint."""
    dag: str
    minimize: common_lib.OptimizeTarget = common_lib.OptimizeTarget.COST


class LaunchBody(RequestBody):
    """The request body for the launch endpoint."""
    task: str
    cluster_name: str
    retry_until_up: bool = False
    # TODO(aylei): remove this field in v0.12.0
    idle_minutes_to_autostop: Optional[int] = None
    dryrun: bool = False
    # TODO(aylei): remove this field in v0.12.0
    down: bool = False
    backend: Optional[str] = None
    optimize_target: common_lib.OptimizeTarget = common_lib.OptimizeTarget.COST
    no_setup: bool = False
    clone_disk_from: Optional[str] = None
    fast: bool = False
    # Internal only:
    # pylint: disable=invalid-name
    quiet_optimizer: bool = False
    is_launched_by_jobs_controller: bool = False
    is_launched_by_sky_serve_controller: bool = False
    # No disable_controller_check here: the Kubernetes service account is
    # chosen by the controller-name prefix, so only in-process callers may
    # skip that check. Old clients still send it; extra='ignore' drops it.
    # When True, resize the existing cluster to the num_nodes specified in
    # the task instead of performing a normal launch.
    resize: bool = False
    extra_launch_context: Dict[str, Any] = {}
    # When True and the server supports it (API_VERSION >=
    # MIN_LAUNCH_CREDENTIALS_API_VERSION), the launch result will be a
    # 3-tuple (job_id, handle, credentials) instead of (job_id, handle).
    # Old servers ignore this field via Pydantic ``extra='ignore'`` and
    # continue to return the 2-tuple, so it is safe for new clients to
    # set against any server.
    include_credentials: bool = False

    def to_kwargs(self) -> Dict[str, Any]:

        kwargs = super().to_kwargs()
        dag = common.process_mounts_in_task_on_api_server(
            self.task,
            self.env_vars,
            workdir_only=False,
            file_mounts_blob_id=self.file_mounts_blob_id)

        backend_cls = registry.BACKEND_REGISTRY.from_str(self.backend)
        backend = backend_cls() if backend_cls is not None else None
        kwargs['task'] = dag
        kwargs['backend'] = backend
        kwargs['_quiet_optimizer'] = kwargs.pop('quiet_optimizer')
        kwargs['_is_launched_by_jobs_controller'] = kwargs.pop(
            'is_launched_by_jobs_controller')
        kwargs['_is_launched_by_sky_serve_controller'] = kwargs.pop(
            'is_launched_by_sky_serve_controller')
        kwargs['_extra_launch_context'] = kwargs.pop('extra_launch_context')
        kwargs['_include_credentials'] = kwargs.pop('include_credentials')
        return kwargs


class ExecBody(RequestBody):
    """The request body for the exec endpoint."""
    task: str
    cluster_name: str
    dryrun: bool = False
    down: bool = False
    backend: Optional[str] = None

    def to_kwargs(self) -> Dict[str, Any]:

        kwargs = super().to_kwargs()
        dag = common.process_mounts_in_task_on_api_server(
            self.task,
            self.env_vars,
            workdir_only=True,
            file_mounts_blob_id=self.file_mounts_blob_id)
        backend_cls = registry.BACKEND_REGISTRY.from_str(self.backend)
        backend = backend_cls() if backend_cls is not None else None
        kwargs['task'] = dag
        kwargs['backend'] = backend
        return kwargs


class StopOrDownBody(RequestBody):
    cluster_name: str
    purge: bool = False
    graceful: bool = False
    graceful_timeout: Optional[int] = None


class StatusBody(RequestBody):
    """The request body for the status endpoint."""
    cluster_names: Optional[List[str]] = None
    refresh: common_lib.StatusRefreshMode = common_lib.StatusRefreshMode.NONE
    all_users: bool = True
    # TODO (kyuds): default to False post 0.12.0
    include_credentials: bool = True
    # Only return fields that are needed for the
    # dashboard / CLI summary response
    summary_response: bool = False
    # Include the cluster handle in the response
    include_handle: bool = True
    # A page of at most `limit` clusters, newest launch first. The cursor is the
    # `launched_at` and `name` of the last cluster of the previous page.
    limit: Optional[int] = None
    after_launched_at: Optional[int] = None
    after_name: Optional[str] = None


class StartBody(RequestBody):
    """The request body for the start endpoint."""
    cluster_name: str
    idle_minutes_to_autostop: Optional[int] = None
    wait_for: Optional[autostop_lib.AutostopWaitFor] = None
    retry_until_up: bool = False
    down: bool = False
    force: bool = False


class AutostopBody(RequestBody):
    """The request body for the autostop endpoint."""
    cluster_name: str
    idle_minutes: int
    wait_for: Optional[autostop_lib.AutostopWaitFor] = None
    down: bool = False
    hook: Optional[str] = None
    hook_timeout: Optional[int] = None


class QueueBody(RequestBody):
    """The request body for the queue endpoint."""
    cluster_name: str
    skip_finished: bool = False
    all_users: bool = False


class ClusterJobSpecBody(RequestBody):
    """The request body for the cluster job spec endpoint."""
    cluster_name: str
    job_id: int


class CancelBody(RequestBody):
    """The request body for the cancel endpoint."""
    cluster_name: str
    job_ids: Optional[List[int]]
    all: bool = False
    all_users: bool = False
    # Internal only. We cannot use prefix `_` because pydantic will not
    # include it in the request body.
    try_cancel_if_cluster_is_init: bool = False

    def to_kwargs(self) -> Dict[str, Any]:
        kwargs = super().to_kwargs()
        kwargs['_try_cancel_if_cluster_is_init'] = kwargs.pop(
            'try_cancel_if_cluster_is_init')
        return kwargs


class ProvisionLogsBody(RequestBody):
    """Cluster node."""
    cluster_name: str
    worker: Optional[int] = None


class HookLogsBody(RequestBody):
    """Per-event lifecycle-hook logs request body.

    ``event`` is optional — when None, the server auto-selects
    whichever per-event log exists on the cluster.
    """
    cluster_name: str
    event: Optional[str] = None
    follow: bool = True
    tail: int = 0


class ClusterJobBody(RequestBody):
    """The request body for the cluster job endpoint."""
    cluster_name: str
    job_id: Optional[int]
    follow: bool = True
    tail: int = 0


class ClusterJobsBody(RequestBody):
    """The request body for the cluster jobs endpoint."""
    cluster_name: str
    job_ids: Optional[List[str]]


class ClusterJobsDownloadLogsBody(RequestBody):
    """The request body for the cluster jobs download logs endpoint."""
    cluster_name: str
    job_ids: Optional[List[str]]
    local_dir: str = constants.SKY_LOGS_DIRECTORY


class UserCreateBody(RequestBody):
    """The request body for the user create endpoint."""
    username: str
    password: str
    role: Optional[str] = None


class UserDeleteBody(RequestBody):
    """The request body for the user delete endpoint."""
    user_id: str


class UserUpdateBody(RequestBody):
    """The request body for the user update endpoint."""
    user_id: str
    role: Optional[str] = None
    password: Optional[str] = None


class UserImportBody(RequestBody):
    """The request body for the user import endpoint."""
    csv_content: str


class UserBatchUpdateBody(RequestBody):
    """The request body for the user batch update endpoint."""
    user_ids: List[str]
    role: str


class ServiceAccountTokenCreateBody(RequestBody):
    """The request body for creating a service account token."""
    token_name: str
    expires_in_days: Optional[int] = None
    # Optional role for the new service account (e.g. 'admin'). When omitted,
    # the account is seeded with the default role.
    role: Optional[str] = None


class ServiceAccountTokenDeleteBody(RequestBody):
    """The request body for deleting a service account token."""
    token_id: str


class UpdateRoleBody(RequestBody):
    """The request body for updating a user role."""
    role: str


class ServiceAccountTokenRoleBody(RequestBody):
    """The request body for getting a service account token role."""
    token_id: str


class ServiceAccountTokenUpdateRoleBody(RequestBody):
    """The request body for updating a service account token role."""
    token_id: str
    role: str


class ServiceAccountTokenRotateBody(RequestBody):
    """The request body for rotating a service account token."""
    token_id: str
    expires_in_days: Optional[int] = None


class DownloadBody(RequestBody):
    """The request body for the download endpoint."""
    folder_paths: List[str]


class StorageBody(RequestBody):
    """The request body for the storage endpoint."""
    name: str


class VolumeApplyBody(RequestBody):
    """The request body for the volume apply endpoint."""
    name: str
    volume_type: str
    cloud: str
    region: Optional[str] = None
    zone: Optional[str] = None
    size: Optional[str] = None
    config: Optional[Dict[str, Any]] = None
    labels: Optional[Dict[str, str]] = None
    use_existing: Optional[bool] = None
    creation_yaml: Optional[str] = None


class VolumeDeleteBody(RequestBody):
    """The request body for the volume delete endpoint."""
    names: List[str]
    purge: bool = False
    # Keep a k8s-hostpath volume's files even if it was registered with
    # cleanup_on_deletion.
    no_cleanup: bool = False


class VolumeListBody(RequestBody):
    """The request body for the volume list endpoint."""
    refresh: bool = False
    # None means every volume, so a client that predates this field and never
    # sends it keeps getting the whole listing.
    volume_names: Optional[List[str]] = None
    # A page of at most `limit` volumes by name, after `after_name`.
    limit: Optional[int] = None
    after_name: Optional[str] = None


class StorageListBody(RequestBody):
    """The request body for the storage list endpoint."""
    # A page of at most `limit` storages by name, after `after_name`.
    limit: Optional[int] = None
    after_name: Optional[str] = None


class VolumeValidateBody(RequestBody):
    """The request body for the volume validate endpoint."""
    name: Optional[str] = None
    volume_type: Optional[str] = None
    infra: Optional[str] = None
    size: Optional[str] = None
    labels: Optional[Dict[str, str]] = None
    config: Optional[Dict[str, Any]] = None
    use_existing: Optional[bool] = None


class EndpointsBody(RequestBody):
    """The request body for the endpoint."""
    cluster: str
    port: Optional[Union[int, str]] = None


class ServeEndpointBody(RequestBody):
    """The request body for the serve controller endpoint."""
    port: Optional[Union[int, str]] = None


class JobStatusBody(RequestBody):
    """The request body for the job status endpoint."""
    cluster_name: str
    job_ids: Optional[List[int]]


class JobsLaunchBody(RequestBody):
    """The request body for the jobs launch endpoint."""
    task: str
    name: Optional[str]
    pool: Optional[str] = None
    num_jobs: Optional[int] = None
    # The managed job (and task within it) this job is launched from, when it
    # should join that job as a dynamic member. None for top-level jobs.
    parent_job_id: Optional[int] = None
    parent_task_id: Optional[int] = None
    # True when the caller asked for the attachment (an explicit job_group);
    # False when it came from the in-job-group default. Decides whether a
    # server that cannot record attachments errors or launches top-level.
    job_group_explicit: bool = False
    # Managed jobs this job waits for.
    depends_on: Optional[List[int]] = None

    def to_kwargs(self) -> Dict[str, Any]:
        kwargs = super().to_kwargs()
        kwargs['task'] = common.process_mounts_in_task_on_api_server(
            self.task,
            self.env_vars,
            workdir_only=False,
            file_mounts_blob_id=self.file_mounts_blob_id)
        # Pass the blob id through so that consolidation-mode submissions can
        # record it on the job and keep the blob alive until the job is
        # terminal.
        kwargs['file_mounts_blob_id'] = self.file_mounts_blob_id
        return kwargs


class JobsQueueBody(RequestBody):
    """The request body for the jobs queue endpoint."""
    refresh: bool = False
    skip_finished: bool = False
    all_users: bool = False
    job_ids: Optional[List[int]] = None


class JobsQueueV2Body(RequestBody):
    """The request body for the jobs queue endpoint."""
    refresh: bool = False
    skip_finished: bool = False
    all_users: bool = False
    job_ids: Optional[List[int]] = None
    # With `job_ids`, also return the rest of each job's tree: the jobs
    # launched under it, at any depth. Servers older than
    # MIN_JOBS_INCLUDE_TREE_API_VERSION ignore this field, so the client
    # checks the server version before sending it.
    include_tree: bool = False
    user_match: Optional[str] = None
    workspace_match: Optional[str] = None
    name_match: Optional[str] = None
    pool_match: Optional[str] = None
    # `--infra` spec to filter on. Servers older than
    # MIN_JOBS_INFRA_FILTER_API_VERSION drop this field silently, so the
    # client checks the server version before sending it.
    infra_match: Optional[str] = None
    page: Optional[int] = None
    limit: Optional[int] = None
    # Cursor: with `limit`, return the page of top-level jobs after this one
    # in job id order. Servers older than MIN_JOBS_QUEUE_CURSOR_API_VERSION
    # ignore this field, so the client checks the server version first.
    after_job_id: Optional[int] = None
    # Whether to compute total, total_no_filter, status_counts and
    # infra_options; each reads every matching job. Without it they come back
    # as None. Servers older than MIN_JOBS_QUEUE_INCLUDE_COUNTS_API_VERSION
    # ignore this field and compute them.
    include_counts: bool = True
    statuses: Optional[List[str]] = None
    # The fields to return in the response.
    # Refer to the fields in the `class ManagedJobRecord` in `response.py`
    fields: Optional[List[str]] = None
    # Sorting parameters, added in ManagedJobsService v14.
    sort_by: Optional[str] = None  # Field to sort by (e.g., 'job_id', 'name')
    sort_order: Optional[str] = None  # 'asc' or 'desc'
    # Time-range filter on submitted_at (epoch seconds).
    submitted_after: Optional[float] = None
    submitted_before: Optional[float] = None


class JobsCancelBody(RequestBody):
    """The request body for the jobs cancel endpoint."""
    name: Optional[str] = None
    job_ids: Optional[List[int]] = None
    all: bool = False
    all_users: bool = False
    pool: Optional[str] = None
    graceful: bool = False
    graceful_timeout: Optional[int] = None
    # With exactly one job id: cancel only this dynamic task of it (index as
    # shown in the queue, or name). int for the index, str for the name.
    task: Optional[Union[str, int]] = None


class JobsLogsBody(RequestBody):
    """The request body for the jobs logs endpoint."""
    name: Optional[str] = None
    job_id: Optional[int] = None
    follow: bool = True
    controller: bool = False
    refresh: bool = False
    tail: Optional[int] = None
    # Skip the last `tail_offset` lines from the end of the file before
    # taking `tail` lines. Used by the dashboard live-tail UI to fetch
    # progressively older windows without re-reading the whole file.
    tail_offset: Optional[int] = None
    # Task identifier: int for task_id, str for task_name
    task: Optional[Union[str, int]] = None


class JobsWaitBody(RequestBody):
    """The request body for the jobs wait endpoint."""
    name: Optional[str] = None
    job_id: Optional[int] = None
    # Timeout in seconds. None means wait forever.
    timeout: Optional[int] = None
    # Polling interval in seconds. Minimum 5, default 15.
    poll_interval: int = 15
    # Task identifier for JobGroups: int for task_id, str for task_name.
    # If None, waits for all tasks.
    task: Optional[Union[str, int]] = None


class RequestCancelBody(RequestBody):
    """The request body for the API request cancellation endpoint."""
    # Kill all requests if request_ids is None.
    request_ids: Optional[List[str]] = None
    user_id: Optional[str] = None


class RequestStatusBody(pydantic.BaseModel):
    """The request body for the API request status endpoint."""
    request_ids: Optional[List[str]] = None
    all_status: bool = False
    limit: Optional[int] = None
    fields: Optional[List[str]] = None
    cluster_name: Optional[str] = None


class ServeUpBody(RequestBody):
    """The request body for the serve up endpoint."""
    task: str
    service_name: str

    def to_kwargs(self) -> Dict[str, Any]:
        kwargs = super().to_kwargs()
        dag = common.process_mounts_in_task_on_api_server(
            self.task,
            self.env_vars,
            workdir_only=False,
            file_mounts_blob_id=self.file_mounts_blob_id)
        assert len(
            dag.tasks) == 1, ('Must only specify one task in the DAG for '
                              'a service.', dag)
        kwargs['task'] = dag.tasks[0]
        # Pass the blob id through so that a consolidation-mode controller can
        # re-resolve the blob when it launches replicas.
        kwargs['file_mounts_blob_id'] = self.file_mounts_blob_id
        return kwargs


class ServeUpdateBody(RequestBody):
    """The request body for the serve update endpoint."""
    task: str
    service_name: str
    mode: serve.UpdateMode

    def to_kwargs(self) -> Dict[str, Any]:
        kwargs = super().to_kwargs()
        dag = common.process_mounts_in_task_on_api_server(
            self.task,
            self.env_vars,
            workdir_only=False,
            file_mounts_blob_id=self.file_mounts_blob_id)
        assert len(
            dag.tasks) == 1, ('Must only specify one task in the DAG for '
                              'a service.', dag)
        kwargs['task'] = dag.tasks[0]
        return kwargs


class ServeDownBody(RequestBody):
    """The request body for the serve down endpoint."""
    service_names: Optional[Union[str, List[str]]]
    all: bool = False
    purge: bool = False


class ServeLogsBody(RequestBody):
    """The request body for the serve logs endpoint."""
    service_name: str
    target: Union[str, serve.ServiceComponent]
    replica_id: Optional[int] = None
    follow: bool = True
    tail: Optional[int] = None


class ServeDownloadLogsBody(RequestBody):
    """The request body for the serve download logs endpoint."""
    service_name: str
    local_dir: str
    targets: Optional[Union[str, serve.ServiceComponent,
                            List[Union[str, serve.ServiceComponent]]]]
    replica_ids: Optional[List[int]] = None
    tail: Optional[int] = None


class ServeStatusBody(RequestBody):
    """The request body for the serve status endpoint."""
    service_names: Optional[Union[str, List[str]]]


class RealtimeGpuAvailabilityRequestBody(RequestBody):
    """The request body for the realtime GPU availability endpoint."""
    context: Optional[str] = None
    name_filter: Optional[str] = None
    quantity_filter: Optional[int] = None
    is_ssh: Optional[bool] = None


class KubernetesNodeInfoRequestBody(RequestBody):
    """The request body for the kubernetes node info endpoint."""
    context: Optional[str] = None


class SlurmNodeInfoRequestBody(RequestBody):
    """The request body for the slurm node info endpoint."""
    slurm_cluster_name: Optional[str] = None


class ListAcceleratorsBody(RequestBody):
    """The request body for the list accelerators endpoint."""
    gpus_only: bool = True
    name_filter: Optional[str] = None
    region_filter: Optional[str] = None
    quantity_filter: Optional[int] = None
    clouds: Optional[Union[List[str], str]] = None
    all_regions: bool = False
    require_price: bool = True
    case_sensitive: bool = True


class ListAcceleratorCountsBody(RequestBody):
    """The request body for the list accelerator counts endpoint."""
    gpus_only: bool = True
    name_filter: Optional[str] = None
    region_filter: Optional[str] = None
    quantity_filter: Optional[int] = None
    clouds: Optional[Union[List[str], str]] = None


class LocalUpBody(RequestBody):
    """The request body for the local up endpoint."""
    gpus: bool = True
    name: Optional[str] = None
    port_start: Optional[int] = None
    num_nodes: int = 1


class LocalDownBody(RequestBody):
    """The request body for the local down endpoint."""
    name: Optional[str] = None


class SSHUpBody(RequestBody):
    """The request body for the SSH up/down endpoints."""
    infra: Optional[str] = None
    cleanup: bool = False


class ServeTerminateReplicaBody(RequestBody):
    """The request body for the serve terminate replica endpoint."""
    service_name: str
    replica_id: int
    purge: bool = False


class KillRequestProcessesBody(RequestBody):
    """The request body for the kill request processes endpoint."""
    request_ids: List[str]


class StreamBody(pydantic.BaseModel):
    """The request body for the stream endpoint."""
    request_id: Optional[str] = None
    log_path: Optional[str] = None
    tail: Optional[int] = None
    plain_logs: bool = True


class JobsDownloadLogsBody(RequestBody):
    """The request body for the jobs download logs endpoint."""
    name: Optional[str]
    job_id: Optional[int]
    refresh: bool = False
    controller: bool = False
    local_dir: str = constants.SKY_LOGS_DIRECTORY


class JobsPoolApplyBody(RequestBody):
    """The request body for the jobs pool apply endpoint."""
    task: Optional[str] = None
    workers: Optional[int] = None
    pool_name: str
    mode: serve.UpdateMode

    def to_kwargs(self) -> Dict[str, Any]:
        kwargs = super().to_kwargs()
        if self.task is not None:
            dag = common.process_mounts_in_task_on_api_server(
                self.task,
                self.env_vars,
                workdir_only=False,
                file_mounts_blob_id=self.file_mounts_blob_id)
            assert len(
                dag.tasks) == 1, ('Must only specify one task in the DAG for '
                                  'a pool.', dag)
            kwargs['task'] = dag.tasks[0]
        else:
            kwargs['task'] = None
        # Pass the blob id through so that a consolidation-mode controller can
        # re-resolve the blob when it launches workers.
        kwargs['file_mounts_blob_id'] = self.file_mounts_blob_id
        return kwargs


class JobsPoolDownBody(RequestBody):
    """The request body for the jobs pool down endpoint."""
    pool_names: Optional[Union[str, List[str]]]
    all: bool = False
    purge: bool = False


class JobsPoolStatusBody(RequestBody):
    """The request body for the jobs pool status endpoint."""
    pool_names: Optional[Union[str, List[str]]]


class JobsPoolLogsBody(RequestBody):
    """The request body for the jobs pool logs endpoint."""
    pool_name: str
    target: Union[str, serve.ServiceComponent]
    worker_id: Optional[int] = None
    follow: bool = True
    tail: Optional[int] = None


class JobsPoolDownloadLogsBody(RequestBody):
    """The request body for the jobs pool download logs endpoint."""
    pool_name: str
    local_dir: str
    targets: Optional[Union[str, serve.ServiceComponent,
                            List[Union[str, serve.ServiceComponent]]]]
    worker_ids: Optional[List[int]] = None
    tail: Optional[int] = None


class UploadZipFileResponse(pydantic.BaseModel):
    """The response body for the upload zip file endpoint."""
    status: str
    missing_chunks: Optional[List[str]] = None


class UpdateWorkspaceBody(RequestBody):
    """The request body for updating a specific workspace configuration."""
    workspace_name: str = ''  # Will be set from path parameter
    config: Dict[str, Any]
    # The workspace config the update was based on. When set, the update is
    # rejected with WorkspaceConfigConflictError if the workspace no longer
    # holds it (compared under the config lock).
    expected_config: Optional[Dict[str, Any]] = None


class CreateWorkspaceBody(RequestBody):
    """The request body for creating a new workspace."""
    workspace_name: str = ''  # Will be set from path parameter
    config: Dict[str, Any]


class DeleteWorkspaceBody(RequestBody):
    """The request body for deleting a workspace."""
    workspace_name: str


class WorkspaceBatchAddUsersBody(RequestBody):
    """The request body for adding users to multiple workspaces."""
    workspace_names: List[str]
    user_ids: List[str]


class WorkspaceBatchRemoveUsersBody(RequestBody):
    """The request body for removing users from multiple workspaces."""
    workspace_names: List[str]
    user_ids: List[str]


class UpdateConfigBody(RequestBody):
    """The request body for updating the entire SkyPilot configuration."""
    config: Dict[str, Any]


class GetConfigBody(RequestBody):
    """The request body for getting the entire SkyPilot configuration."""
    pass


class UserPreferredWorkspaceBody(RequestBody):
    """Request body for POST /users/me/workspace.

    `preferred` is the workspace name to set as the user's default, or None
    to clear the preference. RBAC is validated server-side in
    sky/workspaces/core.set_user_preferred_workspace().
    """
    preferred: Optional[str] = None


class CostReportBody(RequestBody):
    """The request body for the cost report endpoint."""
    days: Optional[int] = 30
    # we use hashes instead of names to avoid the case where
    # the name is not unique
    cluster_hashes: Optional[List[str]] = None
    # Filter by cluster name. Useful for the dashboard, which routes a
    # torn-down cluster's detail page by name (the URL param is the
    # cluster name, not the hash). When both cluster_hashes and
    # cluster_names are set, rows matching either are returned.
    cluster_names: Optional[List[str]] = None
    # Only return fields that are needed for the dashboard
    # summary page
    dashboard_summary_response: bool = False
    # Exclude clusters launched by a controller (managed jobs and services).
    # Used by the dashboard so that clusters backing managed jobs do not show
    # up in the cluster history view.
    exclude_managed_clusters: bool = False


class CreateDebugDumpBody(RequestBody):
    """The request body for the debug dump init endpoint."""
    request_ids: Optional[List[str]] = None
    cluster_names: Optional[List[str]] = None
    managed_job_ids: Optional[List[int]] = None
    recent_minutes: Optional[float] = None
    # Client-side info for troubleshooting (version, config, environment)
    client_info: Optional[Dict[str, Any]] = None
    # Best-effort absolute wall-clock (time.time()) instant to stop the whole
    # collection by. When reached, collection stops early and a partial dump is
    # returned. None (the default) means no deadline == previous behavior. An
    # absolute deadline (rather than a relative timeout) is used because this
    # request is scheduled out-of-process: it charges executor queue wait
    # before the build starts against the budget rather than ignoring it.
    overall_deadline: Optional[float] = None


class RequestPayload(BasePayload):
    """The payload for the requests."""

    request_id: str
    name: str
    entrypoint: str
    request_body: str
    status: str
    created_at: float
    user_id: str
    return_value: str
    error: str
    pid: Optional[int]
    schedule_type: str
    user_name: Optional[str] = None
    # Resources the request operates on.
    cluster_name: Optional[str] = None
    status_msg: Optional[str] = None
    should_retry: bool = False
    finished_at: Optional[float] = None
    file_mounts_blob_id: Optional[str] = None


class SlurmGpuAvailabilityRequestBody(RequestBody):
    """Request body for getting Slurm real-time GPU availability."""
    slurm_cluster_name: Optional[str] = None
    name_filter: Optional[str] = None
    quantity_filter: Optional[int] = None


class ClusterEventsBody(RequestBody):
    """The request body for the cluster events endpoint."""
    cluster_name: Optional[str] = None
    cluster_hash: Optional[str] = None
    # Event type to retrieve (e.g. 'STATUS_CHANGE' or 'DEBUG'). Multiple types
    # may be requested as a comma-separated string (e.g.
    # 'STATUS_CHANGE,LAUNCH_PROGRESS'); results are merged by timestamp.
    # TODO: consider replacing this with a typed `event_types: List[str]`
    # field (mapping a single `event_type` to `[event_type]` for back-compat)
    # so callers don't have to encode the list as a comma-separated string.
    event_type: str
    include_timestamps: bool = False
    limit: Optional[
        int] = None  # If specified, returns at most this many events


class GetJobEventsBody(RequestBody):
    """The request body for the get job task events endpoint."""
    job_id: int
    task_id: Optional[int] = None
    # Task name or id, resolved server-side. Mirrors the `task` argument of
    # `sky jobs logs`; `task_id` stays for callers that already have the id.
    task: Optional[Union[str, int]] = None
    limit: Optional[int] = 10  # Default to 10 most recent task events
    # When True, merge in launch-progress events from the job's underlying
    # cluster (e.g. image pulling) so the timeline shows provisioning
    # milestones between STARTING and RUNNING. Defaults to False to keep the
    # response backward compatible for callers that only want status events.
    include_cluster_events: bool = False


# =============================================================================
# YAML Hub payloads
# =============================================================================


class RecipeListBody(RequestBody):
    """The request body for listing recipes."""
    pinned_only: bool = False
    my_recipes_only: bool = False
    recipe_type: Optional[
        str] = None  # See RecipeType: 'cluster', 'job', 'pool', 'volume'
    # A page of at most `limit` recipes by name, after `after_name`.
    limit: Optional[int] = None
    after_name: Optional[str] = None

    def to_kwargs(self) -> Dict[str, Any]:
        kwargs = super().to_kwargs()
        # Inject user_id from env_vars for filtering by user
        # Fallback to 'local' for unauthenticated local servers
        kwargs['user_id'] = self.env_vars.get(constants.USER_ID_ENV_VAR,
                                              'local')
        return kwargs


class RecipeGetBody(RequestBody):
    """The request body for getting a single recipe."""
    recipe_name: str


class RecipeCreateBody(RequestBody):
    """The request body for creating a new recipe."""
    name: str
    content: str
    recipe_type: str  # See RecipeType: 'cluster', 'job', 'pool', 'volume'
    description: Optional[str] = None
    owner_name: Optional[str] = None  # Override user_name for unauthenticated

    def to_kwargs(self) -> Dict[str, Any]:
        kwargs = super().to_kwargs()
        # Inject user_id and user_name from env_vars
        # Fallback to 'local' for unauthenticated local servers
        kwargs['user_id'] = self.env_vars.get(constants.USER_ID_ENV_VAR,
                                              'local')
        # owner_name is only honored for unauthenticated callers; a signed-in
        # caller is always recorded under their own name.
        if self.owner_name and not self.authenticated:
            kwargs['user_name'] = self.owner_name
        else:
            kwargs['user_name'] = self.env_vars.get(constants.USER_ENV_VAR,
                                                    'local')
        # Remove owner_name from kwargs - it's only used to set user_name above
        kwargs.pop('owner_name', None)
        return kwargs


class RecipeUpdateBody(RequestBody):
    """The request body for updating an existing recipe."""
    recipe_name: str
    description: Optional[str] = None
    content: Optional[str] = None

    def to_kwargs(self) -> Dict[str, Any]:
        kwargs = super().to_kwargs()
        # Inject user_id and user_name from env_vars
        # Fallback to 'local' for unauthenticated local servers
        kwargs['user_id'] = self.env_vars.get(constants.USER_ID_ENV_VAR,
                                              'local')
        kwargs['user_name'] = self.env_vars.get(constants.USER_ENV_VAR, 'local')
        return kwargs


class RecipeDeleteBody(RequestBody):
    """The request body for deleting a recipe."""
    recipe_name: str

    def to_kwargs(self) -> Dict[str, Any]:
        kwargs = super().to_kwargs()
        # Inject user_id from env_vars for ownership check
        # Fallback to 'local' for unauthenticated local servers
        kwargs['user_id'] = self.env_vars.get(constants.USER_ID_ENV_VAR,
                                              'local')
        return kwargs


class RecipePinBody(RequestBody):
    """The request body for toggling pin status."""
    recipe_name: str
    pinned: bool
