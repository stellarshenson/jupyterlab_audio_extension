"""The speaker reader: one server process reads the speaker FIFO (ACC-SPEAK-138-ONE-READER)
and the reader hop of the player debug report (ACC-PLAYER-135-DEBUG, ACC-PLAYER-139-SILENCE).

Child processes run the SpeakerReader of this tree: `python -c` with the repository root as
the working directory imports it, not an installed copy.
"""

import os
import queue
import subprocess
import sys
import threading
from pathlib import Path

from jupyterlab_audio_extension.speaker import (
    SPEAKER_FIFO_NAME,
    SPEAKER_LOCK_NAME,
    SpeakerReader,
)
from jupyterlab_audio_extension.tests.test_player import Clock

REPOSITORY = Path(__file__).resolve().parents[2]
CHUNK = 4092  # under PIPE_BUF and a whole number of frames: one write is one read

# Starts a SpeakerReader on argv[1], prints whether it holds the lock once start() returned,
# and keeps it until stdin closes.
CHILD = """
import logging, sys
logging.basicConfig(stream=sys.stderr, format="%(levelname)s %(message)s")
from jupyterlab_audio_extension.speaker import SpeakerReader
reader = SpeakerReader(sys.argv[1], logging.getLogger("child"))
reader.start()
print("locked" if reader.locked.is_set() else f"refused {reader.holder}", flush=True)
sys.stdin.read()
reader.close()
"""


class Log:
    """A recording logger."""

    def __init__(self):
        self.lines = []

    def warning(self, message, *args):
        self.lines.append(message % args)

    error = warning


def _child(path):
    return subprocess.Popen(
        [sys.executable, "-c", CHILD, path],
        cwd=REPOSITORY,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )


def _pipe_sink(path):
    """Play module-pipe-sink: create the FIFO and hold it open read-write."""
    os.mkfifo(path)
    return os.open(path, os.O_RDWR)


class Collector:
    """A listener that sets done once `expected` bytes arrived."""

    def __init__(self, expected):
        self.expected = expected
        self.data = bytearray()
        self.done = threading.Event()

    def __call__(self, chunk):
        self.data += chunk
        if len(self.data) >= self.expected:
            self.done.set()


def _fds_on(pid, path):
    links = []
    for fd in os.listdir(f"/proc/{pid}/fd"):
        try:
            links.append(os.readlink(f"/proc/{pid}/fd/{fd}"))
        except OSError:
            pass
    return [link for link in links if link == path]


def test_a_second_reader_process_is_refused_and_never_opens_the_fifo(tmp_path):
    path = str(tmp_path / SPEAKER_FIFO_NAME)
    wfd = _pipe_sink(path)
    payload = os.urandom(CHUNK * 10)
    collector = Collector(len(payload))
    reader = SpeakerReader(path, Log())
    reader.listener = collector
    child = None
    try:
        reader.start()
        assert reader.locked.is_set()
        child = _child(path)
        assert child.stdout.readline().strip() == f"refused {os.getpid()}"
        assert _fds_on(child.pid, path) == []

        for i in range(0, len(payload), CHUNK):
            os.write(wfd, payload[i : i + CHUNK])
        collector.done.wait()
        assert bytes(collector.data) == payload

        child.stdin.close()
        child.wait()
        warnings = [line for line in child.stderr.read().splitlines() if line.startswith("WARNING")]
        assert len(warnings) == 1
        assert f"pid {os.getpid()}" in warnings[0] and path in warnings[0]
    finally:
        if child is not None and child.poll() is None:
            child.kill()
            child.wait()
        reader.close()
        os.close(wfd)


def test_a_refused_reader_takes_over_when_the_holder_exits(tmp_path):
    path = str(tmp_path / SPEAKER_FIFO_NAME)
    wfd = _pipe_sink(path)
    child = _child(path)
    reader = SpeakerReader(path, Log())
    collector = Collector(CHUNK)
    reader.listener = collector
    try:
        assert child.stdout.readline().strip() == "locked"
        reader.start()
        assert not reader.locked.is_set()
        assert reader.holder == child.pid

        child.kill()
        child.wait()  # the kernel released the child's lock on exit
        reader.locked.wait()
        payload = os.urandom(CHUNK)
        os.write(wfd, payload)
        collector.done.wait()
        assert bytes(collector.data) == payload
    finally:
        if child.poll() is None:
            child.kill()
            child.wait()
        reader.close()
        os.close(wfd)


def test_a_reader_whose_sink_directory_is_missing_takes_the_lock_once_it_exists(tmp_path):
    directory = tmp_path / "missing"
    log = Log()
    reader = SpeakerReader(str(directory / SPEAKER_FIFO_NAME), log)
    try:
        reader.start()
        assert not reader.locked.is_set()
        assert reader.holder is None
        assert log.lines == []

        directory.mkdir()
        reader.locked.wait()
        assert (directory / SPEAKER_LOCK_NAME).read_text() == str(os.getpid())
    finally:
        reader.close()


def test_close_ends_a_refused_readers_retry_so_it_never_takes_the_lock(tmp_path):
    # A refused server's soft reload closes its reader: the old retry thread must not take
    # the lock later and read the FIFO with no listener.
    path = str(tmp_path / SPEAKER_FIFO_NAME)
    first, log = SpeakerReader(path, Log()), Log()
    second = SpeakerReader(path, log)
    try:
        first.start()
        second.start()  # flock refuses a second open of the lock file in one process too
        assert first.locked.is_set() and not second.locked.is_set()
        assert len(log.lines) == 1 and f"pid {os.getpid()}" in log.lines[0]

        second.close()
        second._thread.join()
        first.close()
        assert not second.locked.is_set()
        assert second._lock_fd is None
    finally:
        first.close()
        second.close()


def test_the_reader_reports_its_byte_rate_and_longest_gap_since_the_mark(tmp_path):
    path = str(tmp_path / SPEAKER_FIFO_NAME)
    wfd = _pipe_sink(path)
    chunks = queue.Queue()
    # mark() reads the clock once, then each read reads it
    reader = SpeakerReader(
        path, Log(), clock=iter([-1.0, 0.0, 0.1, 0.2, 0.75, 2.0]).__next__
    )
    reader.listener = chunks.put
    try:
        reader.start()
        reader.mark()
        for _ in range(4):
            os.write(wfd, b"\x01" * CHUNK)
            chunks.get()  # the reader read this write

        assert reader.debug() == {
            "lock": "held",
            "holder": os.getpid(),
            "other_readers": [],
            # the first read opens the window; three reads in 0.75 s after it
            "window_s": 0.75,
            "bytes": 3 * CHUNK,
            "rate": round(3 * CHUNK / 0.75),
            "longest_gap_ms": 550,
            "no_reads_s": None,
            "silent_s": 1.25,
        }
    finally:
        reader.close()
        os.close(wfd)


def test_the_reader_reports_how_long_no_read_came_since_the_mark(tmp_path):
    # ACC-PLAYER-139: with no read since the last play or resume, the report says how long.
    clock = Clock()
    reader = SpeakerReader(str(tmp_path / SPEAKER_FIFO_NAME), Log(), clock=clock)
    assert reader.debug()["no_reads_s"] is None  # no mark yet

    reader.mark()
    clock.advance(1.5)
    debug = reader.debug()
    assert debug["no_reads_s"] == 1.5
    assert debug["window_s"] is None


def test_the_reader_samples_each_seconds_bytes_and_longest_stretch_without_a_read(tmp_path):
    # ACC-PLAYER-135: the per-second lines of a debug play; no mark(), so they do not
    # depend on the status window.
    path = str(tmp_path / SPEAKER_FIFO_NAME)
    wfd = _pipe_sink(path)
    chunks = queue.Queue()
    reader = SpeakerReader(
        path, Log(), clock=iter([0.0, 0.25, 0.5, 1.0, 2.0, 2.75, 3.0]).__next__
    )
    reader.listener = chunks.put
    try:
        reader.start()
        assert reader.sample() == (0, 0.0, 0.0)
        for _ in range(2):
            os.write(wfd, b"\x01" * CHUNK)
            chunks.get()  # the reader counted this write
        # stretches of 0.25 s between reads, then the open 0.5 s after the last read
        assert reader.sample() == (2 * CHUNK, 0.5, 1.0)
        assert reader.sample() == (2 * CHUNK, 1.0, 2.0)  # no read in that second
        os.write(wfd, b"\x01" * CHUNK)
        chunks.get()
        # the stretch runs from the previous sample at 2.0, not from the read at 0.5
        assert reader.sample() == (3 * CHUNK, 0.75, 3.0)
    finally:
        reader.close()
        os.close(wfd)
