// Puts the server's timeline (web/trace.py) into words, and follows a guided
// call's steps. No DOM, so it can be tested with Node: tests/timeline.test.mjs.
"use strict";

const Timeline = (() => {
  const KINDS = {
    book: "booking", reschedule: "moved appointment", cancel: "cancellation", verify: "identity check", register: "registration", handoff: "message to staff",
  };
  const DROPPED = {
    interrupted: "the read-back was interrupted", not_heard: "the read-back wasn't heard in full", not_confirmed: "the answer wasn't a clear yes",
    expired: "the read-back wasn't acted on", superseded: "a newer request replaced it", emergency: "an emergency was detected",
    transferred: "the call was passed to staff", locked_out: "too many failed identity checks", backend_failure: "the clinic system didn't respond",
    not_permitted: "it isn't allowed in this call",
  };
  const plain = (code) => String(code).replace(/_/g, " ");
  const change = (e) => `${KINDS[e.kind] || "change"}${e.operation ? `, no. ${e.operation}` : ""}`;
  const seconds = (ms) => `${(ms / 1000).toFixed(1)} s`;
  const count = (n) => Number(n || 0).toLocaleString("en-US");

  // Event -> [title, detail, look]. null: not worth a line of its own.
  const STEPS = {
    session_started: (e) => ["Call started", e.mode === "live" ? e.model : "offline stand-in, not Claude"],
    turn_started: (e) => ["Caller's turn", e.source === "voice" ? "by voice" : "typed"],
    turn_failed: (e) => ["Server error", e.error_type, "bad"],
    safety_check: (e) => ["Safety check", e.found ? "emergency words found" : "no emergency words found", e.found ? "bad" : ""],
    turn: () => null, // its time is in the turn's heading
    llm_call: (e) => (String(e.model).startsWith("claude")
      ? ["Claude call", `${count(e.cache_read_tokens)} tokens read from cache, ${count(e.output_tokens)} written`] : ["Stand-in model call", "rule-based, not Claude"]),
    llm_failure: (e) => ["Model call failed", plain(e.error_type), "bad"],
    tool_call: (e) => [e.tool, e.ok ? (e.output && e.output.status === "awaiting_confirmation" ? "ok, waiting for a yes" : "ok") : `refused or failed: ${e.code}`, e.ok ? "" : "bad"],
    commit_retry: (e) => ["Automatic retry", e.outcome_unknown ? "the first try may have gone through; same key, so it can't count twice" : "with the same key"],
    operation_proposed: (e) => [e.kind === "verify" ? "Identity check prepared" : "Change proposed", change(e)],
    operation_authorized: (e) => ["Yes accepted", `to the read-back${e.operation ? ` of no. ${e.operation}` : ""}`, "good"],
    operation_completed: (e) => [e.kind === "verify" ? "Identity check passed" : "Change completed", change(e) + (e.reconciled ? ", found already made" : ""), "good"],
    operation_failed: (e) => [e.kind === "verify" ? "Identity check failed" : "Change not made", change(e), "bad"],
    operation_invalidated: (e) => ["Request dropped", DROPPED[e.reason] || plain(e.reason || "no longer valid"), "bad"],
    operation_unresolved: (e) => [e.outcome_unknown ? "Outcome unknown" : "Change not made", change(e), "bad"],
    read_back_spoken: () => ["Read-back written", "by the app, from validated details"],
    read_back_delivered: (e) => (e.ok ? ["Read-back heard in full", "a yes counts from now on"] : ["Read-back no longer valid", "a yes won't count", "bad"]),
    playback_interrupted: () => ["Reply interrupted", "the caller cut in", "bad"],
    identity_verified: () => ["Caller verified", "records of this caller are open", "good"],
    identity_cleared: (e) => ["Verification cleared", plain(e.reason || "")],
    unauthorized_access_attempt: () => ["Access blocked", "the caller isn't verified for this", "bad"],
    emergency_escalation: (e) => ["Emergency message", `${plain(e.emergency_category)}, ${e.source === "model" ? "recognised by the model" : "found by the keyword check"}; changes locked`, "bad"],
    handoff_requested: () => ["Person requested", "by the caller"],
    handoff_recorded: () => ["Message recorded for staff", "a request, not a live transfer", "good"],
    handoff_failed: (e) => ["Message not recorded", e.outcome_unknown ? "it may or may not have arrived" : "the clinic system didn't take it", "bad"],
    planning_note_stripped: () => ["Model's note removed", "it wasn't meant for the caller"],
    closing_replaced: () => ["Closing replaced", "the last words must not ask a question"],
    handoff_claim_stopped: () => ["Reply held back", "it said staff were told, but nothing was recorded"],
    listening_ended: (e) => (e.error_type ? ["Listening failed", e.error_type, "bad"] : null),
    speech_requested: (e) => ["Speech requested", `${count(e.characters)} characters`],
    speech_failed: (e) => ["Speech failed", e.error_type, "bad"],
    client_timing: (e) => (e.response_gap_ms === undefined ? null : ["First sound of the reply", `${seconds(e.response_gap_ms)} after the caller's last word`]),
    fault_injection: (e) => (e.backend_down ? ["Simulated outage on", "the clinic system can't be reached", "bad"] : ["Simulated outage off", "the clinic system is back"]),
    call_ended: (e) => ["Call ended", e.by === "agent" ? "by the agent" : "by the caller"],
  };

  // [{ turn, ms, steps: [{ seq, at, title, detail, look, ms, mono, data }] }]
  function turns(events) {
    const groups = new Map();
    // The server's order, not the times: those are rounded. A tool is reported once
    // it is done, so it goes back above what happened inside it.
    for (const e of [...events].sort((a, b) => a.turn - b.turn || a.seq - b.seq)) {
      if (!groups.has(e.turn)) groups.set(e.turn, { turn: e.turn, ms: null, steps: [], inside: 0 });
      const group = groups.get(e.turn);
      if (e.event === "turn") group.ms = e.latency_ms;
      const words = STEPS[e.event] && STEPS[e.event](e);
      if (!words) continue;
      const [title, detail, look = ""] = words;
      const step = { seq: e.seq, at: seconds(e.start_ms), title, detail, look, ms: e.latency_ms === undefined ? "" : `${e.latency_ms} ms`, mono: e.event === "tool_call", data: null };
      if (e.event === "tool_call") step.data = `input  ${JSON.stringify(e.input, null, 2)}\noutput ${JSON.stringify(e.output, null, 2)}`;
      if (e.event === "tool_call") group.steps.splice(group.inside, 0, step);
      else group.steps.push(step);
      if (e.event === "tool_call" || e.event === "llm_call") group.inside = group.steps.length; // the next tool starts here
    }
    return [...groups.values()];
  }

  const words = (text) => text.toLowerCase().match(/[a-z0-9]+/g) || [];

  // The guided line the caller just used, as an index into `steps`, or -1. People
  // reword, and speech recognition too, so most of the line's words are enough.
  // Only the lines still to come count: "Yes, that's right" appears more than once.
  function used(steps, from, text) {
    const heard = new Set(words(text));
    const upTo = steps.findIndex((s, i) => i >= from && s.do);
    for (let i = from; i < (upTo < 0 ? steps.length : upTo); i++) {
      const line = words(steps[i].say);
      if (line.filter((w) => heard.has(w)).length / line.length >= 0.6) return i;
      if (i === from && ["yes", "no"].includes(line[0]) && heard.has(line[0])) return i; // a bare "yes" will do
    }
    return -1;
  }

  return { STEPS, turns, used };
})();

if (typeof module !== "undefined") module.exports = Timeline;
