"""Integration tests for the out-of-scope PulseAudio + SoX recording path.

These exercise the real recorder Claude Code's /voice uses - `rec` (SoX) with
`AUDIODRIVER=pulseaudio` - against the isolated PulseAudio daemon the `pulse_server`
fixture starts, whose `module-pipe-source` reads a FIFO under the test's tmp directory.
They are skipped whenever the audio stack is not present (e.g. CI), so they never break
the unit-test gate. Every sink path here is the test's own temp path: nothing reads or
writes the lab's live voice bridge.
"""

import logging
import math
import os
import re
import shutil
import stat
import struct
import subprocess
import time
import wave

import pytest

import jupyterlab_audio_extension.cli as cli
from jupyterlab_audio_extension.sink import CAPTURE_MARKER_NAME, FifoSink

RATE = 16000
CHUNK = 320  # 20 ms of s16le mono at 16 kHz
TONE_SECONDS = 1.5

log = logging.getLogger(__name__)


def _capture_on(sink):
    """Drive the capture lifecycle: a fresh heartbeat plus one guardian reconcile tick."""
    marker = os.path.join(os.path.dirname(sink), CAPTURE_MARKER_NAME)
    with open(marker, "w", encoding="ascii") as handle:
        handle.write(str(int(time.time() * 1000)))
    cli._guardian_tick(sink)
    return marker


def _capture_off(marker, sink):
    """End the lifecycle: delete the heartbeat and reconcile once more."""
    try:
        os.unlink(marker)
    except OSError:
        pass
    cli._guardian_tick(sink)


def _daemon_up() -> bool:
    """True when the fixture has a daemon to hand the test: a runner-set PULSE_SERVER
    that answers, or the pulseaudio binary the fixture starts under /tmp."""
    if shutil.which("pactl") is None:
        return False
    if os.environ.get("PULSE_SERVER"):
        return subprocess.run(["pactl", "info"], capture_output=True).returncode == 0
    return shutil.which("pulseaudio") is not None


def _pipe_source_fifo():
    """Return the FIFO path the module-pipe-source reads from, or None."""
    res = subprocess.run(
        ["pactl", "list", "modules"], capture_output=True, text=True
    )
    if res.returncode != 0:
        return None
    in_pipe = False
    for line in res.stdout.splitlines():
        s = line.strip()
        if s.startswith("Name: module-pipe-source"):
            in_pipe = True
        elif in_pipe and s.startswith("Argument:"):
            m = re.search(r"file=(\S+)", s)
            return m.group(1) if m else None
        elif s.startswith("Name:"):
            in_pipe = False
    return None


def _max_amplitude(wav_path: str) -> float:
    res = subprocess.run(
        ["sox", wav_path, "-n", "stat"], capture_output=True, text=True
    )
    m = re.search(r"Maximum amplitude:\s+([0-9.]+)", res.stderr)
    return float(m.group(1)) if m else 0.0


def _drain(fifo: str) -> None:
    """Discard whatever sits in the pipe. PulseAudio reads the FIFO only while something
    records from the source, so tone left unread would build up across runs and play at
    the start of the next /voice recording."""
    fd = os.open(fifo, os.O_RDONLY | os.O_NONBLOCK)
    try:
        while True:
            try:
                if not os.read(fd, 65536):
                    break
            except BlockingIOError:
                break
    finally:
        os.close(fd)


def _write_tone(fifo: str, seconds: float = TONE_SECONDS) -> None:
    """Model the extension's sink writer: paced 440 Hz s16le mono into the FIFO."""
    writer = FifoSink(fifo, log)
    assert writer.start(), f"FifoSink refused {fifo}"
    try:
        total = int(RATE * seconds)
        for start in range(0, total, CHUNK):
            writer.write(
                struct.pack(
                    f"<{CHUNK}h",
                    *(
                        int(12000 * math.sin(2 * math.pi * 440 * (start + offset) / RATE))
                        for offset in range(CHUNK)
                    ),
                )
            )
            time.sleep(CHUNK / RATE)
    finally:
        writer.close()


requires_pulse = pytest.mark.skipif(
    shutil.which("rec") is None or shutil.which("sox") is None or not _daemon_up(),
    reason="isolated PulseAudio daemon (pulseaudio/pactl) and SoX (rec/sox) required",
)


@pytest.fixture
def sink(tmp_path):
    return str(tmp_path / "pulseaudio.fifo")


@requires_pulse
def test_rec_probe_with_audiodriver_pulseaudio(pulse_server):
    # Exactly the probe Claude runs: `rec --version`. With AUDIODRIVER=pulseaudio it must
    # exit 0, otherwise /voice reports "could not find a working audio recorder".
    env = dict(os.environ, AUDIODRIVER="pulseaudio")
    result = subprocess.run(
        ["rec", "--version"], env=env, capture_output=True, text=True
    )
    assert result.returncode == 0, result.stderr


@requires_pulse
def test_fifo_exists_where_the_source_reads_it(pulse_server, sink):
    # The module-pipe-source declares a FIFO path; that file must actually exist and be a
    # FIFO - i.e. the sink was created in the place the recording side reads from. The
    # extension's c.AudioCapture.sink_path must point at this same path to deliver audio.
    # The source exists only while capture runs, so drive the capture lifecycle first.
    marker = _capture_on(sink)
    try:
        fifo = _pipe_source_fifo()
        assert fifo is not None, "no module-pipe-source loaded"
        assert fifo == sink, f"pipe-source reads {fifo}, extension writes {sink}"
        assert os.path.exists(fifo), f"sink FIFO {fifo} does not exist"
        assert stat.S_ISFIFO(os.stat(fifo).st_mode), f"{fifo} is not a FIFO"
    finally:
        _capture_off(marker, sink)


@requires_pulse
def test_round_trip_fifo_to_recorder(pulse_server, sink, tmp_path):
    # Full chain: push a loud tone into the sink FIFO through the extension's FifoSink
    # (the browser/server end) and record from the default PulseAudio source with
    # AUDIODRIVER=pulseaudio (the /voice end). The captured audio must be clearly
    # non-silent, proving data crosses FIFO -> pulse -> SoX. Silence is ~0.0004 max
    # amplitude; a tone is orders of magnitude higher. The guardian loads voicein only
    # while a capture heartbeat is fresh, so drive the capture lifecycle first.
    marker = _capture_on(sink)
    try:
        fifo = _pipe_source_fifo()
        assert fifo is not None, "no module-pipe-source loaded"
        assert fifo == sink, f"pipe-source reads {fifo}, extension writes {sink}"
        assert stat.S_ISFIFO(os.stat(fifo).st_mode), f"{fifo} is not a FIFO"

        _drain(fifo)
        out = tmp_path / "cap.wav"
        env = dict(os.environ, AUDIODRIVER="pulseaudio")
        # rec attaches before the tone is written: a daemon with the voicedrain loopback
        # reads the FIFO at once, so a tone written before rec connects never reaches it.
        proc = subprocess.Popen(
            ["rec", "-c", "1", "-r", "16000", "-b", "16", str(out), "trim", "0", "1"],
            env=env,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            # rec prints its input banner once it has attached to the source; a tone
            # written before that attaches is lost. Read the line, never sleep on it.
            while True:
                line = proc.stderr.readline()
                if not line or "Input File" in line:
                    break
            assert "Input File" in line and "pulseaudio" in line, line
            _write_tone(fifo)
            _, err = proc.communicate(timeout=10)
            assert proc.returncode == 0, err
            with wave.open(str(out)) as w:
                assert w.getframerate() == 16000
                assert w.getnchannels() == 1
                assert w.getsampwidth() == 2  # s16le
            assert _max_amplitude(str(out)) > 0.01, "captured audio is silent - chain broken"
        finally:
            proc.kill()  # rec ignores SIGTERM; a late attach must fail the test, not hang it
            proc.wait()
            _drain(fifo)
    finally:
        _capture_off(marker, sink)
