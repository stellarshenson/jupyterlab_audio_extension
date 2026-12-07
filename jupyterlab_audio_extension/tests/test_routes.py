import asyncio
import copy
import json
import math
import os
import re
import stat
import struct
import subprocess
import sys
import threading
import time
import wave
from pathlib import Path

import pytest
import tornado.httpclient
from jupyter_server.utils import url_path_join
from tornado.routing import PathMatches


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
    rfd = os.open(voice_sink_path, os.O_RDONLY | os.O_NONBLOCK)
    try:
        ws = await jp_ws_fetch(
            "jupyterlab-audio-extension", "stream"
        )
        payload = bytes(range(256)) + bytes(range(256))  # 512 bytes of known PCM
        await ws.write_message(payload, binary=True)

        received = b""
        for _ in range(60):
            await asyncio.sleep(0.05)
            try:
                received += os.read(rfd, 4096)
            except BlockingIOError:
                pass
            if len(received) >= len(payload):
                break
        ws.close()

        # C2: bytes written to the FIFO equal bytes received over the connection.
        assert received == payload
    finally:
        os.close(rfd)


async def test_multiframe_round_trip_in_order(jp_ws_fetch, voice_sink_path):
    # C2: many binary frames pushed from the browser end arrive at the FIFO end byte-for-byte
    # and in order. Each 640-byte frame carries a distinct marker so reordering is detectable.
    os.mkfifo(voice_sink_path)  # reader owns FIFO creation
    rfd = os.open(voice_sink_path, os.O_RDONLY | os.O_NONBLOCK)
    try:
        ws = await jp_ws_fetch("jupyterlab-audio-extension", "stream")
        frames = [bytes([i]) * 640 for i in range(20)]  # 20 frames, 12800 bytes total
        received = b""
        # Two bursts of 6400 bytes: the sink drops what the FIFO cannot hold, and the kernel
        # gives a FIFO only 8 KB once the user's pipes exceed fs.pipe-user-pages-soft.
        for burst in (frames[:10], frames[10:]):
            for frame in burst:
                await ws.write_message(frame, binary=True)
            received += await _read_at_least(rfd, 640 * len(burst))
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


async def _read_at_least(rfd, n, attempts=80):
    """Read from a non-blocking FIFO until at least n bytes arrived or the attempts run out."""
    received = b""
    for _ in range(attempts):
        await asyncio.sleep(0.05)
        try:
            received += os.read(rfd, 65536)
        except BlockingIOError:
            pass
        if len(received) >= n:
            break
    return received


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
    rfd = os.open(voice_sink_path, os.O_RDONLY | os.O_NONBLOCK)
    ws = await jp_ws_fetch("jupyterlab-audio-extension", "stream")
    await ws.write_message(frame, binary=True)
    assert len(await _read_at_least(rfd, len(frame))) >= len(frame)
    os.close(rfd)  # the reader goes away; the next write hits a broken pipe

    for _ in range(5):
        await ws.write_message(frame, binary=True)
        await asyncio.sleep(0.05)

    rfd = os.open(voice_sink_path, os.O_RDONLY | os.O_NONBLOCK)  # a new reader
    try:
        for _ in range(5):
            await ws.write_message(frame, binary=True)
        assert len(await _read_at_least(rfd, len(frame))) >= len(frame)
    finally:
        ws.close()
        os.close(rfd)


async def test_reader_never_gets_audio_from_before_it_attached(jp_ws_fetch, voice_sink_path):
    # A reader that attaches later gets live audio only, never frames that arrived while no
    # reader existed (PulseAudio stopped, or the FIFO not yet created).
    ws = await jp_ws_fetch("jupyterlab-audio-extension", "stream")
    for _ in range(5):
        await ws.write_message(b"\xaa" * 640, binary=True)
    await asyncio.sleep(0.6)

    os.mkfifo(voice_sink_path)
    rfd = os.open(voice_sink_path, os.O_RDONLY | os.O_NONBLOCK)
    try:
        for _ in range(5):
            await ws.write_message(b"\x01" * 640, binary=True)
        received = await _read_at_least(rfd, 640)
        assert received and b"\xaa" not in received
    finally:
        ws.close()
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


async def test_speaker_audio_from_before_a_tab_connected_is_discarded(jp_ws_fetch, speaker_path):
    wfd = _pipe_sink(speaker_path)
    try:
        os.write(wfd, b"\xaa" * 4000)
        await asyncio.sleep(0.6)  # the reader opens the FIFO within 0.2 s
        ws = await jp_ws_fetch("jupyterlab-audio-extension", "speaker")
        os.write(wfd, b"\x01" * 4000)
        received = b"".join(await _receive(ws, 4000))
        ws.close()

        assert received == b"\x01" * 4000
    finally:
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


# -- player route ----------------------------------------------------------------------

PLAYER = ("jupyterlab-audio-extension", "player")
EMPTY_PLAYER = {"paused": False, "stopped": False, "playing": [], "queue": []}


async def _player(jp_fetch, body, headers=None):
    return await jp_fetch(
        *PLAYER,
        method="POST",
        body=json.dumps(body),
        headers={"Content-Type": "application/json", **(headers or {})},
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
        "rate": None,
        "longest_gap_ms": None,
    }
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


async def test_a_play_restarts_the_debug_window_and_reports_the_format_the_feed_and_the_events(
    jp_fetch, jp_serverapp, pulse_server
):
    from jupyterlab_audio_extension.routes import SpeakerWebSocketHandler

    root = Path(jp_serverapp.contents_manager.root_dir)
    _tone_wav(root / "debug-tone.wav")
    listener = SpeakerWebSocketHandler.__new__(SpeakerWebSocketHandler)
    listener._dropped = 4092
    listener._tab = {
        "underruns": 2,
        "skips": 1,
        "refills": 3,
        "playing": False,
        "sampleRate": 48000,
    }
    SpeakerWebSocketHandler._listeners.add(listener)
    try:
        body = {"action": "play", "path": "debug-tone.wav", "mode": "now", "debug": True}
        debug = json.loads((await _player(jp_fetch, body)).body)["debug"]

        assert debug["files"][0]["format"] == "wav 48000 Hz 1 ch 16 bit 5.000 s"
        events = [entry["event"] for entry in debug["events"]]
        assert "play 1 now" in events
        assert any(re.fullmatch(r"start 1 pid \d+", event) for event in events)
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
        assert listener._debug() in debug["listeners"]
    finally:
        SpeakerWebSocketHandler._listeners.discard(listener)
        await _player(jp_fetch, {"action": "stop"})


_CLEAN = {
    "reader": {
        "lock": "held",
        "holder": 1,
        "other_readers": [],
        "rate": 192000,
        "longest_gap_ms": 30,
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
    ],
)
def test_the_debug_verdict_names_the_first_failing_hop(sink, changes, verdict):
    from jupyterlab_audio_extension.routes import _verdict

    report = copy.deepcopy(_CLEAN)
    for change in changes:
        change(report)
    assert _verdict({"state": sink}, report) == verdict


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
        await _player(jp_fetch, {"action": "play", "path": "not-audio.wav"})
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
    await _player(jp_fetch, {"action": "play", "path": "reload-tone.wav"})
    assert _player_pids(root)

    await soft_reload()

    deadline = time.monotonic() + 5
    while _player_pids(root) and time.monotonic() < deadline:
        await asyncio.sleep(0.05)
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
    rfd = os.open(voice_sink_path, os.O_RDONLY | os.O_NONBLOCK)
    wfd = _pipe_sink(speaker_path)
    try:
        stream = await jp_ws_fetch("jupyterlab-audio-extension", "stream")
        speaker = await jp_ws_fetch("jupyterlab-audio-extension", "speaker")
        await stream.write_message(b"\x01\x02" * 320, binary=True)
        assert await _read_at_least(rfd, 640) == b"\x01\x02" * 320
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
    rfd = os.open(voice_sink_path, os.O_RDONLY | os.O_NONBLOCK)
    wfd = _pipe_sink(speaker_path)
    try:
        stream = await jp_ws_fetch("jupyterlab-audio-extension", "stream")
        speaker = await jp_ws_fetch("jupyterlab-audio-extension", "speaker")
        await stream.write_message(b"\x01" * 640, binary=True)
        assert len(await _read_at_least(rfd, 640)) == 640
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
