import asyncio
import copy
import json
import math
import os
import queue
import signal
import stat
import struct
import subprocess
import sys
import threading
import time
import wave
from pathlib import Path
from types import SimpleNamespace

import pytest
import tornado.httpclient
from jupyter_server.utils import url_path_join
from tornado.routing import PathMatches

from jupyterlab_audio_extension.tests.test_player import Clock, Spawns

REPOSITORY = Path(__file__).resolve().parents[2]


@pytest.fixture
def voice_sink_path(tmp_path):
    return str(tmp_path / "pulseaudio.fifo")


@pytest.fixture
def jp_server_config(jp_server_config, voice_sink_path):
    """Extend the base server config with a per-test FIFO sink path."""
    config = dict(jp_server_config)
    config["AudioCapture"] = {"sink_path": voice_sink_path}
    return config


async def test_pcm_written_verbatim(jp_ws_fetch, voice_sink_path):
    # The PulseAudio reader owns FIFO creation; create it here to play that role, then
    # attach as reader before streaming so the writer thread can open the pipe.
    os.mkfifo(voice_sink_path)
    assert stat.S_ISFIFO(os.stat(voice_sink_path).st_mode)
    rfd = os.open(voice_sink_path, os.O_RDWR | os.O_NONBLOCK)
    os.set_blocking(rfd, True)
    try:
        ws = await jp_ws_fetch(
            "jupyterlab-audio-extension", "stream"
        )
        payload = bytes(range(256)) + bytes(range(256))  # 512 bytes of known PCM
        await ws.write_message(payload, binary=True)

        received = await _read_exact(rfd, len(payload))
        ws.close()

        # C2: bytes written to the FIFO equal bytes received over the connection.
        assert received == payload
    finally:
        os.close(rfd)


async def test_multiframe_round_trip_in_order(jp_ws_fetch, voice_sink_path):
    # C2: many binary frames pushed from the browser end arrive at the FIFO end byte-for-byte
    # and in order. Each 640-byte frame carries a distinct marker so reordering is detectable.
    os.mkfifo(voice_sink_path)  # reader owns FIFO creation
    rfd = os.open(voice_sink_path, os.O_RDWR | os.O_NONBLOCK)
    os.set_blocking(rfd, True)
    try:
        ws = await jp_ws_fetch("jupyterlab-audio-extension", "stream")
        frames = [bytes([i]) * 640 for i in range(20)]  # 20 frames, 12800 bytes total
        received = b""
        # Two bursts of 6400 bytes: the sink drops what the FIFO cannot hold, and the kernel
        # gives a FIFO only 8 KB once the user's pipes exceed fs.pipe-user-pages-soft.
        for burst in (frames[:10], frames[10:]):
            for frame in burst:
                await ws.write_message(frame, binary=True)
            received += await _read_exact(rfd, 640 * len(burst))
        ws.close()

        assert received == b"".join(frames)  # exact bytes, exact order
    finally:
        os.close(rfd)


async def test_tolerates_absent_reader(jp_ws_fetch):
    # C3: streaming with no FIFO reader attached must not crash the server.
    ws = await jp_ws_fetch("jupyterlab-audio-extension", "stream")
    for _ in range(10):
        await ws.write_message(b"\x00\x01" * 320, binary=True)  # 640-byte frames
    await asyncio.sleep(0.2)
    ws.close()

    # The server is still responsive: a fresh connection succeeds.
    ws2 = await jp_ws_fetch("jupyterlab-audio-extension", "stream")
    ws2.close()


def test_endpoint_requires_authentication():
    # C1: the stream endpoint enforces Jupyter auth. @ws_authenticated stamps
    # __allow_unauthenticated = False on get, which is the flag jupyter_server's own
    # auth layer checks to reject anonymous connections before the websocket upgrade.
    from jupyterlab_audio_extension.routes import (
        AudioCaptureWebSocketHandler,
    )

    assert (
        getattr(AudioCaptureWebSocketHandler.get, "__allow_unauthenticated", True)
        is False
    )


def _read_blocking(rfd, n):
    """Read exactly n bytes from a blocking FIFO; each read returns on the data's arrival."""
    received = b""
    while len(received) < n:
        chunk = os.read(rfd, n - len(received))
        if not chunk:
            raise AssertionError(f"the FIFO closed after {len(received)} of {n} bytes")
        received += chunk
    return received


async def _read_exact(rfd, n):
    """Read exactly n bytes off the event loop, so the server keeps writing."""
    return await asyncio.get_running_loop().run_in_executor(None, _read_blocking, rfd, n)


async def test_wrong_token_is_refused(jp_ws_fetch):
    # C1 live: a connection without a valid Jupyter token is refused before the upgrade.
    with pytest.raises(tornado.httpclient.HTTPClientError) as refused:
        await jp_ws_fetch(
            "jupyterlab-audio-extension",
            "stream",
            headers={"Authorization": "token not-the-server-token"},
        )
    assert refused.value.code == 403


async def test_streaming_never_creates_the_fifo(jp_ws_fetch, voice_sink_path):
    # C4: the reader owns FIFO creation; streaming with no reader leaves the path absent.
    ws = await jp_ws_fetch("jupyterlab-audio-extension", "stream")
    for _ in range(10):
        await ws.write_message(b"\x00\x01" * 320, binary=True)
    await asyncio.sleep(0.5)
    ws.close()
    assert not os.path.exists(voice_sink_path)


async def test_regular_file_at_sink_path_is_never_written(jp_ws_fetch, voice_sink_path):
    # C5: a regular file that appears at the sink path after startup is never written to.
    with open(voice_sink_path, "wb"):
        pass
    ws = await jp_ws_fetch("jupyterlab-audio-extension", "stream")
    for _ in range(10):
        await ws.write_message(b"\x00\x01" * 320, binary=True)
    await asyncio.sleep(0.5)
    ws.close()
    assert os.path.getsize(voice_sink_path) == 0


async def test_new_reader_gets_audio_after_the_old_one_left(jp_ws_fetch, voice_sink_path):
    # DEF-BRIDGE-2: after the FIFO reader goes away (PulseAudio restart), the next reader
    # gets live audio again - the writer thread must survive the broken pipe.
    os.mkfifo(voice_sink_path)
    frame = b"\x01\x02" * 320
    rfd = os.open(voice_sink_path, os.O_RDWR | os.O_NONBLOCK)
    os.set_blocking(rfd, True)
    ws = await jp_ws_fetch("jupyterlab-audio-extension", "stream")
    await ws.write_message(frame, binary=True)
    assert await _read_exact(rfd, len(frame)) == frame
    os.close(rfd)  # the reader goes away; the next write hits a broken pipe

    for _ in range(5):
        await ws.write_message(frame, binary=True)
        await asyncio.sleep(0.05)

    rfd = os.open(voice_sink_path, os.O_RDWR | os.O_NONBLOCK)  # a new reader
    os.set_blocking(rfd, True)
    try:
        for _ in range(5):
            await ws.write_message(frame, binary=True)
        assert await _read_exact(rfd, len(frame)) == frame
    finally:
        ws.close()
        os.close(rfd)


@pytest.fixture
def sink_poll(jp_serverapp, monkeypatch):
    """Drive this server's sink FIFO-open wait without real time: each wait reports itself
    and blocks until the test ticks it, so a drain of the queued frames is a known event.
    The ticker is per-sink, so no leftover server thread can take a tick."""
    polls, ticks = queue.Queue(), queue.Queue()
    sink = jp_serverapp.web_app.settings["audio_capture_sink"]

    def wait(current):
        polls.put(None)
        ticks.get()
        return current.is_set()

    monkeypatch.setattr(sink, "_poll_wait", wait)
    try:
        yield SimpleNamespace(polls=polls, ticks=ticks)
    finally:
        sink._stop.set()  # release the writer from the ticker before the patch is undone
        ticks.put(None)


async def test_reader_never_gets_audio_from_before_it_attached(
    sink_poll, jp_serverapp, jp_ws_fetch, voice_sink_path
):
    # A reader that attaches later gets live audio only, never frames that arrived while no
    # reader existed (PulseAudio stopped, or the FIFO not yet created).
    ws = await jp_ws_fetch("jupyterlab-audio-extension", "stream")
    sink = jp_serverapp.web_app.settings["audio_capture_sink"]
    for _ in range(5):
        sink.write(b"\xaa" * 640)

    # Two ticks past the clear make the writer attempt an open and drain the queue once
    # after the frames were queued; each poll event is emitted after that drain.
    while not sink_poll.polls.empty():
        sink_poll.polls.get()
    sink_poll.ticks.put(None)
    sink_poll.ticks.put(None)
    sink_poll.polls.get()
    sink_poll.polls.get()

    os.mkfifo(voice_sink_path)
    rfd = os.open(voice_sink_path, os.O_RDWR | os.O_NONBLOCK)
    os.set_blocking(rfd, True)
    try:
        for _ in range(5):
            await ws.write_message(b"\x01" * 640, binary=True)
        sink_poll.ticks.put(None)  # let the writer see the reader and open the FIFO
        received = await _read_exact(rfd, 640)
        assert received and b"\xaa" not in received
    finally:
        ws.close()
        # The close handshake's end is the server's on_close, which clears _active; wait
        # for it, so a later soft reload never closes a handler from this test's loop.
        await ws.read_message()
        os.close(rfd)


# -- capture heartbeat -----------------------------------------------------------------


def _marker(voice_sink_path):
    from jupyterlab_audio_extension.sink import CAPTURE_MARKER_NAME

    return os.path.join(os.path.dirname(voice_sink_path), CAPTURE_MARKER_NAME)


def _marker_stamp(voice_sink_path):
    try:
        with open(_marker(voice_sink_path), encoding="ascii") as handle:
            return handle.read()
    except FileNotFoundError:
        return None


async def _wait_for(predicate, timeout=2.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        await asyncio.sleep(0.02)
    return None


async def test_opening_the_stream_creates_a_numeric_capture_heartbeat(
    jp_ws_fetch, voice_sink_path
):
    ws = await jp_ws_fetch("jupyterlab-audio-extension", "stream")
    try:
        stamp = await _wait_for(lambda: _marker_stamp(voice_sink_path))
        assert stamp is not None and stamp.isdigit()
        assert abs(int(stamp) - int(time.time() * 1000)) < 60000
    finally:
        ws.close()


async def test_a_binary_frame_refreshes_the_capture_heartbeat(jp_ws_fetch, voice_sink_path):
    ws = await jp_ws_fetch("jupyterlab-audio-extension", "stream")
    try:
        first = await _wait_for(lambda: _marker_stamp(voice_sink_path))
        assert first is not None
        await asyncio.sleep(0.15)  # past the 100 ms write throttle

        def refreshed():
            stamp = _marker_stamp(voice_sink_path)
            return stamp if stamp not in (None, first) else None

        await ws.write_message(b"\x00" * 640, binary=True)
        stamp = await _wait_for(refreshed)
        assert stamp is not None and int(stamp) > int(first)
    finally:
        ws.close()


async def test_a_text_message_does_not_refresh_the_capture_heartbeat(
    jp_ws_fetch, voice_sink_path
):
    ws = await jp_ws_fetch("jupyterlab-audio-extension", "stream")
    try:
        first = await _wait_for(lambda: _marker_stamp(voice_sink_path))
        assert first is not None
        await asyncio.sleep(0.15)
        await ws.write_message("not audio")
        await asyncio.sleep(0.25)
        assert _marker_stamp(voice_sink_path) == first
    finally:
        ws.close()


async def test_closing_the_active_producer_removes_the_capture_heartbeat(
    jp_ws_fetch, voice_sink_path
):
    ws = await jp_ws_fetch("jupyterlab-audio-extension", "stream")
    assert await _wait_for(lambda: _marker_stamp(voice_sink_path))
    ws.close()
    assert await _wait_for(lambda: _marker_stamp(voice_sink_path) is None)


async def test_a_superseded_producer_does_not_clear_the_new_producers_heartbeat(
    jp_ws_fetch, voice_sink_path
):
    first = await jp_ws_fetch("jupyterlab-audio-extension", "stream")
    second = await jp_ws_fetch("jupyterlab-audio-extension", "stream")
    try:
        # The takeover closes the first producer; its close must not clear the marker.
        assert await asyncio.wait_for(first.read_message(), 5) is None
        assert await _wait_for(lambda: _marker_stamp(voice_sink_path) is not None)
        second.close()
        assert await _wait_for(lambda: _marker_stamp(voice_sink_path) is None)
    finally:
        first.close()
        second.close()


def test_the_capture_heartbeat_is_renamed_into_place_atomically(tmp_path, monkeypatch):
    # The source guardian reads the marker path while the stamp is written, so a partial
    # stamp must never be visible there: the write goes to <marker>.tmp and is renamed in
    # one step.
    from jupyterlab_audio_extension import routes

    fifo = str(tmp_path / "pulseaudio.fifo")

    class Sink:
        path = fifo

    handler = routes.AudioCaptureWebSocketHandler.__new__(
        routes.AudioCaptureWebSocketHandler
    )
    handler._sink = Sink
    handler._last_mark = 0.0

    replaced = []
    original_replace = os.replace

    def recording_replace(src, dst):
        replaced.append((src, dst))
        original_replace(src, dst)

    monkeypatch.setattr(routes.os, "replace", recording_replace)
    handler._mark_capture()

    marker = _marker(fifo)
    assert replaced == [(marker + ".tmp", marker)]
    stamp = _marker_stamp(fifo)
    assert stamp is not None and stamp.isdigit()


# -- capture lock ----------------------------------------------------------------------


@pytest.fixture
def capture_holder(voice_sink_path):
    """Another process holding the capture lock of this test's sink; listed before the server
    fixtures, so it holds the lock before the extension loads."""
    from jupyterlab_audio_extension.sink import CAPTURE_LOCK_NAME

    child = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import fcntl, os, sys\n"
            "fd = os.open(sys.argv[1], os.O_RDWR | os.O_CREAT, 0o600)\n"
            "fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)\n"
            "os.write(fd, str(os.getpid()).encode())\n"
            "print('locked', flush=True)\n"
            "sys.stdin.read()",
            os.path.join(os.path.dirname(voice_sink_path), CAPTURE_LOCK_NAME),
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert child.stdout.readline() == "locked\n"
        yield child
    finally:
        child.stdin.close()
        child.wait()


async def test_a_server_refused_the_capture_lock_answers_stream_with_409_and_writes_no_heartbeat(
    capture_holder, jp_serverapp, jp_ws_fetch, jp_fetch, voice_sink_path
):
    # DEF-BRIDGE-32: another process writes the capture FIFO, so this server refuses the
    # tab's upgrade, never runs open() and never writes the capture heartbeat.
    sink = jp_serverapp.web_app.settings["audio_capture_sink"]
    assert not sink.locked.is_set() and sink.holder == capture_holder.pid

    with pytest.raises(tornado.httpclient.HTTPClientError) as refused:
        await jp_ws_fetch("jupyterlab-audio-extension", "stream")
    assert refused.value.code == 409
    assert _marker_stamp(voice_sink_path) is None
    debug = await _debug_report(jp_fetch)
    assert debug["capture"] == {"lock": "refused", "holder": capture_holder.pid}


# -- speaker path ----------------------------------------------------------------------


@pytest.fixture
def speaker_path(voice_sink_path):
    from jupyterlab_audio_extension.speaker import SPEAKER_FIFO_NAME

    return os.path.join(os.path.dirname(voice_sink_path), SPEAKER_FIFO_NAME)


def _pipe_sink(path):
    """Play module-pipe-sink: create the FIFO and hold it open read-write."""
    os.mkfifo(path)
    return os.open(path, os.O_RDWR)


async def _receive(ws, n):
    """Collect speaker messages until at least n bytes arrived."""
    messages = []
    while sum(map(len, messages)) < n:
        messages.append(await asyncio.wait_for(ws.read_message(), 5))
    return messages


async def test_speaker_without_a_token_is_refused(jp_ws_fetch):
    from jupyterlab_audio_extension.routes import SpeakerWebSocketHandler

    # The test server refuses anonymous requests server-wide; the decorator keeps the
    # endpoint authenticated on a server that allows them.
    assert getattr(SpeakerWebSocketHandler.get, "__allow_unauthenticated", True) is False
    with pytest.raises(tornado.httpclient.HTTPClientError) as refused:
        await jp_ws_fetch(
            "jupyterlab-audio-extension", "speaker", headers={"Authorization": ""}
        )
    assert refused.value.code == 403


async def test_speaker_pcm_arrives_verbatim_in_whole_frames(jp_ws_fetch, speaker_path):
    wfd = _pipe_sink(speaker_path)
    try:
        ws = await jp_ws_fetch("jupyterlab-audio-extension", "speaker")
        data = bytes(range(256)) * 16
        # 37-byte writes split sample frames across reads; the reader must rejoin them.
        for i in range(0, len(data), 37):
            os.write(wfd, data[i : i + 37])
            await asyncio.sleep(0.01)
        messages = await _receive(ws, len(data))
        ws.close()

        assert b"".join(messages) == data
        assert all(isinstance(m, bytes) and len(m) % 4 == 0 for m in messages)
    finally:
        os.close(wfd)


async def test_speaker_audio_from_before_a_tab_connected_is_discarded(
    jp_serverapp, jp_ws_fetch, speaker_path
):
    wfd = _pipe_sink(speaker_path)
    reader = jp_serverapp.web_app.settings["audio_capture_speaker"]
    read = threading.Event()
    chunks = []

    def listener(data):
        chunks.append(data)
        if sum(map(len, chunks)) >= 4000:
            read.set()  # the reader consumed the pre-connect bytes

    reader.listener = listener
    try:
        os.write(wfd, b"\xaa" * 4000)
        assert read.wait(5)
        reader.listener = None
        ws = await jp_ws_fetch("jupyterlab-audio-extension", "speaker")
        os.write(wfd, b"\x01" * 4000)
        received = b"".join(await _receive(ws, 4000))
        ws.close()

        assert received == b"\x01" * 4000
    finally:
        reader.listener = None
        os.close(wfd)


async def test_two_speaker_listeners_both_receive_the_same_bytes(jp_ws_fetch, speaker_path):
    wfd = _pipe_sink(speaker_path)
    try:
        first = await jp_ws_fetch("jupyterlab-audio-extension", "speaker")
        second = await jp_ws_fetch("jupyterlab-audio-extension", "speaker")
        data = bytes(range(256)) * 16
        os.write(wfd, data)
        assert b"".join(await _receive(first, len(data))) == data
        assert b"".join(await _receive(second, len(data))) == data
        assert first.close_code is None and second.close_code is None
        first.close()
        second.close()
    finally:
        os.close(wfd)


async def test_producer_and_listener_do_not_close_each_other(jp_ws_fetch):
    stream = await jp_ws_fetch("jupyterlab-audio-extension", "stream")
    speaker = await jp_ws_fetch("jupyterlab-audio-extension", "speaker")
    await asyncio.sleep(0.3)
    assert stream.close_code is None  # a listener does not take the producer slot

    stream2 = await jp_ws_fetch("jupyterlab-audio-extension", "stream")
    await asyncio.sleep(0.3)
    assert speaker.close_code is None  # a producer does not close a listener
    for ws in (stream, speaker, stream2):
        ws.close()


async def test_regular_file_at_speaker_path_is_never_read(jp_ws_fetch, speaker_path):
    with open(speaker_path, "wb") as handle:
        handle.write(b"\xaa" * 4000)
    ws = await jp_ws_fetch("jupyterlab-audio-extension", "speaker")
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(ws.read_message(), 1)
    ws.close()


async def test_speaker_reader_recovers_after_the_writer_closes(jp_ws_fetch, speaker_path):
    wfd = _pipe_sink(speaker_path)
    ws = await jp_ws_fetch("jupyterlab-audio-extension", "speaker")
    os.write(wfd, b"\x01" * 400)
    assert b"".join(await _receive(ws, 400)) == b"\x01" * 400

    # PulseAudio restarts: the old writer goes (EOF) and a new FIFO appears at the path.
    os.close(wfd)
    os.unlink(speaker_path)
    wfd = _pipe_sink(speaker_path)
    try:
        os.write(wfd, b"\x02" * 400)
        assert b"".join(await _receive(ws, 400)) == b"\x02" * 400
    finally:
        ws.close()
        os.close(wfd)


def test_speaker_drops_data_while_half_a_second_waits_unsent():
    import concurrent.futures

    from jupyterlab_audio_extension.routes import SpeakerWebSocketHandler

    handler = SpeakerWebSocketHandler.__new__(SpeakerWebSocketHandler)
    handler._pending = 0
    futures = []

    def write_message(data, binary):
        futures.append(concurrent.futures.Future())
        return futures[-1]

    handler.write_message = write_message
    for _ in range(4):
        handler._send(b"\0" * 48000)
    # 0 and 48000 bytes wait unsent: sent; the third would make 144000: dropped.
    assert len(futures) == 2

    futures[0].set_result(None)
    handler._send(b"\0" * 48000)
    assert len(futures) == 3


def test_speaker_never_admits_more_than_96000_bytes_of_unwritten_data():
    import concurrent.futures

    from jupyterlab_audio_extension.routes import SpeakerWebSocketHandler

    handler = SpeakerWebSocketHandler.__new__(SpeakerWebSocketHandler)
    handler._pending = 0
    futures = []

    def write_message(data, binary):
        futures.append(concurrent.futures.Future())
        return futures[-1]

    handler.write_message = write_message

    handler._send(b"\0" * 48000)  # 48000 bytes wait: sent
    handler._send(b"\0" * 48000)  # 96000 bytes wait, the exact bound: sent
    assert len(futures) == 2
    assert handler._pending == 96000

    handler._send(b"\0" * 48000)  # 144000 would pass the bound: dropped
    assert len(futures) == 2
    assert handler._pending == 96000  # the admitted pending never exceeds 96000

    futures[0].set_result(None)  # 48000 bytes of the backlog are written
    handler._send(b"\0" * 48000)
    assert len(futures) == 3
    assert handler._pending == 96000


def test_a_slow_speaker_listener_does_not_drop_data_for_another():
    import concurrent.futures

    from jupyterlab_audio_extension.routes import SpeakerWebSocketHandler

    def listener(futures, finish):
        handler = SpeakerWebSocketHandler.__new__(SpeakerWebSocketHandler)
        handler._pending = 0

        def write_message(data, binary):
            futures.append(concurrent.futures.Future())
            if finish:
                futures[-1].set_result(None)
            return futures[-1]

        handler.write_message = write_message
        return handler

    slow, fast = [], []
    listeners = {listener(slow, finish=False), listener(fast, finish=True)}
    SpeakerWebSocketHandler._listeners |= listeners
    try:
        for _ in range(6):
            SpeakerWebSocketHandler._broadcast(b"\0" * 48000)
    finally:
        SpeakerWebSocketHandler._listeners -= listeners
    assert len(slow) == 2  # its own bound: 96000 bytes pending, the rest dropped
    assert len(fast) == 6


@pytest.mark.parametrize("base_playing, interruptions", [(True, 2), (False, 1)])
def test_a_listener_counts_drops_and_the_backlog_peak_and_keeps_the_tabs_report(
    base_playing, interruptions
):
    # ACC-PLAYER-135: the server hop counts what _send drops and the backlog peak since the
    # play; the tab hop is the tab's latest ring report against its value at the play.
    import concurrent.futures

    from jupyterlab_audio_extension.routes import SpeakerWebSocketHandler

    handler = SpeakerWebSocketHandler.__new__(SpeakerWebSocketHandler)
    handler._pending = 0
    handler._wavs = {}  # initialize() sets it; no dump records this tab
    handler.write_message = lambda data, binary: concurrent.futures.Future()

    def report(underruns, skips, refills, playing):
        handler.on_message(
            json.dumps(
                {
                    "underruns": underruns,
                    "skips": skips,
                    "refills": refills,
                    "playing": playing,
                    "sampleRate": 48000,
                }
            )
        )

    report(1, 0, 1, base_playing)
    assert handler._debug()["tab"] is None  # no play yet: no window to judge
    handler._mark()
    handler.on_message("not json")
    handler.on_message(json.dumps({"underruns": "3", "skips": 1, "refills": 3}))
    handler.on_message(json.dumps([1, 2, 3]))
    handler.on_message(b"\0" * 4)
    zero = {"underruns": 0, "skips": 0, "refills": 0, "sampleRate": 48000}
    assert handler._debug()["tab"] == {**zero, "interruptions": 0}  # nothing invalid kept

    report(3, 1, 3, True)
    for _ in range(3):
        handler._send(b"\0" * 48000)
    assert handler._debug() == {
        "dropped_bytes": 48000,
        "backlog_peak": 96000,
        "tab": {
            "underruns": 2,
            "skips": 1,
            "refills": 2,
            # an idle ring at the play fills its prebuffer once for that play
            "interruptions": interruptions,
            "sampleRate": 48000,
        },
    }


def test_a_listener_samples_each_seconds_drops_backlog_peak_and_tab_counters():
    # ACC-PLAYER-135: the per-second lines of a debug play, apart from the counters a play
    # or resume restarts.
    import concurrent.futures

    from jupyterlab_audio_extension.routes import SpeakerWebSocketHandler

    handler = SpeakerWebSocketHandler.__new__(SpeakerWebSocketHandler)
    handler._pending = 0
    handler.write_message = lambda data, binary: concurrent.futures.Future()

    def report(underruns, skips, refills):
        handler.on_message(
            json.dumps(
                {
                    "underruns": underruns,
                    "skips": skips,
                    "refills": refills,
                    "playing": True,
                    "sampleRate": 48000,
                }
            )
        )

    report(1, 0, 1)
    # no report held at a previous sample: no tab counters yet
    assert handler._sample() == {"dropped_bytes": 0, "backlog_peak": 0, "tab": None}
    for _ in range(3):
        handler._send(b"\0" * 48000)
    report(3, 1, 4)
    assert handler._sample() == {
        "dropped_bytes": 48000,
        "backlog_peak": 96000,
        "tab": {"underruns": 2, "skips": 1, "refills": 3},
    }
    # the unsent backlog carries into the next second
    assert handler._sample() == {
        "dropped_bytes": 0,
        "backlog_peak": 96000,
        "tab": {"underruns": 0, "skips": 0, "refills": 0},
    }
    assert handler._debug()["dropped_bytes"] == 48000  # a sample leaves the mark counters
    handler._mark()
    assert handler._sample()["backlog_peak"] == 96000  # a mark leaves the sample counters


# -- player route ----------------------------------------------------------------------

PLAYER = ("jupyterlab-audio-extension", "player")
EMPTY_PLAYER = {"paused": False, "stopped": False, "playing": [], "queue": []}


async def _player(jp_fetch, body, headers=None, **kwargs):
    return await jp_fetch(
        *PLAYER,
        method="POST",
        body=json.dumps(body),
        headers={"Content-Type": "application/json", **(headers or {})},
        **kwargs,
    )


def _player_state(response):
    """The response state without the sink report and the capture path, which have their own tests."""
    state = json.loads(response.body)
    state.pop("sink")
    state.pop("capture")
    return state


def _player_message(refused):
    """The message from the 400 the player route returned."""
    return json.loads(refused.value.response.body)["message"]


def _tone_wav(path, seconds=5.0, rate=48000):
    """A 440 Hz mono s16 wav file the real paplay can decode."""
    frames = bytearray()
    for index in range(int(rate * seconds)):
        sample = 0.5 * 32767 * math.sin(2 * math.pi * 440 * index / rate)
        frames += struct.pack("<h", int(sample))
    with wave.open(str(path), "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(rate)
        handle.writeframes(bytes(frames))


async def test_player_route_requires_the_token(jp_fetch):
    # ACC-PLAYER-60: @tornado.web.authenticated keeps the handler authenticated on a server
    # that allows anonymous access; the test server refuses anonymous requests anyway.
    with pytest.raises(tornado.httpclient.HTTPClientError) as refused:
        await _player(jp_fetch, {"action": "status"}, headers={"Authorization": ""})
    assert refused.value.code == 403


async def test_player_route_returns_the_empty_state(jp_fetch):
    response = await _player(jp_fetch, {"action": "status"})
    assert response.code == 200
    assert _player_state(response) == EMPTY_PLAYER


async def test_the_player_route_adds_the_debug_report_only_when_asked(jp_fetch):
    # ACC-PLAYER-135: without debug the answer is unchanged.
    from jupyterlab_audio_extension.routes import SpeakerWebSocketHandler

    plain = json.loads((await _player(jp_fetch, {"action": "status"})).body)
    assert list(plain) == ["paused", "stopped", "playing", "queue", "sink", "capture"]

    answer = json.loads((await _player(jp_fetch, {"action": "status", "debug": True})).body)
    debug = answer.pop("debug")
    assert answer == plain
    assert debug["files"] == []
    assert debug["feed"].startswith("paplay --client-name=audio-player --latency-msec=200 FILE")
    assert debug["events"] == []
    assert debug["reader"] == {
        "lock": "held",
        "holder": os.getpid(),
        "other_readers": [],
        "window_s": None,
        "bytes": None,
        "rate": None,
        "longest_gap_ms": None,
        "no_reads_s": None,
        "silent_s": None,
    }
    assert debug["capture"] == {"lock": "held", "holder": os.getpid()}
    assert debug["listeners"] == [l._debug() for l in SpeakerWebSocketHandler._listeners]
    assert debug["verdict"] == "sink: the speaker FIFO is missing"


async def _debug_report(jp_fetch):
    return json.loads((await _player(jp_fetch, {"action": "status", "debug": True})).body)[
        "debug"
    ]


async def test_player_debug_names_a_second_reader_of_the_speaker_fifo(jp_fetch, speaker_path):
    # ACC-PLAYER-135: a process that opened the speaker FIFO read-only, as a server without
    # the lock does, is named; the pipe sink's read-write descriptor is not.
    wfd = _pipe_sink(speaker_path)
    child = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import os, sys; os.open(sys.argv[1], os.O_RDONLY | os.O_NONBLOCK); "
            "print(os.getpid(), flush=True); sys.stdin.read()",
            speaker_path,
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert int(child.stdout.readline()) == child.pid  # the child holds the FIFO open
        debug = await _debug_report(jp_fetch)
        [other] = debug["reader"]["other_readers"]
        assert other["pid"] == child.pid and "python" in other["cmd"]
        assert debug["verdict"].startswith(
            f"reader: second reader on speaker.fifo: pid {child.pid}"
        )

        child.stdin.close()
        child.wait()
        debug = await _debug_report(jp_fetch)
        assert debug["reader"]["other_readers"] == []
        assert not debug["verdict"].startswith("reader:")
    finally:
        if child.poll() is None:
            child.kill()
            child.wait()
        os.close(wfd)


async def test_a_resume_restarts_the_debug_window_and_a_short_window_is_too_short_to_judge(
    jp_fetch, jp_serverapp, speaker_path, monkeypatch
):
    # ACC-PLAYER-135 and ACC-PLAYER-139: the reader rate is judged only over a window of at
    # least 1 s since the last play or resume. Nothing is written to the FIFO, so the reader
    # makes no read: under 1 s that is too short to judge, from 1 s on it names the reader.
    from jupyterlab_audio_extension.routes import SpeakerWebSocketHandler

    wfd = _pipe_sink(speaker_path)
    listener = SpeakerWebSocketHandler.__new__(SpeakerWebSocketHandler)
    listener._pending = 0
    listener._dropped = 4092
    monkeypatch.setattr(SpeakerWebSocketHandler, "_listeners", {listener})
    reader = jp_serverapp.web_app.settings["audio_capture_speaker"]
    clock = Clock()
    monkeypatch.setattr(reader, "_clock", clock)
    window = ("window_s", "bytes", "rate", "longest_gap_ms")
    try:
        reader._window = (10.0, 15.0, 960000, 0.03)
        debug = await _debug_report(jp_fetch)
        assert [debug["reader"][key] for key in window] == [5.0, 960000, 192000, 30]
        assert debug["verdict"] == "server: dropped 4092 B for tab 0, backlog peak 0 B of 96000"

        await _player(jp_fetch, {"action": "resume"})
        clock.advance(0.5)
        debug = await _debug_report(jp_fetch)
        assert [debug["reader"][key] for key in window] == [None, None, None, None]
        assert debug["reader"]["no_reads_s"] == 0.5
        assert debug["listeners"][0]["dropped_bytes"] == 0
        assert debug["verdict"] == (
            "reader window 0.5 s is too short to judge (under 1 s); "
            "after the reader: no failing hop"
        )

        clock.advance(1.0)
        debug = await _debug_report(jp_fetch)
        assert debug["reader"]["no_reads_s"] == 1.5
        assert debug["verdict"] == "reader: no reads for 1.5 s since the last play or resume"

        reader._window = (0.0, 0.2, 27200, 0.02)
        reader._last = clock()  # a read just now, so the silence is short and the window is judged
        debug = await _debug_report(jp_fetch)
        assert debug["reader"]["rate"] == 136000
        assert debug["verdict"] == (
            "reader window 0.2 s is too short to judge (under 1 s); "
            "after the reader: no failing hop"
        )
    finally:
        os.close(wfd)


async def test_a_reader_that_goes_silent_after_a_read_is_named_while_its_file_plays(
    jp_fetch, jp_serverapp, speaker_path, monkeypatch
):
    # ACC-PLAYER-139: a reader that delivered audio and then stopped is named from its
    # trailing silence while a file plays; once the file ends the silence is expected.
    read = threading.Event()
    wfd = _pipe_sink(speaker_path)
    settings = jp_serverapp.web_app.settings
    player = settings["audio_capture_player"]
    spawn = Spawns()
    monkeypatch.setattr(player, "_spawn", spawn)
    reader = settings["audio_capture_speaker"]
    clock = Clock()
    monkeypatch.setattr(reader, "_clock", clock)
    reader.listener = lambda data: read.set()
    try:
        root = Path(jp_serverapp.contents_manager.root_dir)
        (root / "silent.wav").write_bytes(b"RIFF")
        # A real play marks the reader at clock 100.0 and leaves its file playing.
        await _player(jp_fetch, {"action": "play", "path": "silent.wav", "force": True})
        os.write(wfd, b"\x01" * 4092)
        read.wait()  # the reader made this read after the mark
        clock.advance(1.5)
        debug = await _debug_report(jp_fetch)

        assert debug["reader"]["no_reads_s"] is None
        assert debug["reader"]["silent_s"] == 1.5
        assert debug["verdict"] == "reader: no reads for 1.5 s since the last read"

        spawn.processes[0].finish(0)
        _join(player, 1)  # the file ended, so no audio is expected now
        debug = await _debug_report(jp_fetch)

        assert debug["reader"]["silent_s"] == 1.5
        assert debug["verdict"].startswith("reader window 0.0 s is too short to judge")
    finally:
        reader.listener = None
        os.close(wfd)


@pytest.fixture
def ticker(jp_serverapp, monkeypatch):
    """Drive the per-second debug samples without real time. tick() advances the reader's
    clock 1 s and releases one sample; `await ticker.calls.get()` returns once the sampler
    has handed out the previous sample and waits for the next tick. Every paplay is a fake
    process, no tab listens unless a test adds one, and the start gate is off (ACC-PLAYER-142
    has its own tests)."""
    from types import SimpleNamespace

    from jupyterlab_audio_extension import routes

    settings = jp_serverapp.web_app.settings
    calls, ticks = asyncio.Queue(), asyncio.Queue()
    clock, spawn = Clock(), Spawns()

    async def wait_for_tick():
        calls.put_nowait(None)
        await ticks.get()

    def tick():
        clock.advance(1.0)
        ticks.put_nowait(None)

    monkeypatch.setattr(routes, "_tick", wait_for_tick)
    monkeypatch.setattr(routes.SpeakerWebSocketHandler, "_listeners", set())
    monkeypatch.setattr(settings["audio_capture_player"], "_spawn", spawn)
    monkeypatch.setattr(settings["audio_capture_speaker"], "_clock", clock)
    monkeypatch.setattr(settings["audio_capture_player"], "unheard", None)
    return SimpleNamespace(calls=calls, tick=tick, spawn=spawn)


def _join(player, file_id):
    """Return once the monitor thread of a file recorded its end."""
    next(record for record in player._records if record.id == file_id).thread.join()


# A second with no read: the reader clock advanced 1 s and no tab listens.
_IDLE_SECOND = {"bytes": 0, "rate": 0, "longest_gap_ms": 1000, "listeners": []}


async def test_a_debug_play_streams_one_line_per_second_while_its_file_plays_then_the_report(
    jp_fetch, jp_serverapp, ticker, monkeypatch
):
    # ACC-PLAYER-135: a client that accepts JSON lines gets the play state, one line per
    # second while the file plays (none while it waits in the queue), then the report.
    root = Path(jp_serverapp.contents_manager.root_dir)
    (root / "a.wav").write_bytes(b"RIFF")
    _tone_wav(root / "b.wav", seconds=0.5)
    player = jp_serverapp.web_app.settings["audio_capture_player"]
    # The reader's (bytes read, longest gap, clock) at the baseline and at each of four ticks;
    # the third interval is 1.5 s, so the rate is bytes divided by the interval.
    samples = iter(
        [
            (0, 0.0, 0.0),
            (192000, 0.02, 1.0),
            (384000, 0.021, 2.0),
            (520000, 0.4, 3.5),
            (520000, 1.0, 4.5),
        ]
    )
    monkeypatch.setattr(
        jp_serverapp.web_app.settings["audio_capture_speaker"], "sample", lambda: next(samples)
    )
    await _player(jp_fetch, {"action": "play", "path": "a.wav"})
    lines, buffer = asyncio.Queue(), bytearray()

    def receive(chunk):
        buffer.extend(chunk)
        while b"\n" in buffer:
            end = buffer.index(b"\n")
            lines.put_nowait(json.loads(buffer[:end]))
            del buffer[: end + 1]

    task = asyncio.ensure_future(
        _player(
            jp_fetch,
            {"action": "play", "path": "b.wav", "debug": True},
            headers={"Accept": "application/x-ndjson"},
            streaming_callback=receive,
        )
    )
    state = await lines.get()
    assert [entry["id"] for entry in state["queue"]] == [2]
    assert "debug" not in state
    await ticker.calls.get()
    ticker.tick()  # b waits in the queue this second: no line
    await ticker.calls.get()
    ticker.spawn.processes[0].finish(0)
    _join(player, 1)  # a ended and b started
    ticker.tick()
    seconds = [await lines.get()]
    await ticker.calls.get()
    ticker.tick()
    seconds.append(await lines.get())
    await ticker.calls.get()
    ticker.spawn.processes[1].finish(0)
    _join(player, 2)
    ticker.tick()  # the sample that sees b's end
    await task
    seconds.append(await lines.get())
    final = await lines.get()

    assert lines.empty() and not buffer
    assert [
        (second["bytes"], second["rate"], second["longest_gap_ms"], second["listeners"])
        for second in seconds
    ] == [(192000, 192000, 21, []), (136000, 90667, 400, []), (0, 0, 1000, [])]
    assert final["playing"] == [] and final["queue"] == []
    debug = final["debug"]
    assert debug["seconds"] == seconds
    assert debug["files"] == [
        {
            "id": 2,
            "path": os.path.realpath(root / "b.wav"),
            "format": "wav 48000 Hz 1 ch 16 bit 0.500 s",
        }
    ]
    events = [entry["event"] for entry in debug["events"]]
    for event in ("play 2 queue", "end 1 exit 0", "start 2 pid 2147483647", "end 2 exit 0"):
        assert event in events
    assert {"window_s", "bytes"} <= set(debug["reader"])
    assert debug["verdict"] == "sink: the speaker FIFO is missing"


async def test_a_debug_play_answers_once_when_its_file_ends_and_plain_calls_answer_at_once(
    jp_fetch, jp_serverapp, ticker
):
    # ACC-PLAYER-135 and ACC-PLAYER-136: the audio:player body with debug true gets one
    # answer when its file ends, the object play --debug --json prints; plain calls during
    # the follow answer at once with the keys they always had.
    from jupyterlab_audio_extension.routes import SpeakerWebSocketHandler

    root = Path(jp_serverapp.contents_manager.root_dir)
    _tone_wav(root / "debug-tone.wav")
    (root / "b.wav").write_bytes(b"RIFF")
    player = jp_serverapp.web_app.settings["audio_capture_player"]
    listener = SpeakerWebSocketHandler.__new__(SpeakerWebSocketHandler)
    listener._pending = 0
    listener._dropped = 4092
    listener._tab = {
        "underruns": 2,
        "skips": 1,
        "refills": 3,
        "playing": False,
        "sampleRate": 48000,
    }
    SpeakerWebSocketHandler._listeners.add(listener)
    plain = ["paused", "stopped", "playing", "queue", "sink", "capture"]
    try:
        task = asyncio.ensure_future(
            _player(jp_fetch, {"action": "play", "path": "debug-tone.wav", "debug": True})
        )
        await ticker.calls.get()
        # the play restarted this listener's counters
        assert listener._debug() == {
            "dropped_bytes": 0,
            "backlog_peak": 0,
            "tab": {
                "underruns": 0,
                "skips": 0,
                "refills": 0,
                "interruptions": 0,
                "sampleRate": 48000,
            },
        }
        # no tick was given, so the follow cannot have answered
        status = json.loads((await _player(jp_fetch, {"action": "status"})).body)
        assert list(status) == plain and not task.done()
        body = {"action": "play", "path": "b.wav", "mode": "now"}
        now = json.loads((await _player(jp_fetch, body)).body)
        assert list(now) == plain and not task.done()
        assert [entry["id"] for entry in now["playing"]] == [1, 2]
        ticker.tick()
        await ticker.calls.get()
        ticker.spawn.processes[0].finish(0)
        _join(player, 1)
        ticker.tick()
        answer = json.loads((await task).body)

        assert list(answer) == [*plain, "debug"]
        assert [entry["id"] for entry in answer["playing"]] == [2]
        debug = answer["debug"]
        assert debug["files"] == [
            {
                "id": 1,
                "path": os.path.realpath(root / "debug-tone.wav"),
                "format": "wav 48000 Hz 1 ch 16 bit 5.000 s",
            }
        ]
        assert debug["feed"].startswith(
            "paplay --client-name=audio-player --latency-msec=200 FILE"
        )
        assert [entry["event"] for entry in debug["events"]] == [
            "play 1 queue",
            "start 1 pid 2147483647",
            "play 2 now",
            "start 2 pid 2147483647",
            "end 1 exit 0",
        ]
        quiet = {
            "dropped_bytes": 0,
            "backlog_peak": 0,
            "tab": {"underruns": 0, "skips": 0, "refills": 0},
        }
        assert debug["seconds"] == [{**_IDLE_SECOND, "listeners": [quiet]}] * 2
        assert debug["reader"]["window_s"] is None and debug["reader"]["bytes"] is None
        # both plays marked at clock 100.0 and two ticks advanced it 2 s with no read
        assert debug["reader"]["no_reads_s"] == 2.0
        assert debug["verdict"] == "sink: the speaker FIFO is missing"
    finally:
        SpeakerWebSocketHandler._listeners.discard(listener)
        await _player(jp_fetch, {"action": "stop"})


async def test_a_queued_debug_play_cleared_before_it_starts_has_no_seconds(
    jp_fetch, jp_serverapp, ticker
):
    # ACC-PLAYER-135: a file that leaves the queue without playing answers with no seconds.
    root = Path(jp_serverapp.contents_manager.root_dir)
    for name in ("a.wav", "b.wav"):
        (root / name).write_bytes(b"RIFF")
    await _player(jp_fetch, {"action": "play", "path": "a.wav"})
    try:
        task = asyncio.ensure_future(
            _player(jp_fetch, {"action": "play", "path": "b.wav", "debug": True})
        )
        await ticker.calls.get()
        await _player(jp_fetch, {"action": "clear"})
        ticker.tick()
        answer = json.loads((await task).body)

        assert answer["queue"] == []
        debug = answer["debug"]
        assert debug["seconds"] == []
        [entry] = debug["files"]
        assert (entry["id"], entry["path"]) == (2, os.path.realpath(root / "b.wav"))
        assert entry["format"].startswith("wav (")
        assert debug["events"][-1]["event"] == "clear"
        assert len(ticker.spawn.processes) == 1  # b never started
    finally:
        await _player(jp_fetch, {"action": "stop"})


@pytest.mark.parametrize("interrupt", ["interrupt", "closed pipe"])
async def test_interrupting_a_debug_play_leaves_the_file_playing(
    jp_fetch, jp_serverapp, jp_http_port, jp_base_url, ticker, interrupt
):
    # ACC-PLAYER-135: Ctrl+C (SIGINT) or a closed stdout pipe ends only the CLI; the file
    # is never stopped or paused. The child runs the CLI of this tree against this server.
    root = Path(jp_serverapp.contents_manager.root_dir)
    (root / "a.wav").write_bytes(b"RIFF")
    env = {
        key: value
        for key, value in os.environ.items()
        if key not in ("JUPYTERHUB_API_TOKEN", "JPY_API_TOKEN", "JUPYTER_TOKEN")
    }
    env["JUPYTER_SERVER_URL"] = f"http://127.0.0.1:{jp_http_port}{jp_base_url}"
    env["JUPYTER_TOKEN"] = jp_serverapp.identity_provider.token
    child = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "jupyterlab_audio_extension.cli",
            "player",
            "play",
            "a.wav",
            "--now",
            "--debug",
        ],
        cwd=REPOSITORY,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    loop = asyncio.get_running_loop()
    try:
        # blocking reads run off the loop so this server keeps serving the child
        line = await loop.run_in_executor(None, child.stdout.readline)
        assert line == b"playing 1 queue 0 paused no stopped no sink missing\n"
        if interrupt == "interrupt":
            await ticker.calls.get()
            ticker.tick()
            line = await loop.run_in_executor(None, child.stdout.readline)
            assert line == (
                b"second 1: reader 0 B, 0 B/s of 192000, longest gap 1000 ms; "
                b"tabs: none listening\n"
            )
            child.send_signal(signal.SIGINT)
            assert await loop.run_in_executor(None, child.wait) == 130
        else:
            child.stdout.close()
            await ticker.calls.get()
            ticker.tick()  # the child's next line meets the closed pipe
            assert await loop.run_in_executor(None, child.wait) == 1
        assert await loop.run_in_executor(None, child.stderr.read) == b""  # no traceback

        state = json.loads((await _player(jp_fetch, {"action": "status"})).body)
        assert [entry["id"] for entry in state["playing"]] == [1]
        assert ticker.spawn.processes[0].signals == []  # no SIGSTOP, SIGTERM or SIGKILL
    finally:
        if child.poll() is None:
            child.kill()
            child.wait()
        await _player(jp_fetch, {"action": "stop"})
        ticker.tick()  # the follow sees the file end and returns


# -- dump audio (ACC-PLAYER-141) ---------------------------------------------------------

# What the fake paplay writes into the pipe sink: the sink's idle output, then distinct
# nonzero frames.
_LEAD = bytes(4096)
_PAYLOAD = b"".join(struct.pack("<hh", 1 + i, -1 - i) for i in range(4096))


class PayloadSpawns(Spawns):
    """Spawns whose paplay writes its data into the pipe sink before it returns, as paplay
    feeds module-pipe-sink; order, when given, records each spawn."""

    def __init__(self, wfd, data, order=None):
        super().__init__()
        self._wfd = wfd
        self._data = data
        self._order = order

    def __call__(self, argv, **kwargs):
        if self._order is not None:
            self._order.append("spawn")
        os.write(self._wfd, self._data)
        return super().__call__(argv, **kwargs)


@pytest.fixture
def dumps(jp_serverapp, tmp_path, monkeypatch):
    """This server's dumps, writing under tmp_path; no tab listens unless a test adds one."""
    from jupyterlab_audio_extension import routes

    player = jp_serverapp.web_app.settings["audio_capture_player"]
    monkeypatch.setattr(player.dumps, "directory", str(tmp_path / "dumps"))
    monkeypatch.setattr(routes.SpeakerWebSocketHandler, "_listeners", set())
    return player.dumps


@pytest.fixture
def tail_gate(monkeypatch):
    """Hold every dump's tail until the test sets the returned event."""
    from jupyterlab_audio_extension import routes

    gate = asyncio.Event()

    async def tail():
        await gate.wait()

    monkeypatch.setattr(routes, "_tail", tail)
    return gate


@pytest.fixture
def no_tail(monkeypatch):
    """End every dump's tail at once."""
    from jupyterlab_audio_extension import routes

    async def tail():
        pass

    monkeypatch.setattr(routes, "_tail", tail)


def _messages_to(monkeypatch, method):
    """A queue that receives each speaker handler that ran method, after it ran."""
    from jupyterlab_audio_extension import routes

    done = asyncio.Queue()
    original = getattr(routes.SpeakerWebSocketHandler, method)

    def wrapper(self, *args):
        original(self, *args)
        done.put_nowait(self)

    monkeypatch.setattr(routes.SpeakerWebSocketHandler, method, wrapper)
    return done


async def _binary(ws, n):
    """Speaker messages until n bytes arrived; each must be binary PCM."""
    data = b""
    while len(data) < n:
        message = await ws.read_message()
        assert isinstance(message, bytes), message
        data += message
    return data


def _wav_frames(path):
    """The frames of a dump WAV, which must be s16le stereo at 48 kHz."""
    with wave.open(path, "rb") as handle:
        assert (handle.getnchannels(), handle.getsampwidth(), handle.getframerate()) == (
            2,
            2,
            48000,
        )
        return handle.readframes(handle.getnframes())


async def test_play_debug_dump_audio_prints_the_absolute_path_of_a_server_wav_holding_the_fifo_bytes_from_before_the_payload(
    jp_fetch,
    jp_serverapp,
    jp_http_port,
    jp_base_url,
    ticker,
    dumps,
    no_tail,
    speaker_path,
    monkeypatch,
):
    # ACC-PLAYER-141: the dump opens before paplay starts, so the server WAV holds every
    # byte paplay fed the pipe sink, and the report prints its absolute path. The child
    # runs the CLI of this tree against this server.
    root = Path(jp_serverapp.contents_manager.root_dir)
    (root / "a.wav").write_bytes(b"RIFF")
    player = jp_serverapp.web_app.settings["audio_capture_player"]
    wfd = _pipe_sink(speaker_path)
    order = []
    spawn = PayloadSpawns(wfd, _LEAD + _PAYLOAD, order)
    monkeypatch.setattr(player, "_spawn", spawn)
    begin, tap = dumps.begin, dumps._tap
    dumped, tapped = threading.Event(), []

    def recording_begin(*args):
        order.append("begin")
        begin(*args)

    def counting_tap(data):
        tap(data)
        tapped.append(len(data))
        if sum(tapped) >= len(_LEAD + _PAYLOAD):
            dumped.set()

    monkeypatch.setattr(dumps, "begin", recording_begin)
    monkeypatch.setattr(dumps, "_tap", counting_tap)
    env = {
        key: value
        for key, value in os.environ.items()
        if key not in ("JUPYTERHUB_API_TOKEN", "JPY_API_TOKEN", "JUPYTER_TOKEN")
    }
    env["JUPYTER_SERVER_URL"] = f"http://127.0.0.1:{jp_http_port}{jp_base_url}"
    env["JUPYTER_TOKEN"] = jp_serverapp.identity_provider.token
    child = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "jupyterlab_audio_extension.cli",
            "player",
            "play",
            "a.wav",
            "--debug",
            "--dump-audio",
        ],
        cwd=REPOSITORY,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    loop = asyncio.get_running_loop()
    try:
        # blocking reads run off the loop so this server keeps serving the child
        line = await loop.run_in_executor(None, child.stdout.readline)
        assert line == b"playing 1 queue 0 paused no stopped no sink ready\n"
        await loop.run_in_executor(None, dumped.wait)  # the reader dumped what paplay wrote
        await ticker.calls.get()
        spawn.processes[0].finish(0)
        _join(player, 1)  # paplay exited: the dump ends
        ticker.tick()  # the sample that sees a's end
        out, err = await loop.run_in_executor(None, child.communicate)
        assert child.returncode == 0, err

        assert order == ["begin", "spawn"]
        lines = out.decode().splitlines()
        wav = lines[-2].removeprefix("dump play 1 server: ")
        assert lines[-3:] == [
            f"dump play 1: {os.path.realpath(root / 'a.wav')}",
            f"dump play 1 server: {wav}",
            "dump play 1 tabs: none listening",
        ]
        assert os.path.isabs(wav) and os.path.dirname(wav) == dumps.directory
        assert _wav_frames(wav) == _LEAD + _PAYLOAD
    finally:
        if child.poll() is None:
            child.kill()
            child.wait()
        os.close(wfd)


async def test_an_armed_capture_dumps_a_python_player_play_and_writes_the_tab_wav_from_its_binary_frames(
    jp_fetch, jp_ws_fetch, jp_serverapp, dumps, tail_gate, speaker_path, monkeypatch
):
    # ACC-PLAYER-141: armed, a Player.play call from Python, as the dictation extension
    # makes in a thread, is dumped: the server WAV holds what paplay fed the pipe sink, and
    # the listening tab records from a text message that comes before any PCM of the play
    # until one that comes after the tail.
    root = Path(jp_serverapp.contents_manager.root_dir)
    (root / "a.wav").write_bytes(b"RIFF")
    player = jp_serverapp.web_app.settings["audio_capture_player"]
    reader = jp_serverapp.web_app.settings["audio_capture_speaker"]
    wfd = _pipe_sink(speaker_path)
    spawn = PayloadSpawns(wfd, _LEAD + _PAYLOAD)
    monkeypatch.setattr(player, "_spawn", spawn)
    received = _messages_to(monkeypatch, "on_message")
    during = b"".join(struct.pack("<hh", 7 + i, 9 + i) for i in range(256))
    after = b"".join(struct.pack("<hh", -7 - i, 5) for i in range(128))
    loop = asyncio.get_running_loop()
    try:
        armed = json.loads((await _player(jp_fetch, {"action": "status", "dump_audio": True})).body)
        assert armed["dump_audio"] == dumps.directory
        ws = await jp_ws_fetch("jupyterlab-audio-extension", "speaker")
        await loop.run_in_executor(None, player.play, "a.wav")

        first = await ws.read_message()
        assert isinstance(first, str) and json.loads(first) == {"record": True}
        assert await _binary(ws, len(_LEAD + _PAYLOAD)) == _LEAD + _PAYLOAD
        await ws.write_message(during, binary=True)
        await received.get()
        spawn.processes[0].finish(0)
        _join(player, 1)  # paplay exited; the tail holds the dump open
        await ws.write_message(after, binary=True)
        await received.get()
        tail_gate.set()
        last = await ws.read_message()  # sent once every WAV of the play is closed
        assert isinstance(last, str) and json.loads(last) == {"record": False}

        debug = json.loads(
            (await _player(jp_fetch, {"action": "status", "debug": True})).body
        )["debug"]
        [entry] = debug["dumps"]
        assert entry["tabs"] and entry["server"]
        assert entry == {
            "id": 1,
            "path": os.path.realpath(root / "a.wav"),
            "server": entry["server"],
            "tabs": [entry["tabs"][0]],
            "error": None,
        }
        for path in (entry["server"], entry["tabs"][0]):
            assert os.path.isabs(path) and os.path.dirname(path) == dumps.directory
        assert _wav_frames(entry["server"]) == _LEAD + _PAYLOAD
        assert _wav_frames(entry["tabs"][0]) == during + after
        assert reader.tap is None

        disarmed = json.loads(
            (await _player(jp_fetch, {"action": "status", "dump_audio": False})).body
        )
        assert "dump_audio" not in disarmed
    finally:
        os.close(wfd)


@pytest.mark.parametrize("case", ["no flag", "disarmed"])
async def test_without_a_dump_nothing_is_written_and_the_tab_gets_no_record_message(
    jp_fetch, jp_ws_fetch, jp_serverapp, ticker, dumps, speaker_path, monkeypatch, case
):
    # ACC-PLAYER-141: a play without --dump-audio, or one after the capture was disarmed,
    # writes no file, sets no tap and sends the tab nothing but PCM; the answers keep
    # their keys.
    root = Path(jp_serverapp.contents_manager.root_dir)
    (root / "a.wav").write_bytes(b"RIFF")
    player = jp_serverapp.web_app.settings["audio_capture_player"]
    reader = jp_serverapp.web_app.settings["audio_capture_speaker"]
    wfd = _pipe_sink(speaker_path)
    spawn = PayloadSpawns(wfd, _LEAD + _PAYLOAD)
    monkeypatch.setattr(player, "_spawn", spawn)
    loop = asyncio.get_running_loop()
    try:
        ws = await jp_ws_fetch("jupyterlab-audio-extension", "speaker")
        if case == "no flag":
            task = asyncio.ensure_future(
                _player(jp_fetch, {"action": "play", "path": "a.wav", "debug": True})
            )
            assert await _binary(ws, len(_LEAD + _PAYLOAD)) == _LEAD + _PAYLOAD
            await ticker.calls.get()
            spawn.processes[0].finish(0)
            _join(player, 1)
            ticker.tick()
            assert "dumps" not in json.loads((await task).body)["debug"]
        else:
            armed = {"action": "status", "dump_audio": True}
            assert "dump_audio" in json.loads((await _player(jp_fetch, armed)).body)
            disarmed = {"action": "status", "dump_audio": False}
            assert "dump_audio" not in json.loads((await _player(jp_fetch, disarmed)).body)
            await loop.run_in_executor(None, player.play, "a.wav")
            assert await _binary(ws, len(_LEAD + _PAYLOAD)) == _LEAD + _PAYLOAD
            spawn.processes[0].finish(0)
            _join(player, 1)

        assert not os.path.exists(dumps.directory)
        assert reader.tap is None
        plain = json.loads((await _player(jp_fetch, {"action": "status"})).body)
        assert list(plain) == ["paused", "stopped", "playing", "queue", "sink", "capture"]
        debug = json.loads(
            (await _player(jp_fetch, {"action": "status", "debug": True})).body
        )["debug"]
        assert "dumps" not in debug
    finally:
        os.close(wfd)


async def test_a_tab_that_connects_during_a_dump_is_not_recorded_and_one_that_leaves_keeps_its_wav(
    jp_fetch, jp_ws_fetch, jp_serverapp, dumps, tail_gate, speaker_path, monkeypatch
):
    # ACC-PLAYER-141: a tab that connects during a dump missed its start, so it is not
    # recorded for it; a tab that leaves keeps the WAV of what it played.
    from jupyterlab_audio_extension.routes import SpeakerWebSocketHandler

    root = Path(jp_serverapp.contents_manager.root_dir)
    (root / "a.wav").write_bytes(b"RIFF")
    player = jp_serverapp.web_app.settings["audio_capture_player"]
    wfd = _pipe_sink(speaker_path)
    spawn = PayloadSpawns(wfd, _LEAD)
    monkeypatch.setattr(player, "_spawn", spawn)
    received = _messages_to(monkeypatch, "on_message")
    closed = _messages_to(monkeypatch, "on_close")
    played = b"".join(struct.pack("<hh", 3 + i, -3 - i) for i in range(256))
    loop = asyncio.get_running_loop()
    try:
        await _player(jp_fetch, {"action": "status", "dump_audio": True})
        first = await jp_ws_fetch("jupyterlab-audio-extension", "speaker")
        [first_handler] = SpeakerWebSocketHandler._listeners
        await loop.run_in_executor(None, player.play, "a.wav")
        assert json.loads(await first.read_message()) == {"record": True}
        assert await _binary(first, len(_LEAD)) == _LEAD

        later = await jp_ws_fetch("jupyterlab-audio-extension", "speaker")
        [later_handler] = SpeakerWebSocketHandler._listeners - {first_handler}
        os.write(wfd, _PAYLOAD)
        assert await _binary(later, len(_PAYLOAD)) == _PAYLOAD
        await first.write_message(played, binary=True)
        assert await received.get() is first_handler
        first.close()
        assert await closed.get() is first_handler

        spawn.processes[0].finish(0)
        _join(player, 1)
        tail_gate.set()
        entry = await dumps.wait(1)

        [path] = entry["tabs"]
        assert path.endswith("-play1-tab0.wav")
        assert _wav_frames(path) == played
        assert later_handler._wavs == {}
    finally:
        os.close(wfd)


async def test_a_dump_that_cannot_be_written_says_why_and_the_file_still_plays(
    jp_fetch, jp_ws_fetch, jp_serverapp, ticker, dumps, no_tail, speaker_path, tmp_path, monkeypatch
):
    # ACC-PLAYER-141: a dump directory that cannot be created names the reason in the
    # report; the file plays as without a dump.
    root = Path(jp_serverapp.contents_manager.root_dir)
    (root / "a.wav").write_bytes(b"RIFF")
    (tmp_path / "file").write_bytes(b"")
    directory = str(tmp_path / "file" / "dumps")
    monkeypatch.setattr(dumps, "directory", directory)
    player = jp_serverapp.web_app.settings["audio_capture_player"]
    wfd = _pipe_sink(speaker_path)
    spawn = PayloadSpawns(wfd, _LEAD + _PAYLOAD)
    monkeypatch.setattr(player, "_spawn", spawn)
    try:
        ws = await jp_ws_fetch("jupyterlab-audio-extension", "speaker")
        body = {"action": "play", "path": "a.wav", "debug": True, "dump_audio": True}
        task = asyncio.ensure_future(_player(jp_fetch, body))
        # the tab gets the payload and no record message
        assert await _binary(ws, len(_LEAD + _PAYLOAD)) == _LEAD + _PAYLOAD
        await ticker.calls.get()
        spawn.processes[0].finish(0)
        _join(player, 1)
        ticker.tick()
        answer = json.loads((await task).body)

        assert answer["debug"]["dumps"] == [
            {
                "id": 1,
                "path": os.path.realpath(root / "a.wav"),
                "server": None,
                "tabs": [],
                "error": f"cannot write {directory}: Not a directory",
            }
        ]
        assert len(spawn.processes) == 1
    finally:
        os.close(wfd)


class _RecordingListener:
    """A listening tab for _Dumps: it reports no sample rate and records each _record."""

    _tab = None

    def __init__(self):
        self.recorded = []

    def _record(self, play_id, wav, entry):
        self.recorded.append((play_id, wav, entry))


def test_a_dump_begun_off_the_loop_records_a_tab_the_loop_reaches_at_once(tmp_path, monkeypatch):
    # ACC-PLAYER-141: begin() runs on a player thread and the IOLoop may run the tab
    # recording before begin() returns; this loop runs each callback inside add_callback,
    # so the dump's entry must exist before the recording is scheduled.
    from jupyterlab_audio_extension import routes

    listener = _RecordingListener()
    monkeypatch.setattr(routes.SpeakerWebSocketHandler, "_listeners", {listener})
    loop = SimpleNamespace(add_callback=lambda callback, *args: callback(*args))
    dumps = routes._Dumps(SimpleNamespace(tap=None), loop)
    dumps.directory = str(tmp_path)

    dumps.begin(1, "a.wav", True)

    [(play_id, wav, entry)] = listener.recorded
    routes._close(wav, entry)
    routes._close(*dumps._server[1])
    assert play_id == 1 and entry is dumps._entries[1]
    [path] = entry["tabs"]
    assert path.endswith("-play1-tab0.wav") and os.path.dirname(path) == str(tmp_path)


async def test_after_a_disarm_no_debug_report_lists_the_dumps_written_while_armed(
    jp_fetch, jp_serverapp, ticker, dumps, no_tail
):
    # ACC-PLAYER-141: the latest dumps are listed only while the capture is armed; after a
    # disarm, a status --debug answer and a play --debug answer carry no dumps key.
    root = Path(jp_serverapp.contents_manager.root_dir)
    (root / "a.wav").write_bytes(b"RIFF")
    player = jp_serverapp.web_app.settings["audio_capture_player"]
    loop = asyncio.get_running_loop()
    await _player(jp_fetch, {"action": "status", "dump_audio": True})
    await loop.run_in_executor(None, player.play, "a.wav")
    ticker.spawn.processes[0].finish(0)
    _join(player, 1)
    assert (await dumps.wait(1))["server"]
    await _player(jp_fetch, {"action": "status", "dump_audio": False})

    status = json.loads((await _player(jp_fetch, {"action": "status", "debug": True})).body)
    assert "dumps" not in status["debug"]
    task = asyncio.ensure_future(
        _player(jp_fetch, {"action": "play", "path": "a.wav", "debug": True})
    )
    await ticker.calls.get()  # the play started and its follow waits for a second
    ticker.spawn.processes[1].finish(0)
    _join(player, 2)
    ticker.tick()  # the sample that sees the end
    assert "dumps" not in json.loads((await task).body)["debug"]


async def test_an_armed_debug_play_without_dump_audio_reports_only_its_own_dump(
    jp_fetch, jp_serverapp, ticker, dumps, tail_gate
):
    # ACC-PLAYER-141: while armed, a play --debug without dump_audio is dumped, and its
    # report lists only its own dump, not the dumps written before it.
    root = Path(jp_serverapp.contents_manager.root_dir)
    (root / "a.wav").write_bytes(b"RIFF")
    player = jp_serverapp.web_app.settings["audio_capture_player"]
    loop = asyncio.get_running_loop()
    await _player(jp_fetch, {"action": "status", "dump_audio": True})
    await loop.run_in_executor(None, player.play, "a.wav")
    ticker.spawn.processes[0].finish(0)
    _join(player, 1)
    tail_gate.set()
    assert (await dumps.wait(1))["server"]
    tail_gate.clear()

    task = asyncio.ensure_future(
        _player(jp_fetch, {"action": "play", "path": "a.wav", "debug": True})
    )
    await ticker.calls.get()  # the play started and its follow waits for a second
    ticker.spawn.processes[1].finish(0)
    _join(player, 2)
    ticker.tick()  # the sample that sees the end
    tail_gate.set()
    answer = json.loads((await task).body)
    assert answer["debug"]["dumps"] == [await dumps.wait(2)]


@pytest.mark.parametrize("case", ["armed after it started", "queued then cleared"])
async def test_an_armed_debug_play_with_no_dump_of_its_own_lists_no_dumps(
    jp_fetch, jp_serverapp, ticker, dumps, no_tail, case
):
    # DEF-PLAYER-44: a play --debug that has no dump of its own, because it started while
    # disarmed or a clear removed it from the queue, lists no dumps while armed; status
    # --debug still lists the latest dumps while armed.
    root = Path(jp_serverapp.contents_manager.root_dir)
    for name in ("a.wav", "b.wav", "c.wav"):
        (root / name).write_bytes(b"RIFF")
    player = jp_serverapp.web_app.settings["audio_capture_player"]
    loop = asyncio.get_running_loop()
    await _player(jp_fetch, {"action": "status", "dump_audio": True})
    await loop.run_in_executor(None, player.play, "a.wav")
    ticker.spawn.processes[0].finish(0)
    _join(player, 1)
    assert (await dumps.wait(1))["server"]

    if case == "armed after it started":
        await _player(jp_fetch, {"action": "status", "dump_audio": False})
        task = asyncio.ensure_future(
            _player(jp_fetch, {"action": "play", "path": "a.wav", "debug": True})
        )
        await ticker.calls.get()  # play 2 started undumped and its follow waits for a second
        await _player(jp_fetch, {"action": "status", "dump_audio": True})
        ticker.spawn.processes[1].finish(0)
        _join(player, 2)
    else:
        await loop.run_in_executor(None, player.play, "c.wav")  # play 2 keeps playing
        task = asyncio.ensure_future(
            _player(jp_fetch, {"action": "play", "path": "b.wav", "debug": True})
        )
        await ticker.calls.get()  # play 3 is queued and its follow waits for a second
        await _player(jp_fetch, {"action": "clear"})
    ticker.tick()  # the sample that sees the play end or leave the queue
    answer = json.loads((await task).body)

    assert "dumps" not in answer["debug"]
    status = json.loads((await _player(jp_fetch, {"action": "status", "debug": True})).body)
    assert [d["id"] for d in status["debug"]["dumps"]] == [1]

_CLEAN = {
    "reader": {
        "lock": "held",
        "holder": 1,
        "other_readers": [],
        "window_s": 5.0,
        "bytes": 960000,
        "rate": 192000,
        "longest_gap_ms": 30,
        "no_reads_s": None,
        "silent_s": None,
    },
    "listeners": [
        {
            "dropped_bytes": 0,
            "backlog_peak": 8184,
            "tab": {
                "underruns": 0,
                "skips": 0,
                "refills": 0,
                "interruptions": 0,
                "sampleRate": 48000,
            },
        }
    ],
}


def _set(path, value):
    def change(report):
        *keys, last = path
        target = report
        for key in keys:
            target = target[key]
        target[last] = value

    return change


# A window since the last play or resume with no read yet.
_UNREAD = [_set(("reader", key), None) for key in ("window_s", "bytes", "rate", "longest_gap_ms")]


@pytest.mark.parametrize(
    "sink, changes, verdict",
    [
        ("missing", [], "sink: the speaker FIFO is missing"),
        ("off", [], "sink: the speaker FIFO is off"),
        (
            "ready",
            [_set(("reader", "lock"), "refused"), _set(("reader", "holder"), 7)],
            "reader: this server does not read speaker.fifo; pid 7 holds the lock",
        ),
        (
            "ready",
            [_set(("reader", "lock"), "waiting"), _set(("reader", "holder"), None)],
            "reader: this server has not taken the speaker lock yet",
        ),
        (
            "ready",
            # two failing hops: the reader comes before the server
            [
                _set(("reader", "other_readers"), [{"pid": 9, "cmd": "python -m jupyter lab"}]),
                _set(("listeners", 0, "dropped_bytes"), 4092),
            ],
            "reader: second reader on speaker.fifo: pid 9 (python -m jupyter lab)",
        ),
        (
            "ready",
            [_set(("reader", "rate"), 136000), _set(("reader", "longest_gap_ms"), 120)],
            "reader: 136000 B/s of 192000 B/s, longest gap 120 ms",
        ),
        (
            "ready",
            [_set(("reader", "rate"), 190000), _set(("reader", "longest_gap_ms"), 400)],
            "reader: 190000 B/s of 192000 B/s, longest gap 400 ms; the pipe sink dropped audio",
        ),
        (
            "ready",
            # DEF-PLAYER-42: a gap that fills the 64 KiB pipe drops audio at any window rate
            [_set(("reader", "rate"), 190392), _set(("reader", "longest_gap_ms"), 421)],
            "reader: 190392 B/s of 192000 B/s, longest gap 421 ms; the pipe sink dropped audio",
        ),
        (
            "ready",
            # DEF-PLAYER-42: also in a window too short to judge the rate
            [_set(("reader", "window_s"), 0.5), _set(("reader", "longest_gap_ms"), 400)],
            "reader: 192000 B/s of 192000 B/s, longest gap 400 ms; the pipe sink dropped audio",
        ),
        # the 64 KiB pipe holds 341 ms
        ("ready", [_set(("reader", "longest_gap_ms"), 341)], "no failing hop"),
        ("ready", [_set(("listeners",), [])], "tab: no tab listens on /speaker"),
        (
            "ready",
            [_set(("listeners", 0, "dropped_bytes"), 4092)],
            "server: dropped 4092 B for tab 0, backlog peak 8184 B of 96000",
        ),
        (
            "ready",
            [_set(("listeners", 0, "tab", "sampleRate"), 44100)],
            "tab 0: audio sample rate 44100, not 48000",
        ),
        (
            "ready",
            [
                _set(("listeners", 0, "tab", "interruptions"), 2),
                _set(("listeners", 0, "tab", "underruns"), 2),
                _set(("listeners", 0, "tab", "refills"), 2),
            ],
            "ring of tab 0: 2 interruptions (underruns 2, refills 2)",
        ),
        (
            "ready",
            [_set(("listeners", 0, "tab", "skips"), 3)],
            "ring of tab 0: 3 overflow skips",
        ),
        ("ready", [_set(("listeners", 0, "tab"), None)], "no failing hop"),
        ("ready", [], "no failing hop"),
        (
            "ready",
            [_set(("reader", "window_s"), 0.2), _set(("reader", "rate"), 136000)],
            "reader window 0.2 s is too short to judge (under 1 s); "
            "after the reader: no failing hop",
        ),
        (
            "ready",
            _UNREAD,
            "no reader window to judge: no play or resume yet; after the reader: no failing hop",
        ),
        (
            "ready",
            [*_UNREAD, _set(("reader", "no_reads_s"), 1.5)],
            "reader: no reads for 1.5 s since the last play or resume",
        ),
        (
            "ready",
            # judged at exactly 1 s
            [*_UNREAD, _set(("reader", "no_reads_s"), 1.0)],
            "reader: no reads for 1.0 s since the last play or resume",
        ),
        (
            "ready",
            [*_UNREAD, _set(("reader", "no_reads_s"), 0.5)],
            "reader window 0.5 s is too short to judge (under 1 s); "
            "after the reader: no failing hop",
        ),
        (
            "ready",
            # a healthy window, then a trailing silence after the last read
            [_set(("reader", "silent_s"), 60.0)],
            "reader: no reads for 60.0 s since the last read",
        ),
        (
            "ready",
            [
                _set(("reader", "silent_s"), 0.5),
                _set(("reader", "window_s"), 0.2),
                _set(("reader", "rate"), 136000),
            ],
            "reader window 0.2 s is too short to judge (under 1 s); "
            "after the reader: no failing hop",
        ),
        (
            "missing",
            [*_UNREAD, _set(("reader", "no_reads_s"), 1.5)],
            "sink: the speaker FIFO is missing",
        ),
        (
            "ready",
            [_set(("reader", "window_s"), 0.2), _set(("listeners", 0, "dropped_bytes"), 4092)],
            "reader window 0.2 s is too short to judge (under 1 s); "
            "after the reader: server: dropped 4092 B for tab 0, backlog peak 8184 B of 96000",
        ),
        (
            "ready",
            # judged at exactly 1 s
            [
                _set(("reader", "window_s"), 1.0),
                _set(("reader", "rate"), 136000),
                _set(("reader", "longest_gap_ms"), 120),
            ],
            "reader: 136000 B/s of 192000 B/s, longest gap 120 ms",
        ),
        # no note before the reader checks
        ("missing", [_set(("reader", "window_s"), 0.2)], "sink: the speaker FIFO is missing"),
    ],
)
def test_the_debug_verdict_names_the_first_failing_hop(sink, changes, verdict):
    from jupyterlab_audio_extension.routes import _verdict

    report = copy.deepcopy(_CLEAN)
    for change in changes:
        change(report)
    assert _verdict({"state": sink}, report, playing=True) == verdict


def test_a_paused_player_is_not_named_as_a_silent_reader():
    # ACC-PLAYER-139: a paused player explains the trailing silence, so it is not a failure.
    from jupyterlab_audio_extension.routes import _verdict

    report = copy.deepcopy(_CLEAN)
    report["reader"]["silent_s"] = 60.0
    assert _verdict({"state": "ready"}, report, paused=True, playing=True) == "no failing hop"


def test_an_idle_player_after_a_play_is_not_named_as_a_silent_reader():
    # ACC-PLAYER-139: once a play ends, the trailing silence is expected, so the reader
    # is not named; status --debug after a finished play reports no failing hop.
    from jupyterlab_audio_extension.routes import _verdict

    report = copy.deepcopy(_CLEAN)
    report["reader"]["silent_s"] = 60.0
    assert _verdict({"state": "ready"}, report, playing=False) == "no failing hop"


async def test_a_play_no_tab_hears_is_refused_with_what_to_do_and_force_plays_anyway(
    jp_fetch, jp_serverapp, monkeypatch
):
    # ACC-PLAYER-142: with no tab on /speaker a play is refused, from the route and from
    # Python, with what to do and before anything changes; force plays anyway.
    from jupyterlab_audio_extension import routes

    player = jp_serverapp.web_app.settings["audio_capture_player"]
    spawn = Spawns()
    monkeypatch.setattr(player, "_spawn", spawn)
    monkeypatch.setattr(routes.SpeakerWebSocketHandler, "_listeners", set())
    root = Path(jp_serverapp.contents_manager.root_dir)
    for name in ("a.wav", "b.wav"):
        (root / name).write_bytes(b"RIFF")
    message = (
        "Cannot play a.wav: no JupyterLab tab is open to hear it; open JupyterLab in a "
        "browser tab, or add --force (force: true) to play anyway"
    )
    loop = asyncio.get_running_loop()

    with pytest.raises(tornado.httpclient.HTTPClientError) as refused:
        await _player(jp_fetch, {"action": "play", "path": "a.wav"})
    assert refused.value.code == 400
    assert _player_message(refused) == message
    with pytest.raises(ValueError) as raised:
        await loop.run_in_executor(None, player.play, "a.wav")
    assert str(raised.value) == message
    assert _player_state(await _player(jp_fetch, {"action": "status"})) == EMPTY_PLAYER
    assert spawn.processes == []
    assert player.debug()["events"] == []

    response = await _player(jp_fetch, {"action": "play", "path": "a.wav", "force": True})
    assert response.code == 200
    assert [entry["id"] for entry in _player_state(response)["playing"]] == [1]
    state = await loop.run_in_executor(None, lambda: player.play("b.wav", force=True))
    assert [entry["id"] for entry in state["queue"]] == [2]


# A tab's ring report on /speaker; each case adds its running key or leaves it out.
_TAB_REPORT = {"underruns": 0, "skips": 0, "refills": 0, "playing": False, "sampleRate": 48000}


@pytest.mark.parametrize(
    "reports, refused",
    [
        ([{"running": False}], True),
        ([None], False),  # no report yet
        ([{}], False),  # no running key: a tab on the previous frontend build
        ([{"running": True}], False),
        ([{"running": False}, {"running": True}], False),
    ],
)
async def test_a_play_is_refused_only_when_every_tab_reports_its_sound_not_running(
    jp_fetch, jp_ws_fetch, jp_serverapp, monkeypatch, reports, refused
):
    # ACC-PLAYER-142: a tab that has not said whether its sound runs counts as able to play,
    # so a play is refused only when every tab on /speaker reports its sound not running.
    from jupyterlab_audio_extension import routes

    player = jp_serverapp.web_app.settings["audio_capture_player"]
    spawn = Spawns()
    monkeypatch.setattr(player, "_spawn", spawn)
    monkeypatch.setattr(routes.SpeakerWebSocketHandler, "_listeners", set())
    received = _messages_to(monkeypatch, "on_message")
    (Path(jp_serverapp.contents_manager.root_dir) / "a.wav").write_bytes(b"RIFF")
    sockets = []
    try:
        for report in reports:
            ws = await jp_ws_fetch("jupyterlab-audio-extension", "speaker")
            sockets.append(ws)
            if report is not None:
                await ws.write_message(json.dumps({**_TAB_REPORT, **report}))
                await received.get()  # the handler kept the report
        if refused:
            with pytest.raises(tornado.httpclient.HTTPClientError) as answer:
                await _player(jp_fetch, {"action": "play", "path": "a.wav"})
            assert answer.value.code == 400
            assert _player_message(answer) == (
                "Cannot play a.wav: no open JupyterLab tab can play sound yet, because the "
                "browser blocks sound until you click or press a key in the tab; click in "
                "JupyterLab outside any embedded frame (for example a notebook output), or add "
                "--force (force: true) to play anyway"
            )
            assert _player_state(await _player(jp_fetch, {"action": "status"})) == EMPTY_PLAYER
            assert spawn.processes == []
        else:
            response = await _player(jp_fetch, {"action": "play", "path": "a.wav"})
            assert response.code == 200
            assert [entry["id"] for entry in _player_state(response)["playing"]] == [1]
    finally:
        for ws in sockets:
            ws.close()


async def test_a_refused_play_leaves_the_debug_window_of_the_last_accepted_play(
    jp_fetch, jp_serverapp, speaker_path, monkeypatch
):
    # DEF-PLAYER-45: a play refused by the start gate, for a missing file, for a path outside
    # the root or for a bad mode leaves the debug window of the reader and of each listener
    # where the last accepted play started it; the next accepted play restarts it.
    from jupyterlab_audio_extension.routes import SpeakerWebSocketHandler

    wfd = _pipe_sink(speaker_path)
    listener = SpeakerWebSocketHandler.__new__(SpeakerWebSocketHandler)
    listener._pending = 0
    monkeypatch.setattr(SpeakerWebSocketHandler, "_listeners", {listener})
    settings = jp_serverapp.web_app.settings
    monkeypatch.setattr(settings["audio_capture_player"], "_spawn", Spawns())
    reader = settings["audio_capture_speaker"]
    clock = Clock()
    monkeypatch.setattr(reader, "_clock", clock)
    (Path(jp_serverapp.contents_manager.root_dir) / "a.wav").write_bytes(b"RIFF")

    async def refused(body):
        with pytest.raises(tornado.httpclient.HTTPClientError) as answer:
            await _player(jp_fetch, body)
        assert answer.value.code == 400

    try:
        # The tab has not reported its sound, so it can hear: the play marks at clock 100.0.
        await _player(jp_fetch, {"action": "play", "path": "a.wav"})
        listener._dropped = 4092
        listener._tab = {**_TAB_REPORT, "running": False}
        clock.advance(1.5)

        await refused({"action": "play", "path": "a.wav"})  # no tab can play sound yet
        SpeakerWebSocketHandler._listeners.discard(listener)
        await refused({"action": "play", "path": "a.wav"})  # no tab is open
        SpeakerWebSocketHandler._listeners.add(listener)
        await refused({"action": "play", "path": "missing.wav", "force": True})
        await refused({"action": "play", "path": "../../outside.wav", "force": True})
        await refused({"action": "play", "path": "a.wav", "mode": "later", "force": True})
        debug = await _debug_report(jp_fetch)

        assert debug["reader"]["no_reads_s"] == 1.5
        assert debug["listeners"][0]["dropped_bytes"] == 4092
        assert debug["verdict"] == "reader: no reads for 1.5 s since the last play or resume"

        await _player(jp_fetch, {"action": "play", "path": "a.wav", "force": True})  # queued
        debug = await _debug_report(jp_fetch)

        assert debug["reader"]["no_reads_s"] == 0.0
        assert debug["listeners"][0]["dropped_bytes"] == 0
    finally:
        os.close(wfd)


async def test_player_status_reports_where_captured_audio_is_delivered(
    jp_fetch, voice_sink_path
):
    # ACC-CTRL-100: the settings panel reads the capture FIFO path from the player state.
    response = await _player(jp_fetch, {"action": "status"})
    assert json.loads(response.body)["capture"] == voice_sink_path


async def test_player_status_reports_a_missing_speaker_fifo(jp_fetch, speaker_path):
    # ACC-PLAYER-80: an absent speaker FIFO with no stop marker reads missing.
    response = await _player(jp_fetch, {"action": "status"})
    assert json.loads(response.body)["sink"] == {"state": "missing"}


async def test_player_status_reports_a_ready_speaker_fifo(jp_fetch, speaker_path):
    # ACC-PLAYER-80: module-pipe-sink created the FIFO, so the sink is ready.
    os.mkfifo(speaker_path)
    response = await _player(jp_fetch, {"action": "status"})
    assert json.loads(response.body)["sink"] == {"state": "ready"}


async def test_player_status_reports_a_speaker_path_that_is_not_a_fifo(jp_fetch, speaker_path):
    with open(speaker_path, "wb"):
        pass
    response = await _player(jp_fetch, {"action": "status"})
    assert json.loads(response.body)["sink"] == {"state": "missing"}


async def test_player_status_lets_a_stop_marker_win_over_a_stale_speaker_fifo(
    jp_fetch, speaker_path
):
    # ACC-PLAYER-80: a killed daemon can leave its FIFO behind; the stop marker still reads off.
    from jupyterlab_audio_extension.speaker import STOP_MARKER_NAME

    os.mkfifo(speaker_path)
    with open(os.path.join(os.path.dirname(speaker_path), STOP_MARKER_NAME), "w"):
        pass
    response = await _player(jp_fetch, {"action": "status"})
    assert json.loads(response.body)["sink"] == {"state": "off"}


async def test_player_route_names_an_unknown_action_and_changes_nothing(jp_fetch):
    with pytest.raises(tornado.httpclient.HTTPClientError) as refused:
        await _player(jp_fetch, {"action": "explode"})
    assert refused.value.code == 400
    assert "explode" in _player_message(refused)
    response = await _player(jp_fetch, {"action": "status"})
    assert _player_state(response) == EMPTY_PLAYER


async def test_player_route_names_a_missing_path(jp_fetch):
    with pytest.raises(tornado.httpclient.HTTPClientError) as refused:
        await _player(jp_fetch, {"action": "play"})
    assert refused.value.code == 400
    assert "path" in _player_message(refused)


async def test_player_route_refuses_a_path_outside_the_root(jp_fetch):
    path = "../../outside.wav"
    with pytest.raises(tornado.httpclient.HTTPClientError) as refused:
        await _player(jp_fetch, {"action": "play", "path": path})
    assert refused.value.code == 400
    assert path in _player_message(refused)


async def test_player_route_names_a_missing_file(jp_fetch):
    with pytest.raises(tornado.httpclient.HTTPClientError) as refused:
        await _player(jp_fetch, {"action": "play", "path": "missing.wav"})
    assert refused.value.code == 400
    assert "missing.wav" in _player_message(refused)


async def test_player_route_refuses_a_file_that_does_not_decode(
    jp_fetch, jp_serverapp, pulse_server
):
    # ACC-PLAYER-61: paplay's failure reaches the caller as a 400 that names the file, and
    # the player state does not change.
    root = Path(jp_serverapp.contents_manager.root_dir)
    (root / "not-audio.wav").write_bytes(b"not audio")
    with pytest.raises(tornado.httpclient.HTTPClientError) as refused:
        await _player(jp_fetch, {"action": "play", "path": "not-audio.wav", "force": True})
    assert refused.value.code == 400
    assert "not-audio.wav" in _player_message(refused)
    response = await _player(jp_fetch, {"action": "status"})
    assert _player_state(response) == EMPTY_PLAYER


def _player_pids(root):
    """Live paplay processes this server's player started: same client name and file root."""
    marker = str(root).encode()
    pids = []
    for entry in os.listdir("/proc"):
        if not entry.isdigit():
            continue
        try:
            with open(f"/proc/{entry}/cmdline", "rb") as handle:
                argv = handle.read().split(b"\0")
        except OSError:
            continue
        if (
            argv
            and argv[0].endswith(b"paplay")
            and b"--client-name=audio-player" in argv
            and any(argument.startswith(marker) for argument in argv)
        ):
            pids.append(int(entry))
    return pids


async def test_a_second_load_stops_the_previous_players_paplay(
    jp_serverapp, jp_fetch, soft_reload, pulse_server
):
    # ACC-PLAYER-62: after a soft reload exactly one player exists and no player process
    # from the previous load remains.
    root = Path(jp_serverapp.contents_manager.root_dir)
    _tone_wav(root / "reload-tone.wav")
    await _player(jp_fetch, {"action": "play", "path": "reload-tone.wav", "force": True})
    assert _player_pids(root)
    previous = jp_serverapp.web_app.settings["audio_capture_player"]

    await soft_reload()

    # The reload closed the old player; each monitor thread ends on its process's exit.
    for record in previous._records:
        if record.thread is not None:
            record.thread.join()
    assert _player_pids(root) == []


# -- reload and unload -----------------------------------------------------------------

PACKAGE = "jupyterlab_audio_extension"


@pytest.fixture
def soft_reload(jp_serverapp):
    """Load the extension again the way galaxalab_utils.soft_reload does: forget its
    modules and manager entries, add, link, load and start it through the live
    ExtensionManager, then move the new routes in front of the old ones."""
    saved = {name: module for name, module in sys.modules.items() if name.split(".")[0] == PACKAGE}

    async def reload():
        manager = jp_serverapp.extension_manager
        routers = [jp_serverapp.web_app.default_router, jp_serverapp.web_app.wildcard_router]
        known = [{id(rule) for rule in router.rules} for router in routers]
        for name in [name for name in sys.modules if name.split(".")[0] == PACKAGE]:
            del sys.modules[name]
        manager.extensions.pop(PACKAGE, None)
        manager.linked_extensions.pop(PACKAGE, None)
        jp_serverapp.reraise_server_extension_failures = True
        assert manager.add_extension(PACKAGE, enabled=True)
        manager.link_extension(PACKAGE)
        manager.load_extension(PACKAGE)
        await manager.start_extension(PACKAGE)
        for router, old in zip(routers, known):
            router.rules[:] = [rule for rule in router.rules if id(rule) not in old] + [
                rule for rule in router.rules if id(rule) in old
            ]

    yield reload
    sys.modules.update(saved)  # later tests keep the modules they imported


def _alive(name):
    return sum(thread.name == name for thread in threading.enumerate())


def _descriptors_on(*paths):
    """Descriptors this process holds open on the given paths."""
    held = set()
    for fd in os.listdir("/proc/self/fd"):
        try:
            if os.readlink(f"/proc/self/fd/{fd}") in paths:
                held.add(int(fd))
        except OSError:
            pass  # closed after listdir
    return held


async def test_a_second_load_replaces_the_sink_and_the_speaker_reader(
    jp_serverapp, jp_ws_fetch, soft_reload, voice_sink_path, speaker_path
):
    settings = jp_serverapp.web_app.settings
    first_sink, first_reader = settings["audio_capture_sink"], settings["audio_capture_speaker"]
    # Earlier tests' servers leave their threads running, so count against this server's start.
    names = ("audio-fifo-writer", "audio-speaker-reader")
    counts = [_alive(name) for name in names]
    await soft_reload()

    assert not first_sink._thread.is_alive() and not first_reader._thread.is_alive()
    assert [_alive(name) for name in names] == counts  # one of each stopped, one started
    os.mkfifo(voice_sink_path)
    rfd = os.open(voice_sink_path, os.O_RDWR | os.O_NONBLOCK)
    os.set_blocking(rfd, True)
    wfd = _pipe_sink(speaker_path)
    try:
        stream = await jp_ws_fetch("jupyterlab-audio-extension", "stream")
        speaker = await jp_ws_fetch("jupyterlab-audio-extension", "speaker")
        await stream.write_message(b"\x01\x02" * 320, binary=True)
        assert await _read_exact(rfd, 640) == b"\x01\x02" * 320
        os.write(wfd, b"\x03" * 400)
        assert b"".join(await _receive(speaker, 400)) == b"\x03" * 400
        stream.close()
        speaker.close()
    finally:
        os.close(rfd)
        os.close(wfd)


async def test_a_second_load_closes_open_sockets_so_tabs_reconnect(
    jp_serverapp, jp_ws_fetch, soft_reload
):
    stream = await jp_ws_fetch("jupyterlab-audio-extension", "stream")
    speaker = await jp_ws_fetch("jupyterlab-audio-extension", "speaker")
    await soft_reload()

    for ws in (stream, speaker):
        assert await asyncio.wait_for(ws.read_message(), 5) is None
        assert ws.close_code == 1001  # the frontend reconnects on it, not on 4001

    stream = await jp_ws_fetch("jupyterlab-audio-extension", "stream")
    speaker = await jp_ws_fetch("jupyterlab-audio-extension", "speaker")
    routes = sys.modules[PACKAGE + ".routes"]  # the second load's module
    connections = jp_serverapp.web_app.settings[routes.CONNECTIONS_KEY]
    assert {type(connection) for connection in connections} == {
        routes.AudioCaptureWebSocketHandler,
        routes.SpeakerWebSocketHandler,
    }
    stream.close()
    speaker.close()


async def test_a_load_after_1_0_18_closes_its_sink(jp_serverapp, soft_reload):
    settings = jp_serverapp.web_app.settings
    settings.pop("audio_capture_speaker").close()
    del settings["audio_capture_connections"]
    # What 1.0.18 left in the settings: only its FifoSink, under the old key and with the
    # sink.py of this package.
    settings["voice_capture_sink"] = settings.pop("audio_capture_sink")
    old_sink = settings["voice_capture_sink"]
    await soft_reload()

    assert not old_sink._thread.is_alive()
    assert settings["audio_capture_sink"]._thread.is_alive()
    assert settings["audio_capture_speaker"]._thread.is_alive()


def _handler_classes(web_app):
    """The handler class of every route rule from this package's routes module, in both routers."""
    return [
        rule.target
        for router in (web_app.default_router, web_app.wildcard_router)
        for host_rule in router.rules
        for rule in getattr(host_rule.target, "rules", [])
        if getattr(rule.target, "__module__", None) == PACKAGE + ".routes"
    ]


def _rules_under(web_app, prefix):
    """Every route rule in both routers whose path starts with prefix."""
    return [
        rule
        for router in (web_app.default_router, web_app.wildcard_router)
        for host_rule in router.rules
        for rule in getattr(host_rule.target, "rules", [])
        if isinstance(rule.matcher, PathMatches)
        and rule.matcher.regex.pattern.startswith(prefix)
    ]


async def test_a_soft_reload_hands_the_speaker_lock_to_the_new_reader(
    jp_serverapp, soft_reload, speaker_path
):
    # ACC-SPEAK-138: the old reader releases the lock in close(), before the new load
    # starts its reader, which takes it in start().
    from jupyterlab_audio_extension.speaker import SPEAKER_LOCK_NAME

    settings = jp_serverapp.web_app.settings
    first = settings["audio_capture_speaker"]
    assert first.locked.is_set()
    await soft_reload()

    reader = settings["audio_capture_speaker"]
    lock = os.path.join(os.path.dirname(speaker_path), SPEAKER_LOCK_NAME)
    assert reader is not first and reader.locked.is_set()
    assert first._lock_fd is None
    assert len(_descriptors_on(lock)) == 1
    assert Path(lock).read_text() == str(os.getpid())


async def test_a_soft_reload_hands_the_capture_lock_to_the_new_sink(
    jp_serverapp, soft_reload, voice_sink_path
):
    # DEF-BRIDGE-32: the old sink releases the lock in close(), before the new load starts
    # its sink, which takes it in start().
    from jupyterlab_audio_extension.sink import CAPTURE_LOCK_NAME

    settings = jp_serverapp.web_app.settings
    first = settings["audio_capture_sink"]
    assert first.locked.is_set()
    await soft_reload()

    sink = settings["audio_capture_sink"]
    lock = os.path.join(os.path.dirname(voice_sink_path), CAPTURE_LOCK_NAME)
    assert sink is not first and sink.locked.is_set()
    assert first._lock_fd is None
    assert len(_descriptors_on(lock)) == 1
    assert Path(lock).read_text() == str(os.getpid())


class LockTicker:
    """A sibling server's lock retry driven by the test: one attempt per tick."""

    def __init__(self):
        self.ticks = threading.Event()
        self.attempted = threading.Event()

    def wait(self, stop):
        self.ticks.wait()
        self.ticks.clear()
        return stop.is_set()

    def tick(self):
        self.ticks.set()


async def test_a_soft_reload_keeps_a_retrying_sibling_out_of_the_capture_lock(
    jp_serverapp, soft_reload, voice_sink_path, monkeypatch
):
    # DEF-BRIDGE-32: the old sink closes immediately before the new one starts, so a
    # sibling server retrying the lock cannot take the FIFO while the old player and
    # reader close. With the old order the sibling wins at the reader's close.
    from jupyterlab_audio_extension import sink as sink_module

    settings = jp_serverapp.web_app.settings
    old_sink = settings["audio_capture_sink"]
    ticker = LockTicker()
    monkeypatch.setattr(sink_module, "_retry_wait", ticker.wait)
    sibling = sink_module.FifoSink(voice_sink_path, jp_serverapp.log)
    take_lock = sibling._take_lock

    def take_lock_and_record():
        take_lock()
        ticker.attempted.set()

    monkeypatch.setattr(sibling, "_take_lock", take_lock_and_record)
    old_reader = settings["audio_capture_speaker"]
    close_reader = old_reader.close

    def close_and_retry():
        # Runs inside the reload, after the new sink has started in the phased order:
        # release one retry attempt and wait until it finished.
        close_reader()
        ticker.tick()
        ticker.attempted.wait()

    monkeypatch.setattr(old_reader, "close", close_and_retry)
    try:
        sibling.start()
        assert not sibling.locked.is_set()
        ticker.attempted.clear()
        await soft_reload()

        assert ticker.attempted.is_set()  # the sibling tried at the reader's close
        assert not sibling.locked.is_set()
        sink = settings["audio_capture_sink"]
        assert sink is not old_sink and sink.locked.is_set()
        assert settings["audio_capture_speaker"].locked.is_set()
    finally:
        ticker.tick()  # release the retry loop so close() can join its thread
        sibling.close()


async def test_a_second_load_replaces_the_player(jp_serverapp, soft_reload):
    # ACC-PLAYER-62: one player per server process; the load hook stops and replaces it.
    settings = jp_serverapp.web_app.settings
    first = settings["audio_capture_player"]
    await soft_reload()

    player = settings["audio_capture_player"]
    assert player is not first
    assert player.status() == EMPTY_PLAYER


async def test_a_second_load_removes_the_previous_routes(jp_serverapp, soft_reload):
    web_app = jp_serverapp.web_app
    assert len(_handler_classes(web_app)) == 3
    await soft_reload()

    routes = sys.modules[PACKAGE + ".routes"]
    assert _handler_classes(web_app) == [
        routes.AudioCaptureWebSocketHandler,
        routes.SpeakerWebSocketHandler,
        routes.PlayerHandler,
    ]


async def test_a_load_after_1_0_18_closes_its_producer_so_the_tab_reconnects(
    jp_serverapp, jp_ws_fetch, soft_reload
):
    web_app = jp_serverapp.web_app
    settings = web_app.settings
    routes = sys.modules[PACKAGE + ".routes"]
    old_prefix = url_path_join(
        web_app.settings["base_url"], "jupyterlab-voice-capture-extension"
    )
    # 1.0.18 registered its routes under the old prefix and held its producer only in the
    # handler class attribute _active; its settings kept only the sink, under the old key.
    web_app.add_handlers(
        ".*$",
        [
            (
                url_path_join(old_prefix, "stream"),
                routes.AudioCaptureWebSocketHandler,
                {"sink": settings["audio_capture_sink"]},
            )
        ],
    )
    stream = await jp_ws_fetch("jupyterlab-voice-capture-extension", "stream")
    settings.pop("audio_capture_speaker").close()
    del settings["audio_capture_connections"]
    settings["voice_capture_sink"] = settings.pop("audio_capture_sink")
    await soft_reload()

    assert await asyncio.wait_for(stream.read_message(), 5) is None
    assert stream.close_code == 1001
    assert _rules_under(web_app, old_prefix + "/") == []
    stream = await jp_ws_fetch("jupyterlab-audio-extension", "stream")
    routes = sys.modules[PACKAGE + ".routes"]
    assert routes.AudioCaptureWebSocketHandler._active is not None
    stream.close()


async def test_unload_stops_both_threads_and_releases_connections_and_fifos(
    jp_serverapp, jp_ws_fetch, voice_sink_path, speaker_path
):
    from jupyterlab_audio_extension import _unload_jupyter_server_extension

    settings = jp_serverapp.web_app.settings
    sink, reader = settings["audio_capture_sink"], settings["audio_capture_speaker"]
    os.mkfifo(voice_sink_path)
    rfd = os.open(voice_sink_path, os.O_RDWR | os.O_NONBLOCK)
    os.set_blocking(rfd, True)
    wfd = _pipe_sink(speaker_path)
    try:
        stream = await jp_ws_fetch("jupyterlab-audio-extension", "stream")
        speaker = await jp_ws_fetch("jupyterlab-audio-extension", "speaker")
        await stream.write_message(b"\x01" * 640, binary=True)
        assert len(await _read_exact(rfd, 640)) == 640
        os.write(wfd, b"\x02" * 400)
        assert b"".join(await _receive(speaker, 400)) == b"\x02" * 400
        # The writer and the reader thread each hold their FIFO open now.
        assert len(_descriptors_on(voice_sink_path, speaker_path) - {rfd, wfd}) == 2

        _unload_jupyter_server_extension(jp_serverapp)

        assert not sink._thread.is_alive() and not reader._thread.is_alive()
        for ws in (stream, speaker):
            assert await asyncio.wait_for(ws.read_message(), 5) is None
            assert ws.close_code == 1001
        assert _descriptors_on(voice_sink_path, speaker_path) - {rfd, wfd} == set()
    finally:
        os.close(rfd)
        os.close(wfd)
