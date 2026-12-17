// Pure voice logic, kept apart from the page (app.js) so it can be tested
// with Node: tests/voice.test.mjs. No DOM, no browser APIs.
"use strict";

const Voice = {
  // What one recognition heard. Chrome can end a recognition without ever
  // marking a short word ("no") as final, so the latest interim text is kept
  // and used when no final result came.
  createHearing() {
    let finalText = "";
    let interimText = "";
    let failed = false;
    const join = (a, b) => `${a} ${b}`.replace(/\s+/g, " ").trim();
    return {
      // `results` holds every result so far. Returns the text to display.
      onResult(results) {
        let final = "";
        let interim = "";
        for (const r of Array.from(results)) {
          if (r.isFinal) final = join(final, r[0].transcript);
          else interim = join(interim, r[0].transcript);
        }
        if (final || interim) {
          finalText = final;
          interimText = interim;
        }
        return join(finalText, interimText);
      },
      // "no-speech" is silence. Anything else may have cut the caller off
      // mid-sentence, so interim text is not trusted ("yes, but…" -> "yes").
      onError(error) {
        if (error !== "no-speech") failed = true;
      },
      end() {
        if (failed && (interimText || !finalText)) return { text: "", recognition: "error" };
        const text = join(finalText, interimText);
        return { text, recognition: interimText ? "interim" : text ? "final" : "empty" };
      },
    };
  },

  // Marks are performance.now() times. "speechEnd" is when the browser decided
  // the caller had stopped, so its own detection delay is not included.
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

  describeTimings(t) {
    if (t.response_gap_ms === undefined) return "–";
    const part = (label, ms) => `${label} ${ms === undefined ? "?" : ms}`;
    const parts = [part("hearing", t.endpointing_ms), part("reply", t.request_ms), part("voice", t.speech_start_ms)];
    return `${t.response_gap_ms} ms (${parts.join(" · ")})`;
  },
};

if (typeof module !== "undefined") module.exports = Voice;
