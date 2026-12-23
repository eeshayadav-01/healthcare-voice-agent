// The browser's pure voice logic (src/clinic_agent/web/static/voice.js).
// Run directly with `node --test tests/voice.test.mjs`, or through pytest
// (tests/test_voice_client.py).
import assert from "node:assert/strict";
import { createRequire } from "node:module";
import test from "node:test";

const Voice = createRequire(import.meta.url)("../src/clinic_agent/web/static/voice.js");

// ---------------------------------------------------------------- listening

class FakeSocket {
  sent = [];
  readyState = 0;
  send(x) { this.sent.push(x); }
  close() { this.closed = true; }
  opens() { this.readyState = 1; this.onopen(); }
  says(msg) { this.onmessage({ data: JSON.stringify(msg) }); }
}

function listening() {
  const socket = new FakeSocket();
  const events = [];
  const on = (name) => (x) => events.push(x === undefined ? [name] : [name, x]);
  const listener = Voice.createListener(socket, {
    onPartial: on("partial"), onTurn: on("turn"), onStopped: on("stopped"), onEnded: on("ended"), onError: on("error"),
  });
  return { socket, events, listener };
}

test("audio recorded while connecting is kept, in order", () => {
  // A "no" said right after the agent stops must not lose its first sound.
  const { socket, listener } = listening();
  listener.send("a");
  listener.send("b");
  assert.deepEqual(socket.sent, []);
  socket.opens();
  listener.send("c");
  assert.deepEqual(socket.sent, ["a", "b", "c"]);
});

test("a finished turn is reported once and closes the socket", () => {
  const { socket, events, listener } = listening();
  socket.opens();
  socket.says({ type: "partial", text: "n" });
  socket.says({ type: "turn", text: "no", endpointing_ms: 300 });
  socket.onclose();
  listener.send("late audio");
  assert.deepEqual(events, [["partial", "n"], ["turn", { type: "turn", text: "no", endpointing_ms: 300 }]]);
  assert.ok(socket.closed);
  assert.deepEqual(socket.sent, []);
});

test("nothing heard counts after listening was stopped", () => {
  // The caller typed instead, or ended the call.
  const { socket, events, listener } = listening();
  socket.opens();
  listener.stop();
  socket.says({ type: "turn", text: "yes" });
  socket.onclose();
  assert.deepEqual(events, []);
  assert.ok(socket.closed);
});

test("a connection that breaks is an error, never a turn", () => {
  const { socket, events } = listening();
  socket.opens();
  socket.says({ type: "partial", text: "yes" });
  socket.onclose();
  assert.deepEqual(events, [["partial", "yes"], ["error"]]);
});

test("a call the server ends is reported with its reason, not as an error", () => {
  const { socket, events } = listening();
  socket.opens();
  socket.says({ type: "ended", text: "limit reached" });
  socket.onclose();
  assert.deepEqual(events, [["ended", "limit reached"]]);
});

test("a stop or an error from the server is passed on once", () => {
  const one = listening();
  one.socket.says({ type: "stopped", reason: "silence" });
  one.socket.onclose();
  assert.deepEqual(one.events, [["stopped", "silence"]]);
  const two = listening();
  two.socket.says({ type: "error" });
  two.socket.onclose();
  assert.deepEqual(two.events, [["error"]]);
});

// ----------------------------------------------------------------- speaking

// An AudioContext whose clock the test moves.
function fakeContext() {
  const ctx = {
    currentTime: 0, destination: {}, sources: [],
    createBuffer: (_channels, length, rate) => {
      const data = new Float32Array(length);
      return { duration: length / rate, getChannelData: () => data };
    },
    createBufferSource: () => {
      const s = { connect() {}, start(at) { s.at = at; }, stop() { s.stopped = true; } };
      ctx.sources.push(s);
      return s;
    },
    playTo(t) {
      ctx.currentTime = t;
      for (const s of ctx.sources) {
        if (!s.over && !s.stopped && s.at + s.buffer.duration <= t) { s.over = true; s.onended(); }
      }
    },
  };
  return ctx;
}

const RATE = Voice.SPEECH_RATE;
const seconds = (n) => new Uint8Array(n * RATE * 2);
const settled = () => new Promise((r) => setTimeout(r, 0));

// A fetch() whose body the test feeds.
function download({ ok = true } = {}) {
  let ctl;
  const body = new ReadableStream({ start: (c) => (ctl = c) });
  return { fetchAudio: async () => ({ ok, body }), feed: (x) => ctl.enqueue(x), finish: () => ctl.close(), fail: () => ctl.error(new Error("network")) };
}

function speaking(d) {
  const ctx = fakeContext();
  const marks = {};
  const speech = Voice.speak(ctx, d.fetchAudio, marks);
  const seen = { outcome: null };
  speech.done.then((o) => (seen.outcome = o));
  return { ctx, speech, seen, marks };
}

test("speech is done only when the last sound has been played", async () => {
  const d = download();
  const { ctx, seen, marks } = speaking(d);
  d.feed(seconds(1));
  d.feed(seconds(1));
  d.finish();
  await settled();
  ctx.playTo(1.5);
  await settled();
  assert.equal(seen.outcome, null); // downloaded, but still talking
  ctx.playTo(5);
  await settled();
  assert.equal(seen.outcome, "done");
  assert.ok(marks.audioStart <= marks.audioEnd);
});

test("a gap in the download is not the end of the reply", async () => {
  const d = download();
  const { ctx, seen } = speaking(d);
  d.feed(seconds(1));
  await settled();
  ctx.playTo(3); // everything so far has been played
  await settled();
  assert.equal(seen.outcome, null);
  d.feed(seconds(1));
  await settled();
  assert.ok(ctx.sources[1].at >= 3);
  d.finish();
  await settled();
  ctx.playTo(9);
  await settled();
  assert.equal(seen.outcome, "done");
});

test("chunks play back to back, even when a sample is split between them", async () => {
  const d = download();
  const { ctx } = speaking(d);
  d.feed(new Uint8Array([0x00, 0x40, 0x00]));
  d.feed(new Uint8Array([0xc0, 0x00, 0x20]));
  await settled();
  const [a, b] = ctx.sources;
  assert.deepEqual([...a.buffer.getChannelData()], [0.5]);
  assert.deepEqual([...b.buffer.getChannelData()], [-0.5, 0.25]);
  assert.ok(Math.abs(b.at - (a.at + 1 / RATE)) < 1e-9);
});

test("an interruption silences what is queued and is not done", async () => {
  const d = download();
  const { ctx, speech, seen } = speaking(d);
  d.feed(seconds(1));
  await settled();
  speech.stop();
  await settled();
  assert.equal(seen.outcome, "interrupted");
  assert.ok(ctx.sources.every((s) => s.stopped));
  assert.ok(speech.signal.aborted); // the download stops too
});

test("an interruption before the first sound counts too", async () => {
  const { speech, seen, ctx } = speaking({ fetchAudio: () => new Promise(() => {}) });
  speech.stop();
  await settled();
  assert.equal(seen.outcome, "interrupted");
  assert.equal(ctx.sources.length, 0);
});

test("speech that breaks off has failed, even if what arrived was played", async () => {
  const d = download();
  const { ctx, seen } = speaking(d);
  d.feed(seconds(1));
  await settled();
  d.fail();
  await settled();
  ctx.playTo(5);
  await settled();
  assert.equal(seen.outcome, "failed");
});

test("refused or empty speech has failed", async () => {
  const refused = speaking(download({ ok: false }));
  await settled();
  assert.equal(refused.seen.outcome, "failed");
  const d = download();
  const empty = speaking(d);
  d.finish();
  await settled();
  assert.equal(empty.seen.outcome, "failed");
});

test("only a reply played to the end counts as delivered", () => {
  assert.equal(Voice.deliveryReport("done"), "delivered");
  assert.equal(Voice.deliveryReport("interrupted"), "interrupted");
  assert.equal(Voice.deliveryReport("failed"), "interrupted");
});

// ------------------------------------------------------------------ timings

test("timings are the differences between the marks", () => {
  const marks = { speechEnd: 1000, heard: 1600.4, sent: 1601, replied: 2801, audioStart: 2900, audioEnd: 7000 };
  assert.deepEqual(Voice.timings(marks), {
    endpointing_ms: 600, request_ms: 1200, speech_start_ms: 99, response_gap_ms: 1900, playback_ms: 4100,
  });
});

test("a timing with a missing mark is left out", () => {
  // Typed turn: nobody spoke. Interrupted: the audio never finished.
  assert.deepEqual(Voice.timings({ sent: 100, replied: 900, audioStart: 1000 }), { request_ms: 800, speech_start_ms: 100 });
  assert.deepEqual(Voice.timings({}), {});
});

test("a timing that runs backwards is left out", () => {
  assert.deepEqual(Voice.timings({ speechEnd: 1700, heard: 1600 }), {});
});

test("the waveform is flat in silence and grows with the sound", () => {
  assert.equal(Voice.level(new Float32Array(64)), 0);
  assert.equal(Voice.level([]), 0);
  assert.ok(Voice.level([0.1, -0.1]) > Voice.level([0.02, -0.02]));
  assert.equal(Voice.level([1, -1]), 1);
});
