"""FIFO sink for raw PCM audio frames.

Writes binary PCM frames received from the browser to a FIFO (named pipe). A separate,
out-of-scope plumbing layer (PulseAudio ``module-pipe-source`` + SoX) reads that FIFO and
turns it into the system default audio source. This module only delivers correct PCM to
the pipe.

The PulseAudio reader (``module-pipe-source``) owns the FIFO and creates it; this server
only attaches as the writer. ``module-pipe-source`` refuses to attach to a pre-existing
FIFO, so the server must never create one - it waits for the reader's FIFO to appear and
opens the write end when it does.

Tolerates an absent reader (FIFO not yet created, or PulseAudio not yet attached) without
crashing or blocking the Jupyter server: frames that arrive while no reader is attached are
discarded, so a reader that attaches later gets live audio only. Frames wait in a bounded
queue whose oldest entries are dropped once the bound is reached. A dedicated writer thread
owns the FIFO file descriptor, so the server's IOLoop is never blocked on a pipe write.

Two writers would interleave their frames in the FIFO, so only one server process writes
it: the sink holds an exclusive lock on ``.capture.lock`` beside the FIFO, and a server that
finds the lock taken never opens the FIFO and tries the lock again every 0.5 s.
"""

import errno
import fcntl
import os
import queue
import stat
import threading

from .speaker import LOCK_RETRY_S

# Bound on the in-memory frame buffer. At 16 kHz mono s16le with ~20 ms frames (640 bytes),
# 256 frames is roughly five seconds of audio - enough to bridge a slow reader, small
# enough that a never-attached reader cannot grow memory without limit.
DEFAULT_MAX_QUEUED_FRAMES = 256

# Capture heartbeat beside the sink FIFO: an epoch-millisecond stamp refreshed while binary
# frames arrive, read by the CLI source guardian to load and unload voicein; it holds a
# timestamp, never audio (C5).
CAPTURE_MARKER_NAME = ".capturing"

# Lock file beside the sink FIFO; the server process holding it is the one writer.
CAPTURE_LOCK_NAME = ".capture.lock"


def _retry_wait(stop):
    """Wait one lock retry interval; True once stop is set. Tests replace it with a ticker."""
    return stop.wait(LOCK_RETRY_S)


def _poll_wait(stop):
    """Wait one interval before retrying an absent FIFO or reader; tests replace it with a
    ticker, so a test can prove the queued frames were dropped without waiting on time."""
    return stop.wait(0.2)


class FifoSink:
    """Owns a FIFO and writes PCM frames to it from a background thread."""

    def __init__(self, path, log, max_queued=DEFAULT_MAX_QUEUED_FRAMES):
        self._path = path
        self._log = log
        self._queue: queue.Queue = queue.Queue(maxsize=max_queued)
        self._stop = threading.Event()
        # Per-instance, so a test's ticker reaches this sink and no leftover server thread.
        self._poll_wait = _poll_wait
        self._thread = None
        self._enabled = False
        self._lock_fd = None
        # Set once this sink holds the capture lock.
        self.locked = threading.Event()
        # Pid in the lock file when another process holds the lock.
        self.holder = None

    @property
    def path(self):
        return self._path

    @property
    def enabled(self):
        return self._enabled

    def start(self):
        """Validate the sink path, take the capture lock when it is free, and launch the
        writer thread.

        The FIFO is created by the PulseAudio reader, not here. Returns True when the sink
        is live, False when the configured path already exists as something other than a
        FIFO (a regular file is never written to).
        """
        try:
            self._guard_path()
        except OSError as exc:
            self._log.error("audio-capture: cannot prepare sink %s: %s", self._path, exc)
            return False
        self._take_lock()
        self._enabled = True
        self._thread = threading.Thread(
            target=self._run, name="audio-fifo-writer", daemon=True
        )
        self._thread.start()
        return True

    def _guard_path(self):
        """Refuse to touch a non-FIFO path (C5). The FIFO itself is created by the
        PulseAudio reader (module-pipe-source); an absent path is fine - the writer
        thread waits for the reader to create it."""
        if os.path.exists(self._path):
            mode = os.stat(self._path).st_mode
            if not stat.S_ISFIFO(mode):
                raise OSError(
                    errno.EEXIST,
                    "path exists and is not a FIFO; refusing to write to it",
                    self._path,
                )

    def write(self, data):
        """Enqueue a PCM frame, dropping the oldest frame when the buffer is full (C3)."""
        if not self._enabled:
            return
        try:
            self._queue.put_nowait(data)
        except queue.Full:
            try:
                self._queue.get_nowait()  # drop oldest
                self._queue.put_nowait(data)
            except (queue.Empty, queue.Full):
                pass
            self._log.debug("audio-capture: sink buffer full, dropped a frame")

    def close(self):
        """Stop the writer thread, then release the FIFO and the capture lock."""
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2)
        self._enabled = False
        if self._lock_fd is not None:
            os.close(self._lock_fd)
            self._lock_fd = None

    def debug(self):
        """The capture lock of the player debug report."""
        held = self.locked.is_set()
        return {
            "lock": "held" if held else "waiting" if self.holder is None else "refused",
            "holder": os.getpid() if held else self.holder,
        }

    def _take_lock(self):
        """Take the capture lock without blocking."""
        try:
            fd = os.open(
                os.path.join(os.path.dirname(self._path), CAPTURE_LOCK_NAME),
                os.O_RDWR | os.O_CREAT,
                0o600,
            )
        except OSError:
            return  # the sink directory does not exist yet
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
                    "audio-capture: another server (pid %s) writes capture sink %s; this "
                    "server does not write it and tries the lock every 0.5 s",
                    holder,
                    self._path,
                )
            self.holder = holder
            return
        os.ftruncate(fd, 0)
        os.write(fd, str(os.getpid()).encode())
        self._lock_fd = fd
        self.locked.set()

    # -- writer thread ----------------------------------------------------------------

    def _run(self):
        # Without the lock the FIFO stays closed: another server writes it.
        while not self.locked.is_set():
            if _retry_wait(self._stop):
                return
            self._take_lock()
        while not self._stop.is_set():
            fd = self._open_fifo()
            if fd is None:
                return  # stopped while waiting for a reader
            try:
                self._drain(fd)
            except BrokenPipeError:
                pass  # reader gone (logged by _write_frame); reopen for the next reader
            except OSError as exc:
                self._log.warning("audio-capture: sink write failed, reopening: %s", exc)
                self._stop.wait(0.5)
            finally:
                try:
                    os.close(fd)
                except OSError:
                    pass

    def _open_fifo(self):
        """Open the FIFO write end, polling so a missing FIFO or reader never blocks forever."""
        refused = False
        while not self._stop.is_set():
            try:
                # O_NONBLOCK write-open raises ENXIO until a reader attaches, and the path
                # raises ENOENT until module-pipe-source creates the FIFO; poll on both so
                # the thread stays responsive to close().
                fd = os.open(self._path, os.O_WRONLY | os.O_NONBLOCK)
            except OSError as exc:
                if exc.errno in (errno.ENXIO, errno.ENOENT):
                    # No reader: frames queued now would reach the next reader as old audio.
                    while not self._queue.empty():
                        self._queue.get_nowait()
                    self._poll_wait(self._stop)
                    continue
                self._log.warning("audio-capture: cannot open sink %s: %s", self._path, exc)
                self._stop.wait(0.5)
                continue
            if stat.S_ISFIFO(os.fstat(fd).st_mode):
                return fd
            os.close(fd)  # C5: a regular file opens too, but audio never goes to disk
            if not refused:
                self._log.error(
                    "audio-capture: sink %s is not a FIFO; refusing to write to it", self._path
                )
                refused = True
            self._stop.wait(0.5)
        return None

    def _drain(self, fd):
        while not self._stop.is_set():
            try:
                data = self._queue.get(timeout=0.2)
            except queue.Empty:
                continue
            self._write_frame(fd, data)

    def _write_frame(self, fd, data):
        """Write one frame; reopen on a vanished reader, drop the tail when the pipe is full."""
        view = memoryview(data)
        while view and not self._stop.is_set():
            try:
                view = view[os.write(fd, view):]
            except BrokenPipeError:
                self._log.info("audio-capture: sink reader disconnected, awaiting a new one")
                raise  # unwind to _run so the FIFO is reopened
            except OSError as exc:
                if exc.errno in (errno.EAGAIN, errno.EWOULDBLOCK):
                    self._log.debug("audio-capture: sink full, dropping frame tail")
                    return
                raise
