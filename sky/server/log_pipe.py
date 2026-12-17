"""Streams a log tail to its HTTP response without storing it.

A log tail (``sky logs``, ``sky jobs logs``, ...) runs as a request, and the
output of a request goes to its log file on the API server, where the response
reads it. For a tail, that file would be a second copy of the job's whole log,
kept until the response ends. A client that follows a running job can take days.

Such a tail runs in a thread of the process that serves its response, so its
output can go through a pipe instead. The pipe also slows the tail down to the
speed of the client: the tail waits while the pipe is full.
"""
import asyncio
import io
import os
import select
import threading
from typing import Callable, List, Optional

# How often a tail that waits for its client checks if it was canceled.
_CANCEL_CHECK_INTERVAL_SECONDS = 0.5
_READ_ALL_CHUNK_SIZE = 64 * 1024
_WRITE_BUFFER_SIZE = 8 * 1024


class PipeWriter(io.TextIOBase):
    """The end of the pipe that the tail prints to. Thread-safe.

    Buffered like a file: output is in the pipe after a flush.

    Output that nobody will read, because the response ended or the tail was
    canceled, is dropped: the tail is about to be stopped, and must neither
    block nor fail until then.
    """
    encoding = 'utf-8'

    def __init__(self, fd: int) -> None:
        super().__init__()
        self._fd: Optional[int] = fd
        self._buffer = bytearray()
        self._lock = threading.Lock()
        self._closed = False
        self._dropping = False
        self.is_canceled: Callable[[], bool] = lambda: False

    def writable(self) -> bool:
        return True

    @property
    def closed(self) -> bool:
        return self._closed

    def fileno(self) -> int:
        if self._fd is None:
            raise ValueError('The pipe is closed')
        return self._fd

    def duplicate(self) -> 'PipeWriter':
        """Returns a second writer to the same pipe, to be closed on its own."""
        self.flush()
        writer = PipeWriter(os.dup(self.fileno()))
        writer.is_canceled = self.is_canceled
        return writer

    def write(self, text: str) -> int:
        with self._lock:
            self._buffer += text.encode('utf-8', errors='replace')
            if len(self._buffer) >= _WRITE_BUFFER_SIZE:
                self._write_buffer()
        self._close_fd_after_write()
        return len(text)

    def flush(self) -> None:
        with self._lock:
            self._write_buffer()
        self._close_fd_after_write()

    def _write_buffer(self) -> None:
        data = memoryview(bytes(self._buffer))
        self._buffer.clear()
        while data and not self._dropping and self._fd is not None:
            try:
                data = data[os.write(self._fd, data):]
            except BlockingIOError:
                self._wait_for_space(self._fd)
            except BrokenPipeError:
                self._dropping = True

    def _wait_for_space(self, fd: int) -> None:
        # Not select.select(), which fails for a file descriptor over 1023.
        poll = select.poll()
        poll.register(fd, select.POLLOUT)
        while not poll.poll(_CANCEL_CHECK_INTERVAL_SECONDS * 1000):
            if self.is_canceled():
                self._dropping = True
                return

    def close(self) -> None:
        """Flushes and closes the writer. Also called on garbage collection.

        The server closes the writer of a failed tail while a thread of the
        tail may still write. The number of a closed file descriptor is reused,
        so closing it then could send that output to another file or connection.
        Instead, the write in progress closes it when it is done.
        """
        self._closed = True
        if self._lock.acquire(blocking=False):
            try:
                self._write_buffer()
                self._close_fd()
            finally:
                self._lock.release()
        else:
            self._dropping = True

    def _close_fd_after_write(self) -> None:
        if self._closed and self._lock.acquire(blocking=False):
            try:
                self._close_fd()
            finally:
                self._lock.release()

    def _close_fd(self) -> None:
        if self._fd is not None:
            os.close(self._fd)
            self._fd = None


class LogPipe:
    """A pipe from a log tail to the response that streams it."""

    def __init__(self) -> None:
        self._read_fd, write_fd = os.pipe()
        os.set_blocking(self._read_fd, False)
        os.set_blocking(write_fd, False)
        self._open = True
        self._eof = False
        self.writer = PipeWriter(write_fd)

    async def read(self, size: int = -1) -> bytes:
        """Reads what is in the pipe, up to ``size`` bytes. Does not wait.

        Returns b'' when the pipe is empty, like a read at the end of a file
        that still grows.
        """
        if size >= 0:
            return self._read_available(size)
        chunks: List[bytes] = []
        while True:
            chunk = self._read_available(_READ_ALL_CHUNK_SIZE)
            if not chunk:
                return b''.join(chunks)
            chunks.append(chunk)

    def _read_available(self, size: int) -> bytes:
        try:
            chunk = os.read(self._read_fd, size)
        except BlockingIOError:
            return b''
        self._eof = not chunk
        return chunk

    async def wait_readable(self, timeout: float) -> None:
        """Waits until there is something to read, at most ``timeout``."""
        if self._eof:
            # A pipe without a writer is always readable.
            await asyncio.sleep(timeout)
            return
        # Not asyncio.wait_for(), which can lose a cancel that coincides with
        # new output before Python 3.12. The client of a busy stream would then
        # disconnect without ending it.
        loop = asyncio.get_running_loop()
        wake: asyncio.Future = loop.create_future()

        def set_wake() -> None:
            if not wake.done():
                wake.set_result(None)

        timer = loop.call_later(timeout, set_wake)
        loop.add_reader(self._read_fd, set_wake)
        try:
            await wake
        finally:
            timer.cancel()
            loop.remove_reader(self._read_fd)

    def close(self) -> None:
        """Closes the reading end. From now on the tail's output is dropped."""
        if self._open:
            self._open = False
            os.close(self._read_fd)

    def __del__(self) -> None:
        # The response never started, e.g. the client was already gone.
        self.close()
