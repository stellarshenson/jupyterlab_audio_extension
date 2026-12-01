"""Integration tests for the PATH-first rec gate against an isolated PulseAudio daemon.

The gate refuses a PulseAudio recording while the extension's capture heartbeat is missing
or stale, and execs the real rec otherwise. Every test renders its own gate into the
test's temporary bin directory; /usr/local/bin is never touched.
"""

import math
import os
import shutil
import struct
import subprocess
import threading
import time
import wave

import pytest

import jupyterlab_audio_extension.cli as cli
from jupyterlab_audio_extension.sink import CAPTURE_MARKER_NAME

REFUSAL = "microphone capture is not running"

requires_rec = pytest.mark.skipif(
    shutil.which("sox") is None or cli._real_rec() == "",
    reason="SoX (sox/rec) required",
)


def _marker(fifo):
    return os.path.join(os.path.dirname(fifo), CAPTURE_MARKER_NAME)


def _write_stamp(fifo, stamp_ms):
    """Write the heartbeat atomically, as the extension does."""
    marker = _marker(fifo)
    with open(marker + ".tmp", "w", encoding="ascii") as handle:
        handle.write(str(stamp_ms))
    os.replace(marker + ".tmp", marker)


@pytest.fixture
def pipe_source(pulse_server, tmp_path):
    """Load what cli.start loads: voicein, the voicedrain null sink and its loopback."""
    fifo = str(tmp_path / "voicein.fifo")
    modules = []

    def load(*args):
        result = subprocess.run(
            ["pactl", "load-module", *args], check=True, capture_output=True, text=True
        )
        modules.append(result.stdout.strip())

    load(
        "module-pipe-source",
        "source_name=voicein",
        f"file={fifo}",
        "format=s16le",
        "rate=16000",
        "channels=1",
    )
    load("module-null-sink", "sink_name=voicedrain")
    load("module-loopback", "source=voicein", "sink=voicedrain")
    subprocess.run(
        ["pactl", "set-default-source", "voicein"], check=True, capture_output=True
    )
    yield fifo
    for module in reversed(modules):
        subprocess.run(["pactl", "unload-module", module], capture_output=True)


def _gate(tmp_path, fifo):
    """Render the gate into tmp_path/bin; return that directory."""
    real = cli._real_rec()
    assert real, "no real rec on PATH"
    bindir = tmp_path / "bin"
    bindir.mkdir()
    gate = bindir / "rec"
    gate.write_text(cli._render_rec_gate(fifo, real))
    gate.chmod(0o755)
    return bindir


def _record_with_gate(bindir, out):
    """Run the gated rec through PATH; return (result, elapsed seconds)."""
    env = dict(
        os.environ,
        PATH=str(bindir) + os.pathsep + os.environ.get("PATH", ""),
        AUDIODRIVER="pulseaudio",
    )
    started = time.monotonic()
    result = subprocess.run(
        ["rec", "-q", "-r", "16000", "-c", "1", "-b", "16", str(out), "trim", "0", "1"],
        env=env,
        capture_output=True,
        text=True,
        timeout=3,
    )
    return result, time.monotonic() - started


@requires_rec
def test_rec_refused_without_capture(pulse_server, pipe_source, tmp_path):
    bindir = _gate(tmp_path, pipe_source)
    out = tmp_path / "out.wav"

    result, elapsed = _record_with_gate(bindir, out)

    assert result.returncode != 0
    assert elapsed < 1.0
    assert REFUSAL in result.stderr
    assert not out.exists()


@requires_rec
def test_rec_refused_with_a_stale_marker(pulse_server, pipe_source, tmp_path):
    bindir = _gate(tmp_path, pipe_source)
    _write_stamp(pipe_source, int(time.time() * 1000) - 5000)
    out = tmp_path / "out.wav"

    result, elapsed = _record_with_gate(bindir, out)

    assert result.returncode != 0
    assert elapsed < 1.0
    assert REFUSAL in result.stderr
    assert not out.exists()


@requires_rec
def test_rec_records_with_capture_on(pulse_server, pipe_source, tmp_path):
    bindir = _gate(tmp_path, pipe_source)
    _write_stamp(pipe_source, int(time.time() * 1000))
    stop = threading.Event()

    def refresh():
        while not stop.wait(0.1):
            _write_stamp(pipe_source, int(time.time() * 1000))

    def tone():
        rate, chunk = 16000, 320  # 20 ms of audio per chunk
        fd = os.open(pipe_source, os.O_WRONLY)
        try:
            for index in range(int(rate * 3 / chunk)):
                if stop.is_set():
                    break
                samples = b"".join(
                    struct.pack(
                        "<h",
                        int(
                            0.5
                            * 32767
                            * math.sin(
                                2 * math.pi * 440 * (index * chunk + offset) / rate
                            )
                        ),
                    )
                    for offset in range(chunk)
                )
                os.write(fd, samples)
                time.sleep(0.02)
        finally:
            os.close(fd)

    threads = [
        threading.Thread(target=refresh, daemon=True),
        threading.Thread(target=tone, daemon=True),
    ]
    for thread in threads:
        thread.start()
    time.sleep(0.2)  # the writer attached and the heartbeat is fresh
    out = tmp_path / "out.wav"
    try:
        result, _elapsed = _record_with_gate(bindir, out)
    finally:
        stop.set()
        for thread in threads:
            thread.join(timeout=5)

    assert result.returncode == 0, result.stderr
    with wave.open(str(out)) as handle:
        assert handle.getframerate() == 16000
        assert handle.getnchannels() == 1
        assert handle.getsampwidth() == 2
        frames = handle.readframes(handle.getnframes())
    peak = max(abs(value) for value in struct.unpack(f"<{len(frames) // 2}h", frames))
    assert peak / 32767 > 0.01


@requires_rec
def test_rec_probe_passes_with_capture_off(tmp_path):
    bindir = _gate(tmp_path, str(tmp_path / "voicein.fifo"))
    env = dict(
        os.environ,
        PATH=str(bindir) + os.pathsep + os.environ.get("PATH", ""),
        AUDIODRIVER="pulseaudio",
    )

    result = subprocess.run(
        ["rec", "--version"], env=env, capture_output=True, text=True, timeout=3
    )

    assert result.returncode == 0
