import {
  float32ToS16leStereo,
  floatToS16LE,
  Framer,
  FRAME_BYTES,
  FRAME_SAMPLES,
  s16leStereoToFloat32,
  SpeakerRing
} from '../pcm';

describe('floatToS16LE', () => {
  it('maps full scale to the int16 range, little-endian (B2)', () => {
    const buf = floatToS16LE(Float32Array.from([1, -1, 0, 0.5]));
    const view = new DataView(buf);
    expect(buf.byteLength).toBe(8);
    expect(view.getInt16(0, true)).toBe(32767); // +1.0 -> 0x7FFF
    expect(view.getInt16(2, true)).toBe(-32768); // -1.0 -> -0x8000
    expect(view.getInt16(4, true)).toBe(0);
    expect(view.getInt16(6, true)).toBe(Math.round(0.5 * 0x7fff));
    // little-endian byte order for +1.0 (0x7FFF): low byte first
    const bytes = new Uint8Array(buf);
    expect(bytes[0]).toBe(0xff);
    expect(bytes[1]).toBe(0x7f);
  });

  it('clamps out-of-range samples', () => {
    const view = new DataView(floatToS16LE(Float32Array.from([2, -2])));
    expect(view.getInt16(0, true)).toBe(32767);
    expect(view.getInt16(2, true)).toBe(-32768);
  });
});

describe('Framer', () => {
  it('emits a fixed-size frame only once full (B3)', () => {
    const framer = new Framer();
    expect(framer.push(new Float32Array(FRAME_SAMPLES - 1))).toHaveLength(0);
    const frames = framer.push(new Float32Array(1));
    expect(frames).toHaveLength(1);
    expect(frames[0].byteLength).toBe(FRAME_BYTES);
  });

  it('splits a long chunk into whole frames and keeps the remainder', () => {
    const framer = new Framer();
    const frames = framer.push(new Float32Array(FRAME_SAMPLES * 2 + 5));
    expect(frames).toHaveLength(2);
    frames.forEach(f => expect(f.byteLength).toBe(FRAME_BYTES));
    // the 5 leftover samples are buffered; one more near-frame completes it
    expect(framer.push(new Float32Array(FRAME_SAMPLES - 5))).toHaveLength(1);
  });
});

describe('s16leStereoToFloat32', () => {
  it('splits interleaved s16le stereo into channels scaled to [-1, 1)', () => {
    // two frames, little-endian: (L 0x7FFF, R 0x8000), (L 0x4000, R 0xC000)
    const pcm = Uint8Array.from([
      0xff, 0x7f, 0x00, 0x80, 0x00, 0x40, 0x00, 0xc0
    ]);
    const [left, right] = s16leStereoToFloat32(pcm.buffer);
    expect(Array.from(left)).toEqual([32767 / 32768, 0.5]);
    expect(Array.from(right)).toEqual([-1, -0.5]);
  });
});

describe('SpeakerRing', () => {
  // prebuffer 4 frames, capacity 8 frames, render quantum 2 frames
  const pull = (ring: SpeakerRing): number[][] => {
    const left = new Float32Array(2).fill(9);
    const right = new Float32Array(2).fill(9);
    ring.pull(left, right);
    return [Array.from(left), Array.from(right)];
  };
  const push = (ring: SpeakerRing, values: number[]): void =>
    ring.push(
      Float32Array.from(values),
      Float32Array.from(values.map(v => -v))
    );

  it('stays silent until the prebuffer is full, then plays in order', () => {
    const ring = new SpeakerRing(4, 8);
    push(ring, [1, 2, 3]);
    expect(pull(ring)).toEqual([
      [0, 0],
      [0, 0]
    ]);
    push(ring, [4]);
    expect(pull(ring)).toEqual([
      [1, 2],
      [-1, -2]
    ]);
    expect(pull(ring)).toEqual([
      [3, 4],
      [-3, -4]
    ]);
  });

  it('outputs silence on an underrun and prebuffers again before playing', () => {
    const ring = new SpeakerRing(4, 8);
    push(ring, [1, 2, 3, 4, 5]);
    pull(ring);
    pull(ring);
    expect(pull(ring)).toEqual([
      [0, 0],
      [0, 0]
    ]); // one frame left: underrun
    push(ring, [6, 7]);
    expect(pull(ring)).toEqual([
      [0, 0],
      [0, 0]
    ]); // three frames queued, below the prebuffer
    push(ring, [8]);
    expect(pull(ring)).toEqual([
      [5, 6],
      [-5, -6]
    ]);
  });

  it('ACC-SPEAK-33: once playing, an overflow drops the oldest frames', () => {
    const ring = new SpeakerRing(4, 8);
    push(ring, [1, 2, 3, 4]);
    expect(pull(ring)).toEqual([
      [1, 2],
      [-1, -2]
    ]); // playing
    push(ring, [5, 6, 7, 8, 9, 10, 11, 12]);
    expect([pull(ring), pull(ring), pull(ring), pull(ring)]).toEqual([
      [
        [5, 6],
        [-5, -6]
      ],
      [
        [7, 8],
        [-7, -8]
      ],
      [
        [9, 10],
        [-9, -10]
      ],
      [
        [11, 12],
        [-11, -12]
      ]
    ]);
    expect(pull(ring)).toEqual([
      [0, 0],
      [0, 0]
    ]);
    expect(ring.report()?.skips).toBe(1);
  });

  it.each([0.4, 0.6, 0.8, 1])(
    'DEF-SPEAK-43, ACC-SPEAK-33: a %s s burst into an idle ring plays from its first frame and drops the frames past 0.5 s',
    seconds => {
      // the worklet's ring: 250 ms prebuffer, 500 ms capacity at 48 kHz
      const ring = new SpeakerRing(12000, 24000);
      const n = Math.round(seconds * 48000);
      for (let start = 0; start < n; start += 960) {
        const values = Array.from(
          { length: Math.min(960, n - start) },
          (_, i) => start + i + 1
        );
        push(ring, values);
      }
      const heard: number[] = [];
      for (let q = 0; q <= Math.ceil(n / 128); q++) {
        const left = new Float32Array(128);
        ring.pull(left, new Float32Array(128));
        heard.push(...Array.from(left).filter(v => v !== 0));
      }
      const k = heard.length;
      expect(heard).toEqual(Array.from({ length: k }, (_, i) => i + 1));
      expect(k).toBeGreaterThanOrEqual(14400); // the first 300 ms play
      expect(k).toBeLessThanOrEqual(24000); // no frame past 500 ms
      expect(ring.skips > 0).toBe(n > 24000);
    }
  );

  it('counts underruns, overflow skips and refills on a deterministic trace', () => {
    const ring = new SpeakerRing(4, 8);
    expect(ring.report()).toBeNull();
    push(ring, [1, 2, 3, 4]);
    pull(ring); // the prebuffer is full: refill 1
    expect(ring.report()).toEqual({
      underruns: 0,
      skips: 0,
      refills: 1,
      playing: true
    });
    expect(ring.report()).toBeNull(); // no change since the last report
    pull(ring);
    pull(ring); // nothing left: underrun 1
    push(ring, [1, 2, 3, 4, 5, 6, 7, 8, 9, 10]); // two frames over capacity: one skip
    pull(ring); // refill 2
    expect(ring.report()).toEqual({
      underruns: 1,
      skips: 1,
      refills: 2,
      playing: true
    });
  });
});

describe('float32ToS16leStereo', () => {
  it('is the exact inverse of s16leStereoToFloat32', () => {
    // every int16 value on the left, the same values reversed on the right
    const pcm = new ArrayBuffer(65536 * 4);
    const view = new DataView(pcm);
    for (let i = 0; i < 65536; i++) {
      view.setInt16(i * 4, i - 32768, true);
      view.setInt16(i * 4 + 2, 32767 - i, true);
    }
    const [left, right] = s16leStereoToFloat32(pcm);
    expect(new Uint8Array(float32ToS16leStereo(left, right))).toEqual(
      new Uint8Array(pcm)
    );
  });
});
