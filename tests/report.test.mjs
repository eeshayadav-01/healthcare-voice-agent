// The wording of the call summary: run with `node --test tests/report.test.mjs`.
import assert from "node:assert/strict";
import { createRequire } from "node:module";
import test from "node:test";

const Report = createRequire(import.meta.url)("../src/clinic_agent/web/static/report.js");
const visit = { provider: "Dr. Rajiv Patil", when: "Wednesday, January 13 at 8 AM", visit_type: "follow_up" };
const summary = (over = {}) => ({
  ended_by: "caller", duration_ms: 62400, turns: { voice: 5, text: 0, total: 5 }, failed_turns: 0, completed_actions: [], unresolved: [],
  emergency: null, reply_latency: { median_ms: 1100 }, voice_delay: null, tool_calls: { total: 6, not_ok: 0 }, verified_as: null,
  cost: { estimated_usd: 0.0312, missing: [] }, turn_in_progress: false, ...over,
});
const titles = (s) => Report.actions(s).map((a) => a.title);

test("times and money", () => {
  assert.equal(Report.clock(43999), "0:43");
  assert.equal(Report.clock(605000), "10:05");
  assert.deepEqual([400, 1000, 60000, 62400].map(Report.duration), ["0 seconds", "1 second", "1 minute", "1 minute 2 seconds"]);
  assert.deepEqual([0, 0.0004, 0.0312, 1.234].map(Report.money), ["$0.00", "under $0.001", "$0.031", "$1.23"]);
  assert.equal(Report.seconds(null), "–");
});

test("the headline says who ended the call and what is still running", () => {
  assert.equal(Report.headline(summary()), "1 minute 2 seconds. You ended the call.");
  assert.match(Report.headline(summary({ ended_by: "agent", turn_in_progress: true })), /The agent ended the call\. The last step is still finishing\./);
});

test("every kind of completed action is described", () => {
  const s = summary({ verified_as: "James", completed_actions: [
    { kind: "book", booked: visit }, { kind: "reschedule", rescheduled_to: visit, previous: visit }, { kind: "cancel", cancelled: visit },
    { kind: "register" }, { kind: "handoff" },
  ] });
  assert.deepEqual(titles(s), ["Verified James", "Booked one appointment", "Moved one appointment", "Cancelled one appointment",
    "Registered the caller", "Left a message for the front desk"]);
  assert.equal(Report.actions(s)[2].detail, "Follow-up visit with Dr. Rajiv Patil, now Wednesday, January 13 at 8 AM");
});

test("a change that may have been made is never called made, or not made", () => {
  const s = summary({ unresolved: [{ kind: "book", outcome_unknown: true }, { kind: "cancel", outcome_unknown: false }], failed_turns: 1, emergency: "crisis" });
  assert.deepEqual(titles(s), ["Not confirmed: a booking", "Not made: a cancellation", "The server failed during this call", "Gave the 988 crisis message"]);
  assert.match(Report.actions(s)[0].detail, /may or may not/);
  assert.deepEqual(titles(summary()), ["Changed nothing"]);
});

test("voice and text delays are labelled as what they are", () => {
  assert.deepEqual(Report.facts(summary())[1], ["1.1 s", "median reply time, text only"]);
  assert.match(Report.facts(summary({ voice_delay: { median_ms: 1900 } }))[1].join(), /^1\.9 s,median voice delay/);
  assert.equal(Report.facts(summary({ reply_latency: null }))[1][0], "–");
  assert.equal(Report.facts(summary({ tool_calls: { total: 1, not_ok: 1 } }))[2][1], "tool call, 1 refused or failed");
});

test("the cost says what it leaves out", () => {
  assert.equal(Report.costNote(summary()), "");
  assert.match(Report.costNote(summary({ cost: { estimated_usd: 0, missing: ["a", "b"] } })), /leaves out a, and b\./);
});
