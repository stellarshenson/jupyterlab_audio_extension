"""Integration tests for the CLI source guardian against an isolated PulseAudio daemon.

The guardian loads the capture source ``voicein`` while the extension's capture heartbeat
is fresh and unloads it when capture stops. The user client.conf pins the default source to
``voicein``, so with the source absent ``rec``, ``parec`` and ``sox -d`` fail at open with
"No such entity" instead of blocking on a monitor.

Every daemon runs under the ``pulse_server`` fixture; every reader subprocess gets a temp
HOME whose ``.config/pulse/client.conf`` carries both the default-server and the
default-source line, and no PULSE_SERVER, so libpulse resolves the pin from the file.
"""

import math
import os
import shutil
import signal
import stat
import struct
import subprocess
import threading
import time
import wave

import pytest

import jupyterlab_audio_extension.cli as cli
from jupyterlab_audio_extension.sink import CAPTURE_MARKER_NAME

RATE = 16000
CHUNK = 320  # 20 ms of s16le mono at 16 kHz
TONE_SECONDS = 8.0

REC = ["rec", "-q", "-r", "16000", "-c", "1", "-b", "16"]
PAREC = [
    "parec",
    "--raw",
    "--rate=16000",
    "--channels=1",
    "--format=s16le",
    "--latency-msec=100",
]
SOX = ["sox", "-q", "-r", "16000", "-c", "1", "-b", "16", "-e", "signed-integer"]


# --------------------------------------------------------------------------- helpers


def _marker(sink):
    return os.path.join(os.path.dirname(sink), CAPTURE_MARKER_NAME)


def _stamp(sink, stamp_ms=None):
    """Write the capture heartbeat atomically, as the extension does."""
    path = _marker(sink)
    value = int(time.time() * 1000) if stamp_ms is None else stamp_ms
    with open(path + ".tmp", "w", encoding="ascii") as handle:
        handle.write(str(value))
    os.replace(path + ".tmp", path)
    return path


def _voicein_loaded():
    rc, out = cli._pactl("list", "short", "sources")
    return rc == 0 and any(
        line.split("\t")[1] == cli.SOURCE_NAME
        for line in out.splitlines()
        if "\t" in line
    )


def _wait_until(predicate, timeout):
    """Poll predicate; return (met, elapsed seconds)."""
    started = time.monotonic()
    while time.monotonic() - started <= timeout:
        if predicate():
            return True, time.monotonic() - started
        time.sleep(0.01)
    return predicate(), time.monotonic() - started


def _reader_env():
    """The reader environment: the HOME client.conf pin, never PULSE_SERVER."""
    env = dict(os.environ)
    for name in (
        "PULSE_SERVER",
        "PULSE_CLIENTCONFIG",
        "PULSE_RUNTIME_PATH",
        "PULSE_STATE_PATH",
        "XDG_RUNTIME_DIR",
    ):
        env.pop(name, None)
    env["AUDIODRIVER"] = "pulseaudio"
    return env


def _pcm_rms(raw):
    count = len(raw) // 2
    if count == 0:
        return 0.0
    total = sum(sample * sample for (sample,) in struct.iter_unpack("<h", raw[: count * 2]))
    return math.sqrt(total / count) / 32768.0


def _wav_rms(path):
    with wave.open(str(path)) as handle:
        assert handle.getsampwidth() == 2
        frames = handle.readframes(handle.getnframes())
    return _pcm_rms(frames)


def _tone_wav(path, seconds=0.5, freq=440):
    frames = int(48000 * seconds)
    with wave.open(str(path), "wb") as handle:
        handle.setnchannels(2)
        handle.setsampwidth(2)
        handle.setframerate(48000)
        data = b"".join(
            struct.pack("<h", int(0.8 * 32767 * math.sin(2 * math.pi * freq * i / 48000)))
            * 2
            for i in range(frames)
        )
        handle.writeframes(data)


def _assert_readers_fail(env, tmp_path):
    """With voicein absent, all three readers fail fast with No such entity."""
    rec_out = tmp_path / "fail-rec.wav"
    started = time.monotonic()
    rec = subprocess.run(
        [*REC, str(rec_out), "trim", "0", "1"],
        env=env,
        capture_output=True,
        text=True,
        timeout=5,
    )
    assert time.monotonic() - started < 1.0
    assert rec.returncode == 2
    assert "No such entity" in rec.stderr
    assert not rec_out.exists()

    started = time.monotonic()
    parec = subprocess.run(PAREC, env=env, capture_output=True, timeout=5)
    assert time.monotonic() - started < 1.0
    assert parec.returncode == 1
    assert b"No such entity" in parec.stderr
    assert parec.stdout == b""

    sox_out = tmp_path / "fail-sox.wav"
    started = time.monotonic()
    sox = subprocess.run(
        [*SOX, "-d", str(sox_out), "trim", "0", "1"],
        env=env,
        capture_output=True,
        text=True,
        timeout=5,
    )
    assert time.monotonic() - started < 1.0
    assert sox.returncode == 2
    assert "No such entity" in sox.stderr
    assert not sox_out.exists()


def _write_tone(fifo, stop, seconds=TONE_SECONDS):
    """Model the extension's sink writer: paced 440 Hz s16le mono into the FIFO."""
    deadline = time.monotonic() + seconds
    fd = None
    while not stop.is_set() and time.monotonic() < deadline:
        try:
            fd = os.open(fifo, os.O_WRONLY | os.O_NONBLOCK)
            break
        except OSError:
            time.sleep(0.01)
    if fd is None:
        return
    os.set_blocking(fd, True)
    try:
        start = time.monotonic()
        total = int(RATE * seconds)
        index = 0
        while not stop.is_set() and index < total:
            data = struct.pack(
                f"<{CHUNK}h",
                *(
                    int(12000 * math.sin(2 * math.pi * 440 * (index + offset) / RATE))
                    for offset in range(CHUNK)
                ),
            )
            os.write(fd, data)
            index += CHUNK
            target = start + index / RATE
            now = time.monotonic()
            if target > now:
                time.sleep(target - now)
    except (BrokenPipeError, OSError):
        pass
    finally:
        os.close(fd)


# -------------------------------------------------------------------------- fixtures


@pytest.fixture
def pinned_home(pulse_server, tmp_path, monkeypatch):
    """A temp HOME whose .config/pulse/client.conf carries both pin lines."""
    home = tmp_path / "home"
    conf = home / ".config" / "pulse" / "client.conf"
    conf.parent.mkdir(parents=True)
    conf.write_text(
        f"[options]\ndefault-server = {pulse_server}\ndefault-source = {cli.SOURCE_NAME}\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("PULSE_CLIENTCONFIG", raising=False)
    return conf


@pytest.fixture(autouse=True)
def clean_voicein(pulse_server, tmp_path):
    """Start and end every test with no voicein loaded in the shared daemon."""
    sink = str(tmp_path / "cleanup.fifo")

    def unload():
        try:
            os.unlink(_marker(sink))
        except OSError:
            pass
        cli._guardian_tick(sink)
        assert not _voicein_loaded()

    unload()
    yield
    unload()


@pytest.fixture
def sink(tmp_path):
    return str(tmp_path / "pulseaudio.fifo")


# ---------------------------------------------------------------------------- tests


def test_mic_off_readers_fail_fast(pinned_home, sink, tmp_path):
    assert not _voicein_loaded()

    _assert_readers_fail(_reader_env(), tmp_path)


def test_fresh_heartbeat_loads_voicein_and_readers_record(
    pulse_server, pinned_home, sink, tmp_path
):
    env = _reader_env()
    started = time.monotonic()
    _stamp(sink)
    cli._guardian_tick(sink)
    loaded, _ = _wait_until(_voicein_loaded, 0.25 - (time.monotonic() - started))
    assert loaded
    assert time.monotonic() - started <= 0.25
    assert os.path.exists(sink) and stat.S_ISFIFO(os.stat(sink).st_mode)

    stop = threading.Event()
    writer = threading.Thread(target=_write_tone, args=(sink, stop), daemon=True)
    writer.start()
    try:
        time.sleep(0.3)

        rec_out = tmp_path / "on-rec.wav"
        rec = subprocess.run(
            [*REC, str(rec_out), "trim", "0", "1"],
            env=env,
            capture_output=True,
            text=True,
            timeout=10,
        )
        assert rec.returncode == 0, rec.stderr
        assert _wav_rms(rec_out) > 0.1

        parec = subprocess.Popen(PAREC, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        time.sleep(1.2)
        parec.send_signal(signal.SIGINT)
        parec_out, parec_err = parec.communicate(timeout=5)
        assert parec.returncode == 0, parec_err.decode("utf-8", "replace")
        assert _pcm_rms(parec_out) > 0.1

        sox_out = tmp_path / "on-sox.wav"
        sox = subprocess.run(
            [*SOX, "-d", str(sox_out), "trim", "0", "1"],
            env=env,
            capture_output=True,
            text=True,
            timeout=10,
        )
        assert sox.returncode == 0, sox.stderr
        assert _wav_rms(sox_out) > 0.1
    finally:
        stop.set()
        writer.join(timeout=5)


def test_deleting_the_heartbeat_unloads_voicein_within_0_7_s(
    pulse_server, pinned_home, sink, tmp_path
):
    marker = _stamp(sink)
    cli._guardian_tick(sink)
    loaded, _ = _wait_until(_voicein_loaded, 0.25)
    assert loaded

    os.unlink(marker)
    started = time.monotonic()
    while time.monotonic() - started <= 0.7:
        cli._guardian_tick(sink)
        if not _voicein_loaded():
            break
        time.sleep(0.05)

    assert not _voicein_loaded()
    assert time.monotonic() - started <= 0.7
    _assert_readers_fail(_reader_env(), tmp_path)


def test_stale_heartbeat_unloads_within_0_7_s(pulse_server, pinned_home, sink):
    _stamp(sink)
    cli._guardian_tick(sink)
    loaded, _ = _wait_until(_voicein_loaded, 0.25)
    assert loaded

    last_write = time.monotonic()
    while time.monotonic() - last_write <= 0.7:
        cli._guardian_tick(sink)
        if not _voicein_loaded():
            break
        time.sleep(0.05)

    assert not _voicein_loaded()
    assert time.monotonic() - last_write <= 0.7


def test_playback_unaffected_while_voicein_absent(pulse_server, pinned_home, tmp_path):
    assert not _voicein_loaded()
    speaker = str(tmp_path / "speaker.fifo")
    rc, module = cli._pactl(
        "load-module",
        "module-pipe-sink",
        f"sink_name={cli.SPEAKER_SINK_NAME}",
        f"file={speaker}",
        "format=s16le",
        "rate=48000",
        "channels=2",
        "use_system_clock_for_timing=yes",
    )
    assert rc == 0
    try:
        assert cli._pactl("set-default-sink", cli.SPEAKER_SINK_NAME)[0] == 0
        tone = tmp_path / "tone.wav"
        _tone_wav(tone)
        env = _reader_env()
        raw_path = tmp_path / "speaker.raw"
        with open(raw_path, "wb") as handle:
            reader = subprocess.Popen(
                ["cat", speaker], stdout=handle, stderr=subprocess.DEVNULL, env=env
            )
            time.sleep(0.3)
            played = subprocess.run(
                ["paplay", str(tone)], env=env, capture_output=True, timeout=10
            )
            time.sleep(1.0)
        reader.terminate()
        try:
            reader.wait(timeout=2)
        except subprocess.TimeoutExpired:
            reader.kill()
            reader.wait()
        raw = raw_path.read_bytes()
    finally:
        cli._pactl("unload-module", module.strip())

    assert played.returncode == 0, played.stderr
    assert not _voicein_loaded()
    assert len(raw) > 96000
    assert _pcm_rms(raw) > 0.1


def test_client_conf_pin_is_read(pinned_home, pulse_server, tmp_path):
    env = _reader_env()
    env["PULSE_LOG"] = "4"

    info = subprocess.run(["pactl", "info"], env=env, capture_output=True, text=True, timeout=5)

    assert info.returncode == 0, info.stderr
    assert "Parsing configuration file" in info.stderr
    assert str(pinned_home) in info.stderr
    text = pinned_home.read_text(encoding="utf-8")
    assert f"default-server = {pulse_server}" in text
    assert f"default-source = {cli.SOURCE_NAME}" in text


def test_no_rec_wrapper_on_path():
    rec = shutil.which("rec")
    sox = shutil.which("sox")
    assert rec is not None and sox is not None
    assert os.path.realpath(rec) == os.path.realpath(sox)
