"""The virtual player: its state machine with a fake process, and its real paplay engine.

These tests fix the interface the build implements in
``jupyterlab_audio_extension/player.py``::

    Player(root_dir, log=None, spawn=None, clock=None)
    play(path, mode="queue") -> state
    pause(), resume(), stop(), clear(), status() -> state
    close()

``spawn(argv, **kwargs)`` returns a process handle with ``pid``, ``poll()``,
``wait(timeout=None)``, ``send_signal(sig)`` and a binary ``stderr`` stream; the default is
``subprocess.Popen``. ``clock()`` is the wall clock for the position only - start, pause and
resume times - and defaults to ``time.monotonic``; the short grace that turns an immediate
``paplay`` failure into a refusal must wait on the process (``wait(timeout)``), never on the
injected clock. ``close()`` stops every process and is what the extension's load and unload
hook calls.

The state is the JSON object the route returns::

    {"paused": bool, "stopped": bool,
     "playing": [{"id": int, "path": str, "position_s": float}],
     "queue": [{"id": int, "path": str}]}

A paused record stays in ``playing`` with its position frozen; ``paused`` says it is not
audible. ``stopped`` is the gate that stop sets so the queue does not advance.
"""

import asyncio
import io
import math
import os
import signal
import struct
import subprocess
import threading
import time
import wave
from types import SimpleNamespace

import pytest

from jupyterlab_audio_extension.player import Player

EMPTY_STATE = {"paused": False, "stopped": False, "playing": [], "queue": []}


class _FakeStdin(io.BytesIO):
    """The stdin pipe of a fake process: signals its close and keeps its bytes readable
    afterwards, so a test can see what the player fed paplay."""

    def __init__(self):
        super().__init__()
        self.done = threading.Event()

    def close(self):
        self.done.set()


class FakeProcess:
    """A paplay stand-in.

    ``send_signal`` records the signal; SIGTERM and SIGKILL end the process, as they end
    real paplay, so the player's monitor thread returns. The pid is not a live one: if the
    player used ``os.kill`` instead of ``process.send_signal``, nothing would be signalled.
    ``stdin`` is a readable pipe only when the spawn asked for one, as a stream play does.
    """

    def __init__(self, argv, stderr=b"", returncode=None, stdin=None):
        self.argv = list(argv)
        self.pid = 2**31 - 1
        self.returncode = returncode
        self.signals = []
        self.stderr = io.BytesIO(stderr)
        self.stdin = _FakeStdin() if stdin is not None else None
        self._done = threading.Event()
        if returncode is not None:
            self._done.set()

    def poll(self):
        return self.returncode

    def wait(self, timeout=None):
        if self._done.wait(timeout):
            return self.returncode
        raise subprocess.TimeoutExpired(self.argv, timeout)

    def send_signal(self, sig):
        self.signals.append(sig)
        if sig in (signal.SIGTERM, signal.SIGKILL):
            self.finish(-sig)

    def terminate(self):
        self.send_signal(signal.SIGTERM)

    def kill(self):
        self.send_signal(signal.SIGKILL)

    def finish(self, code=0):
        self.returncode = code
        self._done.set()


class Spawns:
    """The injected spawn callable. ``returncode`` makes every process fail at once."""

    def __init__(self, stderr=b"", returncode=None):
        self.stderr = stderr
        self.returncode = returncode
        self.processes = []

    def __call__(self, argv, **kwargs):
        process = FakeProcess(
            argv,
            stderr=self.stderr,
            returncode=self.returncode,
            stdin=kwargs.get("stdin"),
        )
        self.processes.append(process)
        return process


class Clock:
    """Testing clock: the tests choose every reading."""

    def __init__(self, now=100.0):
        self.now = now

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


def _files(tmp_path, *names):
    for name in names:
        (tmp_path / name).write_bytes(b"RIFF")
    return [str(tmp_path / name) for name in names]


def _paths(state, key):
    return [entry["path"] for entry in state[key]]


def _wav_bytes(frames, rate=24000, channels=1, width=2):
    """A complete WAV file held in memory, as bytes."""
    data = io.BytesIO()
    with wave.open(data, "wb") as handle:
        handle.setnchannels(channels)
        handle.setsampwidth(width)
        handle.setframerate(rate)
        handle.writeframes(frames)
    return data.getvalue()


def _wav_frames(path):
    """The frames of a dump WAV, which must be s16le stereo at 48 kHz."""
    with wave.open(path, "rb") as handle:
        assert (handle.getnchannels(), handle.getsampwidth(), handle.getframerate()) == (
            2,
            2,
            48000,
        )
        return handle.readframes(handle.getnframes())


def test_play_queues_and_starts_the_next_file_in_order(tmp_path):
    a, b, c = _files(tmp_path, "a.wav", "b.wav", "c.wav")
    spawn = Spawns()
    player = Player(str(tmp_path), spawn=spawn, clock=Clock())
    try:
        first = player.play("a.wav")
        assert _paths(first, "playing") == [a]
        assert first["queue"] == []
        assert first["paused"] is False and first["stopped"] is False

        argv = spawn.processes[0].argv
        assert argv[0] == "paplay"
        assert "--client-name=audio-player" in argv
        assert "--latency-msec=200" in argv
        assert a in argv

        second = player.play("b.wav")
        third = player.play("c.wav")
        assert _paths(second, "playing") == [a]
        assert _paths(second, "queue") == [b]
        assert _paths(third, "queue") == [b, c]
        ids = [entry["id"] for entry in third["playing"] + third["queue"]]
        assert all(isinstance(value, int) for value in ids)
        assert len(set(ids)) == 3  # unique for the life of the process
        assert len(spawn.processes) == 1  # a queued file starts no process

        spawn.processes[0].finish(0)
        player._records[0].thread.join()  # the monitor advanced the queue to b
        state = player.status()
        assert _paths(state, "playing") == [b]
        assert _paths(state, "queue") == [c]

        spawn.processes[1].finish(1)  # a failure advances the queue too
        player._records[1].thread.join()
        state = player.status()
        assert _paths(state, "playing") == [c]
        assert state["queue"] == []
    finally:
        player.close()


def test_play_now_mixes_with_what_is_playing(tmp_path):
    a, b = _files(tmp_path, "a.wav", "b.wav")
    spawn = Spawns()
    player = Player(str(tmp_path), spawn=spawn, clock=Clock())
    try:
        player.play("a.wav")
        state = player.play("b.wav", mode="now")
        assert _paths(state, "playing") == [a, b]  # start order
        assert state["queue"] == []
        assert len(spawn.processes) == 2

        spawn.processes[0].finish(0)
        player._records[0].thread.join()
        assert _paths(player.status(), "playing") == [b]
        spawn.processes[1].finish(0)
        player._records[1].thread.join()
        assert _paths(player.status(), "playing") == []
    finally:
        player.close()


def test_paused_is_false_when_a_paused_file_shares_with_a_playing_one(tmp_path):
    # paused describes what is heard: a play now beside a paused record is audible, so
    # the aggregate is false even though a record is paused.
    a, b = _files(tmp_path, "a.wav", "b.wav")
    spawn = Spawns()
    player = Player(str(tmp_path), spawn=spawn, clock=Clock())
    try:
        player.play("a.wav")
        assert player.pause()["paused"] is True

        state = player.play("b.wav", mode="now")
        assert state["paused"] is False
        assert _paths(state, "playing") == [a, b]  # start order
        assert state["queue"] == []
    finally:
        player.close()


def test_pause_freezes_the_position_and_resume_continues_it(tmp_path):
    a, = _files(tmp_path, "a.wav")
    spawn = Spawns()
    clock = Clock(100.0)
    player = Player(str(tmp_path), spawn=spawn, clock=clock)
    try:
        player.play("a.wav")
        clock.advance(3.5)
        assert player.status()["playing"][0]["position_s"] == pytest.approx(
            3.5, abs=1e-3
        )

        clock.advance(0.5)
        paused = player.pause()
        assert paused["paused"] is True
        assert paused["playing"][0]["position_s"] == pytest.approx(4.0, abs=1e-3)
        assert _paths(paused, "playing") == [a]
        assert spawn.processes[0].signals == [signal.SIGSTOP]

        clock.advance(10.0)
        frozen = player.status()
        assert frozen["paused"] is True
        assert frozen["playing"][0]["position_s"] == pytest.approx(4.0, abs=1e-3)

        resumed = player.resume()
        assert resumed["paused"] is False
        assert spawn.processes[0].signals == [signal.SIGSTOP, signal.SIGCONT]

        clock.advance(1.0)
        assert player.status()["playing"][0]["position_s"] == pytest.approx(
            5.0, abs=1e-3
        )
    finally:
        player.close()


def test_stop_ends_playing_keeps_the_queue_and_gates_advance(tmp_path):
    a, b = _files(tmp_path, "a.wav", "b.wav")
    spawn = Spawns()
    player = Player(str(tmp_path), spawn=spawn, clock=Clock())
    try:
        player.play("a.wav")
        queued = player.play("b.wav")["queue"][0]

        stopped = player.stop()
        assert stopped["stopped"] is True
        assert stopped["playing"] == []
        assert stopped["queue"] == [queued]

        # a exits on SIGTERM, as real paplay does; the gate keeps the monitor from
        # starting b anyway.
        player._records[0].thread.join()  # a exited; its monitor chose not to advance
        assert player.status()["playing"] == []
        assert len(spawn.processes) == 1

        resumed = player.resume()  # clears the gate and starts the queue
        assert resumed["stopped"] is False
        assert _paths(resumed, "playing") == [b]
        assert len(spawn.processes) == 2
    finally:
        player.close()


def test_play_after_stop_starts_the_queue_head_before_the_new_file(tmp_path):
    # A play clears the gate; it must start the first queued record, not the record it
    # appends, so a file queued before stop keeps its turn ahead of the new one.
    a, b, c = _files(tmp_path, "a.wav", "b.wav", "c.wav")
    spawn = Spawns()
    player = Player(str(tmp_path), spawn=spawn, clock=Clock())
    try:
        player.play("a.wav")
        queued = player.play("b.wav")
        assert _paths(queued, "queue") == [b]
        b_id = queued["queue"][0]["id"]

        stopped = player.stop()  # a ends; b stays queued and the gate is set
        assert _paths(stopped, "queue") == [b]
        assert stopped["stopped"] is True

        state = player.play("c.wav")  # mode queue: the head b starts, c waits
        assert _paths(state, "playing") == [b]
        assert _paths(state, "queue") == [c]
        c_id = state["queue"][0]["id"]
        assert [entry["id"] for entry in state["playing"]] == [b_id]
        assert b_id < c_id
        assert len(spawn.processes) == 2  # a, then b; c has not started

        spawn.processes[1].finish(0)  # b ends; the queue advances to c
        player._records[1].thread.join()
        state = player.status()
        assert _paths(state, "playing") == [c]
        assert state["queue"] == []
    finally:
        player.close()


def test_a_queue_mode_play_that_fails_in_the_grace_is_still_refused(tmp_path):
    # Mode queue on an idle player starts the queue head; a head that paplay refuses is
    # removed and the call raises, so the failed file leaves no record behind.
    _files(tmp_path, "junk.wav")
    spawn = Spawns(returncode=1, stderr=b"paplay: Failed to open file: unknown format\n")
    player = Player(str(tmp_path), spawn=spawn, clock=Clock())
    try:
        with pytest.raises(ValueError) as refused:
            player.play("junk.wav")
        assert "junk.wav" in str(refused.value)
        assert "unknown format" in str(refused.value)
        assert player.status() == EMPTY_STATE
        assert len(spawn.processes) == 1
    finally:
        player.close()


def test_stop_releases_a_paused_process_before_terminating_it(tmp_path):
    _files(tmp_path, "a.wav")
    spawn = Spawns()
    player = Player(str(tmp_path), spawn=spawn, clock=Clock())
    try:
        player.play("a.wav")
        player.pause()
        player.stop()

        assert spawn.processes[0].signals == [
            signal.SIGSTOP,
            signal.SIGCONT,
            signal.SIGTERM,
        ]
    finally:
        player.close()


def test_clear_removes_the_queue_only(tmp_path):
    a, b, c = _files(tmp_path, "a.wav", "b.wav", "c.wav")
    spawn = Spawns()
    player = Player(str(tmp_path), spawn=spawn, clock=Clock())
    try:
        player.play("a.wav")
        player.play("b.wav")
        player.play("c.wav")

        cleared = player.clear()
        assert _paths(cleared, "playing") == [a]
        assert cleared["queue"] == []

        spawn.processes[0].finish(0)
        player._records[0].thread.join()
        assert _paths(player.status(), "playing") == []
        assert len(spawn.processes) == 1  # b and c never start
    finally:
        player.close()


def test_status_reports_after_a_play_without_changing_anything(tmp_path):
    _files(tmp_path, "a.wav")
    spawn = Spawns()
    clock = Clock()
    player = Player(str(tmp_path), spawn=spawn, clock=clock)
    try:
        player.play("a.wav")
        clock.advance(1.0)
        first = player.status()
        assert first["playing"][0]["position_s"] == pytest.approx(1.0, abs=1e-3)
        assert player.status() == first
    finally:
        player.close()


def test_bad_input_is_refused_and_changes_nothing(tmp_path):
    _files(tmp_path, "a.wav")
    outside = tmp_path.parent / f"{tmp_path.name}-outside.wav"
    outside.write_bytes(b"RIFF")
    player = Player(str(tmp_path), spawn=Spawns(), clock=Clock())
    try:
        for path in (None, "", "missing.wav", "../outside.wav", str(outside)):
            with pytest.raises(ValueError):
                player.play(path)
        assert player.status() == EMPTY_STATE
    finally:
        player.close()


def test_an_undecodable_file_is_refused_with_paplays_reason(tmp_path):
    _files(tmp_path, "junk.wav")
    spawn = Spawns(returncode=1, stderr=b"paplay: Failed to open file: unknown format\n")
    player = Player(str(tmp_path), spawn=spawn, clock=Clock())
    try:
        with pytest.raises(ValueError) as refused:
            player.play("junk.wav")
        message = str(refused.value)
        assert "junk.wav" in message
        assert "unknown format" in message  # the last stderr line names the problem
        assert player.status() == EMPTY_STATE
    finally:
        player.close()


def test_a_spawn_error_is_refused_without_changing_the_state(tmp_path):
    # A spawn that fails raises OSError (a missing paplay, for one). The call raises
    # ValueError naming the problem, and the refused request leaves no record and no gate
    # change.
    _files(tmp_path, "a.wav")

    def broken_spawn(argv, **kwargs):
        raise FileNotFoundError(2, "No such file or directory", "paplay")

    player = Player(str(tmp_path), spawn=broken_spawn, clock=Clock())
    try:
        with pytest.raises(ValueError) as refused:
            player.play("a.wav")
        assert "a.wav" in str(refused.value)
        assert "paplay" in str(refused.value)
        assert player.status() == EMPTY_STATE
    finally:
        player.close()


def test_a_refused_play_now_after_stop_keeps_the_gate_and_the_queue(tmp_path):
    # play now after stop clears the gate and starts the new file at once. When paplay
    # refuses that file in the grace, the gate is restored, the new record is removed and
    # the queued file keeps waiting and starts nothing.
    a, b, c = _files(tmp_path, "a.wav", "b.wav", "c.wav")
    spawn = Spawns()
    player = Player(str(tmp_path), spawn=spawn, clock=Clock())
    try:
        player.play("a.wav")
        player.play("b.wav")  # queued behind a
        stopped = player.stop()
        assert stopped["stopped"] is True
        assert _paths(stopped, "queue") == [b]

        spawn.returncode = 1
        spawn.stderr = b"paplay: Failed to open file: unknown format\n"
        with pytest.raises(ValueError) as refused:
            player.play("c.wav", mode="now")
        assert "c.wav" in str(refused.value)

        state = player.status()
        assert state["stopped"] is True
        assert state["playing"] == []
        assert _paths(state, "queue") == [b]  # the refused request left no record
        assert len(spawn.processes) == 2  # a, and the refused c; b never started
    finally:
        player.close()


def test_a_play_no_tab_can_hear_is_refused_before_anything_changes_and_force_plays_anyway(
    tmp_path,
):
    # ACC-PLAYER-142: the start gate. unheard stands in for the routes' readiness check.
    a, b = _files(tmp_path, "a.wav", "b.wav")
    spawn = Spawns()
    player = Player(str(tmp_path), spawn=spawn, clock=Clock())
    try:
        player.unheard = lambda: "no tab"
        with pytest.raises(ValueError) as refused:
            player.play("a.wav")
        assert str(refused.value) == "Cannot play a.wav: no tab"
        assert player.status() == EMPTY_STATE
        assert spawn.processes == []
        assert player.debug()["events"] == []

        file_id, state = player.play_with_id("a.wav", force=True)
        assert file_id == 1  # the refusal consumed no id
        assert _paths(state, "playing") == [a]
        state = player.play("b.wav", force=True)
        assert _paths(state, "queue") == [b]

        player.unheard = lambda: None
        state = player.play("a.wav")
        assert _paths(state, "queue") == [b, a]
    finally:
        player.close()


def test_play_bytes_plays_a_wav_from_memory_and_the_status_names_the_stream_acc_player_144_stream_play(
    tmp_path,
):
    # ACC-PLAYER-144: a complete WAV in memory plays from stdin, and the status names the
    # stream where a file play shows its path.
    frames = b"\x01\x02" * 12000  # 0.5 s of mono s16 at 24 kHz
    spawn = Spawns()
    player = Player(str(tmp_path), spawn=spawn, clock=Clock())
    try:
        state = player.play_bytes(_wav_bytes(frames))
        label = "<stream wav 24000 Hz 1 ch 16 bit 0.500 s>"
        assert _paths(state, "playing") == [label]
        assert state["queue"] == []

        process = spawn.processes[0]
        assert process.argv[0] == "paplay"
        assert "--raw" in process.argv
        assert "--format=s16le" in process.argv
        assert "--rate=24000" in process.argv
        assert "--channels=1" in process.argv
        assert "/dev/stdin" in process.argv
        assert process.stdin is not None and process.stdin.done.wait(5)
        assert process.stdin.getvalue() == frames  # the WAV's frames, fed to paplay

        process.finish(0)
        player._records[0].thread.join()
        assert player.status()["playing"] == []
    finally:
        player.close()


def test_play_bytes_refuses_a_malformed_wav_and_consumes_no_id_acc_player_144_stream_play(
    tmp_path,
):
    # ACC-PLAYER-144: a byte string that is not a WAV is refused before any record, spawn,
    # event or id exists.
    (a,) = _files(tmp_path, "a.wav")
    spawn = Spawns()
    player = Player(str(tmp_path), spawn=spawn, clock=Clock())
    try:
        with pytest.raises(ValueError) as refused:
            player.play_bytes(b"not a wav")
        assert "not a WAV" in str(refused.value)
        assert player.status() == EMPTY_STATE
        assert spawn.processes == []
        assert player.debug()["events"] == []

        play_id, state = player.play_with_id("a.wav", force=True)
        assert play_id == 1  # the refusal consumed no id
        assert _paths(state, "playing") == [a]
    finally:
        player.close()


def test_a_stream_play_waits_behind_the_active_record_acc_player_145_stream_order(
    tmp_path,
):
    # ACC-PLAYER-145: a stream play takes the next queue slot behind an active file play
    # and starts when it ends, exactly as a queued file play.
    (a,) = _files(tmp_path, "a.wav")
    spawn = Spawns()
    player = Player(str(tmp_path), spawn=spawn, clock=Clock())
    frames = b"\x00\x00" * 8000  # 0.5 s of mono s16 at 16 kHz
    try:
        assert _paths(player.play("a.wav"), "playing") == [a]
        state = player.play_bytes(_wav_bytes(frames, rate=16000))
        label = "<stream wav 16000 Hz 1 ch 16 bit 0.500 s>"
        assert _paths(state, "playing") == [a]
        assert _paths(state, "queue") == [label]
        assert len(spawn.processes) == 1  # a queued stream starts no process

        spawn.processes[0].finish(0)
        player._records[0].thread.join()
        state = player.status()
        assert _paths(state, "playing") == [label]
        assert state["queue"] == []
        assert len(spawn.processes) == 2
    finally:
        player.close()


def test_a_stream_play_no_tab_can_hear_is_refused_and_force_plays_anyway_acc_player_146_stream_gate(
    tmp_path,
):
    # ACC-PLAYER-146: the start gate refuses a stream play exactly as a file play.
    spawn = Spawns()
    player = Player(str(tmp_path), spawn=spawn, clock=Clock())
    data = _wav_bytes(b"\x00\x00" * 24000)
    try:
        player.unheard = lambda: "no tab"
        with pytest.raises(ValueError) as refused:
            player.play_bytes(data)
        assert str(refused.value) == "Cannot play the stream: no tab"
        assert player.status() == EMPTY_STATE
        assert spawn.processes == []
        assert player.debug()["events"] == []

        state = player.play_bytes(data, force=True)
        assert state["playing"][0]["id"] == 1  # the refusal consumed no id
        assert state["playing"][0]["path"] == "<stream wav 24000 Hz 1 ch 16 bit 1.000 s>"
    finally:
        player.close()


def test_pause_resume_and_stop_act_on_a_playing_stream_acc_player_147_stream_controls(
    tmp_path,
):
    # ACC-PLAYER-147: the controls act on a playing stream exactly as on a playing file.
    spawn = Spawns()
    clock = Clock(100.0)
    player = Player(str(tmp_path), spawn=spawn, clock=clock)
    data = _wav_bytes(b"\x00\x00" * 24000)
    try:
        label = player.play_bytes(data)["playing"][0]["path"]
        clock.advance(3.5)
        assert player.status()["playing"][0]["position_s"] == pytest.approx(
            3.5, abs=1e-3
        )

        paused = player.pause()
        assert paused["paused"] is True
        assert spawn.processes[0].signals == [signal.SIGSTOP]
        clock.advance(10.0)
        assert player.status()["playing"][0]["position_s"] == pytest.approx(
            3.5, abs=1e-3
        )

        resumed = player.resume()
        assert resumed["paused"] is False
        assert _paths(resumed, "playing") == [label]
        assert spawn.processes[0].signals == [signal.SIGSTOP, signal.SIGCONT]

        stopped = player.stop()
        assert stopped["stopped"] is True
        assert stopped["playing"] == []
        assert spawn.processes[0].signals == [
            signal.SIGSTOP,
            signal.SIGCONT,
            signal.SIGTERM,
        ]
    finally:
        player.close()


def test_the_player_writes_nothing_to_disk(tmp_path):
    _files(tmp_path, "a.wav", "b.wav")
    before = sorted(entry.name for entry in tmp_path.iterdir())
    player = Player(str(tmp_path), spawn=Spawns(), clock=Clock())
    try:
        player.play("a.wav")
        player.play("b.wav")
        player.pause()
        player.resume()
        player.status()
        player.clear()
        player.stop()
    finally:
        player.close()
    assert sorted(entry.name for entry in tmp_path.iterdir()) == before


def _tone(path, seconds=1.5, rate=48000):
    """A 440 Hz mono s16 wav file."""
    frames = bytearray()
    for index in range(int(rate * seconds)):
        sample = 0.5 * 32767 * math.sin(2 * math.pi * 440 * index / rate)
        frames += struct.pack("<h", int(sample))
    with wave.open(str(path), "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(rate)
        handle.writeframes(bytes(frames))


def test_paplay_plays_a_real_file_and_the_state_follows_it(pulse_server, tmp_path):
    # The real engine against the isolated daemon: paplay starts, SIGSTOP/SIGCONT pause
    # and resume it, and SIGTERM stops it.
    assert os.environ["PULSE_SERVER"] == pulse_server
    path = tmp_path / "tone.wav"
    _tone(path)
    player = Player(str(tmp_path))
    try:
        state = player.play("tone.wav")
        assert _paths(state, "playing") == [str(path)]
        assert state["playing"][0]["position_s"] >= 0

        first = player.status()["playing"][0]["position_s"]
        time.sleep(0.3)
        later = player.status()["playing"][0]["position_s"]
        assert later > first and later - first >= 0.2

        paused = player.pause()
        assert paused["paused"] is True
        frozen = paused["playing"][0]["position_s"]
        time.sleep(0.3)
        assert player.status()["playing"][0]["position_s"] == pytest.approx(
            frozen, abs=0.05
        )

        player.resume()
        time.sleep(0.3)
        assert player.status()["playing"][0]["position_s"] > frozen + 0.2

        stopped = player.stop()
        assert stopped["playing"] == []
        assert stopped["queue"] == []
    finally:
        player.close()


def test_paplay_mixes_two_now_files_and_advances_the_queue(pulse_server, tmp_path):
    # The real engine against the isolated daemon: two tones started with mode now play
    # as two live paplay processes at once, and the queued tone starts once they end.
    assert os.environ["PULSE_SERVER"] == pulse_server
    a, b, c = (tmp_path / name for name in ("a.wav", "b.wav", "c.wav"))
    for tone in (a, b, c):
        _tone(tone, seconds=0.5)

    spawned = []

    def spawn(argv, **kwargs):
        process = subprocess.Popen(argv, **kwargs)
        spawned.append(process)
        return process

    player = Player(str(tmp_path), spawn=spawn)
    try:
        player.play("a.wav")
        state = player.play("b.wav", mode="now")
        assert _paths(state, "playing") == [str(a), str(b)]
        assert [process.poll() for process in spawned] == [None, None]  # both live

        state = player.play("c.wav")
        assert _paths(state, "playing") == [str(a), str(b)]
        assert _paths(state, "queue") == [str(c)]

        # The daemon drains each stream with a fixed tail; the monitors end on exit.
        player._records[0].thread.join()
        player._records[1].thread.join()
        state = player.status()
        assert _paths(state, "playing") == [str(c)]
        assert state["queue"] == []
        assert spawned[0].poll() is not None  # the queue advanced only once a ended
    finally:
        player.close()


def test_debug_lists_the_file_formats_the_feed_and_the_queue_events(tmp_path):
    # ACC-PLAYER-135: the player hop of the debug report.
    with wave.open(str(tmp_path / "a.wav"), "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(16000)
        handle.writeframes(b"\0\0" * 8000)
    (tmp_path / "b.mp3").write_bytes(b"ID3\x04" + b"\0" * 16)
    spawn = Spawns()
    player = Player(str(tmp_path), spawn=spawn, clock=Clock())
    try:
        player.play("a.wav")
        player.play("b.mp3")  # queued behind a.wav
        player.play("a.wav", mode="now")
        debug = player.debug()

        wav = "wav 16000 Hz 1 ch 16 bit 0.500 s"
        assert [entry["format"] for entry in debug["files"]] == [wav, "mp3", wav]
        assert debug["feed"] == (
            "paplay --client-name=audio-player --latency-msec=200 FILE"
            " → PulseAudio default sink → speaker FIFO (s16le 48000 Hz 2 ch)"
        )
        pid = spawn.processes[0].pid
        assert [entry["event"] for entry in debug["events"]] == [
            "play 1 queue",
            f"start 1 pid {pid}",
            "play 2 queue",
            "play 3 now",
            f"start 3 pid {pid}",
        ]

        # The queued file starts only once nothing plays: after both playing files end.
        first, third = player._records[0], player._records[2]
        spawn.processes[0].finish(0)
        first.thread.join()
        spawn.processes[1].finish(0)
        third.thread.join()
        assert [entry["event"] for entry in player.debug()["events"]][-3:] == [
            "end 1 exit 0",
            "end 3 exit 0",
            f"start 2 pid {pid}",
        ]

        player.stop()
        player._records[1].thread.join()  # the monitor of file 2 saw its SIGTERM exit
        assert [entry["event"] for entry in player.debug()["events"]][-2:] == [
            "stop",
            "end 2 exit -15",
        ]
    finally:
        player.close()


class _RecordingDumps:
    """A player.dumps stand-in that records each begin and end call."""

    def __init__(self, calls):
        self._calls = calls

    def begin(self, play_id, path, forced):
        self._calls.append(("begin", play_id, path, forced))

    def end(self, play_id):
        self._calls.append(("end", play_id))


def test_the_player_begins_a_dump_before_paplay_starts_and_ends_it_at_every_paplay_exit(
    tmp_path,
):
    # ACC-PLAYER-141: the dump opens before paplay exists, so it holds the start of the
    # play, and ends at every paplay exit: a monitored end, a refused start, a failed spawn.
    a, b, c = _files(tmp_path, "a.wav", "b.wav", "c.wav")
    calls = []

    def recording(spawn):
        def call(argv, **kwargs):
            calls.append(("spawn", argv[-1]))
            return spawn(argv, **kwargs)

        return call

    spawn = Spawns()
    player = Player(str(tmp_path), spawn=recording(spawn), clock=Clock())
    player.dumps = _RecordingDumps(calls)
    try:
        player.play("a.wav")
        assert calls == [("begin", 1, a, False), ("spawn", a)]
        player.play("b.wav")
        assert calls == [("begin", 1, a, False), ("spawn", a)]  # b waits in the queue

        spawn.processes[0].finish(0)
        player._records[0].thread.join()  # the monitor ended a and started b
        assert calls[2:] == [("end", 1), ("begin", 2, b, False), ("spawn", b)]
        spawn.processes[1].finish(0)
        player._records[1].thread.join()
        assert calls[5:] == [("end", 2)]

        player.play_with_id("c.wav", "now", dump=True)
        assert calls[6:] == [("begin", 3, c, True), ("spawn", c)]
    finally:
        player.close()

    calls.clear()
    refused = Player(str(tmp_path), spawn=recording(Spawns(returncode=1)), clock=Clock())
    refused.dumps = _RecordingDumps(calls)
    with pytest.raises(ValueError):
        refused.play("a.wav")
    assert calls == [("begin", 1, a, False), ("spawn", a), ("end", 1)]

    def missing(argv, **kwargs):
        raise FileNotFoundError(2, "No such file or directory", "paplay")

    calls.clear()
    failed = Player(str(tmp_path), spawn=missing, clock=Clock())
    failed.dumps = _RecordingDumps(calls)
    with pytest.raises(ValueError):
        failed.play("a.wav")
    assert calls == [("begin", 1, a, False), ("end", 1)]


def test_an_armed_capture_dumps_a_stream_play_as_a_wav_acc_player_148_stream_dump(
    tmp_path, monkeypatch
):
    # ACC-PLAYER-148: with dumps armed, a stream play is dumped exactly as a file play:
    # the reader's PCM lands in the server WAV, whose entry names the stream's label.
    from jupyterlab_audio_extension import routes

    async def no_tail():
        pass

    monkeypatch.setattr(routes, "_tail", no_tail)
    monkeypatch.setattr(routes.SpeakerWebSocketHandler, "_listeners", set())
    loop = routes.IOLoop()
    reader = SimpleNamespace(tap=None)
    dumps = routes._Dumps(reader, loop)
    dumps.directory = str(tmp_path / "dumps")
    dumps.armed = True
    spawn = Spawns()
    player = Player(str(tmp_path), spawn=spawn, clock=Clock())
    player.dumps = dumps
    frames = b"".join(struct.pack("<hh", 3 + i, -3 - i) for i in range(512))
    try:
        state = player.play_bytes(_wav_bytes(frames))
        label = state["playing"][0]["path"]
        reader.tap(frames)  # the PCM the reader read from speaker.fifo during the play
        spawn.processes[0].finish(0)
        player._records[0].thread.join()
        entry = loop.run_sync(lambda: asyncio.wait_for(dumps.wait(1), 5))

        assert entry["path"] == label
        assert entry["error"] is None
        assert _wav_frames(entry["server"]) == frames
    finally:
        player.close()
        loop.close()
