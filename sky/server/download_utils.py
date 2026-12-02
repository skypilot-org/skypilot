"""Shared authorization for the per-user directory a request may touch."""

import asyncio
from typing import Optional

import fastapi

from sky import global_user_state
from sky.server.auth import anonymous
from sky.utils import common_utils


async def owner_user_id(request: fastapi.Request,
                        user_hash: Optional[str]) -> str:
    """The user dir this request may touch: the auth id if set, else user_hash.

    The result is joined as a directory component under API_SERVER_CLIENT_DIR by
    the upload and download handlers, so it must be a single safe path
    component. Rejecting a bad value here stops a request from writing into
    another user's tree or escaping the clients dir.

    An anonymous request may not name an authenticated user (one whose users
    row has a type), whose dir holds that user's synced logs.
    """
    user_id = (request.state.auth_user.id
               if request.state.auth_user is not None else user_hash)
    if not common_utils.is_single_path_component(user_id):
        raise fastapi.HTTPException(status_code=400, detail='Invalid user ID')
    assert user_id is not None  # narrowed by the check above
    if anonymous.principal(request) is anonymous.ANONYMOUS_USER:
        user = await asyncio.to_thread(global_user_state.get_user, user_id)
        if user is not None and user.user_type is not None:
            raise fastapi.HTTPException(
                status_code=403,
                detail='Cannot access the files of an authenticated user.')
    return user_id
