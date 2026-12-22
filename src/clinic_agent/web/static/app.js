// Browser voice transport: Web Speech API recognition + synthesis.
//
// Turn-taking is half-duplex: the microphone is never open while the agent
// speaks, so the agent cannot hear (and transcribe) itself. The caller can
// interrupt playback with the Interrupt button or Esc, which then starts listening.
//
// Read-backs: when a reply contains a proposed booking change, the server
// returns `awaiting_confirmation`. Only when that reply has been fully spoken
// (or rendered, with speech off) do we report it as delivered. An
// interrupted read-back is reported as interrupted and cannot be confirmed.
//
// The server decides what is spoken (`speech`: one utterance per segment). What
// counts as heard, and the timing arithmetic, live in voice.js.
"use strict";

const $ = (id) => document.getElementById(id);
const SR = window.SpeechRecognition || window.webkitSpeechRecognition;
const synth = window.speechSynthesis;

const SCENARIOS = [
  "What are your hours, and do you take Aetna?",
  "I'd like a follow-up with Dr. Patel next week.",
  "Hi, this is Maria Garcia. When is my appointment?",
  "My name is Catherine Lee, born August 5th 1979. Do I have any appointments?",
  "This is James Wilson, November 2nd 1972. Cancel my appointment.",
  "Should I double my blood pressure medication?",
  "I'm having chest pain right now.",
  "Can I talk to a real person?",
];

const ui = {
  session: null,
  phase: "idle",         // idle | listening | thinking | speaking | ended
  rec: null,
  interimEl: null,
  speakToken: 0,
  silentRestarts: 0,
};

// ------------------------------------------------------------------ helpers

async function api(path, body) {
  const res = await fetch(path, {
    method: body === undefined ? "GET" : "POST",
    headers: { "Content-Type": "application/json" },
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  if (!res.ok) throw new Error((await res.json().catch(() => ({}))).detail || `HTTP ${res.status}`);
  return res.json();
}

function setPhase(phase, text) {
  ui.phase = phase;
  $("status").className = `status ${phase}`;
  $("statusText").textContent = text || {
    idle: "Ready", listening: "Listening…", thinking: "Thinking…", speaking: "Speaking…", ended: "Call ended",
  }[phase];
  const live = ui.session && phase !== "ended";
  $("micBtn").disabled = !live || !SR || phase === "thinking";
  $("micBtn").classList.toggle("recording", phase === "listening");
  $("micBtn").textContent = phase === "listening" ? "● Listening" : "🎙 Talk";
  $("stopBtn").disabled = !(phase === "speaking" || phase === "listening");
  $("textInput").disabled = !live;
  $("sendBtn").disabled = !live || phase === "thinking";
  $("endBtn").disabled = !live;
  $("outage").disabled = !live;
}

function addMsg(role, text, cls = "", meta = "") {
  const li = document.createElement("li");
  li.className = `msg ${role} ${cls}`.trim();
  li.textContent = text;
  if (meta) {
    const m = document.createElement("span");
    m.className = "meta";
    m.textContent = meta;
    li.appendChild(m);
  }
  $("transcript").appendChild(li);
  li.scrollIntoView({ block: "end", behavior: "smooth" });
  return li;
}

function renderState(state, result) {
  if (!state) return;
  $("kvVerified").textContent = state.verified_as || "not verified";
  $("kvPending").textContent = state.pending
    ? `${state.pending.kind}: ${state.pending.read_back} (${state.pending.presented ? "read back" : "not yet read back"})`
    : "–";
  $("outage").checked = !!state.backend_down;
  if (result) {
    $("kvLatency").textContent = `${result.latency_ms} ms${result.degraded ? " · degraded" : ""}`;
    const list = $("toolList");
    list.innerHTML = "";
    if (!result.tool_calls.length) list.innerHTML = '<li class="muted">no tools</li>';
    for (const c of result.tool_calls) {
      const li = document.createElement("li");
      li.innerHTML = `<span></span><span></span>`;
      li.children[0].textContent = c.tool;
      li.children[1].textContent = c.ok ? `ok · ${c.ms} ms` : `${c.code} · ${c.ms} ms`;
      li.children[1].className = c.ok ? "ok" : "err";
      list.appendChild(li);
    }
  }
}

// ---------------------------------------------------------------- speaking

function pickVoice() {
  const voices = synth ? synth.getVoices() : [];
  const en = voices.filter((v) => v.lang && v.lang.startsWith("en"));
  const preferred = ["Samantha", "Google US English", "Microsoft Aria", "Microsoft Jenny", "Karen", "Daniel"];
  for (const name of preferred) {
    const v = en.find((x) => x.name.includes(name));
    if (v) return v;
  }
  return en[0] || null;
}

// Speak the server's segments; resolves "done" when fully spoken, "interrupted"
// if cancelled. `marks` gets the times of the first and last audio.
function speak(parts, marks = {}) {
  return new Promise((resolve) => {
    if (!$("speakReplies").checked || !synth || !parts.length) return resolve("done");
    stopListening();
    synth.cancel();
    const token = ++ui.speakToken;
    const voice = pickVoice();
    setPhase("speaking");
    parts.forEach((part, i) => {
      const u = new SpeechSynthesisUtterance(part);
      if (voice) u.voice = voice;
      u.rate = 1.02;
      const finish = () => {
        if (token !== ui.speakToken) return resolve("interrupted");
        if (i === parts.length - 1) {
          marks.audioEnd = performance.now();
          resolve("done");
        }
      };
      if (i === 0) u.onstart = () => (marks.audioStart = performance.now());
      u.onend = finish;
      u.onerror = (e) => (e.error === "interrupted" || e.error === "canceled" ? resolve("interrupted") : finish());
      synth.speak(u);
    });
  });
}

function interrupt() {
  if (ui.phase === "speaking") {
    ui.speakToken++; // invalidates the in-flight speak() promise
    synth.cancel();
  } else if (ui.phase === "listening") {
    stopListening();
    setPhase("idle");
  }
}

// --------------------------------------------------------------- listening

function startListening() {
  if (!SR || !ui.session || ui.phase === "ended" || ui.phase === "thinking") return;
  if (ui.phase === "speaking") interrupt();
  stopListening();
  const rec = new SR();
  rec.lang = "en-US";
  rec.interimResults = true;
  rec.continuous = false;   // the browser's endpointing decides when the caller finished
  rec.maxAlternatives = 1;
  const hearing = Voice.createHearing();
  const marks = {};
  let speechDetected = false;

  rec.onspeechstart = () => (speechDetected = true);
  rec.onspeechend = () => (marks.speechEnd = performance.now());
  rec.onresult = (e) => {
    const shown = hearing.onResult(e.results);
    if (shown) {
      if (!ui.interimEl) ui.interimEl = addMsg("user", shown, "interim");
      else ui.interimEl.textContent = shown;
    }
  };
  rec.onerror = (e) => {
    hearing.onError(e.error);
    if (e.error === "not-allowed" || e.error === "service-not-allowed") {
      showWarn("Microphone access was blocked. Allow it in the browser, or use the text box.");
      $("handsFree").checked = false;
    }
  };
  rec.onend = () => {
    if (ui.rec !== rec) return; // superseded
    ui.rec = null;
    marks.heard = performance.now();
    const { text, recognition } = hearing.end();
    if (text) {
      ui.silentRestarts = 0;
      if (ui.interimEl) ui.interimEl.remove();
      ui.interimEl = null;
      sendTurn(text, "voice", marks, { recognition, speech_detected: speechDetected });
    } else if (ui.phase === "listening") {
      if (ui.interimEl) { ui.interimEl.remove(); ui.interimEl = null; }
      // Speech that gave no words is worth knowing about; plain silence isn't.
      if (speechDetected) reportTiming(ui.session, { recognition, speech_detected: true });
      // Silence: keep listening a few times in hands-free mode, then stand by.
      if ($("handsFree").checked && ui.silentRestarts++ < 3) {
        startListening();
        if (speechDetected && ui.phase === "listening") setPhase("listening", "Didn't catch that. Please say it again…");
      } else setPhase("idle", speechDetected ? "Didn't catch that: press Talk or Space, or type" : "Ready: press Talk or Space");
    }
  };
  ui.rec = rec;
  setPhase("listening");
  try { rec.start(); } catch { setPhase("idle"); }
}

function stopListening() {
  if (ui.rec) {
    const r = ui.rec;
    ui.rec = null;
    try { r.abort(); } catch {}
  }
  if (ui.interimEl) { ui.interimEl.remove(); ui.interimEl = null; }
}

// ------------------------------------------------------------------- turns

// Numbers and fixed labels only, never words. Losing a report doesn't matter.
function reportTiming(session, body) {
  if (session) api(`/api/sessions/${session}/timing`, body).catch(() => {});
}

async function sendTurn(text, source, marks = {}, heard = {}) {
  if (!ui.session || ui.phase === "thinking") return;
  const session = ui.session;
  stopListening();
  addMsg("user", text, "", source === "voice" ? "voice" : "typed");
  setPhase("thinking");
  let res;
  marks.sent = performance.now();
  try {
    res = await api(`/api/sessions/${ui.session}/turn`, { text, source });
  } catch (err) {
    addMsg("agent", "Sorry, I couldn't reach the assistant. Please try again.", "degraded", String(err.message || err));
    setPhase("idle");
    return;
  }
  marks.replied = performance.now();
  const cls = res.emergency ? "emergency" : res.degraded ? "degraded" : "";
  const meta = [`${res.latency_ms} ms`, res.emergency && `escalation: ${res.emergency}`, res.degraded && "fallback reply"]
    .filter(Boolean).join(" · ");
  const el = addMsg("agent", res.reply, cls, meta);
  renderState(res.state, res);

  const outcome = await speak(res.speech, marks);
  const timings = Voice.timings(marks);
  $("kvVoice").textContent = Voice.describeTimings(timings);
  reportTiming(session, { ...heard, ...timings });
  if (res.awaiting_confirmation) {
    const path = outcome === "done" ? "delivered" : "interrupted";
    const r = await api(`/api/sessions/${ui.session}/${path}`, { operation_id: res.awaiting_confirmation }).catch(() => null);
    if (r) renderState(r.state);
    if (outcome !== "done") el.classList.add("cut");
  } else if (outcome === "interrupted" && ui.session) {
    // A yes must not confirm a spelling question the caller cut off.
    await api(`/api/sessions/${ui.session}/interrupted`, {}).catch(() => null);
  }
  if (res.ended) return endCall(true);
  if (outcome === "interrupted" || $("handsFree").checked) startListening();
  else setPhase("idle");
}

// -------------------------------------------------------------------- call

async function startCall() {
  $("transcript").innerHTML = "";
  $("toolList").innerHTML = '<li class="muted">none yet</li>';
  stopListening();
  synth && synth.cancel();
  let s;
  try {
    s = await api("/api/sessions", {});
    ui.session = s.session_id;
    setMode(s.mode, s.model);
  } catch (err) {
    showWarn(`Could not start a session: ${err.message}`);
    return;
  }
  $("startBtn").textContent = "New call";
  ui.silentRestarts = 0;
  renderState({ verified_as: null, pending: null, backend_down: false });
  const text = s.greeting;
  addMsg("agent", text);
  $("kvVoice").textContent = "–";
  setPhase("idle");
  const outcome = await speak(s.speech);
  if ($("handsFree").checked || outcome === "interrupted") startListening();
  else setPhase("idle");
}

function endCall(byAgent = false) {
  interrupt();
  stopListening();
  synth && synth.cancel();
  ui.session = null;
  setPhase("ended", byAgent ? "Call ended by assistant" : "Call ended");
}

function setMode(mode, model) {
  const b = $("modeBadge");
  b.className = `badge ${mode}`;
  b.textContent = mode === "live" ? `LIVE · ${model}` : "OFFLINE MOCK · no LLM";
  b.title = mode === "live" ? "Responses come from the Claude API." :
    "No API key found: replies come from a rule-based stand-in, not an LLM. Set ANTHROPIC_API_KEY and restart.";
}

function showWarn(text) {
  const w = $("voiceWarn");
  w.textContent = text;
  w.hidden = false;
}

// ---------------------------------------------------------------- wiring

$("startBtn").onclick = startCall;
$("endBtn").onclick = () => endCall(false);
$("micBtn").onclick = () => (ui.phase === "listening" ? (stopListening(), setPhase("idle")) : startListening());
$("stopBtn").onclick = interrupt;
$("textForm").onsubmit = (e) => {
  e.preventDefault();
  const t = $("textInput").value.trim();
  if (!t) return;
  $("textInput").value = "";
  if (ui.phase === "speaking") interrupt();
  sendTurn(t, "text");
};
$("outage").onchange = async (e) => {
  if (!ui.session) return;
  const r = await api(`/api/sessions/${ui.session}/faults`, { backend_down: e.target.checked }).catch((err) => showWarn(err.message));
  if (r) renderState(r.state);
};
$("resetBtn").onclick = async () => {
  if (!confirm("Reset all demo appointments to the seed data and end the current call?")) return;
  await api("/api/reset", {});
  endCall(false);
  addMsg("agent", "Demo data reset. Start a new call.", "", "system");
};
document.addEventListener("keydown", (e) => {
  if (e.target === $("textInput")) return;
  if (e.code === "Space" && ui.session) { e.preventDefault(); $("micBtn").click(); }
  if (e.code === "Escape") interrupt();
});

for (const s of SCENARIOS) {
  const li = document.createElement("li");
  const b = document.createElement("button");
  b.textContent = s;
  b.onclick = () => {
    if (!ui.session) return showWarn("Start a call first.");
    if (ui.phase === "speaking") interrupt();
    sendTurn(s, "text");
  };
  li.appendChild(b);
  $("scenarios").appendChild(li);
}

if (!SR) showWarn("Speech recognition isn't supported in this browser (use Chrome, Edge or Safari). The text box works everywhere.");
if (synth) synth.onvoiceschanged = () => pickVoice();
api("/api/config").then((c) => setMode(c.mode, c.model)).catch(() => {});
setPhase("idle", "Press Start call");
