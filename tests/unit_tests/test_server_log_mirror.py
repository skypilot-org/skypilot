"""Unit tests for charts/skypilot/files/server_log_mirror.py."""
import importlib.util
import os
import pathlib
import subprocess
import sys
import threading
import time

import pytest

_SCRIPT = (pathlib.Path(__file__).resolve().parents[2] / 'charts' / 'skypilot' /
           'files' / 'server_log_mirror.py')
_WAIT_SECONDS = 10


@pytest.fixture
def mirror(monkeypatch):
    spec = importlib.util.spec_from_file_location('server_log_mirror', _SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    # A writer thread that dies in a test reports through this hook.
    monkeypatch.setattr(threading, 'excepthook', lambda args: None)
    return module


def _wait_for(condition):
    deadline = time.monotonic() + _WAIT_SECONDS
    while time.monotonic() < deadline:
        if condition():
            return
        time.sleep(0.01)
    raise AssertionError('condition not reached')


def test_queue_drops_the_oldest_output_up_to_a_line_break(mirror, monkeypatch):
    monkeypatch.setattr(mirror, 'BUFFER_LIMIT', 20)
    queue = mirror.MirrorQueue()
    queue.put(b'aaaa\nbb')
    queue.put(b'bb\ncccc\n')
    queue.put(b'dddd\neeee\n')

    data, dropped = queue.take()

    # The first chunk goes because of the limit, then the rest of the line
    # that the queue would otherwise start in the middle of.
    assert data == b'cccc\ndddd\neeee\n'
    assert dropped == len(b'aaaa\nbbbb\n')


def test_writer_copies_the_queue_and_notes_dropped_bytes(
        mirror, monkeypatch, tmp_path):
    monkeypatch.setattr(mirror, 'BUFFER_LIMIT', 12)
    path = tmp_path / 'pod' / 'server.log'
    queue = mirror.MirrorQueue()
    queue.put(b'line 1\n')
    queue.put(b'line 2\n')
    queue.put(b'line 3\n')
    queue.close()

    writer = mirror.MirrorWriter(queue, str(path))
    writer.run()

    assert writer.finished
    lines = path.read_bytes().split(b'\n')
    assert lines[0].endswith(b'server log mirror: dropped 14 bytes of server '
                             b'output while the mirror was not accepting '
                             b'writes')
    assert lines[1:] == [b'line 3', b'']


def test_new_writer_thread_continues_where_a_dead_one_stopped(
        mirror, monkeypatch, tmp_path):
    path = tmp_path / 'server.log'
    queue = mirror.MirrorQueue()
    real_write = os.write
    calls = []

    def write(fd, data):
        calls.append(len(data))
        if len(calls) == 1:
            # A short write, as a volume under load makes.
            return real_write(fd, data[:5])
        if len(calls) == 2:
            raise RuntimeError('unexpected')
        return real_write(fd, data)

    monkeypatch.setattr(mirror.os, 'write', write)
    queue.put(b'first line\nsecond line\n')
    supervisor = mirror.WriterSupervisor(mirror.MirrorWriter(queue, str(path)))
    first = supervisor.thread
    first.join(_WAIT_SECONDS)
    assert not first.is_alive()
    assert path.read_bytes() == b'first'

    supervisor.ensure_running()

    assert supervisor.thread is not first
    _wait_for(lambda: path.read_bytes() == b'first line\nsecond line\n')
    queue.put(b'third line\n')
    _wait_for(
        lambda: path.read_bytes() == b'first line\nsecond line\nthird line\n')
    queue.close()
    supervisor.thread.join(_WAIT_SECONDS)
    assert supervisor.writer.finished
    # A writer that finished is not started again.
    last = supervisor.thread
    supervisor.ensure_running(wait=False)
    assert supervisor.thread is last


def test_supervisor_waits_longer_between_restarts_of_a_writer_that_keeps_dying(
        mirror, monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(mirror.time, 'monotonic', lambda: now[0])
    starts = []

    class DyingWriter:
        finished = False
        pending = b''

        def run(self):
            starts.append(now[0])
            raise RuntimeError('unexpected')

    supervisor = mirror.WriterSupervisor(DyingWriter())

    def restarted_after(seconds):
        supervisor.thread.join(_WAIT_SECONDS)
        now[0] += seconds
        before = len(starts)
        supervisor.ensure_running()
        supervisor.thread.join(_WAIT_SECONDS)
        return len(starts) > before

    assert restarted_after(0)  # the first replacement is immediate
    assert not restarted_after(1.9)
    assert restarted_after(0.2)
    assert not restarted_after(3.9)
    assert restarted_after(0.2)
    # At exit the queue is flushed without waiting.
    supervisor.ensure_running(wait=False)
    supervisor.thread.join(_WAIT_SECONDS)
    assert len(starts) == 5


def test_a_message_that_cannot_be_written_does_not_raise(mirror, monkeypatch):

    class ClosedStream:

        def write(self, text):
            raise ValueError('I/O operation on closed file')

        def flush(self):
            raise BrokenPipeError()

    monkeypatch.setattr(mirror.sys, 'stderr', ClosedStream())

    mirror._warn('cannot write')  # pylint: disable=protected-access


def test_copies_a_fifo_to_the_mirror_file_until_the_writer_closes_it(tmp_path):
    fifo = tmp_path / 'skylog-mirror'
    path = tmp_path / 'mirror' / 'pod' / 'server.log'
    os.mkfifo(fifo)

    # Returns once the copier holds the FIFO's read end.
    subprocess.run(
        [sys.executable, '-I', '-S',
         str(_SCRIPT),
         str(fifo),
         str(path)],
        check=True,
        timeout=_WAIT_SECONDS)
    with open(fifo, 'wb') as f:
        f.write(b'out 1\nout 2\n')
        f.flush()
        _wait_for(
            lambda: path.exists() and path.read_bytes() == b'out 1\nout 2\n')
        f.write(b'out 3\n')

    _wait_for(lambda: path.read_bytes() == b'out 1\nout 2\nout 3\n')
