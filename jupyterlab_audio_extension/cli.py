"""Operator CLI for the audio-capture container plumbing.

The extension itself never starts or configures PulseAudio or SoX - per the acceptance
criteria (group F) that plumbing is out of scope of the browser + bridge halves. This CLI
is a separate operator convenience for provisioning and verifying that plumbing inside the
container, exactly as documented in ``docs/jupyterlab-enable-claude-voice.md``.

Commands:
  install   - install packages, provision the lab-owned FIFO directory, write the PulseAudio
              client config, pin the default source and the extension's sink_path, and
              remove a rec gate an older version installed; does not start the daemon
  start     - start the userspace PulseAudio daemon, load the pipe-sink (which creates the
              speaker FIFO) as the default sink, and start the source guardian, which loads
              the pipe-source (which creates the capture FIFO) while a tab captures
  stop      - stop the source guardian and kill the userspace PulseAudio daemon
  validate  - check every component is in place and print how to configure what is missing,
              including the AUDIODRIVER=pulseaudio setting the claude process needs
  status    - print one read-only report: the installed distribution, the required software
              with apt and conda examples for what is missing, and every bridge component
"""

from __future__ import annotations

import argparse
import http.client
import json
import os
import shutil
import signal
import stat
import subprocess
import sys
import time
import urllib.error
import urllib.request

from .sink import CAPTURE_MARKER_NAME
from .speaker import SPEAKER_FIFO_NAME, STOP_MARKER_NAME

DEFAULT_SINK_PATH = "/run/voice/pulseaudio.fifo"
SOURCE_NAME = "voicein"
SPEAKER_SINK_NAME = "voiceout"
SPEAKER_RATE = 48000
SPEAKER_CHANNELS = 2
# Test seam: a functional start -d test points the CLI at an isolated daemon instead of the
# lab's /tmp/pulse-lab.
PULSE_RUNTIME_PATH = os.environ.get("JUPYTERLAB_AUDIO_PULSE_RUNTIME", "/tmp/pulse-lab")
PULSE_SOCKET = f"{PULSE_RUNTIME_PATH}/native"
PULSE_CLIENT_CONF = "/etc/pulse/client.conf"
# libpulse parses exactly one client.conf: the user file, when present, shadows /etc, so
# install writes both default-server and default-source into it.
USER_PULSE_CLIENT_CONF = os.path.expanduser("~/.config/pulse/client.conf")
RATE = 16000
CHANNELS = 1
SAMPLE_FORMAT = "s16le"
APT_PACKAGES = ["pulseaudio", "pulseaudio-utils", "sox", "libsox-fmt-pulse"]

PLAYER_ROUTE = "/jupyterlab-audio-extension/player"
TOKEN_ENV = ("JUPYTERHUB_API_TOKEN", "JPY_API_TOKEN", "JUPYTER_TOKEN")

# A rec gate an older version installed; removed when its sentinel matches.
OLD_REC_GATE_PATH = "/usr/local/bin/rec"

# ------------------------------------------------------------------------------ colour

# conservative palette: status only - success / failure / warning
_ANSI = {"green": "32", "red": "31", "yellow": "33"}
# colour only when the terminal is capable: a real TTY, not a dumb terminal, and NO_COLOR
# unset (https://no-color.org); machine consumers should use --json, which never colours
_COLOR = (
    sys.stdout.isatty()
    and os.environ.get("TERM") != "dumb"
    and os.environ.get("NO_COLOR") is None
)


def _color(enabled: bool) -> None:
    """Override colour output (used to silence colour in --json mode)."""
    global _COLOR
    _COLOR = enabled


def _c(text: str, name: str) -> str:
    return f"\033[{_ANSI[name]}m{text}\033[0m" if _COLOR else text


def _ok() -> str:
    return _c("[ OK ]", "green")


def _miss() -> str:
    return _c("[MISS]", "red")


def _current_user() -> str:
    import getpass

    return getpass.getuser()


def _pulse_env() -> dict:
    env = dict(os.environ)
    env["PULSE_RUNTIME_PATH"] = PULSE_RUNTIME_PATH
    return env


def _run(cmd, *, dry: bool = False, sudo: bool = False) -> int:
    if sudo and os.geteuid() != 0:
        cmd = ["sudo", *cmd]
    print(f"  $ {' '.join(cmd)}")
    if dry:
        return 0
    return subprocess.run(cmd, env=_pulse_env()).returncode


def _pactl(*args, pin_server: bool = False) -> tuple[int, str]:
    env = _pulse_env()
    if pin_server:
        # status reads the CLI's socket, not a daemon autospawned from client.conf
        env["PULSE_SERVER"] = env.get("PULSE_SERVER") or f"unix:{PULSE_SOCKET}"
    try:
        res = subprocess.run(
            ["pactl", *args],
            env=env,
            capture_output=True,
            text=True,
            timeout=10,
        )
        return res.returncode, (res.stdout or "")
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return 1, ""


def _sox_has_pulse() -> bool:
    try:
        res = subprocess.run(
            ["sox", "-h"], capture_output=True, text=True, timeout=10
        )
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return False
    return "pulseaudio" in (res.stdout + res.stderr).lower()


def _package_checks() -> list:
    return [
        ("pulseaudio on PATH", shutil.which("pulseaudio") is not None,
         "apt install pulseaudio"),
        ("pactl on PATH", shutil.which("pactl") is not None,
         "apt install pulseaudio-utils"),
        ("sox / rec on PATH", shutil.which("rec") is not None,
         "apt install sox"),
        ("sox pulseaudio driver", _sox_has_pulse(),
         "apt install libsox-fmt-pulse"),
    ]


def _client_conf_path() -> str:
    """The one client.conf libpulse reads: PULSE_CLIENTCONFIG, else the user file when it
    exists, else /etc/pulse/client.conf."""
    override = os.environ.get("PULSE_CLIENTCONFIG")
    if override:
        return override
    if os.path.exists(USER_PULSE_CLIENT_CONF):
        return USER_PULSE_CLIENT_CONF
    return PULSE_CLIENT_CONF


def _client_conf_scan(lines) -> dict:
    """The values libpulse applies.

    libpulse stops at the first line that is not blank, a '#'/';' comment, a '[section]',
    a '.directive' or a 'key = value'; the last value wins."""
    values = {}
    for line in lines:
        stripped = line.strip()
        if not stripped or stripped[0] in "#;[" or stripped.startswith("."):
            continue
        if "=" not in stripped:
            return values
        key, value = stripped.split("=", 1)
        values[key.strip()] = value.strip()
    return values


def _client_conf_has_default_server() -> bool:
    try:
        with open(_client_conf_path(), encoding="utf-8") as handle:
            values = _client_conf_scan(handle)
    except OSError:
        return False
    return values.get("default-server") == f"unix:{PULSE_SOCKET}"


def _client_conf_has_default_source() -> bool:
    """True when the effective client.conf pins the default source to voicein."""
    try:
        with open(_client_conf_path(), encoding="utf-8") as handle:
            values = _client_conf_scan(handle)
    except OSError:
        return False
    return values.get("default-source") == SOURCE_NAME


def _is_fifo(path: str) -> bool:
    try:
        return stat.S_ISFIFO(os.stat(path).st_mode)
    except OSError:
        return False


def _daemon_running() -> bool:
    rc, _ = _pactl("info")
    return rc == 0


def _sink_loaded() -> bool:
    _, sinks = _pactl("list", "short", "sinks")
    return SPEAKER_SINK_NAME in sinks


def _suspend_on_idle_loaded() -> bool:
    _, modules = _pactl("list", "short", "modules")
    return "module-suspend-on-idle" in modules


def _is_our_gate(path: str) -> bool:
    """True when the file at path is the rec gate an older install wrote."""
    try:
        with open(path, "rb") as handle:
            return b"jupyterlab_audio rec gate" in handle.read()
    except OSError:
        return False


def _start_pulse_and_source(sink: str, dry: bool) -> None:
    """Start the userspace PulseAudio daemon (if needed) and expose the speaker pipe-sink;
    the source guardian owns the capture source."""
    if not dry and _daemon_running():
        print("  PulseAudio already running")
    else:
        if not dry:
            os.makedirs(PULSE_RUNTIME_PATH, exist_ok=True)
            os.chmod(PULSE_RUNTIME_PATH, 0o700)
        _run(
            [
                "pulseaudio",
                "--daemonize=yes",
                "--exit-idle-time=-1",
                "-n",
                "--load=module-native-protocol-unix",
            ],
            dry=dry,
        )
    speaker = os.path.join(os.path.dirname(sink), SPEAKER_FIFO_NAME)
    if not dry and _sink_loaded():
        print(f"  sink '{SPEAKER_SINK_NAME}' already loaded")
    else:
        # module-pipe-sink reuses an existing FIFO but on unload removes only one it created.
        if _is_fifo(speaker):
            _run(["rm", "-f", speaker], dry=dry)
        _run(
            [
                "pactl",
                "load-module",
                "module-pipe-sink",
                f"sink_name={SPEAKER_SINK_NAME}",
                f"file={speaker}",
                f"format={SAMPLE_FORMAT}",
                f"rate={SPEAKER_RATE}",
                f"channels={SPEAKER_CHANNELS}",
                "use_system_clock_for_timing=yes",
            ],
            dry=dry,
        )
    _run(["pactl", "set-default-sink", SPEAKER_SINK_NAME], dry=dry)
    # An idle sink is suspended after 5 s, so the pipe-sink writes nothing while nothing plays.
    if dry or not _suspend_on_idle_loaded():
        _run(["pactl", "load-module", "module-suspend-on-idle"], dry=dry)


def _stop_daemon() -> int:
    return _run(["pulseaudio", "--kill"])


# --------------------------------------------------------------------------- guardian

# The source guardian owns the capture source: it loads module-pipe-source voicein while
# the extension's capture heartbeat is fresh and unloads it when capture stops. The pin in
# the user client.conf makes every reader's default source voicein, so a reader started
# while no capture runs fails with "No such entity" instead of blocking on a monitor.
GUARDIAN_POLL_S = 0.1
GUARDIAN_STALE_MS = 500
GUARDIAN_PID_NAME = ".guardian.pid"
GUARDIAN_LOG_NAME = ".guardian.log"


def _capture_active(sink: str) -> bool:
    """True when the capture heartbeat beside the sink is fresh (<= GUARDIAN_STALE_MS)."""
    marker = os.path.join(os.path.dirname(sink) or "/", CAPTURE_MARKER_NAME)
    try:
        with open(marker, encoding="ascii") as handle:
            stamp = int(handle.read().strip())
    except (OSError, ValueError):
        return False
    return int(time.time() * 1000) - stamp <= GUARDIAN_STALE_MS


def _guardian_pid_path(sink: str) -> str:
    """The guardian pidfile beside the sink FIFO."""
    return os.path.join(os.path.dirname(sink) or "/", GUARDIAN_PID_NAME)


def _guardian_running(sink: str) -> bool:
    """True when the pidfile names a live process that holds the guardian lock.

    The pid is only a fast negative: a reused or zombie pid passes os.kill, so the
    guardian's own flock decides ownership."""
    import fcntl

    path = _guardian_pid_path(sink)
    try:
        with open(path, encoding="ascii") as handle:
            pid = int(handle.read().strip())
        if pid <= 0:
            return False
        os.kill(pid, 0)
    except (OSError, ValueError):
        return False
    try:
        with open(path, encoding="ascii") as handle:
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                return True  # EWOULDBLOCK: the live process holds the guardian lock
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    except OSError:
        return False
    return False


def _guardian_log(sink: str, message: str) -> None:
    """Append one transition line to the guardian log beside the sink."""
    path = os.path.join(os.path.dirname(sink) or "/", GUARDIAN_LOG_NAME)
    try:
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(f"{time.strftime('%Y-%m-%dT%H:%M:%S')} {message}\n")
    except OSError:
        pass


def _start_guardian(sink: str) -> bool:
    """Spawn the detached guardian unless its pidfile names a live process."""
    if _guardian_running(sink):
        print("  source guardian already running")
        return True
    log_path = os.path.join(os.path.dirname(sink) or "/", GUARDIAN_LOG_NAME)
    try:
        with open(log_path, "a", encoding="utf-8") as log:
            subprocess.Popen(
                [
                    sys.executable,
                    "-m",
                    "jupyterlab_audio_extension.cli",
                    "guardian",
                    "--sink-path",
                    sink,
                ],
                env=_pulse_env(),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=log,
                start_new_session=True,
            )
    except OSError as exc:
        print(f"  cannot start the source guardian: {exc}")
        return False
    for _ in range(50):
        if _guardian_running(sink):
            print("  source guardian running")
            return True
        time.sleep(GUARDIAN_POLL_S)
    print(f"  source guardian did not start - see {log_path}")
    return False


def _stop_guardian(sink: str) -> int:
    """Stop the guardian named by the pidfile and clear a stale pidfile."""
    if not _guardian_running(sink):
        try:
            os.unlink(_guardian_pid_path(sink))
        except OSError:
            pass
        print("  source guardian is not running")
        return 0
    try:
        with open(_guardian_pid_path(sink), encoding="ascii") as handle:
            pid = int(handle.read().strip())
        os.kill(pid, signal.SIGTERM)
    except (OSError, ValueError):
        pass
    for _ in range(50):
        if not _guardian_running(sink):
            break
        time.sleep(GUARDIAN_POLL_S)
    else:
        try:
            os.kill(pid, signal.SIGKILL)
        except OSError:
            pass
    try:
        os.unlink(_guardian_pid_path(sink))
    except OSError:
        pass
    print("  source guardian stopped")
    return 0


def _guardian_tick(sink: str) -> None:
    """Reconcile the module table with the capture heartbeat.

    pactl runs once per tick for the module table; load, unload and default commands run
    only on transitions. The loopback is loaded only once voicein exists, and every
    loopback naming voicein is unloaded before the source itself.
    """
    active = _capture_active(sink)
    _, modules = _pactl("list", "short", "modules")
    lines = modules.splitlines()
    sources = [
        ln
        for ln in lines
        if "module-pipe-source" in ln and f"source_name={SOURCE_NAME}" in ln
    ]
    loopbacks = [
        ln for ln in lines if "module-loopback" in ln and f"source={SOURCE_NAME}" in ln
    ]
    drain = any("module-null-sink" in ln and "sink_name=voicedrain" in ln for ln in lines)
    if not active:
        for ln in loopbacks:
            _pactl("unload-module", ln.split()[0])
            _guardian_log(sink, f"unloaded loopback {ln.split()[0]}")
        for ln in sources:
            _pactl("unload-module", ln.split()[0])
            _guardian_log(sink, f"unloaded source '{SOURCE_NAME}'")
        return

    changed = False
    loaded = bool(sources)
    if not sources:
        # A loopback naming a missing voicein is bound to some other source; unload it
        # before the reload so the one loaded after the source binds to voicein.
        for ln in loopbacks:
            _pactl("unload-module", ln.split()[0])
            _guardian_log(sink, f"unloaded orphan loopback {ln.split()[0]}")
        loopbacks = []
        # A FIFO left by a daemon killed without unloading the source blocks the reload;
        # module-pipe-source refuses an existing path.
        if _is_fifo(sink):
            try:
                os.unlink(sink)
                _guardian_log(sink, f"removed leftover FIFO {sink}")
            except OSError:
                pass
        rc, _ = _pactl(
            "load-module",
            "module-pipe-source",
            f"source_name={SOURCE_NAME}",
            f"file={sink}",
            f"format={SAMPLE_FORMAT}",
            f"rate={RATE}",
            f"channels={CHANNELS}",
        )
        if rc == 0:
            loaded = True
            changed = True
            _guardian_log(sink, f"loaded source '{SOURCE_NAME}' at {sink}")
    if loaded:
        if (
            not drain
            and _pactl("load-module", "module-null-sink", "sink_name=voicedrain")[0] == 0
        ):
            changed = True
            _guardian_log(sink, "loaded sink voicedrain")
        if not loopbacks and _pactl(
            "load-module", "module-loopback", f"source={SOURCE_NAME}", "sink=voicedrain"
        )[0] == 0:
            changed = True
            _guardian_log(sink, "loaded the loopback to voicedrain")
        for ln in loopbacks[1:]:
            _pactl("unload-module", ln.split()[0])
            _guardian_log(sink, f"unloaded duplicate loopback {ln.split()[0]}")
    if changed:
        _pactl("set-default-source", SOURCE_NAME)


def cmd_guardian(args) -> int:
    """Run the source guardian loop until killed (hidden subcommand)."""
    import fcntl

    sink = args.sink_path
    pid_path = _guardian_pid_path(sink)
    try:
        lock = open(pid_path, "a+", encoding="ascii")
    except OSError:
        return 1
    try:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        lock.close()
        return 0  # another guardian owns this sink
    lock.seek(0)
    lock.truncate()
    lock.write(str(os.getpid()))
    lock.flush()
    _guardian_log(sink, "guardian started")
    print("guardian started", flush=True)  # the ready line a test reads, never a timer
    while True:
        _guardian_tick(sink)
        time.sleep(GUARDIAN_POLL_S)


# --------------------------------------------------------------------------- install


def _install_packages(dry: bool) -> bool:
    """Install the audio stack via apt (``apt-get update`` + ``install``), using sudo when
    not already root. Returns True when an apt-get command failed, or when apt-get is
    missing and a package is not installed.

    conda is intentionally not used: the conda-forge ``sox`` build ships without the
    pulseaudio I/O driver, so a sox that can record from pulse must come from the Debian
    ``sox`` + ``libsox-fmt-pulse`` build. When apt needs root, sudo prompts the operator
    for a password interactively; this CLI does not capture stdio, so the prompt passes
    straight through to the user's terminal.
    """
    if not dry and shutil.which("apt-get") is None:
        if all(ok for _label, ok, _fix in _package_checks()):
            print("  apt-get not found - every package is already installed")
            return False
        print("  apt-get not found - install these with your platform's package manager:")
        print(f"    {' '.join(APT_PACKAGES)}")
        print("    (sox must include the pulseaudio driver; Debian: libsox-fmt-pulse)")
        return True

    need_sudo = os.geteuid() != 0
    if need_sudo and not dry:
        print("  apt needs root - sudo will prompt for your password")
    failed = _run(["apt-get", "update"], dry=dry, sudo=need_sudo) != 0
    rc = _run(["apt-get", "install", "-y", *APT_PACKAGES], dry=dry, sudo=need_sudo)
    if not dry and rc != 0:
        print("  apt install failed - install these another way:")
        print(f"    {' '.join(APT_PACKAGES)}")
        print("    (sox must include the pulseaudio driver; Debian: libsox-fmt-pulse)")
    return failed or rc != 0


def _install_client_pin(dry: bool) -> int:
    """Write the managed [options] block into the effective client.conf.

    libpulse parses exactly one client.conf, so the block carries default-server as well as
    default-source; a user file with only the pin would shadow the system default-server.
    The block goes first and a preserved default-server/default-source line is commented out,
    so no later line overrides the pin; the block is replaced, so install is idempotent."""
    block = (
        "# BEGIN jupyterlab_audio\n"
        "[options]\n"
        f"default-server = unix:{PULSE_SOCKET}\n"
        f"default-source = {SOURCE_NAME}\n"
        "# END jupyterlab_audio\n"
    )
    path = os.environ.get("PULSE_CLIENTCONFIG") or USER_PULSE_CLIENT_CONF
    if dry:
        print(f"  $ write the managed jupyterlab_audio block to {path}:")
        for line in block.splitlines():
            print(f"      {line}")
        return 0
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, encoding="utf-8") as handle:
            original = handle.read()
    except OSError:
        original = ""
    kept = []
    inside = False
    for line in original.splitlines(keepends=True):
        if line.strip() == "# BEGIN jupyterlab_audio":
            inside = True
            continue
        if line.strip() == "# END jupyterlab_audio":
            inside = False
            continue
        if not inside:
            key = line.split("=", 1)[0].strip()
            if key in ("default-server", "default-source"):
                print(f"  commented out {key} in {path} - the managed block sets it")
                line = "# " + line
            kept.append(line)
    text = "".join(kept)
    if text and not text.endswith("\n"):
        text += "\n"
    try:
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(block + text)
    except OSError as exc:
        print(f"  cannot write {path}: {exc}")
        return 1
    print(f"  pinned default-server and default-source = {SOURCE_NAME} in {path}")
    return 0


def _remove_old_rec_gate(dry: bool) -> int:
    """Remove the rec wrapper an older install wrote; never touch a foreign file."""
    path = OLD_REC_GATE_PATH
    if not os.path.exists(path):
        return 0
    if not _is_our_gate(path):
        print(f"  {path} exists and is not the audio rec gate - leaving it")
        return 1
    return _run(["rm", "-f", path], dry=dry, sudo=True)


def cmd_install(args) -> int:
    sink = args.sink_path
    sink_dir = os.path.dirname(sink) or "/"
    dry = args.dry_run
    user = _current_user()

    print("Provisioning audio-capture plumbing (operator tool; the extension never does this).")
    if dry:
        print(_c("DRY RUN - nothing will be executed.", "yellow") + "\n")

    print("1) Install packages")
    failed = _install_packages(dry)

    print(f"\n2) Provision runtime dir {sink_dir}")
    if os.path.isdir(sink_dir):
        print(f"  {sink_dir} already exists - leaving ownership unchanged")
    else:
        failed |= _run(
            ["install", "-d", "-m", "0755", "-o", user, "-g", user, sink_dir],
            dry=dry,
            sudo=True,
        ) != 0

    print(f"\n3) Make the daemon discoverable in {PULSE_CLIENT_CONF}")
    line = f"default-server = unix:{PULSE_SOCKET}"
    failed |= _run(
        [
            "sh",
            "-c",
            f'grep -qF "{line}" {PULSE_CLIENT_CONF} 2>/dev/null '
            f'|| echo "{line}" >> {PULSE_CLIENT_CONF}',
        ],
        dry=dry,
        sudo=True,
    ) != 0

    cfg = _jupyter_server_config()
    print(f"\n4) Point the extension at the sink in {cfg}")
    _write_sink_config(cfg, sink, dry)

    print("\n5) Pin the default source and remove the old rec gate")
    failed |= _install_client_pin(dry) != 0
    failed |= _remove_old_rec_gate(dry) != 0

    if failed:
        print("\n" + _c("install failed - fix the errors above and run install again.", "red"))
        return 1

    print("\nDone. install does not start the daemon. Next steps:\n")
    print("  1) start the bridge (also re-run after every container restart):")
    print("       jupyterlab_audio start -d")
    print("  2) set the SoX driver in the shell that launches claude:")
    print("       bash:  export AUDIODRIVER=pulseaudio")
    print("       fish:  set -gx AUDIODRIVER pulseaudio")
    print(
        "  3) in a shell that has already run rec, open a new shell before\n"
        "     recording - the shell may keep the old resolved rec path"
    )
    print(
        "\nThen verify with:\n"
        "  jupyterlab_audio validate"
    )
    return 0


# -------------------------------------------------------------------------- validate


def _component_checks(sink: str, *, pin_server: bool = False) -> list:
    """The rows after the package checks: the runtime dir, the FIFOs, the daemon and the
    source guardian, the source and sink with the defaults, the client configs and
    AUDIODRIVER. The voicein rows depend on whether a tab currently captures: the guardian
    loads the source while capture runs and removes it afterwards."""
    sink_dir = os.path.dirname(sink) or "/"
    speaker = os.path.join(os.path.dirname(sink), SPEAKER_FIFO_NAME)
    pin = {"pin_server": True} if pin_server else {}
    rc_info, info = _pactl("info", **pin)
    _, sources = _pactl("list", "short", "sources", **pin)
    _, sinks = _pactl("list", "short", "sinks", **pin)

    default_source = ""
    default_sink = ""
    for ln in info.splitlines():
        if ln.startswith("Default Source:"):
            default_source = ln.split(":", 1)[1].strip()
        if ln.startswith("Default Sink:"):
            default_sink = ln.split(":", 1)[1].strip()

    # The source is only functionally connected when its backing FIFO is a real FIFO; a
    # loaded module against a missing or non-FIFO path must never read green. While no
    # capture runs, the source must be absent and an absent FIFO is the correct state; a
    # FIFO left by a killed daemon is tolerated, a non-FIFO at the path is not.
    active = _capture_active(sink)
    fifo_exists = os.path.exists(sink)
    fifo_ok = _is_fifo(sink)
    source_loaded = SOURCE_NAME in sources
    fifo_fix = "created by module-pipe-source while capture runs: jupyterlab_audio start -d"
    if active:
        source_ok = source_loaded and fifo_ok
        default_source_ok = default_source == SOURCE_NAME
        fifo_label = f"FIFO {sink}"
        source_label = f"source '{SOURCE_NAME}' connected"
        default_source_label = f"default source is '{SOURCE_NAME}'"
    else:
        fifo_ok = (not fifo_exists) or fifo_ok
        source_ok = not source_loaded
        default_source_ok = default_source != SOURCE_NAME
        if fifo_exists and not fifo_ok:
            fifo_label = f"FIFO {sink} exists and is not a FIFO"
            fifo_fix = f"remove the file at {sink}; module-pipe-source cannot replace it"
        elif fifo_exists:
            fifo_label = f"FIFO {sink}"
        else:
            fifo_label = f"FIFO {sink} not present (capture off)"
        source_label = (
            f"source '{SOURCE_NAME}' connected"
            if source_loaded
            else f"source '{SOURCE_NAME}' absent (no capture runs)"
        )
        default_source_label = (
            f"default source is '{default_source or 'unknown'}' (capture off)"
        )
    speaker_ok = _is_fifo(speaker)

    return [
        (f"runtime dir {sink_dir}", os.path.isdir(sink_dir),
         f"sudo install -d -m 0755 -o $(id -un) -g $(id -gn) {sink_dir}"),
        (fifo_label, fifo_ok, fifo_fix),
        ("PulseAudio daemon reachable", rc_info == 0,
         "jupyterlab_audio start"),
        ("source guardian running", _guardian_running(sink),
         "jupyterlab_audio start -d"),
        (source_label, source_ok,
         "jupyterlab_audio start -d  (the guardian loads it while capture runs)"),
        (default_source_label, default_source_ok,
         "jupyterlab_audio start -d  (the guardian sets it while capture runs)"),
        (f"speaker FIFO {speaker}", speaker_ok,
         "created by module-pipe-sink: jupyterlab_audio start"),
        (f"sink '{SPEAKER_SINK_NAME}' connected", (SPEAKER_SINK_NAME in sinks) and speaker_ok,
         "jupyterlab_audio start"),
        (f"default sink is '{SPEAKER_SINK_NAME}'", default_sink == SPEAKER_SINK_NAME and speaker_ok,
         f"jupyterlab_audio start  (or: pactl set-default-sink {SPEAKER_SINK_NAME})"),
        ("default-server in client.conf", _client_conf_has_default_server(),
         "jupyterlab_audio install"),
        ("default-source pin in ~/.config/pulse/client.conf",
         _client_conf_has_default_source(),
         "jupyterlab_audio install"),
        ("AUDIODRIVER=pulseaudio in this env", os.environ.get("AUDIODRIVER") == "pulseaudio",
         "export AUDIODRIVER=pulseaudio  (must be set in the claude process)"),
    ]


def cmd_validate(args) -> int:
    sink = args.sink_path
    checks = [*_package_checks(), *_component_checks(sink)]

    missing = [(label, fix) for label, ok, fix in checks if not ok]
    ok_all = not missing
    sink_line = f'c.AudioCapture.sink_path = "{sink}"'

    if args.json:
        _color(False)
        payload = {
            "ok": ok_all,
            "sink_path": sink,
            "checks": [
                {"name": label, "ok": ok, "fix": (None if ok else fix)}
                for label, ok, fix in checks
            ],
            "missing": [{"name": label, "fix": fix} for label, fix in missing],
            "config": {
                "sink_path_line": sink_line,
                "audiodriver": "AUDIODRIVER=pulseaudio",
            },
        }
        print(json.dumps(payload, indent=2))
        return 0 if ok_all else 1

    print("Audio-capture component check\n")
    for label, ok, _fix in checks:
        print(f"  {_ok() if ok else _miss()}  {label}")

    if missing:
        print("\n" + _c("How to configure what is missing:", "yellow"))
        for label, fix in missing:
            print(f"  - {label}:")
            print(f"      {fix}")

    print("\nExtension sink path (set in jupyter_server_config.py, then restart the server):")
    print(f"  {sink_line}")

    print("\nMake PulseAudio the SoX driver in the shell that launches claude:")
    print("  bash:  export AUDIODRIVER=pulseaudio")
    print("  fish:  set -gx AUDIODRIVER pulseaudio")

    if ok_all:
        print("\n" + _c("All components in place.", "green"))
    else:
        print("\n" + _c("Some components are missing (see above).", "yellow"))
    return 0 if ok_all else 1


# --------------------------------------------------------------------------- status

# Required system packages: (row label, apt package, conda package), in _package_checks order.
SOFTWARE = [
    ("pulseaudio", "pulseaudio", "pulseaudio"),
    ("pulseaudio-utils (pactl)", "pulseaudio-utils", "pulseaudio"),
    ("sox (rec)", "sox", "sox"),
    ("libsox-fmt-pulse (SoX PulseAudio driver)", "libsox-fmt-pulse", "sox"),
]


def _distribution_check() -> tuple:
    """(row label, present, fix) for the installed distribution and its metadata version."""
    from importlib.metadata import PackageNotFoundError, version

    try:
        return (
            f"distribution jupyterlab_audio_extension {version('jupyterlab_audio_extension')}",
            True,
            "",
        )
    except PackageNotFoundError:
        return (
            "distribution jupyterlab_audio_extension (metadata unavailable)",
            False,
            "pip install jupyterlab-audio-extension",
        )


def _software_rows() -> list:
    """(label, present, apt example, conda example) per package; _package_checks and
    SOFTWARE are in the same order."""
    return [
        (label, ok, f"sudo apt-get install -y {apt}", f"conda install -c conda-forge {conda}")
        for (label, apt, conda), (_check, ok, _fix) in zip(SOFTWARE, _package_checks())
    ]


def cmd_status(args) -> int:
    sink = args.sink_path
    distribution = _distribution_check()
    software = _software_rows()
    checks = _component_checks(sink, pin_server=True)

    missing_software = [row for row in software if not row[1]]
    missing = [(label, fix) for label, ok, fix in checks if not ok]
    if not distribution[1]:
        missing.insert(0, (distribution[0], distribution[2]))
    ok_all = not missing and not missing_software

    if args.json:
        _color(False)
        payload = {
            "ok": ok_all,
            "sink_path": sink,
            "distribution": {
                "name": distribution[0],
                "ok": distribution[1],
                "fix": None if distribution[1] else distribution[2],
            },
            "software": [
                {"name": label, "ok": ok, "apt": apt, "conda": conda}
                for label, ok, apt, conda in software
            ],
            "checks": [
                {"name": label, "ok": ok, "fix": None if ok else fix}
                for label, ok, fix in checks
            ],
        }
        print(json.dumps(payload, indent=2))
        return 0 if ok_all else 1

    print("Audio extension status\n")
    print(f"  {_ok() if distribution[1] else _miss()}  {distribution[0]}")
    print("\nRequired software")
    for label, ok, _apt, _conda in software:
        print(f"  {_ok() if ok else _miss()}  {label}")
    if missing_software:
        print("\n" + _c("How to install what is missing:", "yellow"))
        for label, _present, apt, conda in missing_software:
            print(f"  - {label}:")
            print(f"      apt:   {apt}")
            print(f"      conda: {conda}")
        print(
            "\n  conda-forge SoX lacks the PulseAudio driver; install sox and\n"
            "  libsox-fmt-pulse with apt. The stack is installed with apt and these\n"
            "  conda lines are for reference; a conda pulseaudio can start a second\n"
            "  daemon that masks the bridge."
        )
    else:
        print("\n" + _c("All required software is present.", "green"))

    print("\nAudio bridge")
    for label, ok, _fix in checks:
        print(f"  {_ok() if ok else _miss()}  {label}")

    if missing:
        print("\n" + _c("How to fix what is missing:", "yellow"))
        for label, fix in missing:
            print(f"  - {label}:")
            print(f"      {fix}")
    if missing or missing_software:
        print("\n" + _c("Some components are missing (see above).", "yellow"))
        return 1

    print("\n" + _c("All components in place.", "green"))
    return 0


# ----------------------------------------------------------------------- start / stop


def _stop_marker(sink: str) -> str:
    """The stop marker file beside the sink FIFO."""
    return os.path.join(os.path.dirname(sink) or "/", STOP_MARKER_NAME)


def _record_shutdown(sink: str) -> None:
    """Record a deliberate shutdown so the player reports the sink off."""
    marker = _stop_marker(sink)
    if os.path.isdir(os.path.dirname(marker)):
        with open(marker, "w", encoding="utf-8"):
            pass
        print("Recorded the audio output as shut down.")


def cmd_start(args) -> int:
    sink = args.sink_path
    print(f"Starting PulseAudio voice bridge (source '{SOURCE_NAME}' -> {sink})")
    _start_pulse_and_source(sink, dry=False)
    if _daemon_running() and _sink_loaded():
        _start_guardian(sink)
    if not _daemon_running() or not _sink_loaded() or not _guardian_running(sink):
        print(
            f"Failed to start the PulseAudio daemon, load sink '{SPEAKER_SINK_NAME}' "
            "or start the source guardian - run: jupyterlab_audio validate"
        )
        return 1
    try:
        os.unlink(_stop_marker(sink))
    except FileNotFoundError:
        pass  # no stop marker to clear
    if args.detached:
        print(
            "Daemon and source guardian running (detached). Stop them with: "
            "jupyterlab_audio stop"
        )
        return 0
    print("Daemon running. Press Ctrl-C to stop.")
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        print("\nStopping...")
        _stop_guardian(sink)
        if _stop_daemon() == 0:
            _record_shutdown(sink)
    return 0


def cmd_stop(args) -> int:
    _stop_guardian(args.sink_path)
    if not _daemon_running():
        print("PulseAudio daemon is not running.")
        _record_shutdown(args.sink_path)
        return 0
    print("Stopping PulseAudio daemon...")
    rc = _stop_daemon()
    print("Stopped." if rc == 0 else "Stop command returned non-zero.")
    if rc == 0:
        _record_shutdown(args.sink_path)
    return rc


def _jupyter_server_config() -> str:
    return os.path.join(os.path.expanduser("~"), ".jupyter", "jupyter_server_config.py")


def _config_has_sink_path(path: str) -> bool:
    try:
        with open(path, encoding="utf-8") as handle:
            for raw in handle:
                stripped = raw.strip()
                if not stripped or stripped.startswith("#"):
                    continue
                if (
                    "c.AudioCapture.sink_path" in stripped
                    or "c.VoiceCapture.sink_path" in stripped
                ):
                    return True
    except OSError:
        pass
    return False


def _write_sink_config(cfg: str, sink: str, dry: bool) -> None:
    """Write the `c.AudioCapture.sink_path` line into the Jupyter server config if absent."""
    setting = f'c.AudioCapture.sink_path = "{sink}"'
    if not dry and _config_has_sink_path(cfg):
        print(f"  sink_path already set in {cfg} - leaving it")
        return
    if dry:
        print(f"  $ printf '\\n{setting}\\n' >> {cfg}")
        return
    os.makedirs(os.path.dirname(cfg), exist_ok=True)
    with open(cfg, "a", encoding="utf-8") as handle:
        handle.write(f"\n{setting}\n")
    print(f"  wrote {setting}")
    print("  restart the Jupyter server for it to take effect")


# --------------------------------------------------------------------- player (client)


class _PlayerRefused(Exception):
    """A player request the CLI refuses before sending it."""


def _env_token() -> str:
    for name in TOKEN_ENV:
        value = os.environ.get(name, "")
        if value:
            return value
    return ""


def _running_servers(records) -> str:
    listed = ", ".join(
        f"{record.get('port')}{record.get('base_url') or '/'}"
        + ("" if record.get("token") else " (no token)")
        for record in records
    )
    return listed or "none"


def _server_records() -> list:
    """One bounded `jupyter server list --json`; lines that are not JSON objects are skipped."""
    try:
        result = subprocess.run(
            ["jupyter", "server", "list", "--json"],
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise _PlayerRefused(f"cannot run `jupyter server list --json`: {exc}") from exc
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip() or "exit " + str(result.returncode)
        raise _PlayerRefused(f"`jupyter server list --json` failed: {detail}")
    records = []
    for line in result.stdout.splitlines():
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if isinstance(record, dict):
            records.append(record)
    return records


def _matching_records(records) -> list:
    root = os.environ.get("JUPYTER_SERVER_ROOT", "")
    if not root:
        return list(records)
    wanted = os.path.abspath(root)
    return [
        record
        for record in records
        if os.path.abspath(str(record.get("root_dir", ""))) == wanted
    ]


def _record_base(record) -> str:
    scheme = "https" if record.get("secure") else "http"
    return f"{scheme}://127.0.0.1:{record.get('port')}{record.get('base_url') or '/'}"


def _record_token(record) -> str:
    token = record.get("token") if isinstance(record, dict) else None
    return token if isinstance(token, str) else ""


def _player_server() -> tuple:
    """The (base URL, token) of the player route; an ambiguous lab is refused."""
    base = os.environ.get("JUPYTER_SERVER_URL", "").strip()
    token = _env_token()
    if base and token:
        return base, token
    records = _server_records()
    matched = _matching_records(records)
    if base:
        # The record is needed only for its token; zero matches send no token and let the
        # route answer 403, several are refused rather than guessed.
        if len(matched) > 1:
            raise _PlayerRefused(
                "several running Jupyter servers match; cannot tell which is the lab. "
                f"Running: {_running_servers(records)}"
            )
        return base, token or _record_token(matched[0] if matched else None)
    if len(matched) != 1:
        reason = (
            "no running Jupyter server matched"
            if not matched
            else "several running Jupyter servers matched"
        )
        raise _PlayerRefused(
            f"{reason}; cannot tell which is the lab. Running: {_running_servers(records)}"
        )
    record = matched[0]
    return _record_base(record), token or _record_token(record)


def _player_request(base: str, token: str, body: dict) -> urllib.request.Request:
    """The POST that carries one action; the token appears only in its Authorization header."""
    request = urllib.request.Request(
        base.rstrip("/") + PLAYER_ROUTE,
        data=json.dumps(body).encode("utf-8"),
        method="POST",
    )
    request.add_header("Content-Type", "application/json")
    if token:
        request.add_header("Authorization", f"token {token}")
    return request


def _open(request, timeout=10) -> str:
    """Send the request with proxies bypassed, so a loopback token never reaches a proxy."""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(request, timeout=timeout) as response:
        return response.read().decode("utf-8")


def _answers(request):
    """Each JSON line of a streamed answer as it arrives; None for a line that is not JSON.
    No read timeout: a queued file can wait for minutes."""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(request, timeout=None) as response:
        for line in response:
            try:
                yield json.loads(line)
            except ValueError:
                yield None


def _http_error_message(exc) -> str:
    try:
        payload = json.loads(exc.read().decode("utf-8", "replace"))
    except (OSError, ValueError):
        payload = None
    if isinstance(payload, dict):
        for key in ("message", "reason"):
            value = payload.get(key)
            if isinstance(value, str) and value:
                return value
    return f"HTTP {exc.code} {exc.reason}"


def _summary(state: dict) -> str:
    return (
        f"playing {len(state.get('playing') or [])} "
        f"queue {len(state.get('queue') or [])} "
        f"paused {'yes' if state.get('paused') else 'no'} "
        f"stopped {'yes' if state.get('stopped') else 'no'} "
        f"sink {(state.get('sink') or {}).get('state', 'missing')}"
    )


def _player_action(body: dict, json_output: bool) -> int:
    try:
        base, token = _player_server()
    except _PlayerRefused as refusal:
        print(str(refusal), file=sys.stderr)
        return 1
    request = _player_request(base, token, body)
    # A debug play answers when its file ends; the text form streams a line per second.
    follow = body["action"] == "play" and body.get("debug")
    try:
        if follow and not json_output:
            request.add_header("Accept", "application/x-ndjson")
            return _print_debug_play(_answers(request))
        raw = _open(request, None) if follow else _open(request)
    except urllib.error.HTTPError as exc:
        print(_http_error_message(exc), file=sys.stderr)
        return 1
    except OSError as exc:
        print(
            f"cannot reach the Jupyter server at {base}: {getattr(exc, 'reason', exc)}",
            file=sys.stderr,
        )
        return 1
    except http.client.HTTPException:
        print("the Jupyter server closed the connection before the file ended", file=sys.stderr)
        return 1
    try:
        state = json.loads(raw)
    except ValueError:
        state = None
    if not isinstance(state, dict):
        print("the player route returned no JSON object", file=sys.stderr)
        return 1
    if json_output:
        sys.stdout.write(raw if raw.endswith("\n") else raw + "\n")
    else:
        print(_summary(state))
        if state.get("dump_audio"):
            print(f"dump-audio: armed, each play is saved as WAVs in {state['dump_audio']}")
        if body.get("debug"):
            debug = state.get("debug")
            if isinstance(debug, dict):
                print("\n".join(_debug_lines(debug)))
            else:
                print(
                    "debug: the server sent no debug report; "
                    "reload the Jupyter server to load this version"
                )
    return 0


def _print_debug_play(answers) -> int:
    """Print a streamed debug play: the state line, one line per second while the file
    plays, then the report since the last play or resume (ACC-PLAYER-135)."""
    try:
        for index, answer in enumerate(answers):
            if not isinstance(answer, dict):
                print("the player route returned no JSON object", file=sys.stderr)
                return 1
            if index == 0:
                print(_summary(answer), flush=True)
            # An older server answers at once, with the report in its first object.
            if isinstance(answer.get("debug"), dict):
                print("\n".join(_debug_lines(answer["debug"])), flush=True)
                return 0
            if index:
                print(_second_line(index, answer), flush=True)
        print(
            "debug: the server sent no debug report; "
            "reload the Jupyter server to load this version"
        )
        return 0
    except BrokenPipeError:
        # The reader of stdout left; point stdout at devnull so the exit flush cannot fail.
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
        return 1


def _dash(value):
    return "-" if value is None else value


def _second_line(n: int, sample: dict) -> str:
    """One per-second line of a debug play."""
    line = (
        f"second {n}: reader {sample['bytes']} B, {_dash(sample['rate'])} B/s of 192000, "
        f"longest gap {sample['longest_gap_ms']} ms"
    )
    for index, listener in enumerate(sample["listeners"]):
        line += (
            f"; tab {index}: server dropped {listener['dropped_bytes']} B, "
            f"backlog peak {listener['backlog_peak']} B"
        )
        tab = listener["tab"]
        if tab is None:
            line += ", no counters from the tab"
        else:
            line += (
                f", underruns {tab['underruns']}, overflow skips {tab['skips']}, "
                f"refills {tab['refills']}"
            )
    if not sample["listeners"]:
        line += "; tabs: none listening"
    return line


def _debug_lines(debug: dict) -> list:
    """The debug report of the player route as text lines (ACC-PLAYER-135)."""
    lines = [f"file {f['id']} {f['path']}: {f['format']}" for f in debug["files"]]
    lines.append(f"feed: {debug['feed']}")
    lines += [f"event {e['ago_s']:.2f} s ago: {e['event']}" for e in debug["events"]]
    reader = debug["reader"]
    others = ", ".join(f"{o['pid']} ({o['cmd']})" for o in reader["other_readers"]) or "none"
    # An older server sends no window and no capture lock: their fields print as dashes.
    if reader.get("no_reads_s") is None:
        window = f"window {_dash(reader.get('window_s'))} s, {_dash(reader.get('bytes'))} B read"
    else:
        window = f"no reads for {reader['no_reads_s']} s since the last play or resume"
    lines.append(
        f"reader: lock {reader['lock']} (pid {_dash(reader['holder'])}); "
        f"other readers: {others}; {window}; rate {_dash(reader['rate'])} B/s of 192000; "
        f"longest gap {_dash(reader['longest_gap_ms'])} ms"
    )
    capture = debug.get("capture") or {}
    lines.append(
        f"capture: lock {_dash(capture.get('lock'))} (pid {_dash(capture.get('holder'))})"
    )
    for index, listener in enumerate(debug["listeners"]):
        line = (
            f"tab {index}: server dropped {listener['dropped_bytes']} B, "
            f"backlog peak {listener['backlog_peak']} B"
        )
        tab = listener["tab"]
        if tab is None:
            line += "; no tab counters since a play or resume"
        else:
            line += (
                f"; underruns {tab['underruns']}, overflow skips {tab['skips']}, "
                f"refills {tab['refills']}, interruptions {tab['interruptions']}, "
                f"sample rate {tab['sampleRate']}"
            )
        lines.append(line)
    if not debug["listeners"]:
        lines.append("tabs: none listening")
    lines.append(f"verdict: {debug['verdict']}")
    # The WAVs of dumped plays (ACC-PLAYER-141).
    for dump in debug.get("dumps") or []:
        name = f"dump play {dump['id']}"
        lines.append(f"{name}: {dump['path']}")
        if dump["server"]:
            lines.append(f"{name} server: {dump['server']}")
            tabs = [f"{name} tab {index}: {tab}" for index, tab in enumerate(dump["tabs"])]
            lines += tabs or [f"{name} tabs: none listening"]
        if dump["error"]:
            lines.append(f"{name} error: {dump['error']}")
    return lines


def cmd_player_play(args) -> int:
    if args.dump_audio and not args.debug:
        print(
            "player play --dump-audio needs --debug: the report that prints the WAV paths "
            "comes with --debug",
            file=sys.stderr,
        )
        return 2
    body = {"action": "play", "path": args.path, "mode": "now" if args.now else "queue"}
    if args.force:
        body["force"] = True
    if not args.debug:
        return _player_action(body, args.json)
    body["debug"] = True
    if args.dump_audio:
        body["dump_audio"] = True
    try:
        return _player_action(body, args.json)
    except KeyboardInterrupt:
        return 130  # only the command ends; the file plays on


def cmd_player_action(args) -> int:
    body = {"action": args.player_action}
    if getattr(args, "debug", False):  # only status takes --debug
        body["debug"] = True
    if getattr(args, "dump_audio", None):  # only status takes --dump-audio on|off
        body["dump_audio"] = args.dump_audio == "on"
    return _player_action(body, args.json)


# ------------------------------------------------------------------------------ main


def main(argv=None) -> int:
    if argv is None:
        argv = sys.argv[1:]
    # The guardian is started by `start`; dispatch it before argparse so it never appears
    # in --help (Python 3.14 prints a SUPPRESS subparser help literally).
    if argv and argv[0] == "guardian":
        guardian = argparse.ArgumentParser(prog="jupyterlab_audio guardian")
        guardian.add_argument(
            "--sink-path", default=DEFAULT_SINK_PATH, help="FIFO path (default: %(default)s)"
        )
        return cmd_guardian(guardian.parse_args(argv[1:]))

    raw = argparse.RawDescriptionHelpFormatter
    parser = argparse.ArgumentParser(
        prog="jupyterlab_audio",
        description="Provision and verify the audio-capture container plumbing\n"
        "(PulseAudio + SoX bridge for the FIFO the extension writes).",
        epilog="exit codes:\n"
        "  0  success\n"
        "  1  validate found a missing component, status found a missing row, start did not\n"
        "     bring up the daemon, the speaker sink or the source guardian, stop failed, or a\n"
        "     command that install runs failed, or install found a required package missing\n"
        "     and no apt-get on PATH, or a player request was refused or the server was\n"
        "     unreachable\n"
        "  2  unknown command or flag (usage)\n"
        "\n"
        "stop stops the source guardian and kills the PulseAudio daemon; player stop ends\n"
        "playback and leaves the daemon; status only reads and changes nothing.\n"
        "\n"
        "environment:\n"
        "  NO_COLOR, TERM  no status colour when NO_COLOR is set, TERM is dumb or the output\n"
        "                  is not a terminal\n"
        "  AUDIODRIVER     validate checks that it is pulseaudio",
        formatter_class=raw,
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_install = sub.add_parser(
        "install",
        help="install and configure the audio plumbing",
        description="Install pulseaudio, pulseaudio-utils, sox and libsox-fmt-pulse with apt-get\n"
        "(through sudo when not root, which asks for a password), create the directory of\n"
        "--sink-path, add default-server to /etc/pulse/client.conf, pin default-server and\n"
        "default-source = voicein in ~/.config/pulse/client.conf and add\n"
        "c.AudioCapture.sink_path to ~/.jupyter/jupyter_server_config.py where missing.\n"
        "Removes the rec gate an older version installed. Does not start the daemon. Prints\n"
        "each command it runs, then the next steps when no step failed.",
        epilog="examples:\n"
        "  jupyterlab_audio install --dry-run\n"
        "  jupyterlab_audio install",
        formatter_class=raw,
    )
    p_install.add_argument(
        "--sink-path", default=DEFAULT_SINK_PATH, help="FIFO path (default: %(default)s)"
    )
    p_install.add_argument(
        "--dry-run", action="store_true", help="print the commands without running them"
    )
    p_install.set_defaults(func=cmd_install)

    p_validate = sub.add_parser(
        "validate",
        help="verify components and print how to configure them",
        description="Check every component of the audio bridge and change nothing: the programs, the\n"
        "directory and FIFO of --sink-path, the source guardian, the microphone source\n"
        "voicein, the speaker FIFO and sink voiceout, the default source and sink, and the\n"
        "client configs. The voicein rows depend on whether a tab currently captures: the\n"
        "source must exist while capture runs and be absent otherwise. Prints [ OK ] or\n"
        "[MISS] per check, how to fix each missing one and the\n"
        "c.AudioCapture.sink_path line. Exits 1 when a component is missing.",
        epilog="examples:\n"
        "  jupyterlab_audio validate\n"
        "  jupyterlab_audio validate --json",
        formatter_class=raw,
    )
    p_validate.add_argument(
        "--sink-path", default=DEFAULT_SINK_PATH, help="FIFO path (default: %(default)s)"
    )
    p_validate.add_argument(
        "--json", action="store_true", help="emit the component check as JSON (no colour)"
    )
    p_validate.set_defaults(func=cmd_validate)

    p_status = sub.add_parser(
        "status",
        help="print a read-only report of the distribution and the audio bridge",
        description="Print one read-only report and change nothing: the installed distribution and\n"
        "its version, the required software with an example apt and conda command for each\n"
        "missing package, the runtime dir, the sink and speaker FIFOs, the PulseAudio daemon,\n"
        "the source guardian, the voicein source and voiceout sink with the default source\n"
        "and sink, the client configs and AUDIODRIVER=pulseaudio. The voicein rows depend on\n"
        "whether a tab currently captures: the source must exist while capture runs and be\n"
        "absent otherwise. Prints [ OK ] or [MISS] per row and how to fix each missing one.\n"
        "Exits 1 when a row is missing; --json prints the same report as JSON.",
        epilog="examples:\n"
        "  jupyterlab_audio status\n"
        "  jupyterlab_audio status --json",
        formatter_class=raw,
    )
    p_status.add_argument(
        "--sink-path", default=DEFAULT_SINK_PATH, help="FIFO path (default: %(default)s)"
    )
    p_status.add_argument(
        "--json", action="store_true", help="emit the report as JSON (no colour)"
    )
    p_status.set_defaults(func=cmd_status)

    p_start = sub.add_parser(
        "start",
        help="start the daemon, the speaker sink and the source guardian",
        description="Start the userspace PulseAudio daemon unless it runs, load the speaker sink\n"
        "voiceout, which writes speaker.fifo in the same directory and plays in every open\n"
        "JupyterLab tab, make it the default sink and start the source guardian. While a tab\n"
        "captures, the guardian loads the microphone source voicein, which reads the FIFO at\n"
        "--sink-path, and makes it the default source; it removes the source when capture\n"
        "stops. Run it again after every container restart. Without -d it waits until Ctrl-C,\n"
        "which stops the guardian and the daemon. Prints each command it runs; exits 1 when\n"
        "the daemon, the sink or the guardian is not up.",
        epilog="examples:\n"
        "  jupyterlab_audio start -d\n"
        "  jupyterlab_audio start -d --sink-path /run/voice/pulseaudio.fifo",
        formatter_class=raw,
    )
    p_start.add_argument(
        "--sink-path", default=DEFAULT_SINK_PATH, help="FIFO path (default: %(default)s)"
    )
    p_start.add_argument(
        "-d",
        "--detached",
        action="store_true",
        help="leave the daemon running in the background and return immediately",
    )
    p_start.set_defaults(func=cmd_start)

    p_stop = sub.add_parser(
        "stop",
        help="stop the source guardian and kill the PulseAudio daemon",
        description="Stop the source guardian, then kill the PulseAudio daemon. The microphone\n"
        "source voicein and the speaker sink voiceout go with it: programs in the container\n"
        "record and play nothing. This cannot be undone without start. Prints whether the\n"
        "daemon was running.",
        epilog="examples:\n  jupyterlab_audio stop",
        formatter_class=raw,
    )
    p_stop.add_argument(
        "--sink-path", default=DEFAULT_SINK_PATH, help="FIFO path (default: %(default)s)"
    )
    p_stop.set_defaults(func=cmd_stop)

    p_player = sub.add_parser(
        "player",
        help="control the virtual player: play, pause, resume, stop, clear and status",
        description="Control the virtual player through the running Jupyter server, which owns\n"
        "the files and the playback processes. Actions: play, pause, resume, stop, clear\n"
        "and status. Each action prints one line by default:\n"
        "  playing N queue M paused yes|no stopped yes|no sink ready|off|missing\n"
        "While the dump capture is armed, each action also prints a second line naming the\n"
        "dump directory, except play --debug and any action with --json.\n"
        "--json prints the server's state object verbatim. --debug on play prints one line\n"
        "per second while the file plays (reader bytes and rate, the longest read gap,\n"
        "server drops, the backlog peak and tab counters), then, when it ends, the report\n"
        "since the last play or resume; on status it prints that report, judging the reader\n"
        "rate only over at least 1 s. --dump-audio on play saves that play as WAVs and\n"
        "prints their paths after the report; status --dump-audio on saves every play until\n"
        "status --dump-audio off. The command finds the server from JUPYTER_SERVER_URL,\n"
        "else from the one running server whose root_dir is JUPYTER_SERVER_ROOT, and\n"
        "authenticates with JUPYTERHUB_API_TOKEN, JPY_API_TOKEN, JUPYTER_TOKEN or that\n"
        "server's record. A play is refused while no JupyterLab tab is open or no open tab\n"
        "has its sound on; --force plays anyway. player stop ends playback and leaves the\n"
        "PulseAudio daemon; the top-level stop stops the source guardian and kills the\n"
        "daemon.",
        epilog="examples:\n"
        "  jupyterlab_audio player status\n"
        "  jupyterlab_audio player play a.wav\n"
        "  jupyterlab_audio player play a.wav --now\n"
        "  jupyterlab_audio player pause\n"
        "  jupyterlab_audio player resume\n"
        "  jupyterlab_audio player stop\n"
        "  jupyterlab_audio player clear\n"
        "  jupyterlab_audio player status --json\n"
        "  jupyterlab_audio player status --debug",
        formatter_class=raw,
    )
    player_sub = p_player.add_subparsers(dest="player_action", required=True)
    debug_help = (
        "on play, print one line per second while the file plays (reader bytes and rate, the "
        "longest read gap, server drops, the backlog peak and tab counters), then, when it "
        "ends, the report since the last play or resume; on status, print that report, "
        "judging the reader rate only over at least 1 s"
    )

    p_play = player_sub.add_parser(
        "play",
        help="play a file, by default behind the current file",
        description="Queue PATH on the player. A queue play starts the earliest queued file\n"
        "when nothing plays; after a player stop the earliest queued file starts and PATH\n"
        "joins behind it, so PATH need not be the file that plays. The 0.2 s start grace\n"
        "delays the answer only when a file actually starts; without --debug a play that\n"
        "only joins the queue returns at once, and with --debug the command waits until\n"
        "PATH ends. PATH is sent as typed and resolved by the server against the Jupyter\n"
        "contents root; a missing file, a non-file or a path outside the root is refused\n"
        "with the server's message. A play is refused while no JupyterLab tab is open or no\n"
        "open tab has its sound on; --force plays anyway.",
        epilog="examples:\n"
        "  jupyterlab_audio player play a.wav\n"
        "  jupyterlab_audio player play a.wav --now\n"
        "  jupyterlab_audio player play a.wav --json\n"
        "  jupyterlab_audio player play a.wav --debug --dump-audio",
        formatter_class=raw,
    )
    p_play.add_argument("path", help="audio file to play, sent as typed")
    p_play.add_argument(
        "--now", action="store_true", help="start PATH at once beside every playing file"
    )
    p_play.add_argument(
        "--json", action="store_true", help="print the server's state object verbatim"
    )
    p_play.add_argument("--debug", action="store_true", help=debug_help)
    p_play.add_argument(
        "--dump-audio",
        action="store_true",
        help="with --debug, save this play as WAVs, the PCM the server read from speaker.fifo "
        "and the audio each listening tab played, and print their paths after the report",
    )
    p_play.add_argument(
        "--force",
        action="store_true",
        help="play even when no JupyterLab tab can hear it, no tab open or no open tab with its "
        "sound on, for example with --debug --dump-audio; without it such a play is refused",
    )
    p_play.set_defaults(func=cmd_player_play)

    action_help = {
        "pause": (
            "pause every playing file",
            "Send SIGSTOP to every playing file and freeze its reported position; queued\n"
            "files stay queued.",
        ),
        "resume": (
            "resume every paused file and start the queue head when idle",
            "Send SIGCONT to every paused file, clear the stop gate and start the queue head\n"
            "when nothing is active.",
        ),
        "stop": (
            "end every playing or paused file and keep the queue",
            "End every playing or paused file and set the stop gate, keeping the queue. This\n"
            "leaves the PulseAudio daemon alone; the top-level stop kills the daemon.",
        ),
        "clear": (
            "remove the queued files",
            "Remove the queued files only; playing and paused files keep playing.",
        ),
        "status": (
            "print the player and speaker sink state",
            "Print the player state as one line by default: playing and queue counts,\n"
            "paused and stopped flags and the speaker sink state. --json prints the\n"
            "server's state object verbatim. --dump-audio on saves every play as WAVs until\n"
            "--dump-audio off, and status then prints a second line naming their directory.\n"
            "While armed, --debug also prints the WAV paths of the 8 latest dumps; after\n"
            "--dump-audio off, it prints no WAV paths.",
        ),
    }
    for name, (help_line, description) in action_help.items():
        action_parser = player_sub.add_parser(
            name,
            help=help_line,
            description=description,
            epilog=f"examples:\n  jupyterlab_audio player {name}",
            formatter_class=raw,
        )
        action_parser.add_argument(
            "--json", action="store_true", help="print the server's state object verbatim"
        )
        if name == "status":
            action_parser.add_argument("--debug", action="store_true", help=debug_help)
            action_parser.add_argument(
                "--dump-audio",
                choices=("on", "off"),
                help="on saves every play as WAVs, Player.play calls from Python included, "
                "until off; status then prints a second line naming the directory",
            )
        action_parser.set_defaults(func=cmd_player_action, player_action=name)

    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
