"""FIFO reader for the speaker path.

PulseAudio ``module-pipe-sink`` creates the speaker FIFO and holds it open read-write; this
server only opens the read end. A daemon thread reads the FIFO continuously whether or not a
tab listens, so the pipe never holds old audio: with no listener the data is discarded, and
a tab that connects later hears live audio only.

The thread hands each chunk to the listener callback, which the ``/speaker`` websocket
handler sets. Every chunk is a whole number of s16le stereo sample frames. While a dump
records (ACC-PLAYER-141), it also hands every read, as read, to the tap the routes set.

A FIFO gives each write to one reader, so only one server process reads it: the reader
holds an exclusive lock on ``.speaker.lock`` beside the FIFO, and a server that finds the
lock taken never opens the FIFO and tries the lock again every 0.5 s.
"""

import fcntl
import os
import select
import stat
import threading
import time

# File name of the speaker FIFO, in the directory of c.AudioCapture.sink_path.
SPEAKER_FIFO_NAME = "speaker.fifo"

# Written by the stop command beside the speaker FIFO; the player reports it as a
# deliberate shutdown even when a killed daemon left its FIFO behind.
STOP_MARKER_NAME = ".stopped"

# Lock file beside the speaker FIFO; the server process holding it is the one reader.
SPEAKER_LOCK_NAME = ".speaker.lock"

# Seconds between lock attempts of a reader that does not hold the lock.
LOCK_RETRY_S = 0.5

# Bytes in one s16le stereo sample frame.
FRAME_BYTES = 4

# Byte rate of the speaker FIFO: 48 kHz s16le stereo.
BYTES_PER_SECOND = 48000 * FRAME_BYTES


class SpeakerReader:
    """Reads PCM from the speaker FIFO on a background thread."""

    def __init__(self, path, log, clock=None):
        self._path = path
        self._log = log
        self._clock = clock or time.monotonic
        self._stop = threading.Event()
        self._thread = None
        self._lock_fd = None
        # Set once this reader holds the speaker lock.
        self.locked = threading.Event()
        # Pid in the lock file when another process holds the lock.
        self.holder = None
        # Reads since mark(): (first, last, bytes, longest gap); () once marked, None before.
        self._window = None
        # Clock of the latest mark(); None before the first.
        self._marked = None
        # Guards the window and the per-second fields: the reader thread updates them while
        # the IOLoop marks and samples.
        self._stats = threading.Lock()
        # Bytes read since start(), the clock of the latest read and of the latest sample()
        # (None before the first), and the longest stretch without a read since that sample.
        self._total = 0
        self._last = float("-inf")
        self._since = None
        self._stretch = 0.0
        # Called on the reader thread with each chunk; None while no tab listens.
        self.listener = None
        # Called on the reader thread with every read, as read, while a dump records
        # (ACC-PLAYER-141); None otherwise.
        self.tap = None

    @property
    def path(self):
        """The FIFO path this reader opens."""
        return self._path

    def start(self):
        """Take the speaker lock when it is free, then launch the reader thread."""
        self._take_lock()
        self._thread = threading.Thread(
            target=self._run, name="audio-speaker-reader", daemon=True
        )
        self._thread.start()

    def close(self):
        """Stop the reader thread, then release the FIFO and the speaker lock."""
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2)
        if self._lock_fd is not None:
            os.close(self._lock_fd)
            self._lock_fd = None

    def mark(self):
        """Start a new debug window of the read rate and the longest read gap."""
        now = self._clock()
        with self._stats:
            self._marked = now
            self._window = ()

    def sample(self):
        """(bytes read since start, longest stretch without a read since the previous
        sample, clock) for the per-second lines of a debug play."""
        now = self._clock()
        with self._stats:
            stretch = (
                0.0
                if self._since is None
                else max(self._stretch, now - max(self._since, self._last))
            )
            self._since, self._stretch = now, 0.0
            return self._total, stretch, now

    def debug(self):
        """The reader hop of the player debug report; no_reads_s is the time since the
        latest mark while no read came after it, and silent_s the time since the latest
        read after a mark, each None when it does not apply."""
        held = self.locked.is_set()
        now = self._clock()
        rate = gap = window_s = total = no_reads = silent = None
        window = self._window
        if window == ():
            no_reads = round(now - self._marked, 2)
        elif window:
            first, last, total, longest = window
            window_s = round(last - first, 2)
            rate = round(total / (last - first)) if last > first else None
            gap = round(longest * 1000)
        if self._marked is not None:
            silent = round(now - max(self._marked, self._last), 2)
        return {
            "lock": "held" if held else "waiting" if self.holder is None else "refused",
            "holder": os.getpid() if held else self.holder,
            "other_readers": other_readers(self._path),
            "window_s": window_s,
            "bytes": total,
            "rate": rate,
            "longest_gap_ms": gap,
            "no_reads_s": no_reads,
            "silent_s": silent,
        }

    def _take_lock(self):
        """Take the speaker lock without blocking; returns whether this reader holds it."""
        try:
            fd = os.open(
                os.path.join(os.path.dirname(self._path), SPEAKER_LOCK_NAME),
                os.O_RDWR | os.O_CREAT,
                0o600,
            )
        except OSError:
            return False  # the sink directory does not exist yet
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            try:
                holder = int(os.pread(fd, 16, 0))
            except ValueError:
                holder = 0  # the holder has not written its pid yet
            os.close(fd)
            if self.holder is None:
                self._log.warning(
                    "audio-capture: another server (pid %s) reads speaker %s; this server "
                    "does not read it and tries the lock every 0.5 s",
                    holder,
                    self._path,
                )
            self.holder = holder
            return False
        os.ftruncate(fd, 0)
        os.write(fd, str(os.getpid()).encode())
        self._lock_fd = fd
        self.locked.set()
        return True

    # -- reader thread ----------------------------------------------------------------

    def _run(self):
        # Without the lock the FIFO stays closed: another server reads it.
        while not self.locked.is_set():
            if self._stop.wait(LOCK_RETRY_S):
                return
            self._take_lock()
        refused = False
        while not self._stop.is_set():
            try:
                fd = os.open(self._path, os.O_RDONLY | os.O_NONBLOCK)
            except FileNotFoundError:
                self._stop.wait(0.2)  # module-pipe-sink has not created the FIFO yet
                continue
            except OSError as exc:
                self._log.warning("audio-capture: cannot open speaker %s: %s", self._path, exc)
                self._stop.wait(0.5)
                continue
            try:
                if stat.S_ISFIFO(os.fstat(fd).st_mode):
                    self._read(fd)
                elif not refused:
                    self._log.error(
                        "audio-capture: speaker %s is not a FIFO; refusing to read it", self._path
                    )
                    refused = True
            except OSError as exc:
                self._log.warning("audio-capture: speaker read failed, reopening: %s", exc)
            finally:
                os.close(fd)
            self._stop.wait(0.2)

    def _read(self, fd):
        """Read until EOF (no writer left) or close(), handing on whole sample frames."""
        poller = select.poll()
        poller.register(fd, select.POLLIN)
        rest = b""
        while not self._stop.is_set():
            try:
                data = os.read(fd, 65536)
            except BlockingIOError:
                poller.poll(200)
                continue
            if not data:
                return
            now = self._clock()
            with self._stats:
                window = self._window
                if window:
                    first, last, total, gap = window
                    self._window = (first, now, total + len(data), max(gap, now - last))
                elif window is not None:
                    self._window = (now, now, 0, 0.0)  # these bytes were written before
                if self._since is not None:
                    self._stretch = max(self._stretch, now - max(self._since, self._last))
                self._last = now
                self._total += len(data)
            tap = self.tap
            if tap is not None:
                tap(data)
            data = rest + data
            end = len(data) - len(data) % FRAME_BYTES
            rest = data[end:]
            listener = self.listener
            if listener is not None and end:
                listener(data[:end])


def other_readers(path):
    """Other processes holding path open read-only, from /proc; a read-write descriptor,
    such as the pipe sink's, is not a reader."""
    target = os.path.realpath(path)
    found = []
    for entry in os.listdir("/proc"):
        if not entry.isdigit() or int(entry) == os.getpid():
            continue
        try:
            for fd in os.listdir(f"/proc/{entry}/fd"):
                if os.readlink(f"/proc/{entry}/fd/{fd}") != target:
                    continue
                with open(f"/proc/{entry}/fdinfo/{fd}", encoding="ascii") as handle:
                    flags = next(
                        int(line.split()[1], 8) for line in handle if line.startswith("flags:")
                    )
                if flags & os.O_ACCMODE == os.O_RDONLY:
                    with open(f"/proc/{entry}/cmdline", "rb") as handle:
                        cmd = handle.read().replace(b"\0", b" ").decode("utf-8", "replace")
                    found.append({"pid": int(entry), "cmd": cmd.strip()[:80]})
                    break
        except OSError:
            continue  # the process ended or is not ours to inspect
    return found
