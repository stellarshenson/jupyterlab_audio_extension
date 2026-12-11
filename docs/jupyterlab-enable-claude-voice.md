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
# one-time: install stack + provision /run/voice + pin both client.conf files + the Jupyter config line, remove an old rec gate (does NOT start the daemon)
jupyterlab_audio install

# start the daemon + speaker sink + source guardian (detached); run this after install and after every restart
jupyterlab_audio start -d

# check every component and print how to fix whatever is missing
jupyterlab_audio validate

# read-only report: distribution, software with apt and conda examples, bridge rows
jupyterlab_audio status

# stop the source guardian and kill the daemon
jupyterlab_audio stop
```

- `install` - one-time provisioning (detailed below); installs via apt only, creates the lab-owned `/run/voice` dir, writes the system `/etc/pulse/client.conf` default-server and the two-line user `~/.config/pulse/client.conf` block, and removes the rec gate an older version installed; **does not start the daemon**
- `start` - starts the daemon and the `voiceout` speaker sink (see Speaker), then starts the source guardian; the guardian loads `voicein` (step 4 below), which creates the FIFO, only while a tab captures, and removes it when capture stops; `-d`/`--detached` returns immediately; run it after `install` and after every container restart
- `validate` - checks every component, prints fixes plus the `c.AudioCapture.sink_path` line and the `AUDIODRIVER=pulseaudio` export; the `voicein` rows are capture-aware: while no capture runs, the source must be absent and the default source must not be `voicein`; a FIFO left behind by a killed daemon is tolerated, its row stays green, and the guardian removes it when capture next starts; while a tab captures, the source must be loaded with a real FIFO and be the default; exits `0` when all present, `1` when anything is missing; add `--json` for a machine-readable report (no colour)
- `status` - one read-only report that changes nothing: the installed distribution and its version, the required software (pulseaudio, pulseaudio-utils, sox, the SoX PulseAudio driver) with an example apt and conda command for each missing package, the runtime dir, both FIFOs, the daemon, the source guardian, the capture-aware `voicein` source and default source, the `voiceout` sink with its default, `default-server` in `client.conf`, the `default-source` pin and `AUDIODRIVER`; conda-forge SoX lacks the PulseAudio driver, so the apt build is required; exits `0` when every row is present, `1` otherwise; add `--json` for the same report as JSON (no colour)
- `stop` - stops the source guardian, then kills the userspace daemon (`pulseaudio --kill`)
- `--sink-path PATH` - overrides the FIFO path on `install`/`validate`/`status`/`start` (default `/run/voice/pulseaudio.fifo`)

Output is coloured only for status - green OK, red missing, yellow warning - and only when stdout is an interactive terminal (`NO_COLOR` and `--json` disable it).

### What `install` does

`install` runs five idempotent steps and re-runs safely. It provisions and configures, but **does not start the daemon** - that is left to `start`:

- **installs packages** - `apt-get update` then `apt-get install -y pulseaudio pulseaudio-utils sox libsox-fmt-pulse`; uses `sudo` when not already root (the password prompt passes straight through). conda is not used: the conda-forge `sox` ships without the pulseaudio I/O driver, so the recorder must be the Debian `sox` + `libsox-fmt-pulse` build. If apt is absent or fails, it prints exactly which packages to install another way
- **provisions the runtime dir** - `sudo install -d` creates the sink's parent dir (`/run/voice` by default) owned by the Jupyter-server user, so `module-pipe-source` can create and recreate the FIFO there without sudo. `/run` can be tmpfs, so this dir can be gone after a restart and must be recreated each boot (see Durability)
- **writes the system `client.conf`** - appends `default-server = unix:/tmp/pulse-lab/native` to `/etc/pulse/client.conf` if absent, so env-less clients find the daemon
- **writes the user `client.conf` pin** - writes a managed block to `~/.config/pulse/client.conf` holding `[options]` with both `default-server = unix:/tmp/pulse-lab/native` and `default-source = voicein`. Both lines are required: libpulse parses exactly one client.conf, and the user file shadows `/etc/pulse/client.conf`, so a block carrying only `default-source` would lose the server. The block is written first, a preserved `default-server` or `default-source` line is commented out so it cannot override the pin, and the block is replaced on every run
- **writes the Jupyter config line** - checks `~/.jupyter/jupyter_server_config.py` and, if no `c.AudioCapture.sink_path` is set, appends `c.AudioCapture.sink_path = "<sink>"` (restart the server to apply)
- **removes the old rec gate** - deletes `/usr/local/bin/rec` only when its sentinel matches the rec gate an older version installed; a foreign file there is left in place and the step fails. There is no rec wrapper any more

When no step failed, it ends by telling you to run `start -d`; otherwise it prints `install failed` and exits 1. The only thing it leaves to the operator is `AUDIODRIVER=pulseaudio` in the shell that launches `claude` - that must live in the claude process itself. Run `validate` afterwards to confirm. After install removes the old gate, open a new shell if this one ran `rec` before the upgrade.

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

### 4. Start the daemon, then let the guardian load the source - CLI: `start`

`start` starts the daemon and the speaker sink; the source guardian it spawns runs the four `pactl` commands below itself when a tab starts capturing:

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

- the daemon commands are `start`'s job; the four `pactl` lines are the guardian's load transition, run only while the capture heartbeat is fresh
- `-n` skips the default config so the daemon does not scan for non-existent sound cards
- `module-pipe-source` creates `/run/voice/pulseaudio.fifo` itself - it must not pre-exist (the module refuses an existing FIFO with "Module initialization failed"), the guardian removes a FIFO a killed daemon left behind before loading, and `/run/voice` must already exist and be writable by this user (step 2)
- the loopback into the `voicedrain` null sink keeps `voicein` reading the FIFO while nothing records, so no old audio waits for the next `/voice` recording
- when capture stops, the guardian unloads every loopback naming `voicein`, then the pipe-source, which deletes its FIFO; `voicedrain` stays loaded
- verify while capture runs: `pactl list short sources` shows `voicein … s16le 1ch 16000Hz`; `pactl info | grep 'Default Source'` shows `voicein`. While no capture runs, no source named `voicein` exists and the default source is the speaker monitor
- load the pipe-source with `pactl` after the daemon is up - an inline `--load=module-pipe-source …` with spaces is silently dropped by argument parsing

### 5. Make the daemon discoverable and pin the source - CLI: `install`

- `/voice` runs in a separate `claude` process with no `PULSE_*` env, so set a system-wide default server: `echo "default-server = unix:/tmp/pulse-lab/native" | sudo tee -a /etc/pulse/client.conf`
- `install` also writes the user `~/.config/pulse/client.conf` block with both `default-server = unix:/tmp/pulse-lab/native` and `default-source = voicein`. libpulse parses exactly one client.conf, and the user file shadows `/etc/pulse/client.conf`, so the block must carry both lines
- verify env-less: `env -u PULSE_RUNTIME_PATH -u PULSE_SERVER -u XDG_RUNTIME_DIR pactl info` → `Server String: unix:/tmp/pulse-lab/native`. While nothing captures, the server default source is the speaker monitor, not `voicein`: the pin changes what a reader's `default` resolves to, not the server default
- while a tab captures, the guardian's `set-default-source voicein` makes `voicein` the server default, and SoX with `AUDIODRIVER=pulseaudio` records it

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

The extension publishes a capture heartbeat in `<sink dir>/.capturing`: an epoch-millisecond stamp written atomically when a producer connects, refreshed at most every 100 ms while binary frames arrive, and removed when the active producer closes. `jupyterlab_audio start` runs a source guardian that polls the heartbeat every 100 ms and treats it as fresh while it is at most 500 ms old.

- at rest (no capture, heartbeat missing or stale) no source named `voicein` exists: the guardian unloaded it and `module-pipe-source` deleted the FIFO. The server default source cannot be absent while the speaker sink exists, so it falls back to that sink's monitor (`voiceout.monitor`)
- the user `client.conf` pins `default-source = voicein`, so a reader that opens `default` cannot fall back to the monitor. With no capture running: `rec` exits 2, `parec` exits 1 and `sox -d` exits 2, each with `No such entity` in 6-11 ms; `rec` and `sox` leave no output file and `parec` writes 0 bytes
- capture on: the tab's first frame writes the heartbeat; the guardian's next poll (at most 100 ms) loads `voicein` and makes it the default. Measured: `voicein` visible 30-122 ms after the heartbeat starts (bound 0.25 s)
- capture off: the tab deletes the heartbeat; the guardian unloads the loopback, then the pipe-source. Measured: gone 50-120 ms after deletion (bound 0.7 s); after a crash that only stops refreshing the stamp, gone at most about 0.7 s after the last write (500 ms stale plus one poll)
- a reader started while capture is off fails at once and must be started again after the microphone is enabled; a reader already recording when capture stops can be moved to a monitor by the server, and a later read fails
- there is no `rec` wrapper: `install` removes `/usr/local/bin/rec` when an older version wrote it, and the readers above are the stock `/usr/bin/rec`, `parec` and `sox`

After upgrading the package, restart the Jupyter server, run `jupyterlab_audio install` once - it writes the user `client.conf` pin and removes a rec gate an older version installed - then run `jupyterlab_audio start -d`. After install removes the old gate, open a new shell if this one ran `rec` before the upgrade.

## Operation

- click the status-bar mic (or palette **Toggle Audio Capture**) → the state shows through the icon and its tooltip (Connecting, then Connected), with the icon in the live green and no glow while streaming; the browser shows its active-mic indicator
- `/voice` (hold or tap) records from `voicein`; one browser tab streams at a time (last-writer-wins)
- speak at normal-to-firm volume - RMS < 0.01 transcribes poorly
- setting **Auto-connect on startup** (`autoConnect`, Settings → Audio Capture) starts capture as JupyterLab loads; off by default

## Speaker

Every open JupyterLab browser tab is also the container's speaker. Playback is always on, with no on/off control and no setting. Sound plays as soon as it arrives in a browser that allows sound without a gesture (Chrome with the autoplay policy no-user-gesture-required), and in any browser after any click or key press anywhere in the tab, panels and frames included. In a browser that blocks autoplay, a tab nobody has clicked or typed in since it loaded may stay silent; until the first click or key press it keeps the first 0.5 s of the sound that arrives and drops later sound, then plays the kept sound from its start, or drops it when that click or key press comes more than 1 s after the kept sound began to arrive; kept sound more than 1 s old is also dropped when more audio arrives, and that audio is kept from its first chunk.

- `start` also loads `module-pipe-sink` `voiceout` with `file=<directory of the sink path>/speaker.fifo format=s16le rate=48000 channels=2 use_system_clock_for_timing=yes`, sets it as the default sink, and loads `module-suspend-on-idle`, so `voiceout` writes nothing from about 5 s after the last sound; the `voicein` loopback into `voicedrain` belongs to the guardian and exists only while capture runs
- the server extension reads `speaker.fifo` (default `/run/voice/speaker.fifo`) and sends the audio to every open JupyterLab tab over `…/jupyterlab-audio-extension/speaker`; opening another tab stops none of them
- test: click once in the tab, then queue two files from a path inside the Jupyter root: `jupyterlab_audio player play a.wav` then `jupyterlab_audio player play b.wav`; b waits and starts when a ends, while `jupyterlab_audio player play c.wav --now` mixes c with the file already playing; each is heard in the tab
- verify: `validate` reports the speaker FIFO, `voiceout` loaded and `voiceout` as the default sink; `pactl info | grep 'Default Sink'` shows `voiceout`
- play, pause, resume, stop and clear through one command: `audio:player` takes `{action, mode?, path?}`; `play` with a `path` relative to the Jupyter root queues an mp3 or wav file and starts it when nothing plays, `mode: "now"` starts it at once, mixed with every file already playing, `pause` and `resume` stop and continue every playing file at its position, `stop` ends every playing file and keeps the queue (the queue does not advance until the next play or resume), `clear` removes the queue, and `status` reports the state; a missing or undecodable file, a path outside the root or an unknown action is refused with the reason and changes nothing; the palette entry **Stop All Audio** in category **Audio** runs `{"action": "stop"}`; from a terminal: `jupyterlab_audio player play <file>` queues the file, `jupyterlab_audio player play <file> --now` plays it mixed with every playing file, `jupyterlab_audio player status` reports the state, and `jupyterlab_audio player pause`, `resume`, `stop` and `clear` control it; a play is refused while no JupyterLab tab is open or no open tab has its sound on, unless `--force` (`force: true`); the other player commands work without a tab; `jupyterlab_audio player stop` ends playback and leaves the PulseAudio daemon, while the top-level `jupyterlab_audio stop` kills the daemon
- microphone on and off: the commands `audio:enable` (label **Enable Audio Capture**) and `audio:disable` (label **Disable Audio Capture**) start capture in the tab that runs `audio:enable` and stop capture in every open tab, for terminal programs such as Claude Code `/voice`; `audio:enable` returns once capture streams, fails with the error message (for example `Microphone permission denied.`) when capture turns to Error, and does nothing when capture already streams; `audio:disable` does nothing when capture is already off; from a terminal: `jupyterlab-commands execute audio:enable`, which runs only after the command is added to the `allowedCommands` setting

## Durability

Runtime state is live-only: the daemon, the FIFO, the `/run/voice` dir, the packages. The `client.conf` and Jupyter config lines persist (they live on disk), the daemon and the guardian are processes and `/run` can be tmpfs, so treat all of these as lost at boot; where `/run` persists, the guardian removes a capture FIFO the killed daemon left behind before it loads the source again, and `start` removes a leftover speaker FIFO. Persist with a start hook that each boot:

- installs packages if absent (or bake them into the image - the durable option)
- recreates the lab-owned runtime dir: `sudo install -d -m 0755 -o "$(id -un)" -g "$(id -gn)" /run/voice`
- starts the daemon, the speaker sink and the source guardian (`jupyterlab_audio start -d`); the guardian creates the capture FIFO at `/run/voice/pulseaudio.fifo` via `module-pipe-source` while a tab captures
- exports `AUDIODRIVER=pulseaudio` via the shell rc (`~/.bashrc` / fish `config.fish`)

- `install` covers the one-time setup (packages + both config files) and also provisions `/run/voice`; because `/run` can be tmpfs, the dir step is the one part of `install` that must repeat each boot, so wire both the dir-recreate and `start -d` into the boot hook
- the FIFO is created only by `module-pipe-source` (via the guardian while capture runs); the extension's `FifoSink` never creates it - it attaches as writer and polls until the FIFO appears
- avoid churning the daemon while the extension runs - reloading the pipe-source unlinks/recreates the FIFO, the writer logs `sink reader disconnected, awaiting a new one` and reopens when the new FIFO appears

## Troubleshooting

| Symptom                                                                                                                   | Cause                                                                                                                                                 | Fix                                                                                                                                                                                                                            |
| ------------------------------------------------------------------------------------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `/voice`: "could not find a working audio recorder"                                                                       | `rec --version` exits 1 (no default driver)                                                                                                           | export `AUDIODRIVER=pulseaudio` in the claude shell (step 6)                                                                                                                                                                   |
| `rec FAIL sox: Sorry, there is no default audio device configured`                                                        | same as above, seen directly                                                                                                                          | same                                                                                                                                                                                                                           |
| `voicein` does not load while capture runs; `.guardian.log` shows `Module initialization failed`                          | `/run/voice` is missing/not writable                                                                                                                  | ensure `/run/voice` exists and is owned by this user (`install`, or step 2), then `jupyterlab_audio start -d`                                                                                                                  |
| microphone on: capture never starts, or microphone off: `rec` hangs on a loaded `voicein`, after the source guardian died | the source guardian is not running; the shipped lab-audio unit supervises the daemon, not the guardian, so a mid-life guardian death is not restarted | `jupyterlab_audio validate` reports the guardian; run `jupyterlab_audio start -d` - the new guardian unloads the stale source within one 100 ms poll (measured reconcile 0.044 s); a container restart also re-runs `start -d` |
| Capture is pure silence (Max ~0.0004)                                                                                     | browser mic toggle is off, or not streaming                                                                                                           | toggle mic on; confirm a `101 GET …/stream` in the Jupyter log                                                                                                                                                                 |
| Extension log loops `cannot open sink …` for an errno other than ENOENT/ENXIO                                             | `/run/voice` exists but the FIFO is not writable by the server                                                                                        | check the FIFO/dir ownership; a missing FIFO is polled silently and is not an error                                                                                                                                            |
| `pactl list short sources` shows no `voicein` while no tab captures                                                       | correct state: the guardian unloads the source when capture stops                                                                                     | enable the microphone in the status bar                                                                                                                                                                                        |
| `rec` exits 2 with `No such entity` while the microphone is off                                                           | expected: the user `client.conf` pins the reader default to the absent `voicein`                                                                      | enable the microphone, then start the reader again                                                                                                                                                                             |
| Claude reaches a different/absent pulse                                                                                   | a `PULSE_SERVER` or `PULSE_CLIENTCONFIG` in the claude env overrides the user `client.conf`                                                           | unset it, or point it at `unix:/tmp/pulse-lab/native`                                                                                                                                                                          |

## Key facts

- `install` / `validate` / `status` / `start` / `stop` automate and check this guide; `validate` prints the remaining manual settings (`c.AudioCapture.sink_path`, `AUDIODRIVER=pulseaudio`)
- Claude's `rec` reaches pulse through the user `~/.config/pulse/client.conf` block written by `install`, which carries both `default-server` and `default-source = voicein` (no `/mnt/wslg/PulseServer` symlink required); the only other requirement is `AUDIODRIVER=pulseaudio`
- diagnose the recorder with `strace -f -e trace=execve,connect -p <claude-pid>` while running `/voice` - the decisive lines are `execve("/usr/bin/rec", ["rec","--version"])` and its exit code
- while capture runs the pulse default source is `voicein` and SoX with `AUDIODRIVER=pulseaudio` records it; while no capture runs the source is absent and the reader's pinned default makes it fail with `No such entity`
- capture: everything downstream of the FIFO is container plumbing, and the extension's responsibility ends at delivering correct PCM to the FIFO; playback: PulseAudio writes `speaker.fifo`, the extension's responsibility begins at reading it, and the `jupyterlab_audio player` CLI and the `audio:player` relay command are HTTP clients of the extension's authenticated player route
