// Pure voice logic, kept apart from the page (app.js) so it can be tested
// with Node: tests/voice.test.mjs. No DOM: sockets and audio are passed in.
"use strict";

const Voice = {
  SPEECH_RATE: 24000, // samples per second of the audio the server sends

  // One spell of listening over an open(ing) WebSocket. Exactly one of onTurn,
  // onStopped, onEnded (the server ended the call, and says why) and onError is called, unless stop() came first. Words that were
  // not a finished turn are only ever shown ("yes, but…" cut off is not "yes").
  createListener(socket, { onPartial, onTurn, onStopped, onEnded, onError }) {
    let waiting = []; // audio recorded before the socket opened
    let over = false;
    const finish = (report, value) => {
      if (over) return;
      over = true;
      waiting = [];
      socket.close();
      if (report) report(value);
    };
    socket.onopen = () => {
      for (const chunk of waiting) socket.send(chunk);
      waiting = null;
    };
    socket.onmessage = (e) => {
      if (over) return;
      const msg = JSON.parse(e.data);
      if (msg.type === "partial") onPartial(msg.text);
      else if (msg.type === "turn") finish(onTurn, msg);
      else if (msg.type === "stopped") finish(onStopped, msg.reason);
      else if (msg.type === "ended") finish(onEnded, msg.text);
      else finish(onError);
    };
    socket.onclose = () => finish(onError);
    return {
      send(chunk) {
        if (over) return;
        if (waiting) waiting.push(chunk);
        else if (socket.readyState === 1) socket.send(chunk);
      },
      stop: () => finish(),
    };
  },

  // Plays one reply while it downloads. `done` resolves to "done" only once the
  // last sound has been played, "interrupted" after stop(), or "failed" if the
  // audio didn't all arrive. `marks` gets the times of the first and last sound.
  speak(ctx, fetchAudio, marks = {}, output = ctx.destination) {
    const abort = new AbortController();
    const playing = new Set();
    let next = 0; // when the next chunk starts, on the context's clock
    let downloaded = false;
    let settle;
    const done = new Promise((resolve) => (settle = resolve));
    const end = (outcome) => {
      settle(outcome); // only the first call counts
      abort.abort();
      for (const s of playing) s.stop();
      playing.clear();
    };
    const finishIfPlayed = () => {
      if (!downloaded || playing.size || abort.signal.aborted) return;
      marks.audioEnd = performance.now();
      end("done");
    };
    const play = (bytes) => {
      const view = new DataView(bytes.buffer, bytes.byteOffset, bytes.byteLength);
      const buffer = ctx.createBuffer(1, bytes.byteLength / 2, Voice.SPEECH_RATE);
      const samples = buffer.getChannelData(0);
      for (let i = 0; i < samples.length; i++) samples[i] = view.getInt16(i * 2, true) / 32768;
      const source = ctx.createBufferSource();
      source.buffer = buffer;
      source.connect(output);
      source.onended = () => {
        playing.delete(source);
        finishIfPlayed();
      };
      if (marks.audioStart === undefined) marks.audioStart = performance.now();
      if (next <= ctx.currentTime) next = ctx.currentTime + 0.02; // first chunk, or the download fell behind
      source.start(next);
      next += buffer.duration;
      playing.add(source);
    };
    (async () => {
      const res = await fetchAudio(abort.signal);
      if (!res.ok) return end("failed");
      const reader = res.body.getReader();
      let left = new Uint8Array(0); // half a sample, if a chunk ended inside one
      for (;;) {
        const { done: last, value } = await reader.read();
        if (abort.signal.aborted) return;
        if (last) break;
        const bytes = new Uint8Array(left.length + value.length);
        bytes.set(left);
        bytes.set(value, left.length);
        const whole = bytes.length - (bytes.length % 2);
        left = bytes.slice(whole);
        if (whole) play(bytes.subarray(0, whole));
      }
      if (marks.audioStart === undefined) return end("failed");
      downloaded = true;
      finishIfPlayed();
    })().catch(() => end("failed"));
    return { done, signal: abort.signal, stop: () => end("interrupted") };
  },

  // How loud a block of samples (-1 to 1) is, from 0 to 1, for the waveform.
  // Ordinary speech is quiet on a linear scale, so it is raised.
  level(samples) {
    let sum = 0;
    for (const v of samples) sum += v * v;
    return samples.length ? Math.min(1, Math.sqrt(sum / samples.length) * 5) : 0;
  },

  // What to tell the server about a read-back. Anything but "done" cancels it.
  deliveryReport: (outcome) => (outcome === "done" ? "delivered" : "interrupted"),

  // Marks are performance.now() times. "speechEnd" is the end of the last
  // word according to Deepgram, so "hearing" includes the wait for more words.
  timings(marks) {
    const spans = {
      endpointing_ms: ["speechEnd", "heard"],
      request_ms: ["sent", "replied"],
      speech_start_ms: ["replied", "audioStart"],
      response_gap_ms: ["speechEnd", "audioStart"],
      playback_ms: ["audioStart", "audioEnd"],
    };
    const out = {};
    for (const [name, [from, to]] of Object.entries(spans)) {
      const ms = Math.round(marks[to] - marks[from]);
      if (ms >= 0) out[name] = ms; // a missing mark gives NaN, which fails this
    }
    return out;
  },
};

if (typeof module !== "undefined") module.exports = Voice;
