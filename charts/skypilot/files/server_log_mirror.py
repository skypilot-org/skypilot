"""Copies the API server's output from a FIFO to a log mirror file.

Usage: python3 -I -S server_log_mirror.py FIFO MIRROR_FILE

The process opens FIFO for reading and forks, and the parent exits 0 right
away. Once it has exited, opening FIFO for writing does not block. The child
copies FIFO to MIRROR_FILE until FIFO reaches end of file.

MIRROR_FILE is usually on a network volume, where mkdir, open and write can
block for minutes. Only the writer thread touches it. The main thread reads
FIFO as soon as data arrives and queues it in memory, so the process writing
FIFO never waits on the volume. When more than BUFFER_LIMIT bytes are queued,
the oldest output is dropped, up to a line break so that MIRROR_FILE keeps
whole lines, and the writer puts a line saying how many bytes were dropped
into MIRROR_FILE at the gap. Errors from the volume are retried with backoff,
so mirroring resumes when the volume recovers. A writer thread that ends on any
other error is replaced, and the new one continues with the first byte that
was not written.

Only the standard library is used: the chart runs this with the image's
Python, without site-packages.
"""
import collections
import os
import signal
import sys
import threading
import time

# Most output queued while the mirror is not accepting writes: about 13 minutes
# of it at 20 KiB/s. The queue is in the API server's container and counts
# against its memory limit.
BUFFER_LIMIT = 16 * 1024 * 1024
# Largest read from FIFO and largest batch written to MIRROR_FILE.
CHUNK_SIZE = 1024 * 1024
RETRY_MAX_SECONDS = 30
# How long queued output may take to reach MIRROR_FILE after FIFO closes.
EXIT_FLUSH_SECONDS = 2


def _info(message):
    # A message that cannot be written must not end the thread that reports.
    try:
        sys.stderr.write(f'server log mirror: {message}\n')
        sys.stderr.flush()
    except (OSError, ValueError):
        pass


def _warn(message):
    _info(f'warning: {message}')


def _utc_now():
    return time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())


class _Stop(Exception):
    """Raised in the main thread by SIGTERM."""


def _raise_stop(signum, frame):
    del signum, frame
    raise _Stop()


class MirrorQueue:
    """Output read from FIFO that the writer has not taken yet."""

    def __init__(self):
        self.cond = threading.Condition()
        self.chunks = collections.deque()
        self.queued_bytes = 0
        # Bytes dropped since the writer last took a batch.
        self.dropped_bytes = 0
        # The queue starts inside a line whose beginning was dropped.
        self.mid_line = False
        self.closed = False

    def put(self, data):
        with self.cond:
            was_dropping = self.dropped_bytes > 0
            self.chunks.append(data)
            self.queued_bytes += len(data)
            self._drop_oldest()
            started_dropping = not was_dropping and self.dropped_bytes > 0
            self.cond.notify()
        if started_dropping:
            _warn('the mirror is not accepting writes; dropping the oldest '
                  f'output beyond {BUFFER_LIMIT} bytes')

    def _drop_oldest(self):
        # Whole chunks go while over the limit; then the rest of the line the
        # queue starts in, so that the mirror holds only whole lines.
        while self.chunks and (self.queued_bytes > BUFFER_LIMIT or
                               self.mid_line):
            head = self.chunks.popleft()
            cut = len(head)
            if self.queued_bytes <= BUFFER_LIMIT:
                newline = head.find(b'\n')
                if 0 <= newline < len(head) - 1:
                    cut = newline + 1
                    self.chunks.appendleft(head[cut:])
            self.queued_bytes -= cut
            self.dropped_bytes += cut
            self.mid_line = head[cut - 1] != ord('\n')

    def close(self):
        with self.cond:
            self.closed = True
            self.cond.notify()

    def take(self):
        """Waits for output to write.

        Returns (batch, bytes dropped just before the batch), or None once
        the queue is closed and empty.
        """
        with self.cond:
            while not self.chunks and not self.closed:
                self.cond.wait()
            parts = []
            size = 0
            while self.chunks and size < CHUNK_SIZE:
                part = self.chunks.popleft()
                parts.append(part)
                size += len(part)
            self.queued_bytes -= size
            dropped, self.dropped_bytes = self.dropped_bytes, 0
        if not parts and not dropped:
            return None
        return b''.join(parts), dropped


class MirrorWriter:
    """Appends the output MirrorQueue holds to MIRROR_FILE.

    run() is the body of the writer thread. What it holds between two writes
    is kept on the object, so that when a writer thread has died, a new thread
    calling run() continues with the first byte that was not written.
    """

    def __init__(self, queue, path):
        self.queue = queue
        self.path = path
        self.fd = -1
        # Taken from the queue and not written yet.
        self.pending = b''
        # Bytes the queue dropped just before pending.
        self.pending_dropped = 0
        self.at_line_start = True
        self.failing = False
        self.retry_seconds = 1
        # run() returned because the queue was closed and empty.
        self.finished = False

    def run(self):
        while True:
            if not self.pending:
                item = self.queue.take()
                if item is None:
                    self.finished = True
                    return
                data, dropped = item
                if dropped:
                    note = (f'{_utc_now()} server log mirror: dropped '
                            f'{dropped} bytes of server output while the '
                            'mirror was not accepting writes\n').encode()
                    data = (b'' if self.at_line_start else b'\n') + note + data
                self.pending_dropped = dropped
                self.pending = data
            self._write_pending()
            if self.pending_dropped:
                _info('the mirror is accepting writes again; dropped '
                      f'{self.pending_dropped} bytes')
                self.pending_dropped = 0

    def _write_pending(self):
        while self.pending:
            try:
                if self.fd < 0:
                    os.makedirs(os.path.dirname(self.path), exist_ok=True)
                    self.fd = os.open(
                        self.path,
                        os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_CLOEXEC,
                        0o666)
                written = os.write(self.fd, self.pending)
            except OSError as e:
                if not self.failing:
                    _warn(f'cannot write {self.path}: {e}; retrying')
                    self.failing = True
                if self.fd >= 0:
                    try:
                        os.close(self.fd)
                    except OSError:
                        pass
                    self.fd = -1
                time.sleep(self.retry_seconds)
                self.retry_seconds = min(self.retry_seconds * 2,
                                         RETRY_MAX_SECONDS)
                continue
            if written:
                self.at_line_start = self.pending[written - 1] == ord('\n')
                self.pending = self.pending[written:]
            self.retry_seconds = 1
            if self.failing:
                _info(f'writing {self.path} again')
                self.failing = False


class WriterSupervisor:
    """Keeps a thread running MirrorWriter.run().

    Errors from the volume are retried inside the writer, so a writer thread
    ends early only on an error nothing expected. The reader calls
    ensure_running() after each read. A dead thread is then replaced, at once
    the first time and after a wait that doubles up to RETRY_MAX_SECONDS while
    new threads keep dying.
    """

    def __init__(self, writer):
        self.writer = writer
        self.restart_seconds = 1
        self.restart_not_before = 0.0
        self._start()

    def _start(self):
        self.thread = threading.Thread(target=self.writer.run, daemon=True)
        self.started_at = time.monotonic()
        self.thread.start()

    def ensure_running(self, wait=True):
        if self.thread.is_alive() or self.writer.finished:
            return
        now = time.monotonic()
        if wait and now < self.restart_not_before:
            return
        if now - self.started_at >= RETRY_MAX_SECONDS:
            self.restart_seconds = 1
        else:
            self.restart_seconds = min(self.restart_seconds * 2,
                                       RETRY_MAX_SECONDS)
        self.restart_not_before = now + self.restart_seconds
        _warn('the writer thread ended on an unexpected error; starting a '
              f'new one, with {len(self.writer.pending)} bytes taken and not '
              'written yet')
        self._start()


def main():
    fifo, path = sys.argv[1], sys.argv[2]
    # Gives FIFO a reader before the parent exits, so the caller's open for
    # writing does not block. Closed once the blocking open below returns.
    guard = os.open(fifo, os.O_RDONLY | os.O_NONBLOCK)
    if os.fork() > 0:
        os._exit(0)  # pylint: disable=protected-access
    # Returns when the writer opens FIFO. Reads then block until data
    # arrives and return end of file once the writer closes FIFO.
    fd = os.open(fifo, os.O_RDONLY)
    os.close(guard)
    signal.signal(signal.SIGTERM, _raise_stop)

    queue = MirrorQueue()
    supervisor = WriterSupervisor(MirrorWriter(queue, path))
    try:
        while True:
            data = os.read(fd, CHUNK_SIZE)
            if not data:
                break
            queue.put(data)
            supervisor.ensure_running()
    except _Stop:
        pass
    queue.close()
    supervisor.ensure_running(wait=False)
    supervisor.thread.join(EXIT_FLUSH_SECONDS)
    if supervisor.thread.is_alive():
        _warn(f'exiting while a write to {path} is still blocked, with '
              f'{queue.queued_bytes} more bytes queued')
    # The writer may be blocked on the volume; do not wait for it.
    os._exit(0)  # pylint: disable=protected-access


if __name__ == '__main__':
    main()
