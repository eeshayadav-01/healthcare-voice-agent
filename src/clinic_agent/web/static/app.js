// The live demo page: microphone, playback and the three views (before, during
// and after a call). Speech recognition and the agent's voice are Deepgram's,
// reached only through our server.
//
// Turn-taking is half-duplex: the microphone is muted and nothing is sent
// while the agent speaks or thinks, so the agent cannot hear (and transcribe)
// itself. The caller can interrupt playback with the Interrupt button or Esc,
// which then starts listening.
//
// Read-backs: when a reply contains a proposed booking change, the server
// returns `awaiting_confirmation`. Only when that reply has been fully played
// (or shown, in a typed call) do we report it as delivered. An interrupted
// or broken-off read-back is reported as interrupted and cannot be confirmed.
//
// However a call ends, the server is told (POST .../end), so that it can't go
// on spending. What the page then shows comes from the server's summary.
//
// The server decides what is spoken and when the caller has finished. The
// socket, playback and timing logic is in voice.js, the wording of figures in
// report.js.
"use strict";

const $ = (id) => document.getElementById(id);

const LINES = [
  "What are your hours, and do you take Aetna?",
  "I'd like a follow-up with Dr. Patel next week.",
  "Hi, this is Maria Garcia. When is my appointment?",
  "My name is Catherine Lee, born August 5th 1979. Do I have any appointments?",
  "This is James Wilson, November 2nd 1972. Cancel my appointment.",
  "Should I double my blood pressure medication?",
  "I'm having chest pain right now.",
  "Can I talk to a real person?",
];
const BARS = 48;
const TICK_MS = 70;

const ui = {
  session: null,
  phase: "idle",         // idle | connecting | listening | thinking | speaking | interrupted | ended
  voice: false,          // the server has a Deepgram key
  listen: false,         // the caller wants the microphone on whenever it is their turn
  aloud: false,          // replies are spoken
  voiceDown: false,      // speech failed in this call: text only until the next one
  mic: null,             // { stream, ctx, meter }: opened once per call, muted unless listening
  listener: null,
  interimEl: null,
  speech: null,          // the reply being played
  speaker: null,         // { ctx, meter } for playback
  turn: 0,               // what comes after an old reply must not disturb a newer one
  started: 0,
  shown: null,           // the ended call whose summary is on the page
};

// ------------------------------------------------------------------ helpers

async function api(path, body) {
  const res = await fetch(path, {
    method: body === undefined ? "GET" : "POST",
    headers: { "Content-Type": "application/json" },
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  if (!res.ok) {
    const err = new Error((await res.json().catch(() => ({}))).detail || `HTTP ${res.status}`);
    err.status = res.status;
    throw err;
  }
  return res.json();
}

const wait = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

function add(parent, tag, text, cls) {
  const el = document.createElement(tag);
  if (text !== undefined) el.textContent = text;
  if (cls) el.className = cls;
  parent.appendChild(el);
  return el;
}

function show(view) {
  document.body.dataset.view = view;
  window.scrollTo(0, 0);
}

function idleText() {
  if (ui.listen) return ["Your turn", ""];
  return ui.aloud ? ["Muted", "Press Talk to speak, or type below"] : ["Your turn", "Type your reply below"];
}

function setPhase(phase, hint) {
  ui.phase = phase;
  const [text, usual] = {
    idle: idleText(),
    connecting: ["Connecting", ""],
    listening: ["Listening", "Speak, or type below"],
    thinking: ["Processing", ""],
    speaking: ["Speaking", "Press Esc or Interrupt to cut in"],
    interrupted: ["Interrupted", "A read-back you cut off can't be confirmed"],
    ended: ["Call ended", ""],
  }[phase];
  $("stateText").textContent = text;
  $("stateHint").textContent = hint || usual;
  for (const li of $("phases").children) li.classList.toggle("on", li.dataset.phase === phase);
  const live = Boolean(ui.session) && phase !== "ended";
  $("micBtn").disabled = !live || !ui.voice;
  $("micBtn").textContent = ui.listen ? "Mute" : "Talk";
  $("stopBtn").disabled = phase !== "speaking";
  $("sendBtn").disabled = !live || phase === "thinking";
  $("endBtn").disabled = !live;
  $("outage").disabled = !live;
}

function addMsg(role, text, cls = "") {
  const log = $("transcript");
  const el = add(log, "div", undefined, `msg ${role} ${cls}`.trim());
  add(el, "span", role === "user" ? "You" : cls === "readback" ? "Agent, reading back a change" : role === "agent" ? "Agent" : "Demo");
  add(el, "p", text);
  if (document.body.dataset.view === "during") {
    log.scrollTop = log.scrollHeight;
    if (log.scrollHeight <= log.clientHeight) el.scrollIntoView({ block: "nearest" }); // on a phone the page scrolls, not the log
  }
  return el;
}

function warn(text) {
  $("warn").textContent = text || "";
  $("warn").hidden = !text;
}

// --------------------------------------------------------------- inspector

function renderState(state) {
  if (!state) return;
  $("kvCaller").textContent = state.verified_as ? `${state.verified_as}, verified` : "Not verified";
  const p = state.pending;
  const kinds = { book: "Booking", reschedule: "Reschedule", cancel: "Cancellation", verify: "Identity check", register: "Registration", handoff: "Message to staff" };
  $("kvPending").textContent = p ? `${kinds[p.kind] || p.kind}, waiting for a yes` : "None";
  $("kvHeard").textContent = p ? (p.presented ? "Yes" : "Not yet") : "–";
  $("kvSafety").textContent = state.emergency ? "Emergency: changes locked" : "No escalation";
  $("kvClinic").textContent = state.backend_down ? "Down (simulated)" : "Up";
  $("outage").checked = Boolean(state.backend_down);
}

function renderTools(calls) {
  const list = $("toolList");
  list.replaceChildren();
  if (!calls.length) add(list, "li", "None");
  for (const c of calls) {
    const li = add(list, "li");
    add(li, "span", c.tool, "mono");
    add(li, "span", `${c.ok ? "ok" : c.code}, ${c.ms} ms`);
  }
}

// By voice: from the last word to the first sound. Typed: only the reply itself.
function renderTimings(t) {
  const bar = $("timeBar");
  bar.replaceChildren();
  const voice = t.response_gap_ms !== undefined;
  bar.hidden = !voice;
  $("timeLine").textContent = voice ? `${Report.seconds(t.response_gap_ms)} from your last word to the first sound`
    : t.request_ms !== undefined ? `${Report.seconds(t.request_ms)} from sending to the reply, as text` : "Nothing measured yet.";
  if (!voice) return;
  for (const [label, ms] of [["Hearing", t.endpointing_ms], ["Reply", t.request_ms], ["Voice", t.speech_start_ms]]) {
    const part = add(bar, "div");
    part.style.flexGrow = Math.max(1, ms || 0);
    add(part, "b", label);
    add(part, "span", ms === undefined ? "–" : `${ms} ms`, "mono");
  }
}

function refreshCost(session) {
  api(`/api/sessions/${session}/summary`).then((s) => {
    if (ui.session === session) $("kvCost").textContent = Report.money(s.cost.estimated_usd);
  }).catch(() => {});
}

function openInspector(open) {
  $("inspector").hidden = !open;
  $("inspectorBtn").setAttribute("aria-expanded", String(open));
  $("inspectorBtn").textContent = open ? "Hide engineering inspector" : "Open engineering inspector";
}

// ---------------------------------------------------------------- waveform

// Real sound only: the reply while it plays, the microphone while it listens,
// and flat otherwise.
const bars = Array.from({ length: BARS }, () => add($("wave"), "i"));
const levels = new Array(BARS).fill(0);
const samples = new Float32Array(1024);
let ticking = null;

function tick() {
  const meter = ui.phase === "speaking" ? ui.speaker && ui.speaker.meter : ui.phase === "listening" ? ui.mic && ui.mic.meter : null;
  if (meter) meter.getFloatTimeDomainData(samples);
  levels.push(meter ? Voice.level(samples) : 0);
  levels.shift();
  bars.forEach((bar, i) => { bar.style.transform = `scaleY(${Math.max(0.05, levels[i]).toFixed(3)})`; });
  $("clock").textContent = Report.clock(performance.now() - ui.started);
}

function startClock() {
  ui.started = performance.now();
  $("clock").textContent = "0:00";
  clearInterval(ticking);
  // Someone who asked for less motion gets the clock, without the moving bars.
  const still = matchMedia("(prefers-reduced-motion: reduce)").matches;
  ticking = still ? setInterval(() => { $("clock").textContent = Report.clock(performance.now() - ui.started); }, 500) : setInterval(tick, TICK_MS);
}

function stopClock() {
  clearInterval(ticking);
  levels.fill(0);
  for (const bar of bars) bar.style.transform = "";
}

// ---------------------------------------------------------------- speaking

const VOICE_DOWN = "The agent's voice isn't available right now, so replies are shown as text. You can keep typing.";
const HEARING_DOWN = "Speech recognition isn't available right now. You can keep typing, or press Talk to try again.";

async function openSpeaker() { // called from a click, or the browser won't allow sound
  if (!ui.speaker) {
    const ctx = new AudioContext({ sampleRate: Voice.SPEECH_RATE });
    const meter = ctx.createAnalyser();
    meter.fftSize = 1024;
    meter.connect(ctx.destination);
    ui.speaker = { ctx, meter };
  }
  await ui.speaker.ctx.resume();
}

// Plays the agent's reply. Resolves to "done" (played to the end, or not to be
// spoken), "interrupted" or "failed".
async function speak(session, reply, marks = {}) {
  if (!ui.aloud || !ui.voice || !reply.speech.length) return "done";
  stopListening();
  setPhase("speaking");
  const url = `/api/sessions/${session}/speech/${reply.reply_id}`;
  const speech = (ui.speech = Voice.speak(ui.speaker.ctx, (signal) => fetch(url, { signal }), marks, ui.speaker.meter));
  const outcome = await speech.done;
  if (ui.speech === speech) ui.speech = null;
  if (outcome === "failed" && ui.session === session) {
    // Text only from here on: a read-back that is shown can still be confirmed.
    ui.aloud = false;
    ui.voiceDown = true;
    warn(VOICE_DOWN);
  }
  return outcome;
}

function interrupt() {
  if (ui.speech) ui.speech.stop(); // whoever waits for speak() reports it, then starts listening
}

// --------------------------------------------------------------- listening

// Opened once per call: opening it takes long enough to lose a quick "no".
function openMic() {
  if (ui.mic) return ui.mic;
  const mic = { stream: null, ctx: null, meter: null, closed: false };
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
    const source = mic.ctx.createMediaStreamSource(stream);
    source.connect(node);
    mic.meter = mic.ctx.createAnalyser();
    mic.meter.fftSize = 1024;
    source.connect(mic.meter);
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

function stopListening() {
  muteMic(true);
  if (ui.listener) ui.listener.stop();
  ui.listener = null;
  if (ui.interimEl) { ui.interimEl.remove(); ui.interimEl = null; }
}

function hearingFailed(text) {
  stopListening();
  ui.listen = false;
  warn(text);
  setPhase("idle", "Type below, or press Talk to try again");
}

async function startListening() {
  if (!ui.voice || !ui.session || ["ended", "thinking", "connecting"].includes(ui.phase) || ui.speech) return;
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
      else ui.interimEl.lastChild.textContent = text;
    },
    onTurn: ({ text, endpointing_ms }) => {
      const heard = performance.now();
      const speechEnd = endpointing_ms === undefined ? undefined : heard - endpointing_ms;
      sendTurn(text, "voice", { heard, speechEnd }, { recognition: "final", speech_detected: true });
    },
    onStopped: () => {
      stopListening();
      ui.listen = false;
      setPhase("idle", "I stopped listening. Press Talk or Space to go on");
    },
    onError: () => {
      reportTiming(session, { recognition: "error" });
      hearingFailed(HEARING_DOWN);
    },
  });
  muteMic(false);
}

async function toggleMic() {
  if ($("micBtn").disabled) return;
  ui.listen = !ui.listen;
  if (!ui.listen) {
    stopListening();
    if (ui.phase === "listening") return setPhase("idle");
  } else {
    if (!ui.voiceDown) {
      try {
        await openSpeaker();
        ui.aloud = true;
      } catch { /* no sound: replies stay text */ }
    }
    if (ui.phase === "idle" && ui.listen) return startListening();
  }
  if (ui.session) setPhase(ui.phase); // the button's label
}

// ------------------------------------------------------------------- turns

// Numbers and fixed labels only, never words. Losing a report doesn't matter.
function reportTiming(session, body) {
  if (session) api(`/api/sessions/${session}/timing`, body).catch(() => {});
}

async function sendTurn(text, source, marks = {}, heard = {}) {
  if (!ui.session || ui.phase === "thinking" || ui.phase === "connecting") return;
  const session = ui.session;
  const turn = ++ui.turn;
  stopListening();
  addMsg("user", text);
  setPhase("thinking");
  let res;
  marks.sent = performance.now();
  try {
    res = await api(`/api/sessions/${session}/turn`, { text, source });
  } catch (err) {
    if (ui.session !== session) return;
    if (err.status === 404 || err.status === 409) { // expired, or ended elsewhere: no use trying again
      addMsg("note", err.message);
      return endCall();
    }
    addMsg("note", "I couldn't reach the assistant. Please try again.", "degraded");
    setPhase("idle", "Type or say it again");
    if (ui.listen) startListening();
    return;
  }
  if (ui.session !== session) return; // the call ended while we waited
  marks.replied = performance.now();
  const said = addMsg("agent", res.reply, res.emergency ? "emergency" : res.awaiting_confirmation ? "readback" : res.degraded ? "degraded" : "");
  renderState(res.state);
  renderTools(res.tool_calls);

  const outcome = await speak(session, res, marks);
  const timings = Voice.timings(marks);
  if (ui.session === session) renderTimings(timings);
  reportTiming(session, { reply_id: res.reply_id, ...heard, ...timings });
  if (outcome === "interrupted" && ui.turn === turn && ui.session === session) setPhase("interrupted");
  if (outcome === "interrupted") said.firstChild.textContent += ", interrupted";
  if (res.awaiting_confirmation || outcome !== "done") {
    // Without an operation id: a yes must not confirm a spelling question the caller cut off.
    const body = { operation_id: res.awaiting_confirmation || null };
    const r = await api(`/api/sessions/${session}/${Voice.deliveryReport(outcome)}`, body).catch(() => null);
    if (r && ui.turn === turn && ui.session === session) renderState(r.state);
  }
  if (ui.turn !== turn || ui.session !== session) return; // the caller typed something, or hung up
  if (res.ended) return endCall();
  refreshCost(session);
  yourTurn();
}

function yourTurn() {
  if (ui.listen) startListening();
  if (ui.phase !== "listening") setPhase("idle");
}

// -------------------------------------------------------------------- call

const START_BUTTONS = () => [$("startBtn"), $("typeBtn"), $("againBtn"), ...$("lines").querySelectorAll("button")];

// `spoken`: a voice call. `line`: something to say as soon as the agent has greeted.
async function startCall(spoken, line) {
  if ($("startBtn").disabled) return;
  for (const b of START_BUTTONS()) b.disabled = true; // a double click must not start two calls
  try {
    await openCall(spoken, line);
  } finally {
    for (const b of START_BUTTONS()) b.disabled = false;
  }
}

async function openCall(spoken, line) {
  endCall(false);
  ui.shown = null;
  ++ui.turn;
  warn("");
  await configured;
  ui.voiceDown = false;
  ui.listen = ui.aloud = spoken && ui.voice;
  if (spoken && !ui.voice) warn(NO_VOICE);
  let s;
  try {
    if (ui.aloud) {
      setPhase("connecting");
      await openSpeaker();
      openMic(); // asked for now; a refusal is reported when we listen
    }
    s = await api("/api/sessions", {});
  } catch (err) {
    closeMic();
    setPhase("idle");
    $("stateText").textContent = "Ready to take your call";
    show("before");
    return warn(`The call couldn't be started: ${err.message}`);
  }
  ui.session = s.session_id;
  $("transcript").replaceChildren();
  renderState({});
  renderTools([]);
  renderTimings({});
  $("kvCost").textContent = "–";
  show("during");
  startClock();
  if (!spoken) $("textInput").focus();
  greet(s, line); // not awaited: the call is open
}

async function greet(s, line) {
  const turn = ui.turn;
  addMsg("agent", s.greeting);
  setPhase("idle");
  if (line) return sendTurn(line, "text");
  const outcome = await speak(s.session_id, s);
  if (ui.turn !== turn || ui.session !== s.session_id) return;
  if (outcome === "interrupted") setPhase("interrupted");
  yourTurn();
}

// However the call ends: the caller hangs up, the agent has said goodbye, a new
// call starts or the page closes. The server is always told.
function endCall(withSummary = true) {
  const session = ui.session;
  ui.session = null; // first, so nothing below starts listening again
  if (ui.speech) ui.speech.stop();
  stopListening();
  closeMic();
  stopClock();
  if (!session) return;
  setPhase("ended");
  // A beacon is sent even if the page is closing.
  if (!withSummary) return void navigator.sendBeacon(`/api/sessions/${session}/end`);
  return showSummary(session);
}

async function showSummary(session) {
  ui.shown = session;
  $("sumLine").textContent = "Adding it up…";
  $("sumActions").replaceChildren();
  $("sumFacts").replaceChildren();
  $("sumCost").hidden = true;
  show("after");
  $("sumTitle").focus();
  let s;
  try {
    s = await api(`/api/sessions/${session}/end`, {}).catch((err) => {
      if (err.status) throw err;
      return wait(1000).then(() => api(`/api/sessions/${session}/end`, {})); // the network: once more, it stops the spending
    });
  } catch (err) {
    if (ui.shown === session) {
      $("sumLine").textContent = err.status === 404 ? "This call had expired, so there is no summary."
        : "The server couldn't be reached, so there is no summary.";
    }
    return;
  }
  // The last step, the last audio and the last timings may arrive a moment later.
  for (let i = 0; i < 40; i++) {
    if (ui.shown !== session) return;
    renderSummary(s);
    if (i && !s.turn_in_progress) return;
    await wait(1000);
    s = await api(`/api/sessions/${session}/summary`).catch(() => s);
  }
}

function renderSummary(s) {
  const line = Report.headline(s);
  if ($("sumLine").textContent !== line) $("sumLine").textContent = line; // read out only when it changes
  $("sumActions").replaceChildren();
  for (const a of Report.actions(s)) {
    const li = add($("sumActions"), "li", undefined, a.bad ? "warnline" : "");
    add(li, "b", a.title);
    add(li, "span", a.detail);
  }
  $("sumFacts").replaceChildren();
  for (const [value, label] of Report.facts(s)) {
    const div = add($("sumFacts"), "div");
    add(div, "dt", label);
    add(div, "dd", value);
  }
  $("sumCost").textContent = Report.costNote(s);
  $("sumCost").hidden = !$("sumCost").textContent;
}

// ---------------------------------------------------------------- wiring

$("startBtn").onclick = () => startCall(true);
$("typeBtn").onclick = () => startCall(false);
$("againBtn").onclick = () => {
  ui.shown = null;
  setPhase("idle");
  $("stateText").textContent = "Ready to take your call";
  $("stateHint").textContent = READY_HINT();
  $("clock").textContent = "0:00";
  show("before");
  $("startBtn").focus();
};
$("copyBtn").onclick = async () => {
  const text = [...$("transcript").children].map((m) => `${m.firstChild.textContent}: ${m.lastChild.textContent}`).join("\n");
  const ok = await navigator.clipboard.writeText(text).then(() => true, () => false);
  $("copyBtn").textContent = ok ? "Copied" : "Couldn't copy";
  setTimeout(() => { $("copyBtn").textContent = "Copy transcript"; }, 2000);
};
$("endBtn").onclick = () => endCall();
$("micBtn").onclick = toggleMic;
$("stopBtn").onclick = interrupt;
$("inspectorBtn").onclick = () => openInspector($("inspector").hidden);
$("textForm").onsubmit = (e) => {
  e.preventDefault();
  const t = $("textInput").value.trim();
  if (!t || $("sendBtn").disabled) return;
  $("textInput").value = "";
  interrupt();
  sendTurn(t, "text");
};
$("outage").onchange = async (e) => {
  const session = ui.session;
  if (!session) return;
  const r = await api(`/api/sessions/${session}/faults`, { backend_down: e.target.checked }).catch((err) => warn(err.message));
  if (r && ui.session === session) renderState(r.state);
};
$("resetBtn").onclick = async () => {
  if (!confirm("Reset all demo appointments to the seed data?")) return;
  await api("/api/reset", {}).then(() => warn("Demo data was reset."), (err) => warn(`Demo data couldn't be reset: ${err.message}`));
};
document.addEventListener("keydown", (e) => {
  if (!ui.session) return;
  if (e.code === "Escape") interrupt();
  // Space on a button or in the text box keeps its own meaning.
  if (e.code === "Space" && e.target === document.body && !e.repeat) { e.preventDefault(); toggleMic(); }
});
for (const line of LINES) add(add($("lines"), "li"), "button", line).onclick = () => startCall(false, line);

window.addEventListener("pagehide", () => { // also closes the microphone and any open connection
  if (!ui.session) return;
  endCall(false);
  show("before");
});

const NO_VOICE = "Voice is off: the server has no Deepgram key. Type instead; everything else works.";
const READY_HINT = () => (ui.voice ? "Your browser will ask for the microphone" : "Voice is off here, so this will be a typed call");
const configured = api("/api/config").then((c) => {
  ui.voice = c.voice;
  $("stateHint").textContent = READY_HINT();
  $("outageRow").hidden = !c.faults_enabled;
  $("resetBtn").hidden = !c.reset_enabled;
  if (c.mode !== "live") $("modeLine").textContent = "Offline stand-in: replies are rule-based, not Claude's";
}).catch(() => {});
openInspector(matchMedia("(min-width: 901px)").matches);
