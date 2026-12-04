"""REST API client of SkyPilot API server"""

import asyncio
import contextlib
import contextvars
import functools
import html
import os
import re
import time
import typing
from typing import Any, Callable, cast, Optional, TypeVar

import colorama
import urllib3.exceptions

from sky import exceptions
from sky import sky_logging
from sky.adaptors import common as adaptors_common
from sky.server import constants
from sky.server import versions
from sky.utils import common_utils
from sky.utils import rich_utils
from sky.utils import ux_utils

logger = sky_logging.init_logger(__name__)

if typing.TYPE_CHECKING:
    import aiohttp
    import requests

else:
    aiohttp = adaptors_common.LazyImport('aiohttp')
    requests = adaptors_common.LazyImport('requests')

F = TypeVar('F', bound=Callable[..., Any])


class RetryContext:
    """State shared across retry attempts for a single decorated call.

    A single ``RetryContext`` is created in ``retry_transient_errors`` at
    the start of a decorated function call and persists across all retry
    attempts within that call. ``stream_response`` reads/writes it to
    coordinate skip-ahead (``line_processed``) and to report forward
    progress to the decorator (``progress_count``).
    """

    def __init__(self):
        # `line_processed` tracks the high-water mark of line numbers that
        # have been printed to the user, used by resumable streams to skip
        # already-printed lines when the server replays from the beginning
        # on retry.
        self.line_processed = 0
        # `progress_count` is a monotonically increasing counter of lines
        # streamed across all retry attempts. Used by retry_transient_errors
        # to detect whether a retried function made forward progress
        # (regardless of whether the stream is resumable). Without this,
        # non-resumable streams (e.g. `sky jobs logs --controller` with the
        # default --tail 1000) never reset the consecutive-failure counter
        # when the server replays content on each retry.
        self.progress_count = 0


_RETRY_CONTEXT: contextvars.ContextVar[Optional[RetryContext]] = (
    contextvars.ContextVar('retry_context', default=None))

# The largest `limit` the server accepts in a sync call, from the latest
# /api/health; None when it does not answer sync calls. A stale value is
# harmless: servers that do not answer sync calls ignore the header.
_sync_call_max_limit: Optional[int] = None
# Retries of a sync call the server answered with 429, before giving up.
_SYNC_CALL_BUSY_RETRIES = 5
_SYNC_CALL_MAX_RETRY_AFTER_SECONDS = 5.0

_session = requests.Session()
# Tune connection pool size, otherwise the default max is just 10.
adapter = requests.adapters.HTTPAdapter(
    pool_connections=50,
    # Sized for the jobs controller, the heaviest single-process consumer: it
    # can hold one long-lived log stream per job with an in-flight launch
    # request (up to MAX_JOBS_PER_WORKER=200), plus short-lived status polls
    # on top. The pool never blocks (pool_block defaults to False); this cap
    # only bounds how many connections are kept for reuse.
    pool_maxsize=256,
    # We handle retries by ourselves in SDK.
    max_retries=0,
)
_session.mount('http://', adapter)
_session.mount('https://', adapter)

_session.headers[constants.API_VERSION_HEADER] = str(constants.API_VERSION)
_session.headers[constants.VERSION_HEADER] = (
    versions.get_local_readable_version())

# Allow the client type to be set via environment variable, so that a
# client distribution can identify itself.
_client_type = os.environ.get('SKYPILOT_CLIENT_TYPE')
if _client_type:
    _session.headers['X-SkyPilot-Client-Type'] = _client_type

# Enumerate error types that might be transient and can be addressed by
# retrying.
_transient_errors = [
    requests.exceptions.RequestException,
    ConnectionError,
    urllib3.exceptions.HTTPError,
]

_HTML_TITLE_RE = re.compile(r'<title[^>]*>(.*?)</title>',
                            re.IGNORECASE | re.DOTALL)


@contextlib.contextmanager
def _retry_in_context():
    context = RetryContext()
    token = _RETRY_CONTEXT.set(context)
    try:
        yield context
    finally:
        _RETRY_CONTEXT.reset(token)


def get_retry_context() -> Optional[RetryContext]:
    return _RETRY_CONTEXT.get()


def retry_transient_errors(max_retries: int = 3,
                           initial_backoff=1,
                           max_backoff_factor=5,
                           reattaches: bool = False):
    """Decorator that retries a function when a transient error is caught.

    This decorator is mainly used to decorate idempotent SDK functions to make
    it more robust to transient errors.

    Args:
        max_retries: Maximum number of retries
        initial_backoff: Initial backoff time in seconds
        max_backoff_factor: Maximum backoff factor for exponential backoff
        reattaches: Whether a retry of the function re-attaches to a request
            that already exists, rather than submitting a new one. Such a
            function cannot recover from RequestNotResumedError, so it is
            raised instead of retried. A function that submits its request
            again on each call recovers from it like from any interruption.
    """

    def is_transient_error(e: Exception) -> bool:
        if isinstance(e, requests.exceptions.HTTPError):
            # Only server error is considered as transient.
            return e.response.status_code >= 500
        for error in _transient_errors:
            if isinstance(e, error):
                return True
        return False

    def decorator(func: F) -> F:

        @functools.wraps(func)
        def wrapper(*args, **kwargs):
            backoff = common_utils.Backoff(initial_backoff, max_backoff_factor)
            consecutive_failed_count = 0

            with _retry_in_context() as context:
                # Track progress across attempts. We use `progress_count`
                # (lines streamed across all attempts) rather than
                # `line_processed` (high-water mark of original line numbers)
                # so non-resumable streams also reset the failure counter
                # when they make forward progress.
                previous_progress_count = context.progress_count  # should be 0

                def _handle_exception():
                    # If the function made progress on a retry,
                    # clears the backoff and resets the failed retry count.
                    # Otherwise, increments the failed retry count.
                    nonlocal backoff
                    nonlocal consecutive_failed_count
                    nonlocal previous_progress_count
                    if context.progress_count > previous_progress_count:
                        backoff = common_utils.Backoff(initial_backoff,
                                                       max_backoff_factor)
                        previous_progress_count = context.progress_count
                        consecutive_failed_count = 0
                    else:
                        consecutive_failed_count += 1

                while consecutive_failed_count < max_retries:
                    try:
                        return func(*args, **kwargs)
                    # Occurs when the server proactively interrupts the request
                    # during rolling update, we can retry immediately on the
                    # new server.
                    except exceptions.RequestInterruptedError as e:
                        if reattaches and isinstance(
                                e, exceptions.RequestNotResumedError):
                            # The request itself was cancelled by a server
                            # restart and will not run again. A retry would
                            # re-attach to it and get the same error: with the
                            # replayed log counted as progress, that never
                            # stops.
                            raise
                        _handle_exception()
                        if consecutive_failed_count >= max_retries:
                            # Retries exhausted: surface the interruption
                            # instead of falling out of the loop and
                            # silently returning None to the caller.
                            raise
                        logger.debug('Request interrupted. Retry immediately.')
                        continue
                    except Exception as e:  # pylint: disable=broad-except
                        _handle_exception()
                        if consecutive_failed_count >= max_retries:
                            # Retries exhausted.
                            raise
                        if not is_transient_error(e):
                            # Permanent error, no need to retry.
                            raise
                        logger.debug(
                            f'Retry {func.__name__} due to {e}, '
                            f'attempt {consecutive_failed_count}/{max_retries}')
                        # Only sleep if this is not the first retry.
                        # The idea is that if the function made progress on a
                        # retry, we should try again immediately to reduce the
                        # waiting time.
                        if consecutive_failed_count > 0:
                            time.sleep(backoff.current_backoff())

        return cast(F, wrapper)

    return decorator


def _retry_on_server_unavailable(max_wait_seconds: int = 600,
                                 initial_backoff: float = 5.0,
                                 max_backoff_factor: int = 5):
    """Decorator that retries a function when ServerTemporarilyUnavailableError
    is caught.

    This decorator is mainly used to decorate a Restful API call to make
    the API call wait for server recovery when server is temporarily
    unavailable.

    Args:
        max_wait_seconds: Maximum number of seconds to wait for the server to
            be healthy
        initial_backoff: Initial backoff time in seconds
        max_backoff_factor: Maximum backoff factor for exponential backoff

    Notes(dev):
    """

    def _readable_error_msg(message: str) -> str:
        return (f'{colorama.Fore.YELLOW}API server is temporarily '
                f'unavailable: {message}.\nRetrying...'
                f'{colorama.Style.RESET_ALL}')

    def decorator(func: F) -> F:

        @functools.wraps(func)
        def wrapper(*args, **kwargs) -> Any:

            backoff = common_utils.Backoff(
                initial_backoff=initial_backoff,
                max_backoff_factor=max_backoff_factor)
            start_time = time.time()
            attempt = 0

            with _retry_in_context():
                while True:
                    attempt += 1
                    try:
                        return func(*args, **kwargs)
                    except exceptions.ServerTemporarilyUnavailableError as e:
                        # This will cause the status spinner being stopped and
                        # restarted in every retry loop. But it is necessary to
                        # stop the status spinner before retrying func() to
                        # avoid the status spinner get stuck if the func() runs
                        # for a long time without update status, e.g. sky logs.
                        with rich_utils.client_status(
                                _readable_error_msg(e.message)):
                            if time.time() - start_time > max_wait_seconds:
                                # pylint: disable=line-too-long
                                raise exceptions.ServerTemporarilyUnavailableError(
                                    'Timeout waiting for the API server to be '
                                    f'available after {max_wait_seconds}s.') \
                                    from e

                            sleep_time = backoff.current_backoff()
                            time.sleep(sleep_time)
                            logger.debug('The API server is unavailable. '
                                         f'Retrying {func.__name__} '
                                         f'(attempt {attempt}, '
                                         f'backoff {sleep_time}s).')

        return cast(F, wrapper)

    return decorator


def handle_server_unavailable(response: 'requests.Response') -> None:
    """Handle 503 (Service Unavailable) error

    The client get 503 error in the following cases:
    1. The reverse proxy cannot find any ready backend endpoints to serve the
       request, e.g. when there is and rolling-update.
    2. The skypilot API server has temporary resource issue, e.g. when the
       cucurrency of the handling process is exhausted.

    We expect the caller (CLI or SDK) retry on these cases and show clear wait
    message to the user to let user decide whether keep waiting or abort the
    request.
    """
    if response.status_code != 503:
        return

    # error_msg = 'SkyPilot API server is temporarily unavailable. '
    error_msg = ''
    try:
        response_data = response.json()
        if 'detail' in response_data:
            error_msg = response_data['detail']
    except Exception:  # pylint: disable=broad-except
        error_msg = handle_response_text(response)

    with ux_utils.print_exception_no_traceback():
        raise exceptions.ServerTemporarilyUnavailableError(error_msg)


def handle_response_text(response: 'requests.Response') -> str:
    """Handle the plaintext response to get the error message

    There is a special handling for html content which might be returned
    by the reverse proxy to make the error message more user-friendly.
    """
    error_msg = ''
    if isinstance(response, str):
        text, headers = response, {}
    else:
        text = getattr(response, 'text', '')
        headers = getattr(response, 'headers', {}) or {}
    if not isinstance(text, str):
        text = str(text) if text is not None else ''
    if not text:
        return ''
    content_type = headers.get('Content-Type', '')
    is_html = isinstance(content_type, str) and 'html' in (content_type.lower())
    if not is_html:
        stripped = text.lstrip()
        is_html = stripped.startswith('<') and '<title' in stripped.lower()
    if is_html:
        match = _HTML_TITLE_RE.search(text)
        if match:
            title = html.unescape(match.group(1)).strip()
            if title:
                error_msg = title
    if not error_msg:
        error_msg = text
    return error_msg


async def handle_server_unavailable_async(
        response: 'aiohttp.ClientResponse') -> None:
    """Async version: Handle 503 (Service Unavailable) error

    The client get 503 error in the following cases:
    1. The reverse proxy cannot find any ready backend endpoints to serve the
       request, e.g. when there is and rolling-update.
    2. The skypilot API server has temporary resource issue, e.g. when the
       cucurrency of the handling process is exhausted.

    We expect the caller (CLI or SDK) retry on these cases and show clear wait
    message to the user to let user decide whether keep waiting or abort the
    request.
    """
    if response.status != 503:
        return

    error_msg = ''
    try:
        response_data = await response.json()
        if 'detail' in response_data:
            error_msg = response_data['detail']
    except Exception:  # pylint: disable=broad-except
        try:
            text = await response.text()
            if text:
                error_msg = text
        except Exception:  # pylint: disable=broad-except
            pass

    with ux_utils.print_exception_no_traceback():
        raise exceptions.ServerTemporarilyUnavailableError(error_msg)


@_retry_on_server_unavailable()
def request(method,
            url,
            sync_call: bool = False,
            **kwargs) -> 'requests.Response':
    """Send a request to the API server, retry on server temporarily
    unavailable. See request_without_retry for sync_call."""
    return request_without_retry(method, url, sync_call=sync_call, **kwargs)


def set_sync_call_max_limit(max_limit: Optional[int]) -> None:
    """Records whether the server answers sync calls, from its /api/health."""
    global _sync_call_max_limit
    _sync_call_max_limit = max_limit


def get_sync_call_max_limit() -> Optional[int]:
    """The largest `limit` the server answers as a sync call, or None."""
    return _sync_call_max_limit


def is_sync_response(response: 'requests.Response') -> bool:
    """Whether the server answered the request as a sync call."""
    return response.headers.get(constants.SYNC_CALL_HEADER) == '1'


def _allows_sync_call(sync_call: bool, kwargs) -> bool:
    if not sync_call or _sync_call_max_limit is None:
        return False
    body = kwargs.get('json')
    if isinstance(body, dict) and 'limit' in body:
        limit = body['limit']
        return isinstance(limit, int) and 1 <= limit <= _sync_call_max_limit
    return True


def _retry_after_seconds(response: 'requests.Response') -> float:
    try:
        seconds = float(response.headers.get('Retry-After', 1))
    except ValueError:
        seconds = 1.0
    return min(max(seconds, 0.0), _SYNC_CALL_MAX_RETRY_AFTER_SECONDS)


def _send(method, url, sync_call: bool, **kwargs) -> 'requests.Response':
    """Sends a request, as a sync call if asked and the server answers them."""
    if not _allows_sync_call(sync_call, kwargs):
        return _session.request(method, url, **kwargs)
    headers = dict(kwargs.pop('headers', None) or {})
    sync_headers = {**headers, constants.SYNC_CALL_HEADER: '1'}
    for _ in range(_SYNC_CALL_BUSY_RETRIES):
        response = _session.request(method, url, headers=sync_headers, **kwargs)
        if not is_sync_response(response):
            return response
        if response.status_code == 400:
            # These arguments do not allow a sync call: run it in the
            # background like any other request.
            return _session.request(method, url, headers=headers, **kwargs)
        if response.status_code != 429:
            return response
        time.sleep(_retry_after_seconds(response))
    raise exceptions.ServerTemporarilyUnavailableError(
        'SkyPilot API server is busy.')


def request_without_retry(method,
                          url,
                          sync_call: bool = False,
                          **kwargs) -> 'requests.Response':
    """Send a request to the API server without retry.

    sync_call: the caller passes the response to server_common.get_request_id,
    so the server may answer with the result itself (see SYNC_CALL_HEADER).
    The request is resent as is on a refusal, so it must not stream its body.
    """
    response = _send(method, url, sync_call, **kwargs)
    handle_server_unavailable(response)
    # TODO (kyuds): investigate into whether we can remove this as we
    # explicitly set in `get_api_server_status`.
    remote_api_version = response.headers.get(constants.API_VERSION_HEADER)
    remote_version = response.headers.get(constants.VERSION_HEADER)
    if remote_api_version is not None:
        versions.set_remote_api_version(int(remote_api_version))
    if remote_version is not None:
        versions.set_remote_version(remote_version)
    return response


# Async versions of the above functions


async def request_async(session: 'aiohttp.ClientSession', method: str, url: str,
                        **kwargs) -> 'aiohttp.ClientResponse':
    """Send an async request to the API server, retry on server temporarily
    unavailable."""
    max_retries = 3
    initial_backoff = 1.0
    max_backoff_factor = 5

    backoff = common_utils.Backoff(initial_backoff, max_backoff_factor)
    last_exception = Exception('Uknown Exception')  # this will be replaced by e

    for retry_count in range(max_retries):
        try:
            return await request_without_retry_async(session, method, url,
                                                     **kwargs)
        except exceptions.RequestInterruptedError:
            logger.debug('Request interrupted. Retry immediately.')
            continue
        except Exception as e:  # pylint: disable=broad-except
            last_exception = e
            if retry_count >= max_retries - 1:
                # Retries exhausted
                raise

            # Check if this is a transient error (similar to sync version logic)
            is_transient = _is_transient_error_async(e)
            if not is_transient:
                # Permanent error, no need to retry
                raise

            logger.debug(f'Retry async request due to {e}, '
                         f'attempt {retry_count + 1}/{max_retries}')
            await asyncio.sleep(backoff.current_backoff())

    # This should never be reached, but just in case
    raise last_exception


async def request_without_retry_async(session: 'aiohttp.ClientSession',
                                      method: str, url: str,
                                      **kwargs) -> 'aiohttp.ClientResponse':
    """Send an async request to the API server without retry."""
    # Add API version headers for compatibility (like sync version does)
    if 'headers' not in kwargs:
        kwargs['headers'] = {}
    kwargs['headers'][constants.API_VERSION_HEADER] = str(constants.API_VERSION)
    kwargs['headers'][constants.VERSION_HEADER] = (
        versions.get_local_readable_version())

    try:
        response = await session.request(method, url, **kwargs)

        # Handle server unavailability (503 status) - same as sync version
        await handle_server_unavailable_async(response)

        # Set remote API version and version from headers - same as sync version
        remote_api_version = response.headers.get(constants.API_VERSION_HEADER)
        remote_version = response.headers.get(constants.VERSION_HEADER)
        if remote_api_version is not None:
            versions.set_remote_api_version(int(remote_api_version))
        if remote_version is not None:
            versions.set_remote_version(remote_version)

        return response

    except aiohttp.ClientError as e:
        # Convert aiohttp errors to appropriate SkyPilot exceptions
        if isinstance(e, aiohttp.ClientConnectorError):
            raise exceptions.RequestInterruptedError(
                f'Connection failed: {e}') from e
        elif isinstance(e, aiohttp.ClientTimeout):
            raise exceptions.RequestInterruptedError(
                f'Request timeout: {e}') from e
        else:
            raise


def _is_transient_error_async(e: Exception) -> bool:
    """Check if an exception from async request is transient and should be
    retried.

    Mirrors the logic from the sync version's is_transient_error().
    """
    if isinstance(e, aiohttp.ClientError):
        # For response errors, check status code if available
        if isinstance(e, aiohttp.ClientResponseError):
            # Only server error is considered as transient (same as sync
            # version)
            return e.status >= 500
        # Consider connection errors and timeouts as transient
        if isinstance(e, (aiohttp.ClientConnectorError, aiohttp.ClientTimeout)):
            return True

    # Consider server temporarily unavailable as transient
    if isinstance(e, exceptions.ServerTemporarilyUnavailableError):
        return True

    # It is hard to enumerate all other errors that are transient, e.g.
    # broken pipe, connection refused, etc. Instead, it is safer to assume
    # all other errors might be transient since we only retry for 3 times
    # by default. (Same comment as in sync version)
    return True
