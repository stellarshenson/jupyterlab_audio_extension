# jupyterlab_audio_extension

[![GitHub Actions](https://github.com/stellarshenson/jupyterlab_audio_extension/actions/workflows/build.yml/badge.svg)](https://github.com/stellarshenson/jupyterlab_audio_extension/actions/workflows/build.yml)
[![npm version](https://img.shields.io/npm/v/@stellarshenson/jupyterlab-audio-extension.svg)](https://www.npmjs.com/package/@stellarshenson/jupyterlab-audio-extension)
[![PyPI version](https://img.shields.io/pypi/v/jupyterlab-audio-extension.svg)](https://pypi.org/project/jupyterlab-audio-extension/)
[![Total PyPI downloads](https://static.pepy.tech/badge/jupyterlab-audio-extension)](https://pepy.tech/project/jupyterlab-audio-extension)
[![JupyterLab 4](https://img.shields.io/badge/JupyterLab-4-orange.svg)](https://jupyterlab.readthedocs.io/en/stable/)
[![Brought To You By KOLOMOLO](https://img.shields.io/badge/Brought%20To%20You%20By-KOLOMOLO-00ffff?style=flat)](https://kolomolo.com)
[![Donate PayPal](https://img.shields.io/badge/Donate-PayPal-blue?style=flat)](https://www.paypal.com/donate/?hosted_button_id=B4KPBJDLLXTSA)

Capture microphone audio in the JupyterLab browser tab and stream it to a server-side FIFO, so terminal applications running inside the container - notably Claude Code voice mode - can record from a microphone the container itself has no access to.

The container has no capture device; the browser does. This extension bridges that gap: the browser captures the mic, ships the audio over an authenticated websocket to a Jupyter server handler, and the handler writes raw PCM to a named pipe. A separate, out-of-scope plumbing layer (PulseAudio `module-pipe-source` + SoX) turns that pipe into the system default audio source.

## How it works

- **Capture** - a microphone toggle in the status bar calls `getUserMedia`; the AudioContext resamples to 16 kHz; an AudioWorklet downmixes to mono and encodes signed 16-bit little-endian PCM off the UI thread
- **Transport** - 20 ms PCM frames (640 bytes) are sent as binary websocket messages to `…/jupyterlab-audio-extension/stream`, which lives under the Jupyter base URL and inherits Jupyter token auth - no new port is opened
- **Sink** - the server handler writes each frame, in order, to a FIFO (default `/run/voice/pulseaudio.fifo`); the PulseAudio reader creates the pipe (`module-pipe-source` refuses a pre-existing one), so the handler attaches as writer, waits for the pipe to appear, and tolerates a not-yet-attached reader without blocking the server. One server process writes the FIFO, holding the lock `.capture.lock` beside it; another Jupyter server that loads the extension logs one line, never opens the FIFO, answers `/stream` with 409 so its tab shows Connecting and then Error, and tries the lock every 0.5 s
- **Capture source lifecycle** - `jupyterlab_audio start` runs a source guardian that loads the PulseAudio pipe-source `voicein` (which creates the FIFO) while a tab captures, and unloads it when capture stops; `jupyterlab_audio install` pins every reader's default source to `voicein` in `~/.config/pulse/client.conf`, so with the microphone off `rec`, `parec` and `sox -d` fail at once with `No such entity` instead of hanging or recording a silent monitor. There is no `rec` wrapper
- **Speaker** - a program in the container that plays to the default PulseAudio sink (`voiceout`, a `module-pipe-sink`) writes s16le, 48 kHz, stereo PCM to `speaker.fifo` in the directory of the sink FIFO (default `/run/voice/speaker.fifo`); a server thread reads it and sends it as binary websocket messages to `…/jupyterlab-audio-extension/speaker`, under the same token auth; an AudioWorklet in each open JupyterLab tab plays it. While no tab listens, the server discards what it reads, so a tab hears live audio only. One server process reads `speaker.fifo`, holding the lock `.speaker.lock` beside it; another Jupyter server that loads the extension logs one line, never opens the FIFO and tries the lock every 0.5 s

Chain: browser mic → AudioWorklet (16 kHz mono s16le) → websocket → server handler → FIFO → (PulseAudio + SoX, out of scope) → terminal app.

Speaker chain: program in the container → (PulseAudio `voiceout`, out of scope) → `speaker.fifo` (48 kHz stereo s16le) → server reader → websocket → AudioWorklet → tab audio output.

> [!IMPORTANT]
> Out of scope - the extension does not manage PulseAudio, invoke SoX or any recorder, or perform speech-to-text; its responsibility ends at delivering correct PCM to the FIFO, and for playback it begins at reading `speaker.fifo` or playing the file a client names to the player. The `jupyterlab_audio player` subcommands are HTTP clients of the extension's authenticated player route; the server process owns every playback process.

## Requirements

- JupyterLab >= 4.6.0
- A secure context (https or `localhost`) - browsers only expose the microphone over a secure origin

## Install

```bash
pip install jupyterlab-audio-extension
```

After upgrading the package, restart the Jupyter server, run `jupyterlab_audio install` once - it writes the user `client.conf` pin and removes a rec gate an older version installed - then run `jupyterlab_audio start -d`. After install removes the old gate, open a new shell if this one ran `rec` before the upgrade.

## Upgrade from 1.1.8

1.1.8 shipped as `jupyterlab-voice-capture-extension`. Installing the renamed package leaves the old distribution installed, and two status pills and two enabled server extensions then write to the same FIFO.

```bash
pip uninstall jupyterlab-voice-capture-extension
pip install jupyterlab-audio-extension
```

Restart the Jupyter server, then hard-reload every open tab.

- **Auto-connect on startup** resets to off; re-enable it in Settings → **Audio Capture**
- The Commands Executor allowlist (`allowedCommands` of `@stellarshenson/jupyterlab-commands-extension:plugin`) must replace `voice-capture:enable`, `voice-capture:disable` and `voice-capture:player` with `audio:enable`, `audio:disable` and `audio:player`

## Dependencies

- **Python**: `jupyter_server` and `traitlets`, installed automatically with the package
- **System** (only for the full voice chain into a terminal app and for the speaker): PulseAudio + SoX for the voice chain; the speaker needs only PulseAudio (`paplay` comes from `pulseaudio-utils`). Provision and verify them with the bundled CLI:

```bash
jupyterlab_audio install    # apt packages + /run/voice dir + client.conf + Jupyter config line (does NOT start the daemon)
jupyterlab_audio start -d   # start the PulseAudio daemon + voiceout pipe-sink as the default sink + the source guardian, which loads voicein only while a tab captures (run after install and each restart)
jupyterlab_audio validate   # check every component, print what to fix (--json for machine output)
jupyterlab_audio status     # read-only report: distribution, software with apt and conda examples, bridge rows (--json for machine output)
jupyterlab_audio stop       # stop the source guardian and kill the PulseAudio daemon
```

See [docs/jupyterlab-enable-claude-voice.md](docs/jupyterlab-enable-claude-voice.md) for the full setup and troubleshooting.

## Usage

- Click the microphone icon in the status bar (or run **Toggle Audio Capture** from the command palette) to start capture
- On the first start the browser asks for microphone permission; the state shows through the icon and its tooltip (Disconnected → Connecting → Connected), and the browser shows its active-microphone indicator
- Click again to stop - capture tracks are released and the browser indicator clears
- In the Error state (blinking icon) a click disconnects and returns the control to Disconnected, shown in the tooltip; click once more to start capture again
- Only one tab streams at a time: starting capture in a second tab takes over and stops the first
- Playback is always on, with no on/off control and no setting: every tab starts it when JupyterLab loads, and sound played to the default PulseAudio sink is heard in the tab, whether from `paplay <file>` or from the player queue. `jupyterlab_audio player play <file>` queues the file behind any playing file and `jupyterlab_audio player play <file> --now` plays it at once, mixed with every playing file
- Sound plays as soon as it arrives in a browser that allows sound without a gesture (Chrome with the autoplay policy no-user-gesture-required), and in any browser after any click or key press anywhere in the tab, panels and frames included. In a browser that blocks autoplay, a tab nobody has clicked or typed in since it loaded may stay silent; until the first click or key press it keeps the first 0.5 s of the sound that arrives and drops later sound, then plays the kept sound from its start, or drops it when that click or key press comes more than 1 s after the kept sound began to arrive; kept sound more than 1 s old is also dropped when more audio arrives, and that audio is kept from its first chunk
- Every open JupyterLab browser tab plays the sound; opening another tab stops none of them
- The status bar pill leads with the microphone toggle, then a play/stop control and a pause control: while a file plays both controls are enabled, the first shows stop and both glyphs take the red playback tint; while paused the first shows play and resumes; when a stop leaves files queued the first shows play and starts the first queued file, and pause stays disabled; with nothing playing, paused or queued both are disabled and carry a diagonal cross
- Hovering the pill for 600 ms shows a drag handle at its left edge; dragging the handle moves the pill along the left side of the status bar, and the items it crosses move to the other side. The pill snaps to an 8 px gap beside a neighbouring item, and during a drag it jumps to that gap on its own once its edge comes within 24 px of a neighbour, following the pointer again beyond that distance; its position is saved as the `pillX` user setting, so a reload, a new tab or a new server session restores it. A pill snapped to a neighbour moves with that neighbour; an unsnapped pill keeps its position until a growing neighbour pushes it and returns when the neighbour shrinks. When the status bar is too full for the pill and its neighbours, the bar returns to its normal layout. The pill hides with the status bar at a window width of 630 px or less
- When the audio output is unavailable, the player tooltip says audio output is unavailable and the controls follow the player mode for 30 seconds; after 30 seconds the microphone, play and pause icons carry a diagonal cross, play and pause are disabled and the same message stays in the tooltip; a deliberate shutdown does the same at once and leaves the tooltip saying audio output is shut down; the microphone toggle stays enabled and the gear is never crossed
- The gear at the right end of the pill opens the **Audio Settings** tab in the main area; a second click focuses the same tab, and closing the tab ends it. The tab lays its cards out as a board: **Audio system** states whether the microphone captures, whether playback runs, the audio system's own state and the FIFO that receives captured audio; **Capture** holds the **Auto-connect on startup** switch, which saves the setting at once; **Status bar** lists the pill's toolbar items and where to edit them; **Panel cards** is the empty state shown while no other extension adds a card; the page has a header strip at its top edge holding the title and subtitle above a scrolling body with the board and footer; the Audio system state words are green when healthy and red on a problem; the Auto-connect on startup control is JupyterLab's standard switch
- Another extension adds its own card to the board after the Audio system, Capture and Status bar cards: an entry `{"name": "<card>", "rank": <number>}` under `"jupyter.lab.toolbars"` → `"AudioSettings"` in its settings schema, and `IToolbarWidgetRegistry.addFactory('AudioSettings', '<card>', factory)`, where `factory` returns the card widget. Cards show as tiles in rank order, and the card of a disabled or uninstalled extension is absent
- The command `audio:player` drives the container player and returns its state: `play` with a `path` relative to the Jupyter root queues an mp3 or wav file and starts it when nothing plays, `mode: "now"` starts it at once, mixed with every file already playing, `pause` and `resume` stop and continue every playing file at its position, `stop` ends every playing file and keeps the queue, `clear` removes the queue, and `status` reports `paused`, `stopped`, `playing` with ids and positions, and `queue`. A missing or undecodable file, a path outside the root or an unknown action is refused with the reason and changes nothing. The palette entry **Stop All Audio** in category **Audio** runs the command with `{"action": "stop"}`. From a terminal: `jupyterlab_audio player play <file>` queues the file, `jupyterlab_audio player play <file> --now` plays it mixed with every playing file, `jupyterlab_audio player status` reports the state, and `jupyterlab_audio player pause`, `resume`, `stop` and `clear` control it. A play is refused with what to do while no JupyterLab tab is open or no open tab has its sound on (the browser blocks a tab's sound until a click or key press in it); `--force`, `force: true` on `audio:player` and `force=True` on `Player.play` play anyway, for example with `--debug --dump-audio`; the other player commands work without a tab. `jupyterlab_audio player stop` ends playback and leaves the PulseAudio daemon; the top-level `jupyterlab_audio stop` kills the daemon. `jupyterlab_audio player play <file> --debug` prints one line per second while the file plays - reader bytes and rate, the longest read gap, server drops, the backlog peak and tab counters - then, when the file ends, the report since the last play or resume: file formats, the feed, queue events, per-hop counters and a verdict naming the first failing hop. A queued file prints no per-second line until it starts, and Ctrl+C ends only the command while the file plays on. `--debug --json`, and `debug: true` on `play`, answer once when the file ends with that report and the per-second samples. `player status --debug` and `debug: true` on `status` add the report since the last play or resume and judge the reader rate only over at least 1 s; output without them is unchanged. `jupyterlab_audio player play <file> --debug --dump-audio` saves that play as WAVs (48 kHz stereo 16-bit): the PCM the server read from speaker.fifo from before the file's first byte, and the audio each tab listening at the start played after its ring buffer, sent back over `/speaker`. The recording runs 1.5 s past the end, and the report ends with the absolute path of each WAV. `jupyterlab_audio player status --dump-audio on` arms the same capture for every play, `Player.play` from Python included, until `--dump-audio off`, and status then prints a second line naming the directory. The files are `~/.cache/jupyterlab_audio/dumps/<time>-play<id>-server.wav` and `-tab<N>.wav`. `dump_audio: true` on `play`, and `dump_audio` true or false on `status`, do the same through `audio:player`. Without them nothing is recorded
- The commands `audio:enable` (label **Enable Audio Capture**) and `audio:disable` (label **Disable Audio Capture**) start capture in the tab that runs `audio:enable` and stop capture in every open tab, for terminal programs such as Claude Code `/voice`. `audio:enable` returns once capture streams, fails with the error message (for example `Microphone permission denied.`) when capture turns to Error, and does nothing when capture already streams; `audio:disable` does nothing when capture is already off. From a terminal: `jupyterlab-commands execute audio:enable`, which runs only after the command is added to the `allowedCommands` setting

## Agent skill

The skill in `.agents/skills/jupyterlab-audio-extension` tells an AI agent how to play a sound in the JupyterLab browser tab through the `jupyterlab_audio player` CLI, including the queue and mixed play, and where the help of `jupyterlab_audio` is. `pip install` puts a copy in `<sys.prefix>/share/jupyter/agents/skills/jupyterlab-audio-extension`.

## Configuration

The sink FIFO path defaults to `/run/voice/pulseaudio.fifo` and is overridable via Jupyter server config:

```python
c.AudioCapture.sink_path = "/run/voice/pulseaudio.fifo"
```

Settings → **Audio Capture** has one option, **Auto-connect on startup** (`autoConnect`, default off): when enabled, capture starts automatically as JupyterLab loads instead of waiting for a click. The same switch sits in the **Capture** card of the **Audio Settings** tab.

## Uninstall

```bash
pip uninstall jupyterlab-audio-extension
```

## Troubleshoot

If you see the frontend extension but it is not working, check that the server extension is enabled:

```bash
jupyter server extension list
```

If the server extension is installed and enabled but you do not see the frontend extension, check the frontend extension is installed:

```bash
jupyter labextension list
```

## Contributing

If you would like to contribute to this extension, please refer to the [Contributing Guide](CONTRIBUTING.md).
