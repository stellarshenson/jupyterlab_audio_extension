"""Server routes for the audio-capture extension.

Registers three authenticated endpoints under the Jupyter base URL: ``/stream`` receives
binary PCM frames from the browser and forwards them, in order, to the FIFO sink;
``/speaker`` sends the speaker FIFO's PCM to every listening tab; ``/player`` drives the
virtual player. No new externally exposed port is opened - the endpoints inherit Jupyter
token auth. A dumped play (ACC-PLAYER-141) is saved as WAVs: the PCM the reader read from
speaker.fifo and the audio each listening tab played, which the tab sends back on /speaker.
"""

import asyncio
import collections
import functools
import json
import os
import stat
import threading
import time
import wave

import tornado.web
from jupyter_server.auth.decorator import ws_authenticated
from jupyter_server.base.handlers import APIHandler, JupyterHandler
from jupyter_server.base.websocket import WebSocketMixin
from jupyter_server.utils import url_path_join
from tornado.ioloop import IOLoop
from tornado.iostream import StreamClosedError
from tornado.routing import PathMatches, RuleRouter
from tornado.websocket import WebSocketClosedError, WebSocketHandler

from .sink import CAPTURE_MARKER_NAME
from .speaker import BYTES_PER_SECOND, STOP_MARKER_NAME

# Close code sent to a producer that a newer connection replaced (D3). The frontend stops
# capture on it instead of reconnecting, so two tabs never take the stream back and forth.
SUPERSEDED_CLOSE_CODE = 4001

# Marker writes are throttled: the source guardian treats a stamp older than 500 ms as
# capture off.
CAPTURE_MARK_MS = 100

# Close code (Going Away) sent to every connection when the extension unloads or loads
# again; the frontend reconnects on it, so tabs move to the new handlers.
RECONNECT_CLOSE_CODE = 1001

# Key of the set in web_app.settings that holds every open /stream and /speaker connection.
CONNECTIONS_KEY = "audio_capture_connections"

# Exact unsent bound: 0.5 s of 48 kHz stereo s16le (96,000 bytes). A chunk that would take
# the backlog past it is dropped, so the pending bytes never exceed this.
MAX_PENDING_SPEAKER_BYTES = 96000

# Debug verdict thresholds (ACC-PLAYER-135): a reader below 0.99 of the FIFO byte rate loses
# audio; a read gap above 341 ms (the 64 KiB pipe at 192,000 B/s) overflows the pipe sink.
READER_RATE_FLOOR = 0.99
PIPE_STALL_MS = 341
TAB_SAMPLE_RATE = 48000
# A shorter reader window holds too few reads to judge the rate.
READER_MIN_WINDOW_S = 1.0


# A dump records this long after paplay exits: the last byte read reaches the worklet output
# at most 0.5 s (the server backlog bound) plus 0.5 s (the ring cap) later, and the rest
# covers the socket and the port hops.
DUMP_TAIL_S = 1.5


async def _tick():
    """The interval of the per-second debug samples; tests replace it with a ticker."""
    await asyncio.sleep(1)


async def _tail():
    """The recording after a dumped play's paplay exits; tests replace it."""
    await asyncio.sleep(DUMP_TAIL_S)


def _wav(path, rate):
    """A WAV writer for s16le stereo PCM at rate."""
    wav = wave.open(path, "wb")
    wav.setnchannels(2)
    wav.setsampwidth(2)
    wav.setframerate(rate)
    return wav


def _append(wav, data, entry):
    """Append PCM to a dump WAV; a disk error goes into the dump's entry, never further."""
    try:
        wav.writeframesraw(data)
    except OSError as exc:
        entry["error"] = f"cannot write the dump: {exc.strerror}"


def _close(wav, entry):
    try:
        wav.close()
    except OSError as exc:
        entry["error"] = f"cannot write the dump: {exc.strerror}"


class AudioCaptureWebSocketHandler(WebSocketMixin, WebSocketHandler, JupyterHandler):
    """Receives binary PCM frames and writes them to the FIFO sink.

    Auth is enforced by ``@ws_authenticated`` on ``get`` (C1). Only one producer streams
    at a time: a new connection takes over and closes the previous one (last-writer-wins,
    D3). A server without the capture lock refuses the upgrade with 409, so its tab never
    shows capture on while another server writes the FIFO.
    """

    # Class-level reference to the currently streaming handler (single producer).
    _active: "AudioCaptureWebSocketHandler | None" = None

    def initialize(self, sink=None):
        self._sink = sink
        self._last_mark = 0.0

    def _marker_path(self):
        return os.path.join(os.path.dirname(self._sink.path), CAPTURE_MARKER_NAME)

    def _mark_capture(self):
        """Publish a fresh capture heartbeat, at most once per CAPTURE_MARK_MS."""
        if self._sink is None:
            return
        now = time.monotonic() * 1000
        if now - self._last_mark < CAPTURE_MARK_MS:
            return
        self._last_mark = now
        marker = self._marker_path()
        try:
            with open(marker + ".tmp", "w", encoding="ascii") as handle:
                handle.write(str(int(time.time() * 1000)))
            os.replace(marker + ".tmp", marker)
        except OSError:
            pass

    def _clear_capture(self):
        if self._sink is None:
            return
        try:
            os.unlink(self._marker_path())
        except OSError:
            pass

    def set_default_headers(self):
        """Undo JupyterHandler's default headers, which are meaningless for websockets."""

    @ws_authenticated
    async def get(self, *args, **kwargs):
        if not self._sink.locked.is_set():
            raise tornado.web.HTTPError(409)
        return await super().get(*args, **kwargs)

    def open(self, *args, **kwargs):
        # Last-writer takeover (D3): close any existing producer before taking over.
        existing = AudioCaptureWebSocketHandler._active
        if existing is not None and existing is not self:
            try:
                existing.close(SUPERSEDED_CLOSE_CODE, "superseded by a new producer")
            except Exception:  # noqa: BLE001 - never let a stale socket block the new one
                pass
        AudioCaptureWebSocketHandler._active = self
        # A just-enabled microphone is recordable before the first binary frame arrives.
        self._mark_capture()
        self.settings[CONNECTIONS_KEY].add(self)
        # super().open() starts the keep-alive ping-pong loop (WebSocketMixin).
        super().open()
        self.log.info("audio-capture: producer connected")

    def on_message(self, message):
        # Only binary PCM frames are expected (B4); ignore any text message.
        if isinstance(message, (bytes, bytearray, memoryview)) and self._sink is not None:
            self._sink.write(bytes(message))
            self._mark_capture()

    def on_close(self):
        if AudioCaptureWebSocketHandler._active is self:
            AudioCaptureWebSocketHandler._active = None
            self._clear_capture()
        self.settings[CONNECTIONS_KEY].discard(self)
        self.log.info("audio-capture: producer disconnected")


class SpeakerWebSocketHandler(WebSocketMixin, WebSocketHandler, JupyterHandler):
    """Sends the speaker FIFO's PCM to every listening tab as binary messages.

    Every connection listens; none closes another, and none closes a /stream producer.
    """

    # Connected listeners; changed only on the IOLoop.
    _listeners: "set[SpeakerWebSocketHandler]" = set()

    # Debug counters since the last play or resume (ACC-PLAYER-135): bytes dropped, the
    # backlog peak, and the tab's latest ring report with its value at that play or resume.
    _dropped = 0
    _peak = 0
    _tab = None
    _tab_base = None
    # The same counters since the previous per-second sample of a debug play.
    _tick_dropped = 0
    _tick_peak = 0
    _tick_tab = None

    def initialize(self, reader):
        self._reader = reader
        self._pending = 0  # bytes in unfinished write_message futures
        self._wavs = {}  # play id -> (tab WAV, dump entry) while a dump records this tab

    def set_default_headers(self):
        """Undo JupyterHandler's default headers, which are meaningless for websockets."""

    @ws_authenticated
    async def get(self, *args, **kwargs):
        return await super().get(*args, **kwargs)

    def open(self, *args, **kwargs):
        SpeakerWebSocketHandler._listeners.add(self)
        self.settings[CONNECTIONS_KEY].add(self)
        loop = IOLoop.current()
        # Runs on the reader thread; write_message must run on the IOLoop.
        self._reader.listener = lambda data: loop.add_callback(self._broadcast, data)
        super().open()
        self.log.info("audio-capture: speaker listener connected")

    @classmethod
    def _broadcast(cls, data):
        for listener in cls._listeners:
            listener._send(data)

    def _send(self, data):
        if self._pending + len(data) > MAX_PENDING_SPEAKER_BYTES:
            self._dropped += len(data)
            self._tick_dropped += len(data)
            return
        try:
            future = self.write_message(data, binary=True)
        except WebSocketClosedError:
            return
        self._pending += len(data)
        self._peak = max(self._peak, self._pending)
        self._tick_peak = max(self._tick_peak, self._pending)
        future.add_done_callback(functools.partial(self._sent, len(data)))

    def _sent(self, size, future):
        self._pending -= size
        if not future.cancelled():
            future.exception()  # retrieve a closed-stream error so asyncio does not log it

    def on_message(self, message):
        """Keep the tab's ring counters, sent as JSON text; append the output a recording
        tab sends as binary to its open dump WAVs (ACC-PLAYER-141); ignore anything else."""
        if not isinstance(message, str):
            for wav, entry in self._wavs.values():
                _append(wav, message, entry)
            return
        try:
            report = json.loads(message)
        except ValueError:
            return
        if isinstance(report, dict) and all(
            type(report.get(key)) is int for key in ("underruns", "skips", "refills")
        ):
            self._tab = report

    def _record(self, play_id, wav, entry):
        """Record this tab into a dump's WAV; the tab starts recording at its first dump."""
        if not self._wavs:
            self._control(True)
        self._wavs[play_id] = (wav, entry)

    def _unrecord(self, play_id):
        """Close this tab's WAV of a dump; the tab stops recording after its last one."""
        wav, entry = self._wavs.pop(play_id)
        _close(wav, entry)
        if not self._wavs:
            self._control(False)

    def _control(self, record):
        """Tell the tab to start or stop recording its output, as JSON text."""
        try:
            future = self.write_message(json.dumps({"record": record}))
        except WebSocketClosedError:
            return
        future.add_done_callback(lambda done: done.cancelled() or done.exception())

    def _mark(self):
        """Restart this listener's debug counters at a play or resume."""
        self._dropped = self._peak = 0
        self._tab_base = self._tab

    def _debug(self):
        """This listener's server and tab hops of the debug report."""
        tab = None
        if self._tab is not None and self._tab_base is not None:
            base = self._tab_base
            delta = {
                key: self._tab[key] - base.get(key, 0) for key in ("underruns", "skips", "refills")
            }
            # A ring idle at the play fills its prebuffer once for that play.
            fills = 0 if base.get("playing") else 1
            tab = {
                **delta,
                "interruptions": max(0, delta["refills"] - fills),
                "sampleRate": self._tab.get("sampleRate"),
            }
        return {"dropped_bytes": self._dropped, "backlog_peak": self._peak, "tab": tab}

    def _sample(self):
        """This listener's counters since the previous per-second sample; restarts them."""
        tab = None
        if self._tab is not None and self._tick_tab is not None:
            tab = {
                key: self._tab[key] - self._tick_tab.get(key, 0)
                for key in ("underruns", "skips", "refills")
            }
        sample = {"dropped_bytes": self._tick_dropped, "backlog_peak": self._tick_peak, "tab": tab}
        # The unsent backlog carries into the next second.
        self._tick_dropped, self._tick_peak, self._tick_tab = 0, self._pending, self._tab
        return sample

    def on_close(self):
        SpeakerWebSocketHandler._listeners.discard(self)
        self.settings[CONNECTIONS_KEY].discard(self)
        if not SpeakerWebSocketHandler._listeners:
            self._reader.listener = None
        # A tab that leaves during a dump keeps the WAV of what it played.
        for wav, entry in self._wavs.values():
            _close(wav, entry)
        self._wavs.clear()
        self.log.info("audio-capture: speaker listener disconnected")


class _Dumps:
    """The WAV dumps of plays (ACC-PLAYER-141). A play is dumped when it asked for it or
    while the capture is armed: the PCM the reader read from speaker.fifo from before
    paplay starts until DUMP_TAIL_S after it exits, and the output of each tab listening
    at the start. A tab that connects during a dump is not recorded for it."""

    def __init__(self, reader, loop):
        self._reader = reader
        self._loop = loop
        self.directory = os.path.expanduser("~/.cache/jupyterlab_audio/dumps")
        self.armed = False
        self._lock = threading.Lock()  # guards _server, which the reader thread writes
        self._server = {}  # play id -> (server WAV, entry)
        self._entries = {}  # play id -> report entry of an unfinished dump
        self._waiters = {}  # play id -> futures that wait() handed out
        self.written = collections.deque(maxlen=8)

    def begin(self, play_id, path, forced):
        """Open the server WAV of a play before its paplay starts; runs on the caller's
        thread. A play is dumped when forced or while armed."""
        if not (forced or self.armed):
            return
        base = os.path.join(self.directory, f"{time.strftime('%Y%m%d-%H%M%S')}-play{play_id}")
        entry = {"id": play_id, "path": path, "server": None, "tabs": [], "error": None}
        # Stored before _record_tabs is scheduled: the loop thread may run it at once.
        self._entries[play_id] = entry
        try:
            os.makedirs(self.directory, exist_ok=True)
            wav = _wav(base + "-server.wav", 48000)  # speaker.fifo: s16le 48 kHz stereo
        except OSError as exc:
            entry["error"] = f"cannot write {exc.filename}: {exc.strerror}"
        else:
            entry["server"] = base + "-server.wav"
            with self._lock:
                self._server[play_id] = (wav, entry)
                self._reader.tap = self._tap
            # Before any broadcast of the play: the loop runs callbacks in order.
            self._loop.add_callback(self._record_tabs, play_id, base)

    def _tap(self, data):
        """Append a read to every open server WAV; runs on the reader thread."""
        with self._lock:
            for wav, entry in self._server.values():
                _append(wav, data, entry)

    def end(self, play_id):
        """Finish a play's dump once its paplay exited; does nothing without a dump."""
        if play_id in self._entries:
            self._loop.add_callback(self._finish, play_id)

    def _record_tabs(self, play_id, base):
        """Record every tab listening now into its own WAV; runs on the IOLoop."""
        entry = self._entries[play_id]
        for index, listener in enumerate(SpeakerWebSocketHandler._listeners):
            path = f"{base}-tab{index}.wav"
            try:
                wav = _wav(path, (listener._tab or {}).get("sampleRate") or TAB_SAMPLE_RATE)
            except OSError as exc:
                entry["error"] = f"cannot write {exc.filename}: {exc.strerror}"
                continue
            entry["tabs"].append(path)
            listener._record(play_id, wav, entry)

    async def _finish(self, play_id):
        """After the tail, close the play's WAVs, keep its entry and wake its waiters."""
        await _tail()
        with self._lock:
            server = self._server.pop(play_id, None)
            if not self._server:
                self._reader.tap = None
        if server is not None:
            _close(*server)
        for listener in list(SpeakerWebSocketHandler._listeners):
            if play_id in listener._wavs:
                listener._unrecord(play_id)
        entry = self._entries.pop(play_id)
        self.written.append(entry)
        for future in self._waiters.pop(play_id, []):
            if not future.done():
                future.set_result(entry)

    async def wait(self, play_id):
        """The entry of a play's dump once its WAVs are written; None without a dump."""
        if play_id in self._entries:
            future = asyncio.get_running_loop().create_future()
            self._waiters.setdefault(play_id, []).append(future)
            return await future
        return next((entry for entry in self.written if entry["id"] == play_id), None)


class _Seconds:
    """One sample per second for every debug play that follows its file (ACC-PLAYER-135):
    the reader's bytes, rate and longest gap, each listener's counters, and the player
    state's playing and queued ids. Ticks only while a debug play follows."""

    def __init__(self, reader, player):
        self._reader = reader
        self._player = player
        self._followers = []
        self._task = None

    def follow(self):
        """A queue that receives (sample, playing ids, queued ids) once per second."""
        samples = asyncio.Queue()
        self._followers.append(samples)
        if self._task is None:
            self._task = asyncio.ensure_future(self._run())
        return samples

    def unfollow(self, samples):
        self._followers.remove(samples)
        if not self._followers:
            self._task.cancel()
            self._task = None

    async def _run(self):
        read, _gap, then = self._reader.sample()
        for listener in SpeakerWebSocketHandler._listeners:
            listener._sample()
        while True:
            await _tick()
            total, gap, now = self._reader.sample()
            state = self._player.status()
            sample = {
                "bytes": total - read,
                "rate": round((total - read) / (now - then)) if now > then else None,
                "longest_gap_ms": round(gap * 1000),
                "listeners": [l._sample() for l in SpeakerWebSocketHandler._listeners],
            }
            read, then = total, now
            playing = [record["id"] for record in state["playing"]]
            queued = [record["id"] for record in state["queue"]]
            for follower in self._followers:
                follower.put_nowait((sample, playing, queued))


class PlayerHandler(APIHandler):
    """Drives the virtual player: one authenticated POST with a JSON body.

    The body is ``{action, mode?, path?, debug?, dump_audio?, force?}`` and the answer is the
    JSON player state; ``debug: true`` adds the debug report. ``dump_audio`` dumps a play, and
    on status arms (true) or disarms (false) the dump of every play (ACC-PLAYER-141).
    ``force: true`` plays even when no tab can hear it (ACC-PLAYER-142). A debug play
    answers when its file ends, with
    the report since the last play or resume and its per-second samples; a client that
    accepts application/x-ndjson gets the state, one line per second and the report as
    JSON lines. A refused request answers 400 with a message naming the problem.
    """

    def initialize(self, player=None, speaker=None, capture=None, seconds=None):
        self._player = player
        self._speaker = speaker
        self._capture = capture
        self._seconds = seconds

    @tornado.web.authenticated
    async def post(self, *args, **kwargs):
        body = self.get_json_body() or {}
        if not isinstance(body, dict):
            raise tornado.web.HTTPError(400, "The player request must be a JSON object")
        action = body.get("action")
        follow = action == "play" and body.get("debug") is True
        dump = action == "play" and body.get("dump_audio") is True
        try:
            if action == "play":
                # A play check() refuses leaves the debug window alone (DEF-PLAYER-45).
                # shortcut: a play refused after the mark (an undecodable file, a spawn error) still
                # restarts it; restore the marks there if the owner rules that it must not count.
                self._player.check(
                    body.get("path"), body.get("mode", "queue"), body.get("force") is True
                )
            if action in ("play", "resume"):
                _mark(self._speaker)
            if action == "play":
                # play() waits START_GRACE_S on paplay; off the loop, the sockets keep moving.
                file_id, state = await IOLoop.current().run_in_executor(
                    None,
                    self._player.play_with_id,
                    body.get("path"),
                    body.get("mode", "queue"),
                    dump,
                    body.get("force") is True,
                )
            elif action in ("pause", "resume", "stop", "clear", "status"):
                if action == "status" and isinstance(body.get("dump_audio"), bool):
                    self._player.dumps.armed = body["dump_audio"]
                state = getattr(self._player, action)()
            else:
                raise ValueError(f"Unknown action {action!r}")
        except ValueError as exc:
            raise tornado.web.HTTPError(400, str(exc)) from exc
        state["sink"] = _sink_state(self._speaker.path)
        # Where captured audio is delivered, for the settings panel (ACC-CTRL-100).
        state["capture"] = self._capture.path
        if self._player.dumps.armed:
            state["dump_audio"] = self._player.dumps.directory
        if follow:
            await self._follow(file_id, state)
            return
        if body.get("debug") is True:
            state["debug"] = _debug(
                self._player, self._speaker, self._capture, state["sink"], state["paused"]
            )
            # Only while armed; a debug play's report lists only its own dump, from _follow
            # (ACC-PLAYER-141).
            if self._player.dumps.armed and self._player.dumps.written:
                state["debug"]["dumps"] = list(self._player.dumps.written)
        self.write(state)

    async def _follow(self, file_id, state):
        """Answer a debug play once its file ended, failed, was stopped or left the queue,
        and a dumped one once its WAVs are written; nothing here stops or pauses the file,
        so a client that leaves ends only this."""
        stream = "application/x-ndjson" in self.request.headers.get("Accept", "")
        # Read now: the report at the end no longer lists an ended file.
        files = [f for f in self._player.debug()["files"] if f["id"] == file_id]
        samples = self._seconds.follow()
        was_playing = file_id in [record["id"] for record in state["playing"]]
        seconds = []
        try:
            if stream:
                self.set_header("Content-Type", "application/x-ndjson")
                await self._line(state)
            while True:
                sample, playing, queued = await samples.get()
                # A second the file spent queued has no line; the one that saw it end has.
                if file_id in playing or was_playing:
                    seconds.append(sample)
                    if stream:
                        await self._line(sample)
                if file_id not in playing and file_id not in queued:
                    break
                was_playing = file_id in playing
            entry = await self._player.dumps.wait(file_id)
            state = self._player.status()
            state["sink"] = _sink_state(self._speaker.path)
            state["capture"] = self._capture.path
            if self._player.dumps.armed:
                state["dump_audio"] = self._player.dumps.directory
            state["debug"] = _debug(
                self._player, self._speaker, self._capture, state["sink"], state["paused"]
            )
            state["debug"]["files"] = files
            state["debug"]["seconds"] = seconds
            if entry:
                state["debug"]["dumps"] = [entry]
            if stream:
                await self._line(state)
            else:
                self.write(state)
        except StreamClosedError:
            pass  # the client left; the file plays on
        finally:
            self._seconds.unfollow(samples)

    async def _line(self, value):
        self.write(json.dumps(value) + "\n")
        await self.flush()


def _mark(reader):
    """Restart the debug window of the reader and of every listener at a play or resume."""
    reader.mark()
    for listener in SpeakerWebSocketHandler._listeners:
        listener._mark()


def _unheard():
    """Why no tab on /speaker can hear a play, or None (ACC-PLAYER-142). A tab that has not
    reported whether its sound runs counts as able to play."""
    # Runs on the player's thread; list() copies the set the IOLoop changes.
    listeners = list(SpeakerWebSocketHandler._listeners)
    if not listeners:
        return (
            "no JupyterLab tab is open to hear it; open JupyterLab in a browser tab, "
            "or add --force (force: true) to play anyway"
        )
    if all((listener._tab or {}).get("running") is False for listener in listeners):
        return (
            "no open JupyterLab tab can play sound yet, because the browser blocks sound "
            "until you click or press a key in the tab; click in JupyterLab outside any "
            "embedded frame (for example a notebook output), or add --force (force: true) "
            "to play anyway"
        )
    return None


def _debug(player, reader, capture, sink, paused=False):
    """The debug report (ACC-PLAYER-135): the player, reader, server and tab hops, the
    capture lock, and a verdict naming the first failing hop."""
    playing = bool(player.status()["playing"])
    report = player.debug()
    report["reader"] = reader.debug()
    report["capture"] = capture.debug()
    report["listeners"] = [listener._debug() for listener in SpeakerWebSocketHandler._listeners]
    report["verdict"] = _verdict(sink, report, paused, playing)
    return report


def _verdict(sink, report, paused=False, playing=False):
    """The first failing hop in path order, or 'no failing hop'; an unjudged reader window
    is noted first."""
    if sink["state"] != "ready":
        return f"sink: the speaker FIFO is {sink['state']}"
    reader = report["reader"]
    if reader["lock"] == "refused":
        return (
            f"reader: this server does not read speaker.fifo; pid {reader['holder']} holds the lock"
        )
    if reader["lock"] == "waiting":
        return "reader: this server has not taken the speaker lock yet"
    if reader["other_readers"]:
        other = reader["other_readers"][0]
        return f"reader: second reader on speaker.fifo: pid {other['pid']} ({other['cmd']})"
    no_reads = reader["no_reads_s"]
    if no_reads is not None and no_reads >= READER_MIN_WINDOW_S:
        return f"reader: no reads for {no_reads} s since the last play or resume"
    silent = reader["silent_s"]
    if playing and not paused and silent is not None and silent >= READER_MIN_WINDOW_S:
        return f"reader: no reads for {silent} s since the last read"
    rate, gap = reader["rate"], reader["longest_gap_ms"]
    # A read gap that lets the 64 KiB pipe fill drops audio whatever the window rate.
    if gap is not None and gap > PIPE_STALL_MS:
        return (
            f"reader: {rate} B/s of {BYTES_PER_SECOND} B/s, longest gap {gap} ms; "
            "the pipe sink dropped audio"
        )
    window = reader["window_s"] if no_reads is None else no_reads
    if window is None:
        note = "no reader window to judge: no play or resume yet; after the reader: "
    elif window < READER_MIN_WINDOW_S:
        note = (
            f"reader window {window} s is too short to judge "
            f"(under {READER_MIN_WINDOW_S:g} s); after the reader: "
        )
    else:
        note = ""
        if rate is not None and rate < READER_RATE_FLOOR * BYTES_PER_SECOND:
            return f"reader: {rate} B/s of {BYTES_PER_SECOND} B/s, longest gap {gap} ms"
    return note + _listener_verdict(report["listeners"])


def _listener_verdict(listeners):
    """The first failing hop after the reader: the server, then each tab."""
    if not listeners:
        return "tab: no tab listens on /speaker"
    for index, listener in enumerate(listeners):
        if listener["dropped_bytes"]:
            return (
                f"server: dropped {listener['dropped_bytes']} B for tab {index}, "
                f"backlog peak {listener['backlog_peak']} B of {MAX_PENDING_SPEAKER_BYTES}"
            )
    # A tab that held no report at the last play or resume, or connected after it, has no
    # ring counters to judge.
    tabs = [(index, listener["tab"]) for index, listener in enumerate(listeners) if listener["tab"]]
    for index, tab in tabs:
        if tab["sampleRate"] != TAB_SAMPLE_RATE:
            return f"tab {index}: audio sample rate {tab['sampleRate']}, not {TAB_SAMPLE_RATE}"
    for index, tab in tabs:
        if tab["interruptions"]:
            return (
                f"ring of tab {index}: {tab['interruptions']} interruptions "
                f"(underruns {tab['underruns']}, refills {tab['refills']})"
            )
    for index, tab in tabs:
        if tab["skips"]:
            return f"ring of tab {index}: {tab['skips']} overflow skips"
    return "no failing hop"


def _sink_state(path):
    """Report the speaker sink: off after a stop, ready for a FIFO, missing otherwise."""
    if os.path.exists(os.path.join(os.path.dirname(path), STOP_MARKER_NAME)):
        return {"state": "off"}
    try:
        mode = os.stat(path).st_mode
    except OSError:
        return {"state": "missing"}
    if not stat.S_ISFIFO(mode):
        return {"state": "missing"}
    return {"state": "ready"}


def _remove_previous_routes(web_app, prefix):
    """Remove the rules a previous load added under prefix; a soft reload leaves them behind
    the new ones. First close the producer a removed handler class still holds, so its tab
    reconnects: 1.0.18 keeps it only in the class attribute _active, not in the settings."""
    for router in (web_app.default_router, web_app.wildcard_router):
        for host_rule in list(router.rules):
            rules = host_rule.target.rules if isinstance(host_rule.target, RuleRouter) else []
            old = [
                rule
                for rule in rules
                if isinstance(rule.matcher, PathMatches)
                and rule.matcher.regex.pattern.startswith(prefix)
            ]
            for rule in old:
                active = getattr(rule.target, "_active", None)
                if active is not None:
                    active.close(RECONNECT_CLOSE_CODE, "audio-capture server extension closed")
                rules.remove(rule)
            if old and not rules:
                router.rules.remove(host_rule)


def setup_route_handlers(web_app, sink, reader, player):
    host_pattern = ".*$"
    base_url = web_app.settings["base_url"]

    _remove_previous_routes(
        web_app, url_path_join(base_url, "jupyterlab-audio-extension") + "/"
    )
    _remove_previous_routes(
        web_app, url_path_join(base_url, "jupyterlab-voice-capture-extension") + "/"
    )
    stream_route = url_path_join(
        base_url, "jupyterlab-audio-extension", "stream"
    )
    speaker_route = url_path_join(
        base_url, "jupyterlab-audio-extension", "speaker"
    )
    player_route = url_path_join(
        base_url, "jupyterlab-audio-extension", "player"
    )
    seconds = _Seconds(reader, player)
    player.dumps = _Dumps(reader, IOLoop.current())
    player.unheard = _unheard
    handlers = [
        (stream_route, AudioCaptureWebSocketHandler, {"sink": sink}),
        (speaker_route, SpeakerWebSocketHandler, {"reader": reader}),
        (
            player_route,
            PlayerHandler,
            {"player": player, "speaker": reader, "capture": sink, "seconds": seconds},
        ),
    ]
    web_app.add_handlers(host_pattern, handlers)
