---
name: jupyterlab-audio-extension
description: Play audio in the user's JupyterLab browser tab with CLI playback - jupyterlab_audio player play (queue or --now mixed), status, pause, resume, stop and clear. Use when an agent must speak to the user, play a sound or a cue, check why the lab is silent, or start or stop the microphone bridge.
---

# Sound in the browser

Container has no sound device. The server player plays to the default sink voiceout. Sound is heard only while a JupyterLab tab holds the speaker stream. `player play` is refused while no tab is open or no open tab has its sound on; on that refusal, ask the user to open a JupyterLab tab or click in JupyterLab outside any embedded frame (for example a notebook output), then play again. `--force` plays even though no tab can hear it; use it only to record a dump with `--debug --dump-audio` or when the user asks for it. `Player.play` from Python is refused the same way unless `force=True`. The other player commands work without a tab.

- `jupyterlab_audio player play <file>` queues the file; when nothing is playing or paused, the earliest queued file starts, then the queue advances as each file ends
  - Example: A plays; `player play B` queues B, which starts when A ends; `player play C --now` mixes C with A
- `jupyterlab_audio player play <file> --now` starts the file at once beside every playing file, and PulseAudio mixes them
- Queue is the default at every entry point: `Player.play` and the `/player` route treat a missing mode as queue, and the CLI sends queue unless `--now` is given; a caller gets mixed audio only by asking for now
- `jupyterlab_audio player status` prints the playing and queue counts, the paused and stopped flags and the sink state; `--json` prints the state verbatim; `--debug` (also on play) adds the file format, the feed, queue events, per-hop counters and a verdict naming the failing hop; `play --debug` waits until the file ends, printing one line per second while it plays, then the report since the last play or resume; a queued file prints no per-second line until it starts; `play --debug --dump-audio`, or every play after `player status --dump-audio on` until `off`, saves the PCM the server read and each tab's played audio as WAVs in `~/.cache/jupyterlab_audio/dumps`; a dumped `play --debug` prints its own WAV paths after the report; `status --debug` prints the WAV paths of the 8 latest dumps, only while armed
- `jupyterlab_audio player pause` freezes every playing file; `resume` continues them and starts the queue when idle; `stop` ends playing and paused files and keeps the queue for the next play or resume; `clear` drops only the queue
- Path: relative to the Jupyter root, or absolute inside it; the server refuses a path outside the root, a missing file and a non-file with its message
- `paplay <file>` or any program playing to the sink sits outside the player: it is not queued, absent from status, cannot be paused or resumed, and `player stop` and `clear` do not end it
- `jupyterlab_audio start -d` starts the PulseAudio daemon, the speaker sink `voiceout` and the source guardian; while a tab captures, the guardian loads the microphone source `voicein` and makes it the default source, and it removes the source when capture stops; run it again after every container restart
- `jupyterlab_audio stop` stops the source guardian and kills the PulseAudio daemon, so the microphone and speaker go silent; `jupyterlab_audio player stop` ends playback only and leaves the daemon
- There is no `rec` wrapper: with no capture running, `rec`, `parec` and `sox -d` fail at once with `No such entity` because the reader default source is pinned to `voicein`
- Help: `jupyterlab_audio player --help` and `jupyterlab_audio --help`

## Commands CLI

- The commands relay drives the microphone: `jupyterlab-commands execute audio:enable` starts capture for a program such as Claude Code /voice and `audio:disable` stops it; both need a registered browser tab and an allowlist entry; for playback use the CLI player
- `jupyterlab-commands list --json` prints each allowed id and its argument schema; an id outside the saved allowlist exits 4, and the user adds it in Settings > Commands Executor
- Every `execute` carries `--purpose` (at most 25 words) and `--owner`; the token comes from `JUPYTERLAB_COMMANDS_TOKEN` or the server record; never print it

## Rules

- No sound: `jupyterlab_audio status` prints one read-only report - the distribution, the software with apt and conda examples for what is missing, the FIFOs, the daemon, the source guardian, the capture-aware `voicein` source and default source, the `voiceout` sink, `client.conf` and `AUDIODRIVER`; there is no rec gate row; `jupyterlab_audio validate` prints fixes and `player status` shows the sink state; silence, crackling or gaps: `player status --debug` after the play names the failing hop; ask the user before `jupyterlab_audio stop`
