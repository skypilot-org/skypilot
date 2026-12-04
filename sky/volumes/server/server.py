"""REST API for storage management."""

import asyncio
import contextlib
from typing import Any, Dict, Iterator, List, Optional

import fastapi

from sky import clouds
from sky import exceptions
from sky import global_user_state
from sky import models
from sky import sky_logging
from sky.server.requests import executor
from sky.server.requests import payloads
from sky.server.requests import request_names
from sky.server.requests import requests as requests_lib
from sky.server.requests import role_filter
from sky.users import permission
from sky.utils import context
from sky.utils import context_utils
from sky.utils import registry
from sky.utils import volume as volume_utils
from sky.volumes import volume as volume_lib
from sky.volumes.server import core
from sky.workspaces import core as workspaces_core

logger = sky_logging.init_logger(__name__)

router = fastapi.APIRouter()


@router.get('')
async def volume_list(
    request: fastapi.Request,
    refresh: bool = fastapi.Depends(role_filter.force_viewer_volume_refresh),
    names: Optional[List[str]] = fastapi.Query(None),
    limit: Optional[int] = None,
    after_name: Optional[str] = None,
) -> None:
    """Gets the volumes.

    Args:
        refresh: If True, refresh volume state from cloud APIs before returning.
            If False (default), return cached data from the database.
            For viewer-role callers this is forced to False by
            `role_filter.force_viewer_volume_refresh`.
        names: If given, return only these volumes, and narrow a `refresh` to
            them. Optional so that a client older than this parameter, which
            never sends it, keeps getting every volume.
        limit: If given, return at most this many volumes, by name.
        after_name: If given, return only volumes named after this.
    """
    request_body = payloads.VolumeListBody(refresh=refresh,
                                           volume_names=names,
                                           limit=limit,
                                           after_name=after_name)
    await executor.schedule_request_async(
        request_id=request.state.request_id,
        request_name=request_names.RequestName.VOLUME_LIST,
        request_body=request_body,
        func=core.volume_list,
        schedule_type=requests_lib.ScheduleType.SHORT,
        auth_user=request.state.auth_user,
    )


def _check_volumes_writable(auth_user: models.User, names: List[str]) -> None:
    for name in names:
        workspaces_core.check_volume_write_permission(auth_user, name)
    # Deleting one can wipe its host path on every node.
    hostpath_names = [
        name for name in names
        if _is_hostpath(global_user_state.get_volume_by_name(name))
    ]
    if hostpath_names and not permission.is_admin(auth_user.id):
        raise exceptions.PermissionDeniedError(
            'Only an admin can delete k8s-hostpath volumes: '
            f'{", ".join(hostpath_names)}')


def _is_hostpath(record: Optional[Dict[str, Any]]) -> bool:
    return (record is not None and
            record['handle'].type == volume_utils.VolumeType.HOSTPATH.value)


def _check_hostpath_registrable(auth_user: Optional[models.User],
                                volume_type: Optional[str]) -> None:
    """Only an admin may register a volume exposing a node directory."""
    if (auth_user is not None and
            volume_type == volume_utils.VolumeType.HOSTPATH.value and
            not permission.is_admin(auth_user.id)):
        raise exceptions.PermissionDeniedError(
            'k8s-hostpath volumes can only be registered by an admin.')


@router.post('/delete')
async def volume_delete(request: fastapi.Request,
                        volume_delete_body: payloads.VolumeDeleteBody) -> None:
    """Deletes a volume."""
    # Gated by each volume's own workspace, not the caller's active one, as
    # for clusters. In-process callers do their own checks.
    auth_user = request.state.auth_user
    if auth_user is not None:
        try:
            await context_utils.to_thread_with_executor(
                None, _check_volumes_writable, auth_user,
                volume_delete_body.names)
        except exceptions.PermissionDeniedError as e:
            raise fastapi.HTTPException(status_code=403, detail=str(e)) from e
    await executor.schedule_request_async(
        request_id=request.state.request_id,
        request_name=request_names.RequestName.VOLUME_DELETE,
        request_body=volume_delete_body,
        func=core.volume_delete,
        # Volume delete is a lightweight, bounded operation (e.g. a single
        # K8s PVC delete API call, capped by kubernetes.API_TIMEOUT). Use the
        # SHORT queue so it is not starved behind long-running LONG requests
        # like cluster launches.
        schedule_type=requests_lib.ScheduleType.SHORT,
        auth_user=request.state.auth_user,
    )


@contextlib.contextmanager
def _volume_errors_as_400() -> Iterator[None]:
    """Reports volume build/validation failures as a synchronous 400.

    Shared by /validate and /apply so the two cannot disagree on which volumes
    are legal, or on the error shape clients have to parse.
    """
    try:
        yield
    except fastapi.HTTPException:
        # Already a chosen HTTP response; do not re-wrap it as a volume error.
        raise
    except (ValueError, exceptions.PermissionDeniedError,
            exceptions.InvalidUserIdError) as e:
        # The common cases: the volume really is malformed, or the requester
        # may not use it. No stack trace.
        logger.debug(f'Rejecting invalid volume: {e}')
        requests_lib.set_exception_stacktrace(e)
        raise fastapi.HTTPException(
            status_code=400, detail=exceptions.serialize_exception(e)) from e
    except Exception as e:
        # An internal fault lands here too, and would otherwise be reported as
        # the user's mistake with nothing in the server log.
        logger.exception(f'Unexpected error validating a volume: {e}')
        requests_lib.set_exception_stacktrace(e)
        raise fastapi.HTTPException(
            status_code=400, detail=exceptions.serialize_exception(e)) from e


@router.post('/validate')
async def volume_validate(
        request: fastapi.Request,
        volume_validate_body: payloads.VolumeValidateBody) -> None:
    """Validates a volume."""
    # A 400, not a 403: the SDK only surfaces a synchronous 400 from here.
    with _volume_errors_as_400():
        await context_utils.to_thread_with_executor(
            None, _check_hostpath_registrable, request.state.auth_user,
            volume_validate_body.volume_type)
    volume_config = {
        'name': volume_validate_body.name,
        'type': volume_validate_body.volume_type,
        'infra': volume_validate_body.infra,
        'size': volume_validate_body.size,
        'labels': volume_validate_body.labels,
        'config': volume_validate_body.config,
        'use_existing': volume_validate_body.use_existing,
    }

    def validate() -> None:
        # The infra check needs the requester's workspace, resolved as for a
        # scheduled request, as /validate does for tasks.
        with executor.override_request_env_and_config(
                volume_validate_body,
                request.state.request_id,
                request_names.AdminPolicyRequestName.VALIDATE.value,
                sync_refresh=True):
            volume = volume_lib.Volume.from_yaml_config(volume_config)
            volume.validate()
            # As in /volumes/apply: re-applying an existing volume is not
            # held to infra the workspace may have dropped since.
            if (volume.cloud is not None and
                    global_user_state.get_volume_by_name(volume.name) is None):
                core.check_volume_infra_allowed(volume.cloud, volume.region)

    with _volume_errors_as_400():
        context.initialize()
        executor.stamp_request_body(volume_validate_body,
                                    request.state.auth_user)
        # Off the event loop: the override swaps the process environment.
        await asyncio.to_thread(validate)


@router.post('/apply')
async def volume_apply(request: fastapi.Request,
                       volume_apply_body: payloads.VolumeApplyBody) -> None:
    """Creates or registers a volume."""
    with _volume_errors_as_400():
        await context_utils.to_thread_with_executor(
            None, _check_hostpath_registrable, request.state.auth_user,
            volume_apply_body.volume_type)
    volume_cloud = volume_apply_body.cloud
    volume_type = volume_apply_body.volume_type
    volume_config = volume_apply_body.config
    if volume_config is None:
        volume_config = {}
    # Clients send explicit nulls for optional config fields (the dashboard
    # posts `namespace: null` when it is not set). validate_schema only drops
    # None at the top level, so drop them here or the schema rejects them.
    volume_config = {k: v for k, v in volume_config.items() if v is not None}
    volume_config['use_existing'] = volume_apply_body.use_existing

    supported_volume_types = [
        volume_type.value for volume_type in volume_utils.VolumeType
    ]
    if volume_type not in supported_volume_types:
        raise fastapi.HTTPException(
            status_code=400, detail=f'Invalid volume type: {volume_type}')
    cloud = registry.CLOUD_REGISTRY.from_str(volume_cloud)
    if cloud is None:
        raise fastapi.HTTPException(status_code=400,
                                    detail=f'Invalid cloud: {volume_cloud}')
    if volume_type == volume_utils.VolumeType.PVC.value:
        if not cloud.is_same_cloud(clouds.Kubernetes()):
            raise fastapi.HTTPException(
                status_code=400,
                detail='PVC storage is only supported on Kubernetes')
        supported_access_modes = [
            access_mode.value for access_mode in volume_utils.VolumeAccessMode
        ]
        access_mode = volume_config.get('access_mode')
        if access_mode is None:
            volume_config['access_mode'] = (
                volume_utils.VolumeAccessMode.READ_WRITE_ONCE.value)
        elif access_mode not in supported_access_modes:
            raise fastapi.HTTPException(
                status_code=400, detail=f'Invalid access mode: {access_mode}')
    elif volume_type == volume_utils.VolumeType.RUNPOD_NETWORK_VOLUME.value:
        if not cloud.is_same_cloud(clouds.RunPod()):
            raise fastapi.HTTPException(
                status_code=400,
                detail='Runpod network volume is only supported on Runpod')
    elif volume_type == volume_utils.VolumeType.UPCLOUD_FILE_STORAGE.value:
        if not cloud.is_same_cloud(clouds.UpCloud()):
            raise fastapi.HTTPException(
                status_code=400,
                detail='UpCloud file storage is only supported on UpCloud')
    # Validate here rather than trusting each client to call /validate first:
    # the dashboard posts straight to this endpoint.
    with _volume_errors_as_400():
        volume = volume_lib.Volume.from_components(
            name=volume_apply_body.name,
            type=volume_type,
            cloud=volume_cloud,
            region=volume_apply_body.region,
            zone=volume_apply_body.zone,
            size=volume_apply_body.size,
            labels=volume_apply_body.labels,
            use_existing=volume_apply_body.use_existing,
            # `use_existing` was folded into the config above for core; it is
            # not part of the volume config schema.
            config={
                k: v for k, v in volume_config.items() if k != 'use_existing'
            },
        )
        volume.validate()
    # Apply exactly what was validated. A size carrying a unit ('100Gi')
    # normalizes to a different number and the PVC spec appends 'Gi' to
    # whatever it is given; and when the client sends no config at all, the
    # dict holding the defaulted access mode is local to this handler, so
    # without this the worker gets None and cannot build a VolumeConfig.
    volume_apply_body.size = volume.size
    volume_apply_body.config = volume_config

    await executor.schedule_request_async(
        request_id=request.state.request_id,
        request_name=request_names.RequestName.VOLUME_APPLY,
        request_body=volume_apply_body,
        func=core.volume_apply,
        # Volume apply is a lightweight, bounded operation (e.g. a few K8s PVC
        # read/create API calls, each capped by kubernetes.API_TIMEOUT). Use
        # the SHORT queue so it is not starved behind long-running LONG
        # requests like cluster launches.
        schedule_type=requests_lib.ScheduleType.SHORT,
        auth_user=request.state.auth_user,
    )
