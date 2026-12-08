"""The capture sink: one server process writes the capture FIFO (DEF-BRIDGE-32-CAPTURE-WRITER).

Two sinks in this process stand for two servers: flock refuses a second open of the lock
file in one process too. A ticker replaces the lock retry interval, so no test waits on time.
"""

import os
import queue
import select
from types import SimpleNamespace

import pytest

from jupyterlab_audio_extension import sink
from jupyterlab_audio_extension.sink import CAPTURE_LOCK_NAME, FifoSink


class Log:
    """A recording logger: warnings and errors are recorded, info and debug are not."""

    def __init__(self):
        self.lines = []

    def warning(self, message, *args):
        self.lines.append(message % args)

    error = warning

    def info(self, *args):
        pass

    debug = info


@pytest.fixture
def retry(monkeypatch):
    """Drive the lock retries without real time: `retry.calls.get()` returns once a refused
    writer thread waits for its next attempt, and `retry.ticks.put(None)` lets it try."""
    calls, ticks = queue.Queue(), queue.Queue()

    def wait(stop):
        calls.put(None)
        ticks.get()
        return stop.is_set()

    monkeypatch.setattr(sink, "_retry_wait", wait)
    return SimpleNamespace(calls=calls, ticks=ticks)


def test_a_second_sink_is_refused_never_opens_the_fifo_and_takes_the_lock_after_the_holder_closes(
    tmp_path, retry
):
    path = str(tmp_path / "pulseaudio.fifo")
    os.mkfifo(path)  # no reader yet, so the holder never opens a write end
    first, log = FifoSink(path, Log()), Log()
    second = FifoSink(path, log)
    opens = []
    open_fifo = second._open_fifo

    def recording_open():
        opens.append(second.locked.is_set())
        return open_fifo()

    second._open_fifo = recording_open
    rfd = None
    try:
        assert first.start() and first.locked.is_set()
        assert second.start()
        assert not second.locked.is_set() and second.holder == os.getpid()
        assert len(log.lines) == 1
        assert f"pid {os.getpid()}" in log.lines[0] and path in log.lines[0]

        retry.calls.get()
        retry.ticks.put(None)
        retry.calls.get()  # one refused retry done; the thread waits for the next
        assert len(log.lines) == 1
        assert opens == []

        first.close()  # releases the lock
        rfd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
        retry.ticks.put(None)
        second.locked.wait()
        assert (tmp_path / CAPTURE_LOCK_NAME).read_text() == str(os.getpid())
        frame = os.urandom(640)
        second.write(frame)
        select.select([rfd], [], [])
        assert os.read(rfd, 65536) == frame
        assert opens == [True]  # its only open came after it held the lock
    finally:
        second._stop.set()
        retry.ticks.put(None)
        first.close()
        second.close()
        if rfd is not None:
            os.close(rfd)


def test_close_ends_a_refused_sinks_retry_so_it_never_takes_the_lock(tmp_path, retry):
    # A refused server's soft reload closes its sink: the old retry thread must not take
    # the lock later and open the FIFO with no producer.
    path = str(tmp_path / "pulseaudio.fifo")
    first, second = FifoSink(path, Log()), FifoSink(path, Log())
    try:
        first.start()
        second.start()
        assert first.locked.is_set() and not second.locked.is_set()

        retry.calls.get()
        second._stop.set()
        retry.ticks.put(None)
        second._thread.join()  # the writer thread returned, so it never retries again
        first.close()
        assert not second.locked.is_set()
        assert second._lock_fd is None
    finally:
        first.close()
        second.close()
