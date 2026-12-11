jest.mock('@jupyterlab/apputils', () => ({
  Notification: { emit: jest.fn(), dismiss: jest.fn() }
}));

import { Notification } from '@jupyterlab/apputils';

import { float32ToS16leStereo } from '../pcm';

import { Speaker } from '../speaker';

import {
  SPEAKER_PROCESSOR_NAME,
  SPEAKER_WORKLET_SOURCE
} from '../speaker-worklet';

/**
 * Playback lifecycle tests with minimal Web Audio + WebSocket fakes, as in
 * audio-capture.spec.ts. The fake context starts suspended and resumes only while
 * `allowed` is set, which stands in for the browser's autoplay policy.
 */

class FakeAudioContext {
  static last: FakeAudioContext;
  sampleRate: number;
  state = 'suspended';
  allowed = false;
  destination = {};
  onstatechange: (() => void) | null = null;
  audioWorklet = { addModule: jest.fn().mockResolvedValue(undefined) };
  resume = jest.fn(() => {
    if (this.allowed) {
      this.state = 'running';
      this.onstatechange?.();
    }
    return Promise.resolve();
  });
  constructor(opts: { sampleRate: number }) {
    this.sampleRate = opts.sampleRate;
    FakeAudioContext.last = this;
  }
}

class FakeWorkletNode {
  static last: FakeWorkletNode;
  port = { postMessage: jest.fn() };
  connect = jest.fn();
  constructor(
    public ctx: FakeAudioContext,
    public name: string,
    public options: { outputChannelCount: number[] }
  ) {
    FakeWorkletNode.last = this;
  }
}

class FakeWebSocket {
  static last: FakeWebSocket;
  static count = 0;
  url: string;
  binaryType = '';
  onopen: ((ev: unknown) => void) | null = null;
  onclose: ((ev: unknown) => void) | null = null;
  onmessage: ((ev: unknown) => void) | null = null;
  send = jest.fn();
  constructor(url: string) {
    this.url = url;
    FakeWebSocket.last = this;
    FakeWebSocket.count++;
  }
  /** test helper: simulate the server accepting the connection */
  _open(): void {
    this.onopen?.({});
  }
  /** test helper: simulate a binary message from the server */
  _message(data: ArrayBuffer): void {
    this.onmessage?.({ data });
  }
  /** test helper: simulate the connection closing from the server side */
  _drop(code: number): void {
    this.onclose?.({ code });
  }
}

const SETTINGS = {
  wsUrl: 'ws://localhost/',
  baseUrl: 'http://localhost/',
  token: 'secret-token'
} as any;

beforeEach(() => {
  (navigator as any).mediaDevices = { getUserMedia: jest.fn() };
  (globalThis as any).AudioContext = FakeAudioContext as any;
  (globalThis as any).AudioWorkletNode = FakeWorkletNode as any;
  (globalThis as any).WebSocket = FakeWebSocket as any;
  (globalThis as any).URL.createObjectURL = jest.fn(() => 'blob:fake');
  (globalThis as any).URL.revokeObjectURL = jest.fn();
});

describe('Speaker', () => {
  it('plays a 48 kHz stereo worklet into the destination from the /speaker socket', async () => {
    await new Speaker(SETTINGS).start();
    const ctx = FakeAudioContext.last;
    const node = FakeWorkletNode.last;

    expect(ctx.sampleRate).toBe(48000);
    expect(node.name).toBe(SPEAKER_PROCESSOR_NAME);
    expect(node.options.outputChannelCount).toEqual([2]);
    expect(node.connect).toHaveBeenCalledWith(ctx.destination);
    expect(FakeWebSocket.last.url).toContain(
      'jupyterlab-audio-extension/speaker'
    );
    expect(FakeWebSocket.last.url).toContain('token=secret-token');
    expect(FakeWebSocket.last.binaryType).toBe('arraybuffer');
    expect((navigator as any).mediaDevices.getUserMedia).not.toHaveBeenCalled();
  });

  it('resumes when audio arrives and posts the audio held meanwhile once it runs', async () => {
    await new Speaker(SETTINGS).start();
    const ctx = FakeAudioContext.last;
    const port = FakeWorkletNode.last.port;
    FakeWebSocket.last._open();
    const first = new ArrayBuffer(8);
    const second = new ArrayBuffer(8);

    FakeWebSocket.last._message(first);
    expect(ctx.resume).toHaveBeenCalledTimes(2); // at start, and on arrival
    FakeWebSocket.last._message(second);
    expect(port.postMessage).not.toHaveBeenCalled();

    // The browser grants the pending resume.
    ctx.state = 'running';
    ctx.onstatechange?.();
    expect(port.postMessage.mock.calls).toEqual([
      [first, [first]],
      [second, [second]]
    ]);
    const third = new ArrayBuffer(8);
    FakeWebSocket.last._message(third);
    expect(port.postMessage).toHaveBeenLastCalledWith(third, [third]);
  });

  it('ACC-SPEAK-143: keeps the first 0.5 s of audio that arrives while the context is not running, plays it from the first chunk once it runs, and still cues', async () => {
    const clock = jest.spyOn(performance, 'now').mockReturnValue(1000);
    const emit = Notification.emit as jest.Mock;
    emit.mockClear().mockReturnValueOnce('cue');
    await new Speaker(SETTINGS).start();
    const ctx = FakeAudioContext.last;
    const port = FakeWorkletNode.last.port;
    FakeWebSocket.last._open();
    for (const now of [1000, 1250, 1500, 1750, 2000]) {
      clock.mockReturnValue(now);
      FakeWebSocket.last._message(new Float64Array([now]).buffer); // carries its arrival time
    }
    expect(emit).toHaveBeenCalledTimes(1);
    expect(emit).toHaveBeenCalledWith(
      'This tab is not playing audio: the browser blocks sound until you click or press a key in this tab.',
      'info',
      { autoClose: false }
    );

    // The context runs 1 s after the first chunk arrived.
    ctx.allowed = true;
    document.dispatchEvent(new Event('keydown'));
    const calls = port.postMessage.mock.calls;
    // toEqual finds every ArrayBuffer equal, so the chunks are told apart by their content.
    expect(calls.map(([pcm]) => new Float64Array(pcm)[0])).toEqual([
      1000, 1250, 1500
    ]);
    for (const [pcm, transfer] of calls) {
      expect(transfer).toHaveLength(1);
      expect(transfer[0]).toBe(pcm);
    }
    clock.mockRestore();
  });

  it('ACC-SPEAK-143: drops held audio whose first chunk arrived more than 1 s before the context runs, plays it from the first chunk within 1 s, and still cues', async () => {
    const clock = jest.spyOn(performance, 'now');
    const emit = Notification.emit as jest.Mock;
    try {
      for (const [runsAt, held] of [
        [1900, [1000, 1250]], // 0.9 s after the first chunk
        [2100, []], // 1.1 s
        [1000 + 30 * 60 * 1000, []] // 30 min
      ] as [number, number[]][]) {
        clock.mockReturnValue(1000);
        emit.mockClear().mockReturnValueOnce('cue');
        await new Speaker(SETTINGS).start();
        const ctx = FakeAudioContext.last;
        const port = FakeWorkletNode.last.port;
        const times = (): number[] =>
          port.postMessage.mock.calls.map(([pcm]) => new Float64Array(pcm)[0]);
        FakeWebSocket.last._open();
        for (const now of [1000, 1250, 1600]) {
          clock.mockReturnValue(now);
          FakeWebSocket.last._message(new Float64Array([now]).buffer); // carries its arrival time
        }
        expect(emit).toHaveBeenCalledTimes(1); // the 1600 chunk is dropped
        expect(emit).toHaveBeenCalledWith(
          'This tab is not playing audio: the browser blocks sound until you click or press a key in this tab.',
          'info',
          { autoClose: false }
        );

        clock.mockReturnValue(runsAt);
        ctx.allowed = true;
        document.dispatchEvent(new Event('keydown'));
        expect(times()).toEqual(held);
        FakeWebSocket.last._message(new Float64Array([runsAt]).buffer);
        expect(times()).toEqual([...held, runsAt]); // live audio still plays
      }
    } finally {
      clock.mockRestore();
    }
  });

  it('DEF-SPEAK-46: drops held audio more than 1 s old when new audio arrives and holds the new audio from its first chunk', async () => {
    const clock = jest.spyOn(performance, 'now');
    const emit = Notification.emit as jest.Mock;
    try {
      for (const [arrivals, runsAt, held] of [
        // two sounds 60 s apart; the context runs 0.3 s after the second began
        [[1000, 1250, 61000, 61250], 61300, [61000, 61250]],
        // one continuous sound; the context runs 2 s after it began: held again from 2250
        [
          [1000, 1250, 1500, 1750, 2000, 2250, 2500, 2750],
          3000,
          [2250, 2500, 2750]
        ]
      ] as [number[], number, number[]][]) {
        clock.mockReturnValue(1000);
        emit.mockClear().mockReturnValueOnce('cue');
        await new Speaker(SETTINGS).start();
        const ctx = FakeAudioContext.last;
        const port = FakeWorkletNode.last.port;
        const times = (): number[] =>
          port.postMessage.mock.calls.map(([pcm]) => new Float64Array(pcm)[0]);
        FakeWebSocket.last._open();
        for (const now of arrivals) {
          clock.mockReturnValue(now);
          FakeWebSocket.last._message(new Float64Array([now]).buffer); // carries its arrival time
        }
        expect(emit).toHaveBeenCalledTimes(1); // the cue still shows

        clock.mockReturnValue(runsAt);
        ctx.allowed = true;
        document.dispatchEvent(new Event('keydown'));
        expect(times()).toEqual(held);
        FakeWebSocket.last._message(new Float64Array([runsAt]).buffer);
        expect(times()).toEqual([...held, runsAt]); // live audio still plays
      }
    } finally {
      clock.mockRestore();
    }
  });

  it('cues once when a suspended tab drops audio, and again after a later suspension', async () => {
    const clock = jest.spyOn(performance, 'now').mockReturnValue(1000);
    const emit = Notification.emit as jest.Mock;
    const dismiss = Notification.dismiss as jest.Mock;
    emit.mockClear().mockReturnValueOnce('cue-1').mockReturnValueOnce('cue-2');
    dismiss.mockClear();
    await new Speaker(SETTINGS).start();
    const ctx = FakeAudioContext.last;
    FakeWebSocket.last._open();
    FakeWebSocket.last._message(new ArrayBuffer(8));
    expect(emit).not.toHaveBeenCalled();

    clock.mockReturnValue(1600);
    FakeWebSocket.last._message(new ArrayBuffer(8)); // 0.6 s after the first: dropped
    expect(emit).toHaveBeenCalledTimes(1);
    expect(emit).toHaveBeenCalledWith(
      'This tab is not playing audio: the browser blocks sound until you click or press a key in this tab.',
      'info',
      { autoClose: false }
    );

    clock.mockReturnValue(2300);
    FakeWebSocket.last._message(new ArrayBuffer(8));
    expect(emit).toHaveBeenCalledTimes(1); // one cue per suspension episode

    ctx.state = 'running';
    ctx.onstatechange?.();
    expect(dismiss).toHaveBeenCalledWith('cue-1'); // the cue goes with its cause
    ctx.state = 'suspended';
    clock.mockReturnValue(3000);
    FakeWebSocket.last._message(new ArrayBuffer(8));
    clock.mockReturnValue(3600);
    FakeWebSocket.last._message(new ArrayBuffer(8));
    expect(emit).toHaveBeenCalledTimes(2); // a new suspension cues again
    ctx.state = 'running';
    ctx.onstatechange?.();
    expect(dismiss).toHaveBeenCalledWith('cue-2');
    clock.mockRestore();
  });

  it('resumes on arrival at most once per 0.5 s while the browser refuses', async () => {
    const clock = jest.spyOn(performance, 'now').mockReturnValue(1000);
    await new Speaker(SETTINGS).start();
    const ctx = FakeAudioContext.last;
    FakeWebSocket.last._open();

    for (const now of [1000, 1250, 1500]) {
      clock.mockReturnValue(now);
      FakeWebSocket.last._message(new ArrayBuffer(8));
    }
    expect(ctx.resume).toHaveBeenCalledTimes(2); // at start, and at 1000
    clock.mockReturnValue(1501);
    FakeWebSocket.last._message(new ArrayBuffer(8));
    expect(ctx.resume).toHaveBeenCalledTimes(3);
    clock.mockRestore();
  });

  it('resumes on the next pointerdown or keydown, in the capture phase, until it runs', async () => {
    await new Speaker(SETTINGS).start();
    const ctx = FakeAudioContext.last;
    expect(ctx.resume).toHaveBeenCalledTimes(1); // at start, no gesture yet

    // A page handler that stops propagation does not hide the gesture.
    const target = document.body.appendChild(document.createElement('div'));
    target.addEventListener('pointerdown', ev => ev.stopPropagation());
    target.dispatchEvent(new Event('pointerdown', { bubbles: true }));
    expect(ctx.resume).toHaveBeenCalledTimes(2);
    expect(ctx.state).toBe('suspended');

    ctx.allowed = true;
    document.dispatchEvent(new Event('keydown'));
    expect(ctx.state).toBe('running');

    document.dispatchEvent(new Event('pointerdown'));
    document.dispatchEvent(new Event('keydown'));
    expect(ctx.resume).toHaveBeenCalledTimes(3); // listeners removed once running
    target.remove();
  });

  it('relays the server record message to the worklet, sends the recorded PCM on the socket and stops recording when the socket closes', async () => {
    jest.useFakeTimers(); // holds the reconnect after the drop
    try {
      await new Speaker(SETTINGS).start();
      const ctx = FakeAudioContext.last;
      const ws = FakeWebSocket.last;
      const port = FakeWorkletNode.last.port as any;
      ws._open();

      ws.onmessage?.({ data: '{"record":true}' });
      expect(ctx.state).toBe('suspended');
      expect(port.postMessage.mock.calls).toEqual([[true]]);
      const audio = new ArrayBuffer(8);
      ws._message(audio); // binary still waits in the held audio
      expect(port.postMessage.mock.calls).toEqual([[true]]);
      ctx.state = 'running';
      ctx.onstatechange?.();
      expect(port.postMessage.mock.calls).toEqual([[true], [audio, [audio]]]);

      ws.send.mockClear();
      const recorded = new ArrayBuffer(512);
      port.onmessage({ data: recorded });
      expect(ws.send).toHaveBeenCalledTimes(1);
      expect(ws.send.mock.calls[0][0]).toBe(recorded);
      const counters = { underruns: 1, skips: 0, refills: 1, playing: true };
      port.onmessage({ data: counters });
      expect(JSON.parse(ws.send.mock.calls[1][0])).toEqual({
        ...counters,
        sampleRate: 48000,
        running: true
      });

      ws._drop(1006);
      expect(port.postMessage).toHaveBeenLastCalledWith(false);
    } finally {
      jest.useRealTimers();
    }
  });

  it('reconnects with a backoff of 500 ms doubling to 10 s', async () => {
    jest.useFakeTimers();
    try {
      await new Speaker(SETTINGS).start();
      const expectReconnectAfter = (ms: number): void => {
        const before = FakeWebSocket.count;
        FakeWebSocket.last._drop(1006);
        jest.advanceTimersByTime(ms - 1);
        expect(FakeWebSocket.count).toBe(before);
        jest.advanceTimersByTime(1);
        expect(FakeWebSocket.count).toBe(before + 1);
      };

      FakeWebSocket.last._open();
      for (const ms of [500, 1000, 2000, 4000, 8000, 10000, 10000]) {
        expectReconnectAfter(ms);
      }
      FakeWebSocket.last._open(); // a successful connection resets the backoff
      expectReconnectAfter(500);
    } finally {
      jest.useRealTimers();
    }
  });
});

describe('ring counters', () => {
  it('reports the ring counters with the sample rate on the /speaker socket when it opens and when they change', async () => {
    jest.useFakeTimers(); // holds the reconnect after the drop
    try {
      await new Speaker(SETTINGS).start();
      const ws = FakeWebSocket.last;
      const port = FakeWorkletNode.last.port as any;
      const sent = (): unknown[] =>
        ws.send.mock.calls.map((call: string[]) => JSON.parse(call[0]));

      ws._open();
      expect(sent()).toEqual([
        {
          underruns: 0,
          skips: 0,
          refills: 0,
          playing: false,
          sampleRate: 48000,
          running: false
        }
      ]);

      const counters = { underruns: 1, skips: 2, refills: 3, playing: true };
      port.onmessage({ data: counters });
      expect(sent()[1]).toEqual({
        ...counters,
        sampleRate: 48000,
        running: false
      });

      ws._drop(1006);
      port.onmessage({ data: { ...counters, underruns: 2 } });
      expect(ws.send).toHaveBeenCalledTimes(2); // nothing while closed
    } finally {
      jest.useRealTimers();
    }
  });

  it('ACC-PLAYER-142: reports whether its AudioContext runs when the socket opens and at every state change', async () => {
    await new Speaker(SETTINGS).start();
    const ctx = FakeAudioContext.last;
    const ws = FakeWebSocket.last;
    const last = (): unknown =>
      JSON.parse(ws.send.mock.calls[ws.send.mock.calls.length - 1][0]);

    ws._open();
    expect(last()).toEqual({
      underruns: 0,
      skips: 0,
      refills: 0,
      playing: false,
      sampleRate: 48000,
      running: false
    });
    ctx.allowed = true;
    document.dispatchEvent(new Event('keydown'));
    expect(last()).toMatchObject({ running: true });
    ctx.state = 'suspended';
    ctx.onstatechange?.();
    expect(last()).toMatchObject({ running: false });
  });
});

describe('speaker worklet', () => {
  /** A processor of the shipped worklet source, with a recording port. */
  function processor(): any {
    let Processor: any;
    class FakeProcessor {
      port: any = { postMessage: jest.fn() };
    }
    // jest --coverage instruments the pcm.ts helpers the source embeds by their text.
    const covNames = [
      ...new Set(SPEAKER_WORKLET_SOURCE.match(/\bcov_\w+/g) ?? [])
    ];
    const inert: any = new Proxy(() => undefined, {
      get: (_target, key) => (key === Symbol.toPrimitive ? () => 0 : inert),
      set: () => true,
      apply: () => inert
    });
    new Function(
      'AudioWorkletProcessor',
      'registerProcessor',
      ...covNames,
      SPEAKER_WORKLET_SOURCE
    )(
      FakeProcessor,
      (name: string, cls: any) => {
        Processor = cls;
      },
      ...covNames.map(() => inert)
    );
    return new Processor();
  }

  it('records its output only between record true and false and outputs the same samples', () => {
    const recorder = processor();
    const other = processor();
    // 0.3 s of distinct nonzero frames: past the 250 ms prebuffer, so every quantum plays
    const pcm = new ArrayBuffer(14400 * 4);
    const view = new DataView(pcm);
    for (let i = 0; i < 14400; i++) {
      view.setInt16(i * 4, 1 + i, true);
      view.setInt16(i * 4 + 2, -1 - i, true);
    }
    recorder.port.onmessage({ data: pcm.slice(0) });
    other.port.onmessage({ data: pcm.slice(0) });
    const buffers = (p: any): ArrayBuffer[] =>
      p.port.postMessage.mock.calls
        .map((call: any[]) => call[0])
        .filter((data: unknown) => data instanceof ArrayBuffer);

    const quanta: number[] = [];
    const expected: number[] = [];
    for (let q = 0; q < 100; q++) {
      if (q === 10) {
        recorder.port.onmessage({ data: true });
      }
      if (q === 60) {
        recorder.port.onmessage({ data: false });
      }
      const heard = [new Float32Array(128), new Float32Array(128)];
      const plain = [new Float32Array(128), new Float32Array(128)];
      const before = buffers(recorder).length;
      recorder.process([], [heard]);
      other.process([], [plain]);
      expect(heard).toEqual(plain);
      if (buffers(recorder).length > before) {
        quanta.push(q);
        expected.push(
          ...new Uint8Array(float32ToS16leStereo(heard[0], heard[1]))
        );
      }
    }

    expect(quanta).toEqual(Array.from({ length: 50 }, (_, i) => 10 + i));
    const posted: number[] = [];
    for (const buffer of buffers(recorder)) {
      posted.push(...new Uint8Array(buffer));
    }
    expect(posted).toEqual(expected);
    expect(buffers(other)).toEqual([]);
    for (const [data] of other.port.postMessage.mock.calls) {
      expect(Object.keys(data)).toEqual([
        'underruns',
        'skips',
        'refills',
        'playing'
      ]);
    }
  });
});

describe('retired file playback', () => {
  it('the speaker no longer exposes playFile or stopFiles', () => {
    const speaker = new Speaker(SETTINGS) as any;
    expect(speaker.playFile).toBeUndefined();
    expect(speaker.stopFiles).toBeUndefined();
  });
});
