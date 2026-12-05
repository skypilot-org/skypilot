"""Client-side Python SDK for SkyPilot.

All functions will return a future that can be awaited on with the `get` method.

Usage example:

.. code-block:: python

    request_id = sky.status()
    statuses = sky.get(request_id)

"""
import contextlib
from http import cookiejar
import json
import logging
import os
import platform
import re
import subprocess
import sys
import typing
from typing import (Any, Dict, Iterator, List, Literal, Optional, Tuple,
                    TypeVar, Union)
from urllib import parse as urlparse

import click
import colorama
import filelock

from sky import admin_policy
from sky import exceptions
from sky import sky_logging
from sky import skypilot_config
from sky.adaptors import common as adaptors_common
from sky.client import common as client_common
from sky.client import interactive_utils
from sky.client import oauth as oauth_lib
from sky.client import service_account_auth
from sky.jobs import scheduler
from sky.jobs import utils as managed_job_utils
from sky.schemas.api import responses
from sky.server import common as server_common
from sky.server import constants as server_constants
from sky.server import rest
from sky.server import versions
from sky.server.requests import payloads
from sky.server.requests import request_names
from sky.skylet import autostop_lib
from sky.skylet import constants
from sky.skylet import runtime_utils
from sky.ssh_node_pools import utils as ssh_utils
from sky.usage import usage_lib
from sky.utils import admin_policy_utils
from sky.utils import annotations
from sky.utils import cluster_utils
from sky.utils import common
from sky.utils import common_utils
from sky.utils import context as sky_context
from sky.utils import dag_utils
from sky.utils import debug_dump_helpers
from sky.utils import hooks_deprecation
from sky.utils import infra_utils
from sky.utils import rich_utils
from sky.utils import status_lib
from sky.utils import subprocess_utils
from sky.utils import ux_utils
from sky.utils import yaml_utils

if typing.TYPE_CHECKING:
    import base64
    import binascii
    import io
    import pathlib
    import secrets
    import time

    import psutil
    import requests

    import sky
    from sky import backends
    from sky import catalog
    from sky import models
    from sky.provision.kubernetes import utils as kubernetes_utils
    from sky.skylet import job_lib
else:
    # only used in api_login()
    base64 = adaptors_common.LazyImport('base64')
    binascii = adaptors_common.LazyImport('binascii')
    pathlib = adaptors_common.LazyImport('pathlib')
    requests = adaptors_common.LazyImport('requests')
    secrets = adaptors_common.LazyImport('secrets')
    time = adaptors_common.LazyImport('time')
    # only used in api_stop()
    psutil = adaptors_common.LazyImport('psutil')
    # only used in the --resize confirmation prompt
    kubernetes_utils = adaptors_common.LazyImport(
        'sky.provision.kubernetes.utils')

logger = sky_logging.init_logger(__name__)
logging.getLogger('httpx').setLevel(logging.CRITICAL)

_LINE_PROCESSED_KEY = 'line_processed'

T = TypeVar('T')


def reload_config() -> None:
    """Reloads the client-side config."""
    skypilot_config.safe_reload_config()


# The overloads are not comprehensive - e.g. get_result Literal[False] could be
# specified to return None. We can add more overloads if needed. To do that see
# https://github.com/python/mypy/issues/8634#issuecomment-609411104
@typing.overload
def stream_response(request_id: None,
                    response: 'requests.Response',
                    output_stream: Optional['io.TextIOBase'] = None,
                    resumable: bool = False,
                    get_result: bool = True,
                    relay_rich_status: bool = False) -> None:
    ...


@typing.overload
def stream_response(request_id: server_common.RequestId[T],
                    response: 'requests.Response',
                    output_stream: Optional['io.TextIOBase'] = None,
                    resumable: bool = False,
                    get_result: Literal[True] = True,
                    relay_rich_status: bool = False) -> T:
    ...


@typing.overload
def stream_response(request_id: server_common.RequestId[T],
                    response: 'requests.Response',
                    output_stream: Optional['io.TextIOBase'] = None,
                    resumable: bool = False,
                    get_result: bool = True,
                    relay_rich_status: bool = False) -> Optional[T]:
    ...


def stream_response(request_id: Optional[server_common.RequestId[T]],
                    response: 'requests.Response',
                    output_stream: Optional['io.TextIOBase'] = None,
                    resumable: bool = False,
                    get_result: bool = True,
                    relay_rich_status: bool = False) -> Optional[T]:
    """Streams the response to the console.

    Args:
        request_id: The request ID of the request to stream. May be a full
            request ID or a prefix.
            If None, the latest request submitted to the API server is streamed.
            Using None request_id is not recommended in multi-user environments.
        response: The HTTP response.
        output_stream: The output stream to write to. If None, print to the
            console.
        resumable: Whether the response is resumable on retry. If True, the
            streaming will start from the previous failure point on retry.
        get_result: Whether to get the result of the request. This will
            typically be set to False for `--no-follow` flags as requests may
            continue to run for long periods of time without further streaming.
        relay_rich_status: If True, forward encoded rich-status control payloads
            verbatim to the output instead of rendering a local spinner. See
            :func:`sky.utils.rich_utils.decode_rich_status`.
    """

    # Always fetch the retry context (if any) so we can report progress to
    # the retry decorator across all stream types. `resumable` only controls
    # whether already-printed lines are skipped on retry.
    retry_context = rest.get_retry_context()
    progress_at_start = (retry_context.progress_count
                         if retry_context is not None else 0)
    try:
        line_count = 0

        for line in rich_utils.decode_rich_status(
                response, relay_rich_status=relay_rich_status):
            # Report forward progress to the retry decorator for every
            # message received from the wire, including None control
            # messages (e.g. heartbeats). Receiving any message
            # indicates the underlying connection is healthy, so the
            # consecutive-failure counter should reset. Without this,
            # resumable streams that spend a full retry window only
            # replaying already-printed lines (or receiving only
            # heartbeats) never advance `progress_count` and can
            # exhaust their retry budget even though the stream is
            # actively making progress over the network.
            if retry_context is not None:
                retry_context.progress_count += 1

            if line is not None:
                line_count += 1

                line = interactive_utils.handle_interactive_auth(line)
                if line is None:
                    # Line was consumed by interactive auth handler
                    continue

                if (resumable and retry_context is not None and
                        line_count <= retry_context.line_processed):
                    # Already printed on a previous attempt; skip.
                    continue

                print(line, flush=True, end='', file=output_stream)

                if retry_context is not None and resumable:
                    # Reaching here implies line_count > line_processed
                    # (otherwise the resumable skip above would have
                    # `continue`'d). Advance the high-water mark.
                    retry_context.line_processed = line_count
        if retry_context is not None:
            if line_count <= retry_context.furthest_line:
                # The stream ended on its own without getting past where an
                # earlier attempt's did: the request is finished and the next
                # attempt would replay the same lines. Counting them as
                # progress would let a request whose /api/get fails the same
                # way every time (e.g. one interrupted by a server restart)
                # reset the retry budget forever.
                retry_context.progress_count = progress_at_start
            else:
                retry_context.furthest_line = line_count
        if request_id is not None and get_result:
            return get(request_id)
        else:
            return None
    except Exception:  # pylint: disable=broad-except
        logger.debug(f'To stream request logs: sky api logs {request_id}')
        raise


@usage_lib.entrypoint
@server_common.check_server_healthy_or_start
@annotations.client_api
def check(
    infra_list: Optional[Tuple[str, ...]],
    verbose: bool,
    workspace: Optional[str] = None
) -> server_common.RequestId[Dict[str, Dict[str, List[str]]]]:
    """Checks the credentials to enable clouds.

    Args:
        infra: The infra to check.
        verbose: Whether to show verbose output.
        workspace: The workspace to check. If None, all workspaces will be
        checked.

    Returns:
        The request ID of the check request.

    Request Returns:
        Dict mapping workspace name to a dict of cloud name to list of
        enabled capability strings (e.g. 'compute', 'storage').
    """
    if infra_list is None:
        clouds = None
    else:
        specified_clouds = []
        for infra_str in infra_list:
            infra = infra_utils.InfraInfo.from_str(infra_str)
            if infra.cloud is None:
                with ux_utils.print_exception_no_traceback():
                    raise ValueError(f'Invalid infra to check: {infra_str}')
            if infra.region is not None or infra.zone is not None:
                region_zone = infra_str.partition('/')[-1]
                logger.warning(f'Infra {infra_str} is specified, but `check` '
                               f'only supports checking {infra.cloud}, '
                               f'ignoring {region_zone}')
            specified_clouds.append(infra.cloud)
        clouds = tuple(specified_clouds)
    body = payloads.CheckBody(clouds=clouds,
                              verbose=verbose,
                              workspace=workspace)
    response = server_common.make_authenticated_request(
        'POST', '/check', json=json.loads(body.model_dump_json()))
    return server_common.get_request_id(response)


@usage_lib.entrypoint
@server_common.check_server_healthy_or_start
@annotations.client_api
def enabled_clouds(workspace: Optional[str] = None,
                   expand: bool = False) -> server_common.RequestId[List[str]]:
    """Gets the enabled clouds.

    Args:
        workspace: The workspace to get the enabled clouds for. If None, the
        active workspace will be used.
        expand: Whether to expand Kubernetes and SSH to list of resource pools.

    Returns:
        The request ID of the enabled clouds request.

    Request Returns:
        A list of enabled clouds in string format.
    """
    # Only stamp an explicit workspace into the request when the user
    # actually configured one (thread-local, project `.sky.yaml`, or
    # user `~/.sky/config.yaml`). Falling back to the literal 'default'
    # here would be sent on the wire as an explicit intent — the
    # server-side workspace resolver gate (c) respects explicit names
    # and refuses to substitute a workspace the user has access to.
    # When `workspace is None`, let the server resolver run and pick
    # based on the user's accessible workspaces / preferred default.
    if workspace is None and skypilot_config.is_active_workspace_set():
        workspace = skypilot_config.get_active_workspace()
    if workspace is None:
        url = f'/enabled_clouds?expand={expand}'
    else:
        url = f'/enabled_clouds?workspace={workspace}&expand={expand}'
    response = server_common.make_authenticated_request('GET',
                                                        url,
                                                        sync_call=True)
    return server_common.get_request_id(response)


@usage_lib.entrypoint
@server_common.check_server_healthy_or_start
@annotations.client_api
def list_accelerators(
    gpus_only: bool = True,
    name_filter: Optional[str] = None,
    region_filter: Optional[str] = None,
    quantity_filter: Optional[int] = None,
    clouds: Optional[Union[List[str], str]] = None,
    all_regions: bool = False,
    require_price: bool = True,
    case_sensitive: bool = True
) -> server_common.RequestId[Dict[str,
                                  List['catalog.common.InstanceTypeInfo']]]:
    """Lists the names of all accelerators offered by Sky.

    This will include all accelerators offered by Sky, including those
    that may not be available in the user's account.

    Args:
        gpus_only: Whether to only list GPU accelerators.
        name_filter: The name filter.
        region_filter: The region filter.
        quantity_filter: The quantity filter.
        clouds: The clouds to list.
        all_regions: Whether to list all regions.
        require_price: Whether to require price.
        case_sensitive: Whether to case sensitive.

    Returns:
        The request ID of the list accelerator counts request.

    Request Returns:
        acc_to_instance_type_dict (Dict[str, List[InstanceTypeInfo]]): A
            dictionary of canonical accelerator names mapped to a list of
            instance type offerings. See usage in cli.py.
    """
    body = payloads.ListAcceleratorsBody(
        gpus_only=gpus_only,
        name_filter=name_filter,
        region_filter=region_filter,
        quantity_filter=quantity_filter,
        clouds=clouds,
        all_regions=all_regions,
        require_price=require_price,
        case_sensitive=case_sensitive,
    )
    response = server_common.make_authenticated_request(
        'POST', '/list_accelerators', json=json.loads(body.model_dump_json()))
    return server_common.get_request_id(response)


@usage_lib.entrypoint
@server_common.check_server_healthy_or_start
@annotations.client_api
def list_accelerator_counts(
    gpus_only: bool = True,
    name_filter: Optional[str] = None,
    region_filter: Optional[str] = None,
    quantity_filter: Optional[int] = None,
    clouds: Optional[Union[List[str], str]] = None
) -> server_common.RequestId[Dict[str, List[float]]]:
    """Lists all accelerators offered by Sky and available counts.

    Args:
        gpus_only: Whether to only list GPU accelerators.
        name_filter: The name filter.
        region_filter: The region filter.
        quantity_filter: The quantity filter.
        clouds: The clouds to list.

    Returns:
        The request ID of the list accelerator counts request.

    Request Returns:
        acc_to_acc_num_dict (Dict[str, List[int]]): A dictionary of canonical
            accelerator names mapped to a list of available counts. See usage
            in cli.py.
    """
    body = payloads.ListAcceleratorCountsBody(
        gpus_only=gpus_only,
        name_filter=name_filter,
        region_filter=region_filter,
        quantity_filter=quantity_filter,
        clouds=clouds,
    )
    response = server_common.make_authenticated_request(
        'POST',
        '/list_accelerator_counts',
        json=json.loads(body.model_dump_json()))
    return server_common.get_request_id(response)


@usage_lib.entrypoint
@server_common.check_server_healthy_or_start
@versions.minimal_api_version(34)
@annotations.client_api
def kubernetes_label_gpus(
    context: Optional[str] = None,
    cleanup_only: bool = False,
    wait_for_completion: bool = True,
) -> server_common.RequestId[Dict[str, Any]]:
    """Labels GPU nodes in a Kubernetes cluster for use with SkyPilot.

    Note: Currently only supports NVIDIA GPUs. AMD GPUs must be labeled
    manually.

    Args:
        context: Kubernetes context to use. If None, uses current context.
        cleanup_only: If True, only cleanup existing labeling resources.
        wait_for_completion: If True, wait for labeling jobs to complete.

    Returns:
        RequestId for the labeling operation.
    """
    body = payloads.KubernetesLabelGpusBody(
        context=context,
        cleanup_only=cleanup_only,
        wait_for_completion=wait_for_completion,
    )
    response = server_common.make_authenticated_request(
        'POST',
        '/kubernetes_label_gpus',
        json=json.loads(body.model_dump_json()))
    return server_common.get_request_id(response)


def _omit_job_section_for_older_server(dag: 'sky.Dag') -> None:
    """Drops the tasks' `job:` section if the server predates it.

    An older server rejects the unknown key. `job:` only affects managed
    jobs, whose launch refuses such a server before reaching here (see
    sky/jobs/client/sdk.py), so nothing is lost.
    """
    if not any(task.job for task in dag.tasks):
        return
    remote_api_version = versions.get_remote_api_version()
    min_version = (
        server_constants.MIN_JOBS_WAIT_FOR_SCHEDULING_TIMEOUT_API_VERSION)
    if remote_api_version is not None and remote_api_version >= min_version:
        return
    for task in dag.tasks:
        # pylint: disable=protected-access
        task._job = {}
    logger.debug('`job` is ignored because the server does not support it '
                 'yet.')


def _check_slurm_host_path_volume_api_version(dag: 'sky.Dag') -> None:
    if not any(
            isinstance(volume_config, dict) and 'host_path' in volume_config
            for task in dag.tasks
            for volume_config in task.volumes.values()):
        return
    remote_api_version = versions.get_remote_api_version()
    if (remote_api_version is None or remote_api_version <
            server_constants.MIN_SLURM_HOST_PATH_VOLUME_API_VERSION):
        with ux_utils.print_exception_no_traceback():
            raise exceptions.APINotSupportedError(
                'Slurm host_path volumes are not supported by this API '
                'server. Please upgrade the API server to a version that '
                f'supports API_VERSION >= '
                f'{server_constants.MIN_SLURM_HOST_PATH_VOLUME_API_VERSION}.')


def _check_resources_num_nodes_api_version(dag: 'sky.Dag') -> None:
    resource_configs = [task.get_resource_config() for task in dag.tasks]
    if not any('num_nodes' in config or any(
            'num_nodes' in candidate for candidate in config.get('any_of', []) +
            config.get('ordered', [])) for config in resource_configs):
        return
    remote_api_version = versions.get_remote_api_version()
    if (remote_api_version is None or remote_api_version <
            server_constants.MIN_RESOURCES_NUM_NODES_API_VERSION):
        with ux_utils.print_exception_no_traceback():
            raise exceptions.APINotSupportedError(
                '`num_nodes` inside `resources` is not supported by this API '
                'server. Please upgrade the API server to a version that '
                'supports API_VERSION >= '
                f'{server_constants.MIN_RESOURCES_NUM_NODES_API_VERSION}, or '
                'set `num_nodes` at the task level instead.')


def _check_tpu_multi_host_api_version(dag: 'sky.Dag') -> None:
    """Raises if a task asks for accelerator_args.multi_host and the API
    server is too old to know it.

    The field cannot be dropped silently: without it the server would pick
    different hardware.
    """
    if not any('multi_host' in (resources.accelerator_args or {})
               for task in dag.tasks
               for resources in task.resources):
        return
    remote_api_version = versions.get_remote_api_version()
    if (remote_api_version is None or remote_api_version <
            server_constants.MIN_TPU_MULTI_HOST_API_VERSION):
        with ux_utils.print_exception_no_traceback():
            raise exceptions.APINotSupportedError(
                'The API server does not support '
                '`accelerator_args.multi_host`; upgrade it to a version that '
                'supports API_VERSION >= '
                f'{server_constants.MIN_TPU_MULTI_HOST_API_VERSION}.')


@usage_lib.entrypoint
@server_common.check_server_healthy_or_start
@annotations.client_api
def optimize(
    dag: 'sky.Dag',
    minimize: common.OptimizeTarget = common.OptimizeTarget.COST,
    admin_policy_request_options: Optional[admin_policy.RequestOptions] = None
) -> server_common.RequestId['sky.Dag']:
    """Finds the best execution plan for the given DAG.

    Args:
        dag: the DAG to optimize.
        minimize: whether to minimize cost or time.
        admin_policy_request_options: Request options used for admin policy
            validation. This is only required when a admin policy is in use,
            see: https://docs.skypilot.co/en/latest/cloud-setup/policy.html

    Returns:
        The request ID of the optimize request.

    Request Returns:
        optimized_dag (str): The optimized DAG in YAML format.

    Request Raises:
        exceptions.ResourcesUnavailableError: if no resources are available
            for a task.
        exceptions.NoCloudAccessError: if no public clouds are enabled.
    """
    _check_slurm_host_path_volume_api_version(dag)
    _check_resources_num_nodes_api_version(dag)
    _check_tpu_multi_host_api_version(dag)
    _omit_job_section_for_older_server(dag)
    dag_str = dag_utils.dump_dag_to_yaml_str(dag)

    body = payloads.OptimizeBody(dag=dag_str,
                                 minimize=minimize,
                                 request_options=admin_policy_request_options)
    response = server_common.make_authenticated_request(
        'POST', '/optimize', json=json.loads(body.model_dump_json()))
    return server_common.get_request_id(response)


def workspaces() -> server_common.RequestId[Dict[str, Any]]:
    """Gets the workspaces."""
    response = server_common.make_authenticated_request('GET',
                                                        '/workspaces',
                                                        sync_call=True)
    return server_common.get_request_id(response)


@usage_lib.entrypoint
@server_common.check_server_healthy_or_start
@versions.minimal_api_version(
    server_constants.MIN_PREFERRED_WORKSPACE_API_VERSION)
@annotations.client_api
def set_preferred_workspace(preferred: Optional[str]) -> Dict[str, Any]:
    """Sets (or clears with None) the user's preferred workspace.

    Args:
        preferred: workspace name to set as default, or None to clear.

    Returns:
        ``{'preferred': <new value>}`` echoing what was set. Callers that
        need the resolved workspace + accessible list should follow up
        with :func:`get_user_workspace`. Raises if the server rejects
        the change (workspace does not exist, or user lacks permission
        to it).
    """
    response = server_common.make_authenticated_request(
        'POST', '/users/me/workspace', json={'preferred': preferred})
    # Render a permission denial (setting a workspace the user cannot access)
    # as a clean message rather than a raw HTTPError traceback.
    server_common.handle_request_error(response)
    return response.json()


@usage_lib.entrypoint
@server_common.check_server_healthy_or_start
@versions.minimal_api_version(
    server_constants.MIN_PREFERRED_WORKSPACE_API_VERSION)
@annotations.client_api
def get_user_workspace(requested: Optional[str] = None) -> Dict[str, Any]:
    """Returns workspace state for the calling user.

    Mirrors the launch-path precedence — if the caller has an explicit
    ``active_workspace``, the server returns that with ``source='explicit'``;
    otherwise the resolver runs (preferred / default-fallback /
    single-membership).

    Args:
        requested: explicit active workspace to ask about. ``None`` (the
            default) — the SDK reads your locally-configured
            ``active_workspace`` (the value `skypilot_config` merges
            from ``~/.sky/config.yaml`` + ``./.sky.yaml`` + any
            ``--config active_workspace=X`` override) and forwards it
            on the wire as ``?requested=``. Pass a non-None value to
            query the resolver as if ``active_workspace`` were that
            value, without changing your local config — useful for
            previewing "what would land if I switched to X".

    Returns:
        ``{workspace, source, note, preferred, accessible}``.

        * ``workspace``: the workspace the launch path would pick. Can
          be ``None`` when the resolver couldn't pick (no access /
          ambiguous / explicit ``requested`` rejected by RBAC); the
          reason is then in ``note``.
        * ``source``: one of ``WORKSPACE_SOURCE_*`` on success, ``None``
          when ``workspace`` is ``None``.
        * ``note``: optional message — drift on success
          (``preferred 'team-x' not accessible``) or the resolver error
          when ``workspace`` is ``None``.
        * ``preferred``: the persisted preferred workspace (``None`` if
          unset).
        * ``accessible``: sorted list of workspaces the user can launch
          into.
    """
    # Same fallback the launch path uses: only stamp `requested` when
    # the user actually set `active_workspace` somewhere. Sending the
    # default 'default' literal as `requested` would change the
    # resolver's precedence and reject users without 'default' access.
    if requested is None and skypilot_config.is_active_workspace_set():
        requested = skypilot_config.get_active_workspace()
    url = '/users/me/workspace'
    if requested is not None:
        url += f'?requested={urlparse.quote(requested)}'
    response = server_common.make_authenticated_request('GET', url)
    # Render a permission denial (querying a workspace the user cannot access)
    # as a clean message rather than a raw HTTPError traceback.
    server_common.handle_request_error(response)
    return response.json()


@usage_lib.entrypoint
@server_common.check_server_healthy_or_start
@annotations.client_api
def validate(
    dag: 'sky.Dag',
    workdir_only: bool = False,
    admin_policy_request_options: Optional[admin_policy.RequestOptions] = None,
    # Internal only:
    # pylint: disable=invalid-name
    _skip_local_paths: bool = False,
) -> None:
    """Validates the tasks.

    The file paths (workdir and file_mounts) are validated on the client side
    while the rest (e.g. resource) are validated on server side.

    Raises exceptions if the DAG is invalid.

    Args:
        dag: the DAG to validate.
        workdir_only: whether to only validate the workdir. This is used for
            `exec` as it does not need other files/folders in file_mounts.
        admin_policy_request_options: Request options used for admin policy
            validation. This is only required when a admin policy is in use,
            see: https://docs.skypilot.co/en/latest/cloud-setup/policy.html
        _skip_local_paths: Do not check the workdir and file mount sources on
            this machine. For callers whose sources are API server paths
            inside an upload blob; the server resolves the blob and checks
            the paths when it runs the request.
    """
    _check_slurm_host_path_volume_api_version(dag)
    _check_resources_num_nodes_api_version(dag)
    _check_tpu_multi_host_api_version(dag)
    remote_api_version = versions.get_remote_api_version()

    def _omit(version: int) -> bool:
        return remote_api_version is None or remote_api_version < version

    # TODO(kevin): remove this in v0.13.0
    omit_user_specified_yaml = _omit(15)
    # TODO (kyuds): remove these in v0.13.0
    omit_local_disk = _omit(35)
    omit_mount_cached_config = _omit(37)
    omit_file_mount_type = _omit(40)
    omit_priority_class = _omit(43)
    omit_max_hourly_cost = _omit(44)
    omit_mount_config = _omit(48)

    for task in dag.tasks:
        if omit_user_specified_yaml:
            # pylint: disable=protected-access
            task._user_specified_yaml = None
        if not _skip_local_paths:
            task.expand_and_validate_workdir()
            if not workdir_only:
                task.expand_and_validate_file_mounts()
        if omit_local_disk:
            for resource in task.resources:
                # pylint: disable=protected-access
                resource._set_local_disk(None)
            logger.debug('`local_disk` is ignored because the server does '
                         'not support it yet.')
        if omit_mount_cached_config:
            for storage in task.storage_mounts.values():
                storage.mount_cached_config = None
            logger.debug('`mount_cached_config` is ignored because the server '
                         'does not support it yet.')
        if omit_file_mount_type:
            for storage in task.storage_mounts.values():
                storage.file_mount_type = None
            logger.debug('`type` is ignored because the server does not '
                         'support it yet.')
        if omit_mount_config:
            for storage in task.storage_mounts.values():
                storage.mount_config = None
            logger.debug('`mount_config` is ignored because the server '
                         'does not support it yet.')
        if omit_priority_class:
            for resource in task.resources:
                if resource.priority_class:
                    # pylint: disable=protected-access
                    resource._set_priority_class(None)
            logger.debug('`priority_class` is ignored because the server '
                         'does not support it yet.')
        if omit_max_hourly_cost:
            for resource in task.resources:
                # pylint: disable=protected-access
                resource._max_hourly_cost = None
            logger.debug('`max_hourly_cost` is ignored because the server '
                         'does not support it yet.')

    # Also covers launch() and exec(), which validate the DAG before they
    # send it.
    _omit_job_section_for_older_server(dag)

    dag_str = dag_utils.dump_dag_to_yaml_str(dag)
    body = payloads.ValidateBody(dag=dag_str,
                                 request_options=admin_policy_request_options)
    response = server_common.make_authenticated_request(
        'POST', '/validate', json=json.loads(body.model_dump_json()))
    if response.status_code == 400:
        client_common.raise_exception_object_on_client(
            exceptions.deserialize_exception(response.json().get('detail')))


@usage_lib.entrypoint
@server_common.check_server_healthy_or_start
@annotations.client_api
def dashboard(starting_page: Optional[str] = None) -> None:
    """Starts the dashboard for SkyPilot."""
    api_server_url = server_common.get_server_url()
    url = server_common.get_dashboard_url(api_server_url,
                                          starting_page=starting_page)
    logger.info(f'Opening dashboard in browser: {url}')
    common_utils.open_browser(url)


@usage_lib.entrypoint
@server_common.check_server_healthy_or_start
@annotations.client_api
@sky_context.contextual
def launch(
    task: Union['sky.Task', 'sky.Dag'],
    cluster_name: Optional[str] = None,
    retry_until_up: bool = False,
    idle_minutes_to_autostop: Optional[int] = None,
    wait_for: Optional[autostop_lib.AutostopWaitFor] = None,
    dryrun: bool = False,
    down: bool = False,  # pylint: disable=redefined-outer-name
    backend: Optional['backends.Backend'] = None,
    optimize_target: common.OptimizeTarget = common.OptimizeTarget.COST,
    no_setup: bool = False,
    clone_disk_from: Optional[str] = None,
    fast: bool = False,
    resize: bool = False,
    # Internal only:
    # pylint: disable=invalid-name
    _need_confirmation: bool = False,
    _is_launched_by_jobs_controller: bool = False,
    _is_launched_by_sky_serve_controller: bool = False,
    _file_mounts_blob_id: Optional[str] = None,
    _extra_launch_context: Optional[Dict[str, Any]] = None,
    _include_credentials: bool = False,
) -> server_common.RequestId[Tuple[Optional[int],
                                   Optional['backends.ResourceHandle']]]:
    """Launches a cluster or task.

    The task's setup and run commands are executed under the task's workdir
    (when specified, it is synced to remote cluster).  The task undergoes job
    queue scheduling on the cluster.

    Currently, the first argument must be a sky.Task, or (EXPERIMENTAL advanced
    usage) a sky.Dag. In the latter case, currently it must contain a single
    task; support for pipelines/general DAGs are in experimental branches.

    Example:
        .. code-block:: python

            import sky
            task = sky.Task(run='echo hello SkyPilot')
            task.set_resources(
                sky.Resources(infra='aws', accelerators='V100:4'))
            sky.launch(task, cluster_name='my-cluster')


    Args:
        task: sky.Task, or sky.Dag (experimental; 1-task only) to launch.
        cluster_name: name of the cluster to create/reuse.  If None,
          auto-generate a name.
        retry_until_up: whether to retry launching the cluster until it is
          up.
        idle_minutes_to_autostop: automatically stop the cluster after this
            many minute of idleness, i.e., no running or pending jobs in the
            cluster's job queue. Idleness gets reset whenever setting-up/
            running/pending jobs are found in the job queue. Setting this
            flag is equivalent to running
            ``sky.launch(...)`` and then
            ``sky.autostop(idle_minutes=<minutes>)``. If set, the autostop
            config specified in the task' resources will be overridden by
            this parameter.
        wait_for: determines the condition for resetting the idleness timer.
            This option works in conjunction with ``idle_minutes_to_autostop``.
            Choices:

            1. "jobs_and_ssh" (default) - Wait for in-progress jobs and SSH
               connections to finish.
            2. "jobs" - Only wait for in-progress jobs.
            3. "none" - Wait for nothing; autostop right after
               ``idle_minutes_to_autostop``.
        dryrun: if True, do not actually launch the cluster.
        down: Tear down the cluster after all jobs finish (successfully or
            abnormally). If --idle-minutes-to-autostop is also set, the
            cluster will be torn down after the specified idle time.
            Note that if errors occur during provisioning/data syncing/setting
            up, the cluster will not be torn down for debugging purposes. If
            set, the autostop config specified in the task' resources will be
            overridden by this parameter.
        backend: backend to use.  If None, use the default backend
          (CloudVMRayBackend).
        optimize_target: target to optimize for. Choices: OptimizeTarget.COST,
          OptimizeTarget.TIME.
        no_setup: if True, do not re-run setup commands.
        clone_disk_from: [Experimental] if set, clone the disk from the
          specified cluster. This is useful to migrate the cluster to a
          different availability zone or region.
        fast: [Experimental] If the cluster is already up and available,
          skip provisioning and setup steps.
        resize: if True, resize the existing cluster to the ``num_nodes``
          specified in the task. Supports both scaling up (adding workers)
          and scaling down (removing workers). Scale-down requires no
          running jobs on the cluster. If True, requires ``cluster_name``
          to be set.
        _need_confirmation: (Internal only) If True, show the confirmation
            prompt.

    Returns:
        The request ID of the launch request.

    Request Returns:
        job_id (Optional[int]): the job ID of the submitted job. None if the
          backend is not ``CloudVmRayBackend``, or no job is submitted to the
          cluster.
        handle (Optional[backends.ResourceHandle]): the handle to the cluster.
          None if dryrun.

    Request Raises:
        exceptions.ClusterOwnerIdentityMismatchError: if the cluster is owned
          by another user.
        exceptions.InvalidClusterNameError: if the cluster name is invalid.
        exceptions.ResourcesMismatchError: if the requested resources
          do not match the existing cluster.
        exceptions.NotSupportedError: if required features are not supported
          by the backend/cloud/cluster.
        exceptions.ResourcesUnavailableError: if the requested resources
          cannot be satisfied. The failover_history of the exception will be set
          as:

          1. Empty: iff the first-ever sky.optimize() fails to find a feasible
             resource on reachable infra; no pre-check or actual launch is
             attempted.

          2. Non-empty: iff at least 1 exception from either our pre-checks
             (e.g., cluster name invalid), a region/zone throwing resource
             unavailability, or infra that could not be reached while
             checking feasibility.

        exceptions.CommandError: any ssh command error.
        exceptions.NoCloudAccessError: if all clouds are disabled.

    Other exceptions may be raised depending on the backend.
    """
    if (dryrun or _is_launched_by_jobs_controller or
            _is_launched_by_sky_serve_controller):
        usage_lib.skip_scarf_ping_for_current_operation()
    if resize and cluster_name is None:
        with ux_utils.print_exception_no_traceback():
            raise ValueError(
                'resize=True requires cluster_name to be set to an existing '
                'cluster.')
    if cluster_name is None:
        cluster_name = cluster_utils.generate_cluster_name()

    if clone_disk_from is not None:
        with ux_utils.print_exception_no_traceback():
            raise NotImplementedError('clone_disk_from is not implemented yet. '
                                      'Please contact the SkyPilot team if you '
                                      'need this feature at slack.skypilot.co.')

    remote_api_version = versions.get_remote_api_version()
    if wait_for is not None and (remote_api_version is None or
                                 remote_api_version < 13):
        logger.warning('wait_for is not supported in your API server. '
                       'Please upgrade to a newer API server to use it.')
    if resize and (remote_api_version is None or remote_api_version < 56):
        with ux_utils.print_exception_no_traceback():
            raise exceptions.APINotSupportedError(
                'Cluster resize (--resize / resize=True) is not supported by '
                'your API server. Please upgrade the API server to a version '
                'that supports API_VERSION >= 56.')

    dag = dag_utils.convert_entrypoint_to_dag(task)
    # Override the autostop config from command line flags to task YAML.
    for task in dag.tasks:
        for resource in task.resources:
            if remote_api_version is None or remote_api_version < 13:
                # An older server would not recognize the wait_for field
                # in the schema, so we need to omit it.
                resource.override_autostop_config(
                    down=down, idle_minutes=idle_minutes_to_autostop)
            else:
                resource.override_autostop_config(
                    down=down,
                    idle_minutes=idle_minutes_to_autostop,
                    wait_for=wait_for)
            if resource.autostop_config is not None:
                # For backward-compatibility, get the final autostop config for
                # admin policy.
                # TODO(aylei): remove this after 0.12.0
                down = resource.autostop_config.down
                idle_minutes_to_autostop = resource.autostop_config.idle_minutes

    request_options = admin_policy.RequestOptions(
        cluster_name=cluster_name,
        idle_minutes_to_autostop=idle_minutes_to_autostop,
        down=down,
        dryrun=dryrun)
    with admin_policy_utils.apply_and_use_config_in_current_request(
            dag,
            request_name=request_names.AdminPolicyRequestName.CLUSTER_LAUNCH,
            request_options=request_options,
            at_client_side=True) as dag:
        return _launch(
            dag,
            cluster_name,
            request_options,
            retry_until_up,
            idle_minutes_to_autostop,
            dryrun,
            down,
            backend,
            optimize_target,
            no_setup,
            clone_disk_from,
            fast,
            resize,
            _need_confirmation,
            _is_launched_by_jobs_controller,
            _is_launched_by_sky_serve_controller,
            _file_mounts_blob_id,
            _extra_launch_context,
            _include_credentials,
        )


def _launch(
    dag: 'sky.Dag',
    cluster_name: str,
    request_options: admin_policy.RequestOptions,
    retry_until_up: bool = False,
    idle_minutes_to_autostop: Optional[int] = None,
    dryrun: bool = False,
    down: bool = False,  # pylint: disable=redefined-outer-name
    backend: Optional['backends.Backend'] = None,
    optimize_target: common.OptimizeTarget = common.OptimizeTarget.COST,
    no_setup: bool = False,
    clone_disk_from: Optional[str] = None,
    fast: bool = False,
    resize: bool = False,
    # Internal only:
    # pylint: disable=invalid-name
    _need_confirmation: bool = False,
    _is_launched_by_jobs_controller: bool = False,
    _is_launched_by_sky_serve_controller: bool = False,
    _file_mounts_blob_id: Optional[str] = None,
    _extra_launch_context: Optional[Dict[str, Any]] = None,
    _include_credentials: bool = False,
) -> server_common.RequestId[Tuple[Optional[int],
                                   Optional['backends.ResourceHandle']]]:
    """Auxiliary function for launch(), refer to launch() for details."""

    # A caller that passes a blob (a jobs or serve controller) sends sources
    # that are paths inside that blob on the API server. They may not exist on
    # this host: the server extracts the blob on whichever host handles the
    # request and checks the paths there.
    validate(dag,
             admin_policy_request_options=request_options,
             _skip_local_paths=_file_mounts_blob_id is not None)
    # The flags have been applied to the task YAML and the backward
    # compatibility of admin policy has been handled. We should no longer use
    # these flags.
    del down, idle_minutes_to_autostop

    confirm_shown = False
    if _need_confirmation:
        cluster_status = None
        # TODO: we should reduce RTTs before launching the cluster.
        status_request_id = status([cluster_name], all_users=True)
        clusters = get(status_request_id)
        cluster_user_hash = common_utils.get_user_hash()
        cluster_user_hash_str = ''
        current_user = common_utils.get_local_user_name()
        cluster_user_name = current_user
        if not clusters:
            # Show the optimize log before the prompt if the cluster does not
            # exist.
            optimize_request_id = optimize(
                dag, admin_policy_request_options=request_options)
            stream_and_get(optimize_request_id)
        else:
            cluster_record = clusters[0]
            cluster_status = cluster_record['status']
            cluster_user_hash = cluster_record['user_hash']
            cluster_user_name = cluster_record['user_name']
            if cluster_user_name == current_user:
                # Only show the hash if the username is the same as the local
                # username, to avoid confusion.
                cluster_user_hash_str = f' (hash: {cluster_user_hash})'

        # Prompt if (1) --cluster is None, or (2) cluster doesn't exist, or (3)
        # it exists but is STOPPED, or (4) resize is requested and would
        # change the node count.
        prompt = None
        if cluster_status is None:
            suffix = ''
            if resize:
                suffix = (f' (--resize will be ignored since {cluster_name!r} '
                          f'does not exist)')
            prompt = (f'Launching a new cluster {cluster_name!r}.{suffix} '
                      'Proceed?')
        elif resize:
            # Check resize before STOPPED: a --resize on a stopped cluster
            # should show a resize-aware prompt (and note the restart), not
            # the generic "Restarting the stopped cluster" message.
            current_nodes = cluster_record.get('nodes')
            candidate_num_nodes = sorted(
                {r.num_nodes for r in dag.tasks[0].resources})
            target_nodes = (candidate_num_nodes[0]
                            if len(candidate_num_nodes) == 1 else None)
            # The record counts cluster nodes. On a multi-host TPU slice one
            # task node (one slice) is one cluster node per VM of the slice,
            # so convert to task nodes, the unit of num_nodes.
            vms_per_slice = max(
                kubernetes_utils.tpu_vms_per_slice(r)
                for r in dag.tasks[0].resources)
            if current_nodes is not None and vms_per_slice > 1:
                current_nodes //= vms_per_slice
            user_name_str = ''
            if cluster_user_hash != common_utils.get_user_hash():
                user_name_str = (f' (created by another user '
                                 f'{cluster_user_name!r}'
                                 f'{cluster_user_hash_str})')
            # A stopped cluster is restarted as part of the resize.
            resume_str = ''
            if cluster_status == status_lib.ClusterStatus.STOPPED:
                resume_str = ' The stopped cluster will be restarted.'
            # Resources candidates may set their own node counts. The
            # cluster is resized to the count of the candidate that matches
            # its hardware, which only the server works out.
            if len(candidate_num_nodes) > 1:
                from_str = (f'from {current_nodes} node(s) '
                            if current_nodes is not None else '')
                counts_str = ', '.join(map(str, candidate_num_nodes))
                prompt = (f'Resizing cluster {cluster_name!r}{user_name_str} '
                          f'{from_str}to the node count of the resources '
                          'candidate that matches its hardware (one of '
                          f'{counts_str}). If that is fewer nodes, excess '
                          f'workers will be terminated.{resume_str} Proceed?')
            elif current_nodes is None:
                # Record is missing the 'nodes' field (e.g. older server or
                # partial status response). Avoid TypeError from comparing
                # int to None; show a generic resize prompt without the
                # delta.
                prompt = (f'Resizing cluster {cluster_name!r}{user_name_str} '
                          f'to {target_nodes} node(s).{resume_str} Proceed?')
            elif current_nodes == target_nodes:
                prompt = (f'Cluster {cluster_name!r}{user_name_str} already '
                          f'has {current_nodes} node(s); --resize is a '
                          f'no-op.{resume_str} Proceed?')
            elif target_nodes > current_nodes:
                delta = target_nodes - current_nodes
                prompt = (f'Resizing cluster {cluster_name!r}{user_name_str} '
                          f'from {current_nodes} to {target_nodes} node(s) '
                          f'(+{delta} worker(s), scale up).{resume_str} '
                          f'Proceed?')
            else:
                delta = current_nodes - target_nodes
                prompt = (f'Resizing cluster {cluster_name!r}{user_name_str} '
                          f'from {current_nodes} to {target_nodes} node(s) '
                          f'(-{delta} worker(s), scale down). Excess '
                          f'workers will be terminated.{resume_str} Proceed?')
        elif cluster_status == status_lib.ClusterStatus.STOPPED:
            user_name_str = ''
            if cluster_user_hash != common_utils.get_user_hash():
                user_name_str = (' created by another user '
                                 f'{cluster_user_name!r}'
                                 f'{cluster_user_hash_str}')
            prompt = (f'Restarting the stopped cluster {cluster_name!r}'
                      f'{user_name_str}. Proceed?')
        elif cluster_user_hash != common_utils.get_user_hash():
            # Prompt if the cluster was created by a different user.
            prompt = (f'Cluster {cluster_name!r} was created by another user '
                      f'{cluster_user_name!r}{cluster_user_hash_str}. '
                      'Reusing the cluster. Proceed?')
        if prompt is not None:
            confirm_shown = True
            click.confirm(prompt, default=True, abort=True, show_default=True)

    if not confirm_shown:
        click.secho('Running on cluster: ', fg='cyan', nl=False)
        click.secho(cluster_name)

    file_mounts_blob_id: Optional[str] = None
    if _file_mounts_blob_id is not None:
        # Caller (e.g. job controller) has a blob for this dag's file mounts,
        # skip the re-upload.
        file_mounts_blob_id = _file_mounts_blob_id
    else:
        dag, file_mounts_blob_id = client_common.upload_mounts_to_api_server(
            dag)

    dag_str = dag_utils.dump_dag_to_yaml_str(dag)

    # Only request credential bundling when the remote server advertises
    # support for it. Old servers ignore the field via Pydantic
    # ``extra='ignore'`` so this is also safe to send unconditionally,
    # but checking up-front lets us skip the work on servers that would
    # discard it anyway and makes the gating intent explicit.
    include_credentials = _include_credentials
    if include_credentials:
        remote_api_version = versions.get_remote_api_version()
        if (remote_api_version is None or remote_api_version <
                server_constants.MIN_LAUNCH_CREDENTIALS_API_VERSION):
            include_credentials = False

    body = payloads.LaunchBody(
        task=dag_str,
        cluster_name=cluster_name,
        retry_until_up=retry_until_up,
        dryrun=dryrun,
        backend=backend.NAME if backend else None,
        optimize_target=optimize_target,
        no_setup=no_setup,
        clone_disk_from=clone_disk_from,
        fast=fast,
        # For internal use
        quiet_optimizer=_need_confirmation,
        is_launched_by_jobs_controller=_is_launched_by_jobs_controller,
        is_launched_by_sky_serve_controller=(
            _is_launched_by_sky_serve_controller),
        file_mounts_blob_id=file_mounts_blob_id,
        resize=resize,
        extra_launch_context=_extra_launch_context or {},
        include_credentials=include_credentials,
    )
    response = server_common.make_authenticated_request(
        'POST', '/launch', json=json.loads(body.model_dump_json()), timeout=5)
    return server_common.get_request_id(response)


@usage_lib.entrypoint
@server_common.check_server_healthy_or_start
@annotations.client_api
def exec(  # pylint: disable=redefined-builtin
    task: Union['sky.Task', 'sky.Dag'],
    cluster_name: Optional[str] = None,
    dryrun: bool = False,
    down: bool = False,  # pylint: disable=redefined-outer-name
    backend: Optional['backends.Backend'] = None,
) -> server_common.RequestId[Tuple[Optional[int],
                                   Optional['backends.ResourceHandle']]]:
    """Executes a task on an existing cluster.

    This function performs two actions:

    (1) workdir syncing, if the task has a workdir specified;
    (2) executing the task's ``run`` commands.

    All other steps (provisioning, setup commands, file mounts syncing) are
    skipped.  If any of those specifications changed in the task, this function
    will not reflect those changes.  To ensure a cluster's setup is up to date,
    use ``sky.launch()`` instead.

    Execution and scheduling behavior:

    - The task will undergo job queue scheduling, respecting any specified
      resource requirement. It can be executed on any node of the cluster with
      enough resources.
    - The task is run under the workdir (if specified).
    - The task is run non-interactively (without a pseudo-terminal or
      pty), so interactive commands such as ``htop`` do not work.
      Use ``ssh my_cluster`` instead.

    Args:
        task: sky.Task, or sky.Dag (experimental; 1-task only) containing the
          task to execute.
        cluster_name: name of an existing cluster to execute the task.
        dryrun: if True, do not actually execute the task.
        down: Tear down the cluster after all jobs finish (successfully or
          abnormally). If --idle-minutes-to-autostop is also set, the
          cluster will be torn down after the specified idle time.
          Note that if errors occur during provisioning/data syncing/setting
          up, the cluster will not be torn down for debugging purposes.
        backend: backend to use.  If None, use the default backend
          (CloudVMRayBackend).

    Returns:
        The request ID of the exec request.


    Request Returns:
        job_id (Optional[int]): the job ID of the submitted job. None if the
          backend is not CloudVmRayBackend, or no job is submitted to
          the cluster.
        handle (Optional[backends.ResourceHandle]): the handle to the cluster.
          None if dryrun.

    Request Raises:
        ValueError: if the specified cluster is not in UP status.
        sky.exceptions.ClusterDoesNotExist: if the specified cluster does not
          exist.
        sky.exceptions.NotSupportedError: if the specified cluster is a
          controller that does not support this operation.
    """
    if dryrun:
        usage_lib.skip_scarf_ping_for_current_operation()
    dag = dag_utils.convert_entrypoint_to_dag(task)
    validate(dag, workdir_only=True)
    dag, file_mounts_blob_id = client_common.upload_mounts_to_api_server(
        dag, workdir_only=True)
    dag_str = dag_utils.dump_dag_to_yaml_str(dag)
    body = payloads.ExecBody(
        task=dag_str,
        cluster_name=cluster_name,
        dryrun=dryrun,
        down=down,
        backend=backend.NAME if backend else None,
        file_mounts_blob_id=file_mounts_blob_id,
    )

    response = server_common.make_authenticated_request(
        'POST', '/exec', json=json.loads(body.model_dump_json()), timeout=5)
    return server_common.get_request_id(response)


@typing.overload
def tail_logs(
        cluster_name: str,
        job_id: Optional[int],
        follow: bool,
        tail: int = 0,
        output_stream: Optional['io.TextIOBase'] = None,
        *,  # keyword only separator
        preload_content: Literal[True] = True) -> int:
    ...


@typing.overload
def tail_logs(cluster_name: str,
              job_id: Optional[int],
              follow: bool,
              tail: int = 0,
              output_stream: None = None,
              *,
              preload_content: Literal[False]) -> Iterator[Optional[str]]:
    ...


# TODO(aylei): when retry logs request, there will be duplicated log entries.
# We should fix this.
@usage_lib.entrypoint
@server_common.check_server_healthy_or_start
@annotations.client_api
@rest.retry_transient_errors()
def tail_logs(
    cluster_name: str,
    job_id: Optional[int],
    follow: bool,
    tail: int = 0,
    output_stream: Optional['io.TextIOBase'] = None,
    *,  # keyword only separator
    preload_content: bool = True
) -> Union[int, Iterator[Optional[str]]]:
    """Tails the logs of a job.

    Args:
        cluster_name: name of the cluster.
        job_id: job id.
        follow: if True, follow the logs. Otherwise, return the logs
            immediately.
        tail: if > 0, tail the last N lines of the logs.
        output_stream: the stream to write the logs to. If None, print to the
            console. Cannot be used with preload_content=False.
        preload_content: if False, returns an Iterator[str | None] containing
            the logs without the function blocking on the retrieval of entire
            log. Iterator returns None when the log has been completely
            streamed. Default True. Cannot be used with output_stream.

    Returns:
        If preload_content is True:
            Exit code based on success or failure of the job. 0 if success,
            100 if the job failed. See exceptions.JobExitCode for possible exit
            codes.
        If preload_content is False:
            Iterator[str | None] containing the logs without the function
            blocking on the retrieval of entire log. Iterator returns None
            when the log has been completely streamed.

    Request Raises:
        ValueError: if arguments are invalid or the cluster is not supported.
        sky.exceptions.ClusterDoesNotExist: if the cluster does not exist.
        sky.exceptions.ClusterNotUpError: if the cluster is not UP.
        sky.exceptions.NotSupportedError: if the cluster is not based on
          CloudVmRayBackend.
        sky.exceptions.ClusterOwnerIdentityMismatchError: if the current user is
          not the same as the user who created the cluster.
        sky.exceptions.CloudUserIdentityError: if we fail to get the current
          user identity.
    """
    if output_stream is not None and not preload_content:
        raise ValueError(
            'output_stream cannot be specified when preload_content is False')

    body = payloads.ClusterJobBody(
        cluster_name=cluster_name,
        job_id=job_id,
        follow=follow,
        tail=tail,
    )
    response = server_common.make_authenticated_request(
        'POST',
        '/logs',
        json=json.loads(body.model_dump_json()),
        stream=True,
        timeout=(client_common.API_SERVER_REQUEST_CONNECTION_TIMEOUT_SECONDS,
                 None))
    request_id: server_common.RequestId[int] = server_common.get_request_id(
        response)
    if preload_content:
        # Log request is idempotent when tail is 0, thus can resume previous
        # streaming point on retry.
        return stream_response(request_id=request_id,
                               response=response,
                               output_stream=output_stream,
                               resumable=(tail == 0))
    else:
        return rich_utils.decode_rich_status(response)


@usage_lib.entrypoint
@server_common.check_server_healthy_or_start
@versions.minimal_api_version(17)
@annotations.client_api
@rest.retry_transient_errors()
def tail_provision_logs(cluster_name: str,
                        worker: Optional[int] = None,
                        follow: bool = True,
                        tail: int = 0,
                        output_stream: Optional['io.TextIOBase'] = None) -> int:
    """Tails the provisioning logs (provision.log) for a cluster.

    Args:
        cluster_name: name of the cluster.
        worker: worker id in multi-node cluster.
             If None, stream the logs of the head node.
        follow: follow the logs.
        tail: lines from end to tail.
        output_stream: optional stream to write logs.
    Returns:
        Exit code 0 on streaming success; raises on HTTP error.
    """
    body = payloads.ProvisionLogsBody(cluster_name=cluster_name)

    if worker is not None:
        remote_api_version = versions.get_remote_api_version()
        if remote_api_version is not None and remote_api_version >= 21:
            if worker < 1:
                raise ValueError('Worker must be a positive integer.')
            body.worker = worker
        else:
            raise exceptions.APINotSupportedError(
                'Worker node provision logs are not supported in your API '
                'server. Please upgrade to a newer API server to use it.')
    params = {
        'follow': str(follow).lower(),
        'tail': tail,
    }

    response = server_common.make_authenticated_request(
        'POST',
        '/provision_logs',
        json=json.loads(body.model_dump_json()),
        params=params,
        stream=True,
        timeout=(client_common.API_SERVER_REQUEST_CONNECTION_TIMEOUT_SECONDS,
                 None))
    # Check for HTTP errors before streaming the response
    if response.status_code != 200:
        with ux_utils.print_exception_no_traceback():
            raise exceptions.CommandError(response.status_code,
                                          'tail_provision_logs',
                                          'Failed to stream provision logs',
                                          response.text)

    # Log request is idempotent when tail is 0, thus can resume previous
    # streaming point on retry.
    # request_id=None here because /provision_logs does not create an async
    # request. Instead, it streams a plain file from the server. This does NOT
    # violate the stream_response doc warning about None in multi-user
    # environments: we are not asking stream_response to select "the latest
    # request". We already have the HTTP response to stream; request_id=None
    # merely disables the follow-up GET. It is also necessary for --no-follow
    # to return cleanly after printing the tailed lines. If we provided a
    # non-None request_id here, the get(request_id) in stream_response(
    # would fail since /provision_logs does not create a request record.
    # By virtue of this, we set get_result to False to block get() from
    # running.
    stream_response(request_id=None,
                    response=response,
                    output_stream=output_stream,
                    resumable=(tail == 0),
                    get_result=False)
    return 0


@usage_lib.entrypoint
@server_common.check_server_healthy_or_start
@versions.minimal_api_version(52)
@annotations.client_api
def tail_hook_logs(cluster_name: str,
                   event: Optional[str] = None,
                   follow: bool = True,
                   tail: int = 0) -> int:
    """Tails a per-event lifecycle-hook log on the cluster.

    Args:
        cluster_name: name of the cluster.
        event: one of ``stop``, ``preemption``, ``down``. When None,
            auto-selects whichever log exists on the cluster.
        follow: whether to follow the logs.
        tail: number of lines to display from the end of the log file.

    Returns:
        Exit code 0 on streaming success; non-zero on failure.
    """
    body = payloads.HookLogsBody(cluster_name=cluster_name,
                                 event=event,
                                 follow=follow,
                                 tail=tail)
    response = server_common.make_authenticated_request(
        'POST', '/hook_logs', json=json.loads(body.model_dump_json()))
    request_id: server_common.RequestId[int] = server_common.get_request_id(
        response)
    return stream_and_get(request_id)


# TODO(zpoint): drop the tail_autostop_logs deprecation alias after
# v0.15.0. Replacement: tail_hook_logs(cluster_name, event='stop', ...).
def tail_autostop_logs(cluster_name: str,
                       follow: bool = True,
                       tail: int = 0) -> int:
    """[DEPRECATED] Master-era alias for tail_hook_logs(event='stop').

    The autostop event was renamed to ``stop`` in the generalized
    lifecycle-hooks framework. This shim emits a one-line stderr
    deprecation warning and delegates to :func:`tail_hook_logs` so
    master-version code keeps working through the v0.15.0 grace window.
    """
    sys.stderr.write(hooks_deprecation.TAIL_AUTOSTOP_LOGS_SDK)
    return tail_hook_logs(cluster_name=cluster_name,
                          event='stop',
                          follow=follow,
                          tail=tail)


@usage_lib.entrypoint
@server_common.check_server_healthy_or_start
@annotations.client_api
def download_logs(cluster_name: str,
                  job_ids: Optional[List[str]]) -> Dict[str, str]:
    """Downloads the logs of jobs.

    Args:
        cluster_name: (str) name of the cluster.
        job_ids: (List[str]) job ids.

    Returns:
        The request ID of the download_logs request.

    Request Returns:
        job_log_paths (Dict[str, str]): a mapping of job_id to local log path.

    Request Raises:
        sky.exceptions.ClusterDoesNotExist: if the cluster does not exist.
        sky.exceptions.ClusterNotUpError: if the cluster is not UP.
        sky.exceptions.NotSupportedError: if the cluster is not based on
          CloudVmRayBackend.
        sky.exceptions.ClusterOwnerIdentityMismatchError: if the current user is
          not the same as the user who created the cluster.
        sky.exceptions.CloudUserIdentityError: if we fail to get the current
          user identity.
    """
    body = payloads.ClusterJobsDownloadLogsBody(
        cluster_name=cluster_name,
        job_ids=job_ids,
    )
    response = server_common.make_authenticated_request(
        'POST', '/download_logs', json=json.loads(body.model_dump_json()))
    request_id: server_common.RequestId[Dict[
        str, str]] = server_common.get_request_id(response)
    job_id_remote_path_dict = stream_and_get(request_id)
    remote2local_path_dict = client_common.download_logs_from_api_server(
        job_id_remote_path_dict.values())
    return {
        job_id: remote2local_path_dict[remote_path]
        for job_id, remote_path in job_id_remote_path_dict.items()
    }


@usage_lib.entrypoint
@server_common.check_server_healthy_or_start
@annotations.client_api
def start(
    cluster_name: str,
    idle_minutes_to_autostop: Optional[int] = None,
    wait_for: Optional[autostop_lib.AutostopWaitFor] = None,
    retry_until_up: bool = False,
    down: bool = False,  # pylint: disable=redefined-outer-name
    force: bool = False,
) -> server_common.RequestId['backends.CloudVmRayResourceHandle']:
    """Restart a cluster.

    If a cluster is previously stopped (status is STOPPED) or failed in
    provisioning/runtime installation (status is INIT), this function will
    attempt to start the cluster.  In the latter case, provisioning and runtime
    installation will be retried.

    Auto-failover provisioning is not used when restarting a stopped
    cluster. It will be started on the same cloud, region, and zone that were
    chosen before.

    If a cluster is already in the UP status, this function has no effect.

    Args:
        cluster_name: name of the cluster to start.
        idle_minutes_to_autostop: automatically stop the cluster after this
            many minute of idleness, i.e., no running or pending jobs in the
            cluster's job queue. Idleness gets reset whenever setting-up/
            running/pending jobs are found in the job queue. Setting this
            flag is equivalent to running ``sky.launch()`` and then
            ``sky.autostop(idle_minutes=<minutes>)``. If not set, the
            cluster will not be autostopped.
        wait_for: determines the condition for resetting the idleness timer.
            This option works in conjunction with ``idle_minutes_to_autostop``.
            Choices:

            1. "jobs_and_ssh" (default) - Wait for in-progress jobs and SSH
               connections to finish.
            2. "jobs" - Only wait for in-progress jobs.
            3. "none" - Wait for nothing; autostop right after
               ``idle_minutes_to_autostop``.
        retry_until_up: whether to retry launching the cluster until it is
            up.
        down: Autodown the cluster: tear down the cluster after specified
            minutes of idle time after all jobs finish (successfully or
            abnormally). Requires ``idle_minutes_to_autostop`` to be set.
        force: whether to force start the cluster even if it is already up.
            Useful for upgrading SkyPilot runtime.

    Returns:
        The request ID of the start request.

    Request Returns:
        None

    Request Raises:
        ValueError: argument values are invalid: (1) if ``down`` is set to True
            but ``idle_minutes_to_autostop`` is None; (2) if the specified
            cluster is the managed jobs controller, and either
            ``idle_minutes_to_autostop`` is not None or ``down`` is True (omit
            them to use the default autostop settings).
        sky.exceptions.ClusterDoesNotExist: the specified cluster does not
            exist.
        sky.exceptions.NotSupportedError: if the cluster to restart was
            launched using a non-default backend that does not support this
            operation.
        sky.exceptions.ClusterOwnerIdentitiesMismatchError: if the cluster to
            restart was launched by a different user.
    """
    remote_api_version = versions.get_remote_api_version()
    if wait_for is not None and (remote_api_version is None or
                                 remote_api_version < 13):
        logger.warning('wait_for is not supported in your API server. '
                       'Please upgrade to a newer API server to use it.')

    body = payloads.StartBody(
        cluster_name=cluster_name,
        idle_minutes_to_autostop=idle_minutes_to_autostop,
        wait_for=wait_for,
        retry_until_up=retry_until_up,
        down=down,
        force=force,
    )
    response = server_common.make_authenticated_request(
        'POST', '/start', json=json.loads(body.model_dump_json()), timeout=5)
    return server_common.get_request_id(response)


@usage_lib.entrypoint
@server_common.check_server_healthy_or_start
@annotations.client_api
def down(
    cluster_name: str,
    purge: bool = False,
    graceful: bool = False,
    graceful_timeout: Optional[int] = None,
) -> server_common.RequestId[None]:
    """Tears down a cluster.

    Tearing down a cluster will delete all associated resources (all billing
    stops), and any data on the attached disks will be lost.  Accelerators
    (e.g., TPUs) that are part of the cluster will be deleted too.

    Args:
        cluster_name: name of the cluster to down.
        purge: (Advanced) Forcefully remove the cluster from SkyPilot's cluster
            table, even if the actual cluster termination failed on the cloud.
            WARNING: This flag should only be set sparingly in certain manual
            troubleshooting scenarios; with it set, it is the user's
            responsibility to ensure there are no leaked instances and related
            resources.
        graceful: Cancel the user's task but block until MOUNT_CACHED data is
            fully uploaded. This helps with preserving user data integrity.
        graceful_timeout: If not None, sets a timeout for the graceful option
            above (in seconds).

    Returns:
        The request ID of the down request.

    Request Returns:
        None

    Request Raises:
        sky.exceptions.ClusterDoesNotExist: the specified cluster does not
            exist.
        RuntimeError: failed to tear down the cluster.
        sky.exceptions.NotSupportedError: the specified cluster is the managed
            jobs controller.

    """
    version = versions.get_remote_api_version()
    if graceful and version is not None and version < 32:
        logger.warning('`--graceful` is ignored because the server does '
                       'not support it yet.')
    body = payloads.StopOrDownBody(
        cluster_name=cluster_name,
        purge=purge,
        graceful=graceful,
        graceful_timeout=graceful_timeout,
    )
    response = server_common.make_authenticated_request(
        'POST', '/down', json=json.loads(body.model_dump_json()), timeout=5)
    return server_common.get_request_id(response)


@usage_lib.entrypoint
@server_common.check_server_healthy_or_start
@annotations.client_api
def stop(
    cluster_name: str,
    purge: bool = False,
    graceful: bool = False,
    graceful_timeout: Optional[int] = None,
) -> server_common.RequestId[None]:
    """Stops a cluster.

    Data on attached disks is not lost when a cluster is stopped.  Billing for
    the instances will stop, while the disks will still be charged.  Those
    disks will be reattached when restarting the cluster.

    Currently, spot instance clusters cannot be stopped (except for GCP, which
    does allow disk contents to be preserved when stopping spot VMs).

    Args:
        cluster_name: name of the cluster to stop.
        purge: (Advanced) Forcefully mark the cluster as stopped in SkyPilot's
            cluster table, even if the actual cluster stop operation failed on
            the cloud. WARNING: This flag should only be set sparingly in
            certain manual troubleshooting scenarios; with it set, it is the
            user's responsibility to ensure there are no leaked instances and
            related resources.

    Returns:
        The request ID of the stop request.

    Request Returns:
        None

    Request Raises:
        sky.exceptions.ClusterDoesNotExist: the specified cluster does not
            exist.
        RuntimeError: failed to stop the cluster.
        sky.exceptions.NotSupportedError: if the specified cluster is a spot
            cluster, or a TPU VM Pod cluster, or the managed jobs controller.

    """
    version = versions.get_remote_api_version()
    if graceful and version is not None and version < 32:
        logger.warning('`--graceful` is ignored because the server does '
                       'not support it yet.')
    body = payloads.StopOrDownBody(
        cluster_name=cluster_name,
        purge=purge,
        graceful=graceful,
        graceful_timeout=graceful_timeout,
    )
    response = server_common.make_authenticated_request(
        'POST', '/stop', json=json.loads(body.model_dump_json()), timeout=5)
    return server_common.get_request_id(response)


@usage_lib.entrypoint
@server_common.check_server_healthy_or_start
@annotations.client_api
def autostop(
    cluster_name: str,
    idle_minutes: int,
    wait_for: Optional[autostop_lib.AutostopWaitFor] = None,
    down: bool = False,  # pylint: disable=redefined-outer-name
    hook: Optional[str] = None,
    hook_timeout: Optional[int] = None,
) -> server_common.RequestId[None]:
    """Schedules an autostop/autodown for a cluster.

    Autostop/autodown will automatically stop or teardown a cluster when it
    becomes idle for a specified duration.  Idleness means there are no
    in-progress (pending/running) jobs in a cluster's job queue.

    Idleness time of a cluster is reset to zero, whenever:

    - A job is submitted (``sky.launch()`` or ``sky.exec()``).

    - The cluster has restarted.

    - An autostop is set when there is no active setting. (Namely, either
      there's never any autostop setting set, or the previous autostop setting
      was canceled.) This is useful for restarting the autostop timer.

    Example: say a cluster without any autostop set has been idle for 1 hour,
    then an autostop of 30 minutes is set. The cluster will not be immediately
    autostopped. Instead, the idleness timer only starts counting after the
    autostop setting was set.

    When multiple autostop settings are specified for the same cluster, the
    last setting takes precedence.

    Args:
        cluster_name: name of the cluster.
        idle_minutes: the number of minutes of idleness (no pending/running
            jobs) after which the cluster will be stopped automatically. Setting
            to a negative number cancels any autostop/autodown setting.
        wait_for: determines the condition for resetting the idleness timer.
            This option works in conjunction with ``idle_minutes``.
            Choices:

            1. "jobs_and_ssh" (default) - Wait for in-progress jobs and SSH
               connections to finish.
            2. "jobs" - Only wait for in-progress jobs.
            3. "none" - Wait for nothing; autostop right after ``idle_minutes``.
        down: if true, use autodown (tear down the cluster; non-restartable),
            rather than autostop (restartable).
        hook: optional script to execute on the remote cluster before autostop.
            The script runs before the cluster is stopped or torn down. If the
            hook fails, autostop will still proceed but a warning will be
            logged.
        hook_timeout: timeout in seconds for hook execution. If None, uses
            DEFAULT_HOOK_TIMEOUT_SECONDS (3600 = 1 hour). The hook will
            be terminated if it exceeds this timeout.

    Returns:
        The request ID of the autostop request.

    Request Returns:
        None

    Request Raises:
        ValueError: if arguments are invalid.
        sky.exceptions.ClusterDoesNotExist: if the cluster does not exist.
        sky.exceptions.ClusterNotUpError: if the cluster is not UP.
        sky.exceptions.NotSupportedError: if the cluster is not based on
            CloudVmRayBackend or the cluster is TPU VM Pod.
        sky.exceptions.ClusterOwnerIdentityMismatchError: if the current user is
            not the same as the user who created the cluster.
        sky.exceptions.CloudUserIdentityError: if we fail to get the current
            user identity.
    """
    if hook_timeout is not None and hook is None:
        raise ValueError('hook_timeout can only be set if hook is set.')

    remote_api_version = versions.get_remote_api_version()
    if wait_for is not None and (remote_api_version is None or
                                 remote_api_version < 13):
        logger.warning('wait_for is not supported in your API server. '
                       'Please upgrade to a newer API server to use it.')

    # Hook support requires API version 28 or higher
    if hook is not None and (remote_api_version is None or
                             remote_api_version < 28):
        logger.warning('Autostop hook is not supported in your API server. '
                       'Please upgrade to a newer API server to use it.')

    body = payloads.AutostopBody(
        cluster_name=cluster_name,
        idle_minutes=idle_minutes,
        wait_for=wait_for,
        down=down,
        hook=hook,
        hook_timeout=hook_timeout,
    )
    response = server_common.make_authenticated_request(
        'POST', '/autostop', json=json.loads(body.model_dump_json()), timeout=5)
    return server_common.get_request_id(response)


@usage_lib.entrypoint
@server_common.check_server_healthy_or_start
@annotations.client_api
def queue(
    cluster_name: str,
    skip_finished: bool = False,
    all_users: bool = False
) -> server_common.RequestId[List[responses.ClusterJobRecord]]:
    """Gets the job queue of a cluster.

    Args:
        cluster_name: name of the cluster.
        skip_finished: if True, skip finished jobs.
        all_users: if True, return jobs from all users.


    Returns:
        The request ID of the queue request.

    Request Returns:
        job_records (List[responses.ClusterJobRecord]): A list of job records
            for each job in the queue.

            .. code-block:: python

                [
                    {
                        'job_id': (int) job id,
                        'job_name': (str) job name,
                        'username': (str) username,
                        'user_hash': (str) user hash,
                        'submitted_at': (int) timestamp of submitted,
                        'start_at': (int) timestamp of started,
                        'end_at': (int) timestamp of ended,
                        'resources': (str) resources,
                        'status': (job_lib.JobStatus) job status,
                        'log_path': (str) log path,
                    }
                ]

    Request Raises:
        sky.exceptions.ClusterDoesNotExist: if the cluster does not exist.
        sky.exceptions.ClusterNotUpError: if the cluster is not UP.
        sky.exceptions.NotSupportedError: if the cluster is not based on
            ``CloudVmRayBackend``.
        sky.exceptions.ClusterOwnerIdentityMismatchError: if the current user is
            not the same as the user who created the cluster.
        sky.exceptions.CloudUserIdentityError: if we fail to get the current
            user identity.
        sky.exceptions.CommandError: if failed to get the job queue with ssh.
    """
    body = payloads.QueueBody(
        cluster_name=cluster_name,
        skip_finished=skip_finished,
        all_users=all_users,
    )
    response = server_common.make_authenticated_request(
        'POST', '/queue', json=json.loads(body.model_dump_json()))
    return server_common.get_request_id(response)


@usage_lib.entrypoint
@server_common.check_server_healthy_or_start
@versions.minimal_api_version(67)
@annotations.client_api
def cluster_job_spec(
        cluster_name: str,
        job_id: int) -> server_common.RequestId[Optional[Dict[str, Any]]]:
    """Gets the task YAML and entrypoint a cluster job was submitted with.

    Args:
        cluster_name: name of the cluster.
        job_id: id of the job on the cluster.

    Returns:
        The request ID of the cluster job spec request.

    Request Returns:
        spec (Optional[Dict[str, Any]]): None if the cluster does not exist or
            the job's spec was not recorded (e.g. it was submitted by an older
            API server version), otherwise:

            .. code-block:: python

                {
                    'task_yaml': (str) the task YAML, with secrets redacted,
                    'entrypoint': (str) the command that submitted the job,
                }
    """
    body = payloads.ClusterJobSpecBody(cluster_name=cluster_name, job_id=job_id)
    response = server_common.make_authenticated_request(
        'POST',
        '/cluster_job_spec',
        json=json.loads(body.model_dump_json()),
        sync_call=True)
    return server_common.get_request_id(response)


@usage_lib.entrypoint
@server_common.check_server_healthy_or_start
@annotations.client_api
def job_status(
    cluster_name: str,
    job_ids: Optional[List[int]] = None
) -> server_common.RequestId[Dict[Optional[int],
                                  Optional['job_lib.JobStatus']]]:
    """Gets the status of jobs on a cluster.

    Args:
        cluster_name: name of the cluster.
        job_ids: job ids. If None, get the status of the last job.

    Returns:
        The request ID of the job status request.

    Request Returns:
        job_statuses (Dict[Optional[int], Optional[job_lib.JobStatus]]): A
            mapping of job_id to job statuses. The status will be None if the
            job does not exist. If job_ids is None and there is no job on the
            cluster, it will return {None: None}.

    Request Raises:
        sky.exceptions.ClusterDoesNotExist: if the cluster does not exist.
        sky.exceptions.ClusterNotUpError: if the cluster is not UP.
        sky.exceptions.NotSupportedError: if the cluster is not based on
            ``CloudVmRayBackend``.
        sky.exceptions.ClusterOwnerIdentityMismatchError: if the current user is
            not the same as the user who created the cluster.
        sky.exceptions.CloudUserIdentityError: if we fail to get the current
            user identity.
    """
    # TODO: merge this into the queue endpoint, i.e., let the queue endpoint
    # take job_ids to filter the returned jobs.
    body = payloads.JobStatusBody(
        cluster_name=cluster_name,
        job_ids=job_ids,
    )
    response = server_common.make_authenticated_request(
        'POST', '/job_status', json=json.loads(body.model_dump_json()))
    return server_common.get_request_id(response)


@usage_lib.entrypoint
@server_common.check_server_healthy_or_start
@annotations.client_api
def cancel(
    cluster_name: str,
    all: bool = False,  # pylint: disable=redefined-builtin
    all_users: bool = False,
    job_ids: Optional[List[int]] = None,
    # pylint: disable=invalid-name
    _try_cancel_if_cluster_is_init: bool = False
) -> server_common.RequestId[None]:
    """Cancels jobs on a cluster.

    Args:
        cluster_name: name of the cluster.
        all: if True, cancel all jobs.
        all_users: if True, cancel all jobs from all users.
        job_ids: a list of job IDs to cancel.
        _try_cancel_if_cluster_is_init: (bool) whether to try cancelling the job
            even if the cluster is not UP, but the head node is still alive.
            This is used by the jobs controller to cancel the job when the
            worker node is preempted in the spot cluster.

    Returns:
        The request ID of the cancel request.

    Request Returns:
        None

    Request Raises:
        ValueError: if arguments are invalid.
        sky.exceptions.ClusterDoesNotExist: if the cluster does not exist.
        sky.exceptions.ClusterNotUpError: if the cluster is not UP.
        sky.exceptions.NotSupportedError: if the specified cluster is a
            controller that does not support this operation.
        sky.exceptions.ClusterOwnerIdentityMismatchError: if the current user is
            not the same as the user who created the cluster.
        sky.exceptions.CloudUserIdentityError: if we fail to get the current
            user identity.

    """
    body = payloads.CancelBody(
        cluster_name=cluster_name,
        all=all,
        all_users=all_users,
        job_ids=job_ids,
        try_cancel_if_cluster_is_init=_try_cancel_if_cluster_is_init,
    )
    response = server_common.make_authenticated_request(
        'POST', '/cancel', json=json.loads(body.model_dump_json()))
    return server_common.get_request_id(response)


@usage_lib.entrypoint
@server_common.check_server_healthy_or_start
@annotations.client_api
def status(
    cluster_names: Optional[List[str]] = None,
    refresh: common.StatusRefreshMode = common.StatusRefreshMode.NONE,
    all_users: bool = False,
    *,
    _include_credentials: bool = False,
    _summary_response: bool = False,
) -> server_common.RequestId[List[responses.StatusResponse]]:
    """Gets cluster statuses.

    If cluster_names is given, return those clusters. Otherwise, return all
    clusters.

    Each cluster can have one of the following statuses:

    - ``INIT``: The cluster may be live or down. It can happen in the following
      cases:

      - Ongoing provisioning or runtime setup. (A ``sky.launch()`` has started
        but has not completed.)
      - Or, the cluster is in an abnormal state, e.g., some cluster nodes are
        down, or the SkyPilot runtime is unhealthy. (To recover the cluster,
        try ``sky launch`` again on it.)

    - ``UP``: Provisioning and runtime setup have succeeded and the cluster is
      live.  (The most recent ``sky.launch()`` has completed successfully.)

    - ``STOPPED``: The cluster is stopped and the storage is persisted. Use
      ``sky.start()`` to restart the cluster.

    Autostop column:

    - The autostop column indicates how long the cluster will be autostopped
      after minutes of idling (no jobs running). If ``to_down`` is True, the
      cluster will be autodowned, rather than autostopped.

    Getting up-to-date cluster statuses:

    - In normal cases where clusters are entirely managed by SkyPilot (i.e., no
      manual operations in cloud consoles) and no autostopping is used, the
      table returned by this command will accurately reflect the cluster
      statuses.

    - In cases where the clusters are changed outside of SkyPilot (e.g., manual
      operations in cloud consoles; unmanaged spot clusters getting preempted)
      or for autostop-enabled clusters, use ``refresh=True`` to query the
      latest cluster statuses from the cloud providers.

    Args:
        cluster_names: a list of cluster names to query. If not
            provided, all clusters will be queried.
        refresh: whether to query the latest cluster statuses from the cloud
            provider(s).
        all_users: whether to include all users' clusters. By default, only
            the current user's clusters are included.
        _include_credentials: (internal) whether to include cluster ssh
            credentials in the response (default: False).

    Returns:
        The request ID of the status request.

    Request Returns:
        cluster_records (List[Dict[str, Any]]): A list of dicts, with each dict
          containing the information of a cluster. If a cluster is found to be
          terminated or not found, it will be omitted from the returned list.

          .. code-block:: python

            {
              'name': (str) cluster name,
              'launched_at': (int) timestamp of last launch on this cluster,
              'handle': (ResourceHandle) an internal handle to the cluster,
              'last_use': (str) the last command/entrypoint that affected this
              cluster,
              'status': (sky.ClusterStatus) cluster status,
              'autostop': (int) idle time before autostop,
              'to_down': (bool) whether autodown is used instead of autostop,
              'metadata': (dict) metadata of the cluster,
              'user_hash': (str) user hash of the cluster owner,
              'user_name': (str) user name of the cluster owner,
              'resources_str': (str) the resource string representation of the
                cluster,
            }

    """
    # TODO(zhwu): this does not stream the logs output by logger back to the
    # user, due to the rich progress implementation.
    body = payloads.StatusBody(
        cluster_names=cluster_names,
        refresh=refresh,
        all_users=all_users,
        include_credentials=_include_credentials,
        summary_response=_summary_response,
    )
    page_size = None
    if refresh == common.StatusRefreshMode.NONE:
        page_size = client_common.sync_page_size(
            None, server_constants.MIN_LIST_CURSOR_API_VERSION)
    if (page_size is not None and cluster_names and
            len(cluster_names) <= page_size and
            not any(ux_utils.is_glob_pattern(name) for name in cluster_names)):
        # One page holds every named cluster.
        return _send_status(body.model_copy(update={'limit': page_size}))
    if page_size is not None:

        def send(after: Optional[Tuple[int, str]],
                 size: int) -> server_common.RequestId:
            launched_at, name = after if after is not None else (None, None)
            return _send_status(
                body.model_copy(
                    update={
                        'limit': size,
                        'after_launched_at': launched_at,
                        'after_name': name
                    }))

        def cursor_of(row: Dict[str, Any]) -> Tuple[int, str]:
            return row.get('launched_at') or 0, row['name']

        paged_request_id = client_common.fetch_list_in_pages(
            send, page_size, cursor_of, lambda row: row['name'])
        if paged_request_id is not None:
            return paged_request_id
    return _send_status(body)


def _send_status(
    body: payloads.StatusBody
) -> server_common.RequestId[List[responses.StatusResponse]]:
    response = server_common.make_authenticated_request(
        'POST',
        '/status',
        json=json.loads(body.model_dump_json()),
        sync_call=True)
    return server_common.get_request_id(response)


@usage_lib.entrypoint
@server_common.check_server_healthy_or_start
@annotations.client_api
def endpoints(
    cluster: str,
    port: Optional[Union[int, str]] = None
) -> server_common.RequestId[Dict[int, str]]:
    """Gets the endpoint for a given cluster and port number (endpoint).

    Example:
        .. code-block:: python

            import sky
            request_id = sky.endpoints('test-cluster')
            sky.get(request_id)


    Args:
        cluster: The name of the cluster.
        port: The port number to get the endpoint for. If None, endpoints
            for all ports are returned.

    Returns:
        The request ID of the endpoints request.

    Request Returns:
        A dictionary of port numbers to endpoints.
        If port is None, the dictionary contains all
            ports:endpoints exposed on the cluster.

    Request Raises:
        ValueError: if the cluster is not UP or the endpoint is not exposed.
        RuntimeError: if the cluster has no ports to be exposed or no endpoints
            are exposed yet.
    """
    body = payloads.EndpointsBody(
        cluster=cluster,
        port=port,
    )
    response = server_common.make_authenticated_request(
        'POST', '/endpoints', json=json.loads(body.model_dump_json()))
    return server_common.get_request_id(response)


@usage_lib.entrypoint
@server_common.check_server_healthy_or_start
@annotations.client_api
def cost_report(
    days: Optional[int] = None
) -> server_common.RequestId[List[Dict[str, Any]]]:  # pylint: disable=redefined-builtin
    """Gets all cluster cost reports, including those that have been downed.

    The estimated cost column indicates price for the cluster based on the type
    of resources being used and the duration of use up until the call to
    status. This means if the cluster is UP, successive calls to report will
    show increasing price. The estimated cost is calculated based on the local
    cache of the cluster status, and may not be accurate for the cluster with
    autostop/use_spot set or terminated/stopped on the cloud console.

    Args:
        days: The number of days to get the cost report for. If not provided,
            the default is 30 days.

    Returns:
        The request ID of the cost report request.

    Request Returns:
        cluster_cost_records (List[Dict[str, Any]]): A list of dicts, with each
          dict containing the cost information of a cluster.

          .. code-block:: python

            {
              'name': (str) cluster name,
              'launched_at': (int) timestamp of last launch on this cluster,
              'duration': (int) total seconds that cluster was up and running,
              'last_use': (str) the last command/entrypoint that affected this
              'num_nodes': (int) number of nodes launched for cluster,
              'resources': (resources.Resources) type of resource launched,
              'cluster_hash': (str) unique hash identifying cluster,
              'usage_intervals': (List[Tuple[int, int]]) cluster usage times,
              'total_cost': (float) cost given resources and usage intervals,
            }
    """
    body = payloads.CostReportBody(days=days)
    response = server_common.make_authenticated_request(
        'POST', '/cost_report', json=json.loads(body.model_dump_json()))
    return server_common.get_request_id(response)


# === Storage APIs ===
@usage_lib.entrypoint
@server_common.check_server_healthy_or_start
@annotations.client_api
def storage_ls() -> server_common.RequestId[List[responses.StorageRecord]]:
    """Gets the storages.

    Returns:
        The request ID of the storage list request.

    Request Returns:
        storage_records (List[responses.StorageRecord]):
            A list of storage records.
    """
    page_size = client_common.sync_page_size(
        None, server_constants.MIN_LIST_CURSOR_API_VERSION)
    if page_size is not None:

        def send(after_name: Optional[str],
                 size: int) -> server_common.RequestId:
            params: Dict[str, Union[int, str]] = {'limit': size}
            if after_name is not None:
                params['after_name'] = after_name
            response = server_common.make_authenticated_request('GET',
                                                                '/storage/ls',
                                                                params=params,
                                                                sync_call=True)
            return server_common.get_request_id(response)

        paged_request_id = client_common.fetch_list_in_pages(
            send, page_size, lambda row: row['name'], lambda row: row['name'])
        if paged_request_id is not None:
            return paged_request_id
    response = server_common.make_authenticated_request('GET', '/storage/ls')
    return server_common.get_request_id(response)


@usage_lib.entrypoint
@server_common.check_server_healthy_or_start
@annotations.client_api
def storage_delete(name: str) -> server_common.RequestId[None]:
    """Deletes a storage.

    Args:
        name: The name of the storage to delete.

    Returns:
        The request ID of the storage delete request.

    Request Returns:
        None

    Request Raises:
        ValueError: If the storage does not exist.
    """
    body = payloads.StorageBody(name=name)
    response = server_common.make_authenticated_request(
        'POST', '/storage/delete', json=json.loads(body.model_dump_json()))
    return server_common.get_request_id(response)


# === Kubernetes ===


@usage_lib.entrypoint
@server_common.check_server_healthy_or_start
@annotations.client_api
def local_up(gpus: bool,
             name: Optional[str] = None,
             port_start: Optional[int] = None,
             num_nodes: int = 1) -> server_common.RequestId[None]:
    """Launches a Kubernetes cluster on local machines.

    Returns:
        request_id: The request ID of the local up request.
    """
    # We do not allow local up when the API server is running remotely since it
    # will modify the kubeconfig.
    # TODO: move this check to server.
    if not server_common.is_api_server_local():
        with ux_utils.print_exception_no_traceback():
            raise ValueError('`sky local up` is only supported when '
                             'running SkyPilot locally.')

    body = payloads.LocalUpBody(gpus=gpus,
                                name=name,
                                port_start=port_start,
                                num_nodes=num_nodes)
    response = server_common.make_authenticated_request(
        'POST', '/local_up', json=json.loads(body.model_dump_json()))
    return server_common.get_request_id(response)


@usage_lib.entrypoint
@server_common.check_server_healthy_or_start
@annotations.client_api
def local_down(name: Optional[str]) -> server_common.RequestId[None]:
    """Tears down the Kubernetes cluster started by local_up."""
    # We do not allow local up when the API server is running remotely since it
    # will modify the kubeconfig.
    # TODO: move this check to remote server.
    if not server_common.is_api_server_local():
        with ux_utils.print_exception_no_traceback():
            raise ValueError('`sky local down` is only supported when running '
                             'SkyPilot locally.')

    body = payloads.LocalDownBody(name=name)
    response = server_common.make_authenticated_request(
        'POST', '/local_down', json=json.loads(body.model_dump_json()))
    return server_common.get_request_id(response)


def _update_remote_ssh_node_pools(file: str,
                                  infra: Optional[str] = None) -> None:
    """Update the SSH node pools on the remote server.

    This function will also upload the local SSH key to the remote server, and
    replace the file path to the remote SSH key file path.

    Args:
        file: The path to the local SSH node pools config file.
        infra: The name of the cluster configuration in the local SSH node
            pools config file. If None, all clusters in the file are updated.
    """
    file = os.path.expanduser(file)
    if not os.path.exists(file):
        with ux_utils.print_exception_no_traceback():
            raise ValueError(
                f'SSH Node Pool config file {file} does not exist. '
                'Please check if the file exists and the path is correct.')
    config = ssh_utils.load_ssh_targets(file)
    config = ssh_utils.get_cluster_config(config, infra)
    pools_config = {}
    for name, pool_config in config.items():
        hosts_info = ssh_utils.prepare_hosts_info(
            name, pool_config, upload_ssh_key_func=_upload_ssh_key_and_wait)
        pools_config[name] = {'hosts': hosts_info}
    server_common.make_authenticated_request('POST',
                                             '/ssh_node_pools',
                                             json=pools_config)


def _upload_ssh_key_and_wait(key_name: str, key_file_path: str) -> str:
    """Upload the SSH key to the remote server and wait for the key to be
    uploaded.

    Args:
        key_name: The name of the SSH key.
        key_file_path: The path to the local SSH key file.

    Returns:
        The path for the remote SSH key file on the API server.
    """
    if not os.path.exists(os.path.expanduser(key_file_path)):
        with ux_utils.print_exception_no_traceback():
            raise ValueError(f'SSH key file not found: {key_file_path}')

    with open(os.path.expanduser(key_file_path), 'rb') as key_file:
        response = server_common.make_authenticated_request(
            'POST',
            '/ssh_node_pools/keys',
            files={
                'key_file': (key_name, key_file, 'application/octet-stream')
            },
            data={'key_name': key_name},
            cookies=server_common.get_api_cookie_jar())

    return response.json()['key_path']


@usage_lib.entrypoint
@server_common.check_server_healthy_or_start
@annotations.client_api
def ssh_up(infra: Optional[str] = None,
           file: Optional[str] = None) -> server_common.RequestId[None]:
    """Deploys the SSH Node Pools defined in ~/.sky/ssh_targets.yaml.

    Args:
        infra: Name of the cluster configuration in ssh_targets.yaml.
            If None, the first cluster in the file is used.
        file: Name of the ssh node pool configuration file to use. If
            None, the default path, ~/.sky/ssh_node_pools.yaml is used.

    Returns:
        request_id: The request ID of the SSH cluster deployment request.
    """
    if file is not None:
        _update_remote_ssh_node_pools(file, infra)

    # Use SSH node pools router endpoint
    body = payloads.SSHUpBody(infra=infra, cleanup=False)
    if infra is not None:
        # Call the specific pool deployment endpoint
        response = server_common.make_authenticated_request(
            'POST', f'/ssh_node_pools/{infra}/deploy')
    else:
        # Call the general deployment endpoint
        response = server_common.make_authenticated_request(
            'POST',
            '/ssh_node_pools/deploy',
            json=json.loads(body.model_dump_json()))
    return server_common.get_request_id(response)


@usage_lib.entrypoint
@server_common.check_server_healthy_or_start
@annotations.client_api
def ssh_down(infra: Optional[str] = None) -> server_common.RequestId[None]:
    """Tears down a Kubernetes cluster on SSH targets.

    Args:
        infra: Name of the cluster configuration in ssh_targets.yaml.
            If None, the first cluster in the file is used.

    Returns:
        request_id: The request ID of the SSH cluster teardown request.
    """
    # Use SSH node pools router endpoint
    body = payloads.SSHUpBody(infra=infra, cleanup=True)
    if infra is not None:
        # Call the specific pool down endpoint
        response = server_common.make_authenticated_request(
            'POST', f'/ssh_node_pools/{infra}/down')
    else:
        # Call the general down endpoint
        response = server_common.make_authenticated_request(
            'POST',
            '/ssh_node_pools/down',
            json=json.loads(body.model_dump_json()))
    return server_common.get_request_id(response)


@usage_lib.entrypoint
@server_common.check_server_healthy_or_start
@annotations.client_api
def realtime_kubernetes_gpu_availability(
    context: Optional[str] = None,
    name_filter: Optional[str] = None,
    quantity_filter: Optional[int] = None,
    is_ssh: Optional[bool] = None
) -> server_common.RequestId[List[Tuple[
        str, List['models.RealtimeGpuAvailability']]]]:
    """Gets the real-time Kubernetes GPU availability.

    Returns:
        The request ID of the real-time Kubernetes GPU availability request.
    """
    body = payloads.RealtimeGpuAvailabilityRequestBody(
        context=context,
        name_filter=name_filter,
        quantity_filter=quantity_filter,
        is_ssh=is_ssh,
    )
    response = server_common.make_authenticated_request(
        'POST',
        '/realtime_kubernetes_gpu_availability',
        json=json.loads(body.model_dump_json()),
        sync_call=True)
    return server_common.get_request_id(response)


@usage_lib.entrypoint
@server_common.check_server_healthy_or_start
@annotations.client_api
def kubernetes_node_info(
    context: Optional[str] = None
) -> server_common.RequestId['models.KubernetesNodesInfo']:
    """Gets the resource information for all the nodes in the cluster.

    Currently only GPU resources are supported. The function returns the total
    number of GPUs available on the node and the number of free GPUs on the
    node.

    If the user does not have sufficient permissions to list pods in all
    namespaces, the function will return free GPUs as -1.

    Args:
        context: The Kubernetes context. If None, the default context is used.

    Returns:
        The request ID of the Kubernetes node info request.

    Request Returns:
        KubernetesNodesInfo: A model that contains the node info map and other
            information.
    """
    body = payloads.KubernetesNodeInfoRequestBody(context=context)
    response = server_common.make_authenticated_request(
        'POST',
        '/kubernetes_node_info',
        json=json.loads(body.model_dump_json()),
        sync_call=True)
    return server_common.get_request_id(response)


@usage_lib.entrypoint
@server_common.check_server_healthy_or_start
@annotations.client_api
def status_kubernetes() -> server_common.RequestId[
    Tuple[List['kubernetes_utils.KubernetesSkyPilotClusterInfoPayload'],
          List['kubernetes_utils.KubernetesSkyPilotClusterInfoPayload'],
          List[responses.ManagedJobRecord], Optional[str]]]:
    """[Experimental] Gets all SkyPilot clusters and jobs
    in the Kubernetes cluster.

    Managed jobs and services are also included in the clusters returned.
    The caller must parse the controllers to identify which clusters are run
    as managed jobs or services.

    Returns:
        The request ID of the status request.

    Request Returns:
        A tuple containing:
        - all_clusters: List of KubernetesSkyPilotClusterInfoPayload with info
            for all clusters, including managed jobs, services and controllers.
        - unmanaged_clusters: List of KubernetesSkyPilotClusterInfoPayload with
            info for all clusters excluding managed jobs and services.
            Controllers are included.
        - all_jobs: List of managed jobs from all controllers. Each entry is a
            dictionary job info, see jobs.queue_from_kubernetes_pod for details.
        - context: Kubernetes context used to fetch the cluster information.
    """
    response = server_common.make_authenticated_request('GET',
                                                        '/status_kubernetes')
    return server_common.get_request_id(response)


# === API request APIs ===
@usage_lib.entrypoint
@client_common.return_sync_call_result
@annotations.client_api
def get(request_id: server_common.RequestId[T]) -> T:
    """Waits for and gets the result of a request.

    This function will not check the server health since /api/get is typically
    not the first API call in an SDK session and checking the server health
    may cause GET /api/get being sent to a restarted API server.

    Args:
        request_id: The request ID of the request to get. May be a full request
            ID or a prefix.

    Returns:
        The ``Request Returns`` of the specified request. See the documentation
        of the specific requests above for more details.

    Raises:
        Exception: It raises the same exceptions as the specific requests,
            see ``Request Raises`` in the documentation of the specific requests
            above.
    """
    response = server_common.make_authenticated_request(
        'GET',
        f'/api/get?request_id={request_id}',
        retry=False,
        timeout=(client_common.API_SERVER_REQUEST_CONNECTION_TIMEOUT_SECONDS,
                 None))
    try:
        body = response.json()
    except ValueError:
        body = None
    return client_common.request_result(request_id, response.status_code, body,
                                        lambda: response.text)


@typing.overload
def stream_and_get(request_id: server_common.RequestId[T],
                   log_path: Optional[str] = None,
                   tail: Optional[int] = None,
                   follow: bool = True,
                   output_stream: Optional['io.TextIOBase'] = None,
                   relay_rich_status: bool = False) -> T:
    ...


@typing.overload
def stream_and_get(request_id: None = None,
                   log_path: Optional[str] = None,
                   tail: Optional[int] = None,
                   follow: bool = True,
                   output_stream: Optional['io.TextIOBase'] = None,
                   relay_rich_status: bool = False) -> None:
    ...


@usage_lib.entrypoint
@client_common.return_sync_call_result
@server_common.check_server_healthy_or_start
@annotations.client_api
@rest.retry_transient_errors()
def stream_and_get(
    request_id: Optional[server_common.RequestId[T]] = None,
    log_path: Optional[str] = None,
    tail: Optional[int] = None,
    follow: bool = True,
    output_stream: Optional['io.TextIOBase'] = None,
    relay_rich_status: bool = False,
) -> Optional[T]:
    """Streams the logs of a request or a log file and gets the final result.

    This will block until the request is finished. The request id can be a
    prefix of the full request id.

    Args:
        request_id: The request ID of the request to stream. May be a full
            request ID or a prefix.
            If None, the latest request submitted to the API server is streamed.
            Using None request_id is not recommended in multi-user environments.
        log_path: The path to the log file to stream.
        tail: The number of lines to show from the end of the logs.
            If None, show all logs.
        follow: Whether to follow the logs.
        output_stream: The output stream to write to. If None, print to the
            console.
        relay_rich_status: If True, forward encoded rich-status control payloads
            verbatim to the output instead of rendering a local spinner. Used by
            the managed jobs controller to preserve provisioning spinner codes
            in its per-job log. See
            :func:`sky.utils.rich_utils.decode_rich_status`.

    Returns:
        The ``Request Returns`` of the specified request. See the documentation
        of the specific requests above for more details.
        If follow is False, will always return None. See note on
        stream_response.

    Raises:
        Exception: It raises the same exceptions as the specific requests,
            see ``Request Raises`` in the documentation of the specific requests
            above.
    """
    params = {
        'request_id': request_id,
        'log_path': log_path,
        'tail': str(tail) if tail is not None else None,
        'follow': follow,
        'format': 'console',
    }
    response = server_common.make_authenticated_request(
        'GET',
        '/api/stream',
        params=params,
        retry=False,
        timeout=(client_common.API_SERVER_REQUEST_CONNECTION_TIMEOUT_SECONDS,
                 None),
        stream=True)
    if response.status_code in [404, 400]:
        # ``response`` is a streaming request; on some pooled connections the
        # small error body cannot be read back and raises a
        # ChunkedEncodingError. Read the detail defensively and fall back to a
        # status-based message so the user gets a clean error, not a traceback.
        detail = None
        try:
            detail = response.json().get('detail')
        except Exception:  # pylint: disable=broad-except
            pass
        if not detail:
            detail = ('the request or log path was not found or is not '
                      'accessible' if response.status_code == 404 else
                      'the request was invalid')
        with ux_utils.print_exception_no_traceback():
            raise exceptions.ClientError(f'Failed to stream logs: {detail}')
    stream_request_id: Optional[server_common.RequestId[
        T]] = server_common.get_stream_request_id(response)
    if request_id is not None and stream_request_id is not None:
        assert request_id == stream_request_id
    if request_id is None:
        request_id = stream_request_id
    elif response.status_code != 200:
        # TODO(syang): handle the case where the requestID is not provided
        # see https://github.com/skypilot-org/skypilot/issues/6549
        if request_id is None:
            return None
        return get(request_id)
    return stream_response(request_id,
                           response,
                           output_stream,
                           resumable=True,
                           get_result=follow,
                           relay_rich_status=relay_rich_status)


@usage_lib.entrypoint
@annotations.client_api
def api_cancel(request_ids: Optional[Union[server_common.RequestId[T],
                                           List[server_common.RequestId[T]],
                                           str, List[str]]] = None,
               all_users: bool = False,
               silent: bool = False) -> server_common.RequestId[List[str]]:
    """Aborts a request or all requests.

    With neither request_ids nor all_users, aborts all of the caller's own
    requests.

    Args:
        request_ids: The request ID(s) to abort. Can be a single string or a
            list of strings. On a server with per-user auth, an admin can
            abort any request by id and other users only their own; on a
            server without it, anyone can abort any request by id.
        all_users: Whether to abort all requests from all users. On a server
            with per-user auth, a non-admin aborts only their own. Cannot be
            combined with request_ids.
        silent: Whether to suppress the output.

    Returns:
        The request ID of the abort request itself.

    Request Returns:
        A list of request IDs that were cancelled.

    Raises:
        ValueError: If both request_ids and all_users are given.
    """
    echo = logger.info if not silent else logger.debug
    # Same rule as `sky api cancel`: ids name what to cancel, all_users means
    # every request, so asking for both is ambiguous.
    if request_ids is not None and all_users:
        raise ValueError('Can only specify one of request_ids or all_users.')
    user_id = None
    if not all_users:
        user_id = common_utils.get_user_hash()

    # Convert single request ID to list if needed
    if isinstance(request_ids, str):
        request_ids = [request_ids]

    body = payloads.RequestCancelBody(request_ids=request_ids, user_id=user_id)
    if all_users:
        echo('Cancelling all users\' requests...')
    elif request_ids is None:
        echo(f'Cancelling all requests for user {user_id!r}...')
    else:
        request_id_str = ', '.join(
            repr(request_id) for request_id in request_ids)
        plural = 's' if len(request_ids) > 1 else ''
        echo(f'Cancelling {len(request_ids)} request{plural}: '
             f'{request_id_str}...')

    response = server_common.make_authenticated_request(
        'POST',
        '/api/cancel',
        json=json.loads(body.model_dump_json()),
        timeout=5)
    return server_common.get_request_id(response)


def _cmdline_api_server_port(cmdline: List[str]) -> int:
    """Parses the port of an API server process from its command line.

    Falls back to the default port for servers started without an explicit
    --port argument (e.g., by an older SkyPilot version). Operates on the
    joined command line because some platforms (e.g., macOS) report the
    whole command line as a single element.
    """
    match = re.search(r'--port[= ](\d+)', ' '.join(cmdline))
    if match is not None:
        return int(match.group(1))
    return server_common.DEFAULT_SERVER_PORT


def _local_api_server_running(kill: bool = False) -> bool:
    """Checks if the local api server on the current port is running.

    Only considers server processes bound to the port this client is
    configured for, so that multiple API servers on one machine (e.g., dev
    servers on different ports) do not interfere with each other.
    """
    target_port = server_common.get_local_api_server_port()
    found = False
    for process in psutil.process_iter(attrs=['pid', 'cmdline']):
        cmdline = process.info['cmdline']
        if cmdline and server_common.API_SERVER_CMD in ' '.join(cmdline):
            if _cmdline_api_server_port(cmdline) != target_port:
                continue
            found = True
            if kill:
                subprocess_utils.kill_children_processes(
                    parent_pids=[process.pid], force=True)
            else:
                return True
    return found


@usage_lib.entrypoint
@annotations.client_api
def api_status(
    request_ids: Optional[List[Union[server_common.RequestId[T], str]]] = None,
    # pylint: disable=redefined-builtin
    all_status: bool = False,
    limit: Optional[int] = None,
    fields: Optional[List[str]] = None,
    cluster_name: Optional[str] = None,
) -> List[payloads.RequestPayload]:
    """Lists all requests.

    Args:
        request_ids: The prefixes of the request IDs of the requests to query.
            If None, all requests are queried.
        all_status: Whether to list all finished requests as well. This argument
            is ignored if request_ids is not None.
        limit: The number of requests to show. If None, show all requests.
        fields: The fields to get. If None, get all fields except
            return_value, error and request_body. This argument is ignored
            if request_ids is not None.
        cluster_name: Filter requests by cluster name.
            If None, show all requests.

    Returns:
        A list of request payloads.
    """
    if server_common.is_api_server_local() and not _local_api_server_running():
        logger.info('SkyPilot API server is not running.')
        return []

    # Backward compatibility check for the new flag cluster_name. An unknown
    # version (None, e.g. no health check has run in this context yet) is not
    # an old one: do not warn then, since the flag is sent either way.
    version = versions.get_remote_api_version()
    if (cluster_name is not None) and (version is not None and version < 38):
        logger.warning(
            'The flag is ignored because the server does not support it yet.')

    body = payloads.RequestStatusBody(
        request_ids=request_ids,
        all_status=all_status,
        limit=limit,
        fields=fields,
        cluster_name=cluster_name,
    )
    response = server_common.make_authenticated_request(
        'GET',
        '/api/status',
        params=server_common.request_body_to_params(body),
        timeout=(client_common.API_SERVER_REQUEST_CONNECTION_TIMEOUT_SECONDS,
                 None))
    server_common.handle_request_error(response)
    return [payloads.RequestPayload(**request) for request in response.json()]


# === API server management APIs ===
@usage_lib.entrypoint
@annotations.client_api
def api_info() -> responses.APIHealthResponse:
    """Gets the server's status, commit and version.

    Returns:
        A dictionary containing the server's status, commit and version.

        .. code-block:: python

            {
                'status': 'healthy',
                'api_version': '1',
                'commit': 'abc1234567890',
                'version': '1.0.0',
                'version_on_disk': '1.0.0',
                'user': {
                    'name': 'test@example.com',
                    'id': '12345abcd',
                },
            }

        Note that user may be None if we are not using an auth proxy.

    """
    response = server_common.make_authenticated_request('GET', '/api/health')
    response.raise_for_status()
    api_health_response = responses.APIHealthResponse(**response.json())

    return api_health_response


@usage_lib.entrypoint
@annotations.client_api
def api_start(
    *,
    deploy: bool = False,
    host: str = '127.0.0.1',
    foreground: bool = False,
    metrics: bool = False,
    metrics_port: Optional[int] = None,
    enable_basic_auth: bool = False,
    port: Optional[int] = None,
) -> None:
    """Starts the API server.

    It checks the existence of the API server and starts it if it does not
    exist.

    Args:
        deploy: Whether to deploy the API server, i.e. fully utilize the
            resources of the machine.
        host: The host to bind the API server to. Under deploy, the server
            always binds a wildcard address for remote access: ``::`` when an
            IPv6 host is given, otherwise ``0.0.0.0``. Without deploy the host
            is used as-is.
        foreground: Whether to run the API server in the foreground (run in
            the current process).
        metrics: Whether to export metrics of the API server.
        metrics_port: The port to export metrics of the API server.
        enable_basic_auth: Whether to enable basic authentication
            in the API server.
        port: The port to bind the API server to. Defaults to the
            SKYPILOT_API_SERVER_LOCAL_PORT environment variable, or 46580.
            Other client commands only find a server on a non-default port
            if the same environment variable is exported.
    Returns:
        None
    """
    if port is not None:
        env_port = os.environ.get(constants.SKY_API_SERVER_LOCAL_PORT_ENV_VAR)
        if env_port is not None and env_port != str(port):
            logger.warning(
                f'--port={port} overrides '
                f'{constants.SKY_API_SERVER_LOCAL_PORT_ENV_VAR}={env_port} '
                'for this command only.')
        os.environ[constants.SKY_API_SERVER_LOCAL_PORT_ENV_VAR] = str(port)
        # These caches may have been populated with URLs built from the old
        # port; clear them so the override takes effect.
        server_common.get_server_url.cache_clear()  # type: ignore
        server_common.is_api_server_local.cache_clear()  # type: ignore
    if deploy:
        # Deploy mode is for remote access, so always bind a wildcard of the
        # requested host's address family.
        host = '::' if server_common.is_ipv6_host(host) else '0.0.0.0'
    if host not in server_common.AVAILBLE_LOCAL_API_SERVER_HOSTS:
        raise ValueError(f'Invalid host: {host}. Should be one of: '
                         f'{server_common.AVAILBLE_LOCAL_API_SERVER_HOSTS}')
    is_local_api_server = server_common.is_api_server_local()
    if not is_local_api_server:
        server_url = server_common.get_server_url()
        with ux_utils.print_exception_no_traceback():
            raise ValueError(f'Unable to start local API server: '
                             f'server endpoint is set to {server_url}. '
                             'To start a local API server, remove the endpoint '
                             'from the config file and/or unset the '
                             'SKYPILOT_API_SERVER_ENDPOINT environment '
                             'variable.')
    server_common.check_server_healthy_or_start_fn(deploy, host, foreground,
                                                   metrics, metrics_port,
                                                   enable_basic_auth)
    if foreground:
        # Explain why current process exited
        logger.info('API server is already running:')
    api_server_url = server_common.get_server_url(host)
    logger.info(f'{ux_utils.INDENT_SYMBOL}SkyPilot API server and dashboard: '
                f'{api_server_url}\n'
                f'{ux_utils.INDENT_LAST_SYMBOL}'
                f'View API server logs at: {constants.API_SERVER_LOGS}')
    local_port = server_common.get_local_api_server_port()
    if local_port != server_common.DEFAULT_SERVER_PORT:
        logger.info(
            'Server is on a non-default port. For other commands and '
            'terminals to reach it, run: export '
            f'{constants.SKY_API_SERVER_LOCAL_PORT_ENV_VAR}={local_port}')


@usage_lib.entrypoint
@annotations.client_api
def api_stop() -> None:
    """Stops the API server.

    It will do nothing if the API server is remotely hosted.

    Returns:
        None
    """
    # Kill the uvicorn process by name: uvicorn sky.server.server:app
    server_url = server_common.get_server_url()
    if not server_common.is_api_server_local():
        with ux_utils.print_exception_no_traceback():
            raise RuntimeError(
                f'Cannot kill the API server at {server_url} because it is not '
                f'the default SkyPilot API server started locally.')

    # Acquire the api server creation lock to prevent multiple processes from
    # stopping and starting the API server at the same time.
    creation_lock_path = runtime_utils.expanduser(
        constants.API_SERVER_CREATION_LOCK_PATH)
    os.makedirs(os.path.dirname(creation_lock_path), exist_ok=True)
    with filelock.FileLock(creation_lock_path):
        try:
            records = scheduler.get_controller_process_records()
            if records is not None:
                for record in records:
                    try:
                        if managed_job_utils.controller_process_alive(
                                record, quiet=False):
                            subprocess_utils.kill_children_processes(
                                parent_pids=[record.pid], force=True)
                    except (psutil.NoSuchProcess, psutil.ZombieProcess):
                        continue
                os.remove(os.path.expanduser(scheduler.JOB_CONTROLLER_PID_PATH))
        except FileNotFoundError:
            # its fine we will create it
            pass
        except Exception as e:  # pylint: disable=broad-except
            # in case we get perm issues or something is messed up, just ignore
            # it and assume the process is dead
            logger.error(f'Error looking at job controller pid file: {e}')
            pass

        found = _local_api_server_running(kill=True)

    if found:
        logger.info(f'{colorama.Fore.GREEN}SkyPilot API server stopped.'
                    f'{colorama.Style.RESET_ALL}')
    else:
        logger.info('SkyPilot API server is not running.')


# Use the same args as `docker logs`
@usage_lib.entrypoint
@annotations.client_api
def api_server_logs(follow: bool = True, tail: Optional[int] = None) -> None:
    """Streams the API server logs.

    Args:
        follow: Whether to follow the logs.
        tail: the number of lines to show from the end of the logs.
            If None, show all logs.

    Returns:
        None
    """
    if server_common.is_api_server_local():
        tail_args = ['-f'] if follow else []
        if tail is None:
            tail_args.extend(['-n', '+1'])
        else:
            tail_args.extend(['-n', f'{tail}'])
        log_path = runtime_utils.expanduser(constants.API_SERVER_LOGS)
        subprocess.run(['tail', *tail_args, f'{log_path}'], check=False)
    else:
        stream_and_get(log_path=constants.API_SERVER_LOGS, tail=tail)


def _writable_user_config_path() -> pathlib.Path:
    """Returns the user config file that reads and writes should both use.

    `get_user_config()` honors `SKYPILOT_GLOBAL_CONFIG` while
    `get_user_config_path()` always points at the default path, so writing the
    latter while reading the former lands the change in a file nobody reads.
    Callers pair this with `_read_config_file()` so that the file they read is
    always the file they write, including in the fallback branch below.
    """
    config_path = pathlib.Path(
        skypilot_config.resolve_user_config_path() or
        skypilot_config.get_user_config_path()).expanduser()
    default_path = pathlib.Path(
        skypilot_config.get_user_config_path()).expanduser()
    if config_path == default_path:
        return default_path
    if os.access(config_path, os.W_OK):
        return config_path
    logger.warning(
        f'{config_path} is not writable, saving to {default_path} instead. '
        'It will only take effect once '
        f'{skypilot_config.ENV_VAR_GLOBAL_CONFIG} '
        'is unset.')
    return default_path


def _read_config_file(config_path: pathlib.Path) -> Dict[str, Any]:
    """Reads the config at `config_path`, so writes cannot land in a copy.

    The callers below rewrite a whole config file, so they must start from the
    contents of the very file they are about to write. Seeding from
    `get_user_config()` instead would, whenever the two paths differ, dump one
    file's contents over the other and lose whatever it held.
    """
    if not config_path.exists():
        return {}
    return dict(skypilot_config.parse_and_validate_config_file(
        str(config_path)))


def _save_config_updates(endpoint: Optional[str] = None,
                         service_account_token: Optional[str] = None) -> None:
    """Save endpoint and/or service account token to config file."""
    config_path = _writable_user_config_path()
    with filelock.FileLock(config_path.with_suffix('.lock')):
        if not config_path.exists():
            config_path.touch()
        config: Dict[str, Any] = _read_config_file(config_path)

        # Update endpoint if provided
        if endpoint is not None:
            # We should always reset the api_server config to avoid legacy
            # service account token.
            config['api_server'] = {}
            config['api_server']['endpoint'] = endpoint

        # Update service account token if provided
        if service_account_token is not None:
            if 'api_server' not in config:
                config['api_server'] = {}
            config['api_server'][
                'service_account_token'] = service_account_token

        yaml_utils.dump_yaml(str(config_path), config)
        skypilot_config.reload_config()


def _clear_api_server_config() -> None:
    """Clear endpoint and service account token from config file."""
    config_path = _writable_user_config_path()
    with filelock.FileLock(config_path.with_suffix('.lock')):
        if not config_path.exists():
            return

        config = _read_config_file(config_path)
        if 'api_server' in config:
            # We might not have set the endpoint in the config file, so we
            # need to check before deleting.
            del config['api_server']

        yaml_utils.dump_yaml(str(config_path), config, blank=True)
        skypilot_config.reload_config()


def _clear_service_account_token() -> None:
    """Clears only the service account token from the config file."""
    config_path = _writable_user_config_path()
    with filelock.FileLock(config_path.with_suffix('.lock')):
        if not config_path.exists():
            return

        config = _read_config_file(config_path)
        if 'service_account_token' not in config.get('api_server', {}):
            # Nothing to clear; leave the config file untouched.
            return
        del config['api_server']['service_account_token']

        yaml_utils.dump_yaml(str(config_path), config)
        skypilot_config.reload_config()
    click.secho(
        f'Removed the service account token from {config_path}: it is not '
        'scoped to an endpoint, so it would be sent instead of the credentials '
        'obtained by this login.',
        fg='yellow')


@contextlib.contextmanager
def _without_service_account_token() -> Iterator[None]:
    """Hides the configured service account token from this process.

    While a token is configured, every request authenticates with it and the
    cookie jar is never consulted at all (see
    `server_common._prepare_authenticated_request_params`), so the server cannot
    report NEEDS_AUTH and the OAuth flow would be skipped. Popping the token for
    the duration of the login achieves that without touching the config file, so
    a login that never completes -- an unreachable server, say -- leaves the
    token where it was.
    """
    config = skypilot_config.to_dict()
    # Pop rather than set to None, so that the mutated config still validates if
    # something reloads it while the override is active.
    config.pop_nested(('api_server', 'service_account_token'), None)
    with skypilot_config.replace_skypilot_config(config):
        yield


def _validate_endpoint(endpoint: Optional[str]) -> str:
    """Validate and normalize the endpoint URL."""
    if endpoint is None:
        # Offer the endpoint we would overwrite as the default, so that
        # re-logging into the same server is just a press of Enter. We read the
        # user config instead of the merged config, since the user config file
        # is the one we write the endpoint back to.
        default_endpoint = skypilot_config.get_user_config().get_nested(
            ('api_server', 'endpoint'), None)
        endpoint = click.prompt('Enter your SkyPilot API server endpoint',
                                default=default_endpoint)
    # Default to https:// when no scheme is given, e.g. a bare hostname.
    endpoint = server_common.add_default_scheme(endpoint)
    # Check endpoint is a valid URL
    if (endpoint is not None and not endpoint.startswith('http://') and
            not endpoint.startswith('https://')):
        raise click.BadParameter('Endpoint must be a valid URL.')
    return endpoint.rstrip('/')


def _resolve_login_endpoint(endpoint: Optional[str]) -> Tuple[str, bool]:
    """Resolves which endpoint `api_login` should authenticate against.

    Args:
        endpoint: The endpoint explicitly requested by the user, if any.

    Returns:
        A tuple of the endpoint to log into, and whether the environment
        variable was its only source, in which case it must not be persisted to
        the config file. An explicit `--endpoint` is always persisted, which is
        what the flag documents; the variable overriding it afterwards is the
        user's own doing.
    """
    env_endpoint = os.environ.get(constants.SKY_API_SERVER_URL_ENV_VAR)
    if env_endpoint is None:
        return _validate_endpoint(endpoint), False

    env_endpoint = env_endpoint.strip().rstrip('/')
    if not env_endpoint:
        # Set but empty. `get_server_url()` returns the empty value rather than
        # falling back to the config file, so every command would resolve to an
        # empty server URL -- saying so beats logging in against an endpoint
        # that nothing else will use.
        with ux_utils.print_exception_no_traceback():
            raise RuntimeError(
                f'{constants.SKY_API_SERVER_URL_ENV_VAR} is set to an empty '
                'value, which makes every command resolve to an empty server '
                'URL. Set it to an endpoint, or run unset '
                f'{constants.SKY_API_SERVER_URL_ENV_VAR}.')
    # Compare with the default scheme added, so that `api.example.com` and
    # `https://api.example.com` count as the same endpoint.
    env_endpoint = server_common.add_default_scheme(env_endpoint)
    if (endpoint is not None and
            server_common.add_default_scheme(endpoint).rstrip('/') !=
            env_endpoint):
        # Two different explicit endpoints; we cannot tell which one the user
        # meant, and logging into one of them would leave the other in effect.
        with ux_utils.print_exception_no_traceback():
            raise RuntimeError(
                'Cannot log into '
                f'{server_common.redact_url_password(endpoint)}: the endpoint '
                'is already set to '
                f'{server_common.redact_url_password(env_endpoint)} by the '
                f'environment variable {constants.SKY_API_SERVER_URL_ENV_VAR}. '
                'Either drop the --endpoint flag to log into the endpoint from '
                'the environment variable, or run unset '
                f'{constants.SKY_API_SERVER_URL_ENV_VAR} to clear the '
                'environment variable.')

    if endpoint is not None:
        # Same endpoint, explicitly asked for: honor `--endpoint` and persist
        # it. `sky api info` suggests `sky api login --relogin -e <endpoint>`
        # with the endpoint it resolved, which can be this one.
        return _validate_endpoint(endpoint), False

    # The environment variable takes precedence over the config file for every
    # command, so it is already the effective endpoint; we only need to
    # authenticate against it.
    click.secho(
        f'Using endpoint from {constants.SKY_API_SERVER_URL_ENV_VAR}: '
        f'{server_common.redact_url_password(env_endpoint)}',
        fg='yellow')
    return _validate_endpoint(env_endpoint), True


# Kept short: all the probe needs to learn is whether the edge redirects, and
# a server too slow to say so is the regular health check's story to tell.
_REDIRECT_PROBE_TIMEOUT_SECONDS = 2.5


def _detect_https_redirect(endpoint: str) -> Optional[str]:
    """Returns the HTTPS endpoint an ``http://`` one redirects to, if any.

    An API server behind an ingress that force-redirects HTTP to HTTPS is a
    silent trap. ``/api/health`` is a GET, so it follows the redirect intact
    and ``sky api info`` reports the server as HEALTHY -- but every POST-based
    command is turned into a GET by that same redirect (dropping the method and
    body on a 301/302 is what every mainstream HTTP client does) and comes back
    as an opaque ``405 Method Not Allowed``. Secure session cookies are
    withheld from a plain-HTTP request too, so SSO auth silently does not apply
    either. The result is a server that looks healthy while nothing works.

    Login is the cheap place to catch this: the endpoint has not been persisted
    yet and nothing has been authenticated against it.

    Best-effort -- returns None on any failure and leaves the regular health
    check to report an unreachable or unhealthy server.
    """
    parsed = urlparse.urlparse(endpoint)
    if parsed.scheme != 'http':
        return None
    # Probe with a bare request rather than `make_authenticated_request` /
    # `get_api_server_status_response`, on both counts deliberately:
    #   * Unauthenticated. This runs before `api_login` has settled which
    #     credential the login uses, so an authenticated probe would send
    #     whatever token is left over in the config -- one issued for whatever
    #     server was configured before -- to this endpoint, in cleartext. The
    #     OAuth path hides that residual token from its own requests for
    #     exactly this reason; the probe must not undo that. Credentials
    #     embedded in the endpoint are dropped for the same reason.
    #   * Uncached. `get_api_server_status_response` memoizes on the endpoint
    #     for 5s, so priming it here would hand that pre-authentication
    #     response straight to the health check that is meant to validate a
    #     newly supplied service-account token.
    # Only the redirect chain is read; the status code is never consulted, so
    # the 401 an unauthenticated probe collects is fine.
    probe_url = urlparse.urlunparse(('http', parsed.netloc.rsplit('@', 1)[-1],
                                     f'{parsed.path}/api/health', '', '', ''))
    try:
        response = requests.get(probe_url,
                                timeout=_REDIRECT_PROBE_TIMEOUT_SECONDS,
                                allow_redirects=True)
    except Exception as e:  # pylint: disable=broad-except
        logger.debug(f'Endpoint redirect probe failed, using {endpoint} '
                     f'as configured: {e}')
        return None
    # Walk the redirect chain and take the first hop that is the same host and
    # path over HTTPS. Requiring all three to match keeps us off an SSO proxy's
    # login page, which is a legitimate redirect out of /api/health to somewhere
    # that is emphatically not the API server endpoint.
    request_path = f'{parsed.path}/api/health'
    for hop in list(response.history) + [response]:
        hop_parsed = urlparse.urlparse(hop.url)
        if (hop_parsed.scheme != 'https' or
                hop_parsed.hostname != parsed.hostname or
                hop_parsed.path != request_path):
            continue
        # Rebuild from the redirect target so a port change is picked up,
        # then put back any credentials the probe URL deliberately dropped.
        netloc = hop_parsed.netloc
        if parsed.username is not None:
            netloc = f'{parsed.netloc.rsplit("@", 1)[0]}@{netloc}'
        return urlparse.urlunparse(('https', netloc, parsed.path, '', '', ''))
    return None


def _check_endpoint_in_env_var() -> None:
    """Rejects logout when the endpoint is set in the environment variable."""
    # Logging out clears the endpoint and credentials from the config file, but
    # the environment variable would still point all commands at a server, so
    # there is nothing sensible to clear.
    if constants.SKY_API_SERVER_URL_ENV_VAR in os.environ:
        with ux_utils.print_exception_no_traceback():
            raise RuntimeError('Cannot logout of API server when the endpoint '
                               'is set via the environment variable. Run unset '
                               f'{constants.SKY_API_SERVER_URL_ENV_VAR} to '
                               'clear the environment variable.')


def _try_polling_auth(endpoint: str, no_browser: bool = False) -> Optional[str]:
    """Try the polling-based authentication flow."""
    try:
        # Generate code verifier (random secret) and challenge (hash)
        code_verifier = common_utils.base64_url_encode(secrets.token_bytes(32))
        code_challenge = common_utils.compute_code_challenge(code_verifier)

        # Open browser to authorization page. The polling flow does not
        # require the browser to be on this machine, so if --no-browser was
        # passed or we cannot open one locally, just ask the user to visit
        # the URL themselves.
        auth_url = f'{endpoint}/auth/authorize?code_challenge={code_challenge}'
        browser_opened = False
        if not no_browser:
            browser_opened = common_utils.open_browser(auth_url)
            if not browser_opened:
                logger.debug('Failed to open browser.')
        if browser_opened:
            click.echo(f'{colorama.Fore.GREEN}Browser opened at {auth_url}'
                       f'{colorama.Style.RESET_ALL}\n'
                       f'Please click "Authorize" to complete login.\n'
                       f'{colorama.Style.DIM}Press ctrl+c to fall back to '
                       f'legacy auth method.{colorama.Style.RESET_ALL}')
        else:
            click.echo(f'{colorama.Fore.GREEN}Open this URL to complete '
                       f'login:{colorama.Style.RESET_ALL}\n\n'
                       f'{colorama.Style.BRIGHT}{auth_url}'
                       f'{colorama.Style.RESET_ALL}\n\n'
                       f'{colorama.Style.DIM}Press ctrl+c to fall back to '
                       f'legacy auth method.{colorama.Style.RESET_ALL}')

        # Poll for token
        start_time = time.time()
        while time.time(
        ) - start_time < server_constants.AUTH_SESSION_TIMEOUT_SECONDS:
            time.sleep(1)
            resp = requests.get(f'{endpoint}/api/v1/auth/token',
                                params={'code_verifier': code_verifier},
                                timeout=10)

            if resp.status_code == 200:
                data = resp.json()
                if 'token' in data:
                    return data['token']
            elif resp.status_code != 404:
                # 404 means user hasn't clicked Authorize yet, keep polling
                logger.debug(f'Poll failed: {resp.status_code}')
                return None

        click.echo(f'{colorama.Fore.YELLOW}Authentication timed out.'
                   f'{colorama.Style.RESET_ALL}')
        return None

    except KeyboardInterrupt:
        click.echo(f'\n{colorama.Style.DIM}Interrupted.'
                   f'{colorama.Style.RESET_ALL}')
        return None
    except Exception as e:  # pylint: disable=broad-except
        logger.debug(f'Polling auth failed: {e}')
        return None


def _try_localhost_callback_auth(endpoint: str,
                                 no_browser: bool = False) -> Optional[str]:
    """Try the localhost callback authentication flow (legacy)."""
    if no_browser:
        # This flow requires the browser to redirect back to a localhost port
        # on this machine, so it cannot work without a local browser.
        logger.debug('Skipping localhost callback flow: --no-browser is set.')
        return None
    server: Optional[oauth_lib.HTTPServer] = None
    try:
        callback_port = common_utils.find_free_port(8000)
        token_container: Dict[str, Optional[str]] = {'token': None}
        server = oauth_lib.start_local_auth_server(callback_port,
                                                   token_container, endpoint)

        token_url = f'{endpoint}/token?local_port={callback_port}'
        if not common_utils.open_browser(token_url):
            return None

        click.echo(f'{colorama.Fore.GREEN}Browser opened at {token_url}'
                   f'{colorama.Style.RESET_ALL}\n'
                   f'{colorama.Style.DIM}Press ctrl+c to enter token manually.'
                   f'{colorama.Style.RESET_ALL}')

        start_time = time.time()
        while (token_container['token'] is None and time.time() - start_time <
               server_constants.AUTH_SESSION_TIMEOUT_SECONDS):
            time.sleep(1)

        if token_container['token'] is None:
            click.echo(f'{colorama.Fore.YELLOW}Authentication timed out.'
                       f'{colorama.Style.RESET_ALL}')
            return None
        return token_container['token']

    except KeyboardInterrupt:
        click.echo(f'\n{colorama.Style.DIM}Interrupted.'
                   f'{colorama.Style.RESET_ALL}')
        return None
    except Exception as e:  # pylint: disable=broad-except
        logger.debug(f'Localhost callback failed: {e}')
        return None
    finally:
        if server is not None:
            try:
                server.server_close()
            except Exception:  # pylint: disable=broad-except
                pass


def _try_manual_token_entry(endpoint: str) -> Optional[str]:
    """Fall back to manual token entry."""
    try:
        token_url = f'{endpoint}/token'
        click.echo(
            f'Visit this URL to get the token:\n\n'
            f'{colorama.Style.BRIGHT}{token_url}{colorama.Style.RESET_ALL}\n')
        return click.prompt('Paste the token') or None
    except (KeyboardInterrupt, click.Abort):
        click.echo(
            f'\n{colorama.Style.DIM}Cancelled.{colorama.Style.RESET_ALL}')
        return None
    except Exception as e:  # pylint: disable=broad-except
        logger.debug(f'Manual token entry failed: {e}')
        return None


@usage_lib.entrypoint
@annotations.client_api
def api_login(endpoint: Optional[str] = None,
              relogin: bool = False,
              service_account_token: Optional[str] = None,
              no_browser: bool = False) -> None:
    """Logs into a SkyPilot API server.

    This sets the endpoint globally, i.e., all SkyPilot CLI and SDK calls will
    use this endpoint.

    To temporarily override the endpoint, use the environment variable
    `SKYPILOT_API_SERVER_ENDPOINT` instead.

    Args:
        endpoint: The endpoint of the SkyPilot API server, e.g.,
            http://1.2.3.4:46580 or https://skypilot.mydomain.com.
        relogin: Whether to force relogin with OAuth2 when enabled.
        service_account_token: Service account token for authentication.
        no_browser: If True, do not attempt to open a browser locally; print
            the auth URL and let the user open it themselves. Skips the
            localhost-callback flow, which requires a local browser.

    Returns:
        None
    """
    # Resolve, validate and normalize the endpoint. `from_env` means the
    # endpoint came from the environment variable, which already takes
    # precedence over the config file, so the config file must be left alone.
    endpoint, from_env = _resolve_login_endpoint(endpoint)
    # Resolve the scheme before anything else reads the endpoint: it decides
    # what gets written to the config file, and whether the cookies minted
    # below are marked Secure.
    redirected = _detect_https_redirect(endpoint)
    if redirected is not None:
        shown = server_common.redact_url_password(redirected)
        if from_env:
            # The environment variable outranks the config file for every
            # command, so correcting the endpoint here would fix this login and
            # nothing after it. Say what to change instead.
            click.secho(
                f'{server_common.redact_url_password(endpoint)} redirects to '
                f'{shown}. Set {constants.SKY_API_SERVER_URL_ENV_VAR} to '
                f'{shown}.',
                fg='yellow')
        else:
            click.secho(
                f'{server_common.redact_url_password(endpoint)} redirects to '
                f'{shown}; using the https endpoint.',
                fg='yellow')
            endpoint = redirected

    def _show_logged_in_message(
            endpoint: str, dashboard_url: str, user: Optional[Dict[str, Any]],
            server_status: server_common.ApiServerStatus) -> None:
        """Show the logged in message."""
        if server_status != server_common.ApiServerStatus.HEALTHY:
            with ux_utils.print_exception_no_traceback():
                raise ValueError(f'Cannot log in API server at '
                                 f'{endpoint} (status: {server_status.value})')

        identity_info = f'\n{ux_utils.INDENT_SYMBOL}{colorama.Fore.GREEN}User: '
        if user:
            user_name = user.get('name')
            user_id = user.get('id')
            if user_name and user_id:
                identity_info += f'{user_name} ({user_id})'
            elif user_id:
                identity_info += user_id
        else:
            identity_info = ''
        dashboard_msg = f'Dashboard: {dashboard_url}'
        click.secho(
            f'Logged into SkyPilot API server at: {endpoint}'
            f'{identity_info}'
            f'\n{ux_utils.INDENT_LAST_SYMBOL}{colorama.Fore.GREEN}'
            f'{dashboard_msg}',
            fg='green')

    def _set_user_hash(user_hash: Optional[str]) -> None:
        if user_hash is not None:
            if not common_utils.is_valid_user_hash(user_hash):
                raise ValueError(f'Invalid user hash: {user_hash}')
            common_utils.set_user_hash_locally(user_hash)

    # Handle service account token authentication
    if service_account_token:
        if not service_account_token.startswith('sky_'):
            raise ValueError('Invalid service account token format. '
                             'Token must start with "sky_"')

        # Save both endpoint and token to config in a single operation. When
        # the endpoint comes from the environment variable, save the token
        # only, so the configured endpoint is left as-is.
        if from_env:
            # The token is not scoped to an endpoint, so it will also be used
            # for the configured endpoint once the environment variable is
            # unset. Say so rather than silently pairing a credential with a
            # server it was not issued for.
            config_endpoint = skypilot_config.get_nested(
                ('api_server', 'endpoint'), None)
            if config_endpoint is not None and config_endpoint.rstrip(
                    '/') != endpoint:
                click.secho(
                    'Note: the token is saved for any endpoint, so it will '
                    'also be used for '
                    f'{server_common.redact_url_password(config_endpoint)} '
                    f'once {constants.SKY_API_SERVER_URL_ENV_VAR} is unset.',
                    fg='yellow')
        _save_config_updates(endpoint=None if from_env else endpoint,
                             service_account_token=service_account_token)

        # Test the authentication by checking server health
        try:
            server_status, api_server_info = server_common.check_server_healthy(
                endpoint)
            dashboard_url = server_common.get_dashboard_url(endpoint)
            if api_server_info.user is not None:
                _set_user_hash(api_server_info.user.get('id'))
            _show_logged_in_message(endpoint, dashboard_url,
                                    api_server_info.user, server_status)

            return
        except exceptions.ApiServerConnectionError as e:
            with ux_utils.print_exception_no_traceback():
                raise RuntimeError(
                    f'Failed to connect to API server at {endpoint}: {e}'
                ) from e
        except Exception as e:  # pylint: disable=broad-except
            with ux_utils.print_exception_no_traceback():
                raise RuntimeError(
                    f'{colorama.Fore.RED}Service account token authentication '
                    f'failed:{colorama.Style.RESET_ALL} {e}') from None

    # OAuth2/cookie-based authentication flow
    # TODO(zhwu): this SDK sets global endpoint, which may not be the best
    # design as a user may expect this is only effective for the current
    # session. We should consider using env var for specifying endpoint.

    # Save endpoint and clear any residual service account token before the
    # first health check, so it uses cookie-based auth and the server can
    # correctly return NEEDS_AUTH when SSO is required.
    with contextlib.ExitStack() as stack:
        # Nothing is written to the config file until the login has succeeded:
        # a login that fails should neither repoint the config nor destroy the
        # credential of the endpoint it is pointing at. The residual token only
        # has to be out of the way for the requests this login makes, so hide it
        # in memory for the duration.
        residual_token: Optional[str] = skypilot_config.get_nested(
            ('api_server', 'service_account_token'), None)
        if residual_token is not None:
            stack.enter_context(_without_service_account_token())
        server_status, api_server_info = server_common.check_server_healthy(
            endpoint)
        if server_status == server_common.ApiServerStatus.NEEDS_AUTH or relogin:
            # We detected an auth proxy, so go through the auth proxy
            # cookie flow.
            token: Optional[str] = None

            # Try methods in order:
            # 1. New polling-based flow - only on servers >= API v30
            # 2. Old localhost callback flow
            # 3. Manual token entry
            remote_api_version = versions.get_remote_api_version()
            if remote_api_version is not None and remote_api_version >= 30:
                token = _try_polling_auth(endpoint, no_browser=no_browser)

            if token is None:
                # Polling auth not available or failed, try localhost callback
                token = _try_localhost_callback_auth(endpoint,
                                                     no_browser=no_browser)

            if token is None:
                # All automatic methods failed, fall back to manual entry
                token = _try_manual_token_entry(endpoint)

            if not token:
                with ux_utils.print_exception_no_traceback():
                    raise ValueError('Authentication failed.')

            # Parse the token.
            # b64decode will ignore invalid characters, but does some length and
            # padding checks.
            try:
                data = base64.b64decode(token)
            except binascii.Error as e:
                raise ValueError(f'Malformed token: {token}') from e
            try:
                json_data = json.loads(data)
            except (json.JSONDecodeError, UnicodeDecodeError) as e:
                raise ValueError(f'Malformed token data: {data!r}') from e
            if not isinstance(json_data, dict):
                raise ValueError(f'Malformed token JSON: {json_data}')

            if json_data.get('v') == 1:
                user_hash = json_data.get('user')
                cookie_dict = json_data['cookies']
            elif 'v' not in json_data:
                user_hash = None
                cookie_dict = json_data
            else:
                raise ValueError(
                    f'Unsupported token version: {json_data.get("v")}')

            parsed_url = urlparse.urlparse(endpoint)
            cookie_jar = cookiejar.MozillaCookieJar()
            for (name, value) in cookie_dict.items():
                # dict keys in JSON must be strings
                assert isinstance(name, str)
                if not isinstance(value, str):
                    raise ValueError('Malformed token - bad key/value: '
                                     f'{name}: {value}')

                # See CookieJar._cookie_from_cookie_tuple
                # oauth2proxy default is Max-Age 604800
                expires = int(time.time()) + 604800
                domain = str(parsed_url.hostname)
                domain_initial_dot = domain.startswith('.')
                secure = parsed_url.scheme == 'https'
                if not domain_initial_dot:
                    domain = '.' + domain

                cookie_jar.set_cookie(
                    cookiejar.Cookie(
                        version=0,
                        name=name,
                        value=value,
                        port=None,
                        port_specified=False,
                        domain=domain,
                        domain_specified=True,
                        domain_initial_dot=domain_initial_dot,
                        path='',
                        path_specified=False,
                        secure=secure,
                        expires=expires,
                        discard=False,
                        comment=None,
                        comment_url=None,
                        rest=dict(),
                    ))

            # Now that the cookies are parsed, save them to the cookie jar.
            server_common.set_api_cookie_jar(cookie_jar)

            # Set the user hash in the local file.
            # If the server already has a token for this user set it to
            # the local file, otherwise use the new user hash.
            if (api_server_info.user is not None and
                    api_server_info.user.get('id') is not None):
                _set_user_hash(api_server_info.user.get('id'))
            else:
                _set_user_hash(user_hash)
        else:
            # Check if basic auth is enabled
            if api_server_info.basic_auth_enabled:
                if api_server_info.user is None:
                    with ux_utils.print_exception_no_traceback():
                        raise ValueError(
                            'Basic auth is enabled but no valid user is found')

            # Set the user hash in the local file.
            if api_server_info.user is not None:
                _set_user_hash(api_server_info.user.get('id'))

        dashboard_url = server_common.get_dashboard_url(endpoint)

        # see https://github.com/python/mypy/issues/5107 on why
        # typing is disabled on this line
        server_common.get_api_server_status_response.cache_clear(
        )  # type: ignore
        # After successful authentication, check server health again to
        # get user identity
        server_status, final_api_server_info = (
            server_common.check_server_healthy(endpoint))
        # Sync local user hash from the authenticated health check response.
        # This is the final source of truth for the user's identity on this
        # server, ensuring the local hash matches regardless of which auth
        # method was used earlier in the flow.
        if (final_api_server_info.user is not None and
                final_api_server_info.user.get('id') is not None):
            _set_user_hash(final_api_server_info.user.get('id'))
        _show_logged_in_message(endpoint, dashboard_url,
                                final_api_server_info.user, server_status)

    # The login succeeded, so the cookies it saved are the credential for this
    # endpoint from now on. Drop the residual token, which would otherwise be
    # sent in their place. Anything that failed above leaves the file untouched.
    # This is deliberately not gated on `residual_token`: that came from the
    # in-memory config, which can disagree with the file, and the file is what
    # we are about to rewrite. The call is a no-op when the file holds no token.
    _clear_service_account_token()
    if not from_env:
        _save_config_updates(endpoint=endpoint)


@usage_lib.entrypoint
@annotations.client_api
def api_logout() -> None:
    """Logout of the API server.

    Clears all cookies and settings stored in ~/.sky/config.yaml"""
    _check_endpoint_in_env_var()

    if server_common.is_api_server_local():
        with ux_utils.print_exception_no_traceback():
            raise RuntimeError('Local api server cannot be logged out. '
                               'Use `sky api stop` instead.')

    # no need to clear cookies if it doesn't exist.
    server_common.set_api_cookie_jar(cookiejar.MozillaCookieJar(),
                                     create_if_not_exists=False)
    _clear_api_server_config()
    logger.info(f'{colorama.Fore.GREEN}Logged out of SkyPilot API server.'
                f'{colorama.Style.RESET_ALL}')


@contextlib.contextmanager
def impersonate(user: str) -> Iterator[None]:
    """Acts as another user for the SDK calls made in this context.

    Lets a service, such as a platform that launches workloads for its users,
    act on behalf of a user. Every request sent in the context runs as `user`:
    the user owns the clusters and jobs it creates, and the user's role and
    workspace permissions decide what it may do. The API server logs the
    service account behind each such request.

    By default, the API server must set ``rbac.allow_impersonation: true`` and
    the client must authenticate with the token of a service account whose
    role is admin; a server plugin can grant it differently. Either way,
    service accounts, built-in users and users whose role outranks the
    caller's cannot be impersonated, and impersonated requests cannot change
    users or service account tokens. Requests and their results are owned by
    `user`, so make follow-up calls such as :func:`sky.get` and
    :func:`sky.stream_and_get` in the same context. Contexts nest, and
    concurrent threads or asyncio tasks can each act as a different user.
    Threads started inside the context do not inherit it unless they copy the
    context (`contextvars.copy_context`).

    The ``SKYPILOT_IMPERSONATE_USER`` environment variable sets the same for
    every request of the process, including CLI commands; this context takes
    precedence over it.

    Example:
        .. code-block:: python

            with sky.impersonate('alice@example.com'):
                request_id = sky.jobs.launch(task)
                sky.stream_and_get(request_id)

    Args:
        user: The ID or name of the user to act as. A name must match exactly
            one user.

    Raises:
        ValueError: If ``user`` is empty, or if a request is sent in the
            context without a service account token.
        exceptions.PermissionDeniedError: If the API server refuses to let
            the caller act as ``user``; the message says why.
        exceptions.APINotSupportedError: If a request is sent in the context
            to an API server that does not support impersonation.
    """
    with service_account_auth.impersonate(user):
        yield


@usage_lib.entrypoint
@server_common.check_server_healthy_or_start
@versions.minimal_api_version(24)
@annotations.client_api
def realtime_slurm_gpu_availability(
        name_filter: Optional[str] = None,
        quantity_filter: Optional[int] = None,
        slurm_cluster_name: Optional[str] = None) -> server_common.RequestId:
    """Gets the real-time Slurm GPU availability.

    Args:
        name_filter: Optional name filter for GPUs.
        quantity_filter: Optional quantity filter for GPUs.
        slurm_cluster_name: Optional Slurm cluster name to filter by.

    Returns:
        The request ID of the Slurm GPU availability request.
    """
    remote_api_version = versions.get_remote_api_version()
    # TODO(kevin): remove this in v0.13.0
    if (slurm_cluster_name is not None and remote_api_version is not None and
            remote_api_version < 27):
        logger.warning(
            'The Slurm cluster filter is not supported in your API server; '
            'the server will ignore it and show all Slurm clusters. '
            'Please upgrade the API server to enable it.')

    body = payloads.SlurmGpuAvailabilityRequestBody(
        slurm_cluster_name=slurm_cluster_name,
        name_filter=name_filter,
        quantity_filter=quantity_filter,
    )
    response = server_common.make_authenticated_request(
        'POST',
        '/slurm_gpu_availability',
        json=json.loads(body.model_dump_json()),
    )
    return server_common.get_request_id(response)


@usage_lib.entrypoint
@server_common.check_server_healthy_or_start
@versions.minimal_api_version(24)
@annotations.client_api
def slurm_node_info(
        slurm_cluster_name: Optional[str] = None) -> server_common.RequestId:
    """Gets the resource information for all nodes in the Slurm cluster.

    Returns:
        The request ID of the Slurm node info request.

    Request Returns:
        List[Dict[str, Any]]: A list of dictionaries, each containing info
            for a single Slurm node (node_name, partition, node_state,
            gpu_type, total_gpus, free_gpus, vcpu_count, memory_gb).
    """
    body = payloads.SlurmNodeInfoRequestBody(
        slurm_cluster_name=slurm_cluster_name)
    response = server_common.make_authenticated_request(
        'GET',
        '/slurm_node_info',
        json=json.loads(body.model_dump_json()),
    )
    return server_common.get_request_id(response)


# =====================
# = Debug Dump =
# =====================


def _build_client_info() -> Dict[str, Any]:
    """Build client-side info for debug dumps."""
    import sky  # pylint: disable=import-outside-toplevel

    # Get configs
    user_config: Dict[str, Any] = {}
    merged_config: Dict[str, Any] = {}
    try:
        user_config = debug_dump_helpers.redact_config(
            dict(skypilot_config.get_user_config()))
        merged_config = debug_dump_helpers.redact_config(
            dict(skypilot_config.to_dict()))
    except Exception:  # pylint: disable=broad-except
        pass  # Config may not be available

    return {
        'skypilot_version': sky.__version__,
        'skypilot_commit': sky.__commit__,
        'api_version': server_constants.API_VERSION,
        'python_version': platform.python_version(),
        'platform': platform.platform(),
        'user_hash': common_utils.get_user_hash(),
        'environment': debug_dump_helpers.redact_env_vars({
            k: v
            for k, v in sorted(os.environ.items())
            if k.startswith(('SKYPILOT_', 'SKY_'))
        }),
        'user_config': user_config,
        'merged_config': merged_config,
    }


@usage_lib.entrypoint
@server_common.check_server_healthy_or_start
@versions.minimal_api_version(46)
@annotations.client_api
def create_debug_dump(
    request_ids: Optional[List[str]] = None,
    cluster_names: Optional[List[str]] = None,
    managed_job_ids: Optional[List[int]] = None,
    recent_minutes: Optional[float] = None,
) -> server_common.RequestId[str]:
    """Create a debug dump for troubleshooting.

    At least one of ``request_ids``, ``cluster_names``, ``managed_job_ids``,
    or ``recent_minutes`` must be provided.

    Args:
        request_ids: List of request IDs or prefixes to include in the
            dump. Prefixes are resolved to all matching request IDs on
            the server.
        cluster_names: List of cluster names to include in the dump.
        managed_job_ids: List of managed job IDs to include in the dump.
        recent_minutes: If specified, include all resources active within
            this many minutes.

    Returns:
        The request ID of the debug dump creation request.

    Request Returns:
        Path to the created zip file on the server.
    """
    body = payloads.CreateDebugDumpBody(
        request_ids=request_ids,
        cluster_names=cluster_names,
        managed_job_ids=managed_job_ids,
        recent_minutes=recent_minutes,
        client_info=_build_client_info(),
    )
    response = server_common.make_authenticated_request(
        'POST',
        '/debug/dump_create',
        json=json.loads(body.model_dump_json()),
    )
    return server_common.get_request_id(response)


@usage_lib.entrypoint
@server_common.check_server_healthy_or_start
@versions.minimal_api_version(46)
@annotations.client_api
def download_debug_dump(dump_filename: str,
                        local_path: Optional[str] = None) -> str:
    """Download a debug dump from the server.

    Args:
        dump_filename: The filename of the dump to download.
        local_path: Local path to save the dump. If None, saves to
            current directory with the original filename.

    Returns:
        Path to the downloaded file.
    """
    response = server_common.make_authenticated_request(
        'GET',
        f'/debug/dump_download/{dump_filename}',
        stream=True,
    )

    with response:
        if response.status_code != 200:
            try:
                detail = response.json().get('detail', 'Unknown error')
            except (json.JSONDecodeError, ValueError):
                detail = response.text or f'HTTP {response.status_code}'
            raise exceptions.ClientError(
                f'Failed to download debug dump: {detail}')

        if local_path is None:
            local_path = dump_filename

        with open(local_path, 'wb') as f:
            for chunk in response.iter_content(chunk_size=8192):
                f.write(chunk)

    return local_path
