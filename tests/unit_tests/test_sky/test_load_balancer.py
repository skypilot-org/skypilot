"""Tests for SkyServe load balancer request accounting."""
import asyncio
from typing import Any, Dict, List
from unittest import mock

import httpx
import pytest

from sky.serve import load_balancer
from sky.serve import load_balancing_policies


def _make_request():
    request = mock.MagicMock()
    request.method = 'GET'
    request.url.path = '/'
    request.url.query = ''
    request.headers.raw = []
    request.body = mock.AsyncMock(return_value=b'')
    return request


def _make_load_balancer():
    return load_balancer.SkyServeLoadBalancer(
        controller_url='http://controller',
        load_balancer_port=30001,
        load_balancing_policy_name='least_load')


async def _run_response_with_client_disconnect(response, spec_version):

    async def receive():
        if spec_version == '2.3':
            return {'type': 'http.disconnect'}
        raise AssertionError('The request should not be received.')

    async def send(message):
        del message
        if spec_version == '2.4':
            raise OSError('client disconnected')

    scope = {'type': 'http', 'asgi': {'spec_version': spec_version}}
    if spec_version == '2.4':
        with pytest.raises(Exception):
            await response(scope, receive, send)
    else:
        await response(scope, receive, send)


def _make_streaming_response(response_body, aclose_side_effect=None):
    proxy_response = mock.MagicMock()
    proxy_response.aiter_raw.return_value = response_body
    proxy_response.status_code = 200
    proxy_response.headers = {}
    proxy_response.aclose = mock.AsyncMock(side_effect=aclose_side_effect)
    return proxy_response


def _configure_multi_replica_clients(lb, replica_urls, failing_url):
    healthy_responses = []

    def make_proxy_response():

        async def response_body():
            await asyncio.Event().wait()
            yield b'unreachable'

        proxy_response = _make_streaming_response(response_body())
        healthy_responses.append(proxy_response)
        return proxy_response

    async def send_to_healthy_replica(proxy_request, **kwargs):
        del proxy_request, kwargs
        return make_proxy_response()

    clients = {}
    for replica_url in replica_urls:
        client = mock.MagicMock()
        client.build_request.return_value = mock.sentinel.proxy_request
        if replica_url == failing_url:
            client.send = mock.AsyncMock(
                side_effect=httpx.ReadTimeout('timed out'))
        else:
            client.send = mock.AsyncMock(side_effect=send_to_healthy_replica)
        clients[replica_url] = client
        lb._client_pool[replica_url] = client

    return clients, healthy_responses


@pytest.mark.asyncio
async def test_proxy_error_releases_least_load_accounting():
    lb = _make_load_balancer()
    replica_url = 'http://replica'
    policy = lb._load_balancing_policy
    policy.set_ready_replicas([replica_url])
    client = mock.MagicMock()
    client.build_request.return_value = mock.sentinel.proxy_request
    client.send = mock.AsyncMock(side_effect=httpx.ReadTimeout('timed out'))
    lb._client_pool[replica_url] = client

    result = await lb._proxy_request_to(replica_url, _make_request())

    assert isinstance(result, httpx.ReadTimeout)
    assert policy.load_map.get(replica_url) == 0


@pytest.mark.asyncio
async def test_begin_request_error_preserves_least_load_accounting():
    lb = _make_load_balancer()
    replica_url = 'http://replica'
    request = _make_request()
    policy = lb._load_balancing_policy
    policy.set_ready_replicas([replica_url])
    policy.pre_execute_hook(replica_url, request)

    def raise_begin_request(replica_url_arg, request_arg):
        del replica_url_arg, request_arg
        raise RuntimeError('begin request failed')

    policy.begin_request = raise_begin_request

    with pytest.raises(RuntimeError, match='begin request failed'):
        await lb._proxy_request_to(replica_url, request)

    assert policy.load_map.get(replica_url) == 1


@pytest.mark.parametrize('spec_version', ['2.3', '2.4'])
@pytest.mark.asyncio
async def test_streaming_response_releases_least_load_accounting_on_close(
        spec_version):
    lb = _make_load_balancer()
    replica_url = 'http://replica'
    client = mock.MagicMock()
    client.build_request.return_value = mock.sentinel.proxy_request

    async def response_body():
        yield b'response'

    proxy_response = _make_streaming_response(response_body())
    client.send = mock.AsyncMock(return_value=proxy_response)
    lb._client_pool[replica_url] = client
    lb._load_balancing_policy.set_ready_replicas([replica_url])

    response = await lb._proxy_request_to(replica_url, _make_request())

    assert lb._load_balancing_policy.load_map.get(replica_url) == 1
    messages = []

    receive_event = asyncio.Event()

    async def receive():
        await receive_event.wait()

    async def send(message):
        messages.append(message)

    await response({
        'type': 'http',
        'asgi': {
            'spec_version': spec_version
        }
    }, receive, send)

    assert lb._load_balancing_policy.load_map.get(replica_url) == 0
    assert any(message.get('body') == b'response' for message in messages)
    proxy_response.aclose.assert_awaited_once()


@pytest.mark.parametrize('spec_version', ['2.3', '2.4'])
@pytest.mark.asyncio
async def test_streaming_response_error_releases_least_load_accounting(
        spec_version):
    lb = _make_load_balancer()
    replica_url = 'http://replica'
    client = mock.MagicMock()
    client.build_request.return_value = mock.sentinel.proxy_request

    async def response_body():
        raise httpx.ReadTimeout('timed out')
        yield b'unreachable'

    proxy_response = _make_streaming_response(
        response_body(), aclose_side_effect=RuntimeError('aclose failed'))
    client.send = mock.AsyncMock(return_value=proxy_response)
    lb._client_pool[replica_url] = client
    lb._load_balancing_policy.set_ready_replicas([replica_url])

    response = await lb._proxy_request_to(replica_url, _make_request())

    receive_event = asyncio.Event()

    async def receive():
        await receive_event.wait()

    async def send(message):
        del message

    with pytest.raises(httpx.ReadTimeout, match='timed out'):
        await response({
            'type': 'http',
            'asgi': {
                'spec_version': spec_version
            }
        }, receive, send)
    assert lb._load_balancing_policy.load_map.get(replica_url) == 0
    proxy_response.aclose.assert_awaited_once()


@pytest.mark.parametrize('spec_version', ['2.3', '2.4'])
@pytest.mark.asyncio
async def test_client_disconnect_before_streaming_releases_load_accounting(
        spec_version):
    lb = _make_load_balancer()
    replica_url = 'http://replica'
    client = mock.MagicMock()
    client.build_request.return_value = mock.sentinel.proxy_request

    async def response_body():
        await asyncio.Event().wait()
        yield b'unreachable'

    proxy_response = _make_streaming_response(response_body())
    client.send = mock.AsyncMock(return_value=proxy_response)
    lb._client_pool[replica_url] = client
    lb._load_balancing_policy.set_ready_replicas([replica_url])

    response = await lb._proxy_request_to(replica_url, _make_request())

    await _run_response_with_client_disconnect(response, spec_version)

    assert lb._load_balancing_policy.load_map.get(replica_url) == 0
    proxy_response.aclose.assert_awaited_once()


@pytest.mark.parametrize('spec_version', ['2.3', '2.4'])
@pytest.mark.asyncio
async def test_proxy_retries_spread_load_after_failure_and_disconnect(
        spec_version, monkeypatch):
    lb = _make_load_balancer()
    replica_urls = [
        'http://failing-replica',
        'http://healthy-replica-1',
        'http://healthy-replica-2',
    ]
    failing_url = replica_urls[0]
    _, healthy_responses = _configure_multi_replica_clients(
        lb, replica_urls, failing_url)

    policy = lb._load_balancing_policy
    policy.set_ready_replicas(replica_urls)
    request = _make_request()
    request.is_disconnected = mock.AsyncMock(return_value=False)
    monkeypatch.setattr(load_balancer.asyncio, 'sleep', mock.AsyncMock())

    # The failed attempt and every disconnected response must release its
    # load before the next request is selected.
    for _ in range(4):
        response = await lb._proxy_with_retries(request)
        await _run_response_with_client_disconnect(response, spec_version)
        assert all(
            policy.load_map.get(replica_url) == 0
            for replica_url in replica_urls)

    assert [
        lb._client_pool[replica_url].send.await_count
        for replica_url in replica_urls
    ] == [2, 2, 2]
    assert all(
        response.aclose.await_count == 1 for response in healthy_responses)


@pytest.mark.parametrize('spec_version', ['2.3', '2.4'])
@pytest.mark.asyncio
async def test_proxy_stops_retrying_after_client_disconnect_without_leaking_load(
        spec_version):
    lb = _make_load_balancer()
    replica_urls = [
        'http://failing-replica',
        'http://healthy-replica-1',
        'http://healthy-replica-2',
    ]
    clients, healthy_responses = _configure_multi_replica_clients(
        lb, replica_urls, replica_urls[0])

    policy = lb._load_balancing_policy
    policy.set_ready_replicas(replica_urls)
    request = _make_request()
    request.is_disconnected = mock.AsyncMock(return_value=True)

    result_statuses = []
    for _ in range(4):
        result = await lb._proxy_with_retries(request)
        result_statuses.append(result.status_code)
        if result.status_code != 499:
            await _run_response_with_client_disconnect(result, spec_version)
        assert all(
            policy.load_map.get(replica_url) == 0
            for replica_url in replica_urls)

    assert result_statuses == [499, 200, 200, 499]
    assert request.is_disconnected.await_count == 2
    assert [
        clients[replica_url].send.await_count for replica_url in replica_urls
    ] == [2, 1, 1]
    assert all(
        response.aclose.await_count == 1 for response in healthy_responses)


@pytest.mark.asyncio
async def test_missing_client_releases_least_load_accounting():
    lb = _make_load_balancer()
    replica_url = 'http://replica'
    policy = lb._load_balancing_policy
    policy.set_ready_replicas([replica_url])

    result = await lb._proxy_request_to(replica_url, _make_request())

    assert isinstance(result, RuntimeError)
    assert policy.load_map.get(replica_url) == 0


def test_late_completion_does_not_recreate_retired_replica_load():
    policy = load_balancing_policies.LeastLoadPolicy()
    replica_url = 'http://replica'
    request = _make_request()

    policy.set_ready_replicas([replica_url])
    policy.pre_execute_hook(replica_url, request)
    policy.set_ready_replicas([])
    assert replica_url not in policy.load_map

    policy.post_execute_hook(replica_url, request)

    assert replica_url not in policy.load_map


def test_least_load_rotates_equal_load_ties():
    policy = load_balancing_policies.LeastLoadPolicy()
    replicas = ['http://replica-1', 'http://replica-2', 'http://replica-3']
    policy.set_ready_replicas(replicas)

    selected_replicas = [policy._select_replica(None) for _ in range(6)]

    assert selected_replicas == replicas * 2


def test_instance_aware_least_load_rotates_equal_load_ties():
    policy = load_balancing_policies.InstanceAwareLeastLoadPolicy()
    replicas = ['http://replica-1', 'http://replica-2']
    policy.set_ready_replicas(replicas)

    selected_replicas = [policy._select_replica(None) for _ in range(4)]

    assert selected_replicas == replicas * 2


def _patch_controller_sync_response(monkeypatch, replica_urls):
    mock_response = mock.MagicMock()
    mock_response.raise_for_status = mock.MagicMock()
    mock_response.json = mock.AsyncMock(
        return_value={'replica_info': {url: {} for url in replica_urls}})
    post_cm = mock.MagicMock()
    post_cm.__aenter__ = mock.AsyncMock(return_value=mock_response)
    post_cm.__aexit__ = mock.AsyncMock(return_value=False)

    mock_session = mock.MagicMock()
    mock_session.post = mock.MagicMock(return_value=post_cm)
    session_cm = mock.MagicMock()
    session_cm.__aenter__ = mock.AsyncMock(return_value=mock_session)
    session_cm.__aexit__ = mock.AsyncMock(return_value=False)
    monkeypatch.setattr(load_balancer.aiohttp, 'ClientSession',
                        lambda: session_cm)


@pytest.mark.asyncio
async def test_retired_replica_client_stays_open_until_last_stream_finishes(
        monkeypatch):
    lb = _make_load_balancer()
    retiring_url = 'http://replica-1'
    staying_url = 'http://replica-2'

    finish_stream_1 = asyncio.Event()
    finish_stream_2 = asyncio.Event()

    async def stream_body(gate: asyncio.Event, payload: bytes):
        yield payload + b'-chunk1'
        await gate.wait()
        yield payload + b'-chunk2'

    retiring_client = mock.MagicMock()
    retiring_client.build_request.return_value = mock.sentinel.proxy_request
    retiring_client.aclose = mock.AsyncMock()
    resp_1 = _make_streaming_response(stream_body(finish_stream_1, b's1'))
    resp_2 = _make_streaming_response(stream_body(finish_stream_2, b's2'))
    retiring_client.send = mock.AsyncMock(side_effect=[resp_1, resp_2])

    staying_client = mock.MagicMock()
    staying_client.aclose = mock.AsyncMock()

    lb._client_pool[retiring_url] = retiring_client
    lb._client_pool[staying_url] = staying_client
    lb._load_balancing_policy.set_ready_replicas([retiring_url, staying_url])

    streaming_1 = await lb._proxy_request_to(retiring_url, _make_request())
    streaming_2 = await lb._proxy_request_to(retiring_url, _make_request())

    received_1: List[Dict[str, Any]] = []
    received_2: List[Dict[str, Any]] = []
    never_disconnect = asyncio.Event()

    async def receive():
        await never_disconnect.wait()

    task_1 = asyncio.create_task(
        streaming_1({
            'type': 'http',
            'asgi': {
                'spec_version': '2.3'
            }
        }, receive, mock.AsyncMock(side_effect=received_1.append)))
    task_2 = asyncio.create_task(
        streaming_2({
            'type': 'http',
            'asgi': {
                'spec_version': '2.3'
            }
        }, receive, mock.AsyncMock(side_effect=received_2.append)))
    await asyncio.sleep(0)

    # Retire replica-1 while both streams are in flight.
    _patch_controller_sync_response(monkeypatch, [staying_url])
    close_tasks = await lb._sync_with_controller_once()
    await asyncio.gather(*close_tasks)

    assert retiring_url not in lb._client_pool
    assert retiring_client in lb._draining_clients
    retiring_client.aclose.assert_not_awaited()

    # Completing the first stream must keep the client open for the second.
    finish_stream_1.set()
    await task_1
    retiring_client.aclose.assert_not_awaited()
    assert retiring_client in lb._draining_clients

    # Re-admitting the same URL allocates a fresh client without closing the
    # draining client early, and finishing the old stream must not decrement
    # load acquired on the replacement client.
    _patch_controller_sync_response(monkeypatch, [retiring_url, staying_url])
    await lb._sync_with_controller_once()
    replacement_client = lb._client_pool[retiring_url]
    assert replacement_client is not retiring_client
    retiring_client.aclose.assert_not_awaited()

    finish_replacement = asyncio.Event()
    replacement_resp = _make_streaming_response(
        stream_body(finish_replacement, b's3'))
    replacement_client.build_request = mock.MagicMock(
        return_value=mock.sentinel.replacement_request)
    replacement_client.send = mock.AsyncMock(return_value=replacement_resp)
    streaming_3 = await lb._proxy_request_to(retiring_url, _make_request())
    assert lb._load_balancing_policy.load_map.get(retiring_url) == 1

    # Completing the last in-flight stream on the old client closes the retired
    # client cleanly while leaving the replacement client's load count at 1.
    finish_stream_2.set()
    await task_2
    retiring_client.aclose.assert_awaited_once()
    assert retiring_client not in lb._draining_clients
    assert retiring_client not in lb._active_requests_per_client
    assert lb._load_balancing_policy.load_map.get(retiring_url) == 1

    finish_replacement.set()
    await streaming_3({
        'type': 'http',
        'asgi': {
            'spec_version': '2.3'
        }
    }, receive, mock.AsyncMock())
    assert lb._load_balancing_policy.load_map.get(retiring_url) == 0
    await replacement_client.aclose()

    bodies_1 = b''.join(m.get('body', b'') for m in received_1)
    bodies_2 = b''.join(m.get('body', b'') for m in received_2)
    assert bodies_1 == b's1-chunk1s1-chunk2'
    assert bodies_2 == b's2-chunk1s2-chunk2'


@pytest.mark.asyncio
async def test_idle_retired_replica_client_closes_on_sync(monkeypatch):
    lb = _make_load_balancer()
    retiring_url = 'http://replica-1'
    staying_url = 'http://replica-2'
    idle_client = mock.MagicMock()
    idle_client.aclose = mock.AsyncMock()
    staying_client = mock.MagicMock()
    staying_client.aclose = mock.AsyncMock()
    lb._client_pool[retiring_url] = idle_client
    lb._client_pool[staying_url] = staying_client
    lb._load_balancing_policy.set_ready_replicas([retiring_url, staying_url])

    _patch_controller_sync_response(monkeypatch, [staying_url])
    close_tasks = await lb._sync_with_controller_once()
    assert len(close_tasks) == 1
    await asyncio.gather(*close_tasks)

    idle_client.aclose.assert_awaited_once()
    staying_client.aclose.assert_not_awaited()
    assert not lb._draining_clients


@pytest.mark.asyncio
async def test_retired_replica_client_closes_when_send_fails_in_flight(
        monkeypatch):
    lb = _make_load_balancer()
    retiring_url = 'http://replica-1'
    send_started = asyncio.Event()
    allow_fail = asyncio.Event()

    async def failing_send(proxy_request, **kwargs):
        del proxy_request, kwargs
        send_started.set()
        await allow_fail.wait()
        raise httpx.ReadTimeout('timed out')

    client = mock.MagicMock()
    client.build_request.return_value = mock.sentinel.proxy_request
    client.send = mock.AsyncMock(side_effect=failing_send)
    client.aclose = mock.AsyncMock()
    lb._client_pool[retiring_url] = client
    lb._load_balancing_policy.set_ready_replicas([retiring_url])

    proxy_task = asyncio.create_task(
        lb._proxy_request_to(retiring_url, _make_request()))
    await send_started.wait()

    _patch_controller_sync_response(monkeypatch, [])
    close_tasks = await lb._sync_with_controller_once()
    assert close_tasks == []
    client.aclose.assert_not_awaited()

    allow_fail.set()
    result = await proxy_task
    assert isinstance(result, httpx.ReadTimeout)
    client.aclose.assert_awaited_once()
    assert not lb._draining_clients
    assert not lb._active_requests_per_client
