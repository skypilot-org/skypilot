"""Unit tests for the SkyPilot API server common module."""
import http.client
from http.cookiejar import Cookie
from http.cookiejar import MozillaCookieJar
import importlib.util
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import textwrap
import time
from unittest import mock

import pytest
import requests
import urllib3

import sky
from sky import exceptions
from sky import skypilot_config
from sky.client import sdk
from sky.server import common
from sky.server import constants as server_constants
from sky.server.common import ApiServerInfo
from sky.server.common import ApiServerStatus
from sky.skylet import constants
from sky.utils import context


def _create_test_cookie(name: str = 'test-cookie', value: str = 'test-value'):
    """Create a test cookie."""

    server_domain = common.get_server_url().split('://')[1].split(':')[0]

    # write a cookie to the file
    test_cookie = Cookie(
        version=0,
        name=name,
        value=value,
        port=None,
        port_specified=False,
        domain=server_domain,
        domain_specified=True,
        domain_initial_dot=False,
        path='/',
        path_specified=True,
        secure=False,
        expires=time.time() + 1000,
        discard=False,
        comment=None,
        comment_url=None,
        rest={},
    )

    return test_cookie


@mock.patch('sky.server.common.get_api_server_status')
def test_healthy_server(mock_get_status):
    """Test when server is healthy."""
    mock_get_status.return_value = ApiServerInfo(
        status=ApiServerStatus.HEALTHY,
        api_version=server_constants.API_VERSION,
        version=sky.__version__,
        commit=sky.__commit__)

    # Should not raise any exception
    common.check_server_healthy()


@mock.patch('sky.server.common.get_api_server_status')
def test_unhealthy_server(mock_get_status):
    """Test when server is unhealthy."""
    mock_get_status.return_value = ApiServerInfo(
        status=ApiServerStatus.UNHEALTHY)

    with pytest.raises(exceptions.ApiServerConnectionError):
        common.check_server_healthy()


def _non_json_health_response(*urls: str) -> mock.Mock:
    """A 200 non-JSON /api/health response that went through `urls`."""
    hops = [mock.Mock(url=url) for url in urls]
    response = hops[-1]
    response.status_code = 200
    response.history = hops[:-1]
    response.json.side_effect = requests.JSONDecodeError(
        'Expecting value', '', 0)
    return response


@pytest.mark.parametrize(
    'chain, expected',
    [
        # Auth proxy that redirects straight to its login page (e.g. Cloudflare
        # Access): the login URL is only the final URL.
        (('https://sky.example.com/api/health',
          'https://team.cloudflareaccess.com/cdn-cgi/access/login/'
          'sky.example.com?meta=secret'), ApiServerStatus.NEEDS_AUTH),
        # Login URL in the middle of the chain (e.g. oauth2-proxy).
        (('https://sky.example.com/api/health',
          'https://sky.example.com/oauth2/start',
          'https://idp.example.com/authorize'), ApiServerStatus.NEEDS_AUTH),
        # Redirected, but not to anything that looks like a login page.
        (('http://sky.example.com/api/health',
          'https://sky.example.com/api/health'), ApiServerStatus.UNHEALTHY),
        # A keyword only in the final URL's query is not a login page.
        (('https://sky.example.com/api/health',
          'https://sky.example.com/maintenance?component=login'),
         ApiServerStatus.UNHEALTHY),
        # No redirect: the endpoint's own URL must not count as a login page.
        (('https://login.example.com/api/health',), ApiServerStatus.UNHEALTHY),
    ])
def test_get_api_server_status_detects_login_redirect(chain, expected):
    response = _non_json_health_response(*chain)
    with mock.patch('sky.server.common.get_api_server_status_response',
                    return_value=response):
        assert common.get_api_server_status(chain[0]).status == expected


def test_get_api_server_status_login_redirect_logs_no_credentials():
    response = _non_json_health_response(
        'https://sky.example.com/api/health?token=hop-secret',
        'https://user:pass-secret@idp.example.com/login?meta=jwt-secret#frag')
    with mock.patch('sky.server.common.get_api_server_status_response',
                    return_value=response), \
            mock.patch.object(common.logger, 'debug') as mock_debug:
        status = common.get_api_server_status('https://sky.example.com').status
    assert status == ApiServerStatus.NEEDS_AUTH
    logged = ' '.join(str(call) for call in mock_debug.call_args_list)
    assert 'idp.example.com/login' in logged
    assert 'secret' not in logged and 'frag' not in logged


def _health_response(status_code: int,
                     text: str = '',
                     reason: str = '',
                     content_type: str = 'text/plain') -> requests.Response:
    response = requests.Response()
    response.status_code = status_code
    response.reason = reason
    response._content = text.encode()  # pylint: disable=protected-access
    response.headers['Content-Type'] = content_type
    response.url = 'https://remote.test/api/health'
    return response


@pytest.fixture
def clear_health_cache():
    common.get_api_server_status_response.cache_clear()
    yield
    common.get_api_server_status_response.cache_clear()


@pytest.mark.parametrize('failure', [
    requests.exceptions.ConnectionError('connection reset'),
    requests.exceptions.ReadTimeout('read timed out'),
    requests.exceptions.ChunkedEncodingError('connection broken'),
    requests.exceptions.ContentDecodingError('incomplete body'),
    _health_response(500),
    _health_response(502),
    _health_response(504),
    _health_response(522),
])
@pytest.mark.usefixtures('clear_health_cache')
@mock.patch('time.sleep')
@mock.patch('sky.server.common.is_api_server_local', return_value=False)
@mock.patch('sky.server.common.make_authenticated_request')
def test_health_check_retries_transient_failure_on_remote_server(
        mock_make_request, unused_mock_is_local, mock_sleep, failure):
    healthy_response = _health_response(200)
    mock_make_request.side_effect = [failure, healthy_response]

    response = common.get_api_server_status_response('https://remote.test')

    assert response is healthy_response
    assert mock_make_request.call_count == 2
    assert mock_sleep.call_count == 1


@pytest.mark.usefixtures('clear_health_cache')
@mock.patch('time.sleep')
@mock.patch('sky.server.common.is_api_server_local', return_value=False)
@mock.patch('sky.server.common.make_authenticated_request')
def test_health_check_does_not_retry_client_error_on_remote_server(
        mock_make_request, unused_mock_is_local, mock_sleep):
    mock_make_request.return_value = _health_response(401)

    server_info = common.get_api_server_status('https://remote.test')

    assert server_info.status == ApiServerStatus.NEEDS_AUTH
    assert mock_make_request.call_count == 1
    mock_sleep.assert_not_called()


@pytest.mark.parametrize('failure, expected_error', [
    (requests.exceptions.ConnectionError('connection refused'),
     'connection refused'),
    (_health_response(502, reason='Bad Gateway'), 'HTTP 502: Bad Gateway'),
])
@pytest.mark.usefixtures('clear_health_cache')
@mock.patch('time.sleep')
@mock.patch('sky.server.common.is_api_server_local', return_value=True)
@mock.patch('sky.server.common.make_authenticated_request')
def test_health_check_does_not_retry_local_server(mock_make_request,
                                                  unused_mock_is_local,
                                                  mock_sleep, failure,
                                                  expected_error):
    """A failing local server is reported at once so the caller can start
    it."""
    mock_make_request.side_effect = [failure]

    server_info = common.get_api_server_status('http://127.0.0.1:46580')

    assert server_info.status == ApiServerStatus.UNHEALTHY
    assert server_info.error == expected_error
    assert mock_make_request.call_count == 1
    mock_sleep.assert_not_called()


@pytest.mark.usefixtures('clear_health_cache')
@mock.patch('time.sleep')
@mock.patch('sky.server.common.is_api_server_local', return_value=False)
@mock.patch('sky.server.common.make_authenticated_request')
def test_health_check_broken_response_reason(mock_make_request,
                                             unused_mock_is_local,
                                             unused_mock_sleep):
    cause = urllib3.exceptions.ProtocolError(
        'Connection broken: IncompleteRead(0 bytes read, 5 more expected)',
        urllib3.exceptions.IncompleteRead(0, 5))
    mock_make_request.side_effect = requests.exceptions.ChunkedEncodingError(
        cause)

    server_info = common.get_api_server_status('https://remote.test')

    assert server_info.error == (
        'Connection broken: IncompleteRead(0 bytes read, 5 more expected)')


@pytest.mark.usefixtures('clear_health_cache')
@mock.patch('time.sleep')
@mock.patch('sky.server.common.is_api_server_local', return_value=False)
@mock.patch('sky.server.common.make_authenticated_request')
def test_health_check_disconnect_reason_keeps_detail(mock_make_request,
                                                     unused_mock_is_local,
                                                     unused_mock_sleep):
    cause = urllib3.exceptions.ProtocolError(
        'Connection aborted.',
        http.client.RemoteDisconnected(
            'Remote end closed connection without response'))
    mock_make_request.side_effect = requests.exceptions.ConnectionError(cause)

    server_info = common.get_api_server_status('https://remote.test')

    assert 'Remote end closed connection without response' in server_info.error


@pytest.mark.usefixtures('clear_health_cache')
@mock.patch('time.sleep')
@mock.patch('sky.server.common.is_api_server_local', return_value=True)
@mock.patch('sky.server.common.make_authenticated_request')
def test_health_check_raises_broken_response_on_local_server(
        mock_make_request, unused_mock_is_local, unused_mock_sleep):
    """A local server that answered is not down, so it is not restarted."""
    mock_make_request.side_effect = requests.exceptions.ChunkedEncodingError(
        'connection broken')

    with pytest.raises(requests.exceptions.ChunkedEncodingError):
        common.get_api_server_status('http://127.0.0.1:46580')
    assert mock_make_request.call_count == 1


@pytest.mark.usefixtures('clear_health_cache')
@mock.patch('time.sleep')
@mock.patch('sky.server.common.is_api_server_local', return_value=True)
@mock.patch('sky.server.common.make_authenticated_request')
def test_health_check_retries_timeout_on_local_server(mock_make_request,
                                                      unused_mock_is_local,
                                                      mock_sleep):
    mock_make_request.side_effect = requests.exceptions.ReadTimeout(
        'read timed out')

    server_info = common.get_api_server_status('http://127.0.0.1:46580')

    assert server_info.status == ApiServerStatus.UNHEALTHY
    assert server_info.error == 'health check timed out: read timed out'
    assert mock_make_request.call_count == common.RETRY_COUNT_ON_TIMEOUT
    mock_sleep.assert_not_called()


@pytest.mark.usefixtures('clear_health_cache')
@mock.patch('time.sleep')
@mock.patch('sky.server.common.is_api_server_local', return_value=False)
@mock.patch('sky.server.common.make_authenticated_request')
def test_health_check_gives_up_after_retries(mock_make_request,
                                             unused_mock_is_local,
                                             unused_mock_sleep):
    mock_make_request.return_value = _health_response(502, reason='Bad Gateway')

    server_info = common.get_api_server_status('https://remote.test')

    assert server_info.status == ApiServerStatus.UNHEALTHY
    assert server_info.error == 'HTTP 502: Bad Gateway'
    assert mock_make_request.call_count == 3


@pytest.mark.parametrize('response, expected_error', [
    (_health_response(
        522,
        text=('<!DOCTYPE html><html><head><title>remote.test | 522: '
              'Connection timed out</title></head><body>...</body></html>'),
        content_type='text/html'),
     'HTTP 522: remote.test | 522: Connection timed out'),
    (_health_response(
        500,
        text='{"detail": "Internal Server Error"}',
        reason='Internal Server Error',
        content_type='application/json'), 'HTTP 500: Internal Server Error'),
    (_health_response(502,
                      text='upstream connect error\nreset',
                      reason='Bad Gateway'), 'HTTP 502: Bad Gateway'),
    (_health_response(504,
                      text='<html><body>no title</body></html>',
                      reason='Gateway Timeout',
                      content_type='text/html'), 'HTTP 504: Gateway Timeout'),
    (_health_response(520), 'HTTP 520'),
    (_health_response(
        500, text='\x1b[2Jcleared',
        reason='Internal Server Error'), 'HTTP 500: Internal Server Error'),
    (_health_response(500, reason='\x1b[2J'), 'HTTP 500'),
])
@pytest.mark.usefixtures('clear_health_cache')
@mock.patch('time.sleep')
@mock.patch('sky.server.common.is_api_server_local', return_value=False)
@mock.patch('sky.server.common.make_authenticated_request')
def test_health_check_error_says_why(mock_make_request, unused_mock_is_local,
                                     unused_mock_sleep, response,
                                     expected_error):
    mock_make_request.return_value = response

    server_info = common.get_api_server_status('https://remote.test')

    assert server_info.error == expected_error


@pytest.mark.usefixtures('clear_health_cache')
@mock.patch('time.sleep')
@mock.patch('sky.server.common.is_api_server_local', return_value=False)
@mock.patch('sky.server.common.make_authenticated_request')
def test_health_check_reports_other_request_errors(mock_make_request,
                                                   unused_mock_is_local,
                                                   unused_mock_sleep):
    mock_make_request.side_effect = requests.exceptions.TooManyRedirects(
        'Exceeded 30 redirects.')

    server_info = common.get_api_server_status('https://remote.test')

    assert server_info.status == ApiServerStatus.UNHEALTHY
    assert server_info.error == 'Exceeded 30 redirects.'


_INVALID_TOKEN_HEADER = requests.exceptions.InvalidHeader(
    'Invalid leading whitespace, reserved character(s), or return '
    "character(s) in header value: 'Bearer sky_secret\\n'")


@pytest.mark.usefixtures('clear_health_cache')
@mock.patch('time.sleep')
@mock.patch('sky.server.common.is_api_server_local', return_value=False)
@mock.patch('sky.server.common.make_authenticated_request')
def test_health_check_invalid_header_hides_token_on_remote_server(
        mock_make_request, unused_mock_is_local, unused_mock_sleep):
    mock_make_request.side_effect = _INVALID_TOKEN_HEADER

    server_info = common.get_api_server_status('https://remote.test')

    assert server_info.status == ApiServerStatus.UNHEALTHY
    assert 'sky_secret' not in server_info.error
    assert 'invalid request header' in server_info.error


@pytest.mark.usefixtures('clear_health_cache')
@mock.patch('sky.server.common._start_api_server')
@mock.patch('sky.server.common.filelock.FileLock')
@mock.patch('sky.server.common.is_api_server_local', return_value=True)
@mock.patch('sky.server.common.get_server_url',
            return_value='http://127.0.0.1:46580')
@mock.patch('sky.server.common.make_authenticated_request')
def test_health_check_raises_other_request_errors_on_local_server(
        mock_make_request, unused_mock_server_url, unused_mock_is_local,
        unused_mock_filelock, mock_start):
    """A request that could not be sent does not mean the local server is
    down, so no second server is started."""
    mock_make_request.side_effect = _INVALID_TOKEN_HEADER

    with pytest.raises(common.HealthCheckRequestError) as exc_info:
        common.check_server_healthy_or_start_fn()

    assert 'sky_secret' not in str(exc_info.value)

    mock_start.assert_not_called()


@pytest.mark.usefixtures('clear_health_cache')
@mock.patch('time.sleep')
@mock.patch('sky.server.common.is_api_server_local', return_value=False)
@mock.patch('sky.server.common.make_authenticated_request')
def test_health_check_connect_timeout_message_names_cause(
        mock_make_request, unused_mock_is_local, unused_mock_sleep):
    cause = urllib3.exceptions.MaxRetryError(
        pool=None,
        url='/api/health',
        reason=urllib3.exceptions.ConnectTimeoutError(
            object(),
            'Connection to remote.test timed out. (connect timeout=2.5)'))
    mock_make_request.side_effect = requests.exceptions.ConnectTimeout(cause)

    server_info = common.get_api_server_status('https://remote.test')

    assert server_info.error == ('health check timed out: Connection to '
                                 'remote.test timed out. (connect timeout=2.5)')


@mock.patch('sky.server.common.is_api_server_local', return_value=False)
@mock.patch('sky.server.common.get_api_server_status')
def test_check_server_healthy_or_start_reports_cause_once(
        mock_get_status, unused_mock_is_local):
    mock_get_status.return_value = ApiServerInfo(
        status=ApiServerStatus.UNHEALTHY, error='HTTP 502')

    with pytest.raises(exceptions.ApiServerConnectionError) as exc_info:
        common.check_server_healthy_or_start_fn()

    assert '(HTTP 502)' in str(exc_info.value)
    # Raised once, not re-raised chained to a copy of itself.
    assert exc_info.value.__cause__ is None
    assert exc_info.value.__context__ is None


@pytest.mark.parametrize(
    'url, expected',
    [
        ('https://user:pw@remote.test',
         'curl -u user https://remote.test/api/health'),
        ('http://a%40b:pw@[::1]:8080/p',
         'curl -u a@b http://[::1]:8080/p/api/health'),
        ('https://:pw@remote.test',
         "curl -u '' https://remote.test/api/health"),
        # A username curl would misread, or one with control characters, is left
        # out rather than shown.
        ('https://a%3Ab:pw@remote.test', 'curl https://remote.test/api/health'),
        ('https://%1b%5b2J:pw@remote.test',
         'curl https://remote.test/api/health'),
        ('http://127.0.0.1:46580', 'curl http://127.0.0.1:46580/api/health'),
        ('http://user:pw@[::1', 'curl -u user http://[::1/api/health'),
        ('http://user:pw@h:99999', 'curl -u user http://h:99999/api/health'),
    ])
def test_health_check_command(url, expected):
    assert common._health_check_command(url) == expected


@pytest.mark.usefixtures('clear_health_cache')
@mock.patch('time.sleep')
@mock.patch('sky.server.rest.logger')
@mock.patch('sky.server.common.logger')
@mock.patch('sky.server.common.is_api_server_local', return_value=False)
@mock.patch('sky.server.common.make_authenticated_request')
def test_health_check_retry_log_hides_secrets(mock_make_request,
                                              unused_mock_is_local, mock_logger,
                                              mock_rest_logger,
                                              unused_mock_sleep):
    """A retried 5xx is logged without the URL password or the server's
    reason phrase."""
    response = _health_response(502, reason='Bad\x1b[2J Gateway')
    response.url = 'https://user:secret@remote.test/api/health'
    mock_make_request.return_value = response

    server_info = common.get_api_server_status(
        'https://user:secret@remote.test')

    logged = str(mock_logger.mock_calls) + str(mock_rest_logger.mock_calls)
    assert 'Retry' in logged
    assert 'secret' not in logged
    assert '\x1b' not in logged and '\\x1b' not in logged
    assert server_info.error == 'HTTP 502'


@pytest.mark.parametrize('error, expected_error', [
    (_INVALID_TOKEN_HEADER, 'invalid request header (check the API token)'),
    (requests.exceptions.InvalidSchema(
        "No connection adapters were found for "
        "'htps://user:secret@remote.test/api/health'"),
     "No connection adapters were found for "
     "'htps://user:<redacted>@remote.test/api/health'"),
])
@pytest.mark.usefixtures('clear_health_cache')
@mock.patch('time.sleep')
@mock.patch('sky.server.rest.logger')
@mock.patch('sky.server.common.logger')
@mock.patch('sky.server.common.is_api_server_local', return_value=False)
@mock.patch('sky.server.common.make_authenticated_request')
def test_health_check_request_error_not_retried(mock_make_request,
                                                unused_mock_is_local,
                                                mock_logger, mock_rest_logger,
                                                mock_sleep, error,
                                                expected_error):
    """An error that retrying cannot fix is reported at once, without the
    token or the URL password."""
    mock_make_request.side_effect = error

    server_info = common.get_api_server_status('htps://user:secret@remote.test')

    assert mock_make_request.call_count == 1
    mock_sleep.assert_not_called()
    logged = str(mock_logger.mock_calls) + str(mock_rest_logger.mock_calls)
    assert 'sky_secret' not in logged and 'user:secret@' not in logged
    assert server_info.error == expected_error


@pytest.mark.usefixtures('clear_health_cache')
@mock.patch('time.sleep')
@mock.patch('sky.server.common.make_authenticated_request')
def test_check_server_healthy_hides_url_password_in_reason(
        mock_make_request, unused_mock_sleep):
    # requests repeats the whole URL in some errors.
    mock_make_request.side_effect = requests.exceptions.InvalidSchema(
        "No connection adapters were found for "
        "'htps://user:p%40ss@remote.test/api/health'")

    with pytest.raises(exceptions.ApiServerConnectionError) as exc_info:
        common.check_server_healthy('htps://user:p%40ss@remote.test')

    message = str(exc_info.value)
    assert 'p%40ss' not in message and 'p@ss' not in message
    assert "'htps://user:<redacted>@remote.test/api/health'" in message


@mock.patch('sky.server.common.get_api_server_status')
def test_check_server_healthy_hides_url_password(mock_get_status):
    mock_get_status.return_value = ApiServerInfo(
        status=ApiServerStatus.UNHEALTHY, error='HTTP 502')

    with pytest.raises(exceptions.ApiServerConnectionError) as exc_info:
        common.check_server_healthy('https://user:secret@remote.test')

    message = str(exc_info.value)
    assert 'secret' not in message
    assert 'at https://user:<redacted>@remote.test (HTTP 502)' in message
    # curl prompts for the password; '<redacted>' would break the command.
    assert message.endswith('Try: curl -u user https://remote.test/api/health')


@mock.patch('sky.server.common._start_api_server')
@mock.patch('sky.server.common.is_running_in_api_server', return_value=True)
@mock.patch('sky.server.common.is_api_server_local', return_value=True)
@mock.patch('sky.server.common.get_api_server_status')
def test_check_server_healthy_or_start_in_server_reports_cause(
        mock_get_status, unused_mock_is_local, unused_mock_in_server,
        mock_start):
    mock_get_status.return_value = ApiServerInfo(
        status=ApiServerStatus.UNHEALTHY, error='connection refused')

    with pytest.raises(exceptions.ApiServerConnectionError) as exc_info:
        common.check_server_healthy_or_start_fn()

    assert '(connection refused)' in str(exc_info.value)
    mock_start.assert_not_called()


@mock.patch('sky.server.common._start_api_server')
@mock.patch('sky.server.common.set_api_cookie_jar')
@mock.patch('sky.server.common.versions.check_compatibility_at_client')
@mock.patch('sky.server.common.make_authenticated_request')
@mock.patch('sky.server.common.filelock.FileLock')
@mock.patch('sky.server.common.is_api_server_local', return_value=True)
@mock.patch('sky.server.common.get_server_url',
            return_value='http://127.0.0.1:1111')
def test_check_server_healthy_or_start_rechecks_status(
        unused_mock_server_url, unused_mock_is_local, mock_filelock,
        mock_make_request, mock_check_compat, unused_set_cookie,
        mock_start_server):
    """Re-check should observe the fresh server status before starting.

    The test keeps the real `get_api_server_status` cache in place to ensure
    the cache is cleared before re-fetching the server status.
    """
    healthy_response = mock.Mock()
    healthy_response.status_code = 200
    healthy_response.headers = {}
    healthy_response.history = []
    healthy_response.cookies = requests.cookies.RequestsCookieJar()
    healthy_response.json.return_value = {
        'status': ApiServerStatus.HEALTHY.value,
        'api_version': server_constants.API_VERSION,
        'version': sky.__version__,
        'version_on_disk': sky.__version__,
        'commit': sky.__commit__,
        'user': {},
        'basic_auth_enabled': False,
    }

    mock_make_request.side_effect = [
        requests.exceptions.ConnectionError(), healthy_response
    ]
    mock_check_compat.return_value = mock.Mock(error=None)
    mock_filelock.return_value.__enter__.return_value = None
    mock_filelock.return_value.__exit__.return_value = None
    # The status response cache is process-wide (5s TTL), so an earlier test
    # in the same worker can leave a cached entry for this endpoint; that
    # would let the first health check skip `make_authenticated_request`.
    common.get_api_server_status_response.cache_clear()

    try:
        with mock.patch.object(common.get_api_server_status_response,
                               'cache_clear',
                               wraps=common.get_api_server_status_response.
                               cache_clear) as mock_cache_clear:
            common.check_server_healthy_or_start_fn()

        assert mock_cache_clear.call_count == 1
        assert mock_make_request.call_count == 2
        mock_start_server.assert_not_called()
        common.get_api_server_status_response.cache_clear()
    finally:
        # check_server_healthy() calls versions.set_remote_api_version() and
        # set_remote_version() based on the value returned from
        # check_compatibility_at_client. The mock above returns a bare
        # mock.Mock, so the call propagates a Mock object into the
        # _remote_api_version / _remote_version ContextVars, which then
        # leaks into any later test running on the same xdist worker —
        # e.g. test_sdk.py tests that call api_login() and compare
        # `remote_api_version >= 30`. Reset the ContextVars to their
        # defaults to keep tests isolated.
        from sky.server import versions
        versions.set_remote_api_version(None)
        versions.set_remote_version('unknown')


@mock.patch('sky.server.common._start_api_server')
@mock.patch('sky.server.common.filelock.FileLock')
@mock.patch('sky.server.common.make_authenticated_request')
@mock.patch('sky.server.common.is_api_server_local', return_value=True)
@mock.patch('sky.server.common.get_server_url',
            return_value='http://127.0.0.1:1111')
def test_check_server_healthy_or_start_disabled_local_api_server(
        unused_mock_server_url, unused_mock_is_local, mock_make_request,
        mock_filelock, mock_start_server):
    """SKYPILOT_DISABLE_LOCAL_API_SERVER=1 blocks the silent auto-start.

    When no healthy API server is reachable at a local endpoint, the client
    normally starts one in the background. With the env var set, it must
    fail with an actionable error instead, and never attempt the start.
    """
    mock_make_request.side_effect = requests.exceptions.ConnectionError()

    with mock.patch.dict(os.environ,
                         {'SKYPILOT_DISABLE_LOCAL_API_SERVER': '1'}):
        with pytest.raises(RuntimeError) as exc_info:
            common.check_server_healthy_or_start_fn()

    assert 'sky api login' in str(exc_info.value)
    assert 'SKYPILOT_DISABLE_LOCAL_API_SERVER' in str(exc_info.value)
    mock_start_server.assert_not_called()
    # The guard fires before the server-creation lock is taken.
    mock_filelock.assert_not_called()


def test_start_api_server_disabled_by_env_var():
    """_start_api_server itself is guarded (covers `sky api start` too)."""
    with mock.patch.dict(os.environ,
                         {'SKYPILOT_DISABLE_LOCAL_API_SERVER': '1'}):
        with pytest.raises(RuntimeError) as exc_info:
            common._start_api_server()
    assert 'SKYPILOT_DISABLE_LOCAL_API_SERVER' in str(exc_info.value)


@mock.patch('sky.server.common._start_api_server')
@mock.patch('sky.server.common.filelock.FileLock')
@mock.patch('sky.server.common.make_authenticated_request')
@mock.patch('sky.server.common.is_api_server_local', return_value=True)
@mock.patch('sky.server.common.get_server_url',
            return_value='http://127.0.0.1:1111')
def test_check_server_healthy_or_start_in_server_never_starts(
        unused_url, unused_local, mock_make_request, mock_filelock,
        mock_start_server):
    """Inside the API server, a healthz failure never starts a new local
    server.

    A consolidation-mode controller runs as a child of the API server and
    inherits IS_SKYPILOT_SERVER. When its localhost /api/health probe fails,
    the old code routed into _start_api_server, which ran a second server's
    startup against the live server's state (removing the jobs consolidation
    signal file, resetting the local request database, wiping the prometheus
    multiproc dir). Now the in-server branch surfaces an
    ApiServerConnectionError, as for a remote endpoint; _start_api_server and
    the creation lock are never reached (the lock is only for coordinating a
    real start).
    """
    mock_make_request.side_effect = requests.exceptions.ConnectionError()
    common.get_api_server_status_response.cache_clear()

    with mock.patch.dict(os.environ, {'IS_SKYPILOT_SERVER': 'true'}):
        with pytest.raises(exceptions.ApiServerConnectionError):
            common.check_server_healthy_or_start_fn()

    mock_start_server.assert_not_called()
    # The creation lock is only needed to start a server.
    mock_filelock.assert_not_called()


@mock.patch('sky.server.common._start_api_server')
@mock.patch('sky.server.common.filelock.FileLock')
@mock.patch('sky.server.common.check_server_healthy')
@mock.patch('sky.server.common.is_api_server_local', return_value=True)
def test_check_server_healthy_or_start_in_server_raises_without_retry(
        unused_local, mock_check, mock_filelock, mock_start_server):
    """Inside the API server, one failed probe raises at once, as for a remote
    endpoint.

    There is no in-place retry and no second probe under the creation lock:
    the caller (e.g. the jobs controller) handles the connection error through
    its own retry path.
    """
    healthy = (ApiServerStatus.HEALTHY, mock.Mock())
    mock_check.side_effect = [
        exceptions.ApiServerConnectionError('http://127.0.0.1:1111'), healthy
    ]

    with mock.patch.dict(os.environ, {'IS_SKYPILOT_SERVER': 'true'}):
        with pytest.raises(exceptions.ApiServerConnectionError):
            common.check_server_healthy_or_start_fn()

    assert mock_check.call_count == 1
    mock_start_server.assert_not_called()
    mock_filelock.assert_not_called()


@mock.patch('sky.server.common._start_api_server')
@mock.patch('sky.server.common.filelock.FileLock')
@mock.patch('sky.server.common.make_authenticated_request')
@mock.patch('sky.server.common.is_api_server_local', return_value=True)
@mock.patch('sky.server.common.get_server_url',
            return_value='http://127.0.0.1:1111')
def test_check_server_healthy_or_start_non_server_still_auto_starts(
        unused_url, unused_local, mock_make_request, mock_filelock,
        mock_start_server):
    """A standalone controller (IS_SKYPILOT_SERVER unset) still auto-starts a
    local server -- the fix must not break non-consolidation mode.
    """
    mock_make_request.side_effect = requests.exceptions.ConnectionError()

    env = {k: v for k, v in os.environ.items() if k != 'IS_SKYPILOT_SERVER'}
    with mock.patch.dict(os.environ, env, clear=True):
        common.check_server_healthy_or_start_fn()

    mock_start_server.assert_called_once()
    # The normal auto-start path still coordinates via the creation lock.
    mock_filelock.assert_called_once()


def test_check_server_healthy_or_start_in_server_preserves_metrics_dir(
        monkeypatch, tmp_path):
    """Regression: _set_metrics_env_var must not rmtree the prometheus
    multiproc dir when an in-server process hits a transient healthz failure.

    Exercises the REAL _start_api_server / _set_metrics_env_var (only the
    trigger and external side effects are mocked) against a populated metrics
    dir. With the fix, _start_api_server is never reached, so the markers
    survive. If the in-server gate is removed, _start_api_server runs, the real
    _set_metrics_env_var rmtree's the dir, and the markers vanish -- failing
    this test -- which is exactly the production bug.
    """
    metrics_root = tmp_path / 'metrics_root'
    metrics_dir = metrics_root / 'metrics'
    metrics_dir.mkdir(parents=True)
    (metrics_dir / 'gauge_liveall.db').write_text('multiproc-gauge')
    (metrics_dir / 'histogram_liveall.db').write_text('multiproc-histogram')

    monkeypatch.setattr(common.tempfile, 'gettempdir',
                        lambda: str(metrics_root))
    monkeypatch.setattr(
        common, 'check_server_healthy',
        mock.Mock(side_effect=exceptions.ApiServerConnectionError(
            'http://127.0.0.1:46580')))
    monkeypatch.setattr(common, 'is_api_server_local', lambda *a, **k: True)
    monkeypatch.setattr(common, 'get_server_url',
                        lambda *a, **k: 'http://127.0.0.1:46580')
    monkeypatch.setattr(common.filelock, 'FileLock', mock.MagicMock())
    # External side effects of a *real* _start_api_server, in case the gate is
    # ever removed: keep them inert so the rmtree (the thing under test) is the
    # only real side effect that could fire.
    monkeypatch.setattr(common.common_utils, 'get_mem_size_gb', lambda: 16.0)
    monkeypatch.setattr(common.os, 'makedirs', lambda *a, **k: None)
    monkeypatch.setattr(
        common.subprocess, 'Popen',
        mock.Mock(return_value=mock.Mock(poll=mock.Mock(return_value=1))))
    monkeypatch.setattr('builtins.open', mock.mock_open())

    monkeypatch.setenv('IS_SKYPILOT_SERVER', 'true')
    monkeypatch.setenv('SKY_API_SERVER_METRICS_ENABLED', 'true')

    with pytest.raises(exceptions.ApiServerConnectionError):
        common.check_server_healthy_or_start_fn()

    assert (metrics_dir / 'gauge_liveall.db').exists()
    assert (metrics_dir / 'histogram_liveall.db').exists()


@mock.patch('sky.server.common.subprocess.Popen')
@mock.patch('sky.server.common._start_api_server')
@mock.patch('sky.server.common.filelock.FileLock')
@mock.patch('sky.server.common.make_authenticated_request')
@mock.patch('sky.server.common.is_api_server_local', return_value=True)
@mock.patch('sky.server.common.get_server_url',
            return_value='http://127.0.0.1:1111')
def test_sdk_api_start_in_server_never_starts(unused_url, unused_local,
                                              mock_make_request, mock_filelock,
                                              mock_start_server, mock_popen,
                                              monkeypatch):
    """sdk.api_start() from inside the API server never starts a new server.

    recovery_strategy._launch called sdk.api_start() before launching a
    cluster, after clearing env vars that include
    SKYPILOT_DISABLE_LOCAL_API_SERVER. That call is now skipped inside the API
    server, but any in-server caller can still reach api_start, so the guard
    in check_server_healthy_or_start_fn must hold on this path too.

    While the server's HTTP workers are not listening yet (for example, while
    they are still binding during startup), the health probe fails. A second,
    non-deploy server started at that point runs its startup against the live
    server's state directory before it fails to bind: it removes the jobs
    consolidation signal file and resets the local request database. The call
    must surface the connection error instead.
    """
    monkeypatch.setenv('IS_SKYPILOT_SERVER', 'true')
    monkeypatch.delenv('SKYPILOT_DISABLE_LOCAL_API_SERVER', raising=False)
    common.get_api_server_status_response.cache_clear()
    mock_make_request.side_effect = requests.exceptions.ConnectionError()

    with pytest.raises(exceptions.ApiServerConnectionError):
        sdk.api_start()

    mock_start_server.assert_not_called()
    mock_popen.assert_not_called()
    # The creation lock is only needed to start a server.
    mock_filelock.assert_not_called()


def test_local_api_server_not_disabled_by_default():
    """Without the env var, the guard is a no-op."""
    env = os.environ.copy()
    env.pop('SKYPILOT_DISABLE_LOCAL_API_SERVER', None)
    with mock.patch.dict(os.environ, env, clear=True):
        common.check_local_api_server_enabled_or_raise()


@mock.patch('sky.server.common.get_api_server_status')
@mock.patch('sky.server.common.is_api_server_local')
def test_local_client_server_mismatch(mock_is_local, mock_get_status):
    """Test when local client and server version mismatch."""
    mock_is_local.return_value = True

    def expect_error_with_hints():
        with pytest.raises(RuntimeError) as exc_info:
            common.check_server_healthy()

        # Correct error message
        assert 'The local SkyPilot API server is not compatible with the client' in str(
            exc_info.value)
        # Should hint user to restart local API server
        assert 'sky api stop; sky api start' in str(exc_info.value)

    # Test when client is newer than server
    mock_get_status.return_value = ApiServerInfo(
        status=ApiServerStatus.VERSION_MISMATCH,
        api_version='0',  # Always older than client version
        version=sky.__version__,
        commit=sky.__commit__)
    expect_error_with_hints()

    # Test when client is older than server
    mock_get_status.return_value = ApiServerInfo(
        status=ApiServerStatus.VERSION_MISMATCH,
        api_version=str(sys.maxsize),  # Always newer than client version
        version=sky.__version__,
        commit=sky.__commit__)
    expect_error_with_hints()

    # Test when server version format is unknown, i.e.
    # a newer version with unknown format
    mock_get_status.return_value = ApiServerInfo(
        status=ApiServerStatus.VERSION_MISMATCH,
        api_version='unknown',
        version=sky.__version__,
        commit=sky.__commit__)
    expect_error_with_hints()


@mock.patch('sky.server.common.get_api_server_status')
@mock.patch('sky.server.common.is_api_server_local')
def test_remote_server_older(mock_is_local, mock_get_status):
    """Test when remote server version is older than client."""
    mock_is_local.return_value = False
    mock_get_status.return_value = ApiServerInfo(
        status=ApiServerStatus.VERSION_MISMATCH,
        api_version='0',
        version='1.0.0-dev20250415',
        commit='abc123',
        error='SkyPilot API server is too old')

    with pytest.raises(RuntimeError) as exc_info:
        common.check_server_healthy()

    # Correct error message
    assert 'SkyPilot API server is too old' in str(exc_info.value)


@mock.patch('sky.server.common.get_api_server_status')
@mock.patch('sky.server.common.is_api_server_local')
def test_client_older(mock_is_local, mock_get_status):
    """Test when client version is older than server."""
    mock_is_local.return_value = False
    mock_get_status.return_value = ApiServerInfo(
        status=ApiServerStatus.VERSION_MISMATCH,
        api_version=str(sys.maxsize),
        version='1.0.0-dev20250415',
        commit='abc123',
        error='Your SkyPilot client is too old')

    with pytest.raises(RuntimeError) as exc_info:
        common.check_server_healthy()

    # Correct error message
    assert 'Your SkyPilot client is too old' in str(exc_info.value)


@pytest.fixture
def mock_all_dependencies():
    """Mock all dependencies used in reload_for_new_request."""
    with mock.patch('sky.utils.common_utils.set_request_context') as mock_status, \
         mock.patch('sky.usage.usage_lib.messages.reset') as mock_reset, \
         mock.patch('sky.sky_logging.reload_logger') as mock_logger:
        yield {
            'set_status': mock_status,
            'reset_messages': mock_reset,
            'reload_logger': mock_logger
        }


def test_reload_config_for_new_request(mock_all_dependencies, tmp_path,
                                       monkeypatch):
    """Test basic functionality with all parameters provided."""
    config_path = tmp_path / 'config.yaml'
    config_path.write_text('''
allowed_clouds:
  - aws
''')

    # Set env var to point to the temp config
    monkeypatch.setenv(skypilot_config.ENV_VAR_SKYPILOT_CONFIG,
                       str(config_path))
    common.reload_for_new_request(
        client_entrypoint='test_entry',
        client_command='test_cmd',
        using_remote_api_server=False,
        user=mock.Mock(id='test_user'),
        request_id='dummy-request-id',
    )
    assert skypilot_config.get_nested(keys=('allowed_clouds',),
                                      default_value=None) == ['aws']
    config_path.write_text('''
allowed_clouds:
  - gcp
''')
    common.reload_for_new_request(
        client_entrypoint='test_entry',
        client_command='test_cmd',
        using_remote_api_server=False,
        user=mock.Mock(id='test_user'),
        request_id='dummy-request-id',
    )
    assert skypilot_config.get_nested(keys=('allowed_clouds',),
                                      default_value=None) == ['gcp']


@pytest.mark.parametrize(
    'env_value,expected',
    [
        ('api.example.com', 'https://api.example.com'),
        ('api.example.com/', 'https://api.example.com'),
        ('https://api.example.com', 'https://api.example.com'),
        ('http://127.0.0.1:46580', 'http://127.0.0.1:46580'),
        # Set but empty stays empty; login reports it.
        ('', ''),
    ])
def test_get_server_url_adds_default_scheme(monkeypatch, env_value, expected):
    """An endpoint without a scheme resolves to https:// for every command."""
    monkeypatch.setenv(constants.SKY_API_SERVER_URL_ENV_VAR, env_value)
    monkeypatch.delenv(constants.OVERRIDE_CONSOLIDATION_MODE, raising=False)
    common.get_server_url.cache_clear()
    try:
        assert common.get_server_url() == expected
    finally:
        common.get_server_url.cache_clear()


def test_get_dashboard_url():
    """Test get_dashboard_url with default URL."""
    common.get_server_url.cache_clear()
    assert common.get_dashboard_url(server_url='http://127.0.0.1:46580'
                                   ) == 'http://127.0.0.1:46580/dashboard'
    """Test get_dashboard_url with basic URL."""
    common.get_server_url.cache_clear()
    assert common.get_dashboard_url(server_url='http://example.com:8080'
                                   ) == 'http://example.com:8080/dashboard'
    """Test get_dashboard_url with URL containing path."""
    common.get_server_url.cache_clear()
    assert common.get_dashboard_url(server_url='http://example.com:8080/api/'
                                   ) == 'http://example.com:8080/api/dashboard'
    """Test get_dashboard_url with URL containing credentials."""
    common.get_server_url.cache_clear()
    assert common.get_dashboard_url(
        server_url='https://user:pass@example.com:8080'
    ) == 'https://user:pass@example.com:8080/dashboard'
    """Test get_dashboard_url with URL containing username."""
    common.get_server_url.cache_clear()
    assert common.get_dashboard_url(
        server_url='https://user@example.com:8080'
    ) == 'https://user@example.com:8080/dashboard'
    """Test get_dashboard_url with host parameter."""
    common.get_server_url.cache_clear()
    assert common.get_dashboard_url(server_url='http://custom-host:8080'
                                   ) == 'http://custom-host:8080/dashboard'
    """Test get_dashboard_url with complex path."""
    common.get_server_url.cache_clear()
    assert common.get_dashboard_url(
        server_url='https://user:pass@example.com:8080/api/v1'
    ) == 'https://user:pass@example.com:8080/api/v1/dashboard'
    """Test get_dashboard_url without port."""
    common.get_server_url.cache_clear()
    assert common.get_dashboard_url(
        server_url='http://example.com') == 'http://example.com/dashboard'


def _isolate_server_url(monkeypatch):
    """Neutralize env/config endpoint overrides so the host arg is honored."""
    monkeypatch.delenv(common.constants.SKY_API_SERVER_URL_ENV_VAR,
                       raising=False)
    # get_server_url() falls back to the constructed endpoint when the config
    # has no api_server.endpoint set; force that fallback path.
    monkeypatch.setattr(
        common.skypilot_config,
        'get_nested',
        lambda keys, default_value=None, *args, **kwargs: default_value)
    common.get_server_url.cache_clear()


def test_host_to_url_host_brackets_ipv6():
    """IPv6 literals are bracketed for URLs; IPv4/hostnames are unchanged."""
    assert common._host_to_url_host('::') == '[::]'
    assert common._host_to_url_host('::1') == '[::1]'
    # Already-bracketed input is left as-is (not double-bracketed).
    assert common._host_to_url_host('[::1]') == '[::1]'
    assert common._host_to_url_host('127.0.0.1') == '127.0.0.1'
    assert common._host_to_url_host('0.0.0.0') == '0.0.0.0'
    assert common._host_to_url_host('localhost') == 'localhost'


def test_get_server_url_ipv6(monkeypatch):
    """get_server_url brackets IPv6 hosts and leaves IPv4/hostnames alone."""
    _isolate_server_url(monkeypatch)
    assert common.get_server_url('::') == 'http://[::]:46580'
    common.get_server_url.cache_clear()
    assert common.get_server_url('::1') == 'http://[::1]:46580'
    common.get_server_url.cache_clear()
    assert common.get_server_url('127.0.0.1') == 'http://127.0.0.1:46580'
    common.get_server_url.cache_clear()
    assert common.get_server_url('0.0.0.0') == 'http://0.0.0.0:46580'
    common.get_server_url.cache_clear()
    assert common.get_server_url('localhost') == 'http://localhost:46580'


def test_local_port_env_var_override(monkeypatch):
    """SKYPILOT_API_SERVER_LOCAL_PORT changes the local port everywhere."""
    _isolate_server_url(monkeypatch)
    monkeypatch.setenv(common.constants.SKY_API_SERVER_LOCAL_PORT_ENV_VAR,
                       '46590')
    common.get_server_url.cache_clear()
    common.is_api_server_local.cache_clear()
    assert common.get_local_api_server_port() == 46590
    assert common.get_default_server_url() == 'http://127.0.0.1:46590'
    assert common.get_server_url() == 'http://127.0.0.1:46590'
    assert common.get_server_url('localhost') == 'http://localhost:46590'
    urls = common.get_available_local_api_server_urls()
    assert 'http://127.0.0.1:46590' in urls
    assert all(url.endswith(':46590') for url in urls)
    assert common.is_api_server_local('http://127.0.0.1:46590')
    # The default port is no longer considered the local server.
    assert not common.is_api_server_local('http://127.0.0.1:46580')
    common.get_server_url.cache_clear()
    common.is_api_server_local.cache_clear()


def test_local_port_env_var_invalid(monkeypatch):
    """A non-integer port override raises a clear error."""
    monkeypatch.setenv(common.constants.SKY_API_SERVER_LOCAL_PORT_ENV_VAR,
                       'not-a-port')
    with pytest.raises(ValueError, match='SKYPILOT_API_SERVER_LOCAL_PORT'):
        common.get_local_api_server_port()


def test_available_local_api_server_urls_are_wellformed():
    """The precomputed local URLs bracket IPv6 and parse correctly."""
    from urllib.parse import urlparse

    local_urls = common.get_available_local_api_server_urls()
    # IPv6 hosts are present and bracketed; IPv4 hosts are plain.
    assert 'http://[::]:46580' in local_urls
    assert 'http://[::1]:46580' in local_urls
    assert 'http://127.0.0.1:46580' in local_urls
    # Every entry is a well-formed URL that urlparse can decompose.
    for url in local_urls:
        parsed = urlparse(url)
        assert parsed.scheme == 'http'
        assert parsed.port == 46580
        assert parsed.hostname


def test_is_ipv6_host():
    assert common.is_ipv6_host('::')
    assert common.is_ipv6_host('::1')
    assert common.is_ipv6_host('2001:db8:0:0:0:0:0:1')
    assert not common.is_ipv6_host('127.0.0.1')
    assert not common.is_ipv6_host('0.0.0.0')
    assert not common.is_ipv6_host('localhost')
    assert not common.is_ipv6_host('example.org')


def test_reachable_local_host():
    """Wildcard bind hosts map to loopback; others pass through."""
    assert common._reachable_local_host('0.0.0.0') == '127.0.0.1'
    assert common._reachable_local_host('::') == '::1'
    # Loopback and hostname inputs are unchanged.
    assert common._reachable_local_host('::1') == '::1'
    assert common._reachable_local_host('127.0.0.1') == '127.0.0.1'
    assert common._reachable_local_host('localhost') == 'localhost'


def test_get_local_server_dial_url(monkeypatch):
    """Dial URL maps wildcard hosts to loopback and brackets IPv6."""
    _isolate_server_url(monkeypatch)
    # IPv6 wildcard is dialed via the bracketed IPv6 loopback.
    assert common.get_local_server_dial_url('::') == 'http://[::1]:46580'
    common.get_server_url.cache_clear()
    # IPv4 wildcard is dialed via IPv4 loopback (a valid connect target).
    assert common.get_local_server_dial_url(
        '0.0.0.0') == 'http://127.0.0.1:46580'
    common.get_server_url.cache_clear()
    assert common.get_local_server_dial_url('::1') == 'http://[::1]:46580'
    common.get_server_url.cache_clear()
    assert common.get_local_server_dial_url(
        '127.0.0.1') == 'http://127.0.0.1:46580'


@pytest.mark.parametrize('host,expected_dial_url', [
    ('::', 'http://[::1]:46580'),
    ('::1', 'http://[::1]:46580'),
    ('0.0.0.0', 'http://127.0.0.1:46580'),
    ('127.0.0.1', 'http://127.0.0.1:46580'),
])
def test_start_api_server_polls_reachable_host(monkeypatch, host,
                                               expected_dial_url):
    """The startup poll dials the reachable loopback, not the bind host.

    Regression test: a server bound to ``::1`` does not listen on 127.0.0.1,
    so polling the hard-coded loopback would time out and orphan the server.
    """
    _isolate_server_url(monkeypatch)

    proc = mock.Mock()
    proc.poll.return_value = None  # Process stays alive.
    # Server reports a non-dev version so the dashboard-staleness branch is
    # skipped; only .version is read there.
    status_info = mock.Mock(version='1.0.0')

    monkeypatch.setattr(common, 'is_api_server_local', lambda *a, **k: True)
    monkeypatch.setattr(common.subprocess, 'Popen', lambda *a, **k: proc)
    monkeypatch.setattr(common.os, 'makedirs', lambda *a, **k: None)
    # Avoid probing real host memory (psutil raises KeyError: b'MemTotal:' on
    # some sandboxed CI runners); the value only drives a warning message.
    monkeypatch.setattr(common.common_utils, 'get_mem_size_gb', lambda: 16.0)
    monkeypatch.setattr(common, 'get_api_server_status',
                        lambda url: status_info)
    mock_health = mock.Mock(return_value=(ApiServerStatus.HEALTHY, status_info))
    monkeypatch.setattr(common, 'check_server_healthy', mock_health)

    with mock.patch('builtins.open', mock.mock_open()):
        common._start_api_server(deploy=False, host=host)

    # The poll dials the reachable loopback URL for the bind host.
    mock_health.assert_called_once_with(expected_dial_url)


@pytest.mark.parametrize('foreground', [False, True])
@pytest.mark.parametrize('enable_basic_auth', [True, False])
def test_start_api_server_warns_auth_on_local_only(monkeypatch,
                                                   enable_basic_auth,
                                                   foreground):
    """The CLI warns in both modes; a background server logs only to a file."""
    _isolate_server_url(monkeypatch)
    for var in (constants.ENV_VAR_ENABLE_BASIC_AUTH,
                constants.SKYPILOT_DISABLE_BASIC_AUTH_MIDDLEWARE,
                server_constants.OAUTH2_PROXY_ENABLED_ENV_VAR):
        monkeypatch.delenv(var, raising=False)
    proc = mock.Mock()
    proc.poll.return_value = None
    status_info = mock.Mock(version='1.0.0')
    monkeypatch.setattr(common, 'is_api_server_local', lambda *a, **k: True)
    monkeypatch.setattr(common.subprocess, 'Popen', lambda *a, **k: proc)
    monkeypatch.setattr(common.os, 'makedirs', lambda *a, **k: None)
    monkeypatch.setattr(common.common_utils, 'get_mem_size_gb', lambda: 16.0)
    monkeypatch.setattr(common, 'get_api_server_status',
                        lambda url: status_info)
    monkeypatch.setattr(
        common, 'check_server_healthy',
        mock.Mock(return_value=(ApiServerStatus.HEALTHY, status_info)))

    class _Exec(Exception):
        pass

    def _execvp(*args):
        raise _Exec()

    monkeypatch.setattr(common.os, 'execvp', _execvp)

    # Foreground mode edits os.environ before exec.
    with mock.patch.dict(os.environ), \
            mock.patch('builtins.open', mock.mock_open()), \
            mock.patch.object(common, 'logger') as mock_logger:
        execed = False
        try:
            common._start_api_server(deploy=False,
                                     host='127.0.0.1',
                                     foreground=foreground,
                                     enable_basic_auth=enable_basic_auth)
        except _Exec:
            execed = True
    assert execed == foreground

    warned = any('--deploy' in str(call.args[0])
                 for call in mock_logger.warning.call_args_list)
    assert warned == enable_basic_auth


def test_cookies_get_no_file(monkeypatch):
    """Test getting cookies from local file."""

    # make a up a temporary cookie file
    temp_cookie_dir = tempfile.TemporaryDirectory(prefix='sky_cookies')
    temp_cookie_path = pathlib.Path(temp_cookie_dir.name) / 'cookies.txt'

    monkeypatch.setattr('sky.server.common.get_api_cookie_jar_path',
                        lambda: temp_cookie_path)

    test_cookie_jar = common.get_api_cookie_jar()

    assert not temp_cookie_path.exists()
    assert isinstance(test_cookie_jar, requests.cookies.RequestsCookieJar)


def test_cookies_get_with_file(monkeypatch):
    """Test getting cookies from local file."""

    # make a up a temporary cookie file
    temp_cookie_dir = tempfile.TemporaryDirectory(prefix='sky_cookies')
    temp_cookie_path = pathlib.Path(temp_cookie_dir.name) / 'cookies.txt'

    test_cookie = _create_test_cookie()
    cookie_jar = MozillaCookieJar(temp_cookie_path)
    cookie_jar.set_cookie(test_cookie)
    cookie_jar.save()

    monkeypatch.setattr('sky.server.common.get_api_cookie_jar_path',
                        lambda: temp_cookie_path)

    test_cookie_jar = common.get_api_cookie_jar()

    assert isinstance(test_cookie_jar, requests.cookies.RequestsCookieJar)
    assert len(test_cookie_jar) == 1
    assert test_cookie_jar['test-cookie'] == test_cookie.value

    temp_cookie_dir.cleanup()


def test_cookies_set_with_no_file(monkeypatch):
    """Test setting cookies to local file.
    No file exists, so a new file is created.
    """

    # make a up a temporary cookie file
    temp_cookie_dir = tempfile.TemporaryDirectory(prefix='sky_cookies')
    temp_cookie_path = pathlib.Path(temp_cookie_dir.name) / 'cookies.txt'

    monkeypatch.setattr('sky.server.common.get_api_cookie_jar_path',
                        lambda: temp_cookie_path)
    cookie = _create_test_cookie(name='test-cookie-2', value='test-value-2')
    cookie_jar = requests.cookies.RequestsCookieJar()
    cookie_jar.set_cookie(cookie)
    common.set_api_cookie_jar(cookie_jar, create_if_not_exists=True)

    assert temp_cookie_path.exists()

    temp_cookie_dir.cleanup()


def test_cookies_set_empty(monkeypatch):
    """Test setting an empty cookie should be a no-op."""
    temp_cookie_dir = tempfile.TemporaryDirectory(prefix='sky_cookies')
    temp_cookie_path = pathlib.Path(temp_cookie_dir.name) / 'cookies.txt'

    monkeypatch.setattr('sky.server.common.get_api_cookie_jar_path',
                        lambda: temp_cookie_path)
    common.set_api_cookie_jar(requests.cookies.RequestsCookieJar(),
                              create_if_not_exists=True)

    assert not temp_cookie_path.exists()


def test_cookies_set_with_file(monkeypatch):
    """Test setting cookies to local file.
    A file exists, so the cookies are added to the file.
    """

    # make a up a temporary cookie file
    temp_cookie_dir = tempfile.TemporaryDirectory(prefix='sky_cookies')
    temp_cookie_path = pathlib.Path(temp_cookie_dir.name) / 'cookies.txt'

    monkeypatch.setattr('sky.server.common.get_api_cookie_jar_path',
                        lambda: temp_cookie_path)

    # write a cookie to the file
    cookie = _create_test_cookie()
    cookie_jar = MozillaCookieJar(temp_cookie_path)
    cookie_jar.set_cookie(cookie)
    cookie_jar.save()

    # create a new cookie jar and add a new cookie
    expected_cookie = _create_test_cookie(name='test-cookie-2',
                                          value='test-value-2')
    expected_cookie_jar = requests.cookies.RequestsCookieJar()
    expected_cookie_jar.set_cookie(expected_cookie)

    common.set_api_cookie_jar(expected_cookie_jar, create_if_not_exists=False)

    assert temp_cookie_path.exists()

    # read the cookie file
    _found_cookie_jar = MozillaCookieJar(temp_cookie_path)
    _found_cookie_jar.load()
    # convert to RequestsCookieJar to use the RequestsCookieJar API for reading cookies
    found_cookie_jar = requests.cookies.RequestsCookieJar()
    found_cookie_jar.update(_found_cookie_jar)

    assert len(found_cookie_jar) == 2
    assert found_cookie_jar['test-cookie'] == cookie.value
    assert found_cookie_jar['test-cookie-2'] == expected_cookie.value

    temp_cookie_dir.cleanup()


def test_process_mounts_removes_file_mounts_mapping(tmp_path, monkeypatch):
    """Test that file_mounts_mapping is removed after processing.

    This is a regression test for the bug where file_mounts_mapping would
    persist in the task config after translation, causing KeyError when the
    task is submitted again (e.g., in jobs scenarios).
    """
    from sky.skylet import constants as skylet_constants
    from sky.utils import dag_utils
    from sky.utils import yaml_utils

    # Mock the API_SERVER_CLIENT_DIR to use tmp_path
    api_server_dir = tmp_path / 'api_server_clients'
    monkeypatch.setattr('sky.server.common.API_SERVER_CLIENT_DIR',
                        api_server_dir)

    # Create a task YAML with file_mounts_mapping
    task_yaml = '''
name: test-task
resources:
  cloud: aws
workdir: /local/workdir
file_mounts:
  /remote/script.py: /local/script.py
  /remote/data:
    source: /local/data
file_mounts_mapping:
  /local/workdir: uploaded/workdir
  /local/script.py: uploaded/script.py
  /local/data: uploaded/data
run: python /remote/script.py
'''

    env_vars = {skylet_constants.USER_ID_ENV_VAR: 'test-user'}

    # Call the function
    dag = common.process_mounts_in_task_on_api_server(task=task_yaml,
                                                      env_vars=env_vars,
                                                      workdir_only=False)

    translated_yaml = dag_utils.dump_dag_to_yaml_str(dag)
    translated_configs = yaml_utils.read_yaml_all_str(translated_yaml)

    for task_config in translated_configs:
        if task_config is None:
            continue
        # The critical assertion: file_mounts_mapping should be removed
        assert 'file_mounts_mapping' not in task_config, \
            'file_mounts_mapping should be removed after processing'

        # Verify the paths were actually translated (workdir should be updated)
        if 'workdir' in task_config:
            assert 'uploaded/workdir' in task_config['workdir'], \
                f'workdir should be translated: {task_config["workdir"]}'

        # Verify file_mounts were translated
        if 'file_mounts' in task_config:
            file_mounts = task_config['file_mounts']
            for dst, src in file_mounts.items():
                if isinstance(src, str):
                    assert 'uploaded/' in src, \
                        f'file_mount should be translated: {src}'
                elif isinstance(src, dict) and 'source' in src:
                    source = src['source']
                    if isinstance(source, str):
                        assert 'uploaded/' in source, \
                            f'file_mount source should be translated: {source}'

    assert not list(api_server_dir.rglob('*.yaml'))


def test_process_mounts_without_mapping(tmp_path, monkeypatch):
    """Test processing a task without file_mounts_mapping.

    Tasks without file_mounts_mapping should be processed without error.
    """
    from sky.skylet import constants as skylet_constants

    # Mock the API_SERVER_CLIENT_DIR to use tmp_path
    api_server_dir = tmp_path / 'api_server_clients'
    monkeypatch.setattr('sky.server.common.API_SERVER_CLIENT_DIR',
                        api_server_dir)

    # Create a simple task YAML without file_mounts_mapping
    task_yaml = '''
name: test-task
resources:
  cloud: aws
run: echo "hello world"
'''

    env_vars = {skylet_constants.USER_ID_ENV_VAR: 'test-user'}

    # Call the function - should not raise any errors
    dag = common.process_mounts_in_task_on_api_server(task=task_yaml,
                                                      env_vars=env_vars,
                                                      workdir_only=False)

    # Verify the dag was created successfully
    assert dag is not None
    assert len(dag.tasks) == 1
    assert not list(api_server_dir.rglob('*.yaml'))


_BLOB_ID = 'a' * 64


def test_cloud_urls_skip_blob_resolve(tmp_path, monkeypatch):
    """A task whose mounts are already cloud URLs must not touch the blob."""
    from sky.skylet import constants as skylet_constants

    monkeypatch.setattr(common, 'API_SERVER_CLIENT_DIR', tmp_path)
    monkeypatch.setattr(
        common, 'resolve_blob_dir',
        mock.Mock(side_effect=AssertionError('blob was resolved')))
    task_yaml = '''
name: test-task
file_mounts:
  /remote/data: gs://bucket/data
  /remote/code:
    source: s3://bucket/code
  /remote/azure: https://account.blob.core.windows.net/container/obj
run: echo hi
'''
    dag = common.process_mounts_in_task_on_api_server(
        task=task_yaml,
        env_vars={skylet_constants.USER_ID_ENV_VAR: 'test-user'},
        workdir_only=False,
        file_mounts_blob_id=_BLOB_ID)
    assert dag.tasks[0].file_mounts['/remote/data'] == 'gs://bucket/data'
    assert not common.dag_requires_local_file_mounts(dag)


def test_local_path_still_resolves_blob(tmp_path, monkeypatch):
    """A task that still names a local path resolves the blob."""
    from sky.skylet import constants as skylet_constants

    clients = tmp_path / 'clients'
    blob_dir = clients / 'test-user' / 'file_mounts' / 'blobs' / _BLOB_ID
    blob_dir.mkdir(parents=True)
    resolve = mock.Mock(return_value=str(blob_dir))
    monkeypatch.setattr(common, 'API_SERVER_CLIENT_DIR', clients)
    monkeypatch.setattr(common, 'resolve_blob_dir', resolve)
    task_yaml = '''
name: test-task
workdir: /local/workdir
file_mounts_mapping:
  /local/workdir: workdir
run: echo hi
'''
    common.process_mounts_in_task_on_api_server(
        task=task_yaml,
        env_vars={skylet_constants.USER_ID_ENV_VAR: 'test-user'},
        workdir_only=False,
        file_mounts_blob_id=_BLOB_ID)
    resolve.assert_called_once_with(_BLOB_ID, 'test-user')


def test_dag_requires_local_file_mounts_for_local_workdir(tmp_path):
    workdir = tmp_path / 'workdir'
    workdir.mkdir()
    dag = sky.Dag()
    dag.add(sky.Task(workdir=str(workdir)))
    assert common.dag_requires_local_file_mounts(dag)


def _fake_response(status_code, json_body=None, json_raises=False):
    """Build a fake requests.Response for handle_request_error tests."""
    resp = mock.Mock(spec=requests.Response)
    resp.status_code = status_code
    resp.url = 'http://api/test'
    resp.text = 'body-text'
    if json_raises:
        resp.json.side_effect = ValueError('no json')
    else:
        resp.json.return_value = json_body

    def _raise_for_status():
        if status_code >= 400:
            raise requests.exceptions.HTTPError(str(status_code), response=resp)

    resp.raise_for_status.side_effect = _raise_for_status
    return resp


def test_handle_request_error_403_detail_clean_message():
    """A 403 with a server `detail` is surfaced as a clean, typed
    PermissionDeniedError (no raw HTTPError traceback) so permission denials
    read as one line and callers can distinguish authz failures."""
    resp = _fake_response(403,
                          {'detail': 'You are not a member of workspace X.'})
    with pytest.raises(exceptions.PermissionDeniedError) as exc_info:
        common.handle_request_error(resp)
    assert 'not a member of workspace X' in str(exc_info.value)
    # Must be the clean typed error, not the raw HTTPError.
    assert not isinstance(exc_info.value, requests.exceptions.HTTPError)


def test_handle_request_error_403_no_detail_falls_through():
    """A 403 without a usable `detail` keeps the original HTTPError."""
    resp = _fake_response(403, {})
    with pytest.raises(requests.exceptions.HTTPError):
        common.handle_request_error(resp)


def test_handle_request_error_404_hidden_infra_target():
    """The server's 404 for a context or cluster outside the caller's
    workspaces reads as a clean not-found error."""
    resp = _fake_response(
        404, {
            'detail': {
                'error': 'infra_target_not_found',
                'message': 'Kubernetes context not found.'
            }
        })
    with pytest.raises(exceptions.InfraTargetNotFoundError) as exc_info:
        common.handle_request_error(resp)
    assert str(exc_info.value) == 'Kubernetes context not found.'
    # The CLI's show-gpus path catches ValueError.
    assert isinstance(exc_info.value, ValueError)


@pytest.mark.parametrize('body', [{'detail': 'Not Found'}, {}, None])
def test_handle_request_error_other_404_keeps_http_error(body):
    """FastAPI's own 404 (e.g. a route an old server lacks) is unchanged."""
    resp = _fake_response(404, body, json_raises=body is None)
    with pytest.raises(requests.exceptions.HTTPError):
        common.handle_request_error(resp)


def test_handle_request_error_5xx_stays_httperror():
    """5xx must remain an HTTPError (retryable by retry_transient_errors),
    i.e. the 403 handling must not broaden to all >=400 statuses."""
    resp = _fake_response(500, {'detail': 'server boom'})
    with pytest.raises(requests.exceptions.HTTPError):
        common.handle_request_error(resp)


def test_redact_url_password_masks_password():
    """The password is masked while the rest of the URL is preserved."""
    redacted = common.redact_url_password(
        'http://alice:s3cr3t@example.com:8080')
    assert redacted == 'http://alice:<redacted>@example.com:8080'
    # The real password must not survive anywhere in the output.
    assert 's3cr3t' not in redacted


def test_redact_url_password_preserves_path_and_query():
    """Scheme, host, port, path and query are all kept intact."""
    url = 'https://user:hunter2@host:443/api/v1?token=abc'
    redacted = common.redact_url_password(url)
    assert redacted == 'https://user:<redacted>@host:443/api/v1?token=abc'
    assert 'hunter2' not in redacted


def test_redact_url_password_without_password_is_unchanged():
    # No credentials at all.
    assert common.redact_url_password(
        'http://example.com:46580') == 'http://example.com:46580'
    # A username but no password should be left alone.
    assert common.redact_url_password(
        'http://alice@example.com') == 'http://alice@example.com'


def test_redact_url_password_ipv6_keeps_brackets():
    """IPv6 hosts must stay bracketed so the ':port' is unambiguous."""
    redacted = common.redact_url_password('http://user:pw@[::1]:8080')
    assert redacted == 'http://user:<redacted>@[::1]:8080'


def test_redact_url_password_non_url_is_unchanged():
    # Something that isn't a URL should pass through untouched.
    assert common.redact_url_password('not-a-url') == 'not-a-url'
    assert common.redact_url_password('') == ''


def test_redact_url_password_bad_port_is_masked():
    """A malformed port must not raise, even with a password present.

    urlsplit() accepts these, but SplitResult.port only validates when read,
    so the read has to happen inside the guard. Otherwise `sky check` and
    `sky api info` would abort instead of printing their summary line.
    """
    for port in ('notaport', '99999'):
        assert common.redact_url_password(f'http://user:pw@host:{port}/p') == (
            f'http://user:<redacted>@host:{port}/p')
    assert common.redact_url_password('http://user:p@ss@[::1') == (
        'http://user:<redacted>@[::1')


def test_controller_always_uses_local_server(monkeypatch):
    """A controller calls its own server over loopback even when an endpoint
    is configured, so its requests keep loopback treatment."""
    monkeypatch.setenv(constants.SKY_API_SERVER_URL_ENV_VAR,
                       'http://remote.example.com:8080')
    common.get_server_url.cache_clear()
    try:
        assert common.get_server_url() == 'http://remote.example.com:8080'
        monkeypatch.setenv(constants.OVERRIDE_CONSOLIDATION_MODE, 'true')
        common.get_server_url.cache_clear()
        assert common.get_server_url() == common.get_default_server_url()
    finally:
        common.get_server_url.cache_clear()


def test_controller_ignores_config_api_server_endpoint(monkeypatch):
    """The controller loopback pin must also beat a server-side
    api_server.endpoint in the config, not only the URL env var: get_server_url
    falls back to that config key (common.py), and a non-loopback endpoint
    there would otherwise stamp the controller's own requests as remote."""
    monkeypatch.delenv(constants.SKY_API_SERVER_URL_ENV_VAR, raising=False)
    real_get_nested = skypilot_config.get_nested

    def fake_get_nested(keys, default_value=None, *args, **kwargs):
        if tuple(keys) == ('api_server', 'endpoint'):
            return 'http://remote.example.com:8080'
        return real_get_nested(keys, default_value, *args, **kwargs)

    monkeypatch.setattr(skypilot_config, 'get_nested', fake_get_nested)
    common.get_server_url.cache_clear()
    try:
        # Without the controller marker, the config endpoint is honored.
        assert common.get_server_url() == 'http://remote.example.com:8080'
        # With it, the controller pins to its own loopback server.
        monkeypatch.setenv(constants.OVERRIDE_CONSOLIDATION_MODE, 'true')
        common.get_server_url.cache_clear()
        assert common.get_server_url() == common.get_default_server_url()
    finally:
        common.get_server_url.cache_clear()


@pytest.mark.parametrize('sync_refresh', [False, True])
def test_reload_for_new_request_passes_sync_refresh(mock_all_dependencies,
                                                    sync_refresh):
    """sync_refresh keeps keep_if caches and the shared log handler."""
    with mock.patch(
            'sky.utils.annotations.clear_request_level_cache') as mock_clear:
        common.reload_for_new_request(
            client_entrypoint='test_entry',
            client_command='test_cmd',
            using_remote_api_server=False,
            user=mock.Mock(id='test_user'),
            request_id='dummy-request-id',
            sync_refresh=sync_refresh,
        )
    mock_clear.assert_called_once_with(sync_refresh=sync_refresh)
    assert mock_all_dependencies['reload_logger'].called is not sync_refresh


_BLAS_THREAD_ENV_VARS = (
    'OPENBLAS_NUM_THREADS',
    'OMP_NUM_THREADS',
    'MKL_NUM_THREADS',
    'NUMEXPR_NUM_THREADS',
    'NUMEXPR_MAX_THREADS',
)
_ALL_BLAS_THREAD_ENV_VARS = (*_BLAS_THREAD_ENV_VARS, 'GOTO_NUM_THREADS')


def test_set_default_blas_thread_env_vars_defaults():
    """Unset BLAS/OpenMP/NumExpr env vars all default to '1'."""
    env = {}
    server_constants.set_default_blas_thread_env_vars(env)
    assert server_constants.SERVER_BLAS_THREAD_ENV_VARS == _BLAS_THREAD_ENV_VARS
    assert server_constants.DEFAULT_SERVER_BLAS_NUM_THREADS == '1'
    assert env == {var: '1' for var in _BLAS_THREAD_ENV_VARS}


@pytest.mark.parametrize(
    'initial_env,expected_env',
    [
        pytest.param(
            {'OPENBLAS_NUM_THREADS': '4'},
            {
                'OPENBLAS_NUM_THREADS': '4',
                'OMP_NUM_THREADS': '1',
                'MKL_NUM_THREADS': '1',
                'NUMEXPR_NUM_THREADS': '1',
                'NUMEXPR_MAX_THREADS': '1',
            },
            id='openblas-override',
        ),
        pytest.param(
            {'OMP_NUM_THREADS': '4'},
            {
                'OMP_NUM_THREADS': '4',
            },
            id='omp-override-not-shadowed',
        ),
        pytest.param(
            {'OMP_NUM_THREADS': '4,2'},
            {
                'OMP_NUM_THREADS': '4,2',
                'NUMEXPR_NUM_THREADS': '4',
                'NUMEXPR_MAX_THREADS': '4',
            },
            id='omp-nested-derives-numexpr-scalar',
        ),
        pytest.param(
            {'OMP_NUM_THREADS': '4, 2'},
            {
                'OMP_NUM_THREADS': '4, 2',
                'NUMEXPR_NUM_THREADS': '4',
                'NUMEXPR_MAX_THREADS': '4',
            },
            id='omp-nested-spaces-derives-numexpr-scalar',
        ),
        pytest.param(
            {'OMP_NUM_THREADS': '2,2,2'},
            {
                'OMP_NUM_THREADS': '2,2,2',
                'NUMEXPR_NUM_THREADS': '2',
                'NUMEXPR_MAX_THREADS': '2',
            },
            id='omp-nested-three-levels-derives-first',
        ),
        pytest.param(
            {
                'OMP_NUM_THREADS': '4,2',
                'NUMEXPR_MAX_THREADS': '2',
            },
            {
                'OMP_NUM_THREADS': '4,2',
                'NUMEXPR_NUM_THREADS': '2',
                'NUMEXPR_MAX_THREADS': '2',
            },
            id='omp-nested-clamps-numexpr-to-lower-max',
        ),
        pytest.param(
            {
                'OMP_NUM_THREADS': '4,2',
                'NUMEXPR_MAX_THREADS': '8',
            },
            {
                'OMP_NUM_THREADS': '4,2',
                'NUMEXPR_NUM_THREADS': '4',
                'NUMEXPR_MAX_THREADS': '8',
            },
            id='omp-nested-preserves-higher-numexpr-max',
        ),
        pytest.param(
            {
                'OMP_NUM_THREADS': '4,2',
                'NUMEXPR_NUM_THREADS': '3',
            },
            {
                'OMP_NUM_THREADS': '4,2',
                'NUMEXPR_NUM_THREADS': '3',
                'NUMEXPR_MAX_THREADS': '3',
            },
            id='omp-nested-preserves-explicit-numexpr-num',
        ),
        pytest.param(
            {
                'OMP_NUM_THREADS': '4,2',
                'NUMEXPR_NUM_THREADS': '',
            },
            {
                'OMP_NUM_THREADS': '4,2',
                'NUMEXPR_NUM_THREADS': '',
            },
            id='omp-nested-empty-numexpr-num-preserved',
        ),
        pytest.param(
            {
                'OMP_NUM_THREADS': '4,2',
                'NUMEXPR_NUM_THREADS': '   ',
            },
            {
                'OMP_NUM_THREADS': '4,2',
                'NUMEXPR_NUM_THREADS': '   ',
            },
            id='omp-nested-whitespace-numexpr-num-preserved',
        ),
        pytest.param(
            {
                'OMP_NUM_THREADS': '4,2',
                'NUMEXPR_MAX_THREADS': 'invalid',
            },
            {
                'OMP_NUM_THREADS': '4,2',
                'NUMEXPR_NUM_THREADS': '4',
                'NUMEXPR_MAX_THREADS': 'invalid',
            },
            id='omp-nested-invalid-numexpr-max-preserved',
        ),
        pytest.param(
            {'OMP_NUM_THREADS': '0,2'},
            {
                'OMP_NUM_THREADS': '0,2',
            },
            id='omp-nested-zero-first-ignored',
        ),
        pytest.param(
            {'OMP_NUM_THREADS': 'abc,2'},
            {
                'OMP_NUM_THREADS': 'abc,2',
            },
            id='omp-nested-non-numeric-first-ignored',
        ),
        pytest.param(
            {'OMP_NUM_THREADS': ',2'},
            {
                'OMP_NUM_THREADS': ',2',
            },
            id='omp-nested-empty-first-ignored',
        ),
        pytest.param(
            {'OMP_NUM_THREADS': '-4,2'},
            {
                'OMP_NUM_THREADS': '-4,2',
            },
            id='omp-nested-negative-first-ignored',
        ),
        pytest.param(
            {'OMP_NUM_THREADS': '\u0664,2'},
            {
                'OMP_NUM_THREADS': '\u0664,2',
            },
            id='omp-nested-non-ascii-digit-ignored',
        ),
        pytest.param(
            {
                'OMP_NUM_THREADS': '4',
                'NUMEXPR_NUM_THREADS': '2',
            },
            {
                'OMP_NUM_THREADS': '4',
                'NUMEXPR_NUM_THREADS': '2',
                'NUMEXPR_MAX_THREADS': '2',
            },
            id='omp-and-numexpr-num-override',
        ),
        pytest.param(
            {
                'OMP_NUM_THREADS': '4',
                'NUMEXPR_MAX_THREADS': '2',
            },
            {
                'OMP_NUM_THREADS': '4',
                'NUMEXPR_MAX_THREADS': '2',
            },
            id='omp-and-numexpr-max-override',
        ),
        pytest.param(
            {
                'OMP_NUM_THREADS': '4',
                'NUMEXPR_NUM_THREADS': '',
            },
            {
                'OMP_NUM_THREADS': '4',
                'NUMEXPR_NUM_THREADS': '',
            },
            id='omp-and-empty-numexpr-num-does-not-cap-max',
        ),
        pytest.param(
            {
                'OMP_NUM_THREADS': '4',
                'NUMEXPR_NUM_THREADS': '   ',
            },
            {
                'OMP_NUM_THREADS': '4',
                'NUMEXPR_NUM_THREADS': '   ',
            },
            id='omp-and-whitespace-numexpr-num-does-not-cap-max',
        ),
        pytest.param(
            {
                'OMP_NUM_THREADS': '4',
                'GOTO_NUM_THREADS': '2',
            },
            {
                'OMP_NUM_THREADS': '4',
                'GOTO_NUM_THREADS': '2',
            },
            id='omp-and-goto-both-preserved',
        ),
        pytest.param(
            {'GOTO_NUM_THREADS': '4'},
            {
                'GOTO_NUM_THREADS': '4',
                'OMP_NUM_THREADS': '1',
                'MKL_NUM_THREADS': '1',
                'NUMEXPR_NUM_THREADS': '1',
                'NUMEXPR_MAX_THREADS': '1',
            },
            id='goto-override-not-shadowed',
        ),
        pytest.param(
            {
                'GOTO_NUM_THREADS': '4',
                'OPENBLAS_NUM_THREADS': '2',
            },
            {
                'GOTO_NUM_THREADS': '4',
                'OPENBLAS_NUM_THREADS': '2',
                'OMP_NUM_THREADS': '1',
                'MKL_NUM_THREADS': '1',
                'NUMEXPR_NUM_THREADS': '1',
                'NUMEXPR_MAX_THREADS': '1',
            },
            id='goto-and-openblas-both-preserved',
        ),
        pytest.param(
            {'MKL_NUM_THREADS': '4'},
            {
                'OPENBLAS_NUM_THREADS': '1',
                'OMP_NUM_THREADS': '1',
                'MKL_NUM_THREADS': '4',
                'NUMEXPR_NUM_THREADS': '1',
                'NUMEXPR_MAX_THREADS': '1',
            },
            id='mkl-override',
        ),
        pytest.param(
            {'NUMEXPR_NUM_THREADS': '4'},
            {
                'OPENBLAS_NUM_THREADS': '1',
                'OMP_NUM_THREADS': '1',
                'MKL_NUM_THREADS': '1',
                'NUMEXPR_NUM_THREADS': '4',
                'NUMEXPR_MAX_THREADS': '4',
            },
            id='numexpr-num-only-propagates-to-max',
        ),
        pytest.param(
            {'NUMEXPR_MAX_THREADS': '8'},
            {
                'OPENBLAS_NUM_THREADS': '1',
                'OMP_NUM_THREADS': '1',
                'MKL_NUM_THREADS': '1',
                'NUMEXPR_NUM_THREADS': '1',
                'NUMEXPR_MAX_THREADS': '8',
            },
            id='numexpr-max-only',
        ),
        pytest.param(
            {
                'NUMEXPR_NUM_THREADS': '4',
                'NUMEXPR_MAX_THREADS': '8',
            },
            {
                'OPENBLAS_NUM_THREADS': '1',
                'OMP_NUM_THREADS': '1',
                'MKL_NUM_THREADS': '1',
                'NUMEXPR_NUM_THREADS': '4',
                'NUMEXPR_MAX_THREADS': '8',
            },
            id='numexpr-both-preserved',
        ),
        pytest.param(
            {'OPENBLAS_NUM_THREADS': ''},
            {
                'OPENBLAS_NUM_THREADS': '',
                'OMP_NUM_THREADS': '1',
                'MKL_NUM_THREADS': '1',
                'NUMEXPR_NUM_THREADS': '1',
                'NUMEXPR_MAX_THREADS': '1',
            },
            id='openblas-empty-preserved',
        ),
        pytest.param(
            {'OMP_NUM_THREADS': ''},
            {
                'OPENBLAS_NUM_THREADS': '1',
                'OMP_NUM_THREADS': '',
                'MKL_NUM_THREADS': '1',
                'NUMEXPR_NUM_THREADS': '1',
                'NUMEXPR_MAX_THREADS': '1',
            },
            id='omp-empty-does-not-disable-caps',
        ),
        pytest.param(
            {
                'OMP_NUM_THREADS': '',
                'NUMEXPR_MAX_THREADS': '8',
            },
            {
                'OPENBLAS_NUM_THREADS': '1',
                'OMP_NUM_THREADS': '',
                'MKL_NUM_THREADS': '1',
                'NUMEXPR_NUM_THREADS': '1',
                'NUMEXPR_MAX_THREADS': '8',
            },
            id='omp-empty-and-numexpr-max-override',
        ),
        pytest.param(
            {'OMP_NUM_THREADS': '   '},
            {
                'OPENBLAS_NUM_THREADS': '1',
                'OMP_NUM_THREADS': '   ',
                'MKL_NUM_THREADS': '1',
                'NUMEXPR_NUM_THREADS': '1',
                'NUMEXPR_MAX_THREADS': '1',
            },
            id='omp-whitespace-does-not-disable-caps',
        ),
        pytest.param(
            {'GOTO_NUM_THREADS': ''},
            {
                'GOTO_NUM_THREADS': '',
                'OPENBLAS_NUM_THREADS': '1',
                'OMP_NUM_THREADS': '1',
                'MKL_NUM_THREADS': '1',
                'NUMEXPR_NUM_THREADS': '1',
                'NUMEXPR_MAX_THREADS': '1',
            },
            id='goto-empty-does-not-disable-openblas-cap',
        ),
        pytest.param(
            {'GOTO_NUM_THREADS': '   '},
            {
                'GOTO_NUM_THREADS': '   ',
                'OPENBLAS_NUM_THREADS': '1',
                'OMP_NUM_THREADS': '1',
                'MKL_NUM_THREADS': '1',
                'NUMEXPR_NUM_THREADS': '1',
                'NUMEXPR_MAX_THREADS': '1',
            },
            id='goto-whitespace-does-not-disable-openblas-cap',
        ),
        pytest.param(
            {'NUMEXPR_NUM_THREADS': ''},
            {
                'OPENBLAS_NUM_THREADS': '1',
                'OMP_NUM_THREADS': '1',
                'MKL_NUM_THREADS': '1',
                'NUMEXPR_NUM_THREADS': '',
                'NUMEXPR_MAX_THREADS': '1',
            },
            id='numexpr-empty-falls-back-max-to-default',
        ),
        pytest.param(
            {'NUMEXPR_NUM_THREADS': '   '},
            {
                'OPENBLAS_NUM_THREADS': '1',
                'OMP_NUM_THREADS': '1',
                'MKL_NUM_THREADS': '1',
                'NUMEXPR_NUM_THREADS': '   ',
                'NUMEXPR_MAX_THREADS': '1',
            },
            id='numexpr-whitespace-falls-back-max-to-default',
        ),
    ],
)
def test_set_default_blas_thread_env_vars_preserves_overrides(
        initial_env, expected_env):
    """Explicit and fallback overrides are preserved without shadowing."""
    env = dict(initial_env)
    server_constants.set_default_blas_thread_env_vars(env)
    assert env == expected_env
    # Calling repeatedly across server launcher -> server __main__ ->
    # executor.start must be idempotent.
    server_constants.set_default_blas_thread_env_vars(env)
    assert env == expected_env
    server_constants.set_default_blas_thread_env_vars(env)
    assert env == expected_env


def test_set_default_blas_thread_env_vars_contextual_environ():
    """Works with ContextualEnviron (MutableMapping[str, str])."""
    env = context.ContextualEnviron({})
    server_constants.set_default_blas_thread_env_vars(env)
    assert dict(env) == {var: '1' for var in _BLAS_THREAD_ENV_VARS}


def _probe_numpy_blas_threads(initial_env: dict, apply_defaults: bool) -> dict:
    """Runs numpy SVD in a fresh subprocess and reports BLAS thread counts."""
    probe_code = textwrap.dedent("""\
        import ctypes
        import json
        import os

        import numpy as np

        def _get_openblas_info():
            libs = set()
            try:
                with open('/proc/self/maps', encoding='utf-8') as f:
                    for line in f:
                        parts = line.split(None, 5)
                        if len(parts) < 6:
                            continue
                        path = parts[5].strip()
                        if path.endswith(' (deleted)'):
                            continue
                        if 'openblas' in path.lower() and '.so' in path:
                            libs.add(path)
            except OSError:
                return None, None
            for libpath in sorted(libs):
                try:
                    lib = ctypes.CDLL(libpath)
                except OSError:
                    continue
                num_threads = None
                for sym in (
                    'openblas_get_num_threads',
                    'openblas_get_num_threads64_',
                    'scipy_openblas_get_num_threads',
                    'scipy_openblas_get_num_threads64_',
                ):
                    fn = getattr(lib, sym, None)
                    if fn is not None:
                        fn.restype = ctypes.c_int
                        num_threads = int(fn())
                        break
                if num_threads is None:
                    continue
                parallel = None
                for sym in (
                    'openblas_get_parallel',
                    'openblas_get_parallel64_',
                    'scipy_openblas_get_parallel',
                    'scipy_openblas_get_parallel64_',
                ):
                    fn = getattr(lib, sym, None)
                    if fn is not None:
                        fn.restype = ctypes.c_int
                        parallel = int(fn())
                        break
                return num_threads, parallel
            return None, None

        np.linalg.svd(np.ones((128, 128)))
        openblas_threads, openblas_parallel = _get_openblas_info()
        print(json.dumps({
            'openblas_threads': openblas_threads,
            'openblas_parallel': openblas_parallel,
            'env': {
                k: os.environ.get(k)
                for k in (
                    'OPENBLAS_NUM_THREADS',
                    'GOTO_NUM_THREADS',
                    'OMP_NUM_THREADS',
                    'MKL_NUM_THREADS',
                    'NUMEXPR_NUM_THREADS',
                    'NUMEXPR_MAX_THREADS',
                )
            },
        }))
    """)
    env = os.environ.copy()
    for var in _ALL_BLAS_THREAD_ENV_VARS:
        env.pop(var, None)
    env.update(initial_env)
    if apply_defaults:
        server_constants.set_default_blas_thread_env_vars(env)
    output = subprocess.check_output([sys.executable, '-c', probe_code],
                                     env=env,
                                     text=True,
                                     timeout=30)
    return json.loads(output.strip().splitlines()[-1])


@pytest.mark.parametrize(
    'initial_env,expected_env',
    [
        pytest.param(
            {},
            {
                **{var: '1' for var in _BLAS_THREAD_ENV_VARS},
                'GOTO_NUM_THREADS': None,
            },
            id='unset',
        ),
        pytest.param(
            {'OMP_NUM_THREADS': ''},
            {
                'OPENBLAS_NUM_THREADS': '1',
                'GOTO_NUM_THREADS': None,
                'OMP_NUM_THREADS': '',
                'MKL_NUM_THREADS': '1',
                'NUMEXPR_NUM_THREADS': '1',
                'NUMEXPR_MAX_THREADS': '1',
            },
            id='omp-empty',
        ),
        pytest.param(
            {'GOTO_NUM_THREADS': ''},
            {
                'OPENBLAS_NUM_THREADS': '1',
                'GOTO_NUM_THREADS': '',
                'OMP_NUM_THREADS': '1',
                'MKL_NUM_THREADS': '1',
                'NUMEXPR_NUM_THREADS': '1',
                'NUMEXPR_MAX_THREADS': '1',
            },
            id='goto-empty',
        ),
    ],
)
def test_set_default_blas_thread_env_vars_caps_effective_openblas_pool(
        initial_env, expected_env):
    """Unset or empty fallback overrides still cap OpenBLAS to one thread."""
    uncapped = _probe_numpy_blas_threads(initial_env, apply_defaults=False)
    capped = _probe_numpy_blas_threads(initial_env, apply_defaults=True)

    assert capped['env'] == expected_env
    if uncapped['openblas_threads'] is not None:
        is_omp_empty = ('OMP_NUM_THREADS' in initial_env and
                        not initial_env['OMP_NUM_THREADS'].strip())
        # OpenBLAS built with OpenMP (openblas_parallel == 2) ignores
        # OPENBLAS_NUM_THREADS and uses omp_get_max_threads(), while setdefault
        # intentionally preserves an explicit empty OMP_NUM_THREADS=''.
        check_pool = (uncapped['openblas_parallel'] in (0, 1)
                      if is_omp_empty else True)
        if check_pool:
            assert capped['openblas_threads'] == 1
            if uncapped['openblas_threads'] > 1:
                assert capped['openblas_threads'] < uncapped['openblas_threads']


@pytest.mark.parametrize(
    'override_env,expected_env',
    [
        pytest.param(
            {'OMP_NUM_THREADS': '2'},
            {
                'OPENBLAS_NUM_THREADS': None,
                'GOTO_NUM_THREADS': None,
                'OMP_NUM_THREADS': '2',
                'MKL_NUM_THREADS': None,
                'NUMEXPR_NUM_THREADS': None,
                'NUMEXPR_MAX_THREADS': None,
            },
            id='omp-fallback',
        ),
        pytest.param(
            {'GOTO_NUM_THREADS': '2'},
            {
                'OPENBLAS_NUM_THREADS': None,
                'GOTO_NUM_THREADS': '2',
                'OMP_NUM_THREADS': '1',
                'MKL_NUM_THREADS': '1',
                'NUMEXPR_NUM_THREADS': '1',
                'NUMEXPR_MAX_THREADS': '1',
            },
            id='goto-fallback',
        ),
    ],
)
def test_set_default_blas_thread_env_vars_preserves_effective_openblas_pool(
        override_env, expected_env):
    """OMP_NUM_THREADS / GOTO_NUM_THREADS overrides stay effective in OpenBLAS."""
    baseline = _probe_numpy_blas_threads(override_env, apply_defaults=False)
    with_defaults = _probe_numpy_blas_threads(override_env, apply_defaults=True)

    assert with_defaults['env'] == expected_env

    if baseline['openblas_threads'] is not None:
        is_goto_only = ('GOTO_NUM_THREADS' in override_env and
                        'OMP_NUM_THREADS' not in override_env)
        # OpenBLAS built with OpenMP (openblas_parallel == 2) ignores
        # GOTO_NUM_THREADS and reads OMP_NUM_THREADS instead; only assert the
        # effective GOTO_NUM_THREADS pool on pthread OpenBLAS (parallel == 1).
        check_pool = (baseline['openblas_parallel'] == 1
                      if is_goto_only else True)
        if check_pool and baseline['openblas_threads'] > 1:
            assert (with_defaults['openblas_threads'] ==
                    baseline['openblas_threads'])


@pytest.mark.parametrize(
    'initial_env,expected_env,expected_nthreads,expected_max_threads',
    [
        pytest.param(
            {'OMP_NUM_THREADS': '4,2'},
            {
                'OPENBLAS_NUM_THREADS': None,
                'GOTO_NUM_THREADS': None,
                'OMP_NUM_THREADS': '4,2',
                'MKL_NUM_THREADS': None,
                'NUMEXPR_NUM_THREADS': '4',
                'NUMEXPR_MAX_THREADS': '4',
            },
            4,
            4,
            id='nested-omp-only',
        ),
        pytest.param(
            {
                'OMP_NUM_THREADS': '4,2',
                'NUMEXPR_MAX_THREADS': '2',
            },
            {
                'OPENBLAS_NUM_THREADS': None,
                'GOTO_NUM_THREADS': None,
                'OMP_NUM_THREADS': '4,2',
                'MKL_NUM_THREADS': None,
                'NUMEXPR_NUM_THREADS': '2',
                'NUMEXPR_MAX_THREADS': '2',
            },
            2,
            2,
            id='nested-omp-clamped-by-max',
        ),
        pytest.param(
            {
                'OMP_NUM_THREADS': '4,2',
                'NUMEXPR_MAX_THREADS': '8',
            },
            {
                'OPENBLAS_NUM_THREADS': None,
                'GOTO_NUM_THREADS': None,
                'OMP_NUM_THREADS': '4,2',
                'MKL_NUM_THREADS': None,
                'NUMEXPR_NUM_THREADS': '4',
                'NUMEXPR_MAX_THREADS': '8',
            },
            4,
            8,
            id='nested-omp-higher-max-preserved',
        ),
    ],
)
def test_set_default_blas_thread_env_vars_nested_omp_numexpr_subprocess(
        initial_env, expected_env, expected_nthreads, expected_max_threads):
    """Nested OMP_NUM_THREADS derives scalar NumExpr env vars for subprocesses.

    When numexpr is installed, importing numexpr in a fresh subprocess with
    OMP_NUM_THREADS='4,2' succeeds without ValueError and uses the derived
    scalar thread count. When numexpr is not installed, still verifies the
    resulting subprocess environment variables.
    """
    has_numexpr = importlib.util.find_spec('numexpr') is not None
    probe_code = textwrap.dedent("""\
        import importlib.util
        import json
        import os

        result = {
            'env': {
                k: os.environ.get(k)
                for k in (
                    'OPENBLAS_NUM_THREADS',
                    'GOTO_NUM_THREADS',
                    'OMP_NUM_THREADS',
                    'MKL_NUM_THREADS',
                    'NUMEXPR_NUM_THREADS',
                    'NUMEXPR_MAX_THREADS',
                )
            },
            'numexpr_nthreads': None,
            'numexpr_max_threads': None,
        }
        if importlib.util.find_spec('numexpr') is not None:
            import numexpr
            result['numexpr_nthreads'] = numexpr.nthreads
            result['numexpr_max_threads'] = numexpr.MAX_THREADS
        print(json.dumps(result))
    """)
    env = os.environ.copy()
    for var in _ALL_BLAS_THREAD_ENV_VARS:
        env.pop(var, None)
    env.update(initial_env)
    server_constants.set_default_blas_thread_env_vars(env)

    proc = subprocess.run([sys.executable, '-c', probe_code],
                          env=env,
                          capture_output=True,
                          text=True,
                          timeout=30,
                          check=True)
    probed = json.loads(proc.stdout.strip().splitlines()[-1])
    assert probed['env'] == expected_env
    if has_numexpr:
        assert probed['numexpr_nthreads'] == expected_nthreads
        assert probed['numexpr_max_threads'] == expected_max_threads
        assert 'NUMEXPR_MAX_THREADS' not in proc.stderr


@pytest.mark.parametrize(
    'initial_env,expected_env',
    [
        pytest.param(
            {},
            {
                **{var: '1' for var in _BLAS_THREAD_ENV_VARS},
                'GOTO_NUM_THREADS': None,
            },
            id='defaults',
        ),
        pytest.param(
            {
                'OPENBLAS_NUM_THREADS': '4',
                'NUMEXPR_NUM_THREADS': '3',
            },
            {
                'OPENBLAS_NUM_THREADS': '4',
                'OMP_NUM_THREADS': '1',
                'MKL_NUM_THREADS': '1',
                'NUMEXPR_NUM_THREADS': '3',
                'NUMEXPR_MAX_THREADS': '3',
                'GOTO_NUM_THREADS': None,
            },
            id='overrides',
        ),
        pytest.param(
            {'OMP_NUM_THREADS': '4'},
            {
                'OPENBLAS_NUM_THREADS': None,
                'OMP_NUM_THREADS': '4',
                'MKL_NUM_THREADS': None,
                'NUMEXPR_NUM_THREADS': None,
                'NUMEXPR_MAX_THREADS': None,
                'GOTO_NUM_THREADS': None,
            },
            id='omp-fallback',
        ),
        pytest.param(
            {'GOTO_NUM_THREADS': '4'},
            {
                'OPENBLAS_NUM_THREADS': None,
                'OMP_NUM_THREADS': '1',
                'MKL_NUM_THREADS': '1',
                'NUMEXPR_NUM_THREADS': '1',
                'NUMEXPR_MAX_THREADS': '1',
                'GOTO_NUM_THREADS': '4',
            },
            id='goto-fallback',
        ),
    ],
)
def test_start_api_server_sets_blas_thread_defaults_background(
        monkeypatch, initial_env, expected_env):
    """Background _start_api_server caps server_env without mutating caller."""
    _isolate_server_url(monkeypatch)
    monkeypatch.delenv('SKYPILOT_DISABLE_LOCAL_API_SERVER', raising=False)
    for var in _ALL_BLAS_THREAD_ENV_VARS:
        monkeypatch.delenv(var, raising=False)
    for var, value in initial_env.items():
        monkeypatch.setenv(var, value)
    expected_caller_env = {
        var: os.environ.get(var) for var in _ALL_BLAS_THREAD_ENV_VARS
    }

    proc = mock.Mock()
    proc.poll.return_value = None
    status_info = mock.Mock(version='1.0.0')
    captured_popen_env = {}

    def _fake_popen(*args, **kwargs):
        del args
        captured_popen_env.update(kwargs['env'])
        return proc

    monkeypatch.setattr(common, 'is_api_server_local', lambda *a, **k: True)
    monkeypatch.setattr(common.subprocess, 'Popen', _fake_popen)
    monkeypatch.setattr(common.os, 'makedirs', lambda *a, **k: None)
    monkeypatch.setattr(common.common_utils, 'get_mem_size_gb', lambda: 16.0)
    monkeypatch.setattr(common, 'get_api_server_status',
                        lambda url: status_info)
    monkeypatch.setattr(
        common, 'check_server_healthy',
        mock.Mock(return_value=(ApiServerStatus.HEALTHY, status_info)))

    with mock.patch('builtins.open', mock.mock_open()):
        common._start_api_server(deploy=False,
                                 host='127.0.0.1',
                                 foreground=False)

    assert {
        var: captured_popen_env.get(var) for var in _ALL_BLAS_THREAD_ENV_VARS
    } == expected_env
    # The caller's (CLI/SDK) os.environ must remain untouched.
    assert {var: os.environ.get(var) for var in _ALL_BLAS_THREAD_ENV_VARS
           } == expected_caller_env


@pytest.mark.parametrize(
    'initial_env,expected_env',
    [
        pytest.param(
            {},
            {
                **{var: '1' for var in _BLAS_THREAD_ENV_VARS},
                'GOTO_NUM_THREADS': None,
            },
            id='defaults',
        ),
        pytest.param(
            {
                'OPENBLAS_NUM_THREADS': '4',
                'NUMEXPR_NUM_THREADS': '3',
            },
            {
                'OPENBLAS_NUM_THREADS': '4',
                'OMP_NUM_THREADS': '1',
                'MKL_NUM_THREADS': '1',
                'NUMEXPR_NUM_THREADS': '3',
                'NUMEXPR_MAX_THREADS': '3',
                'GOTO_NUM_THREADS': None,
            },
            id='overrides',
        ),
        pytest.param(
            {'OMP_NUM_THREADS': '4'},
            {
                'OPENBLAS_NUM_THREADS': None,
                'OMP_NUM_THREADS': '4',
                'MKL_NUM_THREADS': None,
                'NUMEXPR_NUM_THREADS': None,
                'NUMEXPR_MAX_THREADS': None,
                'GOTO_NUM_THREADS': None,
            },
            id='omp-fallback',
        ),
        pytest.param(
            {'GOTO_NUM_THREADS': '4'},
            {
                'OPENBLAS_NUM_THREADS': None,
                'OMP_NUM_THREADS': '1',
                'MKL_NUM_THREADS': '1',
                'NUMEXPR_NUM_THREADS': '1',
                'NUMEXPR_MAX_THREADS': '1',
                'GOTO_NUM_THREADS': '4',
            },
            id='goto-fallback',
        ),
    ],
)
def test_start_api_server_sets_blas_thread_defaults_foreground(
        monkeypatch, initial_env, expected_env):
    """Foreground _start_api_server caps os.environ before os.execvp."""
    _isolate_server_url(monkeypatch)
    monkeypatch.delenv('SKYPILOT_DISABLE_LOCAL_API_SERVER', raising=False)
    for var in _ALL_BLAS_THREAD_ENV_VARS:
        monkeypatch.delenv(var, raising=False)
    for var, value in initial_env.items():
        monkeypatch.setenv(var, value)

    monkeypatch.setattr(common, 'is_api_server_local', lambda *a, **k: True)
    monkeypatch.setattr(common.common_utils, 'get_mem_size_gb', lambda: 16.0)

    class _Exec(Exception):
        pass

    captured_exec_env = {}

    def _execvp(*args):
        del args
        captured_exec_env.update(os.environ)
        raise _Exec()

    monkeypatch.setattr(common.os, 'execvp', _execvp)

    with mock.patch.dict(os.environ):
        with pytest.raises(_Exec):
            common._start_api_server(deploy=False,
                                     host='127.0.0.1',
                                     foreground=True)

    assert {
        var: captured_exec_env.get(var) for var in _ALL_BLAS_THREAD_ENV_VARS
    } == expected_env
