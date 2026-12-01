# Enabling Claude Code `/voice` inside a JupyterLab container

Routes a browser microphone into a sealed JupyterLab container so Claude Code `/voice` can record. The extension delivers PCM to a FIFO; this guide is the PulseAudio + SoX plumbing that turns that FIFO into the default audio source.

## Problem

- Claude `/voice` records via SoX (`rec`); the container has no `/dev/snd`, no PulseAudio, no WSLg → `rec` fails with "could not find a working audio recorder in WSL"
- kernel is `microsoft-standard-WSL2` (`/proc/version`), so Claude takes its WSL branch and expects PulseAudio
- the only real microphone is in the browser (secure context + `getUserMedia`); the bridge carries that audio in and presents it to SoX as the default PulseAudio source

## Architecture

```
 Browser tab (JupyterLab)                         Container
 ┌────────────────────────────┐   ws (token auth)  ┌─────────────────────────────────────┐
 │ jupyterlab_audio   │───────────────────▶│ server extension (routes.py)         │
 │  getUserMedia              │  s16le 16k mono     │  FifoSink writer thread →           │
 │  AudioWorklet → PCM16      │  20 ms / 640 B      │    /run/voice/pulseaudio.fifo       │
 │  status-bar mic toggle     │                     │            ▲ (attaches as writer)    │
 └────────────────────────────┘                     │            │                         │
                                                    │ PulseAudio (userspace daemon)        │
                                                    │  module-pipe-source "voicein"        │
                                                    │  creates the FIFO, = default source  │
                                                    │            │                         │
                                                    │            ▼                         │
                                                    │ Claude /voice → rec (SoX)            │
                                                    │  AUDIODRIVER=pulseaudio → default src │
                                                    └─────────────────────────────────────┘
```

- **Extension half** - browser capture + server-extension websocket writing raw PCM to a FIFO; already built, not changed here
- **Container plumbing** (this guide) - PulseAudio reads the FIFO, exposes it as the default source, SoX records it

## Wire contract (fixed by the extension)

| Property      | Value                                                                                                              |
| ------------- | ------------------------------------------------------------------------------------------------------------------ |
| Sink          | FIFO at `/run/voice/pulseaudio.fifo` (default; override with `c.AudioCapture.sink_path` and the CLI `--sink-path`) |
| Sample format | signed 16-bit little-endian PCM                                                                                    |
| Sample rate   | 16000 Hz                                                                                                           |
| Channels      | 1 (mono)                                                                                                           |
| Frame         | 20 ms = 640 bytes, binary websocket messages                                                                       |
| WS endpoint   | `…/jupyterlab-audio-extension/stream` (inherits Jupyter token auth)                                                |

- the **reader** owns the FIFO: `module-pipe-source` calls `mkfifo()` itself and refuses to attach to a pre-existing FIFO, so the plumbing creates it and the extension must never create one
- extension is the FIFO **writer**; it opens `O_WRONLY|O_NONBLOCK` and polls (ENOENT until the reader creates the FIFO, ENXIO until the reader attaches), so the source loading unblocks it
- sink lives in a **lab-owned subfolder** `/run/voice/`, not flat `/run` - the daemon runs as the Jupyter-server user and cannot create files in root-owned `/run`; a subfolder it owns lets `module-pipe-source` create and recreate the FIFO without sudo
- `/run` is runtime state, never age-reaped mid-session; it can be tmpfs, recreated empty at boot (see Durability)
- the path is a private rendezvous (`c.AudioCapture.sink_path` must equal `module-pipe-source file=`), not an OS-standard location

## CLI (the fast path)

The extension ships an operator CLI that performs and verifies all the plumbing below. The extension itself never touches PulseAudio or SoX (acceptance group F); the CLI is a separate tool you run by hand.

```bash
# one-time: install stack + provision /run/voice + write client.conf + the Jupyter config line (does NOT start the daemon)
jupyterlab_audio install

# start the daemon + source + speaker sink (detached); run this after install and after every restart
jupyterlab_audio start -d

# check every component and print how to fix whatever is missing
jupyterlab_audio validate

# read-only report: distribution, software with apt and conda examples, bridge rows
jupyterlab_audio status

# kill the daemon
jupyterlab_audio stop
```

- `install` - one-time provisioning (detailed below); installs via apt only, creates the lab-owned `/run/voice` dir, and writes both config files; **does not start the daemon**
- `start` - starts the daemon + loads + defaults the `voicein` source (step 4 below), which creates the FIFO, and the `voiceout` sink (see Speaker); `-d`/`--detached` returns immediately; run it after `install` and after every container restart
- `validate` - checks every component, prints fixes plus the `c.AudioCapture.sink_path` line and the `AUDIODRIVER=pulseaudio` export; the `voicein` source reads green only when its FIFO exists and is a real FIFO; exits `0` when all present, `1` when anything is missing; add `--json` for a machine-readable report (no colour)
- `status` - one read-only report that changes nothing: the installed distribution and its version, the required software (pulseaudio, pulseaudio-utils, sox, the SoX PulseAudio driver) with an example apt and conda command for each missing package, the runtime dir, both FIFOs, the daemon, the `voicein` source and `voiceout` sink with their defaults, `default-server` in `client.conf` and `AUDIODRIVER`; conda-forge SoX lacks the PulseAudio driver, so the apt build is required; exits `0` when every row is present, `1` otherwise; add `--json` for the same report as JSON (no colour)
- `stop` - kills the userspace daemon (`pulseaudio --kill`)
- `--sink-path PATH` - overrides the FIFO path on `install`/`validate`/`status`/`start` (default `/run/voice/pulseaudio.fifo`)

Output is coloured only for status - green OK, red missing, yellow warning - and only when stdout is an interactive terminal (`NO_COLOR` and `--json` disable it).

### What `install` does

`install` runs five idempotent steps and re-runs safely. It provisions and configures, but **does not start the daemon** - that is left to `start`:

- **installs packages** - `apt-get update` then `apt-get install -y pulseaudio pulseaudio-utils sox libsox-fmt-pulse`; uses `sudo` when not already root (the password prompt passes straight through). conda is not used: the conda-forge `sox` ships without the pulseaudio I/O driver, so the recorder must be the Debian `sox` + `libsox-fmt-pulse` build. If apt is absent or fails, it prints exactly which packages to install another way
- **provisions the runtime dir** - `sudo install -d` creates the sink's parent dir (`/run/voice` by default) owned by the Jupyter-server user, so `module-pipe-source` can create and recreate the FIFO there without sudo. `/run` can be tmpfs, so this dir can be gone after a restart and must be recreated each boot (see Durability)
- **writes `client.conf`** - appends `default-server = unix:/tmp/pulse-lab/native` to `/etc/pulse/client.conf` if absent, so env-less clients (Claude's `rec`) find the daemon
- **writes the Jupyter config line** - checks `~/.jupyter/jupyter_server_config.py` and, if no `c.AudioCapture.sink_path` is set, appends `c.AudioCapture.sink_path = "<sink>"` (restart the server to apply)
- **installs the rec gate** - writes `/usr/local/bin/rec`, a `/bin/sh` shim that is first on `PATH` when `/usr/local/bin` precedes `/usr/bin`, refuses a PulseAudio recording while the capture heartbeat is missing or older than 500 ms and execs the real `rec` otherwise; a file already there that is not this gate is left untouched and the step fails

When no step failed, it ends by telling you to run `start -d`; otherwise it prints `install failed` and exits 1. The only thing it leaves to the operator is `AUDIODRIVER=pulseaudio` in the shell that launches `claude` - that must live in the claude process itself. A shell that has already run `rec` may keep the old resolved path, so open a new shell before recording. Run `validate` afterwards to confirm.

## Prerequisites

- server extension enabled: `jupyter server extension list | grep jupyterlab_audio_extension`
- a Debian/Ubuntu base with `apt`, and a user with `sudo` (package install, `/etc/pulse/client.conf`)
- browser reaches JupyterLab over a secure context (https or `localhost`)

## Manual setup (what the CLI does)

### 1. Point the extension at the sink - CLI: `install` writes this

- set `c.AudioCapture.sink_path = "/run/voice/pulseaudio.fifo"` in `~/.jupyter/jupyter_server_config.py`, then restart the server (`install` writes this line for you if it is absent)
- the extension default is already `/run/voice/pulseaudio.fifo`, so this only matters when you choose a different sink
- confirm in the log: `Registered jupyterlab_audio_extension server extension (sink=/run/voice/pulseaudio.fifo)`
- `FifoSink` never creates the FIFO - it attaches as writer and waits for `module-pipe-source` to create it; it only needs `/run/voice` to exist so the reader can create the FIFO there

### 2. Provision the runtime dir - CLI: `install`

```bash
sudo install -d -m 0755 -o "$(id -un)" -g "$(id -gn)" /run/voice
```

- the daemon runs as the Jupyter-server user and cannot create files in root-owned `/run`; a subfolder it owns is the only place `module-pipe-source` can create the FIFO without sudo
- recreate this each boot - `/run` can be tmpfs

### 3. Install the audio stack - CLI: `install`

```bash
sudo apt-get update
sudo apt-get install -y pulseaudio pulseaudio-utils sox libsox-fmt-pulse
```

- SoX needs the `pulseaudio` driver (`sox -h | grep -iA1 'AUDIO DEVICE DRIVERS'`); on Debian it comes from `libsox-fmt-pulse`
- conda is deliberately not used - the conda-forge `sox` build omits the pulseaudio driver, so installing it would only shadow a pulse-capable system sox on PATH

### 4. Start the userspace daemon + source - CLI: `start`

```bash
export PULSE_RUNTIME_PATH=/tmp/pulse-lab
mkdir -p "$PULSE_RUNTIME_PATH" && chmod 700 "$PULSE_RUNTIME_PATH"

pulseaudio --daemonize=yes --exit-idle-time=-1 -n --load="module-native-protocol-unix"

pactl load-module module-pipe-source \
  source_name=voicein file=/run/voice/pulseaudio.fifo format=s16le rate=16000 channels=1
pactl load-module module-null-sink sink_name=voicedrain
pactl load-module module-loopback source=voicein sink=voicedrain
pactl set-default-source voicein
```

- `-n` skips the default config so the daemon does not scan for non-existent sound cards
- `module-pipe-source` creates `/run/voice/pulseaudio.fifo` itself - it must not pre-exist (the module refuses an existing FIFO with "Module initialization failed"), and `/run/voice` must already exist and be writable by this user (step 2)
- the loopback into the `voicedrain` null sink keeps `voicein` reading the FIFO while nothing records, so no old audio waits for the next `/voice` recording
- verify: `pactl list short sources` shows `voicein … s16le 1ch 16000Hz`; `pactl info | grep 'Default Source'` shows `voicein`
- load the pipe-source with `pactl` after the daemon is up - an inline `--load=module-pipe-source …` with spaces is silently dropped by argument parsing

### 5. Make the daemon discoverable env-less - CLI: `install`

- `/voice` runs in a separate `claude` process with no `PULSE_*` env, so set a system-wide default server: `echo "default-server = unix:/tmp/pulse-lab/native" | sudo tee -a /etc/pulse/client.conf`
- verify env-less: `env -u PULSE_RUNTIME_PATH -u PULSE_SERVER -u XDG_RUNTIME_DIR pactl info` → `Server String: unix:/tmp/pulse-lab/native`, `Default Source: voicein`

### 6. Export `AUDIODRIVER` for the claude process - operator step, no CLI

- `rec` has no compiled-in default device; without a driver hint it exits 1 and Claude's `rec --version` probe reads "no working recorder"
- bash: `export AUDIODRIVER=pulseaudio` · fish: `set -gx AUDIODRIVER pulseaudio`, then launch `claude`
- must be set in the claude process itself; `AUDIODEV` is not needed (the pulse driver resolves to the default source `voicein`)

## Verification gate

Run `jupyterlab_audio validate`, or by hand:

```bash
# 1. Claude's exact probe must exit 0
AUDIODRIVER=pulseaudio rec --version >/dev/null 2>&1; echo "exit=$?"

# 2. real capture (toggle the browser mic on and speak)
AUDIODRIVER=pulseaudio timeout 4 rec -c1 -r16000 -b16 /tmp/t.wav trim 0 2
sox /tmp/t.wav -n stat 2>&1 | grep -iE 'Maximum amplitude|RMS'
```

- (1) must be 0; (2) silence ≈ Max 0.0004, real speech ≈ Max 0.2 (a ~500x jump)
- both pass → `/voice` works; run `/voice tap` in a claude session launched with `AUDIODRIVER=pulseaudio`

### Recording with the microphone off

`install` writes `/usr/local/bin/rec`, a `/bin/sh` shim that is first on `PATH` when `/usr/local/bin` precedes `/usr/bin`, and the extension publishes a capture heartbeat in `<sink dir>/.capturing`: an epoch-millisecond stamp written atomically when a producer connects, refreshed at most every 100 ms while binary frames arrive, and removed when the active producer closes. With `AUDIODRIVER=pulseaudio`, a `rec` whose heartbeat is missing or older than 500 ms prints

```
rec: microphone capture is not running - enable the microphone in the JupyterLab status bar before recording
```

and exits 1 without opening the output; otherwise it execs the real `rec`, and `rec --version` and `rec --help` always pass through. Re-enabling the microphone in the status bar is the only action needed; after upgrading the extension, restart the JupyterLab server so the server extension loads the heartbeat code, then run `jupyterlab_audio install` once to place the gate.

## Operation

- click the status-bar mic (or palette **Toggle Audio Capture**) → the state shows through the icon and its tooltip (Connecting, then Connected), with the icon in the active-lamp green and no glow while streaming; the browser shows its active-mic indicator
- `/voice` (hold or tap) records from `voicein`; one browser tab streams at a time (last-writer-wins)
- speak at normal-to-firm volume - RMS < 0.01 transcribes poorly
- setting **Auto-connect on startup** (`autoConnect`, Settings → Audio Capture) starts capture as JupyterLab loads; off by default

## Speaker

Every open JupyterLab browser tab is also the container's speaker. Playback is always on, with no on/off control and no setting. Sound plays as soon as it arrives in a browser that allows sound without a gesture (Chrome with the autoplay policy no-user-gesture-required), and in any browser after any click or key press anywhere in the tab, panels and frames included. In a browser that blocks autoplay, a tab nobody has clicked or typed in since it loaded may stay silent; sound sent more than 0.5 s before the first click or key press is dropped.

- `start` also loads `module-pipe-sink` `voiceout` with `file=<directory of the sink path>/speaker.fifo format=s16le rate=48000 channels=2 use_system_clock_for_timing=yes`, sets it as the default sink, moves the `voicein` loopback back to `voicedrain`, and loads `module-suspend-on-idle`, so `voiceout` writes nothing from about 5 s after the last sound
- the server extension reads `speaker.fifo` (default `/run/voice/speaker.fifo`) and sends the audio to every open JupyterLab tab over `…/jupyterlab-audio-extension/speaker`; opening another tab stops none of them
- test: click once in the tab, then queue two files from a path inside the Jupyter root: `jupyterlab_audio player play a.wav` then `jupyterlab_audio player play b.wav`; b waits and starts when a ends, while `jupyterlab_audio player play c.wav --now` mixes c with the file already playing; each is heard in the tab
- verify: `validate` reports the speaker FIFO, `voiceout` loaded and `voiceout` as the default sink; `pactl info | grep 'Default Sink'` shows `voiceout`
- play, pause, resume, stop and clear through one command: `audio:player` takes `{action, mode?, path?}`; `play` with a `path` relative to the Jupyter root queues an mp3 or wav file and starts it when nothing plays, `mode: "now"` starts it at once, mixed with every file already playing, `pause` and `resume` stop and continue every playing file at its position, `stop` ends every playing file and keeps the queue (the queue does not advance until the next play or resume), `clear` removes the queue, and `status` reports the state; a missing or undecodable file, a path outside the root or an unknown action is refused with the reason and changes nothing; the palette entry **Stop All Audio** in category **Audio** runs `{"action": "stop"}`; from a terminal: `jupyterlab_audio player play <file>` queues the file, `jupyterlab_audio player play <file> --now` plays it mixed with every playing file, `jupyterlab_audio player status` reports the state, and `jupyterlab_audio player pause`, `resume`, `stop` and `clear` control it; every player command works without a tab, but sound is heard only while a JupyterLab tab is open; `jupyterlab_audio player stop` ends playback and leaves the PulseAudio daemon, while the top-level `jupyterlab_audio stop` kills the daemon
- microphone on and off: the commands `audio:enable` (label **Enable Audio Capture**) and `audio:disable` (label **Disable Audio Capture**) start capture in the tab that runs `audio:enable` and stop capture in every open tab, for terminal programs such as Claude Code `/voice`; `audio:enable` returns once capture streams, fails with the error message (for example `Microphone permission denied.`) when capture turns to Error, and does nothing when capture already streams; `audio:disable` does nothing when capture is already off; from a terminal: `jupyterlab-commands execute audio:enable`, which runs only after the command is added to the `allowedCommands` setting

## Durability

Runtime state is live-only: the daemon, the FIFO, the `/run/voice` dir, the packages. The `client.conf` and Jupyter config lines persist (they live on disk), the daemon is a process and `/run` can be tmpfs, so treat all of these as lost at boot; where `/run` persists, `start` removes the FIFO the killed daemon left behind. Persist with a start hook that each boot:

- installs packages if absent (or bake them into the image - the durable option)
- recreates the lab-owned runtime dir: `sudo install -d -m 0755 -o "$(id -un)" -g "$(id -gn)" /run/voice`
- starts the daemon + `voicein` (`jupyterlab_audio start -d`); `module-pipe-source` creates the FIFO at `/run/voice/pulseaudio.fifo`
- exports `AUDIODRIVER=pulseaudio` via the shell rc (`~/.bashrc` / fish `config.fish`)

- `install` covers the one-time setup (packages + both config files) and also provisions `/run/voice`; because `/run` can be tmpfs, the dir step is the one part of `install` that must repeat each boot, so wire both the dir-recreate and `start -d` into the boot hook
- the FIFO is created only by `module-pipe-source` (via `start`); the extension's `FifoSink` never creates it - it attaches as writer and polls until the FIFO appears
- avoid churning the daemon while the extension runs - reloading the pipe-source unlinks/recreates the FIFO, the writer logs `sink reader disconnected, awaiting a new one` and reopens when the new FIFO appears

## Troubleshooting

| Symptom                                                                       | Cause                                                           | Fix                                                                                       |
| ----------------------------------------------------------------------------- | --------------------------------------------------------------- | ----------------------------------------------------------------------------------------- |
| `/voice`: "could not find a working audio recorder"                           | `rec --version` exits 1 (no default driver)                     | export `AUDIODRIVER=pulseaudio` in the claude shell (step 6)                              |
| `rec FAIL sox: Sorry, there is no default audio device configured`            | same as above, seen directly                                    | same                                                                                      |
| `start`: `module-pipe-source … Module initialization failed`                  | `/run/voice` is missing/not writable                            | ensure `/run/voice` exists and is owned by this user (`install`, or step 2), then `start` |
| Capture is pure silence (Max ~0.0004)                                         | browser mic toggle is off, or not streaming                     | toggle mic on; confirm a `101 GET …/stream` in the Jupyter log                            |
| Extension log loops `cannot open sink …` for an errno other than ENOENT/ENXIO | `/run/voice` exists but the FIFO is not writable by the server  | check the FIFO/dir ownership; a missing FIFO is polled silently and is not an error       |
| `pactl` returns no sources after daemon start                                 | inline `--load=module-pipe-source …` was dropped by arg parsing | load it with `pactl load-module …` (step 4)                                               |
| Claude reaches a different/absent pulse                                       | a `PULSE_SERVER` in the claude env overrides `client.conf`      | unset it, or point it at `unix:/tmp/pulse-lab/native`                                     |

## Key facts

- `install` / `validate` / `status` / `start` / `stop` automate and check this guide; `validate` prints the remaining manual settings (`c.AudioCapture.sink_path`, `AUDIODRIVER=pulseaudio`)
- Claude's `rec` reaches pulse via `/etc/pulse/client.conf` (no `/mnt/wslg/PulseServer` symlink required); the only blocker was the missing `AUDIODRIVER`
- diagnose the recorder with `strace -f -e trace=execve,connect -p <claude-pid>` while running `/voice` - the decisive lines are `execve("/usr/bin/rec", ["rec","--version"])` and its exit code
- the pulse default source must be `voicein`; SoX with `AUDIODRIVER=pulseaudio` records the default source
- capture: everything downstream of the FIFO is container plumbing, and the extension's responsibility ends at delivering correct PCM to the FIFO; playback: PulseAudio writes `speaker.fifo`, the extension's responsibility begins at reading it, and the `jupyterlab_audio player` CLI and the `audio:player` relay command are HTTP clients of the extension's authenticated player route
