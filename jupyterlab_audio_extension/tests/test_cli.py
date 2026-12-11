import argparse
import ast
import http.server
import json
import os
import pathlib
import re
import socket
import subprocess
import sys
import threading
import time

import pytest

import jupyterlab_audio_extension.cli as cli
from jupyterlab_audio_extension import _sink_path
from jupyterlab_audio_extension.sink import CAPTURE_MARKER_NAME
from jupyterlab_audio_extension.speaker import STOP_MARKER_NAME


@pytest.fixture(autouse=True)
def _clear_pulse_clientconfig(monkeypatch):
    """No test may read or write a developer's PULSE_CLIENTCONFIG override file."""
    monkeypatch.delenv("PULSE_CLIENTCONFIG", raising=False)


def _temp_install_targets(monkeypatch, tmp_path):
    """Keep install inside the test: no real client.conf write, no /usr/local/bin/rec touch."""
    monkeypatch.setattr(cli, "USER_PULSE_CLIENT_CONF", str(tmp_path / "pulse-client.conf"))
    monkeypatch.setattr(cli, "OLD_REC_GATE_PATH", str(tmp_path / "rec"))


def test_install_dry_run_uses_apt_never_conda(tmp_path, capsys, monkeypatch):
    _temp_install_targets(monkeypatch, tmp_path)
    monkeypatch.setattr(cli, "_COLOR", False)
    # even when conda is present, install must never use it: conda-forge sox lacks the
    # pulseaudio driver, so the recorder always comes from the Debian sox + libsox-fmt-pulse
    monkeypatch.setattr(cli.shutil, "which", lambda name: "/usr/bin/" + name)
    rc = cli.main(["install", "--dry-run", "--sink-path", "/run/voice/pulseaudio.fifo"])
    out = capsys.readouterr().out

    assert rc == 0
    assert "DRY RUN" in out
    assert "conda" not in out.lower()
    assert "apt-get update" in out
    assert "apt-get install" in out and "libsox-fmt-pulse" in out
    assert "/run/voice/pulseaudio.fifo" in out
    # install must NOT start the daemon or load the source - it advises `start` instead
    assert "module-pipe-source" not in out
    assert "set-default-source" not in out
    assert "start" in out


def test_install_dry_run_lists_all_apt_packages(tmp_path, capsys, monkeypatch):
    _temp_install_targets(monkeypatch, tmp_path)
    monkeypatch.setattr(cli, "_COLOR", False)
    monkeypatch.setattr(cli.shutil, "which", lambda name: None)
    rc = cli.main(["install", "--dry-run"])
    out = capsys.readouterr().out

    assert rc == 0
    for pkg in ("pulseaudio", "pulseaudio-utils", "sox", "libsox-fmt-pulse"):
        assert pkg in out


@pytest.mark.parametrize(
    "failing, rc",
    [(None, 0), ("apt-get update", 1), ("apt-get install", 1), ("install -d", 1), ("sh -c", 1)],
)
def test_install_with_apt_get_exits_1_only_when_a_command_it_runs_fails(tmp_path, monkeypatch, failing, rc):
    _temp_install_targets(monkeypatch, tmp_path)
    monkeypatch.setattr(
        cli, "_run", lambda cmd, **kw: 100 if failing and " ".join(cmd).startswith(failing) else 0
    )
    monkeypatch.setattr(cli.shutil, "which", lambda name: "/usr/bin/" + name)
    monkeypatch.setattr(cli, "_jupyter_server_config", lambda: str(tmp_path / "jupyter_server_config.py"))
    sink = str(tmp_path / "voice" / "pulseaudio.fifo")  # a missing directory, so install -d runs

    assert cli.main(["install", "--sink-path", sink]) == rc


def test_install_prints_done_only_when_no_step_failed(tmp_path, capsys, monkeypatch):
    # DEF-CLI-14: after a failed step install says it failed instead of 'Done.' and the next steps.
    _temp_install_targets(monkeypatch, tmp_path)
    monkeypatch.setattr(cli, "_COLOR", False)
    monkeypatch.setattr(cli.shutil, "which", lambda name: "/usr/bin/" + name)
    monkeypatch.setattr(cli, "_jupyter_server_config", lambda: str(tmp_path / "jupyter_server_config.py"))
    sink = str(tmp_path / "pulseaudio.fifo")
    failed = "install failed - fix the errors above and run install again"

    monkeypatch.setattr(cli, "_run", lambda cmd, **kw: 100 if cmd[:2] == ["apt-get", "update"] else 0)
    assert cli.main(["install", "--sink-path", sink]) == 1
    out = capsys.readouterr().out
    assert failed in out and "Done." not in out and "start -d" not in out

    monkeypatch.setattr(cli, "_run", lambda cmd, **kw: 0)
    assert cli.main(["install", "--sink-path", sink]) == 0
    out = capsys.readouterr().out
    assert failed not in out and "Done." in out


@pytest.mark.parametrize("present, rc", [(True, 0), (False, 1)])
def test_install_without_apt_get_fails_only_when_a_package_is_missing(
    tmp_path, capsys, monkeypatch, present, rc
):
    # DEF-CLI-15: with no apt-get, install cannot add a missing package, so install fails.
    _temp_install_targets(monkeypatch, tmp_path)
    monkeypatch.setattr(cli, "_COLOR", False)
    monkeypatch.setattr(cli, "_run", lambda cmd, **kw: 0)
    monkeypatch.setattr(
        cli.shutil, "which", lambda name: None if name == "apt-get" else "/usr/bin/" + name
    )
    monkeypatch.setattr(cli, "_sox_has_pulse", lambda: present)
    monkeypatch.setattr(cli, "_jupyter_server_config", lambda: str(tmp_path / "jupyter_server_config.py"))

    assert cli.main(["install", "--sink-path", str(tmp_path / "pulseaudio.fifo")]) == rc
    assert ("Done." in capsys.readouterr().out) == present


def test_a_saved_voice_capture_sink_path_is_used_when_the_new_key_is_absent():
    # The 1.1.8 config wrote c.VoiceCapture.sink_path; the renamed extension must honour it.
    from traitlets.config import Config

    assert _sink_path(Config({"VoiceCapture": {"sink_path": "/old.fifo"}})) == "/old.fifo"


def test_the_audio_capture_sink_path_wins_over_the_saved_voice_capture_one():
    from traitlets.config import Config

    config = Config(
        {
            "VoiceCapture": {"sink_path": "/old.fifo"},
            "AudioCapture": {"sink_path": "/new.fifo"},
        }
    )
    assert _sink_path(config) == "/new.fifo"


def test_a_config_with_only_the_saved_voice_capture_line_is_left_untouched(tmp_path, capsys):
    cfg = tmp_path / "jupyter_server_config.py"
    cfg.write_text('c.VoiceCapture.sink_path = "/custom/voice.fifo"\n')

    cli._write_sink_config(str(cfg), "/run/voice/pulseaudio.fifo", dry=False)

    assert cfg.read_text() == 'c.VoiceCapture.sink_path = "/custom/voice.fifo"\n'
    assert "sink_path already set" in capsys.readouterr().out


def test_validate_reports_missing_and_prints_config(capsys, monkeypatch):
    monkeypatch.setattr(cli, "_COLOR", False)
    monkeypatch.setattr(cli.shutil, "which", lambda name: None)
    monkeypatch.setattr(cli, "_pactl", lambda *a: (1, ""))
    monkeypatch.setattr(cli, "_sox_has_pulse", lambda: False)
    monkeypatch.setattr(cli.os.path, "isdir", lambda p: False)
    monkeypatch.setattr(cli, "_is_fifo", lambda p: False)
    monkeypatch.setattr(cli, "_capture_active", lambda sink: False)
    monkeypatch.setattr(cli, "_guardian_running", lambda sink: False)
    monkeypatch.setattr(cli, "_client_conf_has_default_server", lambda: False)
    monkeypatch.setattr(cli, "_client_conf_has_default_source", lambda: False)
    monkeypatch.delenv("AUDIODRIVER", raising=False)

    rc = cli.main(["validate"])
    out = capsys.readouterr().out

    assert rc == 1  # something missing
    assert "[MISS]" in out
    assert 'c.AudioCapture.sink_path = "/run/voice/pulseaudio.fifo"' in out
    assert "AUDIODRIVER=pulseaudio" in out


def test_validate_passes_when_everything_present(capsys, monkeypatch):
    monkeypatch.setattr(cli, "_COLOR", False)
    monkeypatch.setattr(cli.shutil, "which", lambda name: "/usr/bin/" + name)
    monkeypatch.setattr(cli, "_sox_has_pulse", lambda: True)
    monkeypatch.setattr(cli.os.path, "isdir", lambda p: True)
    monkeypatch.setattr(cli, "_is_fifo", lambda p: True)
    monkeypatch.setattr(cli, "_capture_active", lambda sink: True)
    monkeypatch.setattr(cli, "_guardian_running", lambda sink: True)
    monkeypatch.setattr(cli, "_client_conf_has_default_server", lambda: True)
    monkeypatch.setattr(cli, "_client_conf_has_default_source", lambda: True)
    monkeypatch.setenv("AUDIODRIVER", "pulseaudio")

    def fake_pactl(*args):
        if args and args[0] == "info":
            return 0, (
                f"Server String: x\nDefault Source: {cli.SOURCE_NAME}\n"
                f"Default Sink: {cli.SPEAKER_SINK_NAME}\n"
            )
        return 0, (
            f"1\t{cli.SOURCE_NAME}\tmodule-pipe-source.c\ts16le 1ch 16000Hz\n"
            f"2\t{cli.SPEAKER_SINK_NAME}\tmodule-pipe-sink.c\ts16le 2ch 48000Hz\n"
        )

    monkeypatch.setattr(cli, "_pactl", fake_pactl)

    rc = cli.main(["validate"])
    out = capsys.readouterr().out

    assert rc == 0
    assert "[MISS]" not in out
    assert "All components in place." in out


def test_validate_json_is_machine_readable(capsys, monkeypatch):
    monkeypatch.setattr(cli.shutil, "which", lambda name: None)
    monkeypatch.setattr(cli, "_pactl", lambda *a: (1, ""))
    monkeypatch.setattr(cli, "_sox_has_pulse", lambda: False)
    monkeypatch.setattr(cli.os.path, "isdir", lambda p: False)
    monkeypatch.setattr(cli, "_is_fifo", lambda p: False)
    monkeypatch.setattr(cli, "_capture_active", lambda sink: False)
    monkeypatch.setattr(cli, "_guardian_running", lambda sink: False)
    monkeypatch.setattr(cli, "_client_conf_has_default_server", lambda: False)
    monkeypatch.setattr(cli, "_client_conf_has_default_source", lambda: False)
    monkeypatch.delenv("AUDIODRIVER", raising=False)

    rc = cli.main(["validate", "--json"])
    out = capsys.readouterr().out

    data = json.loads(out)  # must parse cleanly - no colour codes, no surrounding prose
    assert rc == 1
    assert data["ok"] is False
    assert data["sink_path"] == "/run/voice/pulseaudio.fifo"
    assert any(
        c["name"] == "sox pulseaudio driver" and c["ok"] is False for c in data["checks"]
    )
    assert data["missing"]  # at least one missing entry
    assert "\x1b[" not in out  # no ANSI escape sequences in JSON output


def test_validate_json_all_present_exits_zero(capsys, monkeypatch):
    monkeypatch.setattr(cli.shutil, "which", lambda name: "/usr/bin/" + name)
    monkeypatch.setattr(cli, "_sox_has_pulse", lambda: True)
    monkeypatch.setattr(cli.os.path, "isdir", lambda p: True)
    monkeypatch.setattr(cli, "_is_fifo", lambda p: True)
    monkeypatch.setattr(cli, "_capture_active", lambda sink: True)
    monkeypatch.setattr(cli, "_guardian_running", lambda sink: True)
    monkeypatch.setattr(cli, "_client_conf_has_default_server", lambda: True)
    monkeypatch.setattr(cli, "_client_conf_has_default_source", lambda: True)
    monkeypatch.setenv("AUDIODRIVER", "pulseaudio")

    def fake_pactl(*args):
        if args and args[0] == "info":
            return 0, (
                f"Default Source: {cli.SOURCE_NAME}\nDefault Sink: {cli.SPEAKER_SINK_NAME}\n"
            )
        return 0, (
            f"1\t{cli.SOURCE_NAME}\tmodule-pipe-source.c\ts16le 1ch 16000Hz\n"
            f"2\t{cli.SPEAKER_SINK_NAME}\tmodule-pipe-sink.c\ts16le 2ch 48000Hz\n"
        )

    monkeypatch.setattr(cli, "_pactl", fake_pactl)

    rc = cli.main(["validate", "--json"])
    data = json.loads(capsys.readouterr().out)

    assert rc == 0
    assert data["ok"] is True
    assert data["missing"] == []


def _status_all_present(monkeypatch):
    """Every status row present, without running a command or querying a real daemon."""
    monkeypatch.setattr(cli, "_COLOR", False)
    monkeypatch.setattr(cli.shutil, "which", lambda name: "/usr/bin/" + name)
    monkeypatch.setattr(cli, "_sox_has_pulse", lambda: True)
    monkeypatch.setattr(
        cli,
        "_distribution_check",
        lambda: ("distribution jupyterlab_audio_extension 9.9.9", True, ""),
    )
    monkeypatch.setattr(cli.os.path, "isdir", lambda p: True)
    monkeypatch.setattr(cli, "_is_fifo", lambda p: True)
    monkeypatch.setattr(cli, "_capture_active", lambda sink: True)
    monkeypatch.setattr(cli, "_guardian_running", lambda sink: True)
    monkeypatch.setattr(cli, "_client_conf_has_default_server", lambda: True)
    monkeypatch.setattr(cli, "_client_conf_has_default_source", lambda: True)
    monkeypatch.setenv("AUDIODRIVER", "pulseaudio")

    def fake_pactl(*args, **kwargs):
        assert kwargs.get("pin_server") is True
        if args and args[0] == "info":
            return 0, (
                f"Default Source: {cli.SOURCE_NAME}\nDefault Sink: {cli.SPEAKER_SINK_NAME}\n"
            )
        return 0, (
            f"1\t{cli.SOURCE_NAME}\tmodule-pipe-source.c\ts16le 1ch 16000Hz\n"
            f"2\t{cli.SPEAKER_SINK_NAME}\tmodule-pipe-sink.c\ts16le 2ch 48000Hz\n"
        )

    monkeypatch.setattr(cli, "_pactl", fake_pactl)

    def never(*args, **kwargs):
        raise AssertionError("status must not run a command")

    monkeypatch.setattr(cli, "_run", never)
    monkeypatch.setattr(cli.subprocess, "run", never)


STATUS_ROWS = (
    "distribution jupyterlab_audio_extension 9.9.9",
    "pulseaudio",
    "pulseaudio-utils (pactl)",
    "sox (rec)",
    "libsox-fmt-pulse (SoX PulseAudio driver)",
    "runtime dir /run/voice",
    "FIFO /run/voice/pulseaudio.fifo",
    "PulseAudio daemon reachable",
    "source guardian running",
    "source 'voicein' connected",
    "default source is 'voicein'",
    "speaker FIFO /run/voice/speaker.fifo",
    "sink 'voiceout' connected",
    "default sink is 'voiceout'",
    "default-server in client.conf",
    "default-source pin in ~/.config/pulse/client.conf",
    "AUDIODRIVER=pulseaudio in this env",
)


def test_status_all_present_exits_zero_and_lists_every_row(capsys, monkeypatch):
    _status_all_present(monkeypatch)

    assert cli.main(["status"]) == 0

    out = capsys.readouterr().out
    for row in STATUS_ROWS:
        assert f"[ OK ]  {row}" in out
    assert "[MISS]" not in out
    assert "All required software is present." in out
    assert "All components in place." in out
    assert "conda install" not in out and "apt-get install" not in out


def test_status_missing_component_exits_one_and_names_its_fix(capsys, monkeypatch):
    _status_all_present(monkeypatch)
    monkeypatch.setattr(cli, "_is_fifo", lambda p: p != "/run/voice/speaker.fifo")

    assert cli.main(["status"]) == 1

    out = capsys.readouterr().out
    assert "[MISS]  speaker FIFO /run/voice/speaker.fifo" in out
    assert "speaker FIFO /run/voice/speaker.fifo:" in out
    assert "created by module-pipe-sink: jupyterlab_audio start" in out
    assert "Some components are missing (see above)." in out


def test_status_reports_missing_distribution_metadata(capsys, monkeypatch):
    _status_all_present(monkeypatch)
    monkeypatch.setattr(
        cli,
        "_distribution_check",
        lambda: (
            "distribution jupyterlab_audio_extension (metadata unavailable)",
            False,
            "pip install jupyterlab-audio-extension",
        ),
    )

    assert cli.main(["status"]) == 1

    out = capsys.readouterr().out
    assert "[MISS]  distribution jupyterlab_audio_extension (metadata unavailable)" in out
    assert "pip install jupyterlab-audio-extension" in out


@pytest.mark.parametrize(
    "missing, label, apt, conda",
    [
        (
            "pulseaudio",
            "pulseaudio",
            "sudo apt-get install -y pulseaudio",
            "conda install -c conda-forge pulseaudio",
        ),
        (
            "pactl",
            "pulseaudio-utils (pactl)",
            "sudo apt-get install -y pulseaudio-utils",
            "conda install -c conda-forge pulseaudio",
        ),
        (
            "rec",
            "sox (rec)",
            "sudo apt-get install -y sox",
            "conda install -c conda-forge sox",
        ),
    ],
)
def test_status_missing_package_prints_apt_and_conda_examples(
    capsys, monkeypatch, missing, label, apt, conda
):
    _status_all_present(monkeypatch)
    monkeypatch.setattr(
        cli.shutil, "which", lambda name: None if name == missing else "/usr/bin/" + name
    )

    assert cli.main(["status"]) == 1

    out = capsys.readouterr().out
    assert f"[MISS]  {label}" in out
    assert f"apt:   {apt}" in out
    assert f"conda: {conda}" in out
    assert "conda-forge SoX lacks the PulseAudio driver" in " ".join(out.split())


def test_status_missing_sox_driver_prints_examples_and_the_caveat(capsys, monkeypatch):
    _status_all_present(monkeypatch)
    monkeypatch.setattr(cli, "_sox_has_pulse", lambda: False)

    assert cli.main(["status"]) == 1

    out = capsys.readouterr().out
    assert "[MISS]  libsox-fmt-pulse (SoX PulseAudio driver)" in out
    assert "apt:   sudo apt-get install -y libsox-fmt-pulse" in out
    assert "conda: conda install -c conda-forge sox" in out
    assert "conda-forge SoX lacks the PulseAudio driver" in " ".join(out.split())


def test_status_json_carries_the_same_rows_and_examples(capsys, monkeypatch):
    _status_all_present(monkeypatch)
    monkeypatch.setattr(cli, "_sox_has_pulse", lambda: False)

    rc = cli.main(["status", "--json"])
    out = capsys.readouterr().out
    data = json.loads(out)

    assert rc == 1
    assert data["ok"] is False
    assert data["sink_path"] == "/run/voice/pulseaudio.fifo"
    assert data["distribution"] == {
        "name": "distribution jupyterlab_audio_extension 9.9.9",
        "ok": True,
        "fix": None,
    }
    assert [row["name"] for row in data["software"]] == [
        "pulseaudio",
        "pulseaudio-utils (pactl)",
        "sox (rec)",
        "libsox-fmt-pulse (SoX PulseAudio driver)",
    ]
    driver = next(row for row in data["software"] if not row["ok"])
    assert driver["apt"] == "sudo apt-get install -y libsox-fmt-pulse"
    assert driver["conda"] == "conda install -c conda-forge sox"
    assert all(row["apt"].startswith("sudo apt-get install -y ") for row in data["software"])
    assert all(row["conda"].startswith("conda install -c conda-forge ") for row in data["software"])
    assert [row["name"] for row in data["checks"]] == [
        "runtime dir /run/voice",
        "FIFO /run/voice/pulseaudio.fifo",
        "PulseAudio daemon reachable",
        "source guardian running",
        "source 'voicein' connected",
        "default source is 'voicein'",
        "speaker FIFO /run/voice/speaker.fifo",
        "sink 'voiceout' connected",
        "default sink is 'voiceout'",
        "default-server in client.conf",
        "default-source pin in ~/.config/pulse/client.conf",
        "AUDIODRIVER=pulseaudio in this env",
    ]
    assert all(row["ok"] for row in data["checks"])
    assert "\x1b[" not in out


def test_pactl_pins_pulse_server_to_the_cli_socket_only_when_asked(monkeypatch):
    envs = []

    def fake_run(cmd, **kwargs):
        envs.append(kwargs["env"])
        return cli.subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.delenv("PULSE_SERVER", raising=False)
    monkeypatch.setattr(cli.subprocess, "run", fake_run)

    cli._pactl("info", pin_server=True)
    cli._pactl("info")

    assert envs[0]["PULSE_SERVER"] == f"unix:{cli.PULSE_SOCKET}"
    assert "PULSE_SERVER" not in envs[1]


def test_status_help_and_the_top_level_help_list_the_command(capsys):
    usage = _help(capsys).split("\n", 1)[0]
    for command in ("install", "validate", "status", "start", "stop", "player"):
        assert command in usage

    out = _help(capsys, "status")
    assert "examples:\n  jupyterlab_audio status" in out
    assert "jupyterlab_audio status --json" in out


def _record_runs(monkeypatch):
    """Record the commands start would run, without running any of them or querying a
    daemon."""
    runs = []
    monkeypatch.setattr(cli, "_run", lambda cmd, **kw: runs.append(cmd) or 0)
    monkeypatch.setattr(cli, "_pactl", lambda *a: (1, ""))
    return runs


def test_start_never_loads_the_capture_modules(tmp_path, monkeypatch):
    # The source guardian owns voicein; start loads only the speaker sink.
    runs = _record_runs(monkeypatch)
    monkeypatch.setattr(cli, "_daemon_running", lambda: True)
    monkeypatch.setattr(cli, "_sink_loaded", lambda: True)

    cli._start_pulse_and_source(str(tmp_path / "pulseaudio.fifo"), dry=False)

    assert not any(
        "module-pipe-source" in cmd or "module-null-sink" in cmd or "module-loopback" in cmd
        for cmd in runs
    )


def test_start_starts_the_source_guardian(tmp_path, capsys, monkeypatch):
    sink = str(tmp_path / "pulseaudio.fifo")
    monkeypatch.setattr(cli, "_start_pulse_and_source", lambda sink, dry: None)
    monkeypatch.setattr(cli, "_daemon_running", lambda: True)
    monkeypatch.setattr(cli, "_sink_loaded", lambda: True)
    started = []
    monkeypatch.setattr(cli, "_start_guardian", lambda s: started.append(s) or True)
    monkeypatch.setattr(cli, "_guardian_running", lambda s: True)

    assert cli.main(["start", "-d", "--sink-path", sink]) == 0

    assert started == [sink]
    assert "source guardian" in capsys.readouterr().out


def test_start_exits_1_when_the_source_guardian_did_not_start(tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(cli, "_start_pulse_and_source", lambda sink, dry: None)
    monkeypatch.setattr(cli, "_daemon_running", lambda: True)
    monkeypatch.setattr(cli, "_sink_loaded", lambda: True)
    monkeypatch.setattr(cli, "_start_guardian", lambda s: False)
    monkeypatch.setattr(cli, "_guardian_running", lambda s: False)

    rc = cli.main(["start", "-d", "--sink-path", str(tmp_path / "pulseaudio.fifo")])

    assert rc == 1
    assert "validate" in capsys.readouterr().out


SPEAKER_LOAD = [
    "pactl",
    "load-module",
    "module-pipe-sink",
    "sink_name=voiceout",
    "file={}",
    "format=s16le",
    "rate=48000",
    "channels=2",
    "use_system_clock_for_timing=yes",
]


def _speaker_load(sink_dir):
    return [arg.format(os.path.join(sink_dir, "speaker.fifo")) for arg in SPEAKER_LOAD]


def test_start_loads_voiceout_as_the_default_sink_then_suspend_on_idle(tmp_path, monkeypatch):
    runs = _record_runs(monkeypatch)
    monkeypatch.setattr(cli, "_daemon_running", lambda: True)

    cli._start_pulse_and_source(str(tmp_path / "pulseaudio.fifo"), dry=False)

    load = runs.index(_speaker_load(str(tmp_path)))
    default = runs.index(["pactl", "set-default-sink", "voiceout"])
    suspend = runs.index(["pactl", "load-module", "module-suspend-on-idle"])
    assert load < default < suspend


def test_start_keeps_a_loaded_suspend_on_idle(tmp_path, monkeypatch):
    runs = _record_runs(monkeypatch)
    monkeypatch.setattr(cli, "_daemon_running", lambda: True)
    monkeypatch.setattr(cli, "_pactl", lambda *a: (0, "7\tmodule-suspend-on-idle\t\t\n"))

    cli._start_pulse_and_source(str(tmp_path / "pulseaudio.fifo"), dry=False)

    assert ["pactl", "load-module", "module-suspend-on-idle"] not in runs


def test_start_removes_a_leftover_speaker_fifo_before_loading_voiceout(tmp_path, monkeypatch):
    speaker = str(tmp_path / "speaker.fifo")
    os.mkfifo(speaker)
    runs = _record_runs(monkeypatch)
    monkeypatch.setattr(cli, "_daemon_running", lambda: True)

    cli._start_pulse_and_source(str(tmp_path / "pulseaudio.fifo"), dry=False)

    assert ["rm", "-f", speaker] in runs[: runs.index(_speaker_load(str(tmp_path)))]


def test_start_loads_voiceout_on_a_running_daemon_that_lacks_it(tmp_path, monkeypatch):
    # The daemon runs but has no voiceout, as after a daemon-only start.
    runs = _record_runs(monkeypatch)
    monkeypatch.setattr(cli, "_daemon_running", lambda: True)

    cli._start_pulse_and_source(str(tmp_path / "pulseaudio.fifo"), dry=False)

    assert _speaker_load(str(tmp_path)) in runs
    assert not any("module-pipe-source" in cmd for cmd in runs)


def test_start_exits_1_when_voiceout_did_not_load(tmp_path, capsys, monkeypatch):
    _record_runs(monkeypatch)
    monkeypatch.setattr(cli, "_daemon_running", lambda: True)
    monkeypatch.setattr(cli, "_sink_loaded", lambda: False)

    rc = cli.main(["start", "-d", "--sink-path", str(tmp_path / "pulseaudio.fifo")])

    assert rc == 1
    assert "voiceout" in capsys.readouterr().out


def test_stop_records_the_stop_marker_beside_the_sink(tmp_path, capsys, monkeypatch):
    # ACC-PLAYER-80: a deliberate shutdown is recorded so the player reports the sink off.
    sink = str(tmp_path / "pulseaudio.fifo")
    monkeypatch.setattr(cli, "_daemon_running", lambda: True)
    monkeypatch.setattr(cli, "_stop_daemon", lambda: 0)

    assert cli.main(["stop", "--sink-path", sink]) == 0

    assert (tmp_path / STOP_MARKER_NAME).is_file()
    assert "shut down" in capsys.readouterr().out


def test_stop_records_the_stop_marker_when_the_daemon_is_already_down(
    tmp_path, capsys, monkeypatch
):
    # A daemon already down plus a stale FIFO must not read ready after a deliberate stop.
    sink = str(tmp_path / "pulseaudio.fifo")
    monkeypatch.setattr(cli, "_daemon_running", lambda: False)

    assert cli.main(["stop", "--sink-path", sink]) == 0

    assert (tmp_path / STOP_MARKER_NAME).is_file()
    assert "shut down" in capsys.readouterr().out


def test_stop_writes_no_marker_when_the_kill_fails(tmp_path, capsys, monkeypatch):
    # A failed kill must not claim the audio is shut down.
    sink = str(tmp_path / "pulseaudio.fifo")
    monkeypatch.setattr(cli, "_daemon_running", lambda: True)
    monkeypatch.setattr(cli, "_stop_daemon", lambda: 1)

    assert cli.main(["stop", "--sink-path", sink]) == 1

    assert not (tmp_path / STOP_MARKER_NAME).exists()
    assert "shut down" not in capsys.readouterr().out


def test_interrupted_start_records_the_stop_marker(tmp_path, capsys, monkeypatch):
    # Ctrl-C stops the daemon and records the deliberate shutdown.
    sink = str(tmp_path / "pulseaudio.fifo")
    monkeypatch.setattr(cli, "_start_pulse_and_source", lambda sink, dry: None)
    monkeypatch.setattr(cli, "_daemon_running", lambda: True)
    monkeypatch.setattr(cli, "_sink_loaded", lambda: True)
    monkeypatch.setattr(cli, "_start_guardian", lambda s: True)
    monkeypatch.setattr(cli, "_guardian_running", lambda s: True)
    monkeypatch.setattr(cli, "_stop_guardian", lambda s: 0)
    monkeypatch.setattr(cli, "_stop_daemon", lambda: 0)

    def interrupted(_seconds):
        raise KeyboardInterrupt

    monkeypatch.setattr(time, "sleep", interrupted)

    assert cli.main(["start", "--sink-path", sink]) == 0

    assert (tmp_path / STOP_MARKER_NAME).is_file()
    assert "shut down" in capsys.readouterr().out


def test_start_clears_the_stop_marker_only_after_every_component_loaded(tmp_path, monkeypatch):
    # ACC-PLAYER-80: a failed start leaves the marker, so the sink still reads off.
    sink = str(tmp_path / "pulseaudio.fifo")
    marker = tmp_path / STOP_MARKER_NAME
    monkeypatch.setattr(cli, "_start_pulse_and_source", lambda sink, dry: None)
    monkeypatch.setattr(cli, "_daemon_running", lambda: True)
    monkeypatch.setattr(cli, "_sink_loaded", lambda: True)
    monkeypatch.setattr(cli, "_start_guardian", lambda s: True)
    monkeypatch.setattr(cli, "_guardian_running", lambda s: True)

    marker.write_text("")
    assert cli.main(["start", "-d", "--sink-path", sink]) == 0
    assert not marker.exists()

    marker.write_text("")
    monkeypatch.setattr(cli, "_sink_loaded", lambda: False)
    assert cli.main(["start", "-d", "--sink-path", sink]) == 1
    assert marker.exists()


def test_validate_reports_the_speaker_rows(capsys, monkeypatch):
    monkeypatch.setattr(cli, "_COLOR", False)
    monkeypatch.setattr(cli.shutil, "which", lambda name: "/usr/bin/" + name)
    monkeypatch.setattr(cli, "_sox_has_pulse", lambda: True)
    monkeypatch.setattr(cli.os.path, "isdir", lambda p: True)
    monkeypatch.setattr(cli, "_is_fifo", lambda p: p != "/run/voice/speaker.fifo")
    monkeypatch.setattr(cli, "_capture_active", lambda sink: True)
    monkeypatch.setattr(cli, "_guardian_running", lambda sink: True)
    monkeypatch.setattr(cli, "_client_conf_has_default_server", lambda: True)
    monkeypatch.setattr(cli, "_client_conf_has_default_source", lambda: True)
    monkeypatch.setenv("AUDIODRIVER", "pulseaudio")

    def fake_pactl(*args):
        if args and args[0] == "info":
            return 0, "Default Source: voicein\nDefault Sink: voiceout\n"
        return 0, "1\tvoicein\tmodule-pipe-source.c\n2\tvoiceout\tmodule-pipe-sink.c\n"

    monkeypatch.setattr(cli, "_pactl", fake_pactl)
    rows = ["speaker FIFO /run/voice/speaker.fifo", "sink 'voiceout' connected",
            "default sink is 'voiceout'"]

    # The sink is loaded and default, but its FIFO is missing: all three rows fail.
    rc = cli.main(["validate"])
    out = capsys.readouterr().out
    assert rc == 1
    for row in rows:
        assert f"[MISS]  {row}" in out

    rc = cli.main(["validate", "--json"])
    data = json.loads(capsys.readouterr().out)
    assert rc == 1
    assert [c["name"] for c in data["missing"]] == rows

    monkeypatch.setattr(cli, "_is_fifo", lambda p: True)
    rc = cli.main(["validate", "--json"])
    data = json.loads(capsys.readouterr().out)
    assert rc == 0
    assert {c["name"]: c["ok"] for c in data["checks"] if c["name"] in rows} == dict.fromkeys(
        rows, True
    )


def _help(capsys, *argv):
    with pytest.raises(SystemExit) as exited:
        cli.main([*argv, "--help"])
    assert exited.value.code == 0
    return capsys.readouterr().out


def test_help_lists_the_exit_codes(capsys):
    out = _help(capsys)
    assert "exit codes:" in out
    for code in ("0  success", "1  validate found", "2  unknown command"):
        assert f"\n  {code}" in out
    flat = " ".join(out.split())
    assert (
        "a command that install runs failed, or install found a required package missing and no "
        "apt-get on PATH" in flat
    )
    # ACC-PLAYER-103: the player path adds refused, unreachable and usage exits.
    assert "a player request was refused or the server was unreachable" in flat
    assert "unknown command or flag (usage)" in flat
    assert "the speaker sink or the source guardian" in flat
    assert "stop stops the source guardian and kills the PulseAudio daemon" in flat
    assert "player stop ends playback" in flat


def test_help_names_the_environment_variables_it_reads(capsys):
    out = _help(capsys).split("\nenvironment:\n", 1)[1]
    for name in ("NO_COLOR", "TERM", "AUDIODRIVER"):
        assert name in out


@pytest.mark.parametrize(
    "command, says",
    [
        ("install", ["Does not start the daemon"]),
        ("validate", ["Exits 1 when a component is missing"]),
        ("start", ["the microphone source voicein", "the speaker sink voiceout"]),
        ("stop", ["kill the PulseAudio daemon", "cannot be undone without start"]),
        (
            "player",
            ["play, pause, resume, stop, clear and status", "player stop ends playback"],
        ),
    ],
)
def test_command_help_says_what_it_does_and_shows_examples(capsys, command, says):
    out = _help(capsys, command)
    flat = " ".join(out.split())  # the descriptions break their lines by hand
    for phrase in says:
        assert phrase in flat
    assert f"examples:\n  jupyterlab_audio {command}" in out


# ------------------------------------------------------------------- player CLI (HTTP)

_JUPYTER_VARS = (
    "JUPYTER_SERVER_URL",
    "JUPYTER_SERVER_ROOT",
    "JUPYTERHUB_SERVICE_PREFIX",
    "JUPYTER_PORT",
    "JUPYTERHUB_API_TOKEN",
    "JPY_API_TOKEN",
    "JUPYTER_TOKEN",
)

_STATE = {
    "paused": False,
    "stopped": False,
    "playing": [{"id": 1, "path": "/work/a.wav", "position_s": 1.5}],
    "queue": [{"id": 2, "path": "/work/b.wav"}],
    "sink": {"state": "ready"},
    "capture": "/run/voice/pulseaudio.fifo",
}


@pytest.fixture(autouse=True)
def _clear_jupyter_environment(monkeypatch):
    """No test may inherit the workstation's lab address or token."""
    for name in _JUPYTER_VARS:
        monkeypatch.delenv(name, raising=False)


def _record(port, base_url="/", root_dir="/work", token="record-token", secure=False):
    return {
        "port": port,
        "base_url": base_url,
        "root_dir": root_dir,
        "token": token,
        "secure": secure,
    }


def _fake_jupyter(tmp_path, monkeypatch, records=(), exit_code=0):
    """Put a fake `jupyter` first on PATH, so discovery never reaches the live lab."""
    bindir = tmp_path / "bin"
    bindir.mkdir(exist_ok=True)
    script = bindir / "jupyter"
    lines = "\n".join(json.dumps(record) for record in records)
    script.write_text(
        "#!/bin/sh\ncat <<'EOF'\n" + lines + ("\n" if lines else "") + "EOF\nexit "
        + str(exit_code) + "\n"
    )
    script.chmod(0o755)
    monkeypatch.setenv("PATH", str(bindir) + os.pathsep + os.environ.get("PATH", ""))
    return bindir


def _capture(monkeypatch, payload=None):
    """Record the request the CLI builds instead of sending it; return the recorded list."""
    seen = []
    text = json.dumps(_STATE if payload is None else payload)

    def fake_open(request):
        seen.append(request)
        return text

    monkeypatch.setattr(cli, "_open", fake_open)
    return seen


def _env_url_and_token(monkeypatch, base="http://127.0.0.1:8888"):
    monkeypatch.setenv("JUPYTER_SERVER_URL", base)
    monkeypatch.setenv("JUPYTER_TOKEN", "env-token")


@pytest.mark.parametrize(
    "argv, body",
    [
        (["player", "play", "a.wav"], {"action": "play", "path": "a.wav", "mode": "queue"}),
        (["player", "play", "a.wav", "--now"], {"action": "play", "path": "a.wav", "mode": "now"}),
        (
            ["player", "play", "a.wav", "--force"],
            {"action": "play", "path": "a.wav", "mode": "queue", "force": True},
        ),
        (["player", "pause"], {"action": "pause"}),
        (["player", "resume"], {"action": "resume"}),
        (["player", "stop"], {"action": "stop"}),
        (["player", "clear"], {"action": "clear"}),
        (["player", "status"], {"action": "status"}),
    ],
)
def test_player_each_action_posts_its_url_header_and_body(monkeypatch, argv, body):
    _env_url_and_token(monkeypatch)
    seen = _capture(monkeypatch)

    assert cli.main(argv) == 0

    request = seen[-1]
    assert request.get_method() == "POST"
    assert request.full_url == "http://127.0.0.1:8888/jupyterlab-audio-extension/player"
    assert request.get_header("Authorization") == "token env-token"
    assert request.get_header("Accept") is None
    assert json.loads(request.data) == body


@pytest.mark.parametrize(
    "base, path",
    [
        ("http://127.0.0.1:8888/user/alice/", "/user/alice/jupyterlab-audio-extension/player"),
        ("http://127.0.0.1:8888", "/jupyterlab-audio-extension/player"),
        ("http://127.0.0.1:8888/", "/jupyterlab-audio-extension/player"),
    ],
)
def test_player_url_keeps_the_hub_prefix_and_uses_one_slash(monkeypatch, base, path):
    _env_url_and_token(monkeypatch, base)
    seen = _capture(monkeypatch)

    assert cli.main(["player", "status"]) == 0

    after_authority = seen[-1].full_url.split("://", 1)[1]
    assert after_authority == "127.0.0.1:8888" + path
    assert "//" not in after_authority


def test_player_discovery_prefers_jupyter_server_url(tmp_path, monkeypatch):
    # The decoy record is a different port and token, and the fake jupyter fails: a CLI
    # that consults it instead of the environment URL fails this test.
    _env_url_and_token(monkeypatch, "http://127.0.0.1:7777/user/alice/")
    _fake_jupyter(
        tmp_path, monkeypatch, [_record(9999, "/decoy/", token="decoy-token")], exit_code=1
    )
    seen = _capture(monkeypatch)

    assert cli.main(["player", "status"]) == 0

    assert (
        seen[-1].full_url
        == "http://127.0.0.1:7777/user/alice/jupyterlab-audio-extension/player"
    )
    assert seen[-1].get_header("Authorization") == "token env-token"


def test_player_discovers_the_single_server_matching_the_root(tmp_path, monkeypatch):
    # A dead decoy record comes first; only the record whose root_dir matches is the lab.
    monkeypatch.setenv("JUPYTER_SERVER_ROOT", "/work")
    _fake_jupyter(
        tmp_path,
        monkeypatch,
        [
            _record(9, "/dead/", root_dir="/somewhere-else", token=""),
            _record(8899, "/user/bob/", root_dir="/work", token="record-token"),
        ],
    )
    seen = _capture(monkeypatch)

    assert cli.main(["player", "status"]) == 0

    assert (
        seen[-1].full_url
        == "http://127.0.0.1:8899/user/bob/jupyterlab-audio-extension/player"
    )
    assert seen[-1].get_header("Authorization") == "token record-token"


@pytest.mark.parametrize("secure, scheme", [(False, "http"), (True, "https")])
def test_player_record_base_honours_secure(tmp_path, monkeypatch, secure, scheme):
    _fake_jupyter(tmp_path, monkeypatch, [_record(8899, "/user/bob/", secure=secure)])
    seen = _capture(monkeypatch)

    assert cli.main(["player", "status"]) == 0

    assert (
        seen[-1].full_url
        == f"{scheme}://127.0.0.1:8899/user/bob/jupyterlab-audio-extension/player"
    )


def test_player_refuses_several_servers(tmp_path, capsys, monkeypatch):
    _fake_jupyter(
        tmp_path,
        monkeypatch,
        [
            _record(9999, "/decoy/", token=""),
            _record(8899, "/user/bob/", token="other-token"),
        ],
    )
    seen = _capture(monkeypatch)

    assert cli.main(["player", "status"]) == 1

    out, err = capsys.readouterr()
    assert seen == []  # no HTTP request after a discovery refusal
    assert out == ""
    assert "9999/decoy/" in err and "8899/user/bob/" in err
    assert "(no token)" in err


def test_player_refuses_when_no_record_matches_the_root(tmp_path, capsys, monkeypatch):
    monkeypatch.setenv("JUPYTER_SERVER_ROOT", "/work")
    _fake_jupyter(
        tmp_path, monkeypatch, [_record(9999, "/decoy/", root_dir="/elsewhere")]
    )
    seen = _capture(monkeypatch)

    assert cli.main(["player", "status"]) == 1

    out, err = capsys.readouterr()
    assert seen == []
    assert out == ""
    assert "9999/decoy/" in err


def test_player_no_server_found_exits_1(tmp_path, capsys, monkeypatch):
    _fake_jupyter(tmp_path, monkeypatch, [])
    seen = _capture(monkeypatch)

    assert cli.main(["player", "status"]) == 1

    out, err = capsys.readouterr()
    assert seen == []
    assert out == ""
    assert "Running: none" in err


def test_player_server_list_failure_exits_1(tmp_path, capsys, monkeypatch):
    _fake_jupyter(tmp_path, monkeypatch, [], exit_code=3)
    seen = _capture(monkeypatch)

    assert cli.main(["player", "status"]) == 1

    out, err = capsys.readouterr()
    assert seen == []
    assert out == ""
    assert "jupyter server list" in err


def test_player_missing_jupyter_command_exits_1(tmp_path, capsys, monkeypatch):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    monkeypatch.setenv("PATH", str(bindir))
    _capture(monkeypatch)

    assert cli.main(["player", "status"]) == 1

    out, err = capsys.readouterr()
    assert out == ""
    assert "jupyter server list" in err


def test_player_server_list_timeout_exits_1(capsys, monkeypatch):
    def timing_out(*args, **kwargs):
        raise cli.subprocess.TimeoutExpired(cmd=args[0], timeout=5)

    monkeypatch.setattr(cli.subprocess, "run", timing_out)
    _capture(monkeypatch)

    assert cli.main(["player", "status"]) == 1

    out, err = capsys.readouterr()
    assert out == ""
    assert "jupyter server list" in err


@pytest.mark.parametrize(
    "environment, expected",
    [
        (
            {
                "JUPYTERHUB_API_TOKEN": "hub-token",
                "JPY_API_TOKEN": "jpy-token",
                "JUPYTER_TOKEN": "jwt-token",
            },
            "hub-token",
        ),
        ({"JPY_API_TOKEN": "jpy-token", "JUPYTER_TOKEN": "jwt-token"}, "jpy-token"),
        ({"JUPYTER_TOKEN": "jwt-token"}, "jwt-token"),
        ({}, "record-token"),
    ],
)
def test_player_token_precedence(tmp_path, capsys, monkeypatch, environment, expected):
    monkeypatch.setenv("JUPYTER_SERVER_URL", "http://127.0.0.1:8899")
    monkeypatch.setenv("JUPYTER_SERVER_ROOT", "/work")
    for name, value in environment.items():
        monkeypatch.setenv(name, value)
    _fake_jupyter(
        tmp_path, monkeypatch, [_record(8899, "/", root_dir="/work", token="record-token")]
    )
    seen = _capture(monkeypatch)

    assert cli.main(["player", "status"]) == 0

    assert seen[-1].get_header("Authorization") == f"token {expected}"
    out, err = capsys.readouterr()
    assert expected not in out and expected not in err


def test_player_refuses_several_matching_records_with_environment_base(capsys, monkeypatch):
    # JUPYTER_SERVER_URL names the lab, but two matching records make the token ambiguous.
    monkeypatch.setenv("JUPYTER_SERVER_URL", "http://127.0.0.1:8899")
    monkeypatch.setenv("JUPYTER_SERVER_ROOT", "/work")
    monkeypatch.setattr(
        cli,
        "_server_records",
        lambda: [
            _record(8899, "/", root_dir="/work", token="first-token"),
            _record(8898, "/", root_dir="/work", token="second-token"),
        ],
    )
    seen = _capture(monkeypatch)

    assert cli.main(["player", "status"]) == 1

    out, err = capsys.readouterr()
    assert seen == []
    assert out == ""
    assert "several running Jupyter servers match" in err


def test_player_environment_base_without_matching_record_sends_no_token(monkeypatch):
    # The environment base stands alone; no matching record leaves the POST untokened.
    monkeypatch.setenv("JUPYTER_SERVER_URL", "http://127.0.0.1:8899")
    monkeypatch.setenv("JUPYTER_SERVER_ROOT", "/work")
    monkeypatch.setattr(
        cli,
        "_server_records",
        lambda: [_record(9999, "/decoy/", root_dir="/elsewhere", token="decoy-token")],
    )
    seen = _capture(monkeypatch)

    assert cli.main(["player", "status"]) == 0

    assert (
        seen[-1].full_url
        == "http://127.0.0.1:8899/jupyterlab-audio-extension/player"
    )
    assert seen[-1].get_header("Authorization") is None


class _PlayerRequestHandler(http.server.BaseHTTPRequestHandler):
    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length)
        self.server.requests.append(
            {
                "path": self.path,
                "body": body,
                "auth": self.headers.get("Authorization"),
                "accept": self.headers.get("Accept"),
            }
        )
        status, text, content_type = self.server.responder(self)
        self.server.replies.append(text)
        data = text.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args):
        pass  # a test server writes no access log


class _FakePlayerServer(http.server.ThreadingHTTPServer):
    def __init__(self, responder):
        super().__init__(("127.0.0.1", 0), _PlayerRequestHandler)
        self.responder = responder
        self.requests = []
        self.replies = []


@pytest.fixture
def player_server(monkeypatch):
    """A local HTTP stand-in for the player route, with a fake token and a fixed state."""

    def accept(handler):
        if handler.headers.get("Authorization") != "token test-token":
            return 403, json.dumps({"message": "Authentication required"}), "application/json"
        return 200, json.dumps(_STATE, indent=2), "application/json"

    server = _FakePlayerServer(accept)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    monkeypatch.setenv(
        "JUPYTER_SERVER_URL", f"http://127.0.0.1:{server.server_address[1]}"
    )
    monkeypatch.setenv("JUPYTER_TOKEN", "test-token")
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_player_against_a_local_http_server(player_server, capsys):
    calls = [
        (["player", "play", "a.wav"], {"action": "play", "path": "a.wav", "mode": "queue"}),
        (["player", "play", "a.wav", "--now"], {"action": "play", "path": "a.wav", "mode": "now"}),
        (["player", "pause"], {"action": "pause"}),
        (["player", "resume"], {"action": "resume"}),
        (["player", "stop"], {"action": "stop"}),
        (["player", "clear"], {"action": "clear"}),
        (["player", "status"], {"action": "status"}),
    ]

    for argv, _body in calls:
        assert cli.main(argv) == 0
        assert capsys.readouterr().out == (
            "playing 1 queue 1 paused no stopped no sink ready\n"
        )

    assert [json.loads(entry["body"]) for entry in player_server.requests] == [
        body for _argv, body in calls
    ]
    assert all(
        entry["path"] == "/jupyterlab-audio-extension/player"
        for entry in player_server.requests
    )
    assert all(entry["auth"] == "token test-token" for entry in player_server.requests)


def test_player_status_json_prints_the_route_object_verbatim(player_server, capsys):
    assert cli.main(["player", "status", "--json"]) == 0

    out = capsys.readouterr().out
    assert out == player_server.replies[-1] + "\n"
    assert json.loads(out) == _STATE
    assert "\x1b[" not in out


_DEBUG = {
    "files": [{"id": 1, "path": "/work/a.wav", "format": "wav 48000 Hz 2 ch 16 bit 5.000 s"}],
    "feed": "player FILE → PulseAudio default sink → speaker FIFO (s16le 48000 Hz 2 ch)",
    "events": [
        {"ago_s": 1.25, "event": "play 1 queue"},
        {"ago_s": 1.2, "event": "start 1 pid 4242"},
    ],
    "reader": {
        "lock": "held",
        "holder": 421,
        "other_readers": [{"pid": 977, "cmd": "python -m jupyter lab"}],
        "window_s": 4.0,
        "bytes": 544000,
        "rate": 136000,
        "longest_gap_ms": 120,
    },
    "capture": {"lock": "held", "holder": 421},
    "listeners": [
        {
            "dropped_bytes": 0,
            "backlog_peak": 8184,
            "tab": {
                "underruns": 1,
                "skips": 0,
                "refills": 2,
                "interruptions": 1,
                "sampleRate": 48000,
            },
        }
    ],
    "verdict": "reader: second reader on speaker.fifo: pid 977 (python -m jupyter lab)",
}

_DEBUG_LINES = [
    "file 1 /work/a.wav: wav 48000 Hz 2 ch 16 bit 5.000 s",
    "feed: player FILE → PulseAudio default sink → speaker FIFO (s16le 48000 Hz 2 ch)",
    "event 1.25 s ago: play 1 queue",
    "event 1.20 s ago: start 1 pid 4242",
    "reader: lock held (pid 421); other readers: 977 (python -m jupyter lab); "
    "window 4.0 s, 544000 B read; rate 136000 B/s of 192000; longest gap 120 ms",
    "capture: lock held (pid 421)",
    "tab 0: server dropped 0 B, backlog peak 8184 B; underruns 1, overflow skips 0, "
    "refills 2, interruptions 1, sample rate 48000",
    "verdict: reader: second reader on speaker.fifo: pid 977 (python -m jupyter lab)",
]


def test_player_debug_prints_the_report_after_the_unchanged_line(player_server, capsys):
    # ACC-PLAYER-135: --debug sends debug true and prints the report after the one line.
    def respond(handler):
        body = json.loads(handler.server.requests[-1]["body"])
        state = dict(_STATE, debug=_DEBUG) if body.get("debug") else _STATE
        return 200, json.dumps(state), "application/json"  # a route answers on one line

    player_server.responder = respond
    line = "playing 1 queue 1 paused no stopped no sink ready"
    # play: the path for a server that answers at once
    for argv in (["player", "status", "--debug"], ["player", "play", "a.wav", "--debug"]):
        assert cli.main(argv) == 0
        assert json.loads(player_server.requests[-1]["body"])["debug"] is True
        assert capsys.readouterr().out.splitlines() == [line, *_DEBUG_LINES]

    assert cli.main(["player", "status"]) == 0
    assert "debug" not in json.loads(player_server.requests[-1]["body"])
    assert capsys.readouterr().out == line + "\n"

    assert cli.main(["player", "status", "--json", "--debug"]) == 0
    out = capsys.readouterr().out
    assert out == player_server.replies[-1] + "\n"
    assert json.loads(out)["debug"] == _DEBUG

    # A server that predates --debug answers without the report.
    player_server.responder = lambda handler: (200, json.dumps(_STATE), "application/json")
    assert cli.main(["player", "status", "--debug"]) == 0
    assert capsys.readouterr().out.splitlines() == [
        line,
        "debug: the server sent no debug report; reload the Jupyter server to load this version",
    ]


# One second each: the reader at full rate, then slow with drops, then idle with no tab.
_SECONDS = [
    {
        "bytes": 192000,
        "rate": 192000,
        "longest_gap_ms": 21,
        "listeners": [
            {
                "dropped_bytes": 0,
                "backlog_peak": 8184,
                "tab": {"underruns": 0, "skips": 0, "refills": 0},
            }
        ],
    },
    {
        "bytes": 136000,
        "rate": 136000,
        "longest_gap_ms": 400,
        "listeners": [{"dropped_bytes": 4092, "backlog_peak": 96000, "tab": None}],
    },
    {"bytes": 0, "rate": 0, "longest_gap_ms": 1000, "listeners": []},
]

_SECOND_LINES = [
    "second 1: reader 192000 B, 192000 B/s of 192000, longest gap 21 ms; tab 0: server "
    "dropped 0 B, backlog peak 8184 B, underruns 0, overflow skips 0, refills 0",
    "second 2: reader 136000 B, 136000 B/s of 192000, longest gap 400 ms; tab 0: server "
    "dropped 4092 B, backlog peak 96000 B, no counters from the tab",
    "second 3: reader 0 B, 0 B/s of 192000, longest gap 1000 ms; tabs: none listening",
]


def test_player_play_debug_prints_each_second_then_the_report(
    player_server, capsys
):
    # ACC-PLAYER-135: the route streams the state, one JSON line per second, then the
    # state with the report; the CLI prints each as it arrives.
    final = dict(_STATE, debug={**_DEBUG, "seconds": _SECONDS})
    stream = [_STATE, *_SECONDS, final]
    player_server.responder = lambda handler: (
        200,
        "".join(json.dumps(answer) + "\n" for answer in stream),
        "application/x-ndjson",
    )
    line = "playing 1 queue 1 paused no stopped no sink ready"

    assert cli.main(["player", "play", "a.wav", "--debug"]) == 0
    request = player_server.requests[-1]
    assert request["accept"] == "application/x-ndjson"
    body = {"action": "play", "path": "a.wav", "mode": "queue", "debug": True}
    assert json.loads(request["body"]) == body
    assert capsys.readouterr().out.splitlines() == [line, *_SECOND_LINES, *_DEBUG_LINES]

    # A stream that ends before the report.
    stream = [_STATE, _SECONDS[0]]
    assert cli.main(["player", "play", "a.wav", "--debug"]) == 0
    assert capsys.readouterr().out.splitlines() == [
        line,
        _SECOND_LINES[0],
        "debug: the server sent no debug report; reload the Jupyter server to load this version",
    ]


def test_player_debug_prints_no_reads_since_the_last_play_or_resume_and_dashes_for_a_missing_capture_lock(
    player_server, capsys
):
    # ACC-PLAYER-139: a window of at least 1 s with no read prints in place of the window;
    # a server that sends no capture lock (DEF-BRIDGE-32) prints dashes.
    reader = {
        **_DEBUG["reader"],
        "other_readers": [],
        "window_s": None,
        "bytes": None,
        "rate": None,
        "longest_gap_ms": None,
        "no_reads_s": 1.5,
    }
    debug = {key: value for key, value in _DEBUG.items() if key != "capture"}
    debug.update(reader=reader, verdict="reader: no reads for 1.5 s since the last play or resume")
    player_server.responder = lambda handler: (
        200,
        json.dumps(dict(_STATE, debug=debug)),
        "application/json",
    )

    assert cli.main(["player", "status", "--debug"]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert (
        "reader: lock held (pid 421); other readers: none; no reads for 1.5 s since the last "
        "play or resume; rate - B/s of 192000; longest gap - ms"
    ) in lines
    assert "capture: lock - (pid -)" in lines
    assert lines[-1] == "verdict: reader: no reads for 1.5 s since the last play or resume"


def test_the_debug_help_readme_and_audio_player_texts_name_the_window_since_the_last_play_or_resume(
    capsys,
):
    # ACC-PLAYER-139: the debug report covers the time since the last play or resume, and
    # every text that describes it says so.
    texts = []
    for argv in (["player", "--help"], ["player", "play", "--help"]):
        with pytest.raises(SystemExit):
            cli.main(argv)
        texts.append(capsys.readouterr().out)
    root = pathlib.Path(__file__).resolve().parents[2]
    texts += [
        (root / name).read_text()
        for name in (
            "README.md",
            ".agents/skills/jupyterlab-audio-extension/SKILL.md",
            "src/index.ts",
        )
    ]
    for text in texts:
        text = " ".join(text.split())
        assert "whole play" not in text and "whole-play" not in text
        assert "since the last play or resume" in text


def test_player_play_debug_json_waits_without_a_read_timeout_and_prints_the_answer_verbatim(
    monkeypatch, capsys
):
    # ACC-PLAYER-135 and ACC-PLAYER-136: --json prints the route's single answer, the
    # object audio:player returns; a queued file can wait for minutes, so no read timeout.
    _env_url_and_token(monkeypatch)
    answer = json.dumps(dict(_STATE, debug={**_DEBUG, "seconds": _SECONDS}))
    seen = []

    def fake_open(request, timeout=10):
        seen.append((request, timeout))
        return answer

    monkeypatch.setattr(cli, "_open", fake_open)

    assert cli.main(["player", "play", "a.wav", "--debug", "--json"]) == 0
    [(request, timeout)] = seen
    assert timeout is None
    assert request.get_header("Accept") is None
    assert json.loads(request.data)["debug"] is True
    assert capsys.readouterr().out == answer + "\n"

    assert cli.main(["player", "play", "a.wav", "--json"]) == 0
    assert seen[-1][1] == 10


def test_player_play_dump_audio_sends_dump_audio_and_prints_each_wav_path_after_the_verdict(
    player_server, capsys
):
    # ACC-PLAYER-141: --debug --dump-audio sends dump_audio true and prints the absolute
    # path of each WAV of the play after the verdict.
    dumps = [
        {
            "id": 1,
            "path": "/work/a.wav",
            "server": "/d/x-play1-server.wav",
            "tabs": ["/d/x-play1-tab0.wav", "/d/x-play1-tab1.wav"],
            "error": None,
        }
    ]
    final = dict(_STATE, debug={**_DEBUG, "seconds": _SECONDS, "dumps": dumps})
    stream = [_STATE, *_SECONDS, final]
    player_server.responder = lambda handler: (
        200,
        "".join(json.dumps(answer) + "\n" for answer in stream),
        "application/x-ndjson",
    )
    line = "playing 1 queue 1 paused no stopped no sink ready"

    assert cli.main(["player", "play", "a.wav", "--debug", "--dump-audio"]) == 0
    request = player_server.requests[-1]
    assert request["accept"] == "application/x-ndjson"
    assert json.loads(request["body"]) == {
        "action": "play",
        "path": "a.wav",
        "mode": "queue",
        "debug": True,
        "dump_audio": True,
    }
    assert capsys.readouterr().out.splitlines() == [
        line,
        *_SECOND_LINES,
        *_DEBUG_LINES,
        "dump play 1: /work/a.wav",
        "dump play 1 server: /d/x-play1-server.wav",
        "dump play 1 tab 0: /d/x-play1-tab0.wav",
        "dump play 1 tab 1: /d/x-play1-tab1.wav",
    ]

    # A dump no tab listened to, and a dump that could not be written.
    dumps = [
        {
            "id": 2,
            "path": "/work/b.wav",
            "server": "/d/x-play2-server.wav",
            "tabs": [],
            "error": None,
        },
        {
            "id": 3,
            "path": "/work/c.wav",
            "server": None,
            "tabs": [],
            "error": "cannot write /d: Permission denied",
        },
    ]
    player_server.responder = lambda handler: (
        200,
        json.dumps(dict(_STATE, debug={**_DEBUG, "dumps": dumps})),
        "application/json",
    )
    assert cli.main(["player", "status", "--debug"]) == 0
    assert capsys.readouterr().out.splitlines() == [
        line,
        *_DEBUG_LINES,
        "dump play 2: /work/b.wav",
        "dump play 2 server: /d/x-play2-server.wav",
        "dump play 2 tabs: none listening",
        "dump play 3: /work/c.wav",
        "dump play 3 error: cannot write /d: Permission denied",
    ]


def test_player_play_dump_audio_without_debug_exits_2_and_sends_no_request(
    player_server, capsys
):
    # ACC-PLAYER-141: the WAV paths print only in the debug report.
    assert cli.main(["player", "play", "a.wav", "--dump-audio"]) == 2

    out, err = capsys.readouterr()
    assert out == ""
    assert err == (
        "player play --dump-audio needs --debug: the report that prints the WAV paths comes "
        "with --debug\n"
    )
    assert player_server.requests == []


def test_player_status_dump_audio_on_arms_off_disarms_and_an_armed_status_names_the_directory(
    player_server, capsys
):
    # ACC-PLAYER-141: on and off arm and disarm the dump of every play; while armed the
    # state names the directory and status prints it on a second line.
    line = "playing 1 queue 1 paused no stopped no sink ready"
    player_server.responder = lambda handler: (
        200,
        json.dumps(dict(_STATE, dump_audio="/d")),
        "application/json",
    )
    assert cli.main(["player", "status", "--dump-audio", "on"]) == 0
    assert json.loads(player_server.requests[-1]["body"]) == {
        "action": "status",
        "dump_audio": True,
    }
    assert capsys.readouterr().out.splitlines() == [
        line,
        "dump-audio: armed, each play is saved as WAVs in /d",
    ]

    player_server.responder = lambda handler: (200, json.dumps(_STATE), "application/json")
    assert cli.main(["player", "status", "--dump-audio", "off"]) == 0
    assert json.loads(player_server.requests[-1]["body"]) == {
        "action": "status",
        "dump_audio": False,
    }
    assert capsys.readouterr().out == line + "\n"

    with pytest.raises(SystemExit) as exited:
        cli.main(["player", "status", "--dump-audio", "yes"])
    assert exited.value.code == 2


def _choices(parser):
    """The subcommands of an argparse parser."""
    return next(
        action for action in parser._actions if isinstance(action, argparse._SubParsersAction)
    ).choices


def test_every_player_cli_action_and_option_has_an_audio_player_argument(monkeypatch):
    # ACC-PLAYER-136: a player option added without its audio:player argument turns this red.
    parsers = []

    def capture(self, args=None, namespace=None):
        parsers.append(self)
        raise SystemExit(0)

    monkeypatch.setattr(argparse.ArgumentParser, "parse_args", capture)
    with pytest.raises(SystemExit):
        cli.main(["player", "status"])
    actions = _choices(_choices(parsers[0])["player"])

    index = pathlib.Path(__file__).resolve().parents[2] / "src" / "index.ts"
    block = index.read_text().split("addCommand(PLAYER_COMMAND", 1)[1].split("execute:", 1)[0]
    described = {
        name: (kind, re.findall(r"'(\w+)'", enum))
        for name, kind, enum in re.findall(
            r"(\w+): \{\s*type: '(\w+)',(?:\s*enum: \[([^\]]*)\])?", block
        )
        if name != "args"
    }

    assert set(actions) <= set(described["action"][1])
    for name, parser in actions.items():
        for option in parser._actions:
            if option.dest in ("help", "json"):  # --json is the command's return value
                continue
            if option.dest == "now":
                assert "now" in described["mode"][1], name
            else:
                assert option.dest in described, (name, option.dest)
    for name in ("play", "status"):
        assert "debug" in {option.dest for option in actions[name]._actions}, name
    assert described["debug"][0] == "boolean"


def test_player_400_refusal_prints_the_server_message_and_exits_1(player_server, capsys):
    player_server.responder = lambda handler: (
        400,
        json.dumps({"message": "Cannot play a.wav: no such file"}),
        "application/json",
    )

    assert cli.main(["player", "play", "a.wav"]) == 1

    out, err = capsys.readouterr()
    assert out == ""
    assert "Cannot play a.wav: no such file" in err


@pytest.mark.parametrize(
    "status, body, said",
    [
        (400, '{"reason": "no such file"}', "no such file"),
        (400, "<html><body>Bad Request</body></html>", "HTTP 400 Bad Request"),
    ],
)
def test_player_http_error_falls_back_to_reason_then_http_status(
    player_server, capsys, status, body, said
):
    player_server.responder = lambda handler: (
        status,
        body,
        "application/json" if body.startswith("{") else "text/html",
    )

    assert cli.main(["player", "status"]) == 1

    out, err = capsys.readouterr()
    assert out == ""
    assert said in err


def test_player_403_exits_1_without_printing_the_token(player_server, capsys):
    player_server.responder = lambda handler: (
        403,
        json.dumps({"message": "Authentication required"}),
        "application/json",
    )

    assert cli.main(["player", "status"]) == 1

    out, err = capsys.readouterr()
    assert "Authentication" in err
    assert "test-token" not in out and "test-token" not in err


def test_player_unreachable_server_exits_1(capsys, monkeypatch):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    base = f"http://127.0.0.1:{port}"
    _env_url_and_token(monkeypatch, base)

    assert cli.main(["player", "status"]) == 1

    out, err = capsys.readouterr()
    assert out == ""
    assert base in err


@pytest.mark.parametrize(
    "argv",
    [
        ["player"],
        ["player", "play"],
        ["player", "play", "a.wav", "extra"],
        ["player", "play", "a.wav", "--nope"],
        ["player", "pause", "--now"],
    ],
)
def test_player_usage_exits_2(capsys, argv):
    with pytest.raises(SystemExit) as exited:
        cli.main(argv)
    assert exited.value.code == 2


@pytest.mark.parametrize(
    "state, line",
    [
        (
            {
                "paused": False,
                "stopped": False,
                "playing": [{"id": 1}],
                "queue": [{"id": 2}],
                "sink": {"state": "ready"},
            },
            "playing 1 queue 1 paused no stopped no sink ready",
        ),
        (
            {
                "paused": True,
                "stopped": True,
                "playing": [{"id": 1}],
                "queue": [],
                "sink": {"state": "off"},
            },
            "playing 1 queue 0 paused yes stopped yes sink off",
        ),
    ],
)
def test_player_summary_is_one_line(monkeypatch, capsys, state, line):
    _env_url_and_token(monkeypatch)
    _capture(monkeypatch, state)

    assert cli.main(["player", "status"]) == 0

    assert capsys.readouterr().out == line + "\n"


@pytest.mark.parametrize("path", ["a.wav", "../a.wav", "/tmp/a.wav"])
def test_player_does_not_resolve_the_path(monkeypatch, path):
    _env_url_and_token(monkeypatch)
    seen = _capture(monkeypatch)

    assert cli.main(["player", "play", path]) == 0

    assert json.loads(seen[-1].data)["path"] == path


def test_player_stop_and_top_level_stop_are_distinct(monkeypatch):
    _env_url_and_token(monkeypatch)
    seen = _capture(monkeypatch)

    def never(_args=None):
        raise AssertionError("player stop must not kill the PulseAudio daemon")

    monkeypatch.setattr(cli, "_stop_daemon", never)

    assert cli.main(["player", "stop"]) == 0

    assert json.loads(seen[-1].data) == {"action": "stop"}


def test_cli_never_imports_the_player_and_never_names_paplay():
    source = pathlib.Path(cli.__file__).read_text(encoding="utf-8")
    tree = ast.parse(source)

    assert "paplay" not in source
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            if node.level:
                assert node.module in ("sink", "speaker"), node.module
            else:
                root = (node.module or "").split(".")[0]
                assert root in sys.stdlib_module_names, root
                assert root != "player"
        elif isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.split(".")[0]
                assert root in sys.stdlib_module_names, root
                assert root != "player"


def test_player_help_lists_every_action_with_an_example(capsys):
    actions = ("play", "pause", "resume", "stop", "clear", "status")

    out = _help(capsys, "player")
    for action in actions:
        assert action in out

    for action in actions:
        action_help = _help(capsys, "player", action)
        assert "examples:" in action_help
        assert f"jupyterlab_audio player {action}" in action_help

    play_help = " ".join(_help(capsys, "player", "play").split())
    assert "0.2 s" in play_help
    assert "earliest queued file" in play_help


# --------------------------------------------------------------------- source guardian


def _stamp(sink, stamp_ms=None):
    marker = os.path.join(os.path.dirname(sink), CAPTURE_MARKER_NAME)
    value = int(time.time() * 1000) if stamp_ms is None else stamp_ms
    with open(marker, "w", encoding="ascii") as handle:
        handle.write(str(value))
    return marker


def _fake_pactl(modules, calls):
    """A pactl stand-in: the module table is answered, every command succeeds."""

    def fake(*args):
        calls.append(args)
        if args == ("list", "short", "modules"):
            return 0, modules
        return 0, ""

    return fake


def test_guardian_tick_with_a_fresh_heartbeat_loads_the_source_and_drain(
    tmp_path, monkeypatch
):
    sink = str(tmp_path / "pulseaudio.fifo")
    _stamp(sink)
    calls = []
    monkeypatch.setattr(cli, "_pactl", _fake_pactl("", calls))

    cli._guardian_tick(sink)

    assert calls == [
        ("list", "short", "modules"),
        (
            "load-module",
            "module-pipe-source",
            "source_name=voicein",
            f"file={sink}",
            "format=s16le",
            "rate=16000",
            "channels=1",
        ),
        ("load-module", "module-null-sink", "sink_name=voicedrain"),
        ("load-module", "module-loopback", "source=voicein", "sink=voicedrain"),
        ("set-default-source", "voicein"),
    ]


def test_guardian_tick_makes_no_calls_when_nothing_changes(tmp_path, monkeypatch):
    sink = str(tmp_path / "pulseaudio.fifo")
    _stamp(sink)
    modules = (
        f"10\tmodule-pipe-source\tsource_name=voicein file={sink} format=s16le\n"
        "20\tmodule-null-sink\tsink_name=voicedrain\n"
        "30\tmodule-loopback\tsource=voicein sink=voicedrain\n"
    )
    calls = []
    monkeypatch.setattr(cli, "_pactl", _fake_pactl(modules, calls))

    cli._guardian_tick(sink)

    assert calls == [("list", "short", "modules")]


def test_guardian_tick_with_a_stale_heartbeat_unloads_the_loopback_before_the_source(
    tmp_path, monkeypatch
):
    sink = str(tmp_path / "pulseaudio.fifo")
    _stamp(sink, int(time.time() * 1000) - 5000)
    modules = (
        f"10\tmodule-pipe-source\tsource_name=voicein file={sink}\n"
        "20\tmodule-loopback\tsource=voicein sink=voicedrain\n"
    )
    calls = []
    monkeypatch.setattr(cli, "_pactl", _fake_pactl(modules, calls))

    cli._guardian_tick(sink)

    assert calls == [
        ("list", "short", "modules"),
        ("unload-module", "20"),
        ("unload-module", "10"),
    ]


def test_guardian_tick_without_a_heartbeat_and_no_module_makes_no_calls(
    tmp_path, monkeypatch
):
    sink = str(tmp_path / "pulseaudio.fifo")
    calls = []
    monkeypatch.setattr(cli, "_pactl", _fake_pactl("", calls))

    cli._guardian_tick(sink)

    assert calls == [("list", "short", "modules")]


def test_guardian_adopts_a_loaded_source_and_unloads_an_extra_loopback(
    tmp_path, monkeypatch
):
    sink = str(tmp_path / "pulseaudio.fifo")
    _stamp(sink)
    modules = (
        f"10\tmodule-pipe-source\tsource_name=voicein file={sink}\n"
        "20\tmodule-null-sink\tsink_name=voicedrain\n"
        "30\tmodule-loopback\tsource=voicein sink=voicedrain\n"
        "31\tmodule-loopback\tsource=voicein sink=voicedrain\n"
    )
    calls = []
    monkeypatch.setattr(cli, "_pactl", _fake_pactl(modules, calls))

    cli._guardian_tick(sink)

    assert calls == [("list", "short", "modules"), ("unload-module", "31")]
    assert not any(call[0] == "load-module" for call in calls)


def test_guardian_tick_removes_a_leftover_fifo_before_loading(tmp_path, monkeypatch):
    sink = str(tmp_path / "pulseaudio.fifo")
    os.mkfifo(sink)
    _stamp(sink)
    calls = []
    monkeypatch.setattr(cli, "_pactl", _fake_pactl("", calls))

    cli._guardian_tick(sink)

    assert not os.path.exists(sink)
    assert calls[1][0:2] == ("load-module", "module-pipe-source")


def test_guardian_single_owner_exits_without_a_second_process(tmp_path):
    sink = str(tmp_path / "pulseaudio.fifo")
    runtime = str(tmp_path / "pulse")
    env = dict(
        os.environ,
        HOME=str(tmp_path / "home"),
        JUPYTERLAB_AUDIO_PULSE_RUNTIME=runtime,
        PULSE_SERVER=f"unix:{runtime}/native",
        PYTHONPATH=str(pathlib.Path(cli.__file__).resolve().parents[1]),
    )
    for name in ("PULSE_CLIENTCONFIG", "PULSE_RUNTIME_PATH", "PULSE_STATE_PATH"):
        env.pop(name, None)
    command = [
        sys.executable,
        "-m",
        "jupyterlab_audio_extension.cli",
        "guardian",
        "--sink-path",
        sink,
    ]
    first = subprocess.Popen(
        command,
        env=env,
        cwd=str(pathlib.Path(cli.__file__).resolve().parents[1]),
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
    )
    pidfile = tmp_path / cli.GUARDIAN_PID_NAME
    try:
        # The child's ready line names the event: the pid is written before it prints.
        assert first.stdout.readline() == "guardian started\n"
        assert pidfile.read_text(encoding="ascii").strip() == str(first.pid)

        second = subprocess.run(command, env=env, capture_output=True, timeout=5)

        assert second.returncode == 0
        assert pidfile.read_text(encoding="ascii").strip() == str(first.pid)
    finally:
        first.terminate()
        try:
            first.wait(timeout=5)
        except subprocess.TimeoutExpired:
            first.kill()
            first.wait()


def test_guardian_running_requires_the_lock_not_only_a_live_pid(tmp_path):
    # The pid is this test's own and alive; without the lock it is a reused pid.
    import fcntl

    sink = str(tmp_path / "pulseaudio.fifo")
    pidfile = tmp_path / cli.GUARDIAN_PID_NAME
    pidfile.write_text(str(os.getpid()), encoding="ascii")
    assert cli._guardian_running(sink) is False

    with open(pidfile, "a", encoding="ascii") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert cli._guardian_running(sink) is True


def test_stop_ends_the_guardian_before_the_daemon(tmp_path, monkeypatch):
    events = []
    monkeypatch.setattr(cli, "_stop_guardian", lambda sink: events.append("guardian") or 0)
    monkeypatch.setattr(cli, "_daemon_running", lambda: True)
    monkeypatch.setattr(cli, "_stop_daemon", lambda: events.append("daemon") or 0)

    assert cli.main(["stop", "--sink-path", str(tmp_path / "pulseaudio.fifo")]) == 0

    assert events == ["guardian", "daemon"]


# ------------------------------------------------------------------------- client pin


def test_install_client_pin_writes_both_lines_once_and_preserves_other_lines(
    tmp_path, monkeypatch
):
    conf = tmp_path / "client.conf"
    conf.write_text("# user comment\nautospawn = no\n")
    monkeypatch.setattr(cli, "USER_PULSE_CLIENT_CONF", str(conf))

    assert cli._install_client_pin(dry=False) == 0
    once = conf.read_text()
    assert cli._install_client_pin(dry=False) == 0

    text = conf.read_text()
    assert text == once
    assert text.startswith("# BEGIN jupyterlab_audio\n")
    assert text.index("# BEGIN jupyterlab_audio") < text.index("# user comment")
    assert text.count("# BEGIN jupyterlab_audio") == 1
    assert text.count("# END jupyterlab_audio") == 1
    assert f"default-server = unix:{cli.PULSE_SOCKET}" in text
    assert f"default-source = {cli.SOURCE_NAME}" in text
    assert "# user comment" in text and "autospawn = no" in text


def test_install_client_pin_comments_out_a_conflicting_default_source(
    tmp_path, monkeypatch
):
    conf = tmp_path / "client.conf"
    conf.write_text("default-source = voiceout\n")
    monkeypatch.setattr(cli, "USER_PULSE_CLIENT_CONF", str(conf))

    assert cli._install_client_pin(dry=False) == 0

    text = conf.read_text()
    assert "# default-source = voiceout" in text
    assert "\ndefault-source = voiceout" not in text
    assert cli._client_conf_has_default_source() is True
    assert text.count(f"default-source = {cli.SOURCE_NAME}") == 1


def test_client_conf_rows_read_the_pulse_clientconfig_override(tmp_path, monkeypatch):
    conf = tmp_path / "override.conf"
    conf.write_text(
        f"[options]\ndefault-server = unix:{cli.PULSE_SOCKET}\n"
        f"default-source = {cli.SOURCE_NAME}\n"
    )
    monkeypatch.setenv("PULSE_CLIENTCONFIG", str(conf))

    assert cli._client_conf_has_default_server() is True
    assert cli._client_conf_has_default_source() is True


def test_install_client_pin_writes_the_pulse_clientconfig_override(tmp_path, monkeypatch):
    override = tmp_path / "override.conf"
    user_conf = tmp_path / "client.conf"
    monkeypatch.setattr(cli, "USER_PULSE_CLIENT_CONF", str(user_conf))
    monkeypatch.setenv("PULSE_CLIENTCONFIG", str(override))

    assert cli._install_client_pin(dry=False) == 0

    assert f"default-source = {cli.SOURCE_NAME}" in override.read_text()
    assert not user_conf.exists()


def test_install_client_pin_writes_the_block_before_a_malformed_preserved_line(
    tmp_path, monkeypatch
):
    conf = tmp_path / "client.conf"
    conf.write_text("[options]\nautospawn = maybe\nthis is not a setting\n")
    monkeypatch.setattr(cli, "USER_PULSE_CLIENT_CONF", str(conf))

    assert cli._install_client_pin(dry=False) == 0

    text = conf.read_text()
    assert text.startswith("# BEGIN jupyterlab_audio\n")
    assert text.index("# END jupyterlab_audio") < text.index("[options]\nautospawn = maybe")
    assert "this is not a setting" in text
    assert cli._client_conf_has_default_server() is True
    assert cli._client_conf_has_default_source() is True


def test_client_conf_scan_takes_the_last_value_and_stops_at_the_first_error():
    values = cli._client_conf_scan(
        ["# comment\n", "default-source = voiceout\n", "default-source = voicein\n"]
    )
    assert values["default-source"] == "voicein"

    values = cli._client_conf_scan(
        ["default-source = voicein\n", "broken line\n", "default-server = unix:/later\n"]
    )
    assert "default-server" not in values


def test_install_dry_run_names_no_rec_gate(tmp_path, capsys, monkeypatch):
    _temp_install_targets(monkeypatch, tmp_path)
    monkeypatch.setattr(cli, "_COLOR", False)
    monkeypatch.setattr(cli.shutil, "which", lambda name: "/usr/bin/" + name)
    monkeypatch.setattr(
        cli, "_jupyter_server_config", lambda: str(tmp_path / "jupyter_server_config.py")
    )

    argv = ["install", "--dry-run", "--sink-path", str(tmp_path / "pulseaudio.fifo")]
    assert cli.main(argv) == 0

    out = capsys.readouterr().out
    assert str(tmp_path / "rec") not in out
    assert "# BEGIN jupyterlab_audio" in out
    assert f"default-source = {cli.SOURCE_NAME}" in out


def test_remove_old_rec_gate_removes_only_its_own_file(tmp_path, monkeypatch):
    gate = tmp_path / "rec"
    gate.write_text("#!/bin/sh\n# jupyterlab_audio rec gate\nexit 1\n")
    monkeypatch.setattr(cli, "OLD_REC_GATE_PATH", str(gate))
    calls = []
    monkeypatch.setattr(cli, "_run", lambda cmd, **kw: calls.append(cmd) or 0)

    assert cli._remove_old_rec_gate(dry=False) == 0

    assert calls == [["rm", "-f", str(gate)]]


def test_remove_old_rec_gate_leaves_a_foreign_file_and_fails(
    tmp_path, capsys, monkeypatch
):
    gate = tmp_path / "rec"
    gate.write_text("#!/bin/sh\necho foreign\n")
    monkeypatch.setattr(cli, "OLD_REC_GATE_PATH", str(gate))
    calls = []
    monkeypatch.setattr(cli, "_run", lambda cmd, **kw: calls.append(cmd) or 0)

    assert cli._remove_old_rec_gate(dry=False) == 1

    assert calls == []
    assert gate.exists()
    assert "not the audio rec gate" in capsys.readouterr().out


# ----------------------------------------------------------------- capture-aware rows


def _component_rows(
    monkeypatch, sink, *, active, sources, default_source, guardian=True
):
    monkeypatch.setattr(cli, "_capture_active", lambda path: active)
    monkeypatch.setattr(cli, "_guardian_running", lambda path: guardian)
    monkeypatch.setattr(cli, "_client_conf_has_default_server", lambda: True)
    monkeypatch.setattr(cli, "_client_conf_has_default_source", lambda: True)

    def fake_pactl(*args, **kwargs):
        if args[0] == "info":
            return 0, f"Default Source: {default_source}\nDefault Sink: voiceout\n"
        if args[1:3] == ("short", "sources"):
            return 0, "".join(
                f"{index}\t{name}\tmodule-pipe-source.c\n"
                for index, name in enumerate(sources)
            )
        if args[1:3] == ("short", "sinks"):
            return 0, "1\tvoiceout\tmodule-pipe-sink.c\n"
        raise AssertionError(args)

    monkeypatch.setattr(cli, "_pactl", fake_pactl)
    return {label: (ok, fix) for label, ok, fix in cli._component_checks(sink)}


@pytest.mark.parametrize(
    "active, path, sources, default_source, source_ok, default_ok, fifo_ok",
    [
        # capture off: the source and its FIFO are absent, the default is another source
        (False, "absent", [], "auto_null.monitor", True, True, True),
        # capture off: a FIFO left by a killed daemon is the tolerated leftover
        (False, "fifo", [], "auto_null.monitor", True, True, True),
        # capture on: the source and its FIFO are loaded and the default
        (True, "fifo", ["voicein"], "voicein", True, True, True),
        # capture stopped but the source was left loaded
        (False, "fifo", ["voicein"], "voicein", False, False, True),
        # a fresh heartbeat but the source did not load
        (True, "absent", [], "voiceout.monitor", False, False, False),
        # capture off with the source left loaded and a regular file at the sink path
        (False, "file", ["voicein"], "auto_null.monitor", False, True, False),
    ],
)
def test_component_rows_are_capture_aware(
    tmp_path,
    monkeypatch,
    active,
    path,
    sources,
    default_source,
    source_ok,
    default_ok,
    fifo_ok,
):
    sink = str(tmp_path / "pulseaudio.fifo")
    if path == "fifo":
        os.mkfifo(sink)
    elif path == "file":
        with open(sink, "wb"):
            pass
    rows = _component_rows(
        monkeypatch,
        sink,
        active=active,
        sources=sources,
        default_source=default_source,
    )

    if active:
        source_row = f"source '{cli.SOURCE_NAME}' connected"
        default_row = f"default source is '{cli.SOURCE_NAME}'"
        fifo_row = f"FIFO {sink}"
    else:
        source_row = (
            f"source '{cli.SOURCE_NAME}' connected"
            if sources
            else f"source '{cli.SOURCE_NAME}' absent (no capture runs)"
        )
        default_row = f"default source is '{default_source}' (capture off)"
        if path == "file":
            fifo_row = f"FIFO {sink} exists and is not a FIFO"
        elif os.path.exists(sink):
            fifo_row = f"FIFO {sink}"
        else:
            fifo_row = f"FIFO {sink} not present (capture off)"
    assert rows[source_row][0] is source_ok, source_row
    assert rows[default_row][0] is default_ok, default_row
    assert rows[fifo_row][0] is fifo_ok, fifo_row
    if path == "file":
        assert f"remove the file at {sink}" in rows[fifo_row][1]
    if not source_ok:
        assert "jupyterlab_audio start -d" in rows[source_row][1]


def test_component_rows_carry_the_guardian_and_pin_and_no_rec_gate(tmp_path, monkeypatch):
    sink = str(tmp_path / "pulseaudio.fifo")
    os.mkfifo(sink)
    rows = _component_rows(
        monkeypatch,
        sink,
        active=True,
        sources=["voicein"],
        default_source="voicein",
    )

    assert rows["source guardian running"][0] is True
    assert "default-source pin in ~/.config/pulse/client.conf" in rows
    assert "rec gate first on PATH" not in rows


def test_component_rows_report_the_guardian_liveness(tmp_path, monkeypatch):
    sink = str(tmp_path / "pulseaudio.fifo")
    os.mkfifo(sink)
    rows = _component_rows(
        monkeypatch,
        sink,
        active=True,
        sources=["voicein"],
        default_source="voicein",
        guardian=False,
    )

    assert rows["source guardian running"][0] is False
    assert "jupyterlab_audio start -d" in rows["source guardian running"][1]
