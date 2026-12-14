# Changelog

<!-- <START NEW CHANGELOG ENTRY> -->

## [1.0.73] - 2026-12-14

### Changed

- No functional change; rebuilt and republished from the same sources as 1.0.72

## [1.0.72] - 2026-12-13

### Changed

- No functional change; rebuilt and republished from the same sources as 1.0.71

## [1.0.71] - 2026-12-13

### Added

- `Player.play_bytes` plays a complete WAV held in memory through `paplay --raw` on stdin, with the same queue order, start gate, pause/resume/stop, status and audio dumps as a file play (ACC-PLAYER-144..148)

### Fixed

- The debug report names the raw stdin argv while a stream plays instead of the file argv

## [1.0.70] - 2026-12-11

### Added

- `--dump-audio` saves a play as WAVs: the PCM the server read from `speaker.fifo` and the audio each listening tab played, with `player status --dump-audio on|off` arming the capture for every play and naming the directory (ACC-PLAYER-141)
- A play no tab can hear is refused with a warning; `--force` and `force: true` play anyway (ACC-PLAYER-142)

### Changed

- The speaker ring keeps the first 500 ms of a late burst before it plays, so a late start no longer drops the first word (ACC-SPEAK-33)
- A play queues by default; only `--now`, `mode: "now"` or a Python `now` mixes files (ACC-SPEAK-140)
- A refused play keeps the debug window instead of resetting it (DEF-PLAYER-45)
- A play report lists only that play's dumps (DEF-PLAYER-44)
- `status --debug` names the reader gap and the pipe-sink drop when the longest reader gap exceeds 341 ms (DEF-PLAYER-42)
- Held audio older than 1 s is dropped when the context runs (ACC-SPEAK-143)
- Jest ignores spec copies under `tmp/`, so a workflow snapshot cannot fail a gate

### Fixed

- Held audio more than 1 s old is dropped when new audio arrives, so a later sound is held from its first chunk (DEF-SPEAK-46)
- The no-sound refusal names a click or key press inside the tab, not outside embedded frames (ACC-PLAYER-142)

## [1.0.69] - 2026-12-08

Maintenance release; no functional change since 1.0.68.

## [1.0.68] - 2026-12-08

### Added

- Capture reports a microphone track that ends (permission revoked or device unplugged) and stops cleanly instead of staying Connected

### Changed

- The capture worklet encodes with the tested PCM helpers, and each Galata run uses its own sink directory
- Player, route and guardian tests wait on the events they assert instead of polling or sleeping

### Fixed

- The guardian log keeps one timestamped start line
- Capture-off validate names a regular file at the sink path and prints a fix that clears it
- The status-bar resize test drags far enough right that CI's narrower status bar clamps it

## [1.0.68rc0] - 2026-12-07

Release candidate: npm `1.0.68-rc.0` under the `next` tag, PyPI `1.0.68rc0` (installed only with `pip install --pre` or an exact pin).

### Added

- `jupyterlab_audio player play <file> --debug` prints one line per second while the file plays - reader bytes and rate against 192,000 B/s, the longest read gap, server drops, the backlog peak and tab counters - then the report for the whole play: file formats, the feed, queue events, per-hop counters and a verdict naming the first failing hop; Ctrl+C ends only the command (ACC-PLAYER-135-DEBUG)
- `play --debug --json` and `audio:player` with `debug: true` answer once when the file ends with the whole-play report and the per-second samples; every player CLI option has an `audio:player` argument with the same effect (ACC-PLAYER-136-CLI-PARITY)
- `player status --debug` reports the lock holder, other readers of `speaker.fifo`, the reader window length, bytes, rate and longest gap, and judges the reader rate only over at least 1 s since the last play or resume

### Changed

- The status-bar pill leads with the microphone; the status lamp is removed, and play and pause are disabled and crossed while nothing is playing, paused or queued (ACC-CTRL-131 to 134)

### Fixed

- One server process reads `speaker.fifo`: the reader takes an exclusive lock on `.speaker.lock` beside it before opening the FIFO, and another Jupyter server that loads the extension, such as a Galata test server, logs one line, never opens the FIFO and retries every 0.5 s; a second reader took about 29% of the audio, heard as gaps, clicks and sped-up speech (DEF-SPEAK-31-CRACKLE-1)
- The authentication check of `make test` runs on a private sink and no longer reads the live speaker FIFO

## [1.0.67] - 2026-12-06

### Added

- While a file plays, the stop face of the play/stop control and the pause glyph of the pause control are tinted the same slightly red in both themes, through a per-theme property beside the live green; the tint clears when playback stops or pauses (ACC-CTRL-130-STOP-RED)

### Fixed

- The speaker send path drops a chunk before it can take the unsent backlog past 96,000 bytes, and the worklet starts after a 250 ms prebuffer instead of 100 ms under the same 500 ms cap, so a delivery stall up to about 225 ms inserts no silence (DEF-SPEAK-31-CRACKLE)

## [1.0.66] - 2026-12-06

### Added

- During a drag, the pill snaps to the 8 px gap on its own once its edge comes within 24 px of a neighbouring item, and follows the pointer again once dragged more than 24 px away (ACC-CTRL-129-MAGNET)

### Changed

- A placement snaps to the nearer of the two slot bounds within the snap distance, the right end winning an exact tie, so a pill dragged onto the left gap no longer lands at the right gap when the slot has little play
- `activate` awaits the settings load and starts the pill takeover before returning, so JupyterLab reports itself started only after the takeover exists; lab startup now waits for this extension's settings request

### Fixed

- The new-tab Galata case no longer depends on JupyterLab starting within its 5 s check: every page opens through Galata's app-start readiness and the takeover is asserted once after one rendering update, with no poll (DEF-PILL-30-NEWTAB-RACE)

## [1.0.65] - 2026-12-05

### Added

- The status-bar pill can be dragged: a 600 ms hover shows a drag handle at its left edge that takes no layout space and runs no pill control; the pill moves along the left side of the status bar and the items it crosses move to the other side
- The pill snaps to an 8 px gap beside a neighbouring item; a snapped pill moves with that neighbour, and an unsnapped pill keeps its position until a growing neighbour pushes it and returns when the neighbour shrinks
- The dropped position is saved as the `pillX` user setting and restored after a reload, in a new tab and in a new server session; a window resize keeps the pill inside the bar without overwriting the saved position

### Changed

- The audio lamp keeps more than 3 px of space on each side, and the drag handle shows by its glyph alone with no background or border
- When the status bar is too full for the pill and its neighbours, the bar returns to its normal layout with the pill first, and the saved layout comes back when the bar fits again; the pill hides with the status bar at a window width of 630 px or less

### Fixed

- At a window width of 630 px or less the status bar items no longer stay at their old positions while the pill is hidden (DEF-PILL-29-HIDDEN-FREEZE)

## [1.0.64] - 2026-12-02

### Added

- `jupyterlab_audio install` writes a managed `[options]` block with `default-server` and `default-source = voicein` into the invoking user's `~/.config/pulse/client.conf`; the block is written first and preserved pin lines are commented out; it also removes an old `/usr/local/bin/rec` gate that carries its sentinel
- `jupyterlab_audio start -d` runs a source guardian that loads `module-pipe-source voicein`, the `voicedrain` null sink and one loopback while the capture heartbeat is fresh and unloads them when it is stale; `status` and `validate` report guardian liveness and the default-source pin

### Changed

- With the microphone off the capture source is absent, so `rec`, `parec` and `sox -d` exit non-zero with `No such entity` instead of blocking; with the microphone on the same readers record
- The README, the enable guide and the shipped skill describe the pin, the source lifecycle and recovery with `jupyterlab_audio start -d` when the guardian is not running
- The PATH-first `rec` gate from 1.0.61 is removed, and `make test` no longer drives the live audio bridge

### Fixed

- Recording with the microphone off no longer hangs or leaves a 0-byte file (DEF-REC-27-REC-HANG)
- The integration tests run against an isolated daemon and a temporary sink instead of `/run/voice` (DEF-TEST-28-LIVE-BRIDGE)

## [1.0.62] - 2026-12-02

### Changed

- CI installs SoX (`sox` and `libsox-fmt-pulse`) in the build job, so the four rec-gate tests run on the runner instead of skipping; no package content changed

## [1.0.61] - 2026-12-02

### Added

- The server publishes a `.capturing` heartbeat beside the sink FIFO - an epoch-millisecond stamp refreshed while capture frames arrive and removed when the active tab stops - so the recorder side can tell whether the microphone runs
- `jupyterlab_audio install` places a PATH-first `/usr/local/bin/rec` gate that refuses a PulseAudio-default recording with exit 1 and `rec: microphone capture is not running - enable the microphone in the JupyterLab status bar before recording` when the heartbeat is absent or older than 500 ms; `rec --version`, `--help` and every non-PulseAudio invocation pass through, and a recording with capture running execs the real `rec`

### Changed

- Gate ownership is decided by file content: install refuses a foreign `/usr/local/bin/rec` (including a binary) instead of crashing, and validate reports a missing or shadowed gate
- Install, validate, the README and the enable guide state that `/usr/local/bin` must precede `/usr/bin` on PATH, that a shell which has already run `rec` may keep the old path so a new shell is needed, and that an upgrade needs the Jupyter server restarted to load the heartbeat

### Fixed

- A recording started with the microphone off used to hang in libpulse and leave a 0-byte file; it now exits 1 within a second with the message and writes no file (DEF-REC-27-REC-HANG)

## [1.0.60] - 2026-11-30

### Changed

- No change since 1.0.53 except the version number; versions 1.0.54 to 1.0.59 were local builds and were never published

## [1.0.53] - 2026-11-26

### Fixed

- Hovering the Capture card's Auto-connect switch paints no rectangle: the page clears JupyterLab's switch hover fill so only the track shows (DEF-PAGE-26-SWITCH-HOVER)

## [1.0.51] - 2026-11-26

### Added

- The Audio system card colours each state: green for Ready, In use, Capturing and Playing; red for Unavailable, a microphone error and Audio output is unavailable; every other state keeps the default colour; the values come from per-theme custom properties and clear WCAG AA on the card in the light and the dark theme
- The Audio Settings page is a native page: a header strip with the title and subtitle at the tab's top edge, a scrolling body holding the cards board and the footer

### Changed

- The Capture card's Auto-connect control is JupyterLab's standard switch (`jp-switch`, role `switch`), drawn by the theme, in place of the extension-drawn track and thumb
- The switch carries the accessible name "Auto-connect on startup" from construction and stays disabled until the setting binds
- The README and the acceptance criteria describe the page header, the scrolling body, the state colours and the standard switch

### Fixed

- The blank band between the tab bar and the page content is gone; the header starts at the tab's top edge
- The dark-theme red uses Material red-200, which clears WCAG AA on the installed Galaxa dark themes, where the theme error step reached only 3.98:1 on the steel background

## [1.0.49] - 2026-11-26

### Added

- The status-bar gear opens or focuses one Audio Settings main-area tab, replacing the popup; the tab lays four cards in a responsive board: Audio system (live state), Capture (the Auto-connect on startup switch), Status bar (the pill's items) and Panel cards (the empty state while no extension card exists)
- Extension cards from the AudioSettings extension point appear as board tiles in rank order, after the Audio system, Capture and Status bar cards

### Changed

- The gear no longer opens a popup; closing the tab disposes it, and the tab goes with the status item
- The Audio system card follows the capture state and the 2 s player poll through VoiceStatus.summaryChanged
- The README and the acceptance criteria describe the tab; the tab carries its own close control

### Fixed

- Closing the tab now disposes it instead of leaving a detached widget, so a later gear click opens a fresh tab
- The Capture switch stays disabled until its setting binds, and the Status bar card shows No items when settings are unavailable
- The live summary writes only when a value changes, keeping the FIFO path selectable through the poll; the board track shrinks with a narrow main area

## [1.0.43] - 2026-11-25

### Added

- `jupyterlab_audio status` - one read-only report of the installed distribution, the required software, the runtime dir, both FIFOs, the daemon, the `voicein` source and `voiceout` sink with their defaults, `default-server` in `client.conf` and `AUDIODRIVER`; `--json` prints the same report; exit 0 only when every row is present
- Each missing package (pulseaudio, pulseaudio-utils, sox, libsox-fmt-pulse) prints an example apt command and an example conda command, with the statement that conda-forge SoX lacks the PulseAudio driver

### Changed

- The shipped agent skill names `jupyterlab_audio status` for a no-sound check and says the commands relay drives the microphone while playback goes through the CLI player
- The status report, its help, the README and the enable guide teach the command; the Galata test server carries the image page config into its scratch app settings dir before disabling the dictation frontend

### Fixed

- `status` pins `PULSE_SERVER` on its own probes, so a client config that enables autospawn cannot start a daemon during a read-only report; `validate` keeps its behaviour
- Two player-discovery branches gain tests: several matching records are refused, and an environment base with no matching record sends no token

## [1.0.42] - 2026-11-25

### Added

- `jupyterlab_audio player` commands - play (queue) and `--now` (mixed), pause, resume, stop, clear and status `--json` - post to the authenticated player route with server URL and token discovery, so an agent plays, queues and mixes sounds from a shell without the commands relay
- The status pill's gear opens a settings panel with a read-only Audio card; another extension adds its own card through the `AudioSettings` toolbar factory and a `jupyter.lab.toolbars` schema entry

### Changed

- The shipped agent skill teaches the `jupyterlab_audio player` path first, with a two-file queue-and-mix example, the root-relative path rule and the open-tab audibility condition; the commands relay is narrowed to `audio:enable` and `audio:disable`, and `paplay` is a fallback outside the queue and controls
- README, the enable guide and the player design doc name the CLI player as the terminal path and keep the relay for the microphone
- The status pill's slot items render flat, the pill margin gives 8 px each side, and the live microphone and lamp green is one CSS custom property, `--jp-Audio-live-color`, in both themes
- The player's queue and mixing gain a real-engine two-file test, and the Galata test server writes its FIFOs under the sandbox `/tmp` and disables the dictation frontend so the suite runs against an audio-only lab

## [1.0.5] - 2026-11-15

### Changed

- Run the player's play call off the server event loop
- Remove the pulse fixture directory where trash-put is missing
- Install PulseAudio for the player tests and ignore the PayPal link

### Fixed

- Keep the status poll out of server activity and report a non-JSON player error

## [1.0.2] - 2026-11-12

### Changed

- Maintenance re-release of 1.0.1 with no functional changes (version bump only)

## [1.0.1] - 2026-11-12

### Fixed

- The shipped agent skill claimed the Commands Executor default already lists the `audio:*` ids; it lists the retired `voice-capture:*` ids, so the skill now says to add the new ids when a call exits 4
- The enable guide checks the server extension with `grep jupyterlab_audio_extension` and describes the streaming icon as the active-lamp green

## [1.0.0] - 2026-11-12

### Added

- README section "Upgrade from 1.1.8": uninstall the old distribution, install the renamed one, restart the server, hard-reload open tabs, re-enable Auto-connect and replace `voice-capture:enable/disable/player` in the Commands Executor allowlist with `audio:enable/disable/player`
- A saved `c.VoiceCapture.sink_path` resolves after the rename with the new key winning, `make install` removes the 1.1.8 distribution first, and a reload closes a stale 1.1.8 load's connections, sink, speaker and player and removes its route prefix

### Changed

- Renamed the extension to `jupyterlab_audio_extension`: the distribution and module, the CLI `jupyterlab_audio`, the labextension `@stellarshenson/jupyterlab-audio-extension`, the command ids `audio:player`, `audio:enable` and `audio:disable`, the route prefix `jupyterlab-audio-extension`, the CSS `jp-Audio-*` classes, the settings ids, the agent skill and every document
- The status bar pill reads as a block: a 50 percent mix of the theme's layout colours with visible dividers, and its 1 px gap keeps the control targets 25 px apart
- The streaming microphone and the active lamp share one muted green per theme, `#6dbd81` in the dark theme and `#347443` in the light theme
- The shut-down state crosses all three icons with a chip-coloured cutout

## [1.1.8] - 2026-11-11

### Changed

- The status bar pill is 20 px high with a 4 px radius, its controls 22 px wide with 15 px icons and 11 px dividers, and the hollow lamp ring 1 px; a 1 px pill gap keeps adjacent control target centres 25 px apart

### Fixed

- The lamp tooltip reported the voice-capture state; it now states the audio-system state - ready, in use, shut down or unavailable - in plain words, with no path, FIFO or command

## [1.1.7] - 2026-11-11

### Added

- The player status reports `sink.state` as `ready`, `off` or `missing`; `jupyterlab_voice_capture stop` records the deliberate shutdown beside the FIFO and `start` clears it only after the daemon, source and sink load

### Changed

- The status bar pill leads with one 6 px audio-system lamp before the microphone, replacing the amber dot on the play control: a hollow ring after a deliberate shutdown, filled grey when initialised and idle, muted green while the microphone streams or a file plays, and an amber blink for 30 seconds on a broken sink that then settles to the hollow ring with both player controls disabled
- The play tooltip keeps `Audio output is unavailable` and adds `Audio output is shut down`, in plain words with no path, FIFO or command
- README and the player design document describe the lamp and the three-state sink contract

### Fixed

- `stop` records the audio as shut down when the daemon is already down and after a successful kill, while a failed kill records nothing; the foreground start's Ctrl-C records it too
- The light-theme lamp colours clear 3:1 non-text contrast on the shipped light status bars

## [1.1.6] - 2026-11-11

### Changed

- The broken audio sink shows as a 6 px amber dot at the top-right of the play control, blinking for 30 seconds and then disappearing with both controls disabled; the pill keeps its border and the play glyph keeps its normal colour
- The play tooltip says `Audio output is unavailable` in plain words, with no file path, FIFO or command
- The streaming microphone shows the enabled colour alone, with no glow or pulse animation

## [1.1.5] - 2026-11-11

### Added

- The microphone, the play/stop control and the pause control share one status bar pill with 7 px corners and hairline dividers between the segments
- The sink error blink ends after 30 seconds: the play control stops blinking and reads disabled, with the reason left in its tooltip; a healthy status ends the episode, so a later break blinks again

### Changed

- No background tint in any state: an enabled control is shown by its glyph colour alone, and the microphone lights in the same colour as the player controls

## [1.1.4] - 2026-11-11

### Added

- Status bar playback controls beside the microphone icon: a play/stop control and a pause control, enabled while a file plays, where the first shows stop and stops, the second pauses, and while paused the first shows play and resumes; with nothing playing both are disabled and greyed, each with a 24x24 hit box
- The player status reports whether the audio sink is functional (`sink` with `ok` and `reason`), and the play control blinks in the warning colour with the reason in its tooltip when the speaker FIFO is missing

### Changed

- The microphone status control shows no text; its state word appears only in the tooltip

### Fixed

- The player state reports `paused` only when a record is paused and none is playing, so the controls no longer show Resume with Pause disabled during playback

## [1.1.3] - 2026-11-10

### Added

- `voice-capture:player` drives a server-side player from one command: `play` with a path relative to the Jupyter root queues a file and starts it when nothing plays, `mode: "now"` starts it at once mixed with what plays, `pause`, `resume`, `stop`, `clear` and `status` control and report it, and a path outside the root, a missing file or an unknown action is refused with the reason
- The speaker path: a server thread reads `speaker.fifo` (48 kHz stereo s16le) and every open JupyterLab tab plays it through an AudioWorklet, so a program that plays to the default PulseAudio sink is heard in the browser
- Agent skill at `.agents/skills/jupyterlab-voice-capture-extension`, installed by `pip` to `share/jupyter/agents/skills/`
- Palette entry **Stop All Audio** in category **Voice Capture** runs the player with `{"action": "stop"}`

### Changed

- The player replaces `voice-capture:play-file` and `voice-capture:stop-playback`
- The README documents the speaker chain, the player and the two commands

### Fixed

- `voice-capture:enable` rejects after the 10 s connect bound when the microphone permission prompt stays unanswered, so the commands relay is not blocked by a pending request

## [1.0.18] - 2026-10-31

### Changed

- Require Python 3.12

## [1.0.17] - 2026-10-31

### Changed

- Apply the template files and packages the upgrade left out

## [1.0.15] - 2026-10-31

### Changed

- Upgrade to extension template v4.6.5 and Makefile 1.46

### Fixed

- Take the scoped @stellarshenson/jupyterlab-voice-capture-extension npm name

## [1.0.13] - 2026-09-28

### Added

- Galata functional test suite (`ui-tests/tests/voice_capture.spec.ts`): a real JupyterLab and Chromium with a fake microphone, with a FIFO reader standing in for PulseAudio, covering capture on and off, the 16 kHz mono s16le wire format, error handling, reconnect, tab close, tab takeover and main-thread cost
- Acceptance-criteria and defect trackers in `docs/` (`acc-crit-voice-capture.md`, `defects-voice-capture.md`)

### Changed

- `jupyterlab_voice_capture start` loads a `voicedrain` null sink and a loopback from `voicein`, so PulseAudio keeps reading the FIFO while nothing records
- `jupyterlab_voice_capture start` removes a leftover FIFO before loading the pipe-source and exits 1 when the `voicein` source did not load
- The endpoint-unreachable error says that capture keeps retrying with the microphone on and that a click stops it

### Fixed

- A recording could start with old audio: up to 2 s left in the pipe while nothing recorded, and up to 5 s queued in the server while no reader was attached
- A second click while the microphone permission prompt was open left the microphone running after the prompt was granted
- A tab replaced by another tab took the stream back; the server now closes the replaced connection with code 4001 and that tab turns capture off
- The server stopped writing to the FIFO for good after its reader went away once
- A regular file placed at the sink path after startup received the audio

## [1.0.10] - 2026-09-28

### Changed

- A click on the status-bar icon in the Error state (blinking) always disconnects and returns the control to Disconnected; previously the permission, microphone and secure-context errors started capture again on click
- Makefile updated to the shared version 1.43: `make test` also runs pytest, `make publish` runs the tests before the version moves, and `make install` installs missing `node_modules`

## [1.0.8] - 2026-06-09

### Changed

- Maintenance re-release of 1.0.7 with no functional changes (version bump only)

## [1.0.7] - 2026-06-09

### Changed

- Default sink path moved to a lab-owned subfolder `/run/voice/pulseaudio.fifo` (was flat `/run/pulseaudio.fifo`); `install` provisions that dir owned by the Jupyter-server user
- FIFO creation flipped to the reader: `module-pipe-source` creates the FIFO (it refuses a pre-existing one), and the server `FifoSink` now only attaches as writer and waits - it never creates the FIFO
- Operator CLI console script renamed `jupyterlab_voice_capture_extension` → `jupyterlab_voice_capture`
- `validate` marks the `voicein` source connected only when its FIFO exists and is a real FIFO

### Fixed

- Claude Code `/voice` could not enable - the flat `/run` sink was uncreatable by the userspace daemon (runs as a non-root user, `/run` is root-owned) and `module-pipe-source` aborted with "Module initialization failed" on the FIFO the server pre-created at boot

## [1.0.6] - 2026-06-09

### Added

- Settings menu icon - the Voice Capture entry in Settings now shows the microphone icon (`jupyter.lab.setting-icon`)
- `install` now writes the `c.VoiceCapture.sink_path` line into `~/.jupyter/jupyter_server_config.py` when it is absent

### Changed

- `install` no longer starts the PulseAudio daemon - it installs, provisions, and writes config, then advises `start -d`; daemon lifecycle is owned by `start`/`stop`
- Default sink path is now a flat `/run/pulseaudio.fifo` everywhere (CLI default and the extension's `c.VoiceCapture.sink_path` default), replacing `/run/voice/voice.fifo` and `/tmp/voice.fifo`
- Runtime-dir provisioning is guarded so the default `/run` parent is never chowned

## [1.0.4] - 2026-06-09

### Added

- Conservative status colour in operator CLI output - green OK, red missing, yellow warning - shown only on a capable interactive terminal (honours `NO_COLOR`, `TERM=dumb`)
- `validate --json` emits a machine-readable component report (no colour), keeping the 0/1 exit code

### Changed

- Operator CLI `install` is now apt-only; conda support removed because the conda-forge `sox` build ships without the pulseaudio I/O driver and would shadow a pulse-capable system sox
- `install` falls back to printing what to install by other means when apt is absent or fails
- `docs/jupyterlab-enable-claude-voice.md` simplified to the apt-only flow with a "What install does" section

<!-- <END NEW CHANGELOG ENTRY> -->
