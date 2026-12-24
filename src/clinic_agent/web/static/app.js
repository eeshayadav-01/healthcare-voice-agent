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
// socket, playback and timing logic is in voice.js, the wording in report.js and
// timeline.js, the guided calls in data/scenarios.yaml.
"use strict";

const $ = (id) => document.getElementById(id);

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
  log: null,             // { session, events, last, open }: the timeline of the latest call
  faults: false,         // the server lets us simulate an outage
  picked: null,          // the guided call chosen on the start page
  about: $("modeLine").textContent, // the line under the clinic's name
  guide: null,           // { scenario, next, outageDone } while a guided call runs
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
  for (const b of $("guideSteps").querySelectorAll("button")) b.disabled = !live || phase === "thinking" || phase === "connecting";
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

// The server's timeline of this call. Requests are made one at a time, so that no
// event is added twice; one asked for meanwhile is made afterwards.
async function refreshTimeline(session) {
  const log = ui.log;
  if (!log || log.session !== session) return;
  log.again = true;
  if (log.busy) return;
  log.busy = true;
  while (log.again) {
    log.again = false;
    const r = await api(`/api/sessions/${session}/trace?after=${log.last}`).catch(() => null);
    if (!r || ui.log !== log) break;
    log.events.push(...r.events);
    log.last = r.last_seq;
    if (r.events.length) renderTimeline(log);
  }
  log.busy = false;
}

function renderTimeline(log) {
  const box = $("timeline");
  const atEnd = box.scrollHeight - box.scrollTop - box.clientHeight < 40; // don't pull away someone who is reading
  box.replaceChildren();
  for (const t of Timeline.turns(log.events)) {
    if (!t.steps.length) continue;
    const head = add(box, "h4", t.turn ? `Turn ${t.turn}` : "Before the first turn");
    if (t.ms !== null) add(head, "span", `${Report.seconds(t.ms)} in the agent`, "mono");
    const list = add(box, "ol");
    for (const s of t.steps) {
      const li = add(list, "li", undefined, s.look);
      add(li, "span", s.at, "mono at");
      const what = add(li, "div");
      add(what, "b", s.title, s.mono ? "mono" : "");
      add(what, "span", s.detail);
      if (s.data) {
        const more = add(what, "details");
        more.open = log.open.has(s.seq);
        more.ontoggle = () => (more.open ? log.open.add(s.seq) : log.open.delete(s.seq));
        add(more, "summary", "Input and output");
        add(more, "pre", s.data);
      }
      add(li, "span", s.ms, "mono");
    }
  }
  if (atEnd) box.scrollTop = box.scrollHeight;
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

// ------------------------------------------------------------ guided calls

function renderLibrary(scenarios) {
  const groups = new Map();
  for (const s of scenarios) {
    if (!groups.has(s.group)) {
      const box = add($("scnList"), "div");
      add(box, "h3", s.group);
      groups.set(s.group, add(box, "ul"));
    }
    const button = add(add(groups.get(s.group), "li"), "button", s.name);
    button.dataset.id = s.id;
    button.onclick = () => {
      pick(s);
      // On a phone the card is below the list.
      if ($("scnCard").getBoundingClientRect().top > window.innerHeight * 0.6) $("scnName").focus();
    };
  }
  pick(scenarios[0]);
}

function pick(scenario) {
  ui.picked = scenario;
  for (const b of $("scnList").querySelectorAll("button")) b.setAttribute("aria-pressed", String(b.dataset.id === scenario.id));
  $("scnGroup").textContent = scenario.group;
  $("scnName").textContent = scenario.name;
  $("scnWho").textContent = scenario.who === "Anyone" ? "Say this, as anyone" : `Say this as ${scenario.who}`;
  $("scnSteps").replaceChildren();
  for (const s of scenario.steps) add($("scnSteps"), "li", s.say || s.do, s.do ? "do" : "");
  for (const [id, key] of [["scnExpect", "expect"], ["scnShows", "shows"], ["scnWatch", "watch"]]) $(id).textContent = scenario[key];
  $("scnCard").hidden = false;
  renderPicked();
}

// What can't run here is switched off, with the reason.
function renderPicked() {
  const s = ui.picked;
  if (!s) return;
  const noOutage = s.outage && !ui.faults;
  $("scnVoiceBtn").disabled = !ui.voice || noOutage;
  $("scnTextBtn").disabled = Boolean(s.needs_voice) || noOutage;
  const note = noOutage ? "Simulated outages are switched off on this server."
    : s.needs_voice ? `This one needs voice: only a spoken read-back can be interrupted.${ui.voice ? "" : " Voice is off on this server."}`
      : ui.voice ? "" : "Voice is off on this server, so this can only run as text.";
  $("scnNote").textContent = note;
  $("scnNote").hidden = !note;
}

function startGuide(scenario) {
  ui.guide = scenario ? { scenario, next: 0, outageDone: false } : null;
  $("guide").hidden = $("sayNext").hidden = !scenario;
  $("modeLine").textContent = scenario ? `Guided call: ${scenario.name}` : ui.about;
  if (!scenario) return;
  $("guideTitle").textContent = scenario.name;
  $("guideWho").textContent = scenario.who === "Anyone" ? "Say a line, or click it to send it as text." : `You are ${scenario.who}. Say a line, or click it to send it as text.`;
  $("guideWatch").textContent = `Watch below: ${scenario.watch}`;
  renderGuide();
}

function renderGuide() {
  const { scenario, next } = ui.guide;
  $("guideSteps").replaceChildren();
  scenario.steps.forEach((s, i) => {
    const li = add($("guideSteps"), "li", undefined, i < next ? "done" : i === next ? "next" : "");
    if (i === next) li.setAttribute("aria-current", "step");
    if (s.do && !s.action) return add(li, "p", s.do);
    const button = add(li, "button", s.say || s.do, s.do ? "do" : "");
    button.disabled = ui.phase === "thinking" || ui.phase === "connecting";
    button.onclick = () => doStep(i);
  });
  const step = scenario.steps[next];
  $("sayNext").hidden = !step;
  $("sayNext").disabled = Boolean(step && step.do && !step.action);
  $("sayNext").textContent = step ? (step.say ? `Say next: ${step.say}` : step.do) : "";
}

function doStep(i) {
  const step = ui.guide.scenario.steps[i];
  if (step.action === "end_outage") return setOutage(false);
  if (ui.phase === "thinking" || ui.phase === "connecting") return;
  interrupt();
  ui.guide.next = i; // this very line, not an earlier one with the same words
  sendTurn(step.say, "text");
}

function advanceGuide(done) {
  if (!ui.guide || done < 0) return;
  ui.guide.next = done + 1;
  renderGuide();
}

function followGuide(text) {
  if (ui.guide) advanceGuide(Timeline.used(ui.guide.scenario.steps, ui.guide.next, text));
}

// A read-back was cut off: the step to `do` that has no button is done.
function guideInterrupted() {
  if (ui.guide) advanceGuide(ui.guide.scenario.steps.findIndex((s, i) => i >= ui.guide.next && s.do && !s.action));
}

// The outage scenario: the clinic system goes down once a booking has been read back.
async function outageIfDue(res) {
  const g = ui.guide;
  if (!g || !g.scenario.outage || g.outageDone || !res.awaiting_confirmation || !res.state.pending || res.state.pending.kind !== "book") return;
  g.outageDone = true;
  await setOutage(true);
}

async function setOutage(down) {
  const session = ui.session;
  if (!session) return;
  const r = await api(`/api/sessions/${session}/faults`, { backend_down: down }).catch((err) => warn(err.message));
  if (r && ui.session === session) {
    renderState(r.state);
    const step = ui.guide && ui.guide.scenario.steps[ui.guide.next];
    if (!down && step && step.action === "end_outage") advanceGuide(ui.guide.next);
  }
  refreshTimeline(session);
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
    onEnded: endedByServer,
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
  if (session) api(`/api/sessions/${session}/timing`, body).then(() => refreshTimeline(session), () => {});
}

async function sendTurn(text, source, marks = {}, heard = {}) {
  if (!ui.session || ui.phase === "thinking" || ui.phase === "connecting") return;
  const session = ui.session;
  const turn = ++ui.turn;
  stopListening();
  addMsg("user", text);
  followGuide(text);
  setPhase("thinking");
  let res;
  marks.sent = performance.now();
  try {
    res = await api(`/api/sessions/${session}/turn`, { text, source });
  } catch (err) {
    if (ui.session !== session) return;
    if (err.status === 404 || err.status === 409) { // expired, or ended elsewhere: no use trying again
      return endedByServer(err.message);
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
  refreshTimeline(session);
  await outageIfDue(res);
  if (ui.turn !== turn || ui.session !== session) return;

  const outcome = await speak(session, res, marks);
  const timings = Voice.timings(marks);
  if (ui.session === session) renderTimings(timings);
  reportTiming(session, { reply_id: res.reply_id, ...heard, ...timings });
  if (outcome === "interrupted" && ui.turn === turn && ui.session === session) setPhase("interrupted");
  if (outcome === "interrupted" && ui.turn === turn && ui.session === session && res.awaiting_confirmation) guideInterrupted();
  if (outcome === "interrupted") said.firstChild.textContent += ", interrupted";
  if (res.awaiting_confirmation || outcome !== "done") {
    // Without an operation id: a yes must not confirm a spelling question the caller cut off.
    const body = { operation_id: res.awaiting_confirmation || null };
    const r = await api(`/api/sessions/${session}/${Voice.deliveryReport(outcome)}`, body).catch(() => null);
    if (r && ui.turn === turn && ui.session === session) renderState(r.state);
    refreshTimeline(session);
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

const START_BUTTONS = () => [$("startBtn"), $("typeBtn"), $("againBtn"), $("scnVoiceBtn"), $("scnTextBtn")];

// `spoken`: a voice call. `scenario`: a guided one; typed, it says its first line itself.
async function startCall(spoken, scenario = null) {
  if ($("startBtn").disabled) return;
  for (const b of START_BUTTONS()) b.disabled = true; // a double click must not start two calls
  try {
    await openCall(spoken, scenario);
  } finally {
    for (const b of START_BUTTONS()) b.disabled = false;
    renderPicked();
  }
}

async function openCall(spoken, scenario) {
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
  ui.log = { session: ui.session, events: [], last: 0, open: new Set(), busy: false, again: false };
  $("timeline").replaceChildren();
  refreshTimeline(ui.session);
  startGuide(scenario);
  renderTimings({});
  $("kvCost").textContent = "–";
  show("during");
  startClock();
  if (!spoken) $("textInput").focus();
  greet(s, scenario && !spoken ? scenario.steps[0].say : null); // not awaited: the call is open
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

// The call expired, was ended elsewhere or reached a limit of the public demo.
function endedByServer(why) {
  addMsg("note", why);
  warn(why);
  return endCall();
}

async function showSummary(session) {
  ui.shown = session;
  $("sumLine").textContent = "Adding it up…";
  $("sumActions").replaceChildren();
  $("sumFacts").replaceChildren();
  $("sumCost").hidden = true;
  $("sumScenario").hidden = !ui.guide;
  if (ui.guide) $("sumScenario").textContent = `Guided call: ${ui.guide.scenario.name}. Expected behavior: ${ui.guide.scenario.expect}`;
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
    refreshTimeline(session);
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
function goHome() {
  ui.shown = null;
  $("modeLine").textContent = ui.about;
  setPhase("idle");
  $("stateText").textContent = "Ready to take your call";
  $("stateHint").textContent = READY_HINT();
  $("clock").textContent = "0:00";
  warn("");
  show("before");
  $("startBtn").focus({ preventScroll: true });
}
$("homeBtn").onclick = $("againBtn").onclick = goHome;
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
$("outage").onchange = (e) => setOutage(e.target.checked);
$("resetBtn").onclick = async () => {
  if (!confirm("Reset the demo appointments to the seed data?")) return;
  await api("/api/reset", {}).then(() => warn("Demo data was reset."), (err) => warn(`Demo data couldn't be reset: ${err.message}`));
};
document.addEventListener("keydown", (e) => {
  if (!ui.session) return;
  if (e.code === "Escape") interrupt();
  // Space on a button or in the text box keeps its own meaning.
  if (e.code === "Space" && e.target === document.body && !e.repeat) { e.preventDefault(); toggleMic(); }
});
$("scnVoiceBtn").onclick = () => startCall(true, ui.picked);
$("sayNext").onclick = () => doStep(ui.guide.next);
$("scnTextBtn").onclick = () => startCall(false, ui.picked);

window.addEventListener("pagehide", () => { // also closes the microphone and any open connection
  if (!ui.session) return;
  endCall(false);
  show("before");
});

const NO_VOICE = "Voice is off: the server has no Deepgram key. Type instead; everything else works.";
const PHONE_NOTES = {
  closed: "The telephone line is closed for now. Its budget resets at midnight UTC.",
  approved: "Telephone calls are limited to approved numbers.",
};
const READY_HINT = () => (ui.phone ? "By telephone, or here in the browser" : ui.voice ? "Your browser will ask for the microphone" : "Voice is off here, so this will be a typed call");
const configured = api("/api/config").then((c) => {
  ui.voice = c.voice;
  $("stateHint").textContent = READY_HINT();
  $("outageRow").hidden = !c.faults_enabled;
  $("resetRow").hidden = !c.reset_enabled;
  if (c.own_data) $("resetNote").textContent = "Your calls use your own copy of the demo data. Reset it before repeating a call. It is deleted after 30 minutes without use.";
  if (c.closed) warn(c.closed);
  $("phoneNote").textContent = PHONE_NOTES[c.phone_line] || "";
  $("phoneNote").hidden = !$("phoneNote").textContent;
  if (c.phone) {
    // The number comes first, and the browser call second. Without a number, the page stays as it is.
    ui.phone = true;
    $("stateHint").textContent = READY_HINT();
    $("startBtn").className = "pill";
    $("wave").classList.add("quiet");
    $("startBtn").textContent = "Call in the browser";
    const link = document.createElement("a");
    link.className = "pill bright big";
    link.textContent = c.phone.replace(/^\+1(\d{3})(\d{3})(\d{4})$/, "Call ($1) $2-$3");
    link.href = `tel:${c.phone}`;
    $("phoneSpot").replaceChildren(link);
    $("phoneLine").hidden = false;
  }
  ui.faults = c.faults_enabled;
  if (c.mode !== "live") $("modeLine").textContent = ui.about = "Offline stand-in: replies are rule-based, not Claude's";
}).catch(() => {});
Promise.all([api("/api/scenarios"), configured]).then(([scenarios]) => renderLibrary(scenarios))
  .catch(() => { $("scnList").textContent = "The guided calls couldn't be loaded. Start call still works."; });
openInspector(matchMedia("(min-width: 901px)").matches);
