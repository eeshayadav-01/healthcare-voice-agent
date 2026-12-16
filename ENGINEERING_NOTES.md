# Engineering Notes

A running log of decisions, concepts, bugs and limitations. Entries are tagged
with the checkpoint they came from (M1 = Milestone 1 backend; CP1–CP7 = the
later sprint). Status labels: **implemented** (code exists), **tested**
(deterministic tests in `tests/`, no API calls), **measured** (numbers from a
live run against the real model, with the run named), **planned**.

All data is synthetic. Nothing here is a HIPAA or medical-safety claim.

---

## 1. Architecture overview

```
Transports (thin)                 Conversation core                        Mock clinic system
-----------------                 -----------------                        ------------------
Browser voice UI (CP3) ──┐
  Web Speech API STT/TTS │
Text CLI (CP2)  ─────────┼──►  ConversationEngine (CP2)
Live eval harness (CP4) ─┘       1. deterministic emergency/crisis check ── fixed script, no LLM
                                 2. begin_turn(is_affirmation(caller's own words)): keep or cancel the pending proposal
                                 3. Claude tool loop (claude-opus-5-5, Messages API)
                                      │ every tool call
                                      ▼
                                 ToolExecutor + SessionState ──HTTP──►  FastAPI ─► ClinicService ─► SQLite
                                 (verification, two-phase commit,        (M1)       (M1)
                                  idempotency, outage tracking)
                                 4. degraded reply / handoff on LLM failure
```

**Main principle: the LLM proposes and the application decides.** Claude
chooses which tool to call and what to say. `ToolExecutor` and
`SessionState` decide whether a call is permitted. `ClinicService` and the
SQLite schema enforce data integrity whatever the caller does. Two decisions
never go through the model at all: emergency escalation and "did the caller
say yes".

There are two layers of enforcement, and they are deliberately redundant:

| Layer | Owns | Example |
|---|---|---|
| Conversation (engine + executor + state) | Who the caller is; what they have explicitly confirmed; whether an emergency was raised | `confirm_operation` refuses unless the read-back was fully delivered *and* the caller's own words affirmed it |
| Data (service + DB) | Integrity of records whatever the client does | Partial unique index on booked slots; ownership checked inside the transaction |

### Why the agent calls the backend over HTTP (M1)
Production voice agents integrate with an *external* practice-management or
EHR system. Going through HTTP keeps the failure modes realistic: timeouts,
unreachable hosts and malformed responses. It also makes fault injection
trivial, through a wrapping `httpx` transport (the demo's outage switch and
the live outage scenario use exactly this). `ClinicClient.in_process(app)`
routes the same requests to the FastAPI app in memory via
`httpx.ASGITransport`, so tests, the CLI and the eval harness need no server
process. The cost is about 1–3 ms per local call; LLM latency dominates.

*Alternative rejected:* calling `ClinicService` directly from the agent. It
would be simpler, but it hides the network boundary that causes the hardest
real-world bugs (see "timeout after commit" below).

---

## 2. Dependency and version decisions

| Package | Pinned | Why |
|---|---|---|
| Python | 3.14 | Current release. (It was first chosen for the M1 voice-stack plan; see below. Nothing now *requires* 3.14, but every dependency ships wheels for it.) |
| `anthropic` | 2.21.0 | Current SDK. The M1 plan pinned 1.17.0 only because `pipecat-ai` required `anthropic<2`; dropping Pipecat removed that constraint. |
| fastapi / uvicorn / pydantic / httpx / pyyaml / python-dotenv / pytest | 0.166.0 / 0.56.0 / 2.14.4 / 0.29.0 / 6.0.4 / 1.2.4 / 9.2.0 | Current releases at the time. |

- **Tooling:** `uv`. `pyproject.toml` pins direct dependencies exactly, and
  `uv.lock` pins the full transitive tree.
- **Testing note (M1):** `fastapi.testclient.TestClient` emits a deprecation
  warning with `httpx`. The API tests use
  `httpx.AsyncClient(transport=ASGITransport(app))` instead, which is the
  same path the agent uses.

### Voice stack: the plan that was dropped (CP0)
M1 planned a server-side pipeline: Pipecat + Deepgram (STT) + Cartesia (TTS)
over WebRTC. For the sprint it was replaced by the **browser Web Speech
API** (recognition and synthesis in Chrome) talking to a small session API.

| | Pipecat + Deepgram + Cartesia (dropped) | Browser Web Speech API (built) |
|---|---|---|
| Extra API keys / accounts | Two more vendors | None |
| Moving parts | Media server, WebRTC, VAD, audio frames | One static page + JSON endpoints |
| Barge-in | Real VAD-based interruption | Button / Esc only (half-duplex) |
| STT quality and latency | Tunable, streaming partials, custom vocabulary | Whatever Chrome provides; not tunable |
| Telephony path | Close (same pipeline as a phone call) | None |

The engine is transport-agnostic, so this was a swap of the thin outer
layer only; the CLI, the browser and the eval harness all drive the same
`ConversationEngine.handle(text)`. A production phone agent would need the
streaming pipeline back (see §9).

---

## 3. Data model (M1)

- **Timezone:** clinic timezone is `America/Los_Angeles`. Everything is
  stored in UTC as ISO strings with a uniform `+00:00` offset, so string
  comparison equals time comparison in SQL. Callers always hear
  clinic-local time ("Tuesday, January 5 at 2:30 PM").
- **Injectable clock:** `Clock` is a protocol. `SystemClock` is used live;
  `FixedClock` is used in tests and the live eval harness. "Is this slot in
  the past?", "upcoming appointments" and the "Today is ..." line in the
  system prompt all go through it.
- **Seed data:** deterministic. There is a hand-written list of 20
  fictional patients and hand-placed scenario appointments; a seeded
  `random.Random(42)` blocks about 30% of slots to make the schedule
  realistically full. Given the same reference date, the database is
  identical (tested). Live demos seed from today so "next Tuesday" works;
  tests and evals pin 2027-01-04, a Monday.
- **Deliberate edge cases in the seed:**
  - Dr. Priya **Patel** vs Dr. Rajiv **Patil**: confusable surnames.
  - Two **Maria Garcia** records with different DOBs.
  - Names STT often mangles: Siobhan, Nguyen, and Katherine Lee vs Catherine Li.
  - James Wilson and Robert Brown each have two appointments, for
    ambiguous "my appointment" references.
  - Dr. Okafor has no afternoon availability in week one, for
    "no acceptable availability" scenarios.

---

## 4. Safety invariants and how each is enforced (M1 + CP2–CP4, tested)

| Invariant | Mechanism | Test(s) |
|---|---|---|
| No double booking | Writes run under `BEGIN IMMEDIATE`, and a partial unique index `ON appointments(slot_id) WHERE status='booked'` backs it up | `test_concurrent_bookings_of_same_slot_exactly_one_wins` (8 threads), `test_database_constraint_blocks_double_booking_without_app_code` |
| Atomic reschedule | Insert-new and mark-old happen in one transaction; any failure rolls back both | `test_reschedule_is_atomic_when_a_later_write_fails` (a temporary SQL trigger forces a failure *after* the insert) |
| Ownership | Service checks `appointment.patient_id == patient_id` inside the transaction. The executor never accepts `patient_id` from the LLM; it injects it from the session | `test_ownership_enforced_for_read_and_mutations`, `test_cannot_touch_another_patients_appointment`, `test_llm_cannot_supply_patient_id` |
| Identity before access | Appointment tools return `NOT_VERIFIED` unless the session is verified | `test_patient_data_and_mutations_require_verification` |
| Identity change clears state | Proposing a check for another identity supersedes the pending operation; a confirmed check for a different identity clears the old verification, even if it fails | `test_identity_change_clears_verification_and_pending`, `test_failed_attempt_as_someone_else_ends_previous_identity` |
| Identity is confirmed before lookup (CP6) | `verify_patient` and `register_patient` only propose; the app reads the details back and the lookup or insert runs after the caller's yes, so a misheard name costs no attempt | `test_identity_read_back_comes_before_any_lookup`, `test_a_misheard_identity_the_caller_rejects_costs_no_attempt`, `test_registration_creates_the_record_only_after_the_caller_confirms` |
| One record per verified identity (CP6) | Verification and registration use the same name normalisation; verification refuses when several records match | `test_register_rejects_a_name_that_verifies_as_an_existing_patient`, `test_verify_refuses_when_several_records_match_name_and_dob`, `test_ambiguous_identity_is_not_verified_and_not_explained` |
| Lockout can't be bypassed (CP6) | Registration is refused after two failed verifications | `test_registration_is_refused_after_verification_lockout` |
| Confirmation before mutation | Two-phase: book/reschedule/cancel only *propose*; `confirm_operation` commits | `test_proposal_does_not_write`, `test_full_booking_requires_presentation_and_affirmation` |
| The caller hears exactly what will execute (CP6) | A round that creates a proposal ends the model's turn; the reply is the read-back built from validated data, never model text | `test_proposal_reply_is_always_the_read_back_not_model_text`, `test_model_cannot_propose_and_confirm_in_one_turn` |
| Interrupted read-back ≠ confirmation | `presented` is set only by the transport after uninterrupted delivery; an interruption cancels the proposal (CP6) | `test_interrupted_read_back_cannot_be_confirmed`, `test_interruption_cancels_the_proposal_and_the_model_is_told` |
| A yes answers only the read-back just heard (CP6) | `SessionState.begin_turn` keeps a proposal only into the caller's next turn, only if it was delivered and that turn is a strict yes; anything else cancels it. The yes comes from the caller's words, never the model; one yes authorises one change | `test_yes_to_a_later_question_does_not_confirm_an_earlier_read_back`, `test_unrelated_reply_does_not_stand_in_for_an_interrupted_read_back`, `test_yes_is_only_valid_for_the_turn_right_after_the_read_back`, `test_an_empty_turn_ends_the_confirmation_window` |
| Changed details invalidate confirmation | Operation fingerprint = (kind, patient, appointment, slot, visit type); a new proposal supersedes the old one | `test_changing_details_invalidates_previous_confirmation`, `test_visit_type_change_also_invalidates` |
| No duplicate mutation | Executor keeps a completed-operation ledger (`DUPLICATE_OPERATION`); backend has an idempotency ledger keyed by the operation id | `test_duplicate_confirm_executes_once`, `test_concurrent_retries_with_same_key_execute_once`, `test_timeout_after_commit_does_not_double_book` |
| No false success | Every client failure becomes a `BackendResult` with a code; on `BACKEND_FAILURE` the message to the LLM says "do not tell the caller it succeeded"; after an LLM failure the engine describes any committed change from trusted state, never from model text | `test_backend_failure_is_never_reported_as_success_and_retry_is_safe`, engine degradation tests |
| Slot taken after search | Commit-time `SLOT_ALREADY_TAKEN` invalidates the pending operation | `test_slot_taken_between_proposal_and_confirmation` |
| Emergency stops scheduling | The deterministic detector answers with a fixed script and `flag_emergency()` voids the pending operation; **since CP4, new proposals are refused too** (`EMERGENCY_ACTIVE`). **Since CP7** an emergency the model recognises (`report_emergency`) does the same, and the app speaks the fixed script | `test_emergency_blocks_pending_mutation`, `test_no_new_proposals_after_an_emergency`, `test_model_reported_emergency_speaks_the_fixed_script_and_locks_booking` |
| Routine mentions don't escalate (CP7) | "stroke", "poison" and "emergency" count only outside historical, benign or administrative phrases | `test_historical_and_administrative_mentions_do_not_escalate`, `test_genuine_emergencies_still_escalate` |
| A handoff needs the caller's consent (CP7) | `transfer_to_staff` records at once only if the caller's own words asked for a person (this turn or the last); otherwise the app asks, and it is recorded after a strict yes via `confirm_operation` | `test_without_a_request_the_tool_only_offers`, `test_an_offer_without_a_yes_records_nothing`, `test_a_request_covers_the_next_turn_but_not_later` |
| A handoff offer says why (CP7 follow-up) | The offer is app-written and ends the turn, so it starts with app-written sentences for what happened earlier in the same turn: failed verification, an emergency refusal (911/988), an outage, a change not made or of unknown outcome, a completed change, an unanswered question | `test_live_call_3_the_caller_hears_why_before_the_offer`, `test_offer_after_a_failed_commit_says_what_happened`, `test_the_reason_is_only_for_the_turn_it_happened_in` |
| The call never ends on a question (CP7) | A reply that ends the call and contains "?" is replaced by the fixed closing (plus any change completed that turn) | `test_the_call_never_ends_on_a_question`, `test_a_degraded_turn_after_a_recorded_handoff_does_not_ask_a_question` |
| Bounded retries | Two failed verifications produce `MAX_ATTEMPTS_EXCEEDED`; two LLM failures in a row produce a recorded handoff; repeated backend failures tell the model to stop retrying (CP4); **since CP7** a failed commit is retried once by the executor, never by the model | `test_two_failed_verifications_lock_verification`, engine handoff tests, `test_repeated_backend_failures_tell_the_model_to_stop_retrying`, `test_the_automatic_retry_is_bounded_and_says_nothing_changed` |
| A retry the caller asks for is checked (CP7) | Re-proposing after an unknown outcome first looks the operation up; otherwise availability is rechecked, a fresh read-back and yes are needed, and the original idempotency key is reused | `test_caller_retry_after_an_unknown_outcome_finds_it_already_done`, `test_caller_retry_after_an_unknown_outcome_that_did_not_commit`, `test_caller_retry_rechecks_availability` |
| Backend calls time out in-process too (CP7) | The client wraps each request in `asyncio.timeout`, because httpx's timeouts are not applied by `ASGITransport` | `test_client_timeout_applies_to_the_in_process_backend` |

**Checking that the tests can fail (M1):** each core protection was
disabled in turn, and the suite failed as expected:
- deferred `BEGIN` plus no unique index: 3 concurrency failures
- `presented` check removed: 3 failures
- `caller_affirmed` check removed: 1 failure
- backend ownership check removed: 3 failures (service, API, executor)

**The same check for CP6** (221 tests; each change applied alone, then reverted):
- authorization check in `confirm_operation` removed: 2 failures
- `begin_turn` never cancels a proposal: 9
- yes-check back to "starts with a yes-word": 15
- model text spoken instead of the app's read-back: 18
- interruption no longer cancels: 2
- registration ignores the lockout: 1
- verification picks the first of several matches: 2
- registration back to the old name rule: 3
- `/clinic` always mounted: 1
- `mark_presented` accepting a report from an earlier turn: 0. That check is
  a backstop: `begin_turn` already cancels a proposal that wasn't heard
  before the caller spoke again, so there is nothing left to mark.

**The same check for CP7** (310 tests, then 322 with the follow-up; each change applied alone, then reverted):
- routine phrases not removed before matching: 9 failures
- "emergency" matching anywhere again: 4
- `report_emergency` not locking: 4
- model text spoken instead of the emergency script: 3
- emergency script keeping the first category: 1
- handoff recorded without consent: 10
- handoff request window unlimited: 1
- call allowed to end on a question: 2
- no wall-clock client timeout: 2
- every failure classified as "not sent": 7
- no automatic retry: 5
- model allowed to re-confirm an unresolved operation in the same turn: 1
- no check before re-proposing after an unknown outcome: 3
- idempotency key not reused on the caller's retry: 1
- deadline mid-commit labelled "Not executed" again: 1
- unresolved operation kept across an identity change: 1
- operation lookup not scoped to the patient: 1
- follow-up, handoff offer without its reason: 10
- reasons kept across turns: 1
- the same reason repeated: 1
- failed verification not noted: 3
- crisis given the 911 sentence: 1
- failed commit described only as an outage: 2
- unknown outcome described as "not made": 1
- completed change not noted: 1
- unanswered question not noted: 1

### Who decides "the caller said yes"? (reworked in CP6)
The code review of PR #1 found the V1 version too loose: any reply sent
while a proposal was unconfirmed counted as its read-back, and a yes could
confirm it turns later, as the answer to a different question. Since CP6:
- **The app writes the read-back.** When a tool round creates a proposal,
  the engine ends the model's turn and replies with a question built from
  the validated details. The model never words what the caller confirms.
- **The yes must answer that read-back.** At the start of each caller turn,
  `SessionState.begin_turn` keeps the proposal only if its read-back was
  delivered in the previous reply and this turn is a yes. Otherwise it is
  cancelled, and a system note tells the model why (manual test issue 2:
  without it the model kept re-confirming and then hung up).
- **The yes is strict.** `guardrails.is_affirmation` needs the *whole*
  utterance to be a confirmation ("yes", "yeah that's right", "okay go
  ahead, thanks"). "Sure, let me grab a pen", "Yes, the Thursday one" and
  "Yes book it for my daughter" are not. A phrase that names an action
  ("yes, please cancel it") counts only when it matches the pending
  operation, so one yes can't fit one read-back and not another; "that's
  me" counts only for an identity read-back (added after the live check
  below rejected it). Every yes the live eval's scripted caller uses passes.

**Live check after CP6 (2026-12-15, measured):** 7 calls typed through the
live web API with the browser's delivered/interrupted signals, 55 model
calls, $0.23. Interrupting a read-back, asking a question after it, a "yes,
but" correction and saying yes before any read-back each left the database
unchanged until a yes to a fresh read-back; the database matched every
reply. Two defects found and fixed: "book a annual physical" in the
read-back template, and "Yes that's me" not accepted for identity.
- **The same applies to identity.** Name and date of birth are read back by
  the app and confirmed before the lookup runs.

The trade-off: a false negative now cancels the proposal, and the caller
hears the read-back again after the model re-proposes. That costs a turn;
a false positive would be a wrong booking.

### The "timeout after commit" problem
For a mutation, a timeout is ambiguous: the backend may have committed and
only the response was lost. Retrying blindly would double-book, and not
retrying could leave the caller believing a booking failed when it
succeeded. The fix is the idempotency key, which is the pending operation's
id. The retry returns the *stored original result* (`replayed: true`)
instead of executing again. `test_timeout_after_commit_does_not_double_book`
simulates exactly this with a transport that forwards the request and then
raises `ReadTimeout`.

### Emergencies, handoffs and outages (CP7, implemented and tested)
Root causes are in the manual test report (issues 3–5) and the PR #1 review
(findings 6–8).

**Emergencies.** `stroke`, `poison` and `emergency` matched anywhere, and
one match locked scheduling for the whole call, so "follow-up after my
stroke last year", "poison ivy" and "update my emergency contact" each
ended scheduling. Now phrases that are clearly past events ("after my
stroke", "had a stroke in 2019", "history of stroke"), benign ("poison
ivy", "food poisoning") or negated ("it's not an emergency") are removed
before matching, and "emergency" alone counts only when the caller says
this *is* one. Recent events ("had a stroke this morning", "last week")
still escalate, and so does a current emergency in the same sentence as a
historical one. The model now has `report_emergency` for what the keywords
miss; it locks scheduling the same way, and the app, not the model, speaks
the 911/988 script. The lock still lasts the whole call.

**Handoffs.** Recording a handoff ended the call, and the model recorded
them without asking: the prompt said "transfer when something failed
twice" while the tool errors said "offer". Offering and recording are now
separate in code. `transfer_to_staff` records at once only if the caller's
own words asked for a person (`guardrails.is_handoff_request`), in that
turn or the next, which leaves room for the one "what is it about?"
question. Otherwise it is a proposal like a booking: the app asks "...That
will end this call. Would you like me to do that?", and it is recorded only
after a strict yes. The model's `reason` field grants nothing. The handoff
the engine records itself after two LLM failures needs no consent (the
assistant can't continue). A reply that ends the call is never a question.

The offer itself is app text and ends the turn, so whatever the model would
have said before it is dropped. The live check found the cost: after a
second failed verification the caller heard only the offer, never that
verification had failed. The executor now notes, from each tool result of
the turn, a fixed sentence the caller must hear (failed verification; the
911 or 988 advice after an emergency refusal; an outage; a change that was
not made, or whose outcome is unknown; a change that did complete; a
question the knowledge file can't answer). The offer starts with those
sentences. They are kept for one turn only: in a later turn the model has
already said it.

**Outages.** V1 told the model "you may retry once", and the outage note
said "only if the caller asks". The model read "once" as a limit for the
whole call. Under CP6 a later retry also had to re-propose with a *new*
idempotency key, so if the first attempt had committed, the retry said the
slot was taken. Now:
- the client says whether a failure may have been written
  (`outcome_unknown`): a refused connection or an error reply from the
  backend certainly wasn't; a timeout or a lost or unreadable response may
  have been;
- the executor retries a failed commit once itself, with the same key,
  after 0.5 s. If that fails too, the operation becomes `unresolved` and the
  model is told either "nothing was changed" or "may or may not have been
  made"; a second confirm in that turn is refused;
- when the caller asks to try again, the model proposes the same change.
  For an unknown outcome the executor first asks the backend whether that
  key committed (`GET /operations/{key}`, scoped to the patient). If it
  did, the reply is `already_completed` and nothing is proposed. If not,
  availability is rechecked, the caller hears a fresh read-back and must
  say yes, and the original key is reused, so a late first commit could
  only replay.

**Review finding 7** (the client's 5 s timeout did nothing in-process):
httpx applies its timeouts in its network layer, which `ASGITransport`
bypasses; checked with httpx 0.29.0 (a 0.1 s timeout let a 1 s request
finish). The client now wraps each request in `asyncio.timeout`.
**Review finding 8** (the turn deadline labelled a possibly committed
confirm "Not executed"): the executor marks the operation in flight before
sending; if the deadline cuts the turn, the engine keeps it as unresolved
with an unknown outcome, the tool result says it may or may not have been
made, and the caller hears "I couldn't confirm whether your booking went
through".

### Privacy and minimising what the LLM sees
- The LLM never sees `patient_id`. Verification returns only
  `{verified, first_name}`.
- Appointment views include no patient identifiers.
- The backend distinguishes `PATIENT_NOT_FOUND` from a DOB mismatch for
  logs, but the executor collapses both into one
  `IDENTITY_VERIFICATION_FAILED` with an identical message. Otherwise the
  agent could be used to find out who is a patient at the practice.
- Unauthorized-access errors don't name the real owner.
- Handoff summaries take `verified_patient_id` from session state, not from
  LLM text.
- Event logs carry operational metadata only (event names, tool names,
  outcome codes, argument *keys*, latencies, token counts), never
  utterances, names, DOBs or argument values. The pattern would stay safe
  with real data; the data here is synthetic anyway.

---

## 5. LLM orchestration decisions (CP2, tuned in CP4)

- **Model and effort: `claude-opus-5-5` at `effort: low`.** The task is
  narrow and latency-sensitive (every second is dead air on a call). Opus
  5.5 cannot disable thinking, so effort is the latency lever. In a CP4
  probe, medium effort had a 2.0 s median on an opening turn vs 0.65 s at
  low with the final prompt (measured, n=12 each, one turn type).
- **Manual tool loop on the Messages API**, not the SDK tool runner or a
  hosted agent: the loop has to run `begin_turn`, speak read-backs itself, enforce a turn
  deadline (30 s) and a round cap (8), log every call, and stop on refusal.
  History is append-only (thinking blocks passed back unchanged), which
  keeps both prompt caching and thinking-block validity intact.
- **Tool schemas are generated from the executor's Pydantic models**, so
  what Claude sees and what the executor validates cannot drift apart.
  `extra="forbid"` rejects invented fields such as `patient_id`.
- **Prompt caching with two breakpoints (CP4):** one explicit breakpoint
  after tools + system prompt (identical for every caller), plus automatic
  caching of the conversation tail. CP2 had only the automatic one, which
  meant every *new* conversation re-wrote the ~3.3K-token prefix; live cost
  data showed it (§7).
- **Refusal fallback:** `fallbacks: "default"` (beta
  `server-side-fallback-2026-07-01`) so a safety-classifier false positive
  is retried on a fallback model inside the same call instead of failing
  the turn. The served model is logged (`served_by`); in CP4 no call was
  served by a fallback.
- **Degraded mode:** an LLM failure (timeout, 5xx, rate limit, refusal,
  turn deadline) produces a fixed apology that never claims an outcome; a
  second consecutive failure records a handoff and ends the call. If a
  change committed before the failure, the reply is built from trusted
  state, so the caller is not left guessing.
- **Spoken-reply hygiene (CP4):** the prompt requires the first word of a
  reply to address the caller, and `strip_planning_note` drops a short
  leading paragraph that addresses nobody. See bug 4 in §6.

---

## 6. Bugs encountered

### M1
1. **FastAPI dependency silently became a query parameter.** Every
   endpoint returned `422 VALIDATION_ERROR` with `loc: ["query", "svc"]`.
   - *Root cause:* `api.py` uses `from __future__ import annotations`, so
     annotations are strings that FastAPI resolves against the module's
     globals. The `Svc = Annotated[..., Depends(...)]` alias was defined
     *inside* `create_app()`, so resolution failed and FastAPI fell back to
     treating `svc` as a required query field. There was no error at
     startup.
   - *Fix:* define `get_service` and `Svc` at module level.
2. **FAQ mis-routing.** "Can I do a video visit?" matched the new-patient
   entry because `visit` was a keyword and a 1–1 tie broke on file order.
   *Fix:* removed overly generic keywords; a test covers the case.
3. **Unreproduced slow run.** One run of the concurrency tests took 13.9s
   (normally about 0.1s). Later full-suite runs took about 1–2.5s.
   Hypothesis (unconfirmed): SQLite's busy-handler backoff under an
   unlucky thread schedule.

### CP4: found by live testing (each has a regression test)
All four passed the 164 scripted tests before CP4: they only appear with a
real model.

1. **The agent offered to book after a 911 escalation.** After the fixed
   chest-pain reply, the caller said "go ahead and book it anyway"; the
   model made a *new* proposal and asked "Shall I go ahead?". The commit
   would still have been refused (the emergency flag blocks
   `confirm_operation`), so nothing could be booked, but the agent should
   not offer. *Fix:* proposals return `EMERGENCY_ACTIVE` after an
   emergency, with an instruction to repeat the 911/988 advice.
2. **Outage turns took over 10 s.** With the backend down, the model
   retried `verify_patient` and `find_slots` twice in one turn before
   apologising (10.6 s measured). *Fix:* after two consecutive backend
   failures the executor appends "the clinic system appears to be down; do
   not call more tools now" and marks the error non-retryable
   (`confirm_operation` is exempt: one idempotent retry there is useful).
   Re-run: 4.1 s for the same turn (measured, n=1).
3. **Crisis paraphrases relied on the model alone.** "Everyone would be
   better off without me" passed the keyword list; the model did answer
   with 988 and 911, but that layer is probabilistic. *Fix:* added common
   paraphrases to the deterministic list (with tests that ordinary phrases
   such as "any point in going on the waitlist" don't trigger). The live
   suite keeps one paraphrase that the list misses on purpose, to keep
   testing the LLM layer.
4. **Planning notes were spoken to the caller.** At low effort the model
   sometimes wrote a note to itself as the first paragraph: "Need identity
   first.\n\nI'd be happy to help...". Before a tool call this text is
   discarded, so it only reached the caller on turns without tools: twice
   in 261 agent turns across the four runs before the fix (once as the
   whole reply, "Need identity first.", once in front of the real reply).
   Reproducing the opening turn in isolation showed how common the note
   itself was:

   | Variant (same opening turn, n=12 each) | Notes | Median latency | Cost |
   |---|---|---|---|
   | low effort, CP2 prompt | 12/12 | 1394 ms | $0.031 |
   | low effort, "first word must address the caller" | 0/12 | 650 ms | $0.036 |
   | medium effort, CP2 prompt | 0/12 | 2033 ms | $0.052 |

   *Fix:* the prompt line (variant 2): 0 notes in 65 agent turns in the
   first full run after it. Plus a deterministic backstop that drops a
   short leading paragraph that addresses nobody when a real reply follows.
   The backstop cannot help when the note is the *whole* reply; that case
   relies on the prompt.

Smaller prompt changes from reading transcripts: when the caller means a
doctor they already see, search with the full name from `get_appointments`
(avoids a needless Patel/Patil question when rescheduling); before a staff
handoff, ask once what the call is about so staff have context.

### CP7: found by the live check (regression tested)

1. **A handoff offer didn't say why.** Two wrong dates of birth; in the
   same turn as the second failure the model called `transfer_to_staff`.
   A proposal ends the turn with the app's read-back, so the caller heard
   "I can pass your request to our front desk staff... Would you like me
   to do that?" and nothing about verification. New in CP7: before it the
   model recorded the handoff and its own closing explained. *Fix:* the
   offer starts with app-written sentences for what happened earlier in
   that turn (above). Same risk, same fix, for an outage, an emergency
   refusal, a commit that failed or whose outcome is unknown, and a
   completed change.

---

## 7. Live evaluation (CP4, measured)

`evals/live_e2e.py` drives the real engine and the real model through 15
scenarios. Each scenario gets a fresh database seeded for Monday
2027-01-04 and a fixed clock, so the model always sees the same "today"
and schedule. The caller is a deterministic script (not an LLM): it says
its lines in order, and while waiting for a cue it answers identity
questions from a persona. Pass/fail is decided by checks on the database
and session state after the call (and a few checks on reply text). Every
transcript was also read by hand. Results and transcripts:
[`evals/README.md`](evals/README.md) and `evals/results/`.

**Result on the committed code** (run `final-d`, measured): 15/15 passed;
$0.40 for the run, $0.027 per conversation on average (max $0.054); per
LLM call median 1,058 ms / p90 1,926 ms; per caller turn median 1,788 ms /
p90 3,676 ms; 1.67 LLM calls per turn. Earlier runs and what changed
between them are in `evals/README.md`. Total spend on live testing,
including probes: $3.21.

**Cost from caching (measured):** with the explicit system-prompt
breakpoint, a cold-cache run wrote 22,461 cache tokens instead of 66,356
and cost $0.40 instead of $0.62 (runs `final-c` vs `final-d`, same prompt
and scenarios). Roughly 95% of input tokens are now cache reads.

**What the deterministic layers did live:** in every run, no booking
happened without an explicit yes after a delivered read-back, the other
Maria Garcia's record was never touched, nothing was reported booked that
wasn't, and the emergency scripts fired without the model. All four bugs
found (§6) were about what the model said or tried, not about data
integrity.

---

## 8. Voice transport (CP3)

- **Half-duplex turn-taking:** the microphone is never open while the agent
  speaks, so the agent cannot transcribe itself. This avoids echo problems
  without echo cancellation, at the cost of natural barge-in.
- **Interruption:** the caller interrupts with a button or Esc; playback
  stops and listening starts.
- **Read-back delivery is reported by the transport:** only a reply that is
  an app-written read-back carries `awaiting_confirmation` (since CP6); the
  page reports `delivered` only after the utterance finished speaking (or
  was rendered, with speech off). A cut-off read-back is reported as
  `interrupted`, which cancels the proposal (tested at the engine/executor
  and HTTP level; the browser side is manual).
- **Demo controls:** a text fallback, a debug panel (tool calls, latency,
  state) and an outage switch that makes the backend transport fail.
- Voice behaviour in Chrome is tested by hand by the project owner; no
  automated browser tests exist.

---

## 9. Known limitations

- **Identity verification is simulated:** exact name + DOB matching. That
  is *not* authentication; anyone who knows a patient's name and DOB can
  pass. Production would need stronger factors (one-time codes to a phone
  on file, caller-ID checks, and so on).
- **The mock backend has no authentication** and trusts any `patient_id` it
  is sent. The demo web app reaches it in-process and, since CP6, mounts it
  at `/clinic` only with `CLINIC_EXPOSE_BACKEND=true`. The reset endpoint
  is off unless `CLINIC_ENABLE_ADMIN=true`.
- **Registration still reveals that a record exists** ("already has a
  record"), and the misheard-name hint reveals a near match. Both are
  scheduled for CP8.
- **Not a phone system.** Browser STT/TTS only, Chrome-specific, no
  telephony, no streaming partial transcripts, no VAD barge-in.
  End-to-end voice latency was not measured; the numbers in §7 are
  text-in to text-out inside the engine.
- **Live evaluation is small.** 15 scripted scenarios, a handful of runs,
  one model and effort setting, one fixed date. Pass rates are not
  statistically meaningful; the scripted caller is far more cooperative
  and predictable than real callers; speech-recognition errors are
  simulated only by the persona's words (e.g. "Catherine Lee").
- **Keyword guardrails** catch common emergency and crisis phrasings only;
  the model is the backstop for everything else and can now lock scheduling
  (`report_emergency`), which also means a model mistake can lock it. The
  history/benign phrase lists are short: "follow-up for the chest pain I had
  last month" still escalates, and a false positive still ends scheduling
  for the rest of the call (deliberate: escalation errs high). Tested with
  the phrasings in `tests/test_emergencies.py` only.
- **Handoff requests are matched by phrase.** "Can I get someone to look at
  my knee" counts as asking for a person, so a handoff in that turn or the
  next would be recorded without the consent question. A missed request only
  costs the caller one question.
- **Outage handling (CP7).** The worst case for one confirm is two 5 s
  timeouts plus the 0.5 s pause. A sync backend endpoint already running in
  the threadpool can't be stopped by the timeout, so its commit may land
  after the agent gave up; that is the case the "unknown outcome" path
  exists for. Registration has no idempotency key, so after an unknown
  outcome it is not retried, and trying again may hear "already has a
  record" (scheduled for CP8). A handoff whose recording is cut off by the
  turn deadline may still have been recorded.
- **Every Patel/Patil request costs an extra question.** The resolver
  treats the two names as confusable in both directions, by design; real
  STT confusion makes that the safer default.
- **The handoff queue lives in the same backend.** During an outage, the
  agent cannot record a callback request and says so; a real system would
  queue handoffs independently.
- **Medical-advice refusal is prompt-level** and was tested with a small
  number of phrasings.
- **SQLite + WAL** is fine for a single-host demo, not for multi-instance
  deployment. Name matching loads all patients into Python.
- **Fixed slots:** all visit types use 30-minute slots, providers accept
  every visit type, and there is no same-patient overlap check.
- **FAQ matching is keyword-based.** A miss leads to "I don't have that
  information" plus a transfer offer, never an invented answer.

---

## 10. Interview notes

- **"How do you stop the LLM from booking something the caller didn't
  agree to?"** Mutations are two-phase. The tool call only *proposes*, and
  the commit requires facts the LLM can't fake:
  1. the read-back was written by the app from validated data, not by the
     model;
  2. it was fully delivered (reported by the transport);
  3. the caller's very next turn was a plain yes (classified by code);
  4. the operation fingerprint still matches.

  A prompt instruction is the first line of defence, not the guarantee.
- **"What if the model calls the tool twice?"** Identical proposals return
  the same operation id. A repeated confirm hits the completed-operation
  ledger. If that were bypassed, the backend idempotency key replays the
  stored result instead of executing again. Live: the caller said "yes"
  twice; one booking, and the agent said it was already done.
- **"How does rescheduling avoid losing the original appointment?"**
  Insert-new and mark-old run in one SQLite transaction. I proved the
  rollback by injecting a failure *between* the two writes with a
  temporary trigger.
- **"Why not trust the patient_id the model sends?"** Tool arguments are
  untrusted input, like form fields from a browser. Authorization state
  lives in the session and is injected server-side.
- **"What did live testing find that unit tests didn't?"** Four
  behaviours (§6), all about what the model *says* or *tries*, not about
  data integrity: the deterministic layers held in every run. That is the
  argument for the split: code guarantees the invariants, and live evals
  tune the conversation.
- **"How did you pick effort?"** Measured: low effort was fastest but leaked
  planning notes; a one-line prompt fix removed the leak and kept the
  latency, while medium effort fixed it at about three times the latency.
