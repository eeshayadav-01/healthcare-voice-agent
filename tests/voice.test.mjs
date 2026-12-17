// The browser's pure voice logic (src/clinic_agent/web/static/voice.js).
// Run directly with `node --test tests/voice.test.mjs`, or through pytest
// (tests/test_voice_client.py).
import assert from "node:assert/strict";
import { createRequire } from "node:module";
import test from "node:test";

const Voice = createRequire(import.meta.url)("../src/clinic_agent/web/static/voice.js");

// Same shape as a SpeechRecognitionResultList: each result has isFinal and alternatives.
const results = (...items) => items.map(([transcript, isFinal]) => Object.assign([{ transcript }], { isFinal }));

test("a final result is sent as heard", () => {
  const h = Voice.createHearing();
  h.onResult(results(["can", false]));
  assert.equal(h.onResult(results(["cancel it", true])), "cancel it");
  assert.deepEqual(h.end(), { text: "cancel it", recognition: "final" });
});

test("a short word that never became final is not lost", () => {
  // 2026-12-16 voice call: a spoken "no" never reached the server.
  const h = Voice.createHearing();
  assert.equal(h.onResult(results(["no", false])), "no");
  assert.deepEqual(h.end(), { text: "no", recognition: "interim" });
});

test("words after the last final result are kept", () => {
  // Dropping "but not Tuesday" would turn a correction into a plain yes.
  const h = Voice.createHearing();
  h.onResult(results(["yes", true], [" but not Tuesday", false]));
  assert.deepEqual(h.end(), { text: "yes but not Tuesday", recognition: "interim" });
});

test("an interim result the browser takes back is still used", () => {
  const h = Voice.createHearing();
  h.onResult(results(["no", false]));
  h.onResult(results());
  assert.deepEqual(h.end(), { text: "no", recognition: "interim" });
});

test("several final results are joined once each", () => {
  const h = Voice.createHearing();
  h.onResult(results(["my name is", true]));
  h.onResult(results(["my name is", true], [" James Wilson", true]));
  assert.deepEqual(h.end(), { text: "my name is James Wilson", recognition: "final" });
});

test("a recognition cut off by an error does not send a guess", () => {
  // "yes, but..." cut to "yes" by a network error must not confirm anything.
  const h = Voice.createHearing();
  h.onResult(results(["yes", false]));
  h.onError("network");
  assert.deepEqual(h.end(), { text: "", recognition: "error" });
});

test("a final result survives a later error", () => {
  const h = Voice.createHearing();
  h.onResult(results(["no", true]));
  h.onError("network");
  assert.deepEqual(h.end(), { text: "no", recognition: "final" });
});

test("an error after a final result drops both if more was being said", () => {
  // Sending the final part alone would turn "yes, but not Tuesday" into "yes".
  const h = Voice.createHearing();
  h.onResult(results(["yes", true], [" but not", false]));
  h.onError("network");
  assert.deepEqual(h.end(), { text: "", recognition: "error" });
});

test("no-speech is silence, not an error, and keeps what was heard", () => {
  const silent = Voice.createHearing();
  silent.onError("no-speech");
  assert.deepEqual(silent.end(), { text: "", recognition: "empty" });
  const heard = Voice.createHearing();
  heard.onResult(results(["no", false]));
  heard.onError("no-speech");
  assert.deepEqual(heard.end(), { text: "no", recognition: "interim" });
});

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
  // Chrome can report the end of speech after the transcript.
  assert.deepEqual(Voice.timings({ speechEnd: 1700, heard: 1600 }), {});
});

test("the side panel shows the whole delay and its parts", () => {
  assert.equal(
    Voice.describeTimings({ endpointing_ms: 600, request_ms: 1200, speech_start_ms: 99, response_gap_ms: 1900 }),
    "1900 ms (hearing 600 · reply 1200 · voice 99)",
  );
  assert.equal(Voice.describeTimings({ request_ms: 800, speech_start_ms: 100 }), "–");
});
