// AudioWorklet: microphone samples -> 80 ms blocks of 16-bit audio, the size Deepgram recommends.
//
// Faint noise (peak about -58 dB) is added. After pure digital silence, which
// noise suppression produces, Flux lost 11 of 48 lone "yes" and "no" clips
// (synthetic voices, 2026-12-22); with noise at half and 1.5 times this level
// it lost none of 96.
"use strict";

const NOISE = 40 / 32768;

registerProcessor("mic", class extends AudioWorkletProcessor {
  constructor() {
    super();
    this.block = new Int16Array(sampleRate * 0.08);
    this.filled = 0;
  }
  process([input]) {
    for (const v of input[0] || []) {
      this.block[this.filled++] = Math.max(-1, Math.min(1, v + (Math.random() * 2 - 1) * NOISE)) * 32767;
      if (this.filled === this.block.length) {
        this.port.postMessage(this.block.slice().buffer);
        this.filled = 0;
      }
    }
    return true;
  }
});
