// The timeline's wording and the guided calls' steps: run with `node --test tests/timeline.test.mjs`.
import assert from "node:assert/strict";
import { createRequire } from "node:module";
import test from "node:test";

const Timeline = createRequire(import.meta.url)("../src/clinic_agent/web/static/timeline.js");
const event = (seq, turn, name, start_ms, more = {}) => ({ seq, turn, event: name, start_ms, end_ms: start_ms, ...more });

test("events are grouped by turn, in the order they started", () => {
  const groups = Timeline.turns([
    event(1, 0, "session_started", 0, { mode: "live", model: "claude-opus-5-5" }),
    event(2, 1, "turn_started", 1000, { source: "voice" }),
    event(8, 1, "safety_check", 1001, { found: false, latency_ms: 0 }),
    event(9, 1, "llm_call", 1000, { model: "claude-opus-5-5", latency_ms: 890 }), // rounding: before the check, by the clock
    event(10, 1, "operation_proposed", 1900, { kind: "book", operation: 2 }),
    event(11, 1, "tool_call", 1890, { tool: "book_appointment", ok: true, latency_ms: 10, input: { visit_type: "follow_up" }, output: { status: "awaiting_confirmation" } }),
    event(12, 1, "turn", 1000, { latency_ms: 950 }),
    event(13, 2, "turn_started", 5000, { source: "text" }),
    event(14, 1, "client_timing", 6000, { response_gap_ms: 2715 }), // reported late, but it belongs to turn 1
  ]);
  assert.deepEqual(groups.map((g) => [g.turn, g.ms, g.steps.map((s) => s.seq)]), [[0, null, [1]], [1, 950, [2, 8, 9, 11, 10, 14]], [2, null, [13]]]);
  const [turn, , , tool, proposed, sound] = groups[1].steps;
  assert.equal(turn.detail, "by voice");
  assert.deepEqual([tool.title, tool.detail, tool.ms, tool.at], ["book_appointment", "ok, waiting for a yes", "10 ms", "1.9 s"]);
  assert.match(tool.data, /"visit_type": "follow_up"/);
  assert.equal(proposed.detail, "booking, no. 2");
  assert.equal(sound.detail, "2.7 s after the caller's last word");
});

test("an unknown event is left out, not shown raw", () => {
  assert.deepEqual(Timeline.turns([event(1, 1, "something_new", 0)])[0].steps, []);
});

test("failures don't read like successes", () => {
  const say = (name, fields) => Timeline.STEPS[name](fields);
  assert.deepEqual(say("tool_call", { tool: "x", ok: false, code: "BACKEND_UNAVAILABLE" }), ["x", "refused or failed: BACKEND_UNAVAILABLE", "bad"]);
  assert.deepEqual(say("operation_unresolved", { kind: "book", outcome_unknown: true }), ["Outcome unknown", "booking", "bad"]);
  assert.equal(say("operation_unresolved", { kind: "book" })[0], "Change not made");
  assert.equal(say("read_back_delivered", { ok: false })[2], "bad");
  assert.equal(say("operation_failed", { kind: "verify" })[0], "Identity check failed");
  assert.equal(say("operation_invalidated", { reason: "interrupted" })[1], "the read-back was interrupted");
  assert.equal(say("session_started", { mode: "scripted", model: "x" })[1], "offline stand-in, not Claude");
  assert.equal(say("llm_call", { model: "scripted" })[0], "Stand-in model call");
});

const steps = [{ say: "Emily Johnson, January 9th, 2001." }, { say: "Yes, that's right." }, { say: "The first one, please." }, { do: "Press Interrupt." }, { say: "Yes." }];

test("a guided line is recognised when it is reworded a little", () => {
  assert.equal(Timeline.used(steps, 0, "Emily Johnson. January ninth 2001."), 0);
  assert.equal(Timeline.used(steps, 1, "yes that's right"), 1);
  assert.equal(Timeline.used(steps, 0, "What are your hours?"), -1);
  assert.equal(Timeline.used(steps, 0, "This is Emily"), -1); // one word in common is not enough
});

test("only lines still to come count, up to the next thing to do", () => {
  assert.equal(Timeline.used(steps, 1, "yes"), 1);
  assert.equal(Timeline.used(steps, 0, "yes"), -1); // that line isn't due yet
  assert.equal(Timeline.used(steps, 2, "yes"), -1);
  assert.equal(Timeline.used(steps, 4, "Yes!"), 4);
  assert.equal(Timeline.used(steps, 5, "Yes"), -1);
});
