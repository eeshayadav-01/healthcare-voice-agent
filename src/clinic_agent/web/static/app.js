// Browser voice transport: microphone and playback. Speech recognition and the
// agent's voice are Deepgram's, reached only through our server.
//
// Turn-taking is half-duplex: the microphone is muted and nothing is sent
// while the agent speaks or thinks, so the agent cannot hear (and transcribe)
// itself. The caller can interrupt playback with the Interrupt button or Esc,
// which then starts listening.
//
// Read-backs: when a reply contains a proposed booking change, the server
// returns `awaiting_confirmation`. Only when that reply has been fully played
// (or rendered, with speech off) do we report it as delivered. An interrupted
// or broken-off read-back is reported as interrupted and cannot be confirmed.
//
// The server decides what is spoken and when the caller has finished. The
// socket, playback and timing logic is in voice.js.
"use strict";

const $ = (id) => document.getElementById(id);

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
  voice: false,          // the server has a Deepgram key
  mic: null,             // { stream, ctx }: opened once per call, muted unless listening
  listener: null,
  interimEl: null,
  speech: null,          // the reply being played
  speaker: null,         // AudioContext for playback
  turn: 0,               // what comes after an old reply must not disturb a newer one
  switchedOff: new Set(), // checkboxes turned off by a failure, back on at the next call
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
  $("micBtn").disabled = !live || !ui.voice || phase === "thinking";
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

const VOICE_DOWN = "The agent's voice isn't available right now, so replies are shown as text. You can keep typing.";
const HEARING_DOWN = "Speech recognition isn't available right now. You can keep typing, or press Talk to try again.";

function switchOff(id) {
  if ($(id).checked) ui.switchedOff.add(id);
  $(id).checked = false;
}

// Plays the agent's reply. Resolves to "done" (played to the end, or speech is
// off), "interrupted" or "failed".
async function speak(session, reply, marks = {}) {
  if (!$("speakReplies").checked || !ui.voice || !reply.speech.length) return "done";
  stopListening();
  setPhase("speaking");
  const url = `/api/sessions/${session}/speech/${reply.reply_id}`;
  const speech = (ui.speech = Voice.speak(ui.speaker, (signal) => fetch(url, { signal }), marks));
  const outcome = await speech.done;
  if (ui.speech === speech) ui.speech = null;
  if (outcome === "failed" && ui.session === session) {
    // Text only from here on: a read-back that is shown can still be confirmed.
    switchOff("speakReplies");
    showWarn(VOICE_DOWN);
  }
  return outcome;
}

function interrupt() {
  if (ui.speech) {
    ui.speech.stop(); // whoever waits for speak() reports it, then starts listening
  } else if (ui.phase === "listening") {
    stopListening();
    setPhase("idle");
  }
}

// --------------------------------------------------------------- listening

// Opened once per call: opening it takes long enough to lose a quick "no".
function openMic() {
  if (ui.mic) return ui.mic;
  const mic = { stream: null, ctx: null, closed: false };
  mic.ready = (async () => {
    const stream = await navigator.mediaDevices.getUserMedia({
      audio: { channelCount: 1, echoCancellation: true, noiseSuppression: true, autoGainControl: true },
    });
    mic.stream = stream;
    for (const t of stream.getTracks()) {
      t.enabled = false;
      t.onended = () => { // unplugged, or permission withdrawn
        if (ui.mic !== mic) return;
        closeMic();
        if (ui.phase === "listening") hearingFailed("The microphone was disconnected. You can keep typing, or press Talk to try again.");
      };
    }
    mic.ctx = new AudioContext({ sampleRate: 16000 });
    await mic.ctx.audioWorklet.addModule(document.body.dataset.mic);
    const node = new AudioWorkletNode(mic.ctx, "mic");
    node.port.onmessage = (e) => ui.mic === mic && ui.listener && ui.listener.send(e.data);
    mic.ctx.createMediaStreamSource(stream).connect(node);
    await mic.ctx.resume();
    if (mic.closed) release(mic); // the call ended while the browser was asking
  })();
  mic.ready.catch(() => { release(mic); if (ui.mic === mic) ui.mic = null; });
  return (ui.mic = mic);
}

function release(mic) {
  mic.closed = true;
  if (mic.stream) for (const t of mic.stream.getTracks()) t.stop();
  if (mic.ctx && mic.ctx.state !== "closed") mic.ctx.close();
}

function closeMic() {
  if (ui.mic) release(ui.mic);
  ui.mic = null;
}

function muteMic(muted) {
  if (ui.mic && ui.mic.stream) for (const t of ui.mic.stream.getTracks()) t.enabled = !muted;
}

function hearingFailed(text) {
  stopListening();
  switchOff("handsFree");
  showWarn(text);
  setPhase("idle", "Ready: type, or press Talk to try again");
}

async function startListening() {
  if (!ui.voice || !ui.session || ui.phase === "ended" || ui.phase === "thinking") return;
  if (ui.speech) return interrupt(); // listening starts once the interruption is reported
  stopListening();
  const session = ui.session;
  setPhase("listening");
  const mic = openMic();
  try {
    await mic.ready;
  } catch (err) {
    if (ui.session !== session || ui.phase !== "listening") return;
    return hearingFailed(
      err.name === "NotAllowedError" ? "Microphone access was blocked. Allow it in the browser, or use the text box."
        : err.name === "NotFoundError" ? "No microphone was found. You can keep typing."
          : "The microphone couldn't be opened. You can keep typing, or press Talk to try again.");
  }
  if (ui.session !== session || ui.phase !== "listening" || ui.mic !== mic || ui.listener) return;
  const socket = new WebSocket(`${location.origin.replace(/^http/, "ws")}/api/sessions/${session}/listen`);
  ui.listener = Voice.createListener(socket, {
    onPartial: (text) => {
      if (!ui.interimEl) ui.interimEl = addMsg("user", text, "interim");
      else ui.interimEl.textContent = text;
    },
    onTurn: ({ text, endpointing_ms }) => {
      const heard = performance.now();
      const speechEnd = endpointing_ms === undefined ? undefined : heard - endpointing_ms;
      sendTurn(text, "voice", { heard, speechEnd }, { recognition: "final", speech_detected: true });
    },
    onStopped: () => {
      stopListening();
      setPhase("idle", "Ready: press Talk or Space");
    },
    onError: () => {
      reportTiming(session, { recognition: "error" });
      hearingFailed(HEARING_DOWN);
    },
  });
  muteMic(false);
}

function stopListening() {
  muteMic(true);
  if (ui.listener) ui.listener.stop();
  ui.listener = null;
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
  const turn = ++ui.turn;
  stopListening();
  addMsg("user", text, "", source === "voice" ? "voice" : "typed");
  setPhase("thinking");
  let res;
  marks.sent = performance.now();
  try {
    res = await api(`/api/sessions/${session}/turn`, { text, source });
  } catch (err) {
    if (ui.session !== session) return;
    addMsg("agent", "Sorry, I couldn't reach the assistant. Please try again.", "degraded", String(err.message || err));
    setPhase("idle");
    return;
  }
  if (ui.session !== session) return; // the call ended while we waited
  marks.replied = performance.now();
  const cls = res.emergency ? "emergency" : res.degraded ? "degraded" : "";
  const meta = [`${res.latency_ms} ms`, res.emergency && `escalation: ${res.emergency}`, res.degraded && "fallback reply"]
    .filter(Boolean).join(" · ");
  const el = addMsg("agent", res.reply, cls, meta);
  renderState(res.state, res);

  const outcome = await speak(session, res, marks);
  const timings = Voice.timings(marks);
  $("kvVoice").textContent = Voice.describeTimings(timings);
  reportTiming(session, { reply_id: res.reply_id, ...heard, ...timings });
  if (outcome === "interrupted") el.classList.add("cut"); // a failed one is still there to read
  if (res.awaiting_confirmation || outcome !== "done") {
    // Without an operation id: a yes must not confirm a spelling question the caller cut off.
    const body = { operation_id: res.awaiting_confirmation || null };
    const r = await api(`/api/sessions/${session}/${Voice.deliveryReport(outcome)}`, body).catch(() => null);
    if (r && ui.turn === turn) renderState(r.state);
  }
  if (ui.turn !== turn || ui.session !== session) return; // the caller typed something, or hung up
  if (res.ended) return endCall(true);
  if (outcome === "interrupted" || $("handsFree").checked) startListening();
  if (ui.phase !== "listening") setPhase("idle");
}

// -------------------------------------------------------------------- call

async function startCall() {
  if ($("startBtn").disabled) return;
  $("startBtn").disabled = true; // a double click must not start two calls
  const s = await openCall().finally(() => { $("startBtn").disabled = false; });
  if (s) await greet(s);
}

// Resolves to the new session, or to nothing if it couldn't be started.
async function openCall() {
  $("transcript").innerHTML = "";
  $("toolList").innerHTML = '<li class="muted">none yet</li>';
  endCall();
  $("voiceWarn").hidden = true;
  for (const id of ui.switchedOff) $(id).checked = true;
  ui.switchedOff.clear();
  ++ui.turn;
  let s;
  try {
    await configured;
    if (!ui.voice) showWarn(NO_VOICE);
    else {
      ui.speaker = ui.speaker || new AudioContext({ sampleRate: Voice.SPEECH_RATE });
      await ui.speaker.resume(); // allowed because the caller has just clicked
      if ($("handsFree").checked) openMic().ready.catch(() => {}); // asked for now, reported when we listen
    }
    s = await api("/api/sessions", {});
    ui.session = s.session_id;
    setMode(s.mode, s.model);
  } catch (err) {
    closeMic();
    setPhase("idle", "Press Start call");
    showWarn(`Could not start a session: ${err.message}`);
    return;
  }
  return s;
}

async function greet(s) {
  const turn = ui.turn;
  $("startBtn").textContent = "New call";
  renderState({ verified_as: null, pending: null, backend_down: false });
  const text = s.greeting;
  addMsg("agent", text);
  $("kvVoice").textContent = "–";
  setPhase("idle");
  const outcome = await speak(s.session_id, s);
  if (ui.turn !== turn || ui.session !== s.session_id) return;
  if ($("handsFree").checked || outcome === "interrupted") startListening();
  if (ui.phase !== "listening") setPhase("idle");
}

function endCall(byAgent = false) {
  ui.session = null; // first, so nothing below starts listening again
  if (ui.speech) ui.speech.stop();
  stopListening();
  closeMic();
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
  if (ui.speech) interrupt();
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
    if (ui.speech) interrupt();
    sendTurn(s, "text");
  };
  li.appendChild(b);
  $("scenarios").appendChild(li);
}

window.addEventListener("pagehide", () => endCall()); // closes the microphone and any open connection

const NO_VOICE = "Voice is off: the server has no Deepgram key. Type instead; everything else works.";
const configured = api("/api/config").then((c) => {
  setMode(c.mode, c.model);
  ui.voice = c.voice;
  if (!c.voice) showWarn(NO_VOICE);
}).catch(() => {});
setPhase("idle", "Press Start call");
