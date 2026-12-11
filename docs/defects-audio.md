# Defects - jupyterlab_audio_extension

Defects found in the audio extension, its operator CLI and its tests. The criteria they break are in `acc-crit-audio.md`.

- log: 2026-11-06T16:30:02Z @kj coded 8 item(s) from def-codes.map

## Authors

- `@kj` Konrad Jelen

## Test suite `TEST`

Automated tests and the state they leave behind

- [x] `DEF-TEST-1-LEFTOVER-TONE` **Round-trip test leaves tone in the FIFO** - MAJOR; test_round_trip_fifo_to_recorder writes 3 s of tone but rec reads 1 s; the rest stays in /run/voice/pulseaudio.fifo, builds up over runs until the 64 KB pipe is full, then the sox writer blocks and the test fails; the leftover tone plays at the start of the next /voice recording
  - evidence: round-trip test passed 3 runs in a row on 1.0.11 with 0 bytes left in the FIFO after each (FIONREAD); make test 21 pytest green
  - related: ACC-BRIDGE-10-VERBATIM - the round trip this test proves
  - repro: run test_round_trip_fifo_to_recorder repeatedly against the live daemon; FIONREAD on the FIFO grows per pass (9984 bytes after one); at 65536 the test raises TimeoutExpired
  - test-tags: INTEGRATION
  - root-cause: 2026-09-28T08:55:28Z @kj PulseAudio 16.1 module-pipe-source did not read the pipe while voicein was IDLE (observed: sox blocked 38 s, 65536 bytes buffered); sox blocked in write() did not exit on SIGTERM within 5 s
  - log: 2026-09-28T08:55:28Z @kj added
  - log: 2026-09-28T09:16:28Z @kj closed: fixed: test drains the FIFO before and after, stops sox with SIGKILL
  - log: 2026-11-06T16:30:02Z @kj coded LEFTOVER-TONE
- [x] `DEF-TEST-9-TONE-LEAK` **Galata test tone can play in the live lab tab** - MEDIUM; a local Galata run without PULSE_SERVER would play the speaker specs' 440 Hz tone in the open lab tab once the live daemon has voiceout as default sink; cause: Chromium follows /etc/pulse/client.conf to unix:/tmp/pulse-lab/native; not yet observed; `ui-tests/playwright.config.js`
  - evidence: whole Galata suite 32 passed, 2 skipped, 0 failed with --repeat-each 2, PULSE_SERVER at a daemon whose default sink is voiceout: no Chromium client in 188 polls, voiceout SUSPENDED in all; G1/G2 green 2 of 2: context running, analyser peak above 0.25; real-chain spec 1 passed; headed Chromium with the flag: no stream, analyser 0.5
  - root-cause: 2026-11-06T17:24:33Z @kj Chromium opens a PulseAudio stream on the daemon client.conf names; Playwright 1.64.1 adds --mute-audio only to headless launches, so a headed run (--headed, --debug, --ui) plays the tone; --mute-audio still opens a silent stream
  - test-tags: MANUAL
  - repro: after start -d on the live daemon, run the speaker specs in ui-tests without PULSE_SERVER; listen in the lab tab
  - log: 2026-11-06T16:30:50Z @kj added
  - log: 2026-11-06T16:30:50Z @kj reported by the e2e stage of workflow wf_6630f963-0d6: Chromium joined the daemon named by PULSE_SERVER (sink-input float32le 2ch 44100Hz); its run.sh refuses to run without PULSE_SERVER, the repo suite does not
  - log: 2026-11-06T16:30:54Z @kj edited test-tags added "MANUAL"
  - log: 2026-11-06T17:24:33Z @kj reproduced: headed Chromium 1248 without a flag sent the 440 Hz tone to an isolated daemon's null sink, monitor peak 16389
  - log: 2026-11-06T17:24:33Z @kj attempted --mute-audio: Chromium still opened a PulseAudio stream, carrying silence; --disable-audio-output opens none
  - log: 2026-11-06T17:24:37Z @kj closed: fixed: ui-tests/playwright.config.js launches Chromium with --disable-audio-output, workflow wf_0257093c-14b; reason: names three runs with their counts
- [x] `DEF-TEST-13-SERVER-START` **Galata test server misses its start limit on a loaded host** - MINOR; the Galata run ends 'Timed out waiting 120000ms from config.webServer' before any test; cause: nb_conda_kernels runs 'conda info --json' while the test server loads, 18-58 s at load average 77-84; `ui-tests/playwright.config.js`
  - evidence: Galata whole suite with the repo config, no --config, --repeat-each 2, at load average 103: 38 passed, 2 skipped, 0 failed, 3.3 min; before the fix 4 runs in a row ended 'Timed out waiting 120000ms from config.webServer'
  - repro: at load average near 80, run the Galata suite with the repo config
  - test-tags: MANUAL
  - log: 2026-11-06T21:09:55Z @kj added
  - log: 2026-11-06T21:09:55Z @kj reported by the build-autoplay stage of workflow tmp/workflows/autoplay: 4 runs in a row timed out; a copy of the config with webServer.timeout 360 s ran the suite; not fixed: outside the orders
  - log: 2026-11-06T21:42:48Z @kj closed: fixed: F5 of workflow tmp/workflows/fixes, webServer.timeout 360 * 1000 in ui-tests/playwright.config.js
- [x] `DEF-TEST-21-CI-PULSE` **Build job fails: runner has no PulseAudio** - MEDIUM; Build red on main since 16130b3: 3 pytest errors 'PulseAudio is not installed and PULSE_SERVER names no isolated daemon'; cause: the build job installs no pulseaudio, the paplay tests need one; fix: apt-get install pulseaudio pulseaudio-utils before pytest; `.github/workflows/build.yml`
  - evidence: Build run 43402506875 green at 1babdc7 on 2026-11-13; the paplay tests ran on the runner's isolated daemon
  - repro: push to main, read job Build / build, step Build the extension
  - test-tags: INTEGRATION
  - root-cause: 2026-11-13T09:29:32Z @kj the _pulse_daemon fixture fails, by design, where pulseaudio or pactl is missing; ubuntu-latest ships neither and build.yml installed neither
  - log: 2026-11-13T09:29:32Z @kj added
  - log: 2026-11-13T09:41:17Z @kj closed
- [x] `DEF-TEST-22-PAYPAL-LINK` **Check Links fails on the PayPal donate badge** - MINOR; job Check Links fails on the README PayPal donate link with 403; cause: paypal.com refuses the GitHub runner; fix: https://www.paypal.com/.* added to ignore_links; `.github/workflows/build.yml`
  - evidence: job Check Links green in Build run 43402506875 at 1babdc7 on 2026-11-13
  - repro: push to main, read job Build / Check Links
  - test-tags: INTEGRATION
  - root-cause: 2026-11-13T09:29:32Z @kj paypal.com answers 403 to the link checker on a GitHub runner; the link works in a browser
  - log: 2026-11-13T09:29:32Z @kj added
  - log: 2026-11-13T09:41:17Z @kj closed
- [x] `DEF-TEST-23-TRASH-PUT` **Pulse fixture teardown needs trash-put** - MINOR; where trash-cli is not installed the _pulse_daemon teardown raises FileNotFoundError: 'trash-put' and the last test using it reports an error; cause: teardown runs trash-put unconditionally; fix: rmtree of the fixture's own temp dir when trash-put is missing; `jupyterlab_audio_extension/tests/conftest.py`
  - evidence: Build run 43402506875 green at 1babdc7 on a runner without trash-cli; pytest 98 passed locally with trash-put present
  - repro: run pytest on a machine with pulseaudio and without trash-cli
  - test-tags: UNIT
  - root-cause: 2026-11-13T09:34:33Z @kj the fixture removes its mkdtemp directory with the lab-only trash-put command and has no path for a machine without it
  - log: 2026-11-13T09:34:33Z @kj added
  - log: 2026-11-13T09:41:17Z @kj closed
- [x] `DEF-TEST-28-LIVE-BRIDGE` **make test drives the live audio bridge and unlinks its FIFO** - MAJOR; pytest test_pulse_integration writes cli.DEFAULT_SINK_PATH under /run/voice and calls _guardian_tick, which unlinks the live pulseaudio.fifo and loads/unloads voicein; make test therefore breaks the running bridge. The test must use the isolated pulse_server fixture and a temp sink.
  - evidence: test_pulse_integration 3 passed on the isolated fixture; /run/voice inode/size/mtime unchanged; full make test 194 pytest and 95 jest passed with the live bridge untouched
  - repro: run make test on the lab with the bridge up; /run/voice/pulseaudio.fifo is unlinked and voicein is toggled
  - test-tags: UNIT, INTEGRATION
  - root-cause: 2026-12-02T09:29:03Z @kj the lifecycle helpers use cli.DEFAULT_SINK_PATH instead of the fixture's temp sink
  - log: 2026-12-02T09:29:03Z @kj added
  - log: 2026-12-02T11:17:44Z @kj closed: fixed: test_pulse_integration drives the pulse_server fixture and a temp sink
- [x] `DEF-TEST-35-RATE-DIVISION` **Stream test never checks the per-second rate division** - MINOR; the debug stream test scripts every reader interval as exactly 1.0 s (test_routes.py:863), so bytes equal rate in every asserted sample and a rate computed without the division still passes
  - evidence: the stream test uses unequal scripted intervals 0, 1, 2, 3.5, 4.5 s and expects 90667 B/s over 1.5 s; pytest 254 passed; review r3 SHIP
  - root-cause: 2026-12-08T11:25:32Z @kj the test scripts every reader interval as exactly 1.0 s, so bytes equal rate in each sample and a rate without the division still passes
  - test-tags: UNIT
  - repro: replace round((total - read) / (now - then)) with total - read in routes.py; the stream test still passes
  - log: 2026-12-07T20:52:56Z @kj added
  - log: 2026-12-07T20:53:06Z @kj edited test-tags added "UNIT"
  - log: 2026-12-08T11:25:38Z @kj closed
- [x] `DEF-TEST-38-FIFOREADER-ERROR` **FifoReader's exit-before-ready message names an empty cause** - MINOR; the FifoReader close rejection reads `fifo_reader.py exited before ready: ` with an empty cause; cause `_error` lost its only writer when the error handler changed to reject; fix delete the field, the `last()` check and the interpolation; `ui-tests/tests/audio_capture.spec.ts`
  - evidence: targeted Galata tests/audio_capture.spec.ts exit 0, 20 passed 2 skipped 0 failed 0 flaky; jlpm lint:check exit 0; the close rejection reads exactly 'fifo_reader.py exited before ready' at audio_capture.spec.ts:119-121
  - repro: make FifoReader's child exit before its ready line; the close rejection ends at 'ready: ' with no cause
  - test-tags: FUNCTIONAL
  - root-cause: 2026-12-08T14:43:11Z @kj the error handler now rejects instead of writing `_error`; the field, the `last()` throw and the message interpolation kept reading a value no code assigns (audio_capture.spec.ts:121,144-145,195)
  - log: 2026-12-08T14:43:11Z @kj added
  - log: 2026-12-08T14:46:44Z @kj closed: fixed: the dead field and check are deleted; the rejection names only the exit-before-ready fault
- [x] `DEF-TEST-39-GUARDIAN-NAMES` **Two guardian test names claim a 0.7 s bound the bodies do not measure** - MINOR; `test_deleting_the_heartbeat_unloads_voicein_within_0_7_s` and `test_stale_heartbeat_unloads_within_0_7_s` claim a 0.7 s bound their bodies do not measure; cause the tests now assert one synchronous `_guardian_tick`; fix rename both without the bound; `jupyterlab_audio_extension/tests/test_source_guardian.py`
  - evidence: make test exit 0: pytest 255 passed including test_deleting_the_heartbeat_unloads_voicein and test_stale_heartbeat_unloads_voicein; renamed at test_source_guardian.py:288 and :301
  - repro: read the two test names; neither body times the unload
  - test-tags: INTEGRATION
  - root-cause: 2026-12-08T14:43:12Z @kj the event sweep replaced the bounded wait with one synchronous `_guardian_tick` (test_source_guardian.py:288-309); only the names claim 0.7 s
  - log: 2026-12-08T14:43:12Z @kj added
  - log: 2026-12-08T14:46:45Z @kj closed: fixed: both tests renamed without the 0.7 s claim; no timer added
- [x] `DEF-TEST-40-G7-FLAG` **G7's post-2 s re-check passes when a tab stopped playing** - MINOR; G7's post-2 s re-check passes when a tab stopped playing; cause `tapSpeaker` sets `spk.playing` only on a true report, so an underrun `playing:false` never clears it; fix set the flag from every report, keep the waiter resolve under the true branch; `ui-tests/tests/audio_capture.spec.ts`
  - evidence: targeted Galata tests/audio_capture.spec.ts exit 0, 20 passed 2 skipped 0 failed 0 flaky, G7 green; tapSpeaker sets playing from every report at audio_capture.spec.ts:495; lint:check exit 0
  - repro: run G7, stop the first tab's feed after the second opens; the post-2 s wait still passes
  - test-tags: FUNCTIONAL
  - root-cause: 2026-12-08T14:43:14Z @kj `tapSpeaker` port listener set `spk.playing` only on a true report (audio_capture.spec.ts:500); a `playing:false` underrun report was ignored, so `awaitSpeakerPlaying` reported a stale start
  - log: 2026-12-08T14:43:14Z @kj added
  - log: 2026-12-08T14:46:45Z @kj closed: fixed: the playing flag follows every report, so an underrun clears it
  - log: 2026-12-08T14:53:30Z @kj edited evidence "targeted Galata tests/audio_capture.spec.ts exit 0, 20 passed 2 skipped 0 failed 0 flaky, G7 green; tapSpeaker sets playing from every report at audio_capture.spec.ts:499; lint:check exit 0" -> "targeted Galata tests/audio_capture.spec.ts exit 0, 20 passed 2 skipped 0 failed 0 flaky, G7 green; tapSpeaker sets playing from every report at audio_capture.spec.ts:495; lint:check exit 0"

## Server bridge `BRIDGE`

Server websocket handler and the FIFO sink

- [x] `DEF-BRIDGE-2-READER-GONE` **Sink stops writing after the FIFO reader goes away once** - MAJOR; after the FIFO reader closes once (PulseAudio restart, jupyterlab_audio stop/start), no audio reaches the FIFO again until Jupyter restarts, while the control still shows Connected; `jupyterlab_audio_extension/sink.py`
  - evidence: test_new_reader_gets_audio_after_the_old_one_left green; functional suite 8/8 on 1.0.11, each spec with a new FIFO reader
  - related: ACC-BRIDGE-11-NO-READER - a later reader must get live audio
  - repro: stream into the FIFO, stop and restart the reader, stream again; the new reader gets 0 bytes and the server log shows BrokenPipeError: [Errno 32] Broken pipe
  - test-tags: INTEGRATION, FUNCTIONAL
  - root-cause: 2026-11-11T23:47:42Z @kj \_write_frame re-raises BrokenPipeError and \_run has try/finally with no except, so the error ends the audio-fifo-writer thread; nothing drains the queue after that
  - log: 2026-09-28T09:06:06Z @kj added
  - log: 2026-09-28T09:16:29Z @kj closed: fixed: \_run catches BrokenPipeError and other OSError and reopens the FIFO
  - log: 2026-11-06T16:30:02Z @kj coded READER-GONE
  - log: 2026-11-11T23:47:42Z @kj amended text "after the FIFO reader closes once (PulseAudio restart, jupyterlab_voice_capture stop/start), no audio reaches the FIFO again until Jupyter restarts, while the control still shows Connected; `jupyterlab_voice_capture_extension/sink.py`" -> "after the FIFO reader closes once (PulseAudio restart, jupyterlab_audio stop/start), no audio reaches the FIFO again until Jupyter restarts, while the control still shows Connected; `jupyterlab_audio_extension/sink.py`"; reason: module and CLI renamed
  - log: 2026-11-11T23:47:42Z @kj root-cause updated "2026-09-28T09:06:06Z @kj \_write_frame re-raises BrokenPipeError and \_run has try/finally with no except, so the error ends the voice-capture-fifo-writer thread; nothing drains the queue after that" -> "\_write_frame re-raises BrokenPipeError and \_run has try/finally with no except, so the error ends the audio-fifo-writer thread; nothing drains the queue after that"; reason: thread name renamed from voice-capture-fifo-writer to audio-fifo-writer
- [x] `DEF-BRIDGE-4-REGULAR-FILE` **Audio written into a regular file at the sink path** - MAJOR; a regular file that appears at the sink path after the server started receives the microphone audio, growing without limit; `jupyterlab_audio_extension/sink.py`
  - evidence: test_regular_file_at_sink_path_is_never_written green: file stays 0 bytes (6400 before the fix)
  - related: ACC-BRIDGE-13-NO-DISK - audio never written to a regular file
  - repro: start the server with no FIFO, create a regular file at the sink path, stream; the file grows (6400 bytes after 10 frames)
  - test-tags: INTEGRATION
  - root-cause: 2026-09-28T09:08:33Z @kj \_guard_path runs only in start(); \_open_fifo opens whatever is at the path with O_WRONLY and never checks that it is a FIFO
  - log: 2026-09-28T09:08:33Z @kj added
  - log: 2026-09-28T09:16:29Z @kj closed: fixed: \_open_fifo fstats the opened path and refuses a non-FIFO
  - log: 2026-11-06T16:30:02Z @kj coded REGULAR-FILE
  - log: 2026-11-11T23:47:46Z @kj amended text "a regular file that appears at the sink path after the server started receives the microphone audio, growing without limit; `jupyterlab_voice_capture_extension/sink.py`" -> "a regular file that appears at the sink path after the server started receives the microphone audio, growing without limit; `jupyterlab_audio_extension/sink.py`"; reason: module renamed
- [x] `DEF-BRIDGE-7-STALE-SPEECH` **Old speech plays at the start of the next /voice recording** - MAJOR; while capture is on and nothing records, the FIFO fills with up to 64 KB (2 s) of audio that PulseAudio reads first when /voice starts recording, so the recording opens with stale speech; `jupyterlab_audio_extension/cli.py`
  - evidence: isolated PulseAudio 16.1 with the drain: 0 bytes waiting after 250 idle frames, a recorder attached at frame 250 first got frame 251, 0 of 250 frames dropped over ten 500 ms stalls, 0.4% CPU; test_start_keeps_voicein_reading_through_a_drain green
  - repro: turn capture on, speak, wait a minute, start /voice; the first 2 s carry the earlier speech
  - test-tags: UNIT
  - root-cause: 2026-09-28T09:55:14Z @kj module-pipe-source does not read the FIFO while voicein is IDLE; the default 64 KB pipe capacity bounds how much old audio waits in it
  - log: 2026-09-28T09:55:14Z @kj added
  - log: 2026-09-28T10:21:11Z @kj closed: fixed: start sets the FIFO capacity to 8192 bytes (256 ms) with F_SETPIPE_SZ
  - log: 2026-09-28T11:03:17Z @kj attempted: 8192-byte pipe cap with F_SETPIPE_SZ - reverted in review round 2; it dropped 95-100 of 250 frames after a 500 ms stall while recording (isolated PulseAudio 16.1)
  - log: 2026-09-28T11:03:17Z @kj fixed: start loads a voicedrain null sink and a loopback from voicein, so the pipe-source keeps reading while nothing records
  - log: 2026-09-28T11:03:17Z @kj edited evidence "test_start_shrinks_the_fifo_buffer green: a pipe held open read-write accepts at most 8192 bytes after start (65536 before); scratch FIFO measured 7680 bytes accepted" -> "isolated PulseAudio 16.1 with the drain: 0 bytes waiting after 250 idle frames, a recorder attached at frame 250 first got frame 251, 0 of 250 frames dropped over ten 500 ms stalls, 0.4% CPU; test_start_keeps_voicein_reading_through_a_drain green"
  - log: 2026-11-06T16:30:02Z @kj coded STALE-SPEECH
  - log: 2026-11-11T23:47:46Z @kj amended text "while capture is on and nothing records, the FIFO fills with up to 64 KB (2 s) of audio that PulseAudio reads first when /voice starts recording, so the recording opens with stale speech; `jupyterlab_voice_capture_extension/cli.py`" -> "while capture is on and nothing records, the FIFO fills with up to 64 KB (2 s) of audio that PulseAudio reads first when /voice starts recording, so the recording opens with stale speech; `jupyterlab_audio_extension/cli.py`"; reason: module renamed
- [x] `DEF-BRIDGE-8-OLD-AUDIO` **Reader gets audio from before it attached** - MEDIUM; frames that arrive while no reader holds the FIFO stay in the sink queue (up to 256 frames, 5 s) and are written to the next reader however much later it attaches; found by Galata A1 after D4 in a --repeat-each run; `jupyterlab_audio_extension/sink.py`
  - evidence: test_reader_never_gets_audio_from_before_it_attached red before the fix, green after; pytest 22/22 three runs; Galata --repeat-each 2 18/18 incl. A1 after D4
  - repro: stream with no FIFO, create the FIFO 0.6 s later and read: the old frames arrive before the live ones
  - test-tags: INTEGRATION, FUNCTIONAL
  - root-cause: 2026-09-28T11:59:26Z @kj FifoSink.\_open_fifo waits for a reader without touching the queue, so \_drain first writes every frame queued during the wait
  - log: 2026-09-28T11:59:26Z @kj added
  - log: 2026-09-28T12:05:43Z @kj closed: fixed: \_open_fifo discards the queue on every poll while no reader is attached
  - log: 2026-11-06T16:30:02Z @kj coded OLD-AUDIO
  - log: 2026-11-11T23:47:46Z @kj amended text "frames that arrive while no reader holds the FIFO stay in the sink queue (up to 256 frames, 5 s) and are written to the next reader however much later it attaches; found by Galata A1 after D4 in a --repeat-each run; `jupyterlab_voice_capture_extension/sink.py`" -> "frames that arrive while no reader holds the FIFO stay in the sink queue (up to 256 frames, 5 s) and are written to the next reader however much later it attaches; found by Galata A1 after D4 in a --repeat-each run; `jupyterlab_audio_extension/sink.py`"; reason: module renamed
- [x] `DEF-BRIDGE-32-CAPTURE-WRITER` **Second server opens the live capture FIFO** - MINOR; every /opt/conda server loads the server half with the live default sink, so another project's test server holds a write fd on /run/voice/pulseaudio.fifo and its /stream sets the capturing marker; harm needs its test tab to stream a microphone, never logged; owner chose the speaker fix first
  - evidence: one server holds the capture FIFO under `.capture.lock`; a refused server answers `/stream` with 409, never opens the FIFO and never writes the marker; deterministic sibling test; review r3 SHIP; pytest 254, Galata 50 passed
  - root-cause: 2026-12-08T11:25:31Z @kj every /opt/conda server loads the server half with the live default sink, so any test server can open the capture FIFO and set its marker; no lock guarded the capture writer
  - test-tags: UNIT
  - repro: start a Galata server of another project while the live lab runs; /proc/<pid>/fd of that server links /run/voice/pulseaudio.fifo
  - log: 2026-12-07T15:17:43Z @kj added
  - log: 2026-12-07T20:50:38Z @kj owner 2026-12-07: include in the hardening campaign; fix like the speaker side, one server holds the capture FIFO under a lock beside it, a refused server never opens it
  - log: 2026-12-07T20:53:06Z @kj edited test-tags added "UNIT"
  - log: 2026-12-08T11:25:38Z @kj closed

## Lifecycle `LIFE`

Reconnect, teardown and concurrent tabs

- [x] `DEF-LIFE-3-TAKE-BACK` **First tab takes the stream back after a second tab takes over** - MAJOR; with capture on in two tabs, the first tab stays or returns to Connected after the second takes over, so both tabs keep taking the stream from each other and their audio alternates in the FIFO; `src/audio-capture.ts`
  - evidence: functional D3 green on 1.0.11: first tab idle, second tab 1 socket over 3 s; jest 'stops without reconnecting when another tab takes over (D3)' green
  - related: ACC-LIFE-16-ONE-PRODUCER - single producer
  - repro: turn capture on in tab 1, then in tab 2; 5 s later tab 1 still shows Connected
  - test-tags: FUNCTIONAL
  - root-cause: 2026-09-28T09:06:07Z @kj the server closes the old producer with code 1000; the frontend onclose does not check the close code, treats it as a dropped connection and reconnects, which takes the stream back
  - log: 2026-09-28T09:06:07Z @kj added
  - log: 2026-09-28T09:16:29Z @kj closed: fixed: server closes a replaced producer with code 4001, the tab disables capture on it
  - log: 2026-11-06T16:30:02Z @kj coded TAKE-BACK
  - log: 2026-11-11T23:47:49Z @kj amended text "with capture on in two tabs, the first tab stays or returns to Connected after the second takes over, so both tabs keep taking the stream from each other and their audio alternates in the FIFO; `src/voice-capture.ts`" -> "with capture on in two tabs, the first tab stays or returns to Connected after the second takes over, so both tabs keep taking the stream from each other and their audio alternates in the FIFO; `src/audio-capture.ts`"; reason: frontend module renamed
- [x] `DEF-LIFE-5-DOUBLE-CLICK` **A second click during Connecting leaves the microphone running** - MAJOR; clicking again while the permission prompt or audio start is pending shows Disconnected, but when getUserMedia resolves the capture pipeline starts anyway and the stream is never released; `src/audio-capture.ts`
  - evidence: jest 'a second click during the permission prompt releases the late stream' green on 1.0.12, red without the fix; jest 19/19; functional 9/9 twice
  - repro: click the mic, click again before granting the permission prompt, grant it; the mic indicator stays on with the control Disconnected
  - test-tags: UNIT
  - root-cause: 2026-09-28T09:55:14Z @kj disable() cannot cancel a pending getUserMedia or \_startAudioGraph, and enable() does not check after its awaits that it still owns the capture
  - log: 2026-09-28T09:55:14Z @kj added
  - log: 2026-09-28T10:21:11Z @kj closed: fixed: enable() takes an epoch token that disable() advances; a stale call stops its late stream and returns
  - log: 2026-11-06T16:30:02Z @kj coded DOUBLE-CLICK
  - log: 2026-11-11T23:47:49Z @kj amended text "clicking again while the permission prompt or audio start is pending shows Disconnected, but when getUserMedia resolves the capture pipeline starts anyway and the stream is never released; `src/voice-capture.ts`" -> "clicking again while the permission prompt or audio start is pending shows Disconnected, but when getUserMedia resolves the capture pipeline starts anyway and the stream is never released; `src/audio-capture.ts`"; reason: frontend module renamed
- [x] `DEF-LIFE-10-FIRST-RELOAD` **Streaming tab stays on 1.0.18 after the first soft reload** - MEDIUM; after the first soft reload from 1.0.18, a streaming tab stays on the 1.0.18 /stream handler, whose sink is closed, so its audio does not reach voicein until the tab reconnects; workaround: reload the tab, which the new speaker frontend needs anyway, or turn capture off and on; `jupyterlab_audio_extension/__init__.py`
  - evidence: pytest test_a_load_after_1_0_18_closes_its_producer_so_the_tab_reconnects green, test_routes 24 passed, full pytest 47 passed; red without the close (TimeoutError) and with code 4001; soft_reload simulated from installed 1.0.18: its /stream socket closed with 1001, a new /stream reaches the FIFO
  - test-tags: INTEGRATION
  - related: ACC-LIFE-42-RECONNECT - holds only for previous loads of this version or later
  - related: ACC-LIFE-44-LIVERELOAD - the live reload is the first one from 1.0.18
  - repro: 1.0.18 loaded, capture on in a tab; soft reload to this version; the tab's frames do not reach the FIFO until it reconnects
  - root-cause: 2026-11-06T18:03:46Z @kj 1.0.18 records its open sockets nowhere in web_app.settings, so _close_load of the new load closes only the 1.0.18 sink
  - log: 2026-11-06T18:03:46Z @kj added
  - log: 2026-11-06T18:03:52Z @kj reported by the build stage of workflow tmp/workflows/reload: soft_reload simulated from installed 1.0.18, the 1.0.18 /stream socket stayed open and its frames did not reach the FIFO; a new connection worked; not fixed: the order limits the 1.0.18 case to closing the sink
  - log: 2026-11-06T18:04:05Z @kj edited test-tags added "MANUAL"
  - log: 2026-11-06T21:09:54Z @kj edited test-tags "MANUAL" -> "INTEGRATION"
  - log: 2026-11-06T21:09:54Z @kj closed: fixed: setup_route_handlers closes the producer a previous handler class keeps in `_active` with code 1001 before it removes that class's rules, workflow tmp/workflows/autoplay; `routes.py`
  - log: 2026-11-11T23:47:52Z @kj amended text "after the first soft reload from 1.0.18, a streaming tab stays on the 1.0.18 /stream handler, whose sink is closed, so its audio does not reach voicein until the tab reconnects; workaround: reload the tab, which the new speaker frontend needs anyway, or turn capture off and on; `jupyterlab_voice_capture_extension/__init__.py`" -> "after the first soft reload from 1.0.18, a streaming tab stays on the 1.0.18 /stream handler, whose sink is closed, so its audio does not reach voicein until the tab reconnects; workaround: reload the tab, which the new speaker frontend needs anyway, or turn capture off and on; `jupyterlab_audio_extension/__init__.py`"; reason: module renamed
- [x] `DEF-LIFE-11-OLD-ROUTES` **Previous load's routes stay registered after a soft reload** - MINOR; after each soft reload the previous load's /stream and /speaker rules stay in the tornado router behind the new ones; they are unreachable but keep the old handler classes and the closed sink in memory, one set per reload; `jupyterlab_audio_extension/__init__.py`
  - evidence: pytest test_a_second_load_removes_the_previous_routes green: only the new load's 2 handler classes stay, 4 without the removal; test_routes 24 passed, full pytest 47 passed; red without the `_remove_previous_routes` call and without rules.remove(rule)
  - test-tags: INTEGRATION
  - related: ACC-LIFE-41-RELOAD - the new code serves the paths, the old rules remain behind it
  - repro: soft reload twice; web_app.default_router.rules holds one host rule per load of this extension, the newest first
  - root-cause: 2026-11-06T18:03:53Z @kj galaxalab_utils soft_reload moves the new rules in front of the old ones and removes none; _close_load closes the old sink and reader but leaves their rules
  - log: 2026-11-06T18:03:53Z @kj added
  - log: 2026-11-06T18:03:53Z @kj reported by the build stage of workflow tmp/workflows/reload ('moved': 1 per reload in the soft_reload report); not fixed: removing the rules was not in the order
  - log: 2026-11-06T18:04:06Z @kj edited test-tags added "MANUAL"
  - log: 2026-11-06T21:09:54Z @kj edited test-tags "MANUAL" -> "INTEGRATION"
  - log: 2026-11-06T21:09:54Z @kj closed: fixed: on load, setup_route_handlers removes the previous load's rules under <base_url>/jupyterlab-voice-capture-extension/ from default_router and wildcard_router, and a host rule left empty, workflow tmp/workflows/autoplay; `routes.py`
  - log: 2026-11-11T23:47:52Z @kj amended text "after each soft reload the previous load's /stream and /speaker rules stay in the tornado router behind the new ones; they are unreachable but keep the old handler classes and the closed sink in memory, one set per reload; `jupyterlab_voice_capture_extension/__init__.py`" -> "after each soft reload the previous load's /stream and /speaker rules stay in the tornado router behind the new ones; they are unreachable but keep the old handler classes and the closed sink in memory, one set per reload; `jupyterlab_audio_extension/__init__.py`"; reason: module renamed
- [x] `DEF-LIFE-19-POLL-ACTIVITY` **Status poll keeps the server counted as active** - MEDIUM; every open tab, hidden ones too, posts player status every 2 s; each post sets api_last_activity, so an idle culler or shutdown_no_activity_timeout never stops the server; cause: poll is an ordinary API request; fix: poll carries no_track_activity; `src/status.ts`
  - evidence: jest status.spec 'asks the player for its status every 2 s': both poll URLs end ?no_track_activity=1, a click still posts the bare route; Jest 64, pytest 98, Galata 21 green on 2026-11-13
  - repro: open one lab tab, leave it; GET /api/status last_activity keeps moving every 2 s
  - test-tags: UNIT
  - root-cause: 2026-11-13T09:19:22Z @kj APIHandler.finish sets api_last_activity on every authenticated request without no_track_activity; the 2 s status poll of VoiceStatus is such a request
  - log: 2026-11-13T09:19:22Z @kj added
  - log: 2026-11-13T09:23:24Z @kj closed

## Operator CLI `CLI`

jupyterlab_audio install, start, stop and validate

- log: 2026-11-11T23:47:55Z @kj description "jupyterlab_voice_capture install, start, stop and validate" -> "jupyterlab_audio install, start, stop and validate"

- [x] `DEF-CLI-6-LEFTOVER-FIFO` **start fails silently after a container restart** - MAJOR; after a container restart the old FIFO is still at the sink path (/run here is on the overlay root, not tmpfs); start then fails to load voicein because module-pipe-source refuses an existing path, yet exits 0; `jupyterlab_audio_extension/cli.py`
  - evidence: test_start_removes_a_leftover_fifo_before_loading_the_source and test_start_exits_1_when_the_source_did_not_load green, both red without the fix
  - repro: stop the daemon without unloading the source (or restart the container), run jupyterlab_audio start -d; exit 0, pactl shows no voicein
  - test-tags: UNIT
  - root-cause: 2026-09-28T09:55:14Z @kj \_start_pulse_and_source loads module-pipe-source without removing a leftover FIFO, and cmd_start checks only that the daemon runs, not that the source loaded
  - log: 2026-09-28T09:55:14Z @kj added
  - log: 2026-09-28T10:21:11Z @kj closed: fixed: start removes a leftover FIFO before loading module-pipe-source and exits 1 when voicein is not loaded
  - log: 2026-11-06T16:30:02Z @kj coded LEFTOVER-FIFO
  - log: 2026-11-11T23:47:55Z @kj amended text "after a container restart the old FIFO is still at the sink path (/run here is on the overlay root, not tmpfs); start then fails to load voicein because module-pipe-source refuses an existing path, yet exits 0; `jupyterlab_voice_capture_extension/cli.py`" -> "after a container restart the old FIFO is still at the sink path (/run here is on the overlay root, not tmpfs); start then fails to load voicein because module-pipe-source refuses an existing path, yet exits 0; `jupyterlab_audio_extension/cli.py`"; reason: module renamed
  - log: 2026-11-11T23:47:55Z @kj edited repro "stop the daemon without unloading the source (or restart the container), run jupyterlab_voice_capture start -d; exit 0, pactl shows no voicein" -> "stop the daemon without unloading the source (or restart the container), run jupyterlab_audio start -d; exit 0, pactl shows no voicein"; reason: CLI renamed from jupyterlab_voice_capture to jupyterlab_audio
  - log: 2026-12-02T01:21:49Z @kj superseded: start no longer loads voicein; the source guardian removes a leftover FIFO before loading it
- [x] `DEF-CLI-14-FALSE-DONE` **install prints Done after a failed command** - MINOR; after apt-get update, apt-get install, install -d or the client.conf write fails, install still prints 'Done. install does not start the daemon. Next steps:' and the start -d step; it exits 1; `jupyterlab_audio_extension/cli.py`
  - evidence: test_install_prints_done_only_when_no_step_failed red on the old code ('Done.' printed after apt-get update returned 100, failure line missing), green after the fix; test_cli.py 30 passed
  - repro: cli._run patched to return 100 for apt-get update, config and sink dir in a temp dir, run install: 'Done.' and the next steps, rc 1
  - test-tags: UNIT
  - log: 2026-11-06T21:42:48Z @kj added
  - log: 2026-11-06T21:42:48Z @kj reported by the build stage of workflow tmp/workflows/fixes; not fixed: F4 ordered the exit code only
  - log: 2026-11-07T07:33:46Z @kj edited test-tags "MANUAL" -> "UNIT"
  - log: 2026-11-07T07:33:46Z @kj closed: fixed: when a step failed, install prints 'install failed - fix the errors above and run install again.' and returns 1; 'Done.' and the next steps only when no step failed
  - log: 2026-11-11T23:47:58Z @kj amended text "after apt-get update, apt-get install, install -d or the client.conf write fails, install still prints 'Done. install does not start the daemon. Next steps:' and the start -d step; it exits 1; `jupyterlab_voice_capture_extension/cli.py`" -> "after apt-get update, apt-get install, install -d or the client.conf write fails, install still prints 'Done. install does not start the daemon. Next steps:' and the start -d step; it exits 1; `jupyterlab_audio_extension/cli.py`"; reason: module renamed
- [x] `DEF-CLI-15-APTGET-MISSING` **install exits 0 when apt-get is missing** - MEDIUM; with no apt-get on PATH install installs no package, prints 'apt-get not found - install these with your platform's package manager:' and 'Done.', and exits 0, which the top-level help lists as success; `jupyterlab_audio_extension/cli.py`
  - evidence: test_install_without_apt_get_fails_only_when_a_package_is_missing: [False-1] red on the old code (assert 0 == 1), [True-0] green there too; both green after the fix; test_cli.py 30 passed
  - repro: no apt-get on PATH (shutil.which patched to None), config and sink dir in a temp dir, run install: rc 0
  - test-tags: UNIT
  - log: 2026-11-06T21:42:48Z @kj added
  - log: 2026-11-06T21:42:48Z @kj reported by the build stage of workflow tmp/workflows/fixes; not fixed: F4 covered failed commands only, and install runs no command when apt-get is missing
  - log: 2026-11-07T07:33:46Z @kj edited test-tags "MANUAL" -> "UNIT"
  - log: 2026-11-07T07:33:46Z @kj the Star Colonel ordered the fix on 2026-11-07: install exits with an error when a required package is missing and apt-get is absent
  - log: 2026-11-07T07:33:46Z @kj closed: fixed: with no apt-get on PATH, install returns 1 when a package row of validate fails, 0 when every package is installed
  - log: 2026-11-11T23:47:58Z @kj amended text "with no apt-get on PATH install installs no package, prints 'apt-get not found - install these with your platform's package manager:' and 'Done.', and exits 0, which the top-level help lists as success; `jupyterlab_voice_capture_extension/cli.py`" -> "with no apt-get on PATH install installs no package, prints 'apt-get not found - install these with your platform's package manager:' and 'Done.', and exits 0, which the top-level help lists as success; `jupyterlab_audio_extension/cli.py`"; reason: module renamed
- [x] `DEF-CLI-37-GUARDIAN-DUP` **guardian start appends a bare duplicate of the started line to .guardian.log** - MINOR; start -d appends a bare duplicate of the guardian started line to .guardian.log; findings 1 and 6 share this defect; cause `_start_guardian` passes the log as stdout while cmd_guardian prints the ready line; fix stdout=DEVNULL, stderr=log; `jupyterlab_audio_extension/cli.py`
  - evidence: make test exit 0: pytest 255 passed, Jest 123 passed; test_cli.py::test_guardian_single_owner_exits_without_a_second_process reads the ready line from its own pipe; stdout=DEVNULL at cli.py:370
  - repro: run jupyterlab_audio start -d; read .guardian.log - the started line appears twice, the second without a timestamp
  - test-tags: INTEGRATION
  - root-cause: 2026-12-08T14:43:08Z @kj `_start_guardian` opens .guardian.log and passes it as the spawned guardian stdout (cli.py:370); cmd_guardian prints the ready line (cli.py:515), so every daemon start appends both rows
  - log: 2026-12-08T14:43:08Z @kj added
  - log: 2026-12-08T14:46:44Z @kj closed: fixed: the daemon's stdout goes to DEVNULL, stderr keeps the log; the ready line stays for a caller's pipe
- [x] `DEF-CLI-41-FIFO-LABEL` **Capture-off validate labels a regular file at the sink a FIFO and prints a fix that cannot clear it** - MINOR; with capture off and a regular file at the sink, validate labels it `FIFO <sink>` and prints a fix that cannot clear it; cause the capture-off branch kept the generic label and fix for a non-FIFO; fix name the fault and print `remove the file at <sink>`; `jupyterlab_audio_extension/cli.py`
  - evidence: make test exit 0: pytest 255 passed including test_component_rows_are_capture_aware, which asserts the label and the remove-file fix at test_cli.py:2081-2091; label at cli.py:729
  - repro: capture off, put a regular file at the sink path, run jupyterlab_audio validate; the row is red, labelled FIFO, and the fix says start -d
  - test-tags: UNIT
  - root-cause: 2026-12-08T14:43:15Z @kj the capture-off branch normalized `fifo_ok` to False for an existing non-FIFO but kept `fifo_label` and the single fix (cli.py:727-744); `_guardian_tick` unlinks only a FIFO (cli.py:457-462), so the printed fix cannot clear it
  - log: 2026-12-08T14:43:15Z @kj added
  - log: 2026-12-08T14:46:46Z @kj closed: fixed: the non-FIFO row names the fault and prints the removal fix

## Speaker output `SPEAK`

Playback of the container's default sink in the browser tab

- log: 2026-11-06T21:09:55Z @kj category created

- [x] `DEF-SPEAK-12-PLAYFILE-DOC` **playFile doc comment says a click is needed** - MINOR; the playFile doc comment says it rejects when the page has had no click or key press yet; after a reload the page starts after a click, the context runs and the file plays with no new gesture; `src/speaker.ts`
  - evidence: src/speaker.ts:49-54 playFile comment: rejects, playing nothing, when the file is missing or undecodable or the browser keeps the tab silent, as a browser that blocks autoplay does until the first click or key press in the tab since it loaded; Galata 'G15: before any click or key press, play-file rejects and plays nothing' green 2 of 2 (38 passed); jlpm build rc 0
  - repro: click in the lab, run location.reload() from the page, execute voice-capture:play-file with no new click: it plays
  - test-tags: MANUAL
  - log: 2026-11-06T21:09:55Z @kj added
  - log: 2026-11-06T21:09:55Z @kj reported by the build stages of workflow tmp/workflows/autoplay; not fixed: outside the orders
  - log: 2026-11-06T21:42:48Z @kj closed: fixed: F3 of workflow tmp/workflows/fixes; reason: quotes the new comment and names the test that measures it
- [x] `DEF-SPEAK-31-CRACKLE` **Lab playback crackles while the same WAV is clean offline** - MAJOR; `grimaldus-status-slow09.wav` crackles and interrupts in the lab player; the same WAV files downloaded and played on the local computer are clean. The speaker websocket silently drops data when the unsent backlog passes 96000 bytes, 0.5 s at 48 kHz stereo s16le; that path is the first suspect. `routes.py`, `speaker.py`
  - evidence: exact 96000-byte admission pinned by test_speaker_never_admits_more_than_96000_bytes_of_unwritten_data; worklet prebuffer 250 ms with 500 ms cap; pytest 45 passed, jest 122 passed, Galata 50 passed 0 failed 0 flaky; review round 1 SHIP
  - root-cause: 2026-12-06T12:18:24Z @kj three stacked caps after the FIFO: exact _send check admits up to one chunk past 96,000 B (first drop 98,208 B), the worklet ring overwrites oldest past 500 ms, and the 100 ms prebuffer turns a longer stall into silence; the WAV and the isolated pump are clean, and the stall trigger is open
  - repro: play grimaldus-status-slow09.wav with jupyterlab_audio player play --now; the lab crackles, while the downloaded copy plays cleanly on the local computer
  - test-tags: MANUAL
  - log: 2026-12-06T11:53:25Z @kj added
  - log: 2026-12-06T11:54:46Z @kj investigation started: workflow wf_d0981f03-327 (tmp/workflows/speaker-crackle/investigate.workflow.js); unit-level repro of the _send drop and the worklet ring cap, WAV format check, no live-lab action; findings and the smallest fix follow
  - log: 2026-12-06T12:18:24Z @kj root-cause recorded; reason: measured diagnosis: three confirmed stacked caps and one open stall trigger
  - log: 2026-12-06T12:18:24Z @kj diagnosis verified with corrections: WAV clean (48 kHz mono), isolated daemon delivered all 13,002,524 B bit-exact; three stacked caps confirmed by unit repro; fix proposal exact _send admission check + 250 ms prebuffer; verifier REJECT on diagnosis completeness only; artifacts tmp/workflows/speaker-crackle/
  - log: 2026-12-06T12:22:44Z @kj owner decision: both fixes - exact _send admission check plus a 250 ms prebuffer, accepting about 250 ms steady latency; the fix waits for the stop-face campaign to release the tree
  - log: 2026-12-06T13:16:43Z @kj fix workflow wf_5dc2aff3-366: exact _send admission bound plus 250 ms prebuffer; verifier ACCEPT; gates green; review round 1 SHIP, six MINOR findings settled or refuted, one documentation deferral applied to ACC-SPEAK-33
  - log: 2026-12-06T13:16:43Z @kj closed: fixed: exact _send admission bound (a chunk that would pass 96000 bytes is dropped) plus a 250 ms worklet prebuffer; the 500 ms ring cap stayed by design; the stall trigger remains open and out of scope, documented on the bar
  - log: 2026-12-07T13:14:44Z @kj regressed as DEF-SPEAK-31-CRACKLE-1
- [x] `DEF-SPEAK-31-CRACKLE-1` **Lab playback crackles while the same WAV is clean offline** - MAJOR; `grimaldus-status-slow09.wav` crackles and interrupts in the lab player; the same WAV files downloaded and played on the local computer are clean. The speaker websocket silently drops data when the unsent backlog passes 96000 bytes, 0.5 s at 48 kHz stereo s16le; that path is the first suspect. `routes.py`, `speaker.py`
  - evidence: owner listening check clean after the flock fix in bd24941; private two-reader repro showed no shared FIFO reads; Galata 50 passed; commit ee33b3c
  - root-cause: 2026-12-07T17:32:02Z @kj a second jupyter server reads speaker.fifo: every /opt/conda server loads the server half (config.d) with the live default sink and starts a SpeakerReader at load (`__init__.py:89-91`); the pipe gives each write to one reader, so the lab gets about 71% of the audio with about 80 splices per 12 s
  - repro: play a WAV with jupyterlab_audio player play --now in the lab tab; playback crackles, drops out and runs faster than the file
  - log: 2026-12-07T13:14:44Z @kj regression of DEF-SPEAK-31-CRACKLE: regression: owner reports lab playback crackles, is interrupted and speeds up unnaturally again
  - log: 2026-12-07T13:14:48Z @kj live server PID 421 and guardian PID 522 started 2026-12-05 16:03, before the 2026-12-06 routes.py fix, so the live server still runs the old _send check; the stall trigger was left open at closure; investigation workflow wf_0f3151f6-992 (tmp/workflows/speaker-crackle-2/investigate.workflow.js), no live-lab action
  - log: 2026-12-07T13:14:54Z @kj edited repro added "play a WAV with jupyterlab_audio player play --now in the lab tab; playback crackles, drops out and runs faster than the file"
  - log: 2026-12-07T13:24:34Z @kj owner: the dictation session played tmp/speak/status-1408.wav (48 kHz mono TTS) with player play --now; owner listened to both files outside the lab, both clean, so playback adds the artifact; investigation relaunched as wf_bc5dc156-9c0
  - log: 2026-12-07T13:25:33Z @kj owner: two play modes by design - play now mixes with whatever plays (one paplay per file, PulseAudio mixes), enqueue waits its turn; the fix keeps both; leading hypothesis: the mix of two concurrent files fails
  - log: 2026-12-07T14:14:45Z @kj owner heard mixes A (private PulseAudio with the lab's exact sink and paplay args, FIFO capture), B and C clean; 0 clipped, 0 discontinuities each; the dictation plays did not overlap (13:09:27Z and 13:11:13Z); the sink mix is clean, so the fault is after the FIFO; run wf_2f694ba6-7c9, tmp/workflows/speaker-crackle-2/mix/
  - log: 2026-12-07T14:25:58Z @kj investigation wf_bd4095ba-bb0: browser-ring diagnosis REJECTED by its verifier (model only, no observed trigger, fix leaves silences); the 13:14:48Z log line was wrong: soft reloads on 2026-12-06 loaded the _send fix; new hypothesis under test in wf_7aa6820f-f0c: another server (Galata of another project) opens the live speaker.fifo as a second reader and splits the stream; reason: records a rejected diagnosis, corrects an earlier log line and names the hypothesis now under test
  - log: 2026-12-07T15:03:22Z @kj root-cause recorded; reason: names the mechanism, the config path that exposes it and the measured split
  - log: 2026-12-07T15:03:22Z @kj wf_7aa6820f-f0c CONFIRMED, verifier ACCEPT: real SpeakerReader in two processes, first reader 69.9-77.0% over 5 runs, one reader byte-exact; play 2 of 2026-12-07 had the vscode-icons Galata server reading from 2.8 s in; the four complained plays of 2026-12-06 12:42-12:50 were inside the vault Galata server; play 1 had no second reader; 48 of 51 sibling Galata configs load it; reason: records the reproduction, the timeline and the exposure count
  - log: 2026-12-07T15:16:58Z @kj owner listened to tmp/workflows/speaker-crackle-2/second-reader/: one-reader.wav clean, two-readers.wav crackles as in the lab
  - log: 2026-12-07T17:32:02Z @kj root-cause updated "2026-12-07T15:03:22Z @kj a second jupyter server reads speaker.fifo: every /opt/conda server loads the server half (config.d) with the live default sink and starts a SpeakerReader at load (**init**.py:89-91); the pipe gives each write to one reader, so the lab gets about 71% of the audio with about 80 splices per 12 s" -> "a second jupyter server reads speaker.fifo: every /opt/conda server loads the server half (config.d) with the live default sink and starts a SpeakerReader at load (`__init__.py:89-91`); the pipe gives each write to one reader, so the lab gets about 71% of the audio with about 80 splices per 12 s"
  - log: 2026-12-08T11:27:29Z @kj closed
- [x] `DEF-SPEAK-43-RING-START` **Late burst drops the start of a speech in the tab ring** - MINOR; a tab main-thread stall or a _held release of 0.5 s or more at a speech start overflows SpeakerRing before it plays, and push overwrites the oldest frames, which are the speech start: 6.6 ms lost at 500 ms, 100 ms at 600 ms; shows as overflow skips
  - evidence: SpeakerRing.push drops new frames while full and not playing; Jest burst cases red on base, green now; merge run wf_5a20f9f0-cca: merge verifier ACCEPT, gates ACCEPT (Jest 131/131, pytest 279 passed, lint clean, BUMP=none make install, Galata 51 passed 2 skipped 0 failed 0 flaky), review SHIP round 3; worktree run wf_8c04f2b8-a3e review SHIP round 2
  - related: ACC-SPEAK-33-LATENCY
  - related: ACC-PLAYER-142-START-GATE
  - related: ACC-SPEAK-143-HOLD-START
  - repro: node tmp/workflows/dump-audio/audit/ring_start.mjs: the real SpeakerRing fed the SUSPENDED-start stream with every message held 600 ms never plays the first 100 ms of payload (7 overflow skips)
  - test-tags: UNIT
  - root-cause: 2026-12-11T11:02:21Z @kj SpeakerRing.push (src/pcm.ts:121-138) overwrites the oldest frame when full; before the first frame plays the oldest frames are the speech start, and the sink lead before the payload is only 21.3 ms
  - log: 2026-12-11T11:02:21Z @kj added
  - log: 2026-12-11T11:55:30Z @kj owner decision 2026-12-11: fix with the ring keeping the start before it plays (ACC-SPEAK-33-LATENCY amended) plus the start gate ACC-PLAYER-142-START-GATE
  - log: 2026-12-11T12:00:50Z @kj symptom the owner hears: the first word of an agent speech is sometimes cut, e.g. grimaldus voice-a6a1be34 cut at 10:05:54 CET 2026-12-11 and whole at 10:39:24; this defect is its candidate cause (dictation DEF-VOICE-50-FIRST-WORD); browser-to-Windows hop not measured
  - log: 2026-12-11T12:00:50Z @kj design, one protection per step: dictation 0.4 s -70 dBFS noise lead-in (ACC-VOICE-224-LEAD-IN) covers up to about 0.9 s late; ring keeps the start (ACC-SPEAK-33-LATENCY); start gate (ACC-PLAYER-142-START-GATE); --dump-audio measures the next cut (ACC-PLAYER-141-DUMP-AUDIO)
  - log: 2026-12-11T15:51:08Z @kj closed; reason: evidence names the fix, the red-first test and both workflow runs
  - log: 2026-12-11T17:12:12Z @kj owner live test 2026-12-11T17:11Z: dictation speak 3.7 s to 1 listening tab, 0 bytes dropped, first word heard, owner accepted
- [x] `DEF-SPEAK-46-STALE-HOLD` **Expired hold blocks a later sound** - MEDIUM; while the tab's sound is blocked, held audio older than 1 s stays held; a later sound fails the hold filter against the stale first chunk and is dropped, so after the click it plays only from the click on
  - evidence: src/speaker.ts:99-112 drops an expired hold when new audio arrives; the new stale-hold test fails on the pre tree (received []) and passes now; Jest 133/133, pytest 282 passed, Galata 51 passed 0 failed; review wf_b9ff8094-e5a SHIP round 2
  - related: ACC-SPEAK-143-HOLD-START - the hold rule this defect breaks
  - repro: Jest: hold a sound with the context suspended, advance 2 s, send a second sound, run the context; the second sound must play from its first chunk
  - test-tags: UNIT
  - root-cause: 2026-12-11T17:49:27Z @kj src/speaker.ts _play: the hold filter measures each new chunk against _held[0].at; expired held audio is dropped only when the context runs, not when new audio arrives
  - log: 2026-12-11T17:49:27Z @kj added
  - log: 2026-12-11T19:18:57Z @kj closed
  - log: 2026-12-11T19:19:03Z @kj edited evidence "src/speaker.ts:99-112 drops an expired hold when new audio arrives; the DEF-SPEAK-46 test fails on the pre tree (received []) and passes now; Jest 133/133, pytest 282 passed, Galata 51 passed 0 failed; review wf_b9ff8094-e5a SHIP round 2" -> "src/speaker.ts:99-112 drops an expired hold when new audio arrives; the new stale-hold test fails on the pre tree (received []) and passes now; Jest 133/133, pytest 282 passed, Galata 51 passed 0 failed; review wf_b9ff8094-e5a SHIP round 2"

## Mic capture (frontend) `MIC`

Browser microphone capture, the status-bar control and the enable and disable commands

- log: 2026-11-07T13:30:52Z @kj category created

- [x] `DEF-MIC-16-OPEN-PROMPT` **Open permission prompt holds the tab's commands relay** - MINOR; while the browser microphone permission prompt is open and unanswered, audio:enable does not settle, so every later jupyterlab-commands execute to that tab (play-file, disable) fails after the relay's 30 s timeout until the prompt is answered; `src/index.ts`
  - evidence: jest 'enable rejects at the connect deadline while the permission prompt is unanswered, and Allow later still starts capture' red before (received ""), green after; jest 35/35, eslint 0 errors 6 warnings, prettier clean, jlpm build ok
  - repro: run audio:enable while the permission prompt is open, then play-file to the same tab; it fails after 30 s
  - test-tags: UNIT
  - root-cause: 2026-11-11T23:48:01Z @kj the jupyterlab-commands relay awaits each command before it runs the next one; enable awaits getUserMedia with no deadline (src/audio-capture.ts:83)
  - log: 2026-11-07T13:30:52Z @kj added
  - log: 2026-11-07T13:30:58Z @kj the Star Colonel ordered the fix on 2026-11-07; deferred from review round 5 (tmp/workflows/review/state-r6.json)
  - log: 2026-11-07T13:32:06Z @kj closed: fixed: the enable command rejects when no state change comes within CONNECT_TIMEOUT_MS (10 s) while connecting; capture keeps waiting for the answer; patch tmp/workflows/review/fix-r7/c1.patch; `src/index.ts`
  - log: 2026-11-11T23:48:01Z @kj amended text "while the browser microphone permission prompt is open and unanswered, voice-capture:enable does not settle, so every later jupyterlab-commands execute to that tab (play-file, disable) fails after the relay's 30 s timeout until the prompt is answered; `src/index.ts`" -> "while the browser microphone permission prompt is open and unanswered, audio:enable does not settle, so every later jupyterlab-commands execute to that tab (play-file, disable) fails after the relay's 30 s timeout until the prompt is answered; `src/index.ts`"; reason: command id renamed from voice-capture:enable to audio:enable
  - log: 2026-11-11T23:48:01Z @kj edited repro "run voice-capture:enable while the permission prompt is open, then play-file to the same tab; it fails after 30 s" -> "run audio:enable while the permission prompt is open, then play-file to the same tab; it fails after 30 s"; reason: command id renamed from voice-capture:enable to audio:enable
  - log: 2026-11-11T23:48:01Z @kj root-cause updated "2026-11-07T13:30:52Z @kj the jupyterlab-commands relay awaits each command before it runs the next one; enable awaits getUserMedia with no deadline (src/voice-capture.ts:83)" -> "the jupyterlab-commands relay awaits each command before it runs the next one; enable awaits getUserMedia with no deadline (src/audio-capture.ts:83)"; reason: frontend module renamed

## Virtual player `PLAYER`

Server-side player and its transport state

- log: 2026-11-10T23:54:47Z @kj category created

- [x] `DEF-PLAYER-17-PAUSED` **Status reports paused while another file plays** - MAJOR; the paused aggregate counts any paused record, so a paused file beside a playing one reports paused true; the status bar then shows Resume with Pause disabled during real playback
  - test-tags: UNIT
  - evidence: Player._state now reports paused only when a record is paused and none plays; test_paused_is_false_when_a_paused_file_shares_with_a_playing_one failed with assert True is False before the fix and passes after it, pytest 89
  - repro: play a, pause it, play b with mode now, call status: paused is true while b plays
  - root-cause: 2026-11-10T23:54:47Z @kj paused = any(record paused) without excluding a playing record
  - log: 2026-11-10T23:54:47Z @kj added
  - log: 2026-11-10T23:54:47Z @kj closed: fixed in the controls change set
  - log: 2026-11-10T23:54:53Z @kj edited test-tags added "UNIT"
- [x] `DEF-PLAYER-18-LAMP-TOOLTIP` **Lamp tooltip reports audio capture instead of the audio system** - MINOR; the status-bar lamp reports the audio-capture state in its tooltip, inherited from the pill, so hovering the indicator says nothing about the audio system; the lamp must name the audio-system state: ready, in use, shut down or unavailable
  - evidence: jest 6 suites / 62 tests pass: lamp role=img with title and aria-label Audio system ready at idle, in use while playing or streaming, unavailable on missing, shut down after a deliberate shutdown; Galata 20 passed, 0 failed: lamp title unavailable, ready and shut down
  - repro: hover the lamp in the status bar: the tooltip reads the pill line Disconnected - Audio capture off - click to start, not the audio-system state
  - test-tags: UNIT, FUNCTIONAL
  - root-cause: 2026-11-11T21:54:38Z @kj the lamp carried aria-hidden and no title or aria-label; the browser fell back to the parent pill title set in _refresh() (src/status.ts:188-192), so the lamp had no audio-system words
  - log: 2026-11-11T21:54:38Z @kj added
  - log: 2026-11-11T21:54:44Z @kj closed
  - log: 2026-11-11T23:48:03Z @kj amended title "Lamp tooltip reports voice capture instead of the audio system" -> "Lamp tooltip reports audio capture instead of the audio system"; text "the status-bar lamp reports the voice-capture state in its tooltip, inherited from the pill, so hovering the indicator says nothing about the audio system; the lamp must name the audio-system state: ready, in use, shut down or unavailable" -> "the status-bar lamp reports the audio-capture state in its tooltip, inherited from the pill, so hovering the indicator says nothing about the audio system; the lamp must name the audio-system state: ready, in use, shut down or unavailable"; reason: product copy renamed from Voice capture to Audio capture
  - log: 2026-11-11T23:48:04Z @kj edited repro "hover the lamp in the status bar: the tooltip reads the pill line Disconnected - Voice capture off - click to start, not the audio-system state" -> "hover the lamp in the status bar: the tooltip reads the pill line Disconnected - Audio capture off - click to start, not the audio-system state"; reason: pill copy renamed from Voice capture off to Audio capture off
- [x] `DEF-PLAYER-20-NONJSON-ERROR` **audio:player hides the HTTP status of a non-JSON error** - MINOR; with the server extension disabled the route answers an HTML 404 and audio:player rejects with a JSON parse error instead of the HTTP status; cause: body parsed as JSON before the status check; fix: unparsable body falls back to the status message; `src/index.ts`
  - evidence: jest player.spec 'an error with no JSON body rejects with the HTTP status': an HTML 404 rejects with 'audio:player failed: HTTP 404'; Jest 64 green on 2026-11-13
  - repro: jupyter server extension disable jupyterlab_audio_extension, restart, run audio:player with action status
  - test-tags: UNIT
  - root-cause: 2026-11-13T09:19:22Z @kj execute awaits response.json() before reading response.ok, so a non-JSON error body throws SyntaxError
  - log: 2026-11-13T09:19:22Z @kj added
  - log: 2026-11-13T09:23:24Z @kj closed
  - log: 2026-11-13T09:23:31Z @kj edited evidence "jest player.spec DEF-PLAYER-20: an HTML 404 rejects with 'audio:player failed: HTTP 404'; Jest 64 green on 2026-11-13" -> "jest player.spec 'an error with no JSON body rejects with the HTTP status': an HTML 404 rejects with 'audio:player failed: HTTP 404'; Jest 64 green on 2026-11-13"
- [x] `DEF-PLAYER-24-LOOP-BLOCK` **audio:player play blocks the server event loop for 200 ms** - MAJOR; a play request runs Player.play on the Jupyter event loop; its 0.2 s start wait on paplay stalls the /stream and /speaker websockets, longer than the 100 ms the tab speaker ring prebuffers; `jupyterlab_audio_extension/routes.py`
  - evidence: PlayerHandler.post is a coroutine and runs Player.play through IOLoop.run_in_executor; review measurement on Player.play: loop gap 212 ms on the loop, 11 ms off it; build_test.py 2026-11-13: pytest 98 green with the jp_fetch player route tests (refusal text, 400 path), Jest 64, Galata 21
  - repro: play a file through audio:player while sound streams to a tab: the loop does not run for 212 ms (measured), 11 ms with play off the loop
  - test-tags: UNIT
  - root-cause: 2026-11-13T18:03:35Z @kj PlayerHandler.post was a plain method that called Player.play on the loop; play waits START_GRACE_S (0.2 s) on paplay to read a refusal
  - log: 2026-11-13T18:03:35Z @kj added
  - log: 2026-11-13T18:07:01Z @kj closed
- [x] `DEF-PLAYER-36-STALE-COMMENTS` **Debug comments state the wrong baseline** - MINOR; routes.py:151-152 says the tab ring report is kept at that play though resume also marks; routes.py:465 says a tab with no report since a play or resume, but the tab field is None when it held no report at the mark
  - evidence: `routes.py` comments now say at that play or resume and describe a tab with no ring counters correctly; lint clean; review r3 SHIP; Galata 50 passed
  - root-cause: 2026-12-08T11:25:32Z @kj the comments predate resume marking the stream: one says the report is kept at that play, the other words the tab field condition wrongly; the field is None exactly when the tab held no report at the mark
  - test-tags: UNIT
  - repro: read routes.py:151-152 and :465 against _mark at routes.py:218-225 and post() at :332-333
  - log: 2026-12-07T20:52:56Z @kj added
  - log: 2026-12-07T20:53:06Z @kj edited test-tags added "UNIT"
  - log: 2026-12-08T11:25:39Z @kj closed
- [x] `DEF-PLAYER-42-GAP-VERDICT` **Debug verdict misses a pipe-sink drop** - MINOR; status --debug says 'no failing hop' after a 341-420 ms reader gap made the pipe sink drop 21-72 ms of a play; the verdict reads only the window rate, which stays above 0.99 x 192000 B/s
  - evidence: _verdict names the reader and the pipe-sink drop when the longest gap exceeds 341 ms; test_routes.py verdict rows (421 ms gap at 190392 B/s) red on base, green now; merge run wf_5a20f9f0-cca: merge verifier ACCEPT, gates ACCEPT (Jest 131/131, pytest 279 passed, lint clean, BUMP=none make install, Galata 51 passed 2 skipped 0 failed 0 flaky), review SHIP round 3; worktree run wf_8c04f2b8-a3e review SHIP round 2
  - repro: python3 tmp/workflows/dump-audio/audit/server_batch.py OUT.json, play 'gil 400': FIFO misses 72.1 ms at payload 327.9 ms; status --debug prints longest gap 421 ms and verdict 'no failing hop'
  - test-tags: UNIT
  - root-cause: 2026-12-11T11:02:21Z @kj _verdict (routes.py:631-637) names the reader hop only when the window rate is below 0.99 x 192000 B/s; one 341-420 ms gap in an 8.6 s window keeps the rate at 190392-191528 B/s
  - log: 2026-12-11T11:02:21Z @kj added
  - log: 2026-12-11T15:51:08Z @kj closed; reason: evidence names the fix, the red-first test and both workflow runs
- [x] `DEF-PLAYER-44-DUMP-LIST` **Armed debug play lists other plays dumps** - MINOR; an armed play --debug with no dump of its own (armed after it started, or queued and cleared) prints the 8 latest dumps of other plays; owner ruled 2026-12-11 that it lists none
  - evidence: _follow is the only writer of a play report's dumps; the armed listing shows only on status --debug; run wf_0ba2eaab-5d2 review SHIP round 2; Jest 132/132, pytest 282, Galata 51 passed 0 failed
  - related: ACC-PLAYER-141-DUMP-AUDIO
  - root-cause: 2026-12-11T15:51:09Z @kj two writers of a play report dumps: _debug adds the latest dumps while armed (routes.py:595-598) and _follow sets them for a dumped play
  - repro: status --dump-audio on; play --debug --dump-audio a.wav; play --debug b.wav queued behind c.wav, then clear: report lists the dump of a.wav
  - log: 2026-12-11T15:51:09Z @kj added
  - log: 2026-12-11T17:46:55Z @kj closed
- [x] `DEF-PLAYER-45-REFUSED-WINDOW` **Refused play restarts the debug window** - MINOR; PlayerHandler.post marks the debug window before play_with_id can refuse, so a play the start gate refuses (or a missing file) resets the reader window and status --debug names the reader; owner ruled 2026-12-11 that a refused play does not count
  - evidence: Player.check runs before _mark, so mode, path and start-gate refusals leave the debug window alone; a refusal after paplay starts still resets it, owner ruling pending; run wf_0ba2eaab-5d2 SHIP round 2; pytest 282, Galata 51 passed
  - related: ACC-PLAYER-135-DEBUG
  - related: ACC-PLAYER-139-SILENCE
  - root-cause: 2026-12-11T15:51:09Z @kj PlayerHandler.post calls _mark (routes.py:497-498) before Player.play_with_id resolves the path and checks the start gate (player.py:79-81)
  - repro: no tab on /speaker; player play a.wav (refused); player status --debug after 2 s prints reader: no reads for 2.0 s and a reader verdict
  - log: 2026-12-11T15:51:09Z @kj added
  - log: 2026-12-11T17:46:55Z @kj closed
  - log: 2026-12-11T17:49:15Z @kj owner ruled 2026-12-11: a play paplay refuses after it starts (undecodable file, spawn error) may restart the debug window; known limit, recorded at routes.py:498-500, no new defect

## Agent skill `AGENT`

The shipped skill an AI assistant reads to play sound in the browser and run the CLI

- log: 2026-11-24T18:12:56Z @kj category created

- [x] `DEF-AGENT-25-CLI-QUEUE` **skill plays through paplay and the player command, not the CLI queue** - MAJOR; the skill plays sounds through `paplay` or `jupyterlab-commands execute audio:player`, not through the `jupyterlab_audio` CLI queue; the CLI has only install, start, stop and validate; fix: add a play command that posts to the player route and point the skill at it; `.agents/skills/jupyterlab-audio-extension/SKILL.md`, `jupyterlab_audio_extension/cli.py`
  - evidence: CLI player group in cli.py: play, play --now, pause, resume, stop, clear, status against the authenticated player route; the 28-line skill rewritten to it; docs/audio-player-design.md section 2.3 states the CLI client contract; make test exit 0 (Jest 8/8 suites, 87/87, pytest 145 passed), Galata 29 passed, 2 skipped
  - root-cause: 2026-11-24T18:51:39Z @kj The player was specified as an audio:player command for the commands relay, so the CLI never gained a playback path
  - repro: read the skill, then `jupyterlab_audio --help`: it names paplay and audio:player for playback and the CLI lists no play command
  - test-tags: UNIT, MANUAL
  - log: 2026-11-24T18:12:56Z @kj added
  - log: 2026-11-24T18:51:39Z @kj root-cause recorded; reason: tmp/workflows/cli-scan/report.json records the route shipped while the CLI kept only install, validate, start and stop
  - log: 2026-11-24T18:51:43Z @kj overrides ACC-AGENT-45-SKILL removed - ACC-AGENT-45-SKILL was amended to the CLI-first skill, so the override recorded against the paplay-era skill is stale
  - log: 2026-11-24T19:20:41Z @kj closed: fixed
- [x] `DEF-AGENT-34-QUEUED-LINE` **Skill says a queued debug play prints every second** - MINOR; SKILL.md:13 says play --debug waits until the file ends printing one line per second; a queued file prints nothing until it starts (routes.py:370-374), so an agent reads the quiet wait as a failure
  - evidence: `SKILL.md` now says a queued file prints no per-second line until it starts; the every-text doc test asserts both texts; pytest 254 passed; review r3 SHIP
  - root-cause: 2026-12-08T11:25:31Z @kj `SKILL.md` says `play --debug` prints one line per second for the whole wait, but a queued file prints nothing until it starts
  - test-tags: UNIT
  - repro: play a file, then play --debug a second file in queue mode; no line prints until the first file ends
  - log: 2026-12-07T20:52:56Z @kj added
  - log: 2026-12-07T20:53:06Z @kj edited test-tags added "UNIT"
  - log: 2026-12-08T11:25:38Z @kj closed

## Audio Settings page `PAGE`

The Audio Settings main-area tab, its cards and its controls

- log: 2026-11-26T07:35:50Z @kj category created

- [x] `DEF-PAGE-26-SWITCH-HOVER` **Hovering the Auto-connect switch paints a rectangle** - MINOR; hovering the switch paints a rectangular background behind it; the button keeps a transparent background so only the track shows
  - evidence: gates.json: jlpm build:prod exit 0; Jest settings spec 26 of 26 tests passed (ACC-CTRL-107-AUTOCONNECT ran, 2 cases); lint exit 0 with 0 warnings and 0 errors; Galata run 1 29 passed, 1 failed (openSpeakerTab console-wait flake), 2 skipped of 32, confirmation run 30 passed, 0 failed, 2 skipped of 32; ACC-CTRL-99-GEAR hover assertion getComputedStyle backgroundColor rgba(0, 0, 0, 0) passed in both runs; log /home/lab/workspace/private/jupyterlab/jupyterlab_audio_extension/tmp/workflows/switch-hover/logs/gates-galata.log
  - repro: open Audio Settings, hover the Capture card's Auto-connect switch; a rectangle appears behind the track
  - test-tags: FUNCTIONAL
  - root-cause: 2026-11-26T07:35:50Z @kj JupyterLab's switch.css sets .jp-switch:hover background-color to var(--jp-layout-color2); the page set no override
  - log: 2026-11-26T07:35:50Z @kj added
  - log: 2026-11-26T07:35:56Z @kj closed: fixed; reason: the evidence must cite every gate the fix was accepted on: build, Jest counts, lint, Galata counts and the run 1 flake, the hover assertion result
- [x] `DEF-PAGE-33-SAVE-CLAIM` **Settings header claims every change saves at once** - MEDIUM; the Audio Settings subtitle says Changes save immediately (src/settings.ts:52), but the dictation extension's voice card in this panel saves only on its Save button and closing the panel drops its edits; fix: end the subtitle at Microphone capture and playback
  - evidence: settings header now says exactly Microphone capture and playback.; verified on the built tree; Jest 122 passed; review r3 SHIP
  - root-cause: 2026-12-08T11:25:31Z @kj the subtitle "Changes save immediately" claims the whole panel auto-saves; only the audio card does, while the dictation voice card in this panel saves on its Save button
  - test-tags: UNIT
  - repro: open Audio Settings with the dictation extension installed; edit a voice profile; the header says changes save immediately, the card shows Unsaved changes
  - log: 2026-12-07T20:51:21Z @kj added
  - log: 2026-12-07T20:53:06Z @kj edited test-tags added "UNIT"
  - log: 2026-12-08T11:25:38Z @kj closed

## Virtual source recording `REC`

Recording from the voicein virtual source with SoX rec while the browser capture is on or off

- log: 2026-12-01T21:23:10Z @kj category created

- [x] `DEF-REC-27-REC-HANG` **rec hangs when the microphone is not enabled** - MAJOR; with the microphone not enabled, rec sound.wav starts and never returns, and the file receives no audio; it should fail with an exit code instead of hanging
  - evidence: gates.json: pytest exit 0 - 172 passed, 0 failed, 0 skipped; test_rec_gate.py 4 of 4 passed run separately: test_rec_refused_without_capture, test_rec_refused_with_a_stale_marker, test_rec_records_with_capture_on, test_rec_probe_passes_with_capture_off; test_routes.py 43, test_cli.py 101, test_boundary.py 4; jest exit 0 - 8 suites passed of 8, 95 tests passed of 95; lint exit 0 - stylelint, prettier:check and eslint clean, 0 errors, 0 warnings; log /home/lab/workspace/private/jupyterlab/jupyterlab_audio_extension/tmp/workflows/rec-hang/impl/logs/gates-pytest.log
  - repro: with the capture off, run rec sound.wav; the command hangs and the file gains no audio
  - test-tags: FUNCTIONAL
  - root-cause: 2026-12-01T21:56:47Z @kj no daemon-side state fails a recording: unloading voicein falls back to a monitor that records silence with exit 0, suspending it blocks the recorder, a keeper writer records silence, and only a down daemon fails, which kills playback; the recorder itself must refuse (measured: T1 unload 2.067 s exit 0, 64044 bytes, amplitude 0.000000; T3 idle suspension 2.081 s exit 0 silent; T4 manual suspend SIGKILL at 5.007 s, 0 bytes; K3 keeper writer 2.064 s exit 0, amplitude 0.000000; D daemon down exit 2 in 11 ms)
  - log: 2026-12-01T21:23:10Z @kj added
  - log: 2026-12-01T21:56:47Z @kj root-cause updated "2026-12-01T21:23:10Z @kj cause unknown; reproduce against a sandboxed PulseAudio daemon first" -> "no daemon-side state fails a recording: unloading voicein falls back to a monitor that records silence with exit 0, suspending it blocks the recorder, a keeper writer records silence, and only a down daemon fails, which kills playback; the recorder itself must refuse (measured: T1 unload 2.067 s exit 0, 64044 bytes, amplitude 0.000000; T3 idle suspension 2.081 s exit 0 silent; T4 manual suspend SIGKILL at 5.007 s, 0 bytes; K3 keeper writer 2.064 s exit 0, amplitude 0.000000; D daemon down exit 2 in 11 ms)"; reason: replace the unknown-cause placeholder with the measured mechanism
  - log: 2026-12-01T21:56:49Z @kj closed; reason: close DEF-REC-27-REC-HANG on the rec-hang gates.json acceptance run
  - log: 2026-12-01T23:53:02Z @kj regressed as DEF-REC-27-REC-HANG-1
- [x] `DEF-REC-27-REC-HANG-1` **rec hangs when the microphone is not enabled** - MAJOR; with the microphone not enabled, rec sound.wav starts and never returns, and the file receives no audio; it should fail with an exit code instead of hanging
  - evidence: live mic-off rec exits 2 with No such entity in under 1 s and no file; mic-on records 2.0 s; no PATH wrapper; make test 194 pytest and 95 jest passed; Galata 30 passed 2 skipped
  - test-tags: UNIT, MANUAL
  - root-cause: 2026-12-02T01:21:49Z @kj the PATH rec gate was never installed on the live box; the rejected wrapper is replaced by the source-level mechanism - the user client.conf pins default-source to voicein and the CLI guardian unloads the source while no capture runs, so readers fail at connect
  - root-cause: 2026-12-01T23:53:02Z @kj the gate was never placed in the live lab: /usr/local/bin/rec is absent, rec resolves to /usr/bin/rec, and the server process (pid 447, started at container boot) predates the heartbeat code; a pip upgrade runs neither step
  - repro: fresh shell with AUDIODRIVER=pulseaudio, run rec audio.wav with the microphone off; it blocks, no key combination ends it, audio.wav stays 0 bytes
  - log: 2026-12-01T23:53:02Z @kj regression of DEF-REC-27-REC-HANG: reported: rec audio.wav still hangs with the microphone off after the 1.0.62 upgrade; no key combination ends it
  - log: 2026-12-01T23:53:02Z @kj edited repro added "fresh shell with AUDIODRIVER=pulseaudio, run rec audio.wav with the microphone off; it blocks, no key combination ends it, audio.wav stays 0 bytes"
  - log: 2026-12-01T23:53:13Z @kj edited test-tags added "UNIT, MANUAL"
  - log: 2026-12-01T23:56:45Z @kj attempted: PATH rec gate - user rejected it as a wrapper; every reader of the audio source must fail when the microphone is off, with no plumbing workaround
  - log: 2026-12-02T01:21:50Z @kj implemented: client.conf pin and CLI source guardian; test_source_guardian.py 7 passed; awaiting live activation
  - log: 2026-12-02T11:40:37Z @kj closed: fixed: live repro passes with the source-level mechanism

## Status-bar pill `PILL`

the draggable audio pill and its layout of the statusbar left panel

- log: 2026-12-05T17:02:16Z @kj category created

- [x] `DEF-PILL-29-HIDDEN-FREEZE` **Bar stays frozen while the pill is hidden** - MAJOR; at 630 px or narrower the platform hides the pill, _layout returns early on the zero width, and every left-panel item keeps its absolute x and the panel its takeover styles instead of returning to the statusbar flow
  - evidence: _layout calls _restoreAll before the zero-width return; Galata pill_drag.spec.ts:549 asserts no absolute child while hidden, passed targeted 27/27 and full suite 48 passed 0 failed (gates run 3, 18:31); Jest 119; review round 7 SHIP
  - repro: lab at 1400 px, pill laid out; narrow to 600 px; left-panel children keep style.position absolute
  - test-tags: UNIT, FUNCTIONAL
  - root-cause: 2026-12-05T17:02:16Z @kj src/pill-layout.ts:402-404 returns on pillEl.offsetWidth === 0 without _restoreAll, so the takeover styles outlive the hide
  - log: 2026-12-05T17:02:16Z @kj added
  - log: 2026-12-05T17:50:45Z @kj closed
- [x] `DEF-PILL-30-NEWTAB-RACE` **New-tab pill test races lab start** - MINOR; Galata ACC-CTRL-118 new-tab case (ui-tests/tests/pill_drag.spec.ts:501) failed 1 of 51 in gates run 5: no .jp-Audio-pill in the new tab within 5000 ms at :513 waitForTakeover(tab); same test passed in run 4; product code not involved
  - evidence: activate awaits the settings load; tests assert the takeover after one rendering update; new-tab case passed 3 of 3 isolated and in the full Galata 49 passed 2 skipped 0 failed, run wf_1b2f635f-1f1; round 9 SHIP
  - repro: full Galata while a second Galata run loads the CPU; pill_drag.spec.ts:501 fails at :513
  - test-tags: FUNCTIONAL
  - root-cause: 2026-12-05T20:55:07Z @kj confirmed: the raw tab's goto returns at the load event, before JupyterLab starts and before the auto-N workspace redirect; toBeVisible stops at the 5000 ms expect timeout; with the new tab's CPU throttled 6x the case fails as in gates run 5 and passes with a locator waitFor after goto
  - log: 2026-12-05T20:42:39Z @kj added
  - log: 2026-12-05T20:55:07Z @kj root-cause updated "2026-12-05T20:42:39Z @kj likely cause: the tab is a raw Playwright page; goto returns before JupyterLab activates its plugins, and waitForTakeover's toBeVisible stops at the 5000 ms expect timeout; the galata page fixture waits for app start, the raw tab does not" -> "confirmed: the raw tab's goto returns at the load event, before JupyterLab starts and before the auto-N workspace redirect; toBeVisible stops at the 5000 ms expect timeout; with the new tab's CPU throttled 6x the case fails as in gates run 5 and passes with a locator waitFor after goto"
  - log: 2026-12-05T20:57:14Z @kj owner rejected the locator waitFor fix (wf_bdb7aa1d-eca stopped): a test must sync on a guaranteed readiness event, not on a bounded wait; the pill takeover runs after an un-awaited settings load (src/index.ts:274-278), so every waitForTakeover poll depends on timing
  - log: 2026-12-06T11:34:52Z @kj closed
