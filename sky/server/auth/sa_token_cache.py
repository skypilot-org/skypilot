"""Per-process cache of the DB rows behind service-account Bearer auth.

Holds the token row, its user and its live creators (see
`token_service.load_creator_chain`) for a successfully authenticated token,
keyed by the token's sha256 hash, for
`constants.ENV_VAR_SA_AUTH_CACHE_TTL_SECONDS`. A hit in the last quarter of an
entry's TTL re-reads the rows in the background, so a token in steady use is
not looked up on the request path. Revoking or rotating a token, deleting its
user, or a creator leaving the chain therefore takes effect on each server
process within that TTL. Failed lookups are never cached; a chain that cannot be
verified is, as a refusal.

Accessed only from the server's event loop, so no lock is needed.
"""
import math
import os
from typing import Any, Dict, List, Optional, Tuple

import cachetools

from sky import global_user_state
from sky import models
from sky import sky_logging
from sky.server.auth import db_lookup
from sky.skylet import constants
from sky.users import token_service
from sky.utils import asyncio_utils

logger = sky_logging.init_logger(__name__)

_MAX_ENTRIES = 4096

TokenRow = Dict[str, Any]
# The token row, its user, and its creators (None: chain unverified).
Rows = Tuple[TokenRow, models.User, Optional[List[str]]]


def _get_ttl_seconds() -> float:
    raw = os.environ.get(constants.ENV_VAR_SA_AUTH_CACHE_TTL_SECONDS)
    if raw is None:
        return constants.DEFAULT_SA_AUTH_CACHE_TTL_SECONDS
    error = ValueError(
        f'{constants.ENV_VAR_SA_AUTH_CACHE_TTL_SECONDS}={raw!r} must be a '
        'non-negative number of seconds (0 disables the cache).')
    try:
        seconds = float(raw)
    except ValueError:
        raise error from None
    if not math.isfinite(seconds) or seconds < 0:
        raise error
    return seconds


TTL_SECONDS = _get_ttl_seconds()

# token hash -> (rows, cache time the rows were read).
_entries: 'cachetools.TTLCache[str, Tuple[Rows, float]]' = (cachetools.TTLCache(
    maxsize=_MAX_ENTRIES, ttl=TTL_SECONDS))
# token hash -> cache time before which no background re-read starts. Set
# while a re-read is in flight and after a failed one; bounded like `_entries`.
_next_refresh: 'cachetools.TTLCache[str, float]' = cachetools.TTLCache(
    maxsize=_MAX_ENTRIES, ttl=TTL_SECONDS)
# principal id -> its creators, as in `Rows`. Written with every entry above,
# and read by `service_account_refusal`.
_chains: 'cachetools.TTLCache[str, Optional[List[str]]]' = cachetools.TTLCache(
    maxsize=_MAX_ENTRIES, ttl=TTL_SECONDS)
_MISSING: Any = object()


def fetch_token_and_user(
    token_hash: str, user_id: str
) -> Tuple[Optional[TokenRow], Optional[models.User], Optional[List[str]]]:
    """Read the token row and, if it exists, the user and its creators.
    Sync: DB queries."""
    token_row = global_user_state.get_service_account_token_by_hash(token_hash)
    if token_row is None:
        return None, None, None
    user = global_user_state.get_user(user_id)
    if user is None:
        return token_row, None, None
    return token_row, user, token_service.load_creator_chain(user_id)


def get(token_hash: str) -> Optional[Rows]:
    """The cached rows, re-read in the background near the end of the TTL."""
    entry = _entries.get(token_hash)
    if entry is None:
        return None
    rows, read_at = entry
    now = _entries.timer()
    if (now - read_at >= TTL_SECONDS * 3 / 4 and
            now >= _next_refresh.get(token_hash, 0.0)):
        _next_refresh[token_hash] = now + TTL_SECONDS / 4
        asyncio_utils.run_in_background(_refresh(token_hash, rows[1].id))
    return rows


def put(token_hash: str, rows: Rows) -> None:
    if TTL_SECONDS > 0:
        _entries[token_hash] = (rows, _entries.timer())
        _chains[rows[1].id] = rows[2]


def clear() -> None:
    _entries.clear()
    _next_refresh.clear()
    _chains.clear()


async def chain_refusal(principal_id: str, creators: Optional[List[str]],
                        in_memory: bool) -> Optional[str]:
    """Why a token of `principal_id` is refused (403) given its creators,
    or None. With `in_memory`, reads this process's loaded policy on the
    loop when it knows every role; otherwise reads it off the loop."""
    if creators is None:
        return token_service.CHAIN_UNVERIFIED_DETAIL
    if not creators:
        return None
    if in_memory:
        known, refusal = token_service.refusal_in_memory(principal_id, creators)
        if known:
            return refusal
    return await db_lookup.call_with_deadline(token_service.role_refusal,
                                              principal_id, creators)


async def service_account_refusal(principal_id: str) -> Optional[str]:
    """`token_service.service_account_refusal` with the chain cached for the
    TTL, for callers on the event loop that hold no token (e.g. a session).

    Raises what `db_lookup.call_with_deadline` raises.
    """
    creators = _chains.get(principal_id, _MISSING)
    hit = creators is not _MISSING
    if not hit:
        creators = await db_lookup.call_with_deadline(
            token_service.load_creator_chain, principal_id)
        if TTL_SECONDS > 0:
            _chains[principal_id] = creators
    return await chain_refusal(principal_id, creators, in_memory=hit)


async def _refresh(token_hash: str, user_id: str) -> None:
    try:
        token_row, user, creators = await db_lookup.call_with_deadline(
            fetch_token_and_user, token_hash, user_id)
    except Exception as e:  # pylint: disable=broad-except
        # The entry stays until its TTL; a later hit retries once
        # `_next_refresh` passes.
        logger.debug(f'Failed to refresh a cached service account token: {e}')
        return
    _next_refresh.pop(token_hash, None)
    if token_row is None or user is None:
        _entries.pop(token_hash, None)
    else:
        put(token_hash, (token_row, user, creators))
