import { Notification } from '@jupyterlab/apputils';

import { ServerConnection } from '@jupyterlab/services';

import { SPEAKER_SAMPLE_RATE } from './pcm';

import { audioCaptureWsUrl } from './request';

import {
  SPEAKER_PROCESSOR_NAME,
  speakerWorkletModuleUrl
} from './speaker-worklet';

import { BASE_BACKOFF_MS, MAX_BACKOFF_MS } from './audio-capture';

const GESTURE_EVENTS = ['pointerdown', 'keydown'];
// While the context is not running, the audio that arrives this long after the first held
// chunk is kept and later audio is dropped; held audio whose first chunk arrived more than
// 2 x HOLD_MS (1 s) earlier is dropped when the context runs or new audio arrives
// (ACC-SPEAK-143).
const HOLD_MS = 500;

/**
 * Plays the container's default PulseAudio sink in this tab: the /speaker websocket feeds
 * a 48 kHz AudioWorklet player connected to the AudioContext destination. Always on,
 * independent of capture: its own AudioContext and socket, no microphone. During a dump
 * (ACC-PLAYER-141) it sends the worklet's output back on the socket as binary.
 */
export class Speaker {
  constructor(serverSettings: ServerConnection.ISettings) {
    this._serverSettings = serverSettings;
  }

  async start(): Promise<void> {
    const ctx = new AudioContext({ sampleRate: SPEAKER_SAMPLE_RATE });
    this._ctx = ctx;
    const url = speakerWorkletModuleUrl();
    try {
      await ctx.audioWorklet.addModule(url);
    } finally {
      URL.revokeObjectURL(url);
    }
    this._node = new AudioWorkletNode(ctx, SPEAKER_PROCESSOR_NAME, {
      outputChannelCount: [2]
    });
    this._node.connect(ctx.destination);
    // The worklet posts its ring counters when one changes; the server keeps the latest.
    this._node.port.onmessage = (ev: MessageEvent) => {
      if (ev.data instanceof ArrayBuffer) {
        this._ws?.send(ev.data); // the recorded output of a dump
        return;
      }
      this._counters = ev.data;
      this._report();
    };
    ctx.onstatechange = this._onStateChange;
    this._onStateChange();
    this._resume(); // starts at once when the page already has sticky activation
    this._connect();
  }

  // While the context is suspended, the next pointerdown or keydown resumes it.
  private _onStateChange = (): void => {
    for (const type of GESTURE_EVENTS) {
      if (this._ctx.state !== 'running') {
        document.addEventListener(type, this._resume, true);
      } else {
        document.removeEventListener(type, this._resume, true);
      }
    }
    if (this._ctx.state === 'running') {
      if (this._cueId) {
        Notification.dismiss(this._cueId);
        this._cueId = null;
      }
    }
    this._play();
    this._report();
  };

  /**
   * Posts the held audio to the player once the context runs, from the first held sample.
   * Held audio whose first chunk arrived more than 2 x HOLD_MS (1 s) earlier is dropped when
   * the context runs or new audio arrives; the new audio is then held from its first chunk.
   * Until the context runs it keeps the first HOLD_MS of held audio, drops later audio and
   * resumes the context, at most once per HOLD_MS, because the browser logs a warning for
   * every resume it refuses.
   */
  private _play(): void {
    const now = performance.now();
    if (
      this._ctx.state !== 'running' &&
      !this._cueId &&
      this._held.some(chunk => now - chunk.at > HOLD_MS)
    ) {
      // Later or expired audio is dropped below; say why the tab is silent, once per suspension.
      this._cueId = Notification.emit(
        'This tab is not playing audio: the browser blocks sound until you click or press a key in this tab.',
        'info',
        { autoClose: false }
      );
    }
    // Held audio whose first chunk waited over 1 s (2 x HOLD_MS) is dropped; only a chunk
    // that just arrived lies past its hold, and it starts a new hold (ACC-SPEAK-143).
    if (this._held.length && now - this._held[0].at > 2 * HOLD_MS) {
      this._held = this._held.filter(
        chunk => chunk.at - this._held[0].at > HOLD_MS
      );
    }
    this._held = this._held.filter(
      chunk => chunk.at - this._held[0].at <= HOLD_MS
    );
    if (this._ctx.state === 'running') {
      for (const { pcm } of this._held) {
        this._node.port.postMessage(pcm, [pcm]);
      }
      this._held = [];
    } else if (this._held.length && now - this._resumedAt > HOLD_MS) {
      this._resumedAt = now;
      this._resume();
    }
  }

  private _resume = (): void => {
    // Without a user gesture the browser keeps the context suspended; the next gesture or
    // arriving audio retries.
    this._ctx.resume().catch(() => undefined);
  };

  private _connect(): void {
    const ws = new WebSocket(
      audioCaptureWsUrl(this._serverSettings, 'speaker')
    );
    ws.binaryType = 'arraybuffer';
    ws.onopen = () => {
      this._backoff = BASE_BACKOFF_MS;
      this._ws = ws;
      this._report();
    };
    ws.onmessage = (ev: MessageEvent) => {
      if (typeof ev.data === 'string') {
        // The server starts and stops the recording of a dump with JSON text.
        this._node.port.postMessage(JSON.parse(ev.data).record === true);
        return;
      }
      this._held.push({ pcm: ev.data as ArrayBuffer, at: performance.now() });
      this._play();
    };
    ws.onclose = () => {
      this._ws = null;
      this._node.port.postMessage(false);
      const delay = this._backoff;
      this._backoff = Math.min(this._backoff * 2, MAX_BACKOFF_MS);
      window.setTimeout(() => this._connect(), delay);
    };
  }

  /**
   * Sends the ring counters, the sample rate (ACC-PLAYER-135) and whether the AudioContext
   * runs (ACC-PLAYER-142) on the open /speaker socket.
   */
  private _report(): void {
    this._ws?.send(
      JSON.stringify({
        ...this._counters,
        sampleRate: this._ctx.sampleRate,
        running: this._ctx.state === 'running'
      })
    );
  }

  private readonly _serverSettings: ServerConnection.ISettings;
  private _ws: WebSocket | null = null;
  private _counters = { underruns: 0, skips: 0, refills: 0, playing: false };
  private _ctx!: AudioContext;
  private _node!: AudioWorkletNode;
  private _backoff = BASE_BACKOFF_MS;
  private _held: { pcm: ArrayBuffer; at: number }[] = [];
  private _resumedAt = -Infinity;
  private _cueId: string | null = null;
}
