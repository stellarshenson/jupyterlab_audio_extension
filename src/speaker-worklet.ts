import {
  float32ToS16leStereo,
  s16leStereoToFloat32,
  SPEAKER_SAMPLE_RATE,
  SpeakerRing
} from './pcm';

/**
 * AudioWorklet processor that plays the speaker stream: each message is an ArrayBuffer of
 * s16le 48 kHz stereo PCM, queued in a ring buffer and played on the 48 kHz context.
 *
 * The source is shipped as a string and loaded via a Blob URL, as src/worklet.ts does.
 * It embeds the tested helpers from pcm.ts by their source text.
 *
 * During a dump (ACC-PLAYER-141) the tab posts true, and the processor then posts each
 * output render quantum as s16le stereo PCM until the tab posts false.
 */

export const SPEAKER_PROCESSOR_NAME = 'voice-speaker-processor';

export const SPEAKER_WORKLET_SOURCE = `
const s16leStereoToFloat32 = ${s16leStereoToFloat32};
const float32ToS16leStereo = ${float32ToS16leStereo};
const SpeakerRing = ${SpeakerRing};

class VoiceSpeakerProcessor extends AudioWorkletProcessor {
  constructor() {
    super();
    // 250 ms prebuffer, 500 ms cap
    this._ring = new SpeakerRing(${SPEAKER_SAMPLE_RATE / 4}, ${SPEAKER_SAMPLE_RATE / 2});
    this._recording = false;
    this.port.onmessage = ev => {
      if (typeof ev.data === 'boolean') {
        this._recording = ev.data;
        return;
      }
      const [left, right] = s16leStereoToFloat32(ev.data);
      this._ring.push(left, right);
      this._report();
    };
  }

  // Posts the ring counters to the tab only when one changed.
  _report() {
    const report = this._ring.report();
    if (report) {
      this.port.postMessage(report);
    }
  }

  process(inputs, outputs) {
    const output = outputs[0];
    this._ring.pull(output[0], output[1]);
    if (this._recording) {
      const pcm = float32ToS16leStereo(output[0], output[1]);
      this.port.postMessage(pcm, [pcm]);
    }
    this._report();
    return true;
  }
}

registerProcessor('${SPEAKER_PROCESSOR_NAME}', VoiceSpeakerProcessor);
`;

/**
 * Create an object URL for the speaker worklet module. Callers should revoke it once the
 * module has been added.
 */
export function speakerWorkletModuleUrl(): string {
  const blob = new Blob([SPEAKER_WORKLET_SOURCE], {
    type: 'application/javascript'
  });
  return URL.createObjectURL(blob);
}
