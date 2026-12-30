"""Common data structures and constants used in the API."""

import dataclasses
import enum
import functools
from http.cookiejar import CookieJar
from http.cookiejar import MozillaCookieJar
import ipaddress
import os
import pathlib
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import typing
from typing import (Any, Callable, cast, Dict, Generic, List, Literal, Optional,
                    Tuple, TypeVar, Union)
import urllib.parse
from urllib.request import Request

import bcrypt
import cachetools
import click
import colorama
import filelock
from packaging import version as version_lib
from passlib import context as passlib_context
from typing_extensions import ParamSpec

from sky import exceptions
from sky import sky_logging
from sky import skypilot_config
from sky.adaptors import common as adaptors_common
from sky.client import service_account_auth
from sky.data import data_utils
from sky.server import constants as server_constants
from sky.server import rest
from sky.server import versions
from sky.server.blob import blob_storage as bs
from sky.skylet import constants
from sky.skylet import runtime_utils
from sky.usage import usage_lib
from sky.utils import annotations
from sky.utils import common_utils
from sky.utils import env_options
from sky.utils import rich_utils
from sky.utils import ux_utils
from sky.utils import yaml_utils
from sky.utils.db import sqlalchemy_deps
from sky.workspaces import constants as workspace_constants

if typing.TYPE_CHECKING:
    import aiohttp
    import pydantic
    import requests
    import yarl

    from sky import dag as dag_lib
    from sky import models
else:
    aiohttp = adaptors_common.LazyImport('aiohttp')
    pydantic = adaptors_common.LazyImport('pydantic')
    requests = adaptors_common.LazyImport('requests')

DEFAULT_SERVER_PORT = 46580


def get_local_api_server_port() -> int:
    """Port of the local API server.

    Defaults to 46580 and can be overridden with the
    SKYPILOT_API_SERVER_LOCAL_PORT environment variable, which both the
    client and the server honor. Together with SKY_RUNTIME_DIR this allows
    running multiple isolated API servers on the same machine.
    """
    port_str = os.environ.get(constants.SKY_API_SERVER_LOCAL_PORT_ENV_VAR)
    if port_str is None:
        return DEFAULT_SERVER_PORT
    try:
        return int(port_str)
    except ValueError:
        with ux_utils.print_exception_no_traceback():
            raise ValueError(
                f'Invalid {constants.SKY_API_SERVER_LOCAL_PORT_ENV_VAR} '
                f'value: {port_str!r}. Expected an integer port '
                'number.') from None


def get_default_server_url() -> str:
    """Default URL of the local API server, honoring the port override."""
    return f'http://127.0.0.1:{get_local_api_server_port()}'


def _host_to_url_host(host: str) -> str:
    """Formats a host for use in a URL, bracketing IPv6 literals.

    IPv6 addresses must be wrapped in square brackets when used in a URL
    (RFC 3986), e.g. ``http://[::1]:46580``. IPv4 addresses and hostnames are
    returned unchanged.
    """
    if ':' in host and not host.startswith('['):
        return f'[{host}]'
    return host


# Hosts that the API server can bind to when running locally. ``::`` (and its
# loopback ``::1``) enable IPv6 / dual-stack binding.
AVAILBLE_LOCAL_API_SERVER_HOSTS = [
    '0.0.0.0', 'localhost', '127.0.0.1', '::', '::1'
]


def get_available_local_api_server_urls() -> List[str]:
    """URLs at which a locally-started API server may be addressed."""
    port = get_local_api_server_port()
    return [
        f'http://{_host_to_url_host(host)}:{port}'
        for host in AVAILBLE_LOCAL_API_SERVER_HOSTS
    ]


API_SERVER_CMD = '-m sky.server.server'
# The client dir on the API server for storing user-specific data, such as file
# mounts, logs, etc. This dir is ephemeral and will be cleaned up when the API
# server is restarted. The '~' form is deliberate: paths under this dir also
# appear in wire responses (e.g., sync-down log paths) that clients
# prefix-match machine-independently. When SKY_RUNTIME_DIR is set, the dir is
# anchored there instead, so that one API server restarting does not wipe the
# transient client state of another server on the same machine.
API_SERVER_CLIENT_DIR = pathlib.Path(
    runtime_utils.runtime_tilde_path('~/.sky/api_server/clients'))
RETRY_COUNT_ON_TIMEOUT = 3
# Longest error text taken from a failed health check's response body.
_HEALTH_CHECK_MAX_REASON_LENGTH = 200

# The maximum time to wait for the API server to start, set to a conservative
# value that unlikely to reach since the server might be just starting slowly
# (e.g. in high contention env) and we will exit eagerly if server exit.
WAIT_APISERVER_START_TIMEOUT_SEC = 60

_LOCAL_API_SERVER_RESTART_HINT = (
    f'{colorama.Fore.YELLOW}The local SkyPilot API server is not compatible '
    'with the client. Please restart the API server with:\n'
    f'{colorama.Style.BRIGHT}sky api stop; sky api start'
    f'{colorama.Style.RESET_ALL}')
_SERVER_INSTALL_VERSION_MISMATCH_WARNING = (
    f'{colorama.Fore.YELLOW}SkyPilot API server version does not match the '
    'installation on disk:\n'
    f'{colorama.Style.RESET_ALL}'
    f'{colorama.Style.DIM}'
    'running API server version: {server_version}\n'
    'installed API server version: {version_on_disk}\n'
    f'{colorama.Style.RESET_ALL}'
    f'{colorama.Fore.YELLOW}This can happen if you upgraded SkyPilot without '
    'restarting the API server.'
    f'{colorama.Style.RESET_ALL}')

T = TypeVar('T')
P = ParamSpec('P')


class RequestId(str, Generic[T]):
    # (status code, body) when the server answered a sync call in its response.
    sync_response: Optional[Tuple[int, Any]] = None


ApiVersion = Optional[str]

logger = sky_logging.init_logger(__name__)

hinted_for_server_install_version_mismatch = False
_upgrade_hint_shown = False
# Cached from the latest health check response. Used to determine whether
# to include client user hash in usage reports and request env vars.
basic_auth_enabled: bool = False
# Cached client user hash (machine-local identity), computed once.
client_user_hash: Optional[str] = None


class _PasswordContext:
    """Hashes and verifies basic-auth passwords.

    New passwords are hashed with bcrypt. The other schemes are accepted for
    hashes made with htpasswd, such as the initial admin user from
    SKYPILOT_INITIAL_BASIC_AUTH (`htpasswd -nb` defaults to apr_md5_crypt) and
    users imported from a file.

    bcrypt hashes go through the bcrypt package directly instead of passlib.
    passlib is unmaintained and its bcrypt backend breaks on bcrypt>=5.0 (its
    startup self-test hashes a secret longer than 72 bytes, which bcrypt now
    rejects) and logs a traceback on bcrypt>=4.1.
    """

    _BCRYPT_PREFIXES = ('$2$', '$2a$', '$2b$', '$2y$')
    # bcrypt only uses the first 72 bytes of a password. bcrypt<5.0 dropped
    # the rest silently and bcrypt>=5.0 raises, so truncate here to keep
    # hashes created by older versions valid.
    _BCRYPT_MAX_PASSWORD_BYTES = 72

    def __init__(self) -> None:
        self._htpasswd_ctx = passlib_context.CryptContext([
            'sha256_crypt', 'sha512_crypt', 'des_crypt', 'apr_md5_crypt',
            'ldap_sha1'
        ])

    def _bcrypt_secret(self, password: str) -> bytes:
        return password.encode('utf-8')[:self._BCRYPT_MAX_PASSWORD_BYTES]

    def _legacy_bcrypt_args(self, password: str,
                            password_hash: str) -> Tuple[bytes, str]:
        """Maps a legacy $2$ hash to the $2a$ algorithm, as passlib did.

        The bcrypt package does not accept $2$ hashes. $2$ gives the same
        result as $2a$ with the password repeated to fill all 72 bytes.
        """
        secret = password.encode('utf-8')
        if secret:
            repeats = self._BCRYPT_MAX_PASSWORD_BYTES // len(secret) + 1
            secret = secret * repeats
        return (secret[:self._BCRYPT_MAX_PASSWORD_BYTES],
                '$2a$' + password_hash[len('$2$'):])

    def hash(self, password: str) -> str:
        return bcrypt.hashpw(self._bcrypt_secret(password),
                             bcrypt.gensalt()).decode('ascii')

    def identify(self, password_hash: str) -> Optional[str]:
        """Returns the scheme of a hash, or None if it is not a known hash."""
        if password_hash.startswith(self._BCRYPT_PREFIXES):
            return 'bcrypt'
        return self._htpasswd_ctx.identify(password_hash)

    def verify(self, password: str, password_hash: str) -> bool:
        if password_hash.startswith('$2$'):
            secret, password_hash = self._legacy_bcrypt_args(
                password, password_hash)
            return bcrypt.checkpw(secret, password_hash.encode('ascii'))
        if password_hash.startswith(self._BCRYPT_PREFIXES):
            return bcrypt.checkpw(self._bcrypt_secret(password),
                                  password_hash.encode('ascii'))
        return self._htpasswd_ctx.verify(password, password_hash)


crypt_ctx = _PasswordContext()


class ApiServerStatus(enum.Enum):
    HEALTHY = 'healthy'
    UNHEALTHY = 'unhealthy'
    VERSION_MISMATCH = 'version_mismatch'
    NEEDS_AUTH = 'needs_auth'


@dataclasses.dataclass
class ApiServerInfo:
    """What the API server reports in /api/health."""
    status: ApiServerStatus
    api_version: ApiVersion = None
    version: Optional[str] = None
    version_on_disk: Optional[str] = None
    commit: Optional[str] = None
    user: Optional[Dict[str, Any]] = None
    basic_auth_enabled: bool = False
    error: Optional[str] = None
    latest_version: Optional[str] = None
    sync_call_max_limit: Optional[int] = None


def check_and_print_upgrade_hint(api_server_info: ApiServerInfo,
                                 endpoint: str) -> None:
    """Check for newer SkyPilot version and print upgrade hint if available.

    This function checks the API server info for latest_version and prints
    an upgrade hint if a newer version is available. It only shows the hint
    once per CLI session.

    Args:
        api_server_info: The API server info containing version information.
        endpoint: The endpoint URL of the API server.
    """
    global _upgrade_hint_shown

    # Skip if we've already shown the hint
    if _upgrade_hint_shown:
        return

    # Skip if no latest version info
    if not api_server_info.latest_version:
        return

    latest_version = api_server_info.latest_version
    current_version = api_server_info.version or 'unknown'

    # Skip if current version is unknown (can't compare)
    if current_version == 'unknown':
        return

    # Compare versions - only show hint if latest is actually newer
    try:
        if version_lib.parse(latest_version) <= version_lib.parse(
                current_version):
            return
    except version_lib.InvalidVersion as e:
        logger.debug(f'Failed to parse version string(s): {e}')
        return

    # Check if API server is local or remote
    is_local = is_api_server_local(endpoint)

    _upgrade_hint_shown = True

    # Build the hint message
    hint_lines = [
        f'{colorama.Fore.YELLOW}'
        f'💡 A new version of SkyPilot is available: {latest_version} '
        f'(you have {current_version})'
        f'{colorama.Style.RESET_ALL}',
    ]

    # Add server-specific instructions
    if is_local:
        # Server only returns stable releases, so always
        # use stable upgrade command
        upgrade_command = 'pip install --upgrade skypilot'

        hint_lines.extend([
            f'{ux_utils.INDENT_SYMBOL}Upgrade with: '
            f'{colorama.Fore.CYAN}{upgrade_command}'
            f'{colorama.Style.RESET_ALL}',
            f'{ux_utils.INDENT_LAST_SYMBOL}'
            'After upgrading, restart the API server: '
            f'{colorama.Fore.CYAN}sky api stop && sky api start'
            f'{colorama.Style.RESET_ALL}',
        ])
    else:
        hint_lines.append(
            f'{ux_utils.INDENT_LAST_SYMBOL}Note: This is a remote API server. '
            f'Please upgrade SkyPilot on the server side via your deployment '
            f'method.'
            f'{colorama.Style.RESET_ALL}')

    click.echo('\n'.join(hint_lines), err=True)


def get_api_cookie_jar_path() -> pathlib.Path:
    """Returns the Path to the API cookie jar file."""
    return pathlib.Path(
        os.environ.get(server_constants.API_COOKIE_FILE_ENV_VAR,
                       server_constants.API_COOKIE_FILE_DEFAULT_LOCATION)
    ).expanduser().resolve()


def get_api_cookie_jar() -> requests.cookies.RequestsCookieJar:
    """Returns the cookie jar used by the client to access the API server."""
    cookie_jar = requests.cookies.RequestsCookieJar()
    cookie_path = get_api_cookie_jar_path()
    if cookie_path.exists():
        file_cookie_jar = MozillaCookieJar(cookie_path)
        file_cookie_jar.load()
        cookie_jar.update(file_cookie_jar)
    return cookie_jar


def get_cookie_header_for_url(url: str) -> Dict[str, str]:
    """Extract Cookie header value from a cookie jar for a specific URL"""
    cookies = get_api_cookie_jar()
    if not cookies:
        return {}

    # Use urllib Request to do URL-aware cookie filtering
    request = Request(url)
    cookies.add_cookie_header(request)
    cookie_header = request.get_header('Cookie')

    if cookie_header is None:
        return {}
    return {'Cookie': cookie_header}


def set_api_cookie_jar(cookie_jar: CookieJar,
                       create_if_not_exists: bool = True) -> None:
    """Updates the file cookie jar with the given cookie jar."""
    if len(cookie_jar) == 0:
        return
    cookie_path = get_api_cookie_jar_path()
    if not cookie_path.exists() and not create_if_not_exists:
        # if the file doesn't exist and we don't want to create it, do nothing
        return
    if not cookie_path.parent.exists():
        cookie_path.parent.mkdir(parents=True, exist_ok=True)

    # Writing directly to the cookie jar path can race with other processes that
    # are reading the cookie jar, making it look malformed. Instead, write to a
    # temporary file and then move it to the final location.
    # Avoid hardcoding the tmp file path, since it could cause a race with other
    # processes that are also writing to the tmp file.
    with tempfile.NamedTemporaryFile(dir=cookie_path.parent,
                                     delete=False) as tmp_file:
        tmp_cookie_path = tmp_file.name
    file_cookie_jar = MozillaCookieJar(tmp_cookie_path)
    if cookie_path.exists():
        file_cookie_jar.load(str(cookie_path))

    for cookie in cookie_jar:
        file_cookie_jar.set_cookie(cookie)
    file_cookie_jar.save()

    # Move the temporary file to the final location.
    os.replace(tmp_cookie_path, cookie_path)


def get_cookies_from_response(
        response: 'requests.Response') -> requests.cookies.RequestsCookieJar:
    """Returns the cookies from the API server response."""
    server_url = get_server_url()
    cookies = response.cookies
    for prev_resp in response.history:
        for cookie in prev_resp.cookies:
            if cookie.domain in server_url:
                cookies.set_cookie(cookie)
    return cookies


def _check_impersonation_supported(path: str, server_url: str) -> None:
    """Refuses to impersonate on a server that would ignore the header.

    Until a response has told the client the server's version, asks with a
    health check first. The server ignores the header on health checks, so
    that one is safe to send before the version is known.
    """
    if (versions.get_remote_api_version() is None and
            not path.startswith('/api/health')):
        get_api_server_status(server_url)
    remote_api_version = versions.get_remote_api_version()
    if (remote_api_version is not None and remote_api_version <
            server_constants.MIN_IMPERSONATION_API_VERSION):
        with ux_utils.print_exception_no_traceback():
            raise exceptions.APINotSupportedError(
                'Acting as another user is not supported by the remote API '
                f'server version {versions.get_remote_version()!r}. Please '
                'upgrade the remote server.')


def _prepare_authenticated_request_params(
        path: str,
        server_url: Optional[str] = None,
        **kwargs) -> Tuple[str, Dict[str, Any]]:
    """Prepare common parameters for authenticated requests (sync or async).

    Returns:
        Tuple of (url, updated_kwargs)
    """
    if server_url is None:
        server_url = get_server_url()

    # Prepare headers and URL for service account authentication
    headers = service_account_auth.get_service_account_headers(server_url)
    if server_constants.IMPERSONATE_USER_HEADER in headers:
        _check_impersonation_supported(path, server_url)

    # Merge with existing headers
    if 'headers' in kwargs:
        headers.update(kwargs['headers'])
    kwargs['headers'] = headers

    # Always use the same URL regardless of authentication type
    # OAuth2 proxy will handle authentication based on headers
    url = f'{server_url}/{path}' if not path.startswith(
        '/') else f'{server_url}{path}'

    # Use cookie authentication if no Bearer token present
    if not headers.get('Authorization') and 'cookies' not in kwargs:
        kwargs['cookies'] = get_api_cookie_jar()

    return url, kwargs


def _cookie_jar_of_sync_client_request(
    cookie_jar: 'requests.cookies.RequestsCookieJar'
) -> 'requests.cookies.RequestsCookieJar':
    """Returns the jar the synchronous client sends one request from.

    `requests` does not look the cookies up in the jar it is given, but in a
    copy of it (Session.prepare_request). Copying a jar puts its cookies in
    the jar's iteration order, which is sorted on Python 3.9 and decides the
    order of same-path cookies in the header. `requests` copies the jar again
    for every hop of a redirect, and then adds the cookies that the response
    of the previous hop set (see _add_response_cookies()).
    """
    return requests.cookies.merge_cookies(requests.cookies.RequestsCookieJar(),
                                          cookie_jar)


def _cookie_header_of_sync_client(
        jar_as_sent: 'requests.cookies.RequestsCookieJar',
        url: str) -> Optional[str]:
    """Returns the Cookie header the synchronous client sends to the URL.

    This is the lookup `requests` does when it sends a request with the jar:
    the jar's cookie policy picks the unexpired cookies whose domain and path
    match the URL, and Secure cookies only for HTTPS. Returns None if no
    cookie in the jar applies to the URL.

    Args:
        jar_as_sent: The jar of the request, from
            _cookie_jar_of_sync_client_request(). The lookup drops its
            expired cookies.
        url: The URL the request goes to.
    """
    try:
        prepared_request = requests.Request('GET', url).prepare()
    except requests.exceptions.RequestException as e:
        logger.debug(f'Not sending cookies to {redact_url_password(url)}: '
                     f'{e}')
        return None
    return requests.cookies.get_cookie_header(jar_as_sent, prepared_request)


# The response statuses that aiohttp and `requests` follow as a redirect.
_REDIRECT_STATUSES = (301, 302, 303, 307, 308)


class _SetCookieHeaders:
    """The part of a response that http.cookiejar reads: its headers."""

    def __init__(self, headers: Any) -> None:
        self._headers = headers

    def info(self) -> '_SetCookieHeaders':
        return self

    def get_all(self, name: str, default: Any = None) -> Any:
        return self._headers.getall(name, default)


def _add_response_cookies(jar_as_sent: 'requests.cookies.RequestsCookieJar',
                          url: str, response_headers: Any) -> None:
    """Adds the cookies that a response sets to the jar of the request.

    `requests` does this with the response of each redirect hop
    (Session.resolve_redirects), so a cookie set by a redirect is sent on the
    next hop if its scope allows. The jar's cookie policy decides which
    cookies the response at `url` may set.
    """
    try:
        prepared_request = requests.Request('GET', url).prepare()
    except requests.exceptions.RequestException as e:
        logger.debug('Not taking cookies from the response of '
                     f'{redact_url_password(url)}: {e}')
        return
    # http.cookiejar is typed for urllib's own request and response. It only
    # uses the response's info().get_all() and the request interface that
    # `requests` adapts with MockRequest (requests.cookies).
    jar_as_sent.extract_cookies(
        typing.cast(Any, _SetCookieHeaders(response_headers)),
        typing.cast(Any, requests.cookies.MockRequest(prepared_request)))


def _credentials_per_hop_middleware(
    url: str,
    cookie_jar: Optional['requests.cookies.RequestsCookieJar'],
    keep_first_cookie_header: bool = False
) -> Callable[['aiohttp.ClientRequest', Any], Any]:
    """Returns an aiohttp client middleware that scopes credentials per hop.

    aiohttp calls a client middleware for each request it sends, which
    includes every hop of a redirect. For each of them, this middleware:

    - Sends the cookies of `cookie_jar` the way the synchronous client does.
      The Cookie header is what the jar's cookie policy gives for the URL of
      that hop, and nothing else. The jar is deliberately not passed to
      aiohttp as `cookies`: that is a plain name-to-value mapping, so it has
      no domain, path, Secure flag or expiry, and depending on the aiohttp
      version it is sent on to the target of a redirect.
    - Adds the cookies that the response of a hop sets to the cookies of the
      following hops, as the synchronous client does.
    - Applies the cookie policy to the URL the synchronous client would
      apply it to. That is the URL as given for the first request, and for
      a hop of a redirect the Location header resolved against the previous
      one, which keeps a `user:password@` part across a relative redirect.
    - Removes the Authorization header from a hop that leaves the origin of
      the first request (another scheme, host or port). aiohttp does this
      itself when it follows a redirect, so this only matters if something
      adds the header again.

    Args:
        url: The URL of the first request, as the synchronous client would be
            given it.
        cookie_jar: The cookie jar to send cookies from. If None, the Cookie
            header is left as it is.
        keep_first_cookie_header: The caller set a Cookie header itself. As
            in the synchronous client, the jar then adds nothing to the first
            request. Hops of a redirect get the jar's cookies.
    """
    first_hop_url: Optional['yarl.URL'] = None
    jar_as_sent: Optional['requests.cookies.RequestsCookieJar'] = None
    # Set once a response was a redirect: the URL `requests` would request
    # next, which is where it applies the cookie policy.
    redirect_url: Optional[str] = None

    def is_redirect_target(request_url: 'yarl.URL') -> bool:
        """Whether the request is the hop that redirect_url describes."""
        if redirect_url is None:
            return False
        try:
            # aiohttp requests the URL without `user:password@` and fragment.
            # request_url is a yarl.URL; build the other one from its type,
            # so that yarl is not imported here.
            expected = type(request_url)(redirect_url).with_user(None)
        except (TypeError, ValueError):
            return False
        return expected.with_fragment(None) == request_url.with_fragment(None)

    async def middleware(request: 'aiohttp.ClientRequest',
                         handler: Any) -> 'aiohttp.ClientResponse':
        nonlocal first_hop_url, jar_as_sent, redirect_url
        # aiohttp removes `user:password@` from the URL it requests. The
        # synchronous client applies the cookie policy to the URL as it was
        # given, and to the redirect targets it derives from it.
        if is_redirect_target(request.url):
            assert redirect_url is not None
            is_first_hop = False
            policy_url = redirect_url
        elif first_hop_url is None or request.url == first_hop_url:
            # The first request, or the same request sent again: a caller
            # that retries sends the request through this middleware again.
            # Start from the jar of the caller, with no redirect pending.
            first_hop_url = request.url
            is_first_hop = True
            policy_url = url
            redirect_url = None
            jar_as_sent = (None if cookie_jar is None else
                           _cookie_jar_of_sync_client_request(cookie_jar))
        else:
            is_first_hop = False
            policy_url = str(request.url)

        if jar_as_sent is not None and not (is_first_hop and
                                            keep_first_cookie_header):
            cookie_header = _cookie_header_of_sync_client(
                jar_as_sent, policy_url)
            request.headers.popall('Cookie', None)
            if cookie_header is not None:
                request.headers['Cookie'] = cookie_header

        # Set by the first request, which always takes the branch above.
        assert first_hop_url is not None
        if request.url.origin() != first_hop_url.origin():
            request.headers.popall('Authorization', None)

        response = await handler(request)
        if jar_as_sent is not None:
            # As `requests` does for the next hop: a new copy of the jar,
            # then the cookies of this response.
            jar_as_sent = _cookie_jar_of_sync_client_request(jar_as_sent)
            _add_response_cookies(jar_as_sent, policy_url, response.headers)
        redirect_url = None
        # aiohttp takes the target of a redirect from Location, or else from
        # the URI header.
        location = (response.headers.get('Location') or
                    response.headers.get('URI'))
        if response.status in _REDIRECT_STATUSES and location:
            try:
                redirect_url = urllib.parse.urljoin(policy_url, location)
            except ValueError as e:
                # Only the cookie policy needs this URL. Whether and how the
                # redirect is followed is up to aiohttp and the caller.
                logger.debug('Could not resolve the redirect target of '
                             f'{redact_url_password(policy_url)}: {e}')
        return response

    return middleware


def make_authenticated_request(method: str,
                               path: str,
                               server_url: Optional[str] = None,
                               retry: bool = True,
                               sync_call: bool = False,
                               **kwargs) -> 'requests.Response':
    """Make an authenticated HTTP request to the API server.

    Automatically handles service account token authentication or cookie-based
    authentication based on what's available.

    Args:
        method: HTTP method (GET, POST, etc.)
        path: API path (e.g., '/api/v1/status')
        server_url: Server URL, defaults to configured server
        retry: Whether to retry on transient errors
        sync_call: Whether the server may answer with the request's result
            in the response; see rest.request_without_retry.
        **kwargs: Additional arguments to pass to requests

    Returns:
        requests.Response object
    """
    url, kwargs = _prepare_authenticated_request_params(path, server_url,
                                                        **kwargs)

    # Make the request
    if retry:
        return rest.request(method, url, sync_call=sync_call, **kwargs)
    else:
        assert method == 'GET', 'Only GET requests can be done without retry'
        return rest.request_without_retry(method,
                                          url,
                                          sync_call=sync_call,
                                          **kwargs)


async def make_authenticated_request_async(
        session: 'aiohttp.ClientSession',
        method: str,
        path: str,
        server_url: Optional[str] = None,
        retry: bool = True,
        **kwargs) -> 'aiohttp.ClientResponse':
    """Make an authenticated async HTTP request to the API server using aiohttp.

    Automatically handles service account token authentication or cookie-based
    authentication based on what's available.

    Example usage:
        async with aiohttp.ClientSession() as session:
            response = await make_authenticated_request_async(
                session, 'GET', '/api/v1/status')
            data = await response.json()

    Args:
        session: aiohttp ClientSession to use for the request
        method: HTTP method (GET, POST, etc.)
        path: API path (e.g., '/api/v1/status')
        server_url: Server URL, defaults to configured server
        retry: Whether to retry on transient errors
        **kwargs: Additional arguments to pass to aiohttp

    Returns:
        aiohttp.ClientResponse object

    Raises:
        aiohttp.ClientError: For HTTP-related errors
        exceptions.ServerTemporarilyUnavailableError: When server returns 503
        exceptions.RequestInterruptedError: When request is interrupted
    """
    url, kwargs = _prepare_authenticated_request_params(path, server_url,
                                                        **kwargs)

    # A cookie jar is not passed to aiohttp: a middleware sends its cookies
    # per hop instead, see _credentials_per_hop_middleware(). Cookies the
    # caller passes in another form are left to aiohttp, as before.
    cookie_jar = None
    if isinstance(kwargs.get('cookies'), requests.cookies.RequestsCookieJar):
        cookie_jar = kwargs.pop('cookies')
    caller_set_cookie_header = any(
        name.lower() == 'cookie' for name in kwargs['headers'])
    middlewares = kwargs.get('middlewares')
    if middlewares is None:
        # aiohttp uses per-request middlewares in place of the session's own,
        # so keep the session's in front of ours.
        middlewares = getattr(session, '_middlewares', ())
        if not isinstance(middlewares, (tuple, list)):
            middlewares = ()
    kwargs['middlewares'] = (*middlewares,
                             _credentials_per_hop_middleware(
                                 url, cookie_jar, caller_set_cookie_header))

    # Convert params to strings for aiohttp compatibility
    if 'params' in kwargs and kwargs['params'] is not None:
        normalized_params = {}
        for key, value in kwargs['params'].items():
            if isinstance(value, bool):
                normalized_params[key] = str(value).lower()
            elif value is not None:
                normalized_params[key] = str(value)
            # Skip None values
        kwargs['params'] = normalized_params

    # Make the request
    if retry:
        return await rest.request_async(session, method, url, **kwargs)
    else:
        assert method == 'GET', 'Only GET requests can be done without retry'
        return await rest.request_without_retry_async(session, method, url,
                                                      **kwargs)


# A URL scheme at the start of an endpoint (RFC 3986), e.g. `https://`.
_URL_SCHEME_RE = re.compile(r'[A-Za-z][A-Za-z0-9+.-]*://')


def add_default_scheme(endpoint: str) -> str:
    """Returns the endpoint with https:// added if it has no scheme.

    An empty endpoint is returned as-is.
    """
    if not endpoint or _URL_SCHEME_RE.match(endpoint):
        return endpoint
    return f'https://{endpoint}'


@annotations.lru_cache(scope='global')
def get_server_url(host: Optional[str] = None) -> str:
    endpoint = get_default_server_url()
    if host is not None:
        endpoint = (f'http://{_host_to_url_host(host)}:'
                    f'{get_local_api_server_port()}')

    # A jobs/serve controller always calls the API server on its own host, so
    # its requests reach the server from loopback, never a configured remote
    # endpoint.
    if os.environ.get(constants.OVERRIDE_CONSOLIDATION_MODE) is not None:
        return endpoint.rstrip('/')
    url = os.environ.get(
        constants.SKY_API_SERVER_URL_ENV_VAR,
        skypilot_config.get_nested(('api_server', 'endpoint'), endpoint))
    return add_default_scheme(url).rstrip('/')


# Shown in place of a basic-auth password when a server URL is printed for
# humans to read (banners, status lines). Chosen to be obviously not a real
# password so nobody mistakes it for one.
_REDACTED_PASSWORD = '<redacted>'


def redact_url_password(url: str) -> str:
    """Masks the basic-auth password embedded in a server URL, if any.

    An API server endpoint can be configured with inline basic-auth
    credentials, e.g. ``http://user:password@host:8080``. Echoing that URL
    verbatim leaks the password into the terminal, logs, and -- when sky is
    driven by an agent -- the agent's transcript. Use this only for the
    human-readable places that display the URL; keep the real URL for anything
    that has to connect or that the user needs to copy back into a command.

    The username, scheme, host, port and path are preserved so the output is
    still useful; only the password is replaced. Strings that are not URLs, or
    URLs without a password, are returned unchanged.
    """
    try:
        parsed = urllib.parse.urlsplit(url)
        if not parsed.password:
            return url
        # urlsplit does not validate the port; SplitResult.port only raises
        # when it is read, so keep that read inside the guard too.
        port = parsed.port
    except ValueError:
        # Not something urlsplit can make sense of (e.g. a bad port); still
        # mask a password found between '://' and the last '@' of the
        # authority.
        return _hide_url_password(url, url)

    # urlsplit strips the brackets off an IPv6 literal, so add them back when
    # rebuilding the authority or the ':port' becomes ambiguous.
    host = parsed.hostname or ''
    if is_ipv6_host(host):
        host = f'[{host}]'
    netloc = f'{parsed.username or ""}:{_REDACTED_PASSWORD}@{host}'
    if port is not None:
        netloc += f':{port}'
    return urllib.parse.urlunsplit(
        (parsed.scheme, netloc, parsed.path, parsed.query, parsed.fragment))


def _split_userinfo(url: str) -> Optional[Tuple[str, str, str]]:
    """Splits a URL into (text before, userinfo, text after the '@').

    Uses plain string operations so that it also works on URLs urlsplit
    rejects. Returns None if the URL has no userinfo.
    """
    scheme, sep, after_scheme = url.partition('://')
    if not sep:
        return None
    end = len(after_scheme)
    for char in '/?#':
        index = after_scheme.find(char)
        if index != -1:
            end = min(end, index)
    userinfo, at, host = after_scheme[:end].rpartition('@')
    if not at:
        return None
    return f'{scheme}://', userinfo, f'{host}{after_scheme[end:]}'


def _hide_url_password(text: str, url: str) -> str:
    """Masks the basic-auth password of `url` wherever it appears in `text`,
    e.g. in an error message that quotes the URL."""
    parts = _split_userinfo(url)
    if parts is None:
        return text
    password = parts[1].partition(':')[2]
    if not password:
        return text
    for secret in (password, urllib.parse.unquote(password)):
        text = text.replace(f':{secret}@', f':{_REDACTED_PASSWORD}@')
    return text


def _health_check_command(url: str) -> str:
    """Returns a curl command that checks the server's health.

    A basic-auth password in the URL is left out: `curl -u` prompts for it.
    A username that curl would misread or that has control characters is
    left out too.
    """
    parts = _split_userinfo(url)
    if parts is None or ':' not in parts[1]:
        return f'curl {url}/api/health'
    before, userinfo, after = parts
    user = urllib.parse.unquote(userinfo.partition(':')[0])
    if ':' in user or not user.isprintable():
        return f'curl {before}{after}/api/health'
    return f'curl -u {shlex.quote(user)} {before}{after}/api/health'


# Wildcard bind addresses (0.0.0.0 / ::) are valid to *bind* but are not
# reliable *connect* targets (Windows rejects them; macOS rejects :: with
# bindv6only=1). When dialing a server we just started locally, translate the
# wildcard to the loopback of the same family. Loopback/hostname inputs pass
# through unchanged.
_BIND_HOST_TO_LOOPBACK = {'0.0.0.0': '127.0.0.1', '::': '::1'}


def _reachable_local_host(host: str) -> str:
    return _BIND_HOST_TO_LOOPBACK.get(host, host)


def is_ipv6_host(host: str) -> bool:
    """True if ``host`` is an IPv6 literal."""
    try:
        return ipaddress.ip_address(host).version == 6
    except ValueError:
        return False


def get_local_server_dial_url(host: str) -> str:
    """URL to connect to a locally-started server bound to ``host``.

    Wildcard bind hosts are mapped to loopback so the URL is a valid connect
    target on all platforms. Honors env/config endpoint overrides via
    ``get_server_url``.
    """
    return get_server_url(_reachable_local_host(host))


@annotations.lru_cache(scope='global')
def get_dashboard_url(server_url: str,
                      starting_page: Optional[str] = None) -> str:
    dashboard_url = server_url.rstrip('/')
    dashboard_url = f'{dashboard_url}/dashboard'
    if starting_page:
        dashboard_url = f'{dashboard_url}/{starting_page}'
    return dashboard_url


@annotations.lru_cache(scope='global')
def is_api_server_local(endpoint: Optional[str] = None):
    server_url = endpoint if endpoint is not None else get_server_url()
    return server_url in get_available_local_api_server_urls()


def _handle_non_200_server_status(
        response: 'requests.Response') -> ApiServerInfo:
    if response.status_code == 401:
        return ApiServerInfo(status=ApiServerStatus.NEEDS_AUTH)
    if response.status_code == 400:
        # Check if a version mismatch error is returned.
        try:
            body = response.json()
            if (body.get('error',
                         '') == ApiServerStatus.VERSION_MISMATCH.value):
                return ApiServerInfo(status=ApiServerStatus.VERSION_MISMATCH,
                                     error=body.get('message', ''))
        except requests.JSONDecodeError:
            pass
    return ApiServerInfo(status=ApiServerStatus.UNHEALTHY,
                         error=_http_error_reason(response))


def _printable_reason(text: str) -> str:
    """Returns the text if it is one short line with no control characters."""
    text = text.strip()
    if (not text.isprintable() or text.startswith('<') or
            len(text) > _HEALTH_CHECK_MAX_REASON_LENGTH):
        return ''
    return text


def _http_error_reason(response: 'requests.Response') -> str:
    """Returns the status code and, if short, the reason the server gave."""
    reason = ''
    try:
        body = response.json()
        if isinstance(body, dict) and isinstance(body.get('detail'), str):
            reason = body['detail']
    except ValueError:
        reason = rest.handle_response_text(response)
    reason = (_printable_reason(reason) or
              _printable_reason(response.reason or ''))
    if not reason:
        return f'HTTP {response.status_code}'
    return f'HTTP {response.status_code}: {reason}'


def _request_error_reason(e: Exception) -> str:
    # requests wraps urllib3's MaxRetryError, whose `reason` is the error that
    # actually happened, e.g. a refused connection or a connect timeout. The
    # last argument of that error is its message.
    cause = e.args[0] if e.args else None
    reason = getattr(cause, 'reason', None)
    if (isinstance(reason, Exception) and reason.args and
            isinstance(reason.args[-1], str)):
        return reason.args[-1]
    # A cut-off response wraps urllib3's ProtocolError, whose first argument
    # is its message.
    if (isinstance(e, (requests.exceptions.ChunkedEncodingError,
                       requests.exceptions.ContentDecodingError)) and
            reason is None and isinstance(cause, Exception) and cause.args and
            isinstance(cause.args[0], str)):
        return cause.args[0]
    return str(reason or e)


class HealthCheckRequestError(RuntimeError):
    """A health check request that retrying cannot fix, e.g. a malformed
    header or URL. It is not a RequestException, so it is not retried."""


def _send_health_check(server_url: str) -> 'requests.Response':
    """Sends one health check.

    Raises HTTPError for a 4xx or 5xx response, and HealthCheckRequestError
    for a request that failed for a reason a retry cannot fix. A 503 is
    retried by rest.request first, and raises
    ServerTemporarilyUnavailableError if the server stays unavailable.

    Error messages carry neither the URL password nor the API token, since
    the retry loop logs them.
    """
    try:
        response = make_authenticated_request('GET',
                                              '/api/health',
                                              server_url=server_url,
                                              timeout=2.5)
    except (requests.exceptions.ConnectionError, requests.exceptions.Timeout,
            requests.exceptions.ChunkedEncodingError,
            requests.exceptions.ContentDecodingError) as e:
        # The server could not be reached, did not answer in time, or its
        # response was cut off: a later request may succeed.
        message = _hide_url_password(str(e), server_url)
        if message != str(e):
            raise type(e)(message) from None
        raise
    except requests.exceptions.InvalidHeader:
        # requests puts the header value, e.g. the API token, in the message.
        raise HealthCheckRequestError(
            'invalid request header (check the API token)') from None
    except requests.exceptions.RequestException as e:
        # Some errors quote the whole URL, password included.
        raise HealthCheckRequestError(_hide_url_password(str(e),
                                                         server_url)) from None
    try:
        response.raise_for_status()
    except requests.exceptions.HTTPError:
        # requests' message has the URL and the server's reason phrase.
        raise requests.exceptions.HTTPError(f'HTTP {response.status_code}',
                                            response=response) from None
    return response


@rest.retry_transient_errors()
def _send_remote_health_check(server_url: str) -> 'requests.Response':
    return _send_health_check(server_url)


def _send_local_health_check(server_url: str) -> 'requests.Response':
    # Only timeouts are retried: a local server that refuses the connection or
    # returns an error is reported at once, so the caller can start it.
    attempt = 1
    while True:
        try:
            return _send_health_check(server_url)
        except requests.exceptions.Timeout:
            if attempt >= RETRY_COUNT_ON_TIMEOUT:
                raise
            attempt += 1


@cachetools.cached(cache=cachetools.TTLCache(maxsize=10,
                                             ttl=5.0,
                                             timer=time.time),
                   lock=threading.RLock())
def get_api_server_status_response(
        endpoint: Optional[str] = None) -> Union['requests.Response', str]:
    """Sends the health check request to the API server.

    For a remote server, connection errors, timeouts, cut-off responses and
    5xx responses are retried as transient errors (see
    rest.retry_transient_errors). For a local server, only timeouts are
    retried.

    Returns:
        The response, or a string describing why no response was received.

    Raises:
        HealthCheckRequestError, ChunkedEncodingError, ContentDecodingError:
            for a local server, if the request failed for a reason that does
            not mean the server is down.
    """
    # Cache the response to set the api version across multiple threads.
    # Refer to https://github.com/skypilot-org/skypilot/issues/8879
    server_url = endpoint if endpoint is not None else get_server_url()
    if is_api_server_local(server_url):
        send = _send_local_health_check
    else:
        send = _send_remote_health_check
    try:
        return send(server_url)
    except requests.exceptions.HTTPError as e:
        if e.response is None:
            raise
        return e.response
    except requests.exceptions.Timeout as e:
        return f'health check timed out: {_request_error_reason(e)}'
    except requests.exceptions.ConnectionError as e:
        return _request_error_reason(e)
    except (HealthCheckRequestError, requests.exceptions.ChunkedEncodingError,
            requests.exceptions.ContentDecodingError) as e:
        # A local server is started when it looks down, so an error that does
        # not say the server is down is raised instead.
        if send is _send_local_health_check:
            raise
        return _request_error_reason(e)


def get_api_server_status(endpoint: Optional[str] = None) -> ApiServerInfo:
    """Retrieve the status of the API server.

    This function checks the health of the API server by sending a request
    to the server's health endpoint, retrying transient errors (see
    get_api_server_status_response).

    As a side effect, this function will set the remote api version and
    remote version to this thread's context vars (will not set to the
    thread's parent's context vars).

    Args:
        endpoint (Optional[str]): The endpoint of the API server.
        If None, the default endpoint will be used.

    Returns:
        ApiServerInfo: An object containing the status and API version
        of the server. The status can be HEALTHY, UNHEALTHY
        or VERSION_MISMATCH.
    """
    response = get_api_server_status_response(endpoint)
    if isinstance(response, str):
        logger.debug(f'Health check failed: {response}')
        return ApiServerInfo(status=ApiServerStatus.UNHEALTHY, error=response)

    logger.debug(f'Health check status: {response.status_code}')

    if response.status_code != 200:
        return _handle_non_200_server_status(response)

    # The response is 200, so we can parse the response.
    try:
        result = response.json()
        server_status = result.get('status')
        api_version = result.get('api_version')
        version = result.get('version')
        version_on_disk = result.get('version_on_disk')
        commit = result.get('commit')
        user = result.get('user')
        latest_version = result.get('latest_version')
        sync_call_max_limit = result.get('sync_call_max_limit')
        rest.set_sync_call_max_limit(sync_call_max_limit)
        # Cache basic_auth_enabled and set client user hash on the
        # client-side usage singleton.
        global basic_auth_enabled, client_user_hash
        basic_auth_enabled = bool(result.get('basic_auth_enabled'))
        if basic_auth_enabled:
            if client_user_hash is None:
                client_user_hash = common_utils.generate_user_hash()
            usage_lib.messages.usage.client_user_hash = client_user_hash
        server_info = ApiServerInfo(status=ApiServerStatus(server_status),
                                    api_version=api_version,
                                    version=version,
                                    version_on_disk=version_on_disk,
                                    commit=commit,
                                    user=user,
                                    basic_auth_enabled=basic_auth_enabled,
                                    latest_version=latest_version,
                                    sync_call_max_limit=sync_call_max_limit)
        if api_version is None or version is None or commit is None:
            server_url = endpoint if endpoint is not None else get_server_url()
            logger.warning(f'API server response missing '
                           f'version info. {server_url} may '
                           f'not be running SkyPilot API server.')
            server_info.status = ApiServerStatus.UNHEALTHY
        version_info = versions.check_compatibility_at_client(response.headers)
        if version_info is None:
            # Backward compatibility for server prior to v0.11.0 which
            # does not check compatibility at server side.
            # TODO(aylei): remove this after v0.13.0 is released.
            return ApiServerInfo(
                status=ApiServerStatus.VERSION_MISMATCH,
                error=versions.SERVER_TOO_OLD_ERROR.format(
                    remote_version=version,
                    local_version=versions.get_local_readable_version(),
                    min_version=server_constants.MIN_COMPATIBLE_VERSION,
                    command=versions.install_version_command(version, commit)))
        # Set the SkyPilot version and api server explicitly because returned
        # response may have been cached.
        # Refer to https://github.com/skypilot-org/skypilot/issues/8879
        versions.set_remote_api_version(version_info.api_version)
        versions.set_remote_version(version_info.version)

        if version_info.error is not None:
            return ApiServerInfo(status=ApiServerStatus.VERSION_MISMATCH,
                                 error=version_info.error)

        cookies = get_cookies_from_response(response)
        # Save or refresh the cookie jar in case of session affinity and
        # OAuth.
        set_api_cookie_jar(cookies, create_if_not_exists=True)
        return server_info
    except (requests.JSONDecodeError, AttributeError) as e:
        # Try to check if we got redirected to a login page. The final URL
        # counts too: an auth proxy that redirects straight to its login page
        # (e.g. Cloudflare Access) only shows the login URL there.
        def _without_query(url: str) -> str:
            return url.split('?', 1)[0].split('#', 1)[0]

        redirect_chain = [r.url for r in response.history]
        if redirect_chain:
            # Only the host and path of the final URL: unlike a hop, it is an
            # arbitrary page whose query says nothing about auth.
            redirect_chain.append(_without_query(response.url))
        for url in redirect_chain:
            # Queries, fragments and userinfo may carry credentials; keep them
            # out of the logs.
            safe_url = redact_url_password(_without_query(url))
            logger.debug(f'Redirect chain URL: {safe_url}')
            # Heuristic: check if the url looks like a login page or
            # oauth flow.
            if any(key in url for key in ['login', 'oauth2']):
                logger.debug(f'URL {safe_url} looks like '
                             'a login page or oauth flow, so try to '
                             'get the cookie.')
                return ApiServerInfo(status=ApiServerStatus.NEEDS_AUTH)
        logger.warning('Failed to parse API server response: '
                       f'{str(e)}')
        return ApiServerInfo(status=ApiServerStatus.UNHEALTHY)


def handle_request_error(response: 'requests.Response') -> None:
    # A synchronous 403 is raised at the API boundary by the per-resource
    # permission check (see server._reject_cluster_write_for_unauthorized) and
    # by the workspace endpoints (set/get preferred workspace). Surface its
    # server-provided `detail` as a clean, single-line error instead of a raw
    # HTTPError traceback. Scoped to exactly 403 so every other status keeps its
    # existing behavior — 5xx in particular still raise HTTPError below and
    # stay retryable by `retry_transient_errors`.
    if response.status_code == 403:
        detail = None
        try:
            payload = response.json()
            if isinstance(payload, dict):
                detail = payload.get('detail')
        except Exception:  # pylint: disable=broad-except
            detail = None
        if detail:
            with ux_utils.print_exception_no_traceback():
                # Typed so callers can distinguish authz failures
                # programmatically; the CLI already renders this cleanly.
                raise exceptions.PermissionDeniedError(
                    detail if isinstance(detail, str) else str(detail))
    # A 404 that hides an infra target outside the caller's workspaces. Keyed on
    # the error code so FastAPI's own 404 (a route an old server lacks) still
    # raises HTTPError below.
    if response.status_code == 404:
        try:
            detail = response.json().get('detail')
        except Exception:  # pylint: disable=broad-except
            detail = None
        if (isinstance(detail, dict) and detail.get('error')
                == workspace_constants.INFRA_TARGET_NOT_FOUND):
            with ux_utils.print_exception_no_traceback():
                raise exceptions.InfraTargetNotFoundError(
                    str(detail.get('message', 'Not found.')))
    # Keep the original HTTPError if the response code >= 400
    response.raise_for_status()

    # Other status codes are not expected neither, e.g. we do not expect to
    # handle redirection here.
    if response.status_code != 200:
        with ux_utils.print_exception_no_traceback():
            raise RuntimeError(
                'Failed to process response from SkyPilot API server at '
                f'{response.url}. '
                f'Response: {response.status_code} '
                f'{response.text}')


def raise_if_rejected_synchronously(response: 'requests.Response') -> None:
    """Raises the server's error for a synchronous 400.

    An endpoint that validates before enqueuing replies 400 with a serialized
    exception instead of a request id; without this the SDK would surface a raw
    HTTPError. Endpoints opt in by calling this before `get_request_id`.

    Always raises on a 400. A body this cannot decode -- a proxy's HTML error
    page -- falls back to `handle_request_error`, because a caller with nothing
    after this call would otherwise read the 400 as success.
    """
    if response.status_code != 400:
        return
    detail = None
    try:
        payload = response.json()
        if isinstance(payload, dict):
            detail = payload.get('detail')
    except Exception as e:  # pylint: disable=broad-except
        logger.debug(f'Could not parse the body of a 400 from '
                     f'{response.url}: {e}')
    if detail is None:
        logger.debug(f'A 400 from {response.url} carried no error detail; '
                     f'falling back to the generic error. '
                     f'Body: {response.text[:200]}')
        # No `return`: this raises today, but falling through keeps the
        # always-raises promise from depending on that. deserialize_exception
        # turns a None detail into a generic RuntimeError.
        handle_request_error(response)
    with ux_utils.print_exception_no_traceback():
        raise exceptions.deserialize_exception(detail)


def get_request_id(response: 'requests.Response') -> RequestId[T]:
    if rest.is_sync_response(response) and response.status_code in (200, 500):
        body = response.json()
        payload = body if response.status_code == 200 else body['detail']
        sync_request_id: RequestId[T] = RequestId[T](payload['request_id'])
        sync_request_id.sync_response = (response.status_code, body)
        return sync_request_id
    handle_request_error(response)
    request_id = response.headers.get('X-Skypilot-Request-ID')
    if request_id is None:
        with ux_utils.print_exception_no_traceback():
            raise RuntimeError(
                'Failed to get request ID from SkyPilot API server at '
                f'{get_server_url()}. Response: {response.status_code} '
                f'{response.text}')
    return RequestId[T](request_id)


def get_stream_request_id(
        response: 'requests.Response') -> Optional[RequestId[T]]:
    """This is same as the above function, but just for `sdk.stream_and_get.
    We do this because `/api/stream` may choose the latest request id, and
    we need to keep track of that information. Request id in this case can
    be None."""
    handle_request_error(response)
    request_id = response.headers.get(server_constants.STREAM_REQUEST_HEADER)
    if request_id is not None:
        return RequestId[T](request_id)
    return None


def check_local_api_server_enabled_or_raise() -> None:
    """Raises if starting a local API server is disabled via env var.

    Guards every code path that would start a local API server (both the
    implicit auto-start when no healthy server is found at a local endpoint,
    and the explicit `sky api start`) when
    SKYPILOT_DISABLE_LOCAL_API_SERVER=1 is set.

    Raises:
        RuntimeError: if the local API server is disabled.
    """
    if env_options.Options.DISABLE_LOCAL_API_SERVER.get():
        with ux_utils.print_exception_no_traceback():
            raise RuntimeError(
                'No SkyPilot API server endpoint is configured, and starting '
                'a local API server on this machine is disabled '
                f'({env_options.Options.DISABLE_LOCAL_API_SERVER.env_var}=1).'
                ' To connect to a SkyPilot API server, run: '
                'sky api login -e <endpoint>')


def is_running_in_api_server() -> bool:
    """True if this process is running inside the API server.

    The API server sets ENV_VAR_IS_SKYPILOT_SERVER ('IS_SKYPILOT_SERVER') in its
    own environment (see _start_api_server), and every in-server child -- most
    importantly the consolidation-mode jobs/serve controllers, which the API
    server spawns via subprocess_utils.launch_new_process_tree and which
    therefore inherit its env -- inherits it. A standalone jobs/serve
    controller running on its own VM does NOT have it (the VM is not an API
    server), nor does a fresh CLI shell. The local API server such a
    controller starts does have it, but it never starts controllers (see
    start_managed_job_refresh_daemon), so no standalone controller inherits
    it.

    This is the correct signal for "the API server is THIS process tree, so do
    not attempt to start a new local one." It is deliberately NOT
    OVERRIDE_CONSOLIDATION_MODE ('IS_SKYPILOT_JOB_CONTROLLER'): that env is
    exported by scheduler.start_controller() inside *both* the standalone and
    the consolidation controller, so is_jobs_consolidation_mode() (in
    controller_utils) returns True unconditionally in every controller process.
    Gating auto-start on it would also skip the standalone controller, which
    *must* start a local API server on its own VM -- breaking non-consolidation
    mode.
    """
    return os.environ.get(constants.ENV_VAR_IS_SKYPILOT_SERVER) is not None


def _start_api_server(deploy: bool = False,
                      host: str = '127.0.0.1',
                      foreground: bool = False,
                      metrics: bool = False,
                      metrics_port: Optional[int] = None,
                      enable_basic_auth: bool = False):
    """Starts a SkyPilot API server locally."""
    # Local API server needs the DB/ORM stack. Fail with the install hint
    # before spawning a process that would crash without it.
    sqlalchemy_deps.require_server_dependencies()
    check_local_api_server_enabled_or_raise()
    server_url = get_server_url(host)
    assert server_url in get_available_local_api_server_urls(), (
        f'server url {server_url} is not a local url')
    # URL to *dial* the server we are about to start. Differs from server_url
    # for wildcard bind hosts (0.0.0.0 / ::), which are not valid connect
    # targets on all platforms; see get_local_server_dial_url.
    health_url = get_local_server_dial_url(host)

    with rich_utils.client_status('Starting SkyPilot API server, '
                                  f'view logs at {constants.API_SERVER_LOGS}'):
        logger.info(f'{colorama.Style.DIM}Failed to connect to '
                    f'SkyPilot API server at {server_url}. '
                    'Starting a local server.'
                    f'{colorama.Style.RESET_ALL}')
        if not is_api_server_local():
            raise RuntimeError(f'Cannot start API server: {get_server_url()} '
                               'is not a local URL')

        # At this point, we cannot reliably tell if we will be using
        # consolidation mode, because that requires accessing the db
        # 1) to pull config if we are using postgres
        # 2) to check if there is an existing jobs controller
        # See job_utils.setup_consolidation_mode_on_startup for the logic...
        # Instead, we will just assume consolidation mode is enabled if using
        # deploy mode. This only affects the warning message.
        avail_mem_size_gb: float = common_utils.get_mem_size_gb()
        max_memory = (server_constants.MIN_AVAIL_MEM_GB_CONSOLIDATION_MODE
                      if deploy else server_constants.MIN_AVAIL_MEM_GB)
        if avail_mem_size_gb <= max_memory:
            logger.warning(
                f'{colorama.Fore.YELLOW}Your SkyPilot API server machine only '
                f'has {avail_mem_size_gb:.1f}GB memory available. '
                f'At least {max_memory}GB is recommended to support higher '
                'load with better performance.'
                f'{colorama.Style.RESET_ALL}')

        args = [sys.executable, *API_SERVER_CMD.split()]
        if deploy:
            args += ['--deploy']
        if host is not None:
            args += [f'--host={host}']
        # Always pass the port explicitly so that `sky api stop` can tell
        # apart multiple API servers running on the same machine.
        args += [f'--port={get_local_api_server_port()}']
        if metrics_port is not None:
            args += [f'--metrics-port={metrics_port}']

        warn_env = dict(os.environ)
        if enable_basic_auth:
            warn_env[constants.ENV_VAR_ENABLE_BASIC_AUTH] = 'true'
        warn_if_auth_on_local_only(deploy, host, warn_env)

        if foreground:
            # Replaces the current process with the API server
            os.environ[constants.ENV_VAR_IS_SKYPILOT_SERVER] = 'true'
            _set_metrics_env_var(os.environ, metrics, deploy)
            if enable_basic_auth:
                os.environ[constants.ENV_VAR_ENABLE_BASIC_AUTH] = 'true'
            # Raise the websockets library header limits before the server
            # process starts (env vars are read at import time).
            os.environ.setdefault(
                'WEBSOCKETS_MAX_LINE_LENGTH',
                server_constants.WEBSOCKETS_MAX_HEADER_LINE_LENGTH)
            os.environ.setdefault('WEBSOCKETS_MAX_NUM_HEADERS',
                                  server_constants.WEBSOCKETS_MAX_NUM_HEADERS)
            os.execvp(args[0], args)

        log_path = runtime_utils.expanduser(constants.API_SERVER_LOGS)
        os.makedirs(os.path.dirname(log_path), exist_ok=True)

        # For spawn mode, copy the environ to avoid polluting the SDK process.
        server_env = os.environ.copy()
        server_env[constants.ENV_VAR_IS_SKYPILOT_SERVER] = 'true'
        # Raise the websockets library header limits before the server
        # process starts (env vars are read at import time).
        server_env.setdefault(
            'WEBSOCKETS_MAX_LINE_LENGTH',
            server_constants.WEBSOCKETS_MAX_HEADER_LINE_LENGTH)
        server_env.setdefault('WEBSOCKETS_MAX_NUM_HEADERS',
                              server_constants.WEBSOCKETS_MAX_NUM_HEADERS)
        # Start the API server process in the background and don't wait for it.
        # If this is called from a CLI invocation, we need
        # start_new_session=True so that SIGINT on the CLI will not also kill
        # the API server.
        if enable_basic_auth:
            server_env[constants.ENV_VAR_ENABLE_BASIC_AUTH] = 'true'
        _set_metrics_env_var(server_env, metrics, deploy)
        with open(log_path, 'w', encoding='utf-8') as log_file:
            # Because the log file is opened using a with statement, it may seem
            # that the file will be closed when the with statement is exited
            # causing the child process to be unable to write to the log file.
            # However, Popen makes the file descriptor inheritable which means
            # the child process will inherit its own copy of the fd,
            # independent of the parent's fd table which enables to child
            # process to continue writing to the log file.
            proc = subprocess.Popen(args,
                                    stdout=log_file,
                                    stderr=subprocess.STDOUT,
                                    stdin=subprocess.DEVNULL,
                                    start_new_session=True,
                                    env=server_env)

        start_time = time.time()
        while True:
            # Check if process has exited
            if proc.poll() is not None:
                with ux_utils.print_exception_no_traceback():
                    raise RuntimeError(
                        'SkyPilot API server process exited unexpectedly.\n'
                        f'View logs at: {constants.API_SERVER_LOGS}')
            try:
                # Clear the cache to ensure fresh checks during startup
                get_api_server_status_response.cache_clear()  # type: ignore
                check_server_healthy(health_url)
            except exceptions.APIVersionMismatchError:
                raise
            except Exception as e:  # pylint: disable=broad-except
                if time.time() - start_time >= WAIT_APISERVER_START_TIMEOUT_SEC:
                    with ux_utils.print_exception_no_traceback():
                        raise RuntimeError(
                            'Failed to start SkyPilot API server at '
                            f'{get_server_url(host)}'
                            '\nView logs at: '
                            f'{constants.API_SERVER_LOGS}') from e
                time.sleep(0.5)
            else:
                break

        dashboard_msg = ''
        api_server_info = get_api_server_status(health_url)
        if api_server_info.version == versions.DEV_VERSION:
            dashboard_msg += (
                f'\n{colorama.Style.RESET_ALL}{ux_utils.INDENT_SYMBOL}'
                f'{colorama.Fore.YELLOW}')
            if not os.path.isdir(server_constants.DASHBOARD_DIR):
                dashboard_msg += (
                    'Dashboard is not built, '
                    'to build: npm --prefix sky/dashboard install '
                    '&& npm --prefix sky/dashboard run build\n')
            else:
                dashboard_msg += (
                    'Dashboard may be stale when installed from source, '
                    'to rebuild: npm --prefix sky/dashboard install '
                    '&& npm --prefix sky/dashboard run build')
        logger.info(
            ux_utils.finishing_message(
                f'SkyPilot API server started. {dashboard_msg}'))


def _set_metrics_env_var(env: Union[Dict[str, str], os._Environ], metrics: bool,
                         deploy: bool):
    """Sets the metrics environment variables.

    Args:
        env: The environment variables to set.
        metrics: Whether to enable metrics.
        deploy: Whether the server is running in deploy mode, which means
            multiple processes might be running.
    """
    del deploy
    if metrics or constants.server_metrics_enabled():
        env[constants.ENV_VAR_SERVER_METRICS_ENABLED] = 'true'
        # Always set the metrics dir since we need to collect metrics from
        # subprocesses like the executor.
        metrics_dir = os.path.join(tempfile.gettempdir(), 'metrics')
        shutil.rmtree(metrics_dir, ignore_errors=True)
        os.makedirs(metrics_dir, exist_ok=True)
        # Refer to https://prometheus.github.io/client_python/multiprocess/
        env['PROMETHEUS_MULTIPROC_DIR'] = metrics_dir


def check_server_healthy(
    endpoint: Optional[str] = None
) -> Tuple[Literal[
        # Use an incomplete list of Literals here to enforce raising for other
        # enum values.
        ApiServerStatus.HEALTHY, ApiServerStatus.NEEDS_AUTH], ApiServerInfo]:
    """Check if the API server is healthy.

    Args:
        endpoint (Optional[str]): The endpoint of the API server.
        If None, the default endpoint will be used.

    Raises:
        RuntimeError: If the server is not healthy or the client version does
            not match the server version.

    Returns:
        ApiServerStatus: The status of the API server, unless the server is
            unhealthy or the client version does not match the server version,
            in which case an exception is raised.
    """
    endpoint = endpoint if endpoint is not None else get_server_url()
    api_server_info = get_api_server_status(endpoint)
    api_server_status = api_server_info.status
    if api_server_status == ApiServerStatus.VERSION_MISMATCH:
        msg = api_server_info.error
        if is_api_server_local(endpoint):
            # For local server, just hint user to restart the server to get
            # a consistent version.
            msg = _LOCAL_API_SERVER_RESTART_HINT
        with ux_utils.print_exception_no_traceback():
            raise exceptions.APIVersionMismatchError(msg)
    elif api_server_status == ApiServerStatus.UNHEALTHY:
        with ux_utils.print_exception_no_traceback():
            raise exceptions.ApiServerConnectionError(
                redact_url_password(endpoint), api_server_info.error,
                _health_check_command(endpoint))

    # If the user ran pip upgrade, but the server wasn't restarted, warn them.
    # We check this using the info from /api/health, rather than in the
    # executor, because the executor could be started after the main server
    # process, picking up the new code, even though the main server process is
    # still running the old code.
    # Note that this code is running on the client side, so calling
    # get_skypilot_version_on_disk() from here is not correct.

    # Only show this hint once per process.
    global hinted_for_server_install_version_mismatch

    if (api_server_info.version_on_disk is not None and
            api_server_info.version != api_server_info.version_on_disk and
            not hinted_for_server_install_version_mismatch):

        logger.warning(
            _SERVER_INSTALL_VERSION_MISMATCH_WARNING.format(
                server_version=api_server_info.version,
                version_on_disk=api_server_info.version_on_disk))
        if is_api_server_local():
            logger.warning(_LOCAL_API_SERVER_RESTART_HINT)

        hinted_for_server_install_version_mismatch = True

    return api_server_status, api_server_info


# Keep in sync with sky/setup_files/setup.py find_version()
def get_skypilot_version_on_disk() -> str:
    """Get the version of the SkyPilot code on disk."""
    current_file_path = pathlib.Path(__file__)
    assert str(current_file_path).endswith(
        'server/common.py'), current_file_path
    sky_root = current_file_path.parent.parent
    with open(sky_root / '__init__.py', 'r', encoding='utf-8') as fp:
        version_match = re.search(r'^__version__ = [\'"]([^\'"]*)[\'"]',
                                  fp.read(), re.M)
        if version_match:
            return version_match.group(1)
        raise RuntimeError('Unable to find version string.')


def check_server_healthy_or_start_fn(deploy: bool = False,
                                     host: str = '127.0.0.1',
                                     foreground: bool = False,
                                     metrics: bool = False,
                                     metrics_port: Optional[int] = None,
                                     enable_basic_auth: bool = False):
    # This function will set remote api version and remote version
    # on the current thread's ContextVars.
    api_server_status = None
    # Probe on the same address family as --host; an IPv6-only server
    # isn't visible on the 127.0.0.1 default and would be double-started.
    endpoint = get_local_server_dial_url(host)
    try:
        api_server_status, _ = check_server_healthy(endpoint)
        if api_server_status == ApiServerStatus.NEEDS_AUTH:
            with ux_utils.print_exception_no_traceback():
                raise exceptions.ApiServerAuthenticationError(endpoint)
    except exceptions.ApiServerConnectionError:
        # Surface the error instead of starting a local server when the
        # endpoint is remote, or when running inside the API server
        # (consolidation-mode jobs/serve controllers, request handlers,
        # daemons). Inside the server, the server is THIS process tree, which
        # is not listening yet or not right now; a second, non-deploy server
        # started here would run its startup against the live server's state
        # directory before failing to bind: it removes the jobs consolidation
        # signal file, resets the local request database, wipes the
        # prometheus multiproc dir and truncates server.log. Callers handle
        # the error like any other connection failure. See
        # is_running_in_api_server for why this is gated on IS_SKYPILOT_SERVER
        # and not on consolidation mode.
        if not is_api_server_local(endpoint) or is_running_in_api_server():
            with ux_utils.print_exception_no_traceback():
                raise
        # Fail early (before taking the creation lock) if silently starting
        # a local API server is disabled on this machine.
        check_local_api_server_enabled_or_raise()
        # Lock to prevent multiple processes from starting the server at the
        # same time, causing issues with database initialization.
        creation_lock_path = runtime_utils.expanduser(
            constants.API_SERVER_CREATION_LOCK_PATH)
        os.makedirs(os.path.dirname(creation_lock_path), exist_ok=True)
        with filelock.FileLock(creation_lock_path):
            # Check again if server is already running. Other processes may
            # have started the server while we were waiting for the lock.
            get_api_server_status_response.cache_clear()  # type: ignore
            api_server_info = get_api_server_status(endpoint)
            if api_server_info.status == ApiServerStatus.UNHEALTHY:
                _start_api_server(deploy, host, foreground, metrics,
                                  metrics_port, enable_basic_auth)


def check_server_healthy_or_start(func: Callable[P, T]) -> Callable[P, T]:

    @functools.wraps(func)
    def wrapper(*args, deploy: bool = False, host: str = '127.0.0.1', **kwargs):
        check_server_healthy_or_start_fn(deploy, host)
        return func(*args, **kwargs)

    return cast(Callable[P, T], wrapper)


def resolve_blob_dir(blob_id: str, user_hash: str) -> str:
    """Resolve the shared extraction directory for a blob.

    Returns the extraction directory path. The extraction dir is created
    at upload time by the server handler (/upload_v2).

    Args:
        blob_id: The content-addressed blob ID (64-char hex string).
        user_hash: The user hash for locating the client directory.

    Raises:
        ValueError: If blob_id is not a valid 64-char hex string.
        FileNotFoundError: If the blob directory does not exist.
    """
    if not re.match(r'^[0-9a-f]{64}$', blob_id):
        raise ValueError(f'Invalid file_mounts_blob_id: {blob_id}')
    storage = bs.get_blob_storage()
    return storage.resolve_blob_to_dir(user_hash, blob_id)


def mount_containment_enforced(deploy: bool, host: str) -> bool:
    """Whether a server started with (deploy, host) contains mount sources.

    Enforced on a deployed server or any non-loopback bind; a loopback
    ``sky api start`` is exempt because its legitimate local sources are
    arbitrary local paths on the same host.
    """
    if deploy:
        return True
    if host == 'localhost':
        return False
    try:
        return not ipaddress.ip_address(host).is_loopback
    except ValueError:
        # A hostname we cannot classify as loopback -> treat as reachable.
        return True


def warn_if_auth_on_local_only(deploy: bool, host: str, env: Dict[str,
                                                                  str]) -> None:
    """Warn that a local-only server skips the auth it was started with.

    Such a server trusts loopback callers (see `is_trusted_local_request`).
    """
    # Auth plugins that replace the basic auth middleware keep this env var on
    # and also trust loopback callers.
    basic_auth = env.get(constants.ENV_VAR_ENABLE_BASIC_AUTH,
                         'false').lower() == 'true'
    oauth2 = env.get(server_constants.OAUTH2_PROXY_ENABLED_ENV_VAR,
                     'false') == 'true'
    if (basic_auth or oauth2) and not mount_containment_enforced(deploy, host):
        logger.warning(
            'Authentication is enabled, but this API server runs without '
            '--deploy on a loopback address, so connections from this host '
            'skip authentication. Start the API server with --deploy to '
            'require authentication for them.')


def set_mount_containment_enforced(enforced: bool) -> None:
    """Record the enforce decision in the process env for workers to inherit."""
    os.environ[constants.ENV_VAR_ENFORCE_MOUNT_CONTAINMENT] = ('1' if enforced
                                                               else '0')


def init_mount_containment_enforced(deploy: bool, host: str) -> None:
    """Set the enforce flag at startup unless it was set explicitly.

    An operator can export ``ENV_VAR_ENFORCE_MOUNT_CONTAINMENT`` before starting
    the server to force the decision (e.g. ``0`` to opt out on a deployed server
    whose clients are all on the same trusted host); that explicit value wins.
    Otherwise it is computed from the server's mode (see
    ``mount_containment_enforced``).
    """
    if constants.ENV_VAR_ENFORCE_MOUNT_CONTAINMENT in os.environ:
        return
    set_mount_containment_enforced(mount_containment_enforced(deploy, host))


def should_enforce_mount_containment() -> bool:
    """Whether the current worker must contain file-mount sources.

    Reads the server-set flag (see ``set_mount_containment_enforced``). Unset
    defaults to enforce (fail closed).
    """
    # sky.data.storage_utils.is_server_staged() reads the same flag.
    return os.environ.get(constants.ENV_VAR_ENFORCE_MOUNT_CONTAINMENT,
                          '1') != '0'


def _is_relative_to(path: pathlib.Path, parent: pathlib.Path) -> bool:
    """Whether path is parent or a subpath of it (py3.8-safe)."""
    try:
        path.relative_to(parent)
        return True
    except ValueError:
        return False


def _source_needs_local_path(source: Any) -> bool:
    """True when *source* is a path on this machine, not an object-store URL."""
    if source is None or isinstance(source, bool):
        return False
    if isinstance(source, str):
        return not data_utils.is_cloud_store_url(source)
    if isinstance(source, dict):
        # A git workdir is ``{url, ref}`` and has no ``source``.
        if 'source' not in source:
            return False
        return _source_needs_local_path(source['source'])
    if isinstance(source, (list, tuple)):
        return any(_source_needs_local_path(item) for item in source)
    return False


def local_file_mounts_required(task_config: Dict[str, Any]) -> bool:
    """True if the task still has a workdir or file mount on local disk.

    Managed-job submit copies those paths into ``jobs.bucket`` and rewrites
    the saved task to the resulting ``gs://`` / ``s3://`` (or other store)
    URLs. A retry of that task does not read the API server's blob.
    """
    if _source_needs_local_path(task_config.get('workdir')):
        return True
    for src in (task_config.get('file_mounts') or {}).values():
        if _source_needs_local_path(src):
            return True
    tls = (task_config.get('service') or {}).get('tls') or {}
    return any(
        _source_needs_local_path(tls.get(key))
        for key in ('keyfile', 'certfile'))


def dag_requires_local_file_mounts(dag: 'dag_lib.Dag') -> bool:
    """True if any task in *dag* still points at a local file mount."""
    return any(
        local_file_mounts_required(task.to_yaml_config()) for task in dag.tasks)


def process_mounts_in_task_on_api_server(
        task: str,
        env_vars: Dict[str, str],
        workdir_only: bool,
        file_mounts_blob_id: Optional[str] = None) -> 'dag_lib.Dag':
    """Translates the file mounts path in a task to the path on API server.

    When a task involves file mounts, the client will invoke
    `upload_mounts_to_api_server` above to upload those local files to the API
    server first. This function will then translates the paths in the task to
    be the actual file paths on the API server, based on the
    `file_mounts_mapping` in the task set by the client.

    Args:
        task: The task to be translated.
        env_vars: The environment variables of the task.
        workdir_only: Whether to only translate the workdir, which is used for
            `exec`, as it does not need other files/folders in file_mounts.
        file_mounts_blob_id: If set, resolve file mount paths relative to the
            blob directory instead of the default client_file_mounts_dir.

    Returns:
        The translated task as a single-task dag.
    """
    from sky.utils import dag_utils  # pylint: disable=import-outside-toplevel

    versions.check_recipe_client_version(task)

    user_hash = env_vars.get(constants.USER_ID_ENV_VAR, 'unknown')
    # The user id is joined as a directory component below (and mkdir'd), so an
    # unvalidated value would create dirs outside the clients dir. With auth off
    # this id comes straight from the client. Reject a non-component value here,
    # before any mkdir.
    if not common_utils.is_single_path_component(user_hash):
        raise ValueError(f'Invalid user id: {user_hash!r}')

    client_dir = (API_SERVER_CLIENT_DIR.expanduser().resolve() / user_hash)
    client_file_mounts_dir = client_dir / 'file_mounts'
    client_file_mounts_dir.mkdir(parents=True, exist_ok=True)

    task_configs = list(yaml_utils.read_yaml_all_str(task))
    # A blob id is also sent for a task whose mounts were already rewritten
    # to cloud URLs. Resolving it would require the local blob, which is
    # gone after the API server's disk is replaced.
    if file_mounts_blob_id is not None and any(
            config is not None and local_file_mounts_required(config)
            for config in task_configs):
        file_mounts_base = pathlib.Path(
            resolve_blob_dir(file_mounts_blob_id, user_hash))
    else:
        file_mounts_base = client_file_mounts_dir
    file_mounts_base.mkdir(parents=True, exist_ok=True)

    enforce = should_enforce_mount_containment()
    # Every non-cloud source that becomes a server path must resolve under one
    # of the caller's staging roots, so a client cannot mount an arbitrary
    # server file (e.g. /etc/passwd) and have the backend rsync it to their
    # cluster. Roots come from the blob backend because it decides where a blob
    # resolves (local clients dir vs a shared FS plus a local cache).
    roots = [client_file_mounts_dir.resolve()]
    roots += [r.resolve() for r in bs.get_blob_storage().user_roots(user_hash)]

    def _check_contained(src: str) -> None:
        if data_utils.is_cloud_store_url(src):
            return
        resolved = pathlib.Path(src).expanduser().resolve()
        if not any(_is_relative_to(resolved, root) for root in roots):
            raise ValueError('File mount source resolves outside the allowed '
                             f'directories: {src!r}')

    def _make_translator(mapping: Dict[str, str]) -> Callable[[str], str]:

        def _translate(original_path: str) -> str:
            result = str(file_mounts_base / mapping[original_path].lstrip('/'))
            # A mapping value containing '..' would escape file_mounts_base; a
            # mapped value is server-side staging and is never '..', so reject
            # unconditionally (even on an exempt loopback server).
            _check_contained(result)
            return result

        return _translate

    def _check_only(src: str) -> str:
        _check_contained(src)
        return src

    def _walk_sources(task_config: Dict[str, Any],
                      apply: Callable[[str], str]) -> None:
        if 'workdir' in task_config:
            workdir = task_config['workdir']
            if isinstance(workdir, str):
                task_config['workdir'] = apply(workdir)
        if workdir_only:
            return
        if 'file_mounts' in task_config:
            file_mounts = task_config['file_mounts']
            for dst, src in file_mounts.items():
                if isinstance(src, str):
                    if not data_utils.is_cloud_store_url(src):
                        file_mounts[dst] = apply(src)
                elif isinstance(src, dict):
                    if 'source' in src:
                        source = src['source']
                        if isinstance(source, str):
                            if not data_utils.is_cloud_store_url(source):
                                src['source'] = apply(source)
                        else:
                            src['source'] = [apply(s) for s in source]
                else:
                    raise ValueError(f'Unexpected file_mounts value: {src}')
        if 'service' in task_config:
            service = task_config['service']
            if 'tls' in service:
                tls = service['tls']
                for key in ['keyfile', 'certfile']:
                    if key in tls:
                        tls[key] = apply(tls[key])

    for task_config in task_configs:
        if task_config is None:
            continue
        file_mounts_mapping = task_config.pop('file_mounts_mapping', {})
        if not file_mounts_mapping:
            # No mapping: sources stay as untranslated client strings. On a
            # deployed server, still confirm each stays within the caller's
            # roots (an empty mapping is how an absolute server path slips
            # through untouched). A loopback local server legitimately mounts
            # arbitrary local paths, so it is exempt.
            if enforce:
                _walk_sources(task_config, _check_only)
            continue
        _walk_sources(task_config, _make_translator(file_mounts_mapping))

    translated_task = yaml_utils.dump_yaml_str(task_configs)
    return dag_utils.load_dag_from_yaml_str(translated_task)


def api_server_user_logs_dir_prefix(
        user_hash: Optional[str] = None) -> pathlib.Path:
    if user_hash is None:
        user_hash = common_utils.get_user_hash()
    return API_SERVER_CLIENT_DIR / user_hash / 'sky_logs'


def request_body_to_params(body: 'pydantic.BaseModel') -> Dict[str, Any]:
    return {
        k: v for k, v in body.model_dump(mode='json').items() if v is not None
    }


def reload_for_new_request(client_entrypoint: Optional[str],
                           client_command: Optional[str],
                           using_remote_api_server: bool,
                           user: 'models.User',
                           request_id: str,
                           sync_refresh: bool = False,
                           request_name: Optional[str] = None,
                           client_version: Optional[str] = None,
                           request_path: Optional[str] = None,
                           resume_state: Optional[str] = None) -> None:
    """Reload modules, global variables, and usage message for a new request.

    Must be called within the request's context.

    Args:
        sync_refresh: Passed to annotations.clear_request_level_cache; True
            when the request shares its process with concurrent requests.
        resume_state: The state a paused run of this request left, if any.
    """
    # This should be called first to make sure the logger is up-to-date. A
    # process shared with concurrent requests keeps its one handler, whose
    # level follows each request's context; replacing it races other threads.
    if not sync_refresh:
        sky_logging.reload_logger()

    # Reload the skypilot config to make sure the latest config is used.
    # We don't need to grab the lock here because this function is only
    # run once we are inside the request's context, so there shouldn't
    # be any race conditions when reloading the config.
    skypilot_config.reload_config()

    # Reset the client entrypoint and command for the usage message.
    common_utils.set_request_context(
        client_entrypoint=client_entrypoint,
        client_command=client_command,
        using_remote_api_server=using_remote_api_server,
        user=user,
        request_id=request_id,
        request_name=request_name,
        client_version=client_version,
        request_path=request_path,
        resume_state=resume_state,
    )

    # Clear cache should be called before reload_logger and usage reset,
    # otherwise, the latest env var will not be used.
    annotations.clear_request_level_cache(sync_refresh=sync_refresh)

    # We need to reset usage message, so that the message is up-to-date with the
    # latest information in the context, e.g. client entrypoint and run id.
    usage_lib.messages.reset(usage_lib.MessageType.USAGE)


def refresh_workspace_state_for_sync_handler() -> None:
    """Refresh workspace/RBAC state for a sync handler in the API process.

    Call this at the top of any plugin endpoint that:
      * runs as a sync FastAPI handler in the main API-server process
        (i.e. is NOT queued via ``executor.schedule_request_async`` /
        ``prepare_request_async``), AND
      * reads ``workspaces_core.get_workspaces()`` /
        ``get_accessible_workspace_names()`` /
        ``permission_service.check_workspace_permission(...)`` to filter
        results.

    The executor's ``reload_for_new_request`` pipeline refreshes config
    and the request-scoped lru cache on every queued worker request, but
    handlers that respond synchronously bypass it and would
    otherwise see whatever workspace config was loaded into this
    process's ``_global_config_context`` at boot (or the last time
    something explicitly reloaded).
    After workspace create/update runs on a worker process, the YAML
    /DB state moves forward but this process's cached snapshot does
    not — so a sync handler filtering by ``accessible_workspaces`` will
    exclude newly-created workspaces (e.g. jobs land in a workspace the
    handler doesn't yet know about) and include workspaces that were
    removed.

    Casbin's in-memory enforcer is refreshed lazily by
    ``permission_service.get_user_roles`` (called inside
    ``get_accessible_workspace_names``), so we only need to reload the
    config + clear the request-scoped lru cache here.
    """
    # File-locked variant — sync handlers run in the FastAPI thread pool
    # and can hit this concurrently; the lock keeps the on-disk read +
    # in-memory swap atomic with respect to concurrent writers.
    skypilot_config.safe_reload_config()
    # `_load_workspaces` (and any other ``@annotations.lru_cache(scope=
    # 'request')`` function) caches its result for the lifetime of one
    # request. Plugin sync handlers don't go through the executor's
    # ``clear_request_level_cache()`` call, so stale entries survive
    # across requests unless we drop them here. Caches with a `keep_if`
    # (the Kubernetes clients, kept while the kubeconfig is unchanged)
    # survive: rebuilding them on every call is what made this costly.
    annotations.clear_request_level_cache(sync_refresh=True)


def clear_local_api_server_database() -> None:
    """Removes the local API server database.

    The CLI can call this during cleanup of a local API server, or the API
    server can call it during startup.
    """
    # Remove the database for requests including any files starting with
    # api.constants.API_SERVER_REQUEST_DB_PATH
    db_path = os.path.expanduser(server_constants.API_SERVER_REQUEST_DB_PATH)
    for extension in ['', '-shm', '-wal']:
        try:
            logger.debug(f'Removing database file {db_path}{extension}')
            os.remove(f'{db_path}{extension}')
        except FileNotFoundError:
            logger.debug(f'Database file {db_path}{extension} not found.')
