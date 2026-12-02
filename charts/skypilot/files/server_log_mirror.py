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
so mirroring resumes when the volume recovers.

Only the standard library is used: the chart runs this with the image's
Python, without site-packages.
"""
import collections
import os
import signal
import sys
import threading
import time

# Most output queued while the mirror is not accepting writes.
BUFFER_LIMIT = 16 * 1024 * 1024
# Largest read from FIFO and largest batch written to MIRROR_FILE.
CHUNK_SIZE = 1024 * 1024
RETRY_MAX_SECONDS = 30
# How long queued output may take to reach MIRROR_FILE after FIFO closes.
EXIT_FLUSH_SECONDS = 2


def _info(message):
    sys.stderr.write(f'server log mirror: {message}\n')
    sys.stderr.flush()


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


def write_loop(queue, path):
    fd = -1
    at_line_start = True
    failing = False
    retry_seconds = 1
    while True:
        item = queue.take()
        if item is None:
            return
        data, dropped = item
        if dropped:
            note = (f'{_utc_now()} server log mirror: dropped {dropped} bytes '
                    'of server output while the mirror was not accepting '
                    'writes\n').encode()
            data = (b'' if at_line_start else b'\n') + note + data
        while data:
            try:
                if fd < 0:
                    os.makedirs(os.path.dirname(path), exist_ok=True)
                    fd = os.open(
                        path,
                        os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_CLOEXEC,
                        0o666)
                written = os.write(fd, data)
            except OSError as e:
                if not failing:
                    _warn(f'cannot write {path}: {e}; retrying')
                    failing = True
                if fd >= 0:
                    try:
                        os.close(fd)
                    except OSError:
                        pass
                    fd = -1
                time.sleep(retry_seconds)
                retry_seconds = min(retry_seconds * 2, RETRY_MAX_SECONDS)
                continue
            if written:
                at_line_start = data[written - 1] == ord('\n')
                data = data[written:]
            retry_seconds = 1
            if failing:
                _info(f'writing {path} again')
                failing = False
        if dropped:
            _info(f'the mirror is accepting writes again; dropped {dropped} '
                  'bytes')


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
    writer = threading.Thread(target=write_loop,
                              args=(queue, path),
                              daemon=True)
    writer.start()
    try:
        while True:
            data = os.read(fd, CHUNK_SIZE)
            if not data:
                break
            queue.put(data)
    except _Stop:
        pass
    queue.close()
    writer.join(EXIT_FLUSH_SECONDS)
    if writer.is_alive():
        _warn(f'exiting while a write to {path} is still blocked, with '
              f'{queue.queued_bytes} more bytes queued')
    # The writer may be blocked on the volume; do not wait for it.
    os._exit(0)  # pylint: disable=protected-access


if __name__ == '__main__':
    main()
