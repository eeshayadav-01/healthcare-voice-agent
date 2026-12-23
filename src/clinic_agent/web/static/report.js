// Turns the server's numbers into the words and figures the page shows. No DOM,
// so it can be tested with Node: tests/report.test.mjs. Every figure comes from
// the server's summary or from what the page measured; a missing one is "–".
"use strict";

const Report = {
  CHANGES: {
    book: "a booking", reschedule: "a moved appointment", cancel: "a cancellation", register: "a registration", handoff: "a message to the front desk",
  },

  VISITS: { new_patient: "New patient visit", follow_up: "Follow-up visit", annual_physical: "Annual physical", sick_visit: "Sick visit" },

  seconds: (ms) => (ms === undefined || ms === null ? "–" : `${(ms / 1000).toFixed(1)} s`),

  clock(ms) {
    const s = Math.max(0, Math.floor(ms / 1000));
    return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, "0")}`;
  },

  duration(ms) {
    const s = Math.round(ms / 1000);
    const part = (n, unit) => `${n} ${unit}${n === 1 ? "" : "s"}`;
    return [s >= 60 && part(Math.floor(s / 60), "minute"), (s % 60 || s < 60) && part(s % 60, "second")].filter(Boolean).join(" ");
  },

  money(usd) {
    if (!usd) return "$0.00";
    return usd < 0.001 ? "under $0.001" : `$${usd.toFixed(usd < 0.1 ? 3 : 2)}`;
  },

  headline(s) {
    const who = { caller: "You ended the call.", agent: "The agent ended the call." }[s.ended_by] || "";
    return `${Report.duration(s.duration_ms)}. ${who}${s.turn_in_progress ? " The last step is still finishing." : ""}`.trim();
  },

  // What happened, as [{ title, detail, bad }]. Things that may have gone wrong come first.
  actions(s) {
    const visit = (a) => `${Report.VISITS[a.visit_type] || "Visit"} with ${a.provider}`;
    const out = [];
    for (const u of s.unresolved) {
      const what = Report.CHANGES[u.kind] || "a change";
      out.push(u.outcome_unknown
        ? { title: `Not confirmed: ${what}`, detail: "The clinic system never answered, so it may or may not have been made.", bad: true }
        : { title: `Not made: ${what}`, detail: "The clinic system didn't respond, so nothing was changed.", bad: true });
    }
    if (s.failed_turns) out.push({ title: "The server failed during this call", detail: "At least one reply was lost.", bad: true });
    if (s.emergency) {
      out.push({
        title: s.emergency === "crisis" ? "Gave the 988 crisis message" : "Gave the 911 emergency message",
        detail: "Booking and changes were locked for the rest of the call.", bad: true,
      });
    }
    if (s.verified_as) out.push({ title: `Verified ${s.verified_as}`, detail: "The clinic's record matched, after a read-back." });
    for (const a of s.completed_actions) {
      out.push({
        book: () => ({ title: "Booked one appointment", detail: `${visit(a.booked)}, ${a.booked.when}` }),
        reschedule: () => ({ title: "Moved one appointment", detail: `${visit(a.rescheduled_to)}, now ${a.rescheduled_to.when}` }),
        cancel: () => ({ title: "Cancelled one appointment", detail: `${visit(a.cancelled)}, ${a.cancelled.when}` }),
        register: () => ({ title: "Registered the caller", detail: "Both names were spelled and read back first." }),
        handoff: () => ({ title: "Left a message for the front desk", detail: "A recorded request, not a live transfer." }),
      }[a.kind]());
    }
    return out.length ? out : [{ title: "Changed nothing", detail: "No appointment or record was changed in this call." }];
  },

  // The figures under the list, as [value, label]. Voice and text delays are never mixed.
  facts(s) {
    const turns = [String(s.turns.total), s.turns.total === 1 ? "caller turn" : "caller turns"];
    const delay = s.voice_delay
      ? [Report.seconds(s.voice_delay.median_ms), "median voice delay, last word to first sound"]
      : [Report.seconds(s.reply_latency && s.reply_latency.median_ms), "median reply time, text only"];
    const { total, not_ok } = s.tool_calls;
    const tools = [String(total), `tool call${total === 1 ? "" : "s"}, ${not_ok || "none"} refused or failed`];
    return [turns, delay, tools, [Report.money(s.cost.estimated_usd), "estimated cost"]];
  },

  costNote(s) {
    if (!s.cost.missing.length) return "";
    return `The cost estimate leaves out ${s.cost.missing.join(", and ")}.`;
  },
};

if (typeof module !== "undefined") module.exports = Report;
