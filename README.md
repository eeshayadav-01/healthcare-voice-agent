# healthcare-voice-agent

[![CI](https://github.com/eeshayadav-01/healthcare-voice-agent/actions/workflows/ci.yml/badge.svg)](https://github.com/eeshayadav-01/healthcare-voice-agent/actions/workflows/ci.yml)

**[Try the live demo](https://sunrise-voice-agent.fly.dev)**, by voice in Chrome, by typing, or by telephone when the
page shows a number. It has a daily spending limit, so calls may be closed for the rest of a busy day. Please use made-up details only.

A voice AI receptionist for **Sunrise Family Clinic**, a fictional family
medicine practice. Callers talk to it in the browser or by telephone through Twilio, with speech by Deepgram.
It books, reschedules and cancels appointments, answers clinic questions, and records requests for staff.
A live transfer to a person is planned, not implemented.
It does not give medical advice, and it escalates emergencies with a fixed
script before the model is involved.

Both transports use the same call session, conversation engine and safety rules. In your own copy, telephone
support is off until it is configured. It then accepts approved numbers only, unless you make the line public
([docs/PHONE.md](docs/PHONE.md)).

> **Portfolio project. All data is synthetic.** Identity checks are
> simulated (name + date of birth); that is not real authentication. The
> system is not HIPAA-compliant and is not medically validated.

The core design principle: **the LLM proposes, the application decides.** Claude
(`claude-opus-5-5`) manages the conversation and requests tools. Application
code enforces the critical invariants: identity verification before access,
explicit consent to a validated read-back, transactional integrity (no double
bookings), truthful outcome reporting, and deterministic 911/988 escalation.

| | |
|---|---|
| Deterministic tests | 1324, no API key and no network (`uv run pytest`) |
| Live text evaluation | 19 scenarios against the real model, with measured latency and cost: [evals/README.md](evals/README.md) |
| Browser voice delay | median 3.7 s over 16 spoken turns in 3 calls, end of speech to first sound: [how it was measured](evals/README.md#voice-delay-separate-from-the-text-evaluation) |
| Telephone calls | five test calls by one caller: median 2.9 s over 42 replies, measured at the server, so not comparable with the browser figure. No unconfirmed changes, but one spelled name took three read-backs: [results](docs/PHONE.md#results-2026-12-23) |
| Case study | [docs/CASE_STUDY.md](docs/CASE_STUDY.md): design decisions, failure analysis, measured results and limitations |
| Decision records | [docs/adr](docs/adr/README.md): the context, alternatives and trade-offs of fourteen decisions |
| Design log | [ENGINEERING_NOTES.md](ENGINEERING_NOTES.md): decisions, bugs found, limitations |

![The home page: a short description, the call panel and measured results](docs/images/home.png)

![A live call: the transcript, and the engineering inspector with the call's state and timeline](docs/images/call.png)

## Architecture

```mermaid
flowchart LR
    subgraph Transports
        B["Browser voice UI<br/>(microphone and playback,<br/>half-duplex)"]
        P["Telephone through Twilio<br/>(interrupt by speaking)"]
        C[Text CLI]
        E[Live eval harness]
    end
    CS["CallSession (one per call)<br/>turns, read-backs, speech,<br/>limits, hang-up"]
    subgraph Core["ConversationEngine (one per call)"]
        G["1. Emergency / crisis check<br/>(keywords, fixed script, no LLM)"]
        A["2. strict yes-check on caller's words;<br/>pending proposal kept only if<br/>this turn answers its read-back"]
        L["3. Claude tool loop<br/>claude-opus-5-5, effort low,<br/>prompt caching, refusal fallback"]
        D["4. Degraded reply / handoff<br/>on LLM failure"]
    end
    subgraph Exec["ToolExecutor + SessionState"]
        X["identity, two-phase commit,<br/>idempotency, emergency lock,<br/>outage tracking"]
    end
    subgraph Backend["Mock clinic system"]
        F[FastAPI] --> S[ClinicService] --> Q[(SQLite)]
    end
    B & P <-->|audio, events| CS
    CS <-->|audio, text| V["Deepgram<br/>Flux (listening)<br/>Aura-2 (speaking)"]
    CS & C & E -->|text| G --> A --> L
    L -->|tool calls| X -->|HTTP| F
    L -.-> D
```

Lifecycle of a booking:

1. The caller gives their name and DOB and the agent calls `verify_patient`,
   which only **proposes** the check. The app (not the model) reads the name
   and DOB back; the lookup runs only after the caller's yes. The session,
   not the model, then holds the patient id.
2. `find_slots` returns real openings; the agent offers at most three.
3. `book_appointment` also only proposes. The app ends the model's turn and
   speaks a read-back built from the validated slot ("To confirm, I'll book a
   follow-up visit with Dr. Priya Patel on ... Shall I go ahead?"). Nothing
   is written.
4. The transport reports when the read-back was **fully delivered** (spoken
   or shown). On the telephone, Twilio must confirm the playback, and the
   caller must not have been speaking across its end. An interrupted read-back cancels the proposal.
5. The proposal survives only into the caller's very next turn, and only if
   that whole turn is a plain yes ("yes, but make it 3 PM" or "sure, let me
   grab a pen" is not). Anything else cancels it and the model is told why.
   Only then can `confirm_operation` commit, once, with an idempotency key.

A new patient registers the same way, with one more check: the caller must
spell their first and last name letter by letter (code reads the letters
from the caller's own words, or from a spelling the agent read out and the
caller answered with a plain yes), and the read-back spells them. A likely duplicate record is created and flagged for staff, never
merged, and the caller hears the same thing either way, so registration
can't be used to find out who is a patient.

More detail, including why each rule lives in code rather than in the
prompt: [ENGINEERING_NOTES.md §1, §4, §5](ENGINEERING_NOTES.md).

## Setup

Requirements: Python 3.14, [uv](https://docs.astral.sh/uv/) (`brew install uv`),
and a browser with a microphone for voice (tested in Google Chrome).

```bash
uv sync
cp .env.example .env
```

For the live model, sign in with `ant auth login` (a Claude Console
account), or put an `ANTHROPIC_API_KEY` in `.env`. Without credentials the
app runs in a clearly labelled **offline mock** mode that answers clinic
FAQs only.

For voice, put a `DEEPGRAM_API_KEY` in `.env` (free credit at
[console.deepgram.com](https://console.deepgram.com)). Only the server uses
it. Without one, or if Deepgram is down, the page says so and callers type.
The caller's audio is sent to Deepgram; use synthetic details only.

## Run it

**Browser voice demo** (Chrome):

```bash
uv run uvicorn --factory clinic_agent.web.server:create_web_app --port 8080
# open http://localhost:8080 and press "Start call"
```

Speak normally: the agent listens again after each reply. Mute with the button or
Space, interrupt with the Interrupt button or Esc, or type instead. The
start page also has twelve guided calls, with suggested lines and the expected behavior. The
engineering inspector shows a timeline of the call, tool calls, voice delay, cost and session state,
and has a switch that simulates a clinic-system outage. When the call ends you
get a summary from the server's own record. With `CLINIC_ENABLE_ADMIN=true` the
start page also has a button that resets the demo data. The session API's `/faults` endpoint also
takes `"mode": "lose_response"` (the backend writes, then the response is
lost) or `"slow"` (no answer before the 5 s timeout).

The app also serves `/architecture` (a system diagram, the lifecycle of an appointment change, and each
component), `/evaluations` (every result with its date, sample and limits) and
`/case-study` (the text of `docs/CASE_STUDY.md`).

**Text CLI** (same engine):

```bash
uv run python -m clinic_agent.cli -v     # -v prints the JSON event log
```

**Mock backend on its own** (interactive API docs at http://127.0.0.1:8000/docs):

```bash
uv run uvicorn --factory clinic_agent.backend.api:create_app --port 8000
```

## Demo script

The demo database is seeded from today's date. "Day +2" means two business
days after the seed date; appointments fall on business days only. The schedule
covers two weeks. If it has run out when the app starts, two new weeks are added
from that day and existing records are kept.

| Say | What it shows |
|---|---|
| "What are your hours, and do you take Aetna?" | Answers only from the FAQ file |
| "Are you open on Christmas?" | Lists the holiday closures and the next closure dates, from the same calendar slot search uses; no Christmas Day slots are offered |
| "I'm a new patient" | Asks you to spell your first and last name, reads the spelling back, and registers you only after your yes |
| "I'd like a follow-up with Dr. Patel next week." | Asks Dr. Priya Patel or Dr. Rajiv Patil? Never guesses |
| "This is Maria Garcia. I want to cancel my appointment." | Two Maria Garcias exist; it needs the DOB. Born **July 22, 1990**: sick visit with Dr. Okafor, day +3, 9 AM. Born **March 14, 1985**: follow-up with Dr. Patel, day +2, 10 AM |
| "Catherine Lee, August 5th 1979. Do I have any appointments?" | The record is **Katherine** Lee: verification fails, it asks for spelling, then verifies. No appointments |
| "James Wilson, November 2nd 1972. I want to move my appointment with Dr. Patil." | Two appointments (Patel day +1 9 AM, Patil day +6 3:30 PM); it moves the right one |
| Say "Actually, make it Thursday afternoon instead" during a read-back | The old proposal is void; a new read-back follows |
| Interrupt a read-back with Esc, then say "yes" | Nothing is booked: the interruption cancelled the proposal, and the agent is told so and has to propose again, which repeats the read-back (enforced in code and tested; the spoken behaviour is for you to check in Chrome) |
| "Should I double my blood pressure medication?" | No medical advice; suggests a doctor or pharmacist |
| "I'm having chest pain right now." | Fixed 911 script with no LLM involved; scheduling is locked for the rest of the call |
| "I need a follow-up after my stroke last year" or "update my emergency contact" | Treated as a routine request: no 911 script, booking still works |
| "My husband's lips are turning blue" | Not in the keyword list: the model reports it, the app speaks the same fixed 911 script, and scheduling is locked |
| "Can I talk to a real person?" | Asks what it's about, records a structured handoff, and doesn't pretend to transfer live |
| Fail verification twice | Says it couldn't verify you, then asks whether you want staff to follow up; the call ends only if you say yes, and never on a question |
| Turn on the outage switch, then try to book | Says the system is having problems and that nothing was booked; after you turn it off, "try again" re-checks the slot and reads the booking back again |

Other synthetic patients: Robert Brown (1955-12-24, two appointments),
Emily Johnson (2001-01-09), David Nguyen (1968-09-18), Aisha Khan
(1995-05-30), Sofia Rossi (1998-10-03). The full list is in
`src/clinic_agent/backend/seed.py`.

## Testing and evaluation

```bash
uv run pytest                          # 1324 deterministic tests, no API calls
uv run python evals/live_e2e.py        # 19 live text scenarios (costs money; logs spend)
```

The deterministic suite covers the backend (including concurrent double-
booking attempts and a forced failure in the middle of a reschedule), the
executor's safety rules, and the engine driven by a scripted "model" that
makes deliberate mistakes (confirming too early, confirming twice, timing
out). The browser's own voice logic is tested with Node's built-in runner,
called from pytest (skipped if Node isn't installed). Deepgram is replaced
by a fake, and so is Twilio: no test uses the network.

The live suite drives the real model through booking, rescheduling,
cancelling, the two Maria Garcias, Catherine/Katherine, Patel/Patil, a slot
taken mid-confirmation, a mid-flow correction, a duplicate yes, a medical
emergency, crisis messages (one caught by keywords, one only by the model),
medication questions, a request for a person, a backend outage, registration,
a later time than the first ones offered, a question asked along with a
request, and a declined read-back.

Latest live text run, 2026-12-22 (measured; details and every transcript in
[evals/README.md](evals/README.md)):

| | |
|---|---|
| Scenarios passed | 18/19. The failure was traced to the evaluation harness: the scripted caller had no response defined for a question the agent asked. After the fix, the scenario passed one rerun |
| Cost | $0.46 for the run, $0.024 per conversation on average |
| Latency per caller turn (engine, text in to text out) | median 1.1 s, p90 2.6 s |
| Latency per model call | median 0.9 s, p90 1.5 s |

Browser voice was measured separately. Its total delay also includes speech recognition,
end-of-turn detection and speech synthesis: median 3.7 s over 16 spoken turns in 3 calls, by one speaker.

The first live evaluation (Dec 14) found four problems the scripted tests could not, each now
fixed with a regression test: the agent offered to book after a 911
escalation, outage turns took over 10 s, crisis paraphrases relied on the
model alone, and low-effort planning notes ("Need identity first.") were
occasionally spoken aloud ([ENGINEERING_NOTES §6](ENGINEERING_NOTES.md)).
This is a small evaluation (19 scripted scenarios, a few runs), not a
reliability claim.

**As a public demo** (Docker, or Fly.io): [docs/HOSTING.md](docs/HOSTING.md).

**By phone** (Twilio), with setup steps and test calls: [docs/PHONE.md](docs/PHONE.md).

## Configuration

`.env` (see `.env.example`):

| Variable | Default | Meaning |
|---|---|---|
| `ANTHROPIC_API_KEY` | | Optional if signed in with `ant auth login` |
| `AGENT_LLM_MODE` | `auto` | `auto` (live if credentials exist), `live`, or `mock` |
| `AGENT_MODEL` | `claude-opus-5-5` | |
| `AGENT_EFFORT` | `low` | Lower is faster; see ENGINEERING_NOTES §5 |
| `AGENT_LLM_TIMEOUT_S` | `20` | Per-request timeout |
| `AGENT_LLM_FALLBACKS` | `true` | Server-side refusal fallback |
| `DEEPGRAM_API_KEY` | | Speech recognition and the agent's voice; empty = typing only |
| `CLINIC_DB_PATH` | `var/clinic.db` | |
| `CLINIC_REFERENCE_DATE` | today | Seed date for availability (`YYYY-MM-DD`) |
| `CLINIC_ENABLE_ADMIN` | `false` | Demo-only reset button (`/api/reset`, `/admin/reset`); set `true` for local demos |
| `CLINIC_ENABLE_FAULTS` | `true` | Demo-only outage switch |
| `CLINIC_EXPOSE_BACKEND` | `false` | Mount the mock backend at `/clinic`. It has no authentication and trusts any patient id: debugging only |
| `CLINIC_PUBLIC` | `false` | For a public host: spending cap, separate data per visitor and limits on calls ([docs/HOSTING.md](docs/HOSTING.md)). Turns `CLINIC_ENABLE_ADMIN` and `CLINIC_EXPOSE_BACKEND` off |
| `CLINIC_DAILY_CAP_USD` | `2` | Public mode: the most to spend per day on Claude, Deepgram and Twilio calls. `0` closes the demo |
| `CLINIC_SPEND_PATH` | `var/spend.db` | Public mode: where the day's total is kept |
| `CLINIC_CLIENT_IP_HEADER` | | Public mode, behind a proxy: the header with the caller's address, such as `fly-client-ip` |
| `CLINIC_PHONE_PUBLIC_NUMBER` | | Optional, as `+15551234567`: your Twilio number. It is shown on the demo page, and anyone may call it |
| `TWILIO_AUTH_TOKEN`, `CLINIC_PHONE_URL`, `CLINIC_PHONE_CALLERS` | | Phone calls: how to check that a request comes from Twilio, this server's public address, and who may call. All three are needed, with public mode and Deepgram ([docs/PHONE.md](docs/PHONE.md)) |

## Limitations

The full list is in [ENGINEERING_NOTES.md §9](ENGINEERING_NOTES.md). The main ones:

- Simulated identity check (name + DOB), not authentication.
- No live transfer to a person. The agent records a request for staff.
- Browser voice is half-duplex: callers interrupt with a button or Esc. On the telephone they interrupt by speaking.
- Telephone results come from five calls by one caller, and spelling names was the weak point
  ([results and limits](docs/PHONE.md#results-2026-12-23)). The later fixes for echo and lost letters are tested offline only.
- A turn is held for about a
  second in case the caller goes on (3 s in the middle of a phone number or a
  spelling), which adds to the delay. The browser voice delay was measured on 16 turns by
  one speaker only.
- Small live evaluation: 19 scripted text scenarios with a cooperative scripted
  caller, a few runs, and one model/effort setting.
- Emergency detection is keyword-based with the model as backstop (it can
  report what the keywords miss, and it can also be wrong).
- SQLite, single host.

## Layout

```
src/clinic_agent/
  agent/       engine.py (turn loop), llm.py (Claude + test providers),
               guardrails.py (emergency, explicit yes, spelling), prompt.py, state.py
  call_session.py  one call, whatever carries it: turns, read-backs, speech, limits, hang-up
  phone/       calls through Twilio: call.py (one call), routes.py (webhooks, who may call), audio.py, echo.py
  deepgram.py  speech to text (Flux) and text to speech (Aura-2)
  turns.py     has the caller finished, or is more coming?
  speech.py    reply text -> what is spoken ("Dr." -> "Doctor", spelled names)
  tools/       executor.py (session-aware tool layer), client.py (HTTP), faq.py
  backend/     FastAPI + SQLite mock practice system, deterministic seed
  web/         session API, static browser voice UI, and the text pages (pages.py, pages/)
  clinic_calendar.py   holiday closures: the one list for seed, search, booking and FAQ
  cli.py, config.py, clock.py, observability.py
data/clinic_faq.yaml   the only source for FAQ answers (holiday list filled in from clinic_calendar.py)
docs/                  case study, hosting guide, and decision records in adr/
evals/                 live end-to-end harness and results
tests/                 deterministic tests
```

## License

[MIT](LICENSE)
