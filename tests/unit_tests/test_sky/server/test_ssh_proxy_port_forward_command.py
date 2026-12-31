"""The SSH proxy builds its kubectl port-forward command off the event loop.

Building the command runners reads the cluster YAML from the state database.
The websocket handler runs on the server's event loop, so a slow database
would stall every other connection of the process if that read ran there.
"""
import threading
from unittest import mock

import pytest

from sky.server import server
from sky.utils import context


def _handle(head_ssh_port, runner_threads):
    runner = mock.MagicMock()
    runner.port_forward_command.return_value = ['kubectl', 'port-forward']

    def get_command_runners():
        runner_threads.append(threading.get_ident())
        return [runner]

    handle = mock.MagicMock()
    handle.head_ssh_port = head_ssh_port
    handle.get_command_runners.side_effect = get_command_runners
    return handle, runner


@pytest.mark.asyncio
async def test_command_runners_are_built_off_the_event_loop():
    runner_threads = []
    handle, runner = _handle(None, runner_threads)

    # pylint: disable-next=protected-access
    command = await server._kubectl_port_forward_command(handle)

    assert command == ['kubectl', 'port-forward']
    assert runner_threads and runner_threads[0] != threading.get_ident()
    # sshd listens on 22 unless the pod uses the host network.
    forwarded = [(None, 22)]
    runner.port_forward_command.assert_called_once_with(port_forward=forwarded)


@pytest.mark.asyncio
async def test_host_network_ssh_port_is_forwarded():
    handle, runner = _handle(10022, [])

    # pylint: disable-next=protected-access
    await server._kubectl_port_forward_command(handle)

    forwarded = [(None, 10022)]
    runner.port_forward_command.assert_called_once_with(port_forward=forwarded)


@pytest.mark.asyncio
async def test_command_runners_see_the_request_context():
    """The thread reads the cluster YAML in the caller's context."""
    seen = []
    handle, _ = _handle(None, [])

    def get_command_runners():
        seen.append(context.get())
        return [mock.MagicMock()]

    handle.get_command_runners.side_effect = get_command_runners

    context.initialize()
    # pylint: disable-next=protected-access
    await server._kubectl_port_forward_command(handle)

    assert seen == [context.get()]
