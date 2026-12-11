import { expect, galata, test } from '@jupyterlab/galata';
import type { BrowserContext, Page } from '@playwright/test';
import { ChildProcess, spawn, spawnSync } from 'child_process';
import * as fs from 'fs';
import * as path from 'path';

/**
 * Functional tests: a real JupyterLab, a real browser with Chromium's fake microphone, the
 * real server handler, and a FIFO read by fifo_reader.py in place of PulseAudio. Ids in
 * the test titles are the criteria in docs/acc-crit-audio.md.
 */

const SINK = process.env.VOICE_TEST_SINK as string;
const STATUS = '.jp-Audio-status[data-vc-state]';
const ICON = '.jp-Audio-icon';
const BYTES_PER_SECOND = 16000 * 2; // 16 kHz, mono, 2 bytes per sample

const SPEAKER_FIFO = path.join(path.dirname(SINK), 'speaker.fifo');
const SPEAKER_BYTES_PER_SECOND = 48000 * 4; // 48 kHz, stereo, 2 bytes per sample
const TONE_AMPLITUDE = 0.5; // of full scale, written by speaker_writer.py
const PLAYING = TONE_AMPLITUDE / 2; // analyser peak above which the tab plays the tone
const SPEAKER_OPEN = 'audio-capture test: speaker socket open';
const LOGO = '#jp-MainLogo'; // a click target with no action of its own

test.use({ autoGoto: false });

/** Runs in the page before the app loads: records what the extension asks of the browser. */
function instrument(options: { denyMic?: boolean }): void {
  const w = window as any;
  const vc: any = { gum: 0, streams: [], sockets: [], frames: {} };
  w.__vc = vc;
  const md = navigator.mediaDevices;
  const getUserMedia = md.getUserMedia.bind(md);
  md.getUserMedia = async (constraints?: MediaStreamConstraints) => {
    vc.gum++;
    if (options.denyMic) {
      throw new DOMException('denied', 'NotAllowedError');
    }
    const stream = await getUserMedia(constraints);
    vc.streams.push(stream);
    return stream;
  };
  const NativeWebSocket = window.WebSocket;
  w.WebSocket = class extends NativeWebSocket {
    constructor(url: string | URL, protocols?: string | string[]) {
      super(url, protocols);
      if (!String(url).includes('jupyterlab-audio-extension/stream')) {
        return;
      }
      vc.sockets.push(this);
      const send = this.send.bind(this);
      this.send = (data: any) => {
        const key = `${data.constructor.name}:${data.byteLength}`;
        vc.frames[key] = (vc.frames[key] || 0) + 1;
        send(data);
      };
    }
  };
}

interface IRecord {
  gum: number;
  sockets: number;
  liveTracks: number;
  frames: Record<string, number>;
}

async function record(page: Page): Promise<IRecord> {
  return page.evaluate(() => {
    const vc = (window as any).__vc;
    const tracks = vc.streams.flatMap((s: MediaStream) => s.getTracks());
    return {
      gum: vc.gum,
      sockets: vc.sockets.length,
      liveTracks: tracks.filter(
        (t: MediaStreamTrack) => t.readyState === 'live'
      ).length,
      frames: vc.frames
    };
  });
}

async function openLab(
  page: Page,
  url: string,
  options: { denyMic?: boolean } = {}
): Promise<void> {
  await page.addInitScript(instrument, options);
  await page.goto(url);
  await page.locator(STATUS).waitFor();
}

async function animation(page: Page): Promise<string> {
  return page
    .locator(`${STATUS} [data-vc-control="mic"] ${ICON}`)
    .evaluate(el => getComputedStyle(el).animationName);
}

interface ISample {
  t: number;
  bytes: number;
  peak: number;
}

/** The FIFO's reader, standing in for PulseAudio's module-pipe-source. */
class FifoReader {
  static async start(): Promise<FifoReader> {
    const reader = new FifoReader();
    await reader._ready;
    return reader;
  }

  private constructor() {
    this._child = spawn(process.env.PYTHON || 'python3', [
      path.join(__dirname, 'fifo_reader.py'),
      SINK
    ]);
    this._ready = new Promise<void>((resolve, reject) => {
      this._child.on('error', e => reject(new Error(`spawn failed: ${e}`)));
      this._child.on('close', () =>
        reject(new Error('fifo_reader.py exited before ready'))
      );
      let pending = '';
      this._child.stdout!.on('data', chunk => {
        pending += chunk;
        const lines = pending.split('\n');
        pending = lines.pop() as string;
        for (const line of lines) {
          if (line === 'ready') {
            resolve();
          } else {
            this._last = JSON.parse(line);
            if (this._bytesWaiter && this._last.bytes > this._bytesTarget) {
              this._bytesWaiter();
              this._bytesWaiter = null;
            }
          }
        }
      });
    });
  }

  last(): ISample {
    return this._last;
  }

  /** Bytes per second over `ms` of wall time. */
  async rate(page: Page, ms: number): Promise<number> {
    const a = this.last();
    await page.waitForTimeout(ms);
    const b = this.last();
    return (b.bytes - a.bytes) / (b.t - a.t);
  }

  /**
   * Waits for one `ms` window whose byte rate satisfies `ok`. A busy main thread holds
   * websocket sends back and releases them in a burst, so a single window can read low
   * during the stall and high after it.
   */
  async waitForRate(
    page: Page,
    ok: (rate: number) => boolean,
    ms: number
  ): Promise<void> {
    await expect
      .poll(async () => ok(await this.rate(page, ms)), {
        timeout: 30000,
        intervals: [0]
      })
      .toBe(true);
  }

  /** Resolves on the sample line that reports more than n bytes. */
  async waitForBytes(n: number): Promise<void> {
    if (this.last().bytes > n) {
      return;
    }
    this._bytesTarget = n;
    await new Promise<void>(resolve => (this._bytesWaiter = resolve));
  }

  async stop(): Promise<void> {
    const exited = new Promise(resolve => this._child.on('close', resolve));
    this._child.kill('SIGTERM');
    await exited;
  }

  private _child: ChildProcess;
  private _ready: Promise<void>;
  private _bytesWaiter: (() => void) | null = null;
  private _bytesTarget = 0;
  private _last: ISample = { t: 0, bytes: 0, peak: 0 };
}

test.describe('audio capture', () => {
  let reader: FifoReader;

  test.beforeEach(async () => {
    reader = await FifoReader.start();
  });

  test.afterEach(async () => {
    await reader.stop();
  });

  test('A1: captures nothing until the user turns it on', async ({
    page,
    baseURL
  }) => {
    await openLab(page, `${baseURL}/lab`);
    const status = page.locator(STATUS);
    await expect(status).toHaveAttribute('data-vc-state', 'idle');
    await expect(status).toHaveText('');
    await expect(status).toHaveAttribute(
      'title',
      'Disconnected - Audio capture off - click to start'
    );
    expect(await animation(page)).toBe('none');

    await page.waitForTimeout(1000);
    expect((await record(page)).gum).toBe(0);
    expect(reader.last().bytes).toBe(0);

    await status.locator('[data-vc-control="mic"]').click();
    await expect.poll(async () => (await record(page)).gum).toBe(1);
  });

  test('A2/B1/B3/B4/C2: streams 16 kHz mono s16le in 640-byte binary frames to the FIFO', async ({
    page,
    baseURL
  }) => {
    await openLab(page, `${baseURL}/lab`);
    const status = page.locator(STATUS);
    await status.locator('[data-vc-control="mic"]').click();
    await expect(status).toHaveAttribute('data-vc-state', 'streaming', {
      timeout: 15000
    });
    await expect(status).toHaveAttribute(
      'title',
      'Connected - Audio capture on - streaming to server'
    );
    // ACC-CTRL-81-BLOCK: the streaming microphone carries the live green, one hex per
    // theme: #6dbd81 on dark, #347443 on light.
    const [micColour, light] = await status.evaluate(el => {
      const mic = el.querySelector('[data-vc-control="mic"]') as HTMLElement;
      return [
        getComputedStyle(mic).color,
        document.body.dataset.jpThemeLight === 'true'
      ] as const;
    });
    expect(micColour).toBe(light ? 'rgb(52, 116, 67)' : 'rgb(109, 189, 129)');
    expect(await animation(page)).toBe('none');
    expect((await record(page)).liveTracks).toBe(1);

    await reader.waitForRate(
      page,
      rate => Math.abs(rate - BYTES_PER_SECOND) < BYTES_PER_SECOND * 0.15,
      3000
    );
    expect(reader.last().peak).toBeGreaterThan(1000); // the fake microphone's tone, not silence
    expect(Object.keys((await record(page)).frames)).toEqual([
      'ArrayBuffer:640'
    ]);
  });

  test('A3: a second click stops capture, releases the microphone and the FIFO goes quiet', async ({
    page,
    baseURL
  }) => {
    await openLab(page, `${baseURL}/lab`);
    const status = page.locator(STATUS);
    await status.locator('[data-vc-control="mic"]').click();
    await expect(status).toHaveAttribute('data-vc-state', 'streaming', {
      timeout: 15000
    });
    await reader.waitForBytes(BYTES_PER_SECOND / 2);

    await status.locator('[data-vc-control="mic"]').click();
    await expect(status).toHaveAttribute('data-vc-state', 'idle');
    await expect(status).toHaveAttribute(
      'title',
      'Disconnected - Audio capture off - click to start'
    );
    await expect
      .poll(async () => (await record(page)).liveTracks, { timeout: 1000 })
      .toBe(0);
    await reader.waitForRate(page, rate => rate === 0, 1000);
  });

  test('A5/A6: audio:enable resolves streaming, audio:disable stops, a repeat does nothing', async ({
    page,
    baseURL
  }) => {
    await openLab(page, `${baseURL}/lab`);
    const status = page.locator(STATUS);
    // The status item's state when the command settles, or the rejection message.
    const execute = (id: string): Promise<string> =>
      page.evaluate(
        ([id, selector]) =>
          (window as any).jupyterapp.commands.execute(id).then(
            () =>
              (document.querySelector(selector) as HTMLElement).dataset.vcState,
            (e: Error) => e.message
          ),
        [id, STATUS]
      );
    const socket = (): Promise<string> =>
      page.evaluate(
        () =>
          ['connecting', 'open', 'closing', 'closed'][
            (window as any).__vc.sockets[0].readyState
          ]
      );

    expect(await execute('audio:enable')).toBe('streaming');
    await expect(status).toHaveAttribute(
      'title',
      'Connected - Audio capture on - streaming to server'
    );
    expect(await socket()).toBe('open');
    await reader.waitForBytes(BYTES_PER_SECOND / 2);
    expect(await execute('audio:enable')).toBe('streaming');
    expect(await record(page)).toMatchObject({ gum: 1, sockets: 1 });

    expect(await execute('audio:disable')).toBe('idle');
    await expect(status).toHaveAttribute(
      'title',
      'Disconnected - Audio capture off - click to start'
    );
    await expect.poll(socket).toBe('closed');
    expect((await record(page)).liveTracks).toBe(0);
    await reader.waitForRate(page, rate => rate === 0, 1000);
    expect(await execute('audio:disable')).toBe('idle');
    expect(await record(page)).toMatchObject({ gum: 1, sockets: 1 });
  });

  test('E1: a denied microphone shows Error, and a click disconnects without retrying', async ({
    page,
    baseURL
  }) => {
    await openLab(page, `${baseURL}/lab`, { denyMic: true });
    const status = page.locator(STATUS);
    await status.locator('[data-vc-control="mic"]').click();
    await expect(status).toHaveAttribute('data-vc-state', 'error');
    await expect(status).toHaveAttribute(
      'title',
      'Error - Microphone permission denied.'
    );
    expect(await animation(page)).toBe('audio-blink');

    await status.locator('[data-vc-control="mic"]').click();
    await expect(status).toHaveAttribute('data-vc-state', 'idle');
    await expect(status).toHaveAttribute(
      'title',
      'Disconnected - Audio capture off - click to start'
    );
    await page.waitForTimeout(1000);
    expect((await record(page)).gum).toBe(1);
  });

  test('D1: reconnects after the connection drops and keeps capture on', async ({
    page,
    baseURL
  }) => {
    await openLab(page, `${baseURL}/lab`);
    const status = page.locator(STATUS);
    await status.locator('[data-vc-control="mic"]').click();
    await expect(status).toHaveAttribute('data-vc-state', 'streaming', {
      timeout: 15000
    });

    await page.evaluate(() => (window as any).__vc.sockets.at(-1).close());
    await expect
      .poll(async () => (await record(page)).sockets, { timeout: 15000 })
      .toBe(2);
    await expect(status).toHaveAttribute('data-vc-state', 'streaming', {
      timeout: 15000
    });
    expect((await record(page)).liveTracks).toBe(1);
    await reader.waitForBytes(BYTES_PER_SECOND / 2);
  });

  test('D2: closing the tab stops the stream into the FIFO', async ({
    page,
    baseURL
  }) => {
    const tab = await page.context().newPage();
    await openLab(tab, `${baseURL}/lab`);
    const status = tab.locator(STATUS);
    await status.locator('[data-vc-control="mic"]').click();
    await expect(status).toHaveAttribute('data-vc-state', 'streaming', {
      timeout: 15000
    });
    await reader.waitForBytes(BYTES_PER_SECOND / 2);

    await tab.close({ runBeforeUnload: true });
    await reader.waitForRate(page, rate => rate === 0, 1000);
  });

  test('D3: a second tab takes over and the first tab stays stopped', async ({
    page,
    baseURL
  }) => {
    await openLab(page, `${baseURL}/lab`);
    const first = page.locator(STATUS);
    await first.locator('[data-vc-control="mic"]').click();
    await expect(first).toHaveAttribute('data-vc-state', 'streaming', {
      timeout: 15000
    });

    const tab = await page.context().newPage();
    await openLab(tab, `${baseURL}/lab`);
    const second = tab.locator(STATUS);
    await second.locator('[data-vc-control="mic"]').click();
    await expect(second).toHaveAttribute('data-vc-state', 'streaming', {
      timeout: 15000
    });

    await expect(first).toHaveAttribute('data-vc-state', 'idle', {
      timeout: 5000
    });
    await tab.waitForTimeout(3000);
    await expect(first).toHaveAttribute('data-vc-state', 'idle');
    await expect(second).toHaveAttribute('data-vc-state', 'streaming');
    expect((await record(tab)).sockets).toBe(1);
    expect((await record(page)).liveTracks).toBe(0);
    await tab.close();
  });

  test('D4: streaming adds little main-thread script time', async ({
    page,
    baseURL
  }) => {
    await openLab(page, `${baseURL}/lab`);
    const cdp = await page.context().newCDPSession(page.page);
    await cdp.send('Performance.enable');
    const scriptSeconds = async (): Promise<number> => {
      const { metrics } = await cdp.send('Performance.getMetrics');
      return metrics.find(m => m.name === 'ScriptDuration')!.value;
    };
    const window = async (): Promise<number> => {
      const start = await scriptSeconds();
      await page.waitForTimeout(3000);
      return (await scriptSeconds()) - start;
    };

    const idle = await window();
    const status = page.locator(STATUS);
    await status.locator('[data-vc-control="mic"]').click();
    await expect(status).toHaveAttribute('data-vc-state', 'streaming', {
      timeout: 15000
    });
    await reader.waitForBytes(BYTES_PER_SECOND / 2);
    const streaming = await window();

    // Encoding runs in the AudioWorklet; the main thread only forwards 50 frames/s.
    test.info().annotations.push({
      type: 'main-thread script seconds per 3 s',
      description: `idle ${idle.toFixed(3)}, streaming ${streaming.toFixed(3)}`
    });
    expect(streaming - idle).toBeLessThan(0.15); // under 5% of the 3 s window
  });
});

/**
 * Runs in the page before the app loads: taps the speaker output (every node connected to
 * the speaker context's destination) with an AnalyserNode and records the speaker sockets.
 * It logs `marker` when a speaker socket opens, so a spec can wait for the speaker without
 * page.evaluate, which Playwright runs as a user gesture.
 */
function tapSpeaker(marker: string): void {
  const w = window as any;
  const spk: any = {
    sockets: [],
    closes: [],
    bytes: 0,
    playing: false,
    waiters: [],
    bytesWaiters: [],
    tailFrames: 0
  };
  w.__spk = spk;
  const NativeNode = window.AudioWorkletNode;
  w.AudioWorkletNode = class extends NativeNode {
    constructor(
      ctx: BaseAudioContext,
      name: string,
      options?: AudioWorkletNodeOptions
    ) {
      super(ctx, name, options);
      if (name === 'voice-speaker-processor') {
        spk.ctx = ctx;
        spk.analyser = new AnalyserNode(ctx, { fftSize: 2048 });
        // The worklet's own report names the playback event; the analyser only measures.
        this.port.addEventListener('message', (ev: MessageEvent) => {
          spk.playing = !!ev.data && ev.data.playing === true;
          if (spk.playing) {
            for (const resolve of spk.waiters.splice(0)) {
              resolve();
            }
          }
        });
      }
    }
  };
  const connect = AudioNode.prototype.connect as any;
  AudioNode.prototype.connect = function (this: AudioNode, ...args: any[]) {
    if (spk.ctx && args[0] === spk.ctx.destination) {
      connect.call(this, spk.analyser);
    }
    return connect.apply(this, args);
  } as any;
  const NativeWebSocket = window.WebSocket;
  w.WebSocket = class extends NativeWebSocket {
    constructor(url: string | URL, protocols?: string | string[]) {
      super(url, protocols);
      if (!String(url).includes('jupyterlab-audio-extension/speaker')) {
        return;
      }
      spk.sockets.push(this);
      // Once the tab sent tailFrames nonzero recorded frames back, it sends 'tail-end', which
      // ends the dump's recording on the test server (jupyter_server_test_config.py).
      const send = this.send.bind(this);
      this.send = (data: any) => {
        send(data);
        if (spk.tailFrames > 0 && data instanceof ArrayBuffer) {
          spk.tailFrames -= new Int32Array(data).filter(f => f !== 0).length;
          if (spk.tailFrames <= 0) {
            spk.tailFrames = 0;
            send('tail-end');
          }
        }
      };
      this.addEventListener('open', () => console.log(marker));
      // Added before the extension's onmessage, which transfers the buffer to the worklet.
      this.addEventListener('message', (ev: MessageEvent) => {
        spk.bytes += ev.data.byteLength;
        for (const resolve of spk.bytesWaiters.splice(0)) {
          resolve();
        }
      });
      this.addEventListener('close', (ev: CloseEvent) =>
        spk.closes.push(ev.code)
      );
    }
  };
}

interface ISpeaker {
  state: string;
  peak: number;
  sockets: number;
  closes: number[];
  bytes: number;
}

/** Runs in the page: what tapSpeaker recorded, and the output peak now. */
function readSpeaker(): ISpeaker {
  const spk = (window as any).__spk;
  const samples = new Float32Array(spk.analyser.fftSize);
  spk.analyser.getFloatTimeDomainData(samples);
  // A context that is not running outputs nothing; a closed one keeps stale samples.
  const running = spk.ctx.state === 'running';
  return {
    state: spk.ctx.state,
    peak: running ? samples.reduce((m, s) => Math.max(m, Math.abs(s)), 0) : 0,
    sockets: spk.sockets.length,
    closes: spk.closes,
    bytes: spk.bytes
  };
}

async function speaker(page: Page): Promise<ISpeaker> {
  return page.evaluate(readSpeaker);
}

/** Runs in the page: resolves when the speaker socket delivers its first bytes. */
function awaitSpeakerBytes(): Promise<void> {
  const spk = (window as any).__spk;
  return spk.bytes > 0
    ? Promise.resolve()
    : new Promise(resolve => spk.bytesWaiters.push(resolve));
}

/** Runs in the page: resolves when the speaker worklet reports that it is playing. */
function awaitSpeakerPlaying(): Promise<void> {
  const spk = (window as any).__spk;
  return spk.playing
    ? Promise.resolve()
    : new Promise(resolve => spk.waiters.push(resolve));
}

/**
 * Waits until the tab plays the tone, reading the output through a CDP evaluate without
 * userGesture, so the tab gets no user activation from the test.
 */
async function waitForPlayingWithoutGesture(tab: Page): Promise<void> {
  const cdp = await tab.context().newCDPSession(tab);
  try {
    await cdp.send('Runtime.evaluate', {
      expression: `(${awaitSpeakerPlaying})()`,
      awaitPromise: true,
      returnByValue: true
    });
  } finally {
    await cdp.detach();
  }
}

/**
 * Opens the lab in a new tab and waits for its speaker socket. Neither step evaluates in
 * the page, so the tab has had no user gesture when this returns.
 */
async function openSpeakerTab(
  context: BrowserContext,
  url: string,
  init?: () => void
): Promise<Page> {
  const tab = await context.newPage();
  await tab.addInitScript(tapSpeaker, SPEAKER_OPEN);
  if (init) {
    await tab.addInitScript(init);
  }
  const opened = tab.waitForEvent('console', m => m.text() === SPEAKER_OPEN);
  await tab.goto(url);
  await opened;
  return tab;
}

async function waitForPlaying(page: Page): Promise<void> {
  await page.evaluate(awaitSpeakerPlaying);
}

/** The speaker FIFO's writer, standing in for PulseAudio's module-pipe-sink. */
class SpeakerWriter {
  static async start(): Promise<SpeakerWriter> {
    const writer = new SpeakerWriter();
    await writer._ready;
    return writer;
  }

  private constructor() {
    this._child = spawn(process.env.PYTHON || 'python3', [
      path.join(__dirname, 'speaker_writer.py'),
      SPEAKER_FIFO,
      String(TONE_AMPLITUDE)
    ]);
    this._ready = new Promise<void>((resolve, reject) => {
      this._child.on('error', e => reject(new Error(`spawn failed: ${e}`)));
      this._child.on('close', () =>
        reject(new Error('speaker_writer.py exited before ready'))
      );
      let pending = '';
      this._child.stdout!.on('data', chunk => {
        pending += chunk;
        if (pending.includes('ready\n')) {
          resolve();
        }
      });
    });
  }

  async stop(): Promise<void> {
    const exited = new Promise(resolve => this._child.on('close', resolve));
    this._child.kill('SIGTERM');
    await exited;
  }

  private _child: ChildProcess;
  private _ready: Promise<void>;
}

test.describe('speaker', () => {
  let writer: SpeakerWriter;
  let reader: FifoReader;

  test.beforeEach(async () => {
    writer = await SpeakerWriter.start();
    reader = await FifoReader.start();
  });

  test.afterEach(async () => {
    await reader.stop();
    await writer.stop();
  });

  test('G1/G2: plays nothing before a user gesture and the tone after one click', async ({
    page,
    baseURL
  }) => {
    const tab = await openSpeakerTab(page.context(), `${baseURL}/lab`);
    // Read through CDP without a user gesture: page.evaluate would grant activation and
    // let the browser resume the context. The bytes' arrival is the event, not a timeout.
    const cdp = await tab.context().newCDPSession(tab);
    try {
      const read = async (): Promise<ISpeaker> => {
        const { result } = await cdp.send('Runtime.evaluate', {
          expression: `(${readSpeaker})()`,
          returnByValue: true
        });
        return result.value as ISpeaker;
      };
      await cdp.send('Runtime.evaluate', {
        expression: `(${awaitSpeakerBytes})()`,
        awaitPromise: true,
        returnByValue: true
      });
      expect((await read()).state).toBe('suspended'); // the browser holds the context
    } finally {
      await cdp.detach();
    }

    await tab.locator(LOGO).click();
    await waitForPlaying(tab);
    expect((await speaker(tab)).state).toBe('running');
  });

  test('G7: every tab plays and no speaker socket closes', async ({
    page,
    baseURL
  }) => {
    const first = await openSpeakerTab(page.context(), `${baseURL}/lab`);
    await first.locator(LOGO).click();
    await waitForPlaying(first);

    const second = await openSpeakerTab(page.context(), `${baseURL}/lab`);
    await second.locator(LOGO).click();
    await waitForPlaying(second);
    await second.waitForTimeout(2000);
    for (const tab of [first, second]) {
      await waitForPlaying(tab);
      const { sockets, closes } = await speaker(tab);
      expect(sockets).toBe(1);
      expect(closes).toEqual([]);
    }
  });

  test('G13: microphone capture streams at 16 kHz beside playback', async ({
    page,
    baseURL
  }) => {
    const tab = await openSpeakerTab(page.context(), `${baseURL}/lab`);
    await tab.locator(LOGO).click();
    await waitForPlaying(tab);

    const status = tab.locator(STATUS);
    await status.locator('[data-vc-control="mic"]').click();
    await expect(status).toHaveAttribute('data-vc-state', 'streaming', {
      timeout: 15000
    });
    await reader.waitForRate(
      tab,
      rate => Math.abs(rate - BYTES_PER_SECOND) < BYTES_PER_SECOND * 0.15,
      3000
    );
    expect(reader.last().peak).toBeGreaterThan(1000);
    expect((await speaker(tab)).peak).toBeGreaterThan(PLAYING);
  });

  test('G9: the speaker socket reconnects after a drop and playback resumes', async ({
    page,
    baseURL
  }) => {
    const tab = await openSpeakerTab(page.context(), `${baseURL}/lab`);
    await tab.locator(LOGO).click();
    await waitForPlaying(tab);

    await tab.evaluate(() => (window as any).__spk.sockets[0].close());
    await expect
      .poll(async () => (await speaker(tab)).sockets, { timeout: 15000 })
      .toBe(2);
    const { bytes } = await speaker(tab);
    // After half a second of audio on the new socket, the player holds none from before the drop.
    await expect
      .poll(
        async () => {
          const now = await speaker(tab);
          return (
            now.bytes - bytes >= SPEAKER_BYTES_PER_SECOND / 2 &&
            now.peak > PLAYING
          );
        },
        { timeout: 10000 }
      )
      .toBe(true);
  });
});

/** Runs in the page before the app loads: adds a frame above the app at the top left corner. */
function addFrame(): void {
  if (window !== window.top) {
    return; // init scripts run in every frame, the added one too
  }
  document.addEventListener('DOMContentLoaded', () => {
    const frame = document.createElement('iframe');
    frame.srcdoc = '<p>frame</p>';
    frame.style.cssText =
      'position: fixed; left: 0; top: 0; width: 100px; height: 100px; z-index: 100000';
    document.body.appendChild(frame);
  });
}

// G1/G2 is the third case: a tab with no gesture stays silent while the tone arrives.
test.describe('autoplay', () => {
  // The tone starts after the gesture, so the first audio that arrives resumes the context.
  let writer: SpeakerWriter | undefined;

  test.afterEach(async () => {
    await writer?.stop();
    writer = undefined;
  });

  test('G2: after a click only inside a frame, the tab plays the tone', async ({
    page,
    baseURL
  }) => {
    const tab = await openSpeakerTab(
      page.context(),
      `${baseURL}/lab`,
      addFrame
    );
    // The mouse alone, with no locator: a locator evaluates in the page first.
    await tab.mouse.click(50, 50);

    writer = await SpeakerWriter.start();
    await waitForPlayingWithoutGesture(tab);
  });

  test('G2: a tab with no gesture plays the tone when the browser allows autoplay', async ({
    playwright,
    launchOptions,
    baseURL
  }) => {
    // Playwright refuses launchOptions in test.use inside a describe group.
    const browser = await playwright.chromium.launch({
      ...launchOptions,
      args: [
        ...(launchOptions.args ?? []),
        '--autoplay-policy=no-user-gesture-required'
      ]
    });
    try {
      const tab = await openSpeakerTab(
        await browser.newContext(),
        `${baseURL}/lab`
      );

      writer = await SpeakerWriter.start();
      await waitForPlayingWithoutGesture(tab);
    } finally {
      await browser.close();
    }
  });
});

/** A 440 Hz tone at TONE_AMPLITUDE as a 48 kHz 16-bit mono wav file. */
function toneWav(seconds: number): Buffer {
  const rate = 48000;
  const n = rate * seconds;
  const wav = Buffer.alloc(44 + n * 2);
  wav.write('RIFF', 0);
  wav.writeUInt32LE(36 + n * 2, 4);
  wav.write('WAVEfmt ', 8);
  wav.writeUInt32LE(16, 16); // fmt chunk size
  wav.writeUInt16LE(1, 20); // PCM
  wav.writeUInt16LE(1, 22); // mono
  wav.writeUInt32LE(rate, 24);
  wav.writeUInt32LE(rate * 2, 28); // bytes per second
  wav.writeUInt16LE(2, 32); // bytes per frame
  wav.writeUInt16LE(16, 34); // bits per sample
  wav.write('data', 36);
  wav.writeUInt32LE(n * 2, 40);
  for (let i = 0; i < n; i++) {
    const s = TONE_AMPLITUDE * Math.sin((2 * Math.PI * 440 * i) / rate);
    wav.writeInt16LE(Math.round(s * 32767), 44 + i * 2);
  }
  return wav;
}

test.describe('player', () => {
  test('ACC-PLAYER-55: the palette Stop All Audio runs the player with action stop', async ({
    page,
    baseURL
  }) => {
    await openLab(page, `${baseURL}/lab`);
    await page.keyboard.press('Control+Shift+C');
    const input = page.locator('.lm-CommandPalette-input');
    await input.fill('Stop All Audio');
    const item = page.locator('.lm-CommandPalette-item', {
      hasText: 'Stop All Audio'
    });
    await expect(item).toBeVisible();

    const posted = page.waitForRequest(
      request =>
        request.method() === 'POST' &&
        request.url().includes('jupyterlab-audio-extension/player') &&
        (request.postData() ?? '').includes('"stop"')
    );
    await item.click();
    const request = await posted;
    expect(JSON.parse(request.postData() as string)).toEqual({
      action: 'stop'
    });
  });

  test('ACC-CTRL-66/74/75/133: one pill holds the microphone and both controls, flat, and disabled while the player is idle', async ({
    page,
    baseURL
  }) => {
    await openLab(page, `${baseURL}/lab`);
    const pill = page.locator(STATUS);
    await expect(pill).toHaveClass(/jp-Audio-pill/);
    await expect(page.locator('.jp-Audio-playback')).toHaveCount(0);
    await expect(pill).toHaveAttribute('data-vc-player', 'idle');

    const mic = pill.locator('[data-vc-control="mic"]');
    const play = pill.locator('[data-vc-control="play"]');
    const pause = pill.locator('[data-vc-control="pause"]');
    await expect(mic).toBeVisible();
    await expect(play).toBeVisible();
    await expect(pause).toBeVisible();
    await expect(pill.locator('.jp-Audio-divider')).toHaveCount(3);

    // The smaller squircle: 4 px corners, 22 px controls and 15 px icons.
    expect(
      await pill.evaluate(el => getComputedStyle(el).borderTopLeftRadius)
    ).toBe('4px');
    const icon = mic.locator('svg');
    expect(await icon.evaluate(el => getComputedStyle(el).width)).toBe('15px');
    expect(await icon.evaluate(el => getComputedStyle(el).height)).toBe('15px');

    // The three segments sit inside the one pill, in a single row.
    const pillBox = (await pill.boundingBox())!;
    for (const control of [mic, play, pause]) {
      const box = (await control.boundingBox())!;
      expect(await control.evaluate(el => getComputedStyle(el).width)).toBe(
        '22px'
      );
      expect(box.x).toBeGreaterThanOrEqual(pillBox.x);
      expect(box.x + box.width).toBeLessThanOrEqual(
        pillBox.x + pillBox.width + 0.5
      );
      expect(box.y).toBeGreaterThanOrEqual(pillBox.y);
      expect(box.y + box.height).toBeLessThanOrEqual(
        pillBox.y + pillBox.height + 0.5
      );
    }

    await expect(play).toBeDisabled();
    await expect(pause).toBeDisabled();
    await expect(play).toHaveAttribute('data-vc-face', 'play');

    // The shallow chip (ACC-CTRL-81-BLOCK): the fill is the 50% layout-color1 mix, the
    // border paints the same colour, and the dividers stay visible against it.
    const resolved = await page.evaluate(() => {
      const probe = document.createElement('span');
      document.body.appendChild(probe);
      probe.style.backgroundColor =
        'color-mix(in srgb, var(--jp-layout-color1) 50%, var(--jp-layout-color2))';
      const fill = getComputedStyle(probe).backgroundColor;
      probe.style.backgroundColor = 'var(--jp-border-color0)';
      const divider = getComputedStyle(probe).backgroundColor;
      probe.remove();
      return { fill, divider };
    });
    const background = await pill.evaluate(
      el => getComputedStyle(el).backgroundColor
    );
    expect(background).not.toBe('rgba(0, 0, 0, 0)');
    expect(background).toBe(resolved.fill);
    expect(await pill.evaluate(el => getComputedStyle(el).borderTopColor)).toBe(
      background
    );
    const dividers = await pill.evaluate(el =>
      Array.from(
        el.querySelectorAll('.jp-Audio-divider'),
        node => getComputedStyle(node).backgroundColor
      )
    );
    expect(dividers).toHaveLength(3);
    for (const colour of dividers) {
      expect(colour).toBe(resolved.divider);
    }

    // Flat: every segment adds no tint of its own; the pill's fill shows through (ACC-CTRL-74).
    for (const control of [mic, play, pause]) {
      expect(
        await control.evaluate(el => getComputedStyle(el).backgroundColor)
      ).toBe('rgba(0, 0, 0, 0)');
    }
    await mic.hover();
    expect(await mic.evaluate(el => getComputedStyle(el).backgroundColor)).toBe(
      'rgba(0, 0, 0, 0)'
    );

    // ACC-CTRL-75: the idle microphone uses the controls' disabled colour; the streaming
    // green is measured in A2, where capture really streams (ACC-CTRL-81-BLOCK).
    const colours = await pill.evaluate(el => {
      const mic = el.querySelector('[data-vc-control="mic"]') as HTMLElement;
      const pause = el.querySelector(
        '[data-vc-control="pause"]'
      ) as HTMLButtonElement;
      return {
        disabled: getComputedStyle(pause).color,
        idle: getComputedStyle(mic).color
      };
    });
    expect(colours.idle).toBe(colours.disabled);
  });

  test('ACC-PLAYER-71/ACC-CTRL-77: a missing speaker sink shows the plain unavailable tooltip and leaves the chip unchanged', async ({
    page,
    baseURL
  }) => {
    await openLab(page, `${baseURL}/lab`);
    const pill = page.locator(STATUS);
    const play = pill.locator('[data-vc-control="play"]');
    // The first status response writes the tooltip.
    await expect(play).toHaveAttribute(
      'title',
      'Play - Audio output is unavailable'
    );
    await expect(play).not.toHaveClass(/jp-mod-error/);
    await expect(play).toHaveAttribute('data-vc-face', 'play');
    await expect(play).toBeDisabled();

    // The pill's chip stays unchanged: no warning class, the border still paints the fill.
    await expect(pill).not.toHaveClass(/jp-mod-sink-error/);
    expect(await pill.evaluate(el => getComputedStyle(el).borderTopColor)).toBe(
      await pill.evaluate(el => getComputedStyle(el).backgroundColor)
    );
  });

  test('ACC-CTRL-133-IDLE-CROSS: with a speaker FIFO and nothing to play, play and pause carry the cross and the microphone and gear do not', async ({
    page,
    baseURL
  }) => {
    // A stale FIFO from an interrupted run would already read ready.
    if (fs.existsSync(SPEAKER_FIFO)) {
      fs.unlinkSync(SPEAKER_FIFO);
    }
    await openLab(page, `${baseURL}/lab`);
    const pill = page.locator(STATUS);
    const play = pill.locator('[data-vc-control="play"]');
    const pause = pill.locator('[data-vc-control="pause"]');
    await expect(play).toHaveAttribute(
      'title',
      'Play - Audio output is unavailable'
    );

    expect(spawnSync('mkfifo', [SPEAKER_FIFO]).status).toBe(0);
    try {
      // Only the poll that read the FIFO writes the plain title; the same render ends the
      // settle and writes data-vc-system.
      await expect(play).toHaveAttribute('title', 'Play', { timeout: 10000 });
      await expect(pill).toHaveAttribute('data-vc-system', 'on');
      await expect(pill).toHaveAttribute('data-vc-player', 'idle');
      await expect(play).toBeDisabled();
      await expect(pause).toBeDisabled();

      const marks = await pill.evaluate(node => {
        const fill = getComputedStyle(node).backgroundColor;
        const read = (name: string) => {
          const el = node.querySelector(`[data-vc-control="${name}"]`)!;
          const before = getComputedStyle(el, '::before');
          const after = getComputedStyle(el, '::after');
          return {
            before: before.content,
            after: after.content,
            cutout: before.backgroundColor === fill,
            slash: after.backgroundColor === getComputedStyle(el).color
          };
        };
        return {
          mic: read('mic'),
          play: read('play'),
          pause: read('pause'),
          gear: read('gear')
        };
      });
      for (const crossed of [marks.play, marks.pause]) {
        expect(crossed.after).not.toBe('none');
        expect(crossed.cutout).toBe(true);
        expect(crossed.slash).toBe(true);
      }
      for (const plain of [marks.mic, marks.gear]) {
        expect(plain.before).toBe('none');
        expect(plain.after).toBe('none');
      }
    } finally {
      fs.unlinkSync(SPEAKER_FIFO);
    }
  });

  test('ACC-CTRL-132-FAULT-CROSS: a stopped marker crosses the microphone, play and pause, disables play and pause and leaves the gear unmarked', async ({
    page,
    baseURL
  }) => {
    if (fs.existsSync(SPEAKER_FIFO)) {
      fs.unlinkSync(SPEAKER_FIFO);
    }
    await openLab(page, `${baseURL}/lab`);
    const pill = page.locator(STATUS);
    const mic = pill.locator('[data-vc-control="mic"]');
    const play = pill.locator('[data-vc-control="play"]');
    const pause = pill.locator('[data-vc-control="pause"]');
    const gear = pill.locator('[data-vc-control="gear"]');
    await expect(play).toHaveAttribute(
      'title',
      'Play - Audio output is unavailable'
    );

    const marker = path.join(path.dirname(SINK), '.stopped');
    fs.writeFileSync(marker, '');
    try {
      // Only the poll that read the marker writes the shut-down title; the same render
      // writes data-vc-system, so the 30 s settle cannot satisfy this wait.
      await expect(play).toHaveAttribute(
        'title',
        'Play - Audio output is shut down',
        { timeout: 10000 }
      );
      await expect(pill).toHaveAttribute('data-vc-system', 'off');
      await expect(play).toBeDisabled();
      await expect(pause).toBeDisabled();
      await expect(mic).toBeEnabled();

      // Each audio control carries a chip-coloured cutout under a slash in its own colour.
      const pillFill = await pill.evaluate(
        el => getComputedStyle(el).backgroundColor
      );
      for (const control of [mic, play, pause]) {
        const marking = await control.evaluate(el => {
          const before = getComputedStyle(el, '::before');
          const after = getComputedStyle(el, '::after');
          return {
            cutout: before.backgroundColor,
            slashContent: after.content,
            slashColour: after.backgroundColor,
            controlColour: getComputedStyle(el).color
          };
        });
        expect(marking.slashContent).not.toBe('none');
        expect(marking.slashColour).toBe(marking.controlColour);
        expect(marking.cutout).toBe(pillFill);
      }
      expect(
        await gear.evaluate(el => getComputedStyle(el, '::after').content)
      ).toBe('none');
    } finally {
      fs.unlinkSync(marker);
    }
  });
});

/** A 48 kHz stereo 16-bit wav whose frame i is (1 + i % 32000, -(1 + i % 32000)): no zero frame. */
function rampWav(seconds: number): Buffer {
  const rate = 48000;
  const n = rate * seconds;
  const wav = Buffer.alloc(44 + n * 4);
  wav.write('RIFF', 0);
  wav.writeUInt32LE(36 + n * 4, 4);
  wav.write('WAVEfmt ', 8);
  wav.writeUInt32LE(16, 16); // fmt chunk size
  wav.writeUInt16LE(1, 20); // PCM
  wav.writeUInt16LE(2, 22); // stereo
  wav.writeUInt32LE(rate, 24);
  wav.writeUInt32LE(rate * 4, 28); // bytes per second
  wav.writeUInt16LE(4, 32); // bytes per frame
  wav.writeUInt16LE(16, 34); // bits per sample
  wav.write('data', 36);
  wav.writeUInt32LE(n * 4, 40);
  for (let i = 0; i < n; i++) {
    const v = 1 + (i % 32000);
    wav.writeInt16LE(v, 44 + i * 4);
    wav.writeInt16LE(-v, 46 + i * 4);
  }
  return wav;
}

/** The data of a PCM 2 ch 48 kHz 16-bit wav file. */
function wavFrames(file: string): Buffer {
  const wav = fs.readFileSync(file);
  expect(wav.toString('ascii', 0, 4)).toBe('RIFF');
  expect(wav.toString('ascii', 8, 12)).toBe('WAVE');
  let data: Buffer | null = null;
  for (let at = 12; at + 8 <= wav.length;) {
    const id = wav.toString('ascii', at, at + 4);
    const size = wav.readUInt32LE(at + 4);
    if (id === 'fmt ') {
      expect(wav.readUInt16LE(at + 8)).toBe(1); // PCM
      expect(wav.readUInt16LE(at + 10)).toBe(2);
      expect(wav.readUInt32LE(at + 12)).toBe(48000);
      expect(wav.readUInt16LE(at + 22)).toBe(16);
    } else if (id === 'data') {
      data = wav.subarray(at + 8, at + 8 + size);
    }
    at += 8 + size + (size % 2);
  }
  expect(data).not.toBeNull();
  return data as Buffer;
}

/** The frames of s16le stereo PCM that are not silence. */
function nonzeroFrames(pcm: Buffer): Buffer {
  const frames: Buffer[] = [];
  for (let at = 0; at + 4 <= pcm.length; at += 4) {
    if (pcm.readInt32LE(at) !== 0) {
      frames.push(pcm.subarray(at, at + 4));
    }
  }
  return Buffer.concat(frames);
}

/** Runs in the page: resolves when the speaker AudioContext runs. */
function awaitSpeakerRunning(): Promise<void> {
  const ctx = (window as any).__spk.ctx as AudioContext;
  return ctx.state === 'running'
    ? Promise.resolve()
    : new Promise(resolve =>
        ctx.addEventListener('statechange', () => {
          if (ctx.state === 'running') {
            resolve();
          }
        })
      );
}

test.describe('dump audio', () => {
  test('ACC-PLAYER-141: player play --debug --dump-audio writes a tab WAV holding the played audio', async ({
    page,
    baseURL,
    request,
    tmpPath
  }) => {
    // The test server's paplay is tests/bin/paplay, which writes the file into this FIFO.
    if (fs.existsSync(SPEAKER_FIFO)) {
      fs.unlinkSync(SPEAKER_FIFO);
    }
    expect(spawnSync('mkfifo', [SPEAKER_FIFO]).status).toBe(0);
    let report = '';
    try {
      const ramp = rampWav(1);
      await galata
        .newContentsHelper(request)
        .uploadContent(
          ramp.toString('base64'),
          'base64',
          `${tmpPath}/dump-ramp.wav`
        );
      const tab = await openSpeakerTab(page.context(), `${baseURL}/lab`);
      await tab.locator(LOGO).click();
      await tab.evaluate(awaitSpeakerRunning);
      // The dump's recording ends once the tab sent the ramp's frames back.
      await tab.evaluate(
        frames => {
          (window as any).__spk.tailFrames = frames;
        },
        (ramp.length - 44) / 4
      );

      // --force: the start gate has its own pytest; it keeps this play from racing the
      // tab's running report on /speaker (ACC-PLAYER-142).
      const child = spawn(
        process.env.PYTHON || 'python3',
        [
          '-m',
          'jupyterlab_audio_extension.cli',
          'player',
          'play',
          `${tmpPath}/dump-ramp.wav`,
          '--debug',
          '--dump-audio',
          '--force'
        ],
        {
          env: {
            ...process.env,
            JUPYTER_SERVER_URL: baseURL as string,
            JUPYTER_TOKEN: 'galata'
          }
        }
      );
      child.stdout.on('data', chunk => (report += chunk));
      child.stderr.on('data', chunk => (report += chunk));
      const code = await new Promise(resolve => child.on('close', resolve));
      expect(code).toBe(0);

      const server = /^dump play \d+ server: (.+)$/m.exec(report);
      const tabWav = /^dump play \d+ tab 0: (.+)$/m.exec(report);
      expect(server).not.toBeNull();
      expect(tabWav).not.toBeNull();
      const dir = path.join(
        process.env.HOME as string,
        '.cache',
        'jupyterlab_audio',
        'dumps'
      );
      for (const file of [server![1], tabWav![1]]) {
        expect(path.isAbsolute(file)).toBe(true);
        expect(path.dirname(file)).toBe(dir);
      }
      const played = ramp.subarray(44);
      expect(nonzeroFrames(wavFrames(server![1])).equals(played)).toBe(true);
      // The worklet's * 0x8000 inverts the / 0x8000, so the tab WAV holds the played audio
      // bit for bit, from its first frame.
      expect(nonzeroFrames(wavFrames(tabWav![1])).equals(played)).toBe(true);
    } finally {
      if (report) {
        test
          .info()
          .annotations.push({ type: 'dump report', description: report });
      }
      fs.unlinkSync(SPEAKER_FIFO);
    }
  });
});

/** Executes audio:player in the page: the state as JSON, or the rejection message. */
function playerExpression(body: object): string {
  return `window.jupyterapp.commands
    .execute('audio:player', ${JSON.stringify(body)})
    .then(state => JSON.stringify(state), e => e.message)`;
}

/**
 * The real chain, skipped unless VOICE_TEST_PULSE_SERVER names an isolated PulseAudio server
 * on which `jupyterlab_audio start` loaded the bridge for VOICE_TEST_SINK. paplay of
 * VOICE_TEST_PLAY_FILE into voiceout must be heard in the tab while the tab's microphone
 * streams into voicein.
 *
 *   A=$(mktemp -d /tmp/vcspk.XXXXXX) && mkdir $A/run
 *   PULSE_RUNTIME_PATH=$A PULSE_STATE_PATH=$A/state pulseaudio -n --daemonize=yes \
 *     --exit-idle-time=-1 --load=module-native-protocol-unix
 *   PULSE_SERVER=unix:$A/native python -c "import jupyterlab_audio_extension.cli as c; \
 *     c.PULSE_RUNTIME_PATH = '$A'; \
 *     raise SystemExit(c.main(['start', '-d', '--sink-path', '$A/run/pulseaudio.fifo']))"
 *   VOICE_TEST_PULSE_SERVER=unix:$A/native VOICE_TEST_SINK=$A/run/pulseaudio.fifo \
 *     VOICE_TEST_PLAY_FILE=<an mp3> jlpm playwright test -g "real chain"
 */
const PULSE_SERVER = process.env.VOICE_TEST_PULSE_SERVER;

test.describe('real chain', () => {
  test.skip(
    !PULSE_SERVER,
    'VOICE_TEST_PULSE_SERVER names no PulseAudio server'
  );

  test('G12/G13: paplay is heard in the tab while the microphone streams into voicein', async ({
    page,
    baseURL
  }) => {
    const tab = await openSpeakerTab(page.context(), `${baseURL}/lab`);
    const status = tab.locator(STATUS);
    await status.locator('[data-vc-control="mic"]').click(); // the one click: starts capture and lets the speaker play
    await expect(status).toHaveAttribute('data-vc-state', 'streaming', {
      timeout: 15000
    });

    const env = { ...process.env, PULSE_SERVER };
    const rec = spawn(
      'parec',
      [
        '-d',
        'voicein',
        '--raw',
        '--format=s16le',
        '--rate=16000',
        '--channels=1'
      ],
      { env }
    );
    let recBytes = 0;
    let recPeak = 0;
    let carry = Buffer.alloc(0);
    rec.stdout.on('data', (chunk: Buffer) => {
      recBytes += chunk.length;
      const data = Buffer.concat([carry, chunk]);
      const even = data.length - (data.length % 2);
      for (let i = 0; i < even; i += 2) {
        recPeak = Math.max(recPeak, Math.abs(data.readInt16LE(i)));
      }
      carry = data.subarray(even);
    });
    const play = spawn('paplay', [process.env.VOICE_TEST_PLAY_FILE as string], {
      env
    });
    try {
      await tab.waitForTimeout(1000);
      const t0 = Date.now();
      const bytes0 = recBytes;
      const tab0 = (await speaker(tab)).bytes;
      let peak = 0;
      while (Date.now() - t0 < 8000) {
        peak = Math.max(peak, (await speaker(tab)).peak);
        await tab.waitForTimeout(100);
      }
      const seconds = (Date.now() - t0) / 1000;
      const recRate = (recBytes - bytes0) / seconds;
      const tabRate = ((await speaker(tab)).bytes - tab0) / seconds;
      test.info().annotations.push({
        type: 'real chain over 8 s',
        description: `tab peak ${peak.toFixed(3)}, speaker ${Math.round(tabRate)} B/s; voicein ${Math.round(recRate)} B/s, peak ${recPeak}`
      });
      expect(peak).toBeGreaterThan(PLAYING);
      expect(Math.abs(recRate - BYTES_PER_SECOND)).toBeLessThan(
        BYTES_PER_SECOND * 0.15
      );
      expect(recPeak).toBeGreaterThan(1000); // the fake microphone's tone, not silence
    } finally {
      play.kill();
      rec.kill();
    }
  });

  test('ACC-PLAYER-51/59: the player plays a file at once and a tab that connects later hears it', async ({
    page,
    baseURL,
    request,
    tmpPath
  }) => {
    const wav = `${tmpPath}/player-tone.wav`;
    await galata
      .newContentsHelper(request)
      .uploadContent(toneWav(10).toString('base64'), 'base64', wav);

    const first = await openSpeakerTab(page.context(), `${baseURL}/lab`);
    await first.locator(LOGO).click();
    await expect
      .poll(async () => (await speaker(first)).state, { timeout: 10000 })
      .toBe('running');

    // force: the start gate has its own pytest; it keeps this play from racing the tab's
    // running report on /speaker (ACC-PLAYER-142).
    const played = await first.evaluate(
      playerExpression({ action: 'play', mode: 'now', path: wav, force: true })
    );
    const state = JSON.parse(played);
    expect(state.playing).toHaveLength(1);
    expect(state.playing[0].path).toContain('player-tone.wav');
    await waitForPlaying(first);

    // ACC-PLAYER-59: a tab opened after playback started hears the file as well.
    const later = await openSpeakerTab(page.context(), `${baseURL}/lab`);
    await later.locator(LOGO).click();
    await waitForPlaying(later);

    const stopped = JSON.parse(
      await first.evaluate(playerExpression({ action: 'stop' }))
    );
    expect(stopped.playing).toEqual([]);
    await expect
      .poll(async () => (await speaker(later)).peak, { timeout: 5000 })
      .toBe(0);
  });
});
