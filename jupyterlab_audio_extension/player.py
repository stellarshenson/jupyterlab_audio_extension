"""The virtual player: an ordered queue of audio files played through PulseAudio.

One ``paplay`` process per playing file; PulseAudio mixes the concurrent clients. The
state lives in server memory only, and the ``/player`` route drives it.
"""

import collections
import os
import signal
import subprocess
import threading
import time
import wave

# Client name and buffer latency for every paplay process; the lab's paplay supports both.
CLIENT_NAME = "audio-player"
LATENCY_MS = 200
# A paplay that exits this soon after start is a refusal, not a playback: play() waits on
# the process this long so the caller gets its stderr instead of a failed record.
START_GRACE_S = 0.2
# Seconds between SIGTERM and SIGKILL for a stopped process.
KILL_AFTER_S = 2.0
ACTIVE = ("playing", "paused")


class _Record:
    """One file in the player."""

    def __init__(self, id, path, dump=False):
        self.id = id
        self.path = path
        self.dump = dump
        self.state = "queued"
        self.process = None
        self.start = None
        self.paused_total = 0.0
        self.pause_start = None
        self.returncode = None
        self.error = ""
        self.thread = None


class Player:
    """Plays audio files through PulseAudio, with a queue, pause and a stop gate."""

    def __init__(self, root_dir, log=None, spawn=None, clock=None):
        self._root = os.path.realpath(root_dir)
        self._log = log
        self._spawn = spawn or subprocess.Popen
        self._clock = clock or time.monotonic
        self._lock = threading.Lock()
        self._records = []
        self._next_id = 1
        self._stopped = False
        self._closed = False
        # (clock(), text) of the latest queue events, for the debug report.
        self._events = collections.deque(maxlen=32)
        # The WAV dumps (ACC-PLAYER-141), set by the routes: begin() runs before a paplay
        # starts and end() once it has exited.
        self.dumps = None
        # The start gate (ACC-PLAYER-142), set by the routes: a callable returning why no tab
        # can hear a play, or None; a Player without it has no gate.
        self.unheard = None

    # -- actions ----------------------------------------------------------------------

    def play(self, path, mode="queue", force=False):
        """Queue a file, or start it at once with mode 'now'; returns the state. A play no
        tab can hear is refused with ValueError unless force (ACC-PLAYER-142)."""
        return self.play_with_id(path, mode, force=force)[1]

    def check(self, path, mode="queue", force=False):
        """The resolved path of a play, or ValueError for a refusal: a bad mode, a missing
        path, a path outside the root, no such file, and no tab that can hear it unless
        force (ACC-PLAYER-142)."""
        if mode not in ("queue", "now"):
            raise ValueError(f"Unknown play mode {mode!r}: use 'queue' or 'now'")
        resolved = self._resolve(path)
        reason = None if force or self.unheard is None else self.unheard()
        if reason:
            raise ValueError(f"Cannot play {path}: {reason}")
        return resolved

    def play_with_id(self, path, mode="queue", dump=False, force=False):
        """play() that also names the new file: returns (id, state). dump saves the play
        as WAVs when it starts (ACC-PLAYER-141); a play no tab can hear is refused unless
        force (ACC-PLAYER-142)."""
        resolved = self.check(path, mode, force)
        with self._lock:
            if self._closed:
                raise ValueError("The player is closed")
            record = _Record(self._next_id, resolved, dump)
            self._next_id += 1
            self._records.append(record)
            self._event(f"play {record.id} {mode}")
            started = None
            if mode == "now":
                started = record
            elif not self._active():
                # The queue head may be an earlier record; a new file behind it waits.
                started = next(r for r in self._records if r.state == "queued")
            was_stopped = self._stopped
            if started is not None:
                try:
                    self._start(started)
                except OSError as exc:
                    self._records.remove(record)
                    raise ValueError(f"Cannot play {started.path}: {exc}")
                # A play clears the gate only once its start succeeds.
                self._stopped = False
        if started is not None:
            rejection = self._await_start(started, was_stopped)
            if rejection:
                with self._lock:
                    if record is not started and record.state == "queued":
                        self._records.remove(record)
                raise ValueError(rejection)
        return record.id, self.status()

    def pause(self):
        with self._lock:
            self._event("pause")
            now = self._clock()
            for record in self._records:
                if record.state == "playing":
                    record.state = "paused"
                    record.pause_start = now
                    record.process.send_signal(signal.SIGSTOP)
            return self._state()

    def resume(self):
        with self._lock:
            self._event("resume")
            now = self._clock()
            for record in self._records:
                if record.state == "paused":
                    record.paused_total += now - record.pause_start
                    record.pause_start = None
                    record.state = "playing"
                    record.process.send_signal(signal.SIGCONT)
            self._stopped = False
            self._advance()
            return self._state()

    def stop(self):
        with self._lock:
            self._event("stop")
            self._stopped = True
            for record in self._records:
                if record.state in ACTIVE:
                    self._end(record)
            return self._state()

    def clear(self):
        with self._lock:
            self._event("clear")
            self._records = [r for r in self._records if r.state != "queued"]
            return self._state()

    def status(self):
        with self._lock:
            return self._state()

    def debug(self):
        """The player hop of the debug report: each file's format, the feed, the events."""
        with self._lock:
            now = self._clock()
            files = [
                (record.id, record.path)
                for record in self._records
                if record.state in ACTIVE or record.state == "queued"
            ]
            events = [{"ago_s": round(now - at, 2), "event": text} for at, text in self._events]
        return {
            "files": [
                {"id": id, "path": path, "format": _file_format(path)} for id, path in files
            ],
            "feed": " ".join(_paplay_argv("FILE"))
            + " → PulseAudio default sink → speaker FIFO (s16le 48000 Hz 2 ch)",
            "events": events,
        }

    def close(self):
        """Stop every process; the extension's load and unload hook calls this."""
        with self._lock:
            self._closed = True
            threads = []
            for record in self._records:
                if record.state in ACTIVE:
                    self._end(record)
                if record.thread is not None:
                    threads.append(record.thread)
        for thread in threads:
            thread.join(timeout=KILL_AFTER_S)

    # -- state ------------------------------------------------------------------------

    def _state(self):
        playing = []
        queue = []
        paused = any(
            record.state == "paused" for record in self._records
        ) and not any(record.state == "playing" for record in self._records)
        for record in self._records:
            if record.state in ACTIVE:
                playing.append(
                    {
                        "id": record.id,
                        "path": record.path,
                        "position_s": self._position(record),
                    }
                )
            elif record.state == "queued":
                queue.append({"id": record.id, "path": record.path})
        return {
            "paused": paused,
            "stopped": self._stopped,
            "playing": playing,
            "queue": queue,
        }

    def _position(self, record):
        end = record.pause_start if record.state == "paused" else self._clock()
        return end - record.start - record.paused_total

    def _active(self):
        return any(record.state in ACTIVE for record in self._records)

    def _event(self, text):
        """Record a queue event; the caller holds the lock."""
        self._events.append((self._clock(), text))

    # -- engine -----------------------------------------------------------------------

    def _resolve(self, path):
        """The absolute path, refused unless it is an existing file under the root."""
        if not isinstance(path, str) or not path.strip():
            raise ValueError("A path is required to play a file")
        resolved = os.path.realpath(os.path.join(self._root, path))
        if os.path.commonpath((self._root, resolved)) != self._root:
            raise ValueError(f"Path {path} is outside the Jupyter root")
        if not os.path.isfile(resolved):
            raise ValueError(f"Cannot play {path}: no such file")
        return resolved

    def _start(self, record):
        """Spawn paplay for a record; the caller starts the monitor under the lock."""
        if self.dumps is not None:
            self.dumps.begin(record.id, record.path, record.dump)
        try:
            record.process = self._spawn(_paplay_argv(record.path), stderr=subprocess.PIPE)
        except OSError:
            self._dump_end(record)
            raise
        self._event(f"start {record.id} pid {record.process.pid}")
        record.state = "playing"
        record.start = self._clock()
        record.paused_total = 0.0

    def _watch(self, record):
        record.thread = threading.Thread(
            target=self._monitor,
            args=(record,),
            name="audio-player-monitor",
            daemon=True,
        )
        record.thread.start()

    def _await_start(self, record, was_stopped):
        """Wait briefly on a fresh process; returns a refusal message or None."""
        try:
            returncode = record.process.wait(timeout=START_GRACE_S)
        except subprocess.TimeoutExpired:
            with self._lock:
                self._watch(record)
            return None
        if returncode == 0:
            # A file shorter than the grace played in full; the monitor records the end.
            with self._lock:
                self._watch(record)
            return None
        self._dump_end(record)
        with self._lock:
            error = _last_stderr_line(record.process) or f"paplay exited with {returncode}"
            # A refused start leaves the gate as the caller found it.
            if not self._stopped:
                self._stopped = was_stopped
            self._records.remove(record)
            self._event(f"refused {record.id}")
        return f"Cannot play {record.path}: {error}"

    def _monitor(self, record):
        returncode = record.process.wait()
        self._dump_end(record)
        with self._lock:
            self._event(f"end {record.id} exit {returncode}")
            if record.state not in ACTIVE:
                _close_stderr(record.process)
                return
            record.returncode = returncode
            if returncode == 0:
                record.state = "ended"
            else:
                record.state = "failed"
                record.error = _last_stderr_line(record.process)
                if self._log is not None:
                    self._log.warning(
                        "audio-capture player: %s failed (%s): %s",
                        record.path,
                        returncode,
                        record.error,
                    )
            _close_stderr(record.process)
            self._advance()

    def _dump_end(self, record):
        """End the dump of a record whose paplay exited or never started."""
        if self.dumps is not None:
            self.dumps.end(record.id)

    def _end(self, record):
        """End a playing or paused record: SIGCONT a paused process, then SIGTERM."""
        process = record.process
        if record.state == "paused":
            process.send_signal(signal.SIGCONT)
        record.state = "ended"
        process.send_signal(signal.SIGTERM)
        timer = threading.Timer(KILL_AFTER_S, _kill, args=(process,))
        timer.daemon = True
        timer.start()

    def _advance(self):
        """Start the first queued record when nothing plays and the gate is clear."""
        if self._stopped or self._closed or self._active():
            return
        for record in self._records:
            if record.state == "queued":
                self._start(record)
                self._watch(record)
                return


def _paplay_argv(path):
    """The playback client's command line for one file."""
    return ["paplay", f"--client-name={CLIENT_NAME}", f"--latency-msec={LATENCY_MS}", path]


def _file_format(path):
    """The format of an audio file, for the debug report."""
    try:
        with wave.open(path, "rb") as handle:
            rate = handle.getframerate()
            return (
                f"wav {rate} Hz {handle.getnchannels()} ch {handle.getsampwidth() * 8} bit "
                f"{handle.getnframes() / rate:.3f} s"
            )
    except OSError as exc:
        return f"unreadable: {exc.strerror}"
    except (wave.Error, EOFError) as exc:
        error = exc
    try:
        with open(path, "rb") as handle:
            head = handle.read(4)
    except OSError as exc:
        return f"unreadable: {exc.strerror}"
    if head.startswith(b"RIFF"):
        return f"wav ({error})"
    if head.startswith(b"ID3") or (len(head) > 1 and head[0] == 0xFF and head[1] >= 0xE0):
        return "mp3"
    if head == b"fLaC":
        return "flac"
    if head == b"OggS":
        return "ogg"
    return f"unknown (first bytes {head.hex()})"


def _kill(process):
    if process.poll() is None:
        process.send_signal(signal.SIGKILL)


def _close_stderr(process):
    stream = getattr(process, "stderr", None)
    if stream is not None:
        try:
            stream.close()
        except OSError:
            pass


def _last_stderr_line(process):
    """The last non-empty line paplay wrote to stderr."""
    stream = getattr(process, "stderr", None)
    if stream is None:
        return ""
    try:
        data = stream.read()
    except (OSError, ValueError):
        return ""
    text = data.decode("utf-8", "replace") if isinstance(data, bytes) else str(data)
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    return lines[-1] if lines else ""
