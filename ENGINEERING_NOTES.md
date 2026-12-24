# Engineering Notes

A running log of decisions, concepts, bugs and limitations. Entries are tagged
with the checkpoint they came from (M1 = Milestone 1 backend; CP1–CP9 = the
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
  via CallSession (T1),  │
  speech by Deepgram     │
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
| `websockets` | 17.4 | The connection to Deepgram Flux, and uvicorn's WebSocket support (added with the Deepgram switch). The Deepgram SDK isn't used: two calls don't need it. |
| `jinja2`, `markdown-it-py` | 3.1.6, 4.4.0 | The text pages: templates that escape by default, and the case study's Markdown (portfolio checkpoints 5 and 7). |
| fastapi / uvicorn / pydantic / httpx / pyyaml / python-dotenv / pytest | 0.166.0 / 0.56.0 / 2.14.4 / 0.29.0 / 6.0.4 / 1.2.4 / 9.2.0 | Current releases at the time. |

- **Tooling:** `uv`. `pyproject.toml` pins direct dependencies exactly, and
  `uv.lock` pins the full transitive tree.
- **Testing note (M1):** `fastapi.testclient.TestClient` emits a deprecation
  warning with `httpx`. The API tests use
  `httpx.AsyncClient(transport=ASGITransport(app))` instead, which is the
  same path the agent uses.

### Voice stack: the plan that was dropped (CP0)
*Superseded in part on 2026-12-22: the browser still captures and plays audio,
but recognition and synthesis are now Deepgram's (see "Deepgram speech" in §4).*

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
- **Holiday closures (CP8):** `clinic_calendar.py` is the only list (New
  Year's Day, Memorial Day, Independence Day, Labor Day, Thanksgiving Day,
  Christmas Day; a Saturday holiday is observed the Friday before, a Sunday
  one the Monday after). The seed skips those days, slot search and booking
  check them whatever the slot table holds, and the FAQ's holiday list is
  filled in from the same module.
- **Duplicate reviews (CP8):** `duplicate_reviews` holds likely duplicate
  records for staff. Nothing reads it in the demo; it is the hand-off point
  to a real practice's duplicate-merge queue.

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
| One record per verified identity (CP6) | Verification and registration use the same name normalisation; verification refuses when several records match | `test_an_exact_match_uses_the_same_name_rule_as_verification`, `test_verify_refuses_when_several_records_match_name_and_dob`, `test_ambiguous_identity_is_not_verified_and_not_explained` |
| The caller spells a new patient's names (CP8) | `register_patient` is refused (`SPELLING_REQUIRED`) unless the caller's own words, read by the engine, spelled both names letter by letter as whole words, or (CP9) were a plain yes to a spelling the agent had just read out; the read-back spells them again | `test_registration_requires_the_caller_to_spell_both_names`, `test_a_spelling_counts_only_when_it_matches_whole_words`, `test_the_engine_takes_the_spelling_from_the_callers_turns`, `test_the_read_back_spells_both_names` |
| Likely duplicates are flagged, never merged (CP8) | A similar name plus the same or a near DOB or the same phone creates the record and a `duplicate_reviews` row; an exact match is the existing record | `test_a_spelling_variant_with_the_same_dob_is_created_and_flagged`, `test_likely_duplicates_are_flagged_for_staff`, `test_an_exact_match_is_the_existing_record_not_a_new_one` |
| Registration doesn't reveal who is a patient (CP8) | The result is identical for a new, a flagged and an existing record; the verification spelling hint follows every first failure, and the backend reports no near match | `test_new_flagged_and_existing_registrations_look_the_same`, `test_the_verification_hint_does_not_depend_on_who_is_a_patient`, `test_the_backend_no_longer_reports_near_matches` |
| One registration per call (CP8) | A second registration is refused (`REGISTRATION_LIMIT`); one the caller rejected doesn't count | `test_only_one_registration_per_call`, `test_a_registration_the_caller_rejects_does_not_use_up_the_limit` |
| A registration's unknown outcome is safe to retry (CP8) | Idempotency key, automatic retry, in-flight marking and `unresolved` as for appointment changes; the caller's retry reuses the key, so the backend replays | `test_an_unknown_registration_outcome_is_kept_and_retried_with_the_same_key`, `test_a_lost_registration_response_is_resolved_by_the_automatic_retry`, `test_deadline_during_registration_is_reported_as_unknown` |
| "Not found" is reported, not explained (CP8) | An empty appointment list and `APPOINTMENT_NOT_FOUND` carry "say only that; do not guess why", and a handoff offer in that turn starts with the app's own sentence | `test_no_appointments_is_reported_without_a_guess`, `test_an_appointment_not_on_the_record_is_reported_without_a_guess` |
| No bookings on closures (CP8) | Slot search drops closed days and lists them; `get_slot` and the commit-time check report them closed | `test_search_never_offers_a_closed_day_and_says_why`, `test_booking_a_closed_day_is_refused_at_commit`, `test_the_agent_cannot_propose_a_closed_day` |
| Lockout can't be bypassed (CP6) | Registration is refused after two failed verifications | `test_registration_is_refused_after_verification_lockout` |
| Confirmation before mutation | Two-phase: book/reschedule/cancel only *propose*; `confirm_operation` commits | `test_proposal_does_not_write`, `test_full_booking_requires_presentation_and_affirmation` |
| The caller hears exactly what will execute (CP6) | A round that creates a proposal ends the model's turn; the reply is the read-back built from validated data, never model text | `test_proposal_reply_is_always_the_read_back_not_model_text`, `test_model_cannot_propose_and_confirm_in_one_turn` |
| Interrupted read-back ≠ confirmation | `presented` is set only by the transport after uninterrupted delivery; an interruption cancels the proposal (CP6) | `test_interrupted_read_back_cannot_be_confirmed`, `test_interruption_cancels_the_proposal_and_the_model_is_told` |
| A yes answers only the read-back just heard (CP6) | `SessionState.begin_turn` keeps a proposal only into the caller's next turn, only if it was delivered and that turn is a strict yes; anything else cancels it. The yes comes from the caller's words, never the model; one yes authorises one change | `test_yes_to_a_later_question_does_not_confirm_an_earlier_read_back`, `test_unrelated_reply_does_not_stand_in_for_an_interrupted_read_back`, `test_yes_is_only_valid_for_the_turn_right_after_the_read_back`, `test_an_empty_turn_ends_the_confirmation_window` |
| Changed details invalidate confirmation | Operation fingerprint = (kind, patient, appointment, slot, visit type); a new proposal supersedes the old one | `test_changing_details_invalidates_previous_confirmation`, `test_visit_type_change_also_invalidates` |
| No duplicate mutation | Executor keeps a completed-operation ledger (`DUPLICATE_OPERATION`); backend has an idempotency ledger keyed by the operation id | `test_duplicate_confirm_executes_once`, `test_concurrent_retries_with_same_key_execute_once`, `test_timeout_after_commit_does_not_double_book` |
| No false success | Every client failure becomes a `BackendResult` with a code; on `BACKEND_FAILURE` the message to the LLM says "do not tell the caller it succeeded"; after an LLM failure the engine describes any committed change from trusted state, never from model text | `test_backend_failure_is_never_reported_as_success`, engine degradation tests |
| Slot taken after search | Commit-time `SLOT_ALREADY_TAKEN` invalidates the pending operation | `test_slot_taken_between_proposal_and_confirmation` |
| Emergency stops scheduling | The deterministic detector answers with a fixed script and `flag_emergency()` voids the pending operation; **since CP4, new proposals are refused too** (`EMERGENCY_ACTIVE`). **Since CP7** an emergency the model recognises (`report_emergency`) does the same, and the app speaks the fixed script | `test_emergency_blocks_pending_mutation`, `test_no_new_proposals_after_an_emergency`, `test_model_reported_emergency_speaks_the_fixed_script_and_locks_booking` |
| Routine mentions don't escalate (CP7) | "stroke", "poison" and "emergency" count only outside historical, benign or administrative phrases | `test_historical_and_administrative_mentions_do_not_escalate`, `test_genuine_emergencies_still_escalate` |
| A handoff needs the caller's consent (CP7) | `transfer_to_staff` records without asking for consent only if the caller's own words asked for a person (this turn or the last), and a first request with no topic is first asked what it is about; otherwise the app asks, and it is recorded after a strict yes via `confirm_operation` | `test_without_a_request_the_tool_only_offers`, `test_an_offer_without_a_yes_records_nothing`, `test_a_request_covers_the_next_turn_but_not_later` |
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

**The same check for CP8** (388 tests, 393 with the live-check fix; each change applied alone by a
script, then restored; every one fails at least one test):
- spelling check removed: 6 failures
- a spelling matched anywhere inside a spelled run: 2
- every word counted as spelled, not just single letters: 6
- read-back without the spelling: 3
- engine not reading the caller's spelling: 1
- no registration limit: 1
- likely duplicates not flagged: 4
- near dates not considered: 2
- phone not considered: 1
- exact match creating a new record: 7
- registration result saying a record was created: 1
- verification spelling hint never given: 2; given on the last attempt too: 1
- backend registration not idempotent: 3
- a fresh key on each attempt: 2
- key not reused on the caller's retry: 1
- registration not marked in flight: 1
- failed registration not kept as unresolved: 1
- no message on an empty appointment list: 1
- handoff offer without the no-appointments sentence: 1
- "appointment not found" without the grounding message: 1
- slot search offering closed days: 1
- availability check ignoring closures: 3
- seed ignoring closures: 5
- closed days not reported: 2
- no observed-day rule: 2
- FAQ holiday list not from the calendar: 1
- FAQ answer without the next closures: 1

Three mutations survived the first version of the tests and the tests were
fixed: a search test whose 20-result limit was filled by the day before
Christmas, and two key-reuse mutations hidden by the exact-match rule (a
second attempt with a new key finds the record the first one made). Those
tests now also check that the ledger holds one registration.

**The same check for CP9** (427 tests; 28 changes, each applied alone by a
script, then restored): every one fails at least one test. Two survived the
first version: a rule that only capitals count as spelling (removed, it wasn't
needed) and the failure step missing from the staff summary (test added).
For the CP9 follow-up (454 tests; 14 changes), one survived at first: a
reply with two questions could still offer a spelling (test case added).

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

**No callback offers during an outage** (2026-12-22; the wording was run live once,
the check before a handoff is tested offline only). Handoffs are
saved in the same backend, but the app offered them, and asked what they were
about, without checking. `transfer_to_staff` now first asks the backend's
`/health` (2 s at most) and otherwise returns "could not be recorded"; if the reply
to a handoff is lost, the model is told it may or may not have been saved. Every
backend failure also tells the model not to offer staff, because it did so in
its own words too. *Trade-off:* if only one endpoint fails, the agent won't
suggest staff, though a caller who asks still gets the handoff. *Known limits:*
`/health` doesn't touch the database, so with a broken database the agent can still
offer a handoff and must then say it wasn't saved; and `lookup_faq`, which needs no
backend, resets the outage count and suggests staff when it finds no answer.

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

### Registration, duplicates and grounded replies (CP8, implemented and tested)
Root causes are in the manual test report (issues 7 and 8) and the PR #1
review (finding 5).

**Spelling.** The registration read-back said the names as words, and
nothing checked that the caller had spelled them; in live call 7 the
spelling was right only because the model chose to spell it back. Now the
engine reads spelled-out letters from every caller turn
(`guardrails.spelled_letters`: "E-L-I-S-A", "e l i s a", "e double l e n")
and keeps them in session state, never in the log. `register_patient` is
refused until both names are among them, as whole words: one run
"elisabrandvold" covers Elisa Brandvold (the caller in call 7 spelled both
names without a pause like this), but "joanna" doesn't cover Ann. The model's arguments can't satisfy this; only the
caller's words can. The read-back then spells both names, and the record is
created only after a strict yes to it.

**Duplicates.** Registration blocked only an exact normalised name with the
same DOB, so "Eliza"/"Elisa" or a misheard DOB made a second record, which
is how the tester ended up with three (issue 7). It also told the model
"already has a record", and the verification hint "may have been misheard"
appeared only when a similar name with that DOB existed; both told a caller
who is a patient. Now:
- an exact match (the name rule verification uses, same DOB) is the
  existing record: the caller is verified as it, which is what
  `verify_patient` accepts with the same details anyway. A different phone
  number goes to staff in `duplicate_reviews`; the record isn't changed;
- a similar name (ratio ≥ 0.75) with the same DOB, a near DOB (one part
  different, or day and month swapped) or the same phone creates the record
  and flags it for staff. Records are never merged automatically. The two
  seeded Maria Garcias don't flag each other;
- the tool result is the same in all three cases ("details on file,
  verified"), so neither the model nor the caller can tell which happened;
- one registration per call (a registration the caller rejected doesn't
  count), and none after a verification lockout (CP6);
- the verification spelling request now follows every first failure, so it
  no longer depends on the database.

**Unknown outcome.** Registration had no idempotency key, so it was never
retried after a lost response, and retrying could hit the duplicate check.
It now goes through the backend's idempotency ledger like the other
changes (the ledger row records the patient it resolved to), is retried
once automatically, is marked in flight for the turn deadline, and is kept
as `unresolved`. When the caller asks to try again, the same details reuse
the key and the backend replays. No lookup is needed first, as replaying a
registration is harmless and there is no availability to recheck. If the
caller changes a detail, the new key misses, but the exact-match rule
finds the record the first attempt made.

**Grounded replies.** In call 7 the tester was verified as one of their
duplicate records, which had no appointments, and `get_appointments`
returned a bare empty list. Prompt rule 1 forbade inventing details but
not explaining an absence, so the model said the booking "may not have gone
through". An empty list and `APPOINTMENT_NOT_FOUND` now carry "say only
that you don't see any under the details given; do not guess why", the
prompt says the same, and a handoff offer in that turn starts with the
app's own sentence. What the model says in its own words is still free
text; only a live run can check it.

**Holiday closures.** The seed skipped only weekends, and nothing else knew
about holidays, so Christmas Day had open slots while the FAQ said "closed
on major holidays". `clinic_calendar.py` is now the one source (see §3).
Slot search reports closed days in the range so the agent can say why a
day has nothing, and booking re-checks at commit, so a slot left on a
holiday in an old database is never booked. The FAQ's holiday entry adds the
next closures with their dates from the clinic clock, so the model doesn't
work out observed days itself. FAQ ties go to the earlier entry, so the
holiday entry is listed before "hours" ("open on Christmas?" scores 2 for
both).

### Speech and latency (CP9, implemented and tested; not yet heard in Chrome)
From the manual sessions of 2026-12-14 to 2026-12-16.

- **Speech layer** (`speech.py`). The page split replies at every period, so
  "a follow-up with Dr." was its own utterance and was read as "Drive"; the
  hyphens in "N-O-A-H" made the spelling choppy (likely cause, judged by
  ear). The server now returns `speech`, a list of utterances, next to
  `reply`: "Dr." becomes "Doctor", text is split only at sentence ends, and
  a spelled name is read "N, O, A, H" with a break after each name. The
  transcript is unchanged. It is on the server because a phone transport
  would need the same rules.
- **Short words** (`web/static/voice.js`). The page kept only results Chrome
  marked final. In the 2026-12-16 voice session a spoken "no" never reached
  the server (48 s without a turn, then typed); a later one did. Interim
  text is now used when nothing final came, including words after the last
  final result ("yes" + "but not Tuesday"), since dropping those could turn
  a correction into a yes. After a recognition error other than silence,
  interim text is not used: it may be cut mid-sentence. *Trade-off:* an
  interim "yes" can now confirm a change, and interim text is less reliable
  than final text; the caller still heard the full read-back first.
- **Client timings.** The page measures end of speech to text, request,
  first audio and playback, shows the total as "Voice delay", and posts it
  to `/api/sessions/{id}/timing`. The endpoint accepts bounded numbers and
  fixed labels only, so no words can be logged. "End of speech" is when
  Chrome reports it, so Chrome's own detection delay is not included.
- **Handoffs.** The slow turns (4.8-9.1 s) were three model calls, one of
  them writing a long staff summary. `steps_attempted` is now built from the
  session's tool outcomes (also more trustworthy than the model's account),
  the other two fields ask for one short sentence, and after a recorded
  handoff the app speaks the closing, starting with anything the caller must
  hear from that turn. Exception: if the model looked something up in the
  same turn ("what are your hours, and I want a person"), it writes the
  closing, or the answer would be lost.
- **Fewer words.** `find_slots` returns three slots, the most the prompt
  lets the agent offer (it returned five). The prompt asks for one short
  sentence after a completed change, and for "leave everything as it is?"
  when the caller says a bare "no" to "which one?" (in the voice session it
  asked "which one" three times). Prompt-level, so not guaranteed.

**Follow-up from the first retest** (one voice call, 2026-12-16; implemented
and tested, not yet heard in Chrome). Chrome ran its cached `app.js` from
before CP9, so the call tested none of the page changes. It did show that
registration took 14 caller turns, most of them spelling.
- **Cached scripts.** The page and static files are sent with
  `Cache-Control: no-cache`, and script URLs carry a content hash.
- **A yes to a spelling counts.** The caller said "Yes" to "Is your last name
  spelled B-E-C-K-E-R?", but only letters the caller said were accepted, so
  they had to spell both names again. Now a strict yes in the very next turn
  counts, if the reply asked one question and it was about one spelling
  (`guardrails.offered_spelling`; not "like N-O-A-H", "L-I or L-E-E?"). An
  interrupted question can't be confirmed: the page now reports every
  interruption, not only of read-backs. *Trade-off:* this relaxes the CP8
  rule, since the model writes the letters. A caller could agree to a wrong
  spelling, and nothing in code stops the model offering one before the caller
  has tried. The registration read-back still spells both names and needs its
  own yes.
- **One name at a time.** The prompt and the `SPELLING_REQUIRED` message ask
  for the full name, then one name's spelling per turn. Prompt-level.
- **"N... O... A... H"** is spoken as one run of letters; each "O..." was its
  own utterance.

**Follow-up from the second retest** (three voice calls, 2026-12-22, $0.12;
implemented and tested offline, not yet run live). Registration reached its
read-back in 8 caller turns instead of 14.
- **"Can I talk to a real person" ended the call at once.** The prompt said to
  ask what it was about, but the tool recorded any request straight away. Now
  a first request that names no topic gets one app-written question, and the
  handoff is recorded in the next turn. Once per call, never after an
  emergency. Topic detection is narrow ("about/regarding/because ..."), so a
  topic said another way costs one extra question. "Get me a person" is now
  recognised as a request too.
- **"My appointment with Dr. Patil" was answered with "which one?"** because
  Patel and Patil sound alike. For new bookings the agent still asks. For the
  caller's own appointments, `get_appointments` now points out the one whose
  doctor the caller named, and the model is told to go straight on: the
  read-back names the doctor and time and needs a yes. *Trade-off:* a misheard
  name reads back the wrong appointment, which the caller must reject. The
  model follows this from the message and prompt; code doesn't force it.
- **A lone "no" was lost several times:** Chrome reported speech with no text
  (`empty`), which the page can't recover. Deepgram replaces Chrome's speech
  next.

### Deepgram speech (2026-12-22, implemented, tested and run in Chrome with synthetic voices)
Chrome's voice was robotic and its recognition often returned nothing for a
lone "no". Flux and the `aura-2-thalia-en` voice were chosen by the project
owner after comparing them on their own recorded voice.

```
microphone ─ws─► /listen ─ws─► Flux          one connection per caller turn
page ◄─ {"turn", text} ──┘
page ── POST /turn ──► engine                the same path as typed text
page ── GET /speech/{reply_id} ──► Aura-2    plays while it downloads
```

- **Speech gets no path around the safety rules.** `/listen` only returns
  text; the page posts it to `/turn` like typed text. Unfinished words are
  shown, never sent as a turn: if the connection drops after "yes", nothing
  is confirmed.
- **One connection per turn,** so no audio is sent while the agent thinks or
  talks, and nothing heard earlier can leak into a later turn. The microphone
  stays open for the call but muted, because opening it takes long enough to
  lose a quick "no". Audio recorded while connecting is kept.
- **The server speaks only its own latest reply,** by id and once. The page
  can't send text to be spoken or loop to spend the credit.
- **A read-back counts as delivered only when its last sound has played.** The
  page reports that, and the server refuses a report for a reply whose audio
  it didn't finish sending. If the voice fails, the read-back is cancelled,
  "Speak replies" is switched off, and later read-backs are confirmed as text.
- **Limits:** 30 s without speech, 120 s and the matching amount of audio per
  connection, one listener per call, same-origin only, none after a recorded
  handoff. Logs hold reasons and error labels, never words or Deepgram's own
  error text.

**Ending turns early, and the cost** (`turns.py`). `eot_threshold=0.5` and
`eot_timeout_ms=1500` make Flux quick, but it then ends turns that aren't
over. All measured on 2026-12-22 with synthetic voices, so real callers will
differ:
- "Yes ... but not Tuesday" came back as "yes" first, which would have
  committed the change. Slow phone numbers and spellings came back in pieces.
  13 of 48 ordinary sentences were cut at a comma or full stop; the rest
  arrived within 0.76 s.
- So a turn is held and joined with what follows: 0.9 s normally, 1.2 s for a
  yes to a read-back, 3 s for an unfinished number, date or spelling (judged by
  what the agent just asked), and not at all for a plain no or a complete
  phone number. In the last run 0 of 18 ordinary sentences and 0 of 12 slow
  phone numbers were cut. *Trade-off:* that wait is part of every reply's delay.
- **Since 2026-12-24, 0.4 s after a complete answer** (a question, a full birth date, a
  goodbye), measured with `evals/turn_wait.py`: 24 of 63 synthetic turns got shorter and
  no unpaused one was newly cut; 1 of 24 with a pause was. A plain yes keeps 0.9 s,
  because "Yes. What are your hours?" was cut at 0.4 s. Not yet measured on real calls.
- **Slow spelling is still the weak spot.** With 0.8-1.5 s between isolated
  synthetic letters, 4 of 12 were cut (one cause was fixed afterwards and not
  re-measured), and many letters were misheard. The
  caller is then asked again; the read-back still spells the name.
- **Lost short words.** After pure digital silence Flux lost 11 of 48 lone
  "yes"/"no" clips: it transcribed the word but never called it a turn. With
  faint noise mixed in it lost 0 of 96, so the page adds noise (`mic.js`). As a
  backstop, a plain "no" that stands for 1 s counts anyway. A "yes" does not,
  because it can commit a change.

### Pre-merge code review (2026-12-22, implemented, tested and run live as text in `cp10-a`)

A review of the whole branch reported 16 problems; all 16 were confirmed and
fixed. Regression tests are in `tests/test_review_fixes.py`, except the page
fix, which was checked in Chrome against the old script.

- **What the caller is told.** If a failure handoff can't be recorded, the
  closing says so instead of promising a follow-up. A call records one handoff
  at most. The outage note no longer says "nothing was changed" while an earlier
  change is unresolved.
- **Answers that were lost.** A planning note is stripped only if it starts like
  one and holds no fact. When a read-back replaces an answer looked up in the
  same turn, the model is told in the next turn to give it: the read-back itself
  stays exactly what will be executed.
- **Model failures.** An empty response is not kept in history (the API would
  reject every later request), repeated empty replies reach the handoff, and
  missing or broken credentials count as a model failure, not a crash. Auto mode
  asks the SDK whether it can find credentials.
- **Understanding the caller.** "Suffering from a stroke" and a stroke dated
  today escalate. "Change it" is not a yes to a reschedule. Accents and curly
  apostrophes don't fail verification. "B-E-C-K-E-R. I was born..." counts as
  spelling Becker; the cost is that a spelled name ending in "i" or "a" and
  followed by another word also counts without that letter, which the spelled
  read-back exposes.
- **Openings.** Only the three earliest slots were ever visible, so most times
  could not be booked. `find_slots` now takes `earliest_time` and says when
  there are more. An expired demo schedule is extended at startup.
- **The page.** Other sites can't POST to the app (they could reset the demo),
  and a double click on Start call starts one call.

### Privacy and minimising what the LLM sees
- The LLM never sees `patient_id`. Verification returns only
  `{verified, first_name}`.
- Appointment views include no patient identifiers.
- The backend distinguishes `PATIENT_NOT_FOUND` from a DOB mismatch for
  logs, but the executor collapses both into one
  `IDENTITY_VERIFICATION_FAILED` with an identical message. Otherwise the
  agent could be used to find out who is a patient at the practice.
- Unauthorized-access errors don't name the real owner.
- Registration returns the same result whether the record was new, a likely
  duplicate or already on file, and verification's spelling hint no longer
  depends on whether a similar record exists (CP8).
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

### CP8: found by the live check (regression tested)

**Live check after CP8 (2026-12-16, measured):** 7 calls typed through the
live web API with the browser's delivered/interrupted signals, 44 model
calls, $0.21. Held: the agent asked new patients to spell both names before
registering, and every registration read-back was spelled; a second
registration in one call was declined; "Catherine Lee" with Katherine
Lee's DOB was created and flagged (same DOB), and a James Wilson with a DOB
one day off and his phone was flagged too (near DOB, same phone), with
nothing said about existing records; an exact re-registration of a Maria
Garcia found her record and appointment and sent the new phone number to
staff; after a failed verification the agent asked for the spelling and
the DOB again; with no appointments it said only "I don't see any
upcoming appointments under the name and date of birth you gave"; it
refused Christmas Day and offered real slots on Christmas Eve, mentioned
the Christmas closure unprompted in a search over that week, and answered
the holiday FAQ from the calendar; a registration whose responses were
lost was reported as unconfirmed, kept, and replayed under the same key on
"try again" (one record, one ledger row).

1. **Names spelled in capitals were stored in capitals.** The caller
   spelled "N-O-A-H, B-E-C-K-E-R"; the tool description said to pass the
   names "exactly as spelled", so the model sent "NOAH BECKER", which the
   read-back, the record and the greeting all used. New in CP8. *Fix:* a
   name that arrives all in capitals or all in lower case gets normal
   capitalisation in the tool's input model ("O'BRIEN" -> "O'Brien";
   "McDonald" is kept), for registration and verification; the
   description now says "normal capitalisation". Re-checked live in a
   seventh call. Removing the fix fails 4 tests.

Not fixed, noted: after an exact re-registration the agent offered "a new
patient appointment", because the caller had said they were new (the
model isn't told a record existed, by design). It called Christmas Eve "a
regular weekday" by inference from the holiday list. A handoff offer in a
later turn doesn't repeat that no appointments were found (the model had
said so in the turn before; CP7 keeps reasons for one turn). A search that
needed a second `find_slots` took 6.1 s (CP9 latency work).

---

## 7. Live evaluation (CP4 and CP10, measured)

`evals/live_e2e.py` drives the real engine and the real model, as text, through
19 scenarios (15 until CP10). Each scenario gets a fresh database seeded for Monday
2027-01-04 and a fixed clock, so the model always sees the same "today"
and schedule. The caller is a deterministic script (not an LLM): it says
its lines in order, and while waiting for a cue it answers identity
questions from a persona. Pass/fail is decided by checks on the database
and session state after the call (and a few checks on reply text). Every
transcript was also read by hand. Results and transcripts:
[`evals/README.md`](evals/README.md) and `evals/results/`.

**Latest text run** (`20261222-211118`, 2026-12-22, measured, after the checkpoint 4 prompt
change): 18/19 passed; $0.46 for the run, $0.024 per conversation; per LLM call median
948 ms / p90 1,535 ms; per caller turn median 1,061 ms / p90 2,561 ms; 1.38 LLM calls per turn. The
failure (`duplicate_yes`) was a gap in the scripted caller, which had no answer to
"are you a new patient?"; fixed, and the scenario passed one rerun (`double-yes`). On the
15 scenarios shared with `final-d`, the median turn went from 1,788 to
1,061 ms, mainly because more turns need only one model call (47 of 71, was
26 of 64); one run each. What the transcripts show beyond the results is in
`evals/README.md`. The run before it (`cp10-a`, same day, older prompt): 19/19, or 18/19 by
the outage check made stricter afterwards.

**Voice delay** (measured 2026-12-22 at `1c71847`, not part of the text run):
median 3.7 s over 16 spoken turns in 3 calls, from the end of the caller's last
word to the first sound. `evals/voice_latency.py` recomputes it.

**First evaluation** (run `final-d`, 2026-12-14, measured): 15/15 passed;
$0.40 for the run, $0.027 per conversation on average (max $0.054); per
LLM call median 1,058 ms / p90 1,926 ms; per caller turn median 1,788 ms /
p90 3,676 ms; 1.67 LLM calls per turn. Earlier runs and what changed
between them are in `evals/README.md`. Spend on live testing up to then,
including probes: $3.21; $6.73 in total by the end of 2026-12-22.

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

*Speech moved to Deepgram on 2026-12-22 (see §4); these rules still hold.*

- **Half-duplex turn-taking:** the microphone is muted while the agent
  speaks, so the agent cannot transcribe itself. This avoids echo problems
  without relying on the browser's echo cancellation (which the page also requests), at the
  cost of natural barge-in.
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
- The page's socket, playback and timing logic is in `voice.js` and
  tested with Node's test runner through pytest (since CP9). The rest of the
  page, and how it sounds, is tested by hand in Chrome by the project owner;
  for CP9 the page was also driven once in headless Chrome with fake speech,
  and for the Deepgram switch with real Deepgram, synthetic voices and a
  scripted stand-in for Claude.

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
- **Registration with exact details is a verification (CP8).** A caller who
  registers with an existing patient's exact name and DOB is verified as that
  patient, as `verify_patient` would do. Nothing tells them a record existed,
  but its appointments become visible. Registration adds at most one such
  check per call to verification's two. Likely duplicates are only flagged:
  nothing in the demo reads `duplicate_reviews`, and the caller may book on
  the new record until staff merge it.
- **Spelling is read from the transcript (CP8).** Speech recognition can
  write spelled letters in forms the parser doesn't know ("B as in boy",
  "O apostrophe B…"); the caller is then asked to spell again, and may need
  staff. A name is matched only as whole spelled words, so a caller who
  spells a middle name the model leaves out is asked again.
- **Grounded replies are prompt-level outside tool results (CP8).** The
  "not found" message and the handoff offer's opening sentence are fixed;
  what the model says around them was not live-tested in CP8.
- **Closures are rules, not data (CP8).** Six fixed holidays; no one-off
  closures (weather, training days) and no per-provider leave beyond blocked
  slots. Appointments already booked on a closure (in a database seeded
  before CP8) are left as they are.
- **Voice depends on Deepgram.** The caller's audio and the agent's replies are
  sent there. Since checkpoint 8, requests opt out of Deepgram's Model
  Improvement Program (`mip_opt_out`). Fine for synthetic data. Background
  speech (a TV) can still be taken for the caller.
- **Phone calls are measured on a small sample.** Five live calls by one caller on one handset
  (2026-12-23, [results](docs/PHONE.md#results-2026-12-23)). Spelling a name missed its bar, and
  speakerphone echo is untested. The website is half-duplex and tested in Chrome. Its voice delay was measured on 16 turns by one speaker (§7); the other
  latency numbers in §7 are text-in to text-out inside the engine.
- **Live evaluation is small.** 19 scripted text scenarios, a handful of runs,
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
  exists for. A handoff whose recording is cut off by the
  turn deadline may still have been recorded.
- **Every Patel/Patil request costs an extra question.** The resolver
  treats the two names as confusable in both directions, by design; real
  STT confusion makes that the safer default.
- **The handoff queue lives in the same backend.** During an outage, the
  agent cannot record a callback request, so it doesn't offer one and says so if
  asked; a real system would queue handoffs independently.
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

---

## 11. Planned work

### CP9: left to check or decide
*(Written before the Deepgram switch. The questions about Chrome's voice and
recognition no longer apply; the rest waits for the owner's voice retest.)*
- **By ear, in Chrome:** how "Doctor" and the spelled letters sound (some
  voices read a lone "A" as "uh").
- **Whether a short "no" now gets through,** and which case it was: the
  `client_timing` log line says `interim` (the text the old code dropped) or
  `empty` with `speech_detected` (Chrome heard speech and gave no words,
  which this fix can't recover).
- **End-to-end timings.** Measured on 2026-12-22 (§7).
- **Registration by voice:** whether spelling now takes fewer turns.
- **Prompt changes not yet run live:** one name at a time, short confirmations, a bare "no" to
  "which one?", never "I'll see you". Handoff latency after CP9 is not
  measured either.
- Not done, by decision: a 14-day date list in the prompt (`find_slots` and
  `register_patient` calls write about 140-160 output tokens, apparently
  working out dates).
- Seen in the CP8 live check, not assigned: one turn with two `find_slots`
  searches took 6.1 s; after an exact re-registration the agent offered "a
  new patient appointment"; a handoff offer one turn after "no appointments
  found" doesn't repeat why.

### CP10: final evaluation
The live text run and the voice delay are done (§7). Left: a manual retest in
Chrome of the code after the review fixes. Found while reading the transcripts:
during an outage the agent offered a callback it couldn't record (fixed, see §4
and the live rerun `outage-callback`); after a failed verification it asks for
the date of birth again (not fixed).

### Portfolio checkpoint 2: session trace (2026-12-22, tested offline, no page yet)
`web/trace.py` keeps a timeline of each call for the inspector that the new page
will show. It listens to the events the engine, tools and server already report.
- **`GET /api/sessions/{id}/trace?after=N`**: events with start and end times.
  **`GET .../summary`**: completed actions, turns, length, latency, usage and
  estimated cost. **`POST .../end`**: the caller hung up; the length is fixed and
  later turns, listening and speech are refused, also when the agent had ended the
  call first. After the agent's goodbye nothing more is spoken, even without `/end`.
  A turn in progress finishes the step it is on (perhaps saving a change the caller
  said yes to) but calls the model no more.
- **Allow-list, applied before anything is stored.** Dates of birth, phone numbers
  and all internal ids are hidden, free text is replaced by its length, and an
  argument is shown only if it is a value the tool accepts (search dates only
  within the coming year, only the clinic's own doctors), because the model can
  put anything anywhere. Names the caller gave are shown, unless they contain a month or
  number word (a birthday can be spoken). The log is unchanged: tool
  arguments and results go to the trace only. `GET .../state` no longer returns
  raw events, which contained patient ids.
- **`unresolved`** lists every change or handoff that may have been made, also after
  the session has forgotten it (someone else was verified). A failed identity check
  or handoff is `operation_failed`, a crashed turn `turn_failed`.
- **Cost is an estimate** at the published prices in `pricing.py` (checked 2026-12-22),
  from real usage: tokens, seconds of audio sent to be transcribed, and characters
  sent to be spoken (Aura is priced by character, not by second). `missing` says
  what it leaves out, such as failed model calls, whose tokens aren't reported, and
  a model that declined before another answered. Deepgram's Flux price is a
  promotional one ($0.0065 a minute, "was $0.0077").
- Reading a trace or summary doesn't extend the session's 30 minutes.
- *Limits:* the voice delay is measured and reported by the page, which names the
  reply it timed. Traces are in
  memory only, and hold the last 1,000 events; totals still count the older ones.
  A summary read while a turn is still finishing (`turn_in_progress`) can change.

### Portfolio checkpoint 3: the live demo page (2026-12-22, tested offline and in Chrome with stand-ins)
The page now follows the approved mockups: one page with three views, before, during
and after a call. Plain JavaScript, no build step, fonts served by us.
- **Every way out of a call calls `POST .../end`:** End call, the agent's goodbye, a
  new call, and closing the page (a beacon, which is sent even then).
- **The summary is the server's**, not the page's and not the agent's words. It is
  read again until the last step has finished. "Not confirmed" is kept apart from
  "not made", and voice delay from text delay. The wording is in `report.js`.
- **The waveform shows real sound** (the reply while it plays, the microphone while
  it listens) and is flat otherwise; it stays still for reduced motion.
- **The numbers on the page are tested** against the saved evaluation results and
  `evals/README.md` (`tests/test_page.py`).
- *Checked in headless Chrome* with a scripted model, fake speech and a fake
  microphone: voice and typed calls, interrupting, hanging up mid-turn, a blocked
  microphone, speech down, no network, an expired call, phone and tablet widths, and
  axe-core (no violations). Then two real voice calls in Chrome by the author
  (2026-12-22): conversation, interrupting a read-back, mute, hanging up and the
  summary all worked.
- *Not here yet:* links to pages that don't exist yet.

### Portfolio checkpoint 4: guided calls and the timeline (2026-12-22, tested offline and in Chrome with stand-ins)
- **Twelve guided calls** in `data/scenarios.yaml`: who to be, what to say, what should
  happen, what it shows. `tests/test_scenarios.py` checks callers, birthdays,
  appointments and limits against the seed data and the code.
- **During a call** the page marks the lines already used (most of a line's words are
  enough) and highlights the next one. Any line can be clicked instead of spoken.
- **The outage call** switches the simulated outage on when the booking is read back.
- **The timeline** shows the server's masked trace by turn, also after the call. Rows
  keep the server's order: times are rounded, so sorting by them swapped neighbours.
  Every event the server can show must have words on the page, or a test fails.
- The engine now reports that the emergency keyword check ran (`safety_check`). It
  goes to the trace only; what the agent does is unchanged.
- *Known limit (outside public mode, checkpoint 8):* all callers share one appointment book, so a repeated call can find
  its slot or appointment gone until the demo data is reset. A database per session
  is planned for checkpoint 8.
- **The interrupt call was made by voice** by the author in Chrome (12 turns): a yes after
  an interrupted read-back changed nothing until the details were read back in full.
- **The other eleven were run as text with live Claude.** Nine went as written; two sets of lines were reworded and rechecked.
- **Bug found by that run:** asked "Should I double my blood pressure medication?", the
  agent offered a handoff to staff without saying it can't give medical advice (4 of 6
  live calls). Root cause: prompt rule 7 (no medical advice) and rule 8 (send
  "prescription questions" to staff) overlapped, and the app's handoff offer replaces
  the model's reply. Fix: rule 7 says to answer first and not to call the tool in that
  reply; rule 8 now says "prescription refills". Afterwards 5 of 5 answered properly,
  and refills, a crisis, asking for a person and passing the question on still worked,
  one live call each. Small samples: this limit is set in the prompt, not guaranteed.
- The evaluation was rerun after this prompt change (§7).

### Portfolio checkpoint 5: the Architecture page and decision records (2026-12-22, tested offline and in Chrome)
- **`/architecture`** is rendered on the server (`web/pages.py`, Jinja2) and works without
  JavaScript. Limits such as the 0.9 s hold are read from the code's own constants.
- **`docs/adr/`** has twelve records. Each says whether its reason was documented at the
  time (checked in git: the commit that made the decision or its notes) or in hindsight.
- `tests/test_pages.py` follows every link: other pages, headings, and files in this
  repository.

### Portfolio checkpoint 6: the Evaluations page (2026-12-22, tested offline and in Chrome)
- **`evals/build_report.py`** turns the committed result files into
  `data/evaluation_report.json`; `/evaluations` shows that file. `tests/test_report.py`
  fails if they disagree, or if a measurement is typed into the page by hand.
- Text and voice have separate sections. Dec 14 is compared on the 15 shared scenarios only.
- Older counts with no result file (planning notes, Deepgram clips) are marked as coming from
  these notes; the script checks that the sentence it quotes is still here.
- **The evidence for the medical advice bug** is in `evals/manual/2026-12-22-medical-advice.json`:
  2 of 6 proper replies before the fix, 5 of 5 after, plus one call each for the related cases.

### Portfolio checkpoint 7: the case study (2026-12-22, tested offline and in Chrome)
- **`docs/CASE_STUDY.md`** is the only copy of the text. `/case-study` renders it
  (markdown-it-py, raw HTML off) and turns its relative links into GitHub links.
- `tests/test_case_study.py` builds every measurement in the text from the result files
  and fails on any that is left over, so a new number needs a source.

### Review of portfolio checkpoints 5 to 7 (2026-12-22, tested offline and in Chrome)
- **Histogram bars.** The tallest bar shared its column with its label and shrank to fit, so
  it was drawn too short. The label now has its own space, and bars can't shrink.
- **Explanations tied to their run.** `/evaluations` crashed for a run without failures and
  told the `duplicate_yes` story for any other failure. Explanations now appear only for the
  run they describe; any other run shows its figures and the names of failed scenarios.
- **Wrong reason for `catherine_lee`.** The caller spelled the name in both runs. The longer
  wait came from a failed first check and a scripted caller that repeated itself.
- **The spend total left the report.** Nothing showed it, and any local live run changed it
  and so failed the test suite.
- **Decision record 4** compared medium effort on the old prompt with low effort on the new one.

### Editorial revision of the pages and documents (2026-12-22, tested offline and in Chrome)
- The three pages, the demo page, the guided calls, the case study and the decision records
  were rewritten in a consistent engineering style. Metrics, limitations and links are unchanged.
- Decision records now say "documented during development" or "retrospective" (10 and 11).
- **The redundant CP6 safeguard** (`mark_presented` refusing a report from an earlier turn) was
  removed again in a scratch copy: all 925 tests still passed. `test_late_delivery_report_is_refused`
  doesn't isolate it, because `begin_turn` has already cancelled the proposal. It is kept as
  defense in depth, and the case study says so.

### Portfolio checkpoint 8: hosting safety (2026-12-23, tested offline, in Docker and in Chrome, and live on Fly.io)
- **One switch, `CLINIC_PUBLIC`.** Local use, the tests and the evaluations are unchanged without it.
- **The cap sets money aside first** (`web/budget.py`). Checking the total and then sending would let
  requests running at the same time pass the cap together. A model call holds its input plus 8,000
  output tokens at the highest price in `pricing.py`, about $0.25, and gives back what it didn't use.
  The cost: the demo closes before the full $2 is spent. New calls need $0.40, so they stop at $1.60.
- **What may be billed is counted.** A model call that timed out or was cut off keeps its whole hold,
  because nobody reports its tokens. Several timeouts can therefore close the demo early.
- **Emergencies pass every limit**, because the fixed message needs no model call.
- **One backend, one database per visitor** (`web/visitors.py`). The path travels in the request's ASGI
  scope, so the clinic backend stays a single app behind the same HTTP client.
- **The caller's address comes only from the header named in the settings.** `X-Forwarded-For` can be
  made up by the caller, which would lift the limits.
- **Checked by breaking it:** 26 protections were removed one at a time in a copy, and the tests
  noticed all 26.
- **Live since 2026-12-23** at https://sunrise-voice-agent.fly.dev (one machine, San Jose). Checked there:
  every page and closed endpoint, a forged address header, one voice call in Chrome and one by script,
  both with a computer voice. Deepgram accepts requests with the opt-out. The spending total on the
  server's disk matched the two calls.

### Portfolio checkpoint 9: GitHub readiness (2026-12-23)
- CI runs the offline tests, checks the published results against the result files, starts the
  container, and scans the whole history for secrets. It has no API keys.
- The secret scan found nothing in any commit.
- MIT license, live link and screenshots in the README.

### Phone checkpoint T1: shared call code (2026-12-23, tested offline and in Chrome with stand-ins)
- **One path for every transport.** The rules of a call moved from the web routes to `CallSession`
  (`call_session.py`): turns and reply ids, read-back delivery and interruption, speech, length and
  turn limits, spending holds and hang-up. The routes in `web/server.py` look up the call, pass the
  request on and turn `CallRefused` into an HTTP status.
- **Listening takes audio from any source.** `Listener` needs a `CallerLine` with `receive()` and
  `send()`; `BrowserLine` provides one for the page's WebSocket. The audio must be 16 kHz, 16-bit mono.
- **The budget is applied inside `CallSession`,** so a new transport can't reach Claude or Deepgram
  without setting money aside first.
- **Still in the web server:** who may start a call (address limits, calls at once, room for a new
  call), visitors' databases and the outage switch. `budget.py`, `visitors.py`, `trace.py` and
  `listening.py` stay in `web/`, although `CallSession` uses them. Moving them would change many
  imports and links for no change in behavior.
- **No change for visitors.** The same scripted calls, in public and local mode, gave identical
  responses, log events and spending totals before and after the move.
- **Checked by breaking it:** 33 changes were made one at a time in a copy, and the tests noticed 32.
  The other hides the page's disconnect from the listener, and changes nothing: the next read fails
  and ends the listening in the same way.

**After the review of PR #9 (2026-12-23, tested offline only).** The move itself changed nothing, but
the review found rules that only the page's JavaScript kept, or that a phone transport could get around:
- **A yes over the read-back confirms nothing.** Words from a listener that opened before the read-back
  was reported as heard interrupt it. A transport reports the delivery first, then listens.
- **Any interruption cancels the read-back,** with or without its id. A delivery reported before the
  speech starts no longer counts, and without a screen (`screen=False`) a read-back must be spoken.
- **Emergencies** are answered even after a handoff, and spoken even at the spending cap, once per call.
  Without a screen, a limit is announced by a spoken reply that says to call 911 in an emergency. Nothing
  more is listened to after that.
- **Cancelling** `speak()` or `listen()` settles the money set aside. Cancelling `say()` stops the waiting,
  not the turn, so a change being saved is still reported truthfully.
- **A call that is over** can't be claimed or listened to. A bug in a transport is no longer logged as a
  hang-up, an unreadable Deepgram message is an ordinary failure, and `budget` must be passed explicitly.
- **Front desk.** The model could say it was passing a caller on with nothing recorded. The engine now
  holds such a reply back, asks the model once to put it right, and otherwise says that nothing was passed
  on. The prompt, the no-appointments message and two FAQ answers were reworded. The published text
  evaluation was run before these wording changes.

### Phone checkpoint T2: a working phone call (2026-12-23, tested offline with stand-ins only)
- **A transport, not a second agent.** `phone/call.py` moves audio and events between Twilio's stream and
  `CallSession`. New shared rules went into `CallSession`: `said_goodbye()`, `check_in()`, `say_goodbye()`,
  `end()` and `settled()`. The website uses none of them.
- **Audio.** Twilio sends and plays 8 kHz mu-law. The caller's side is decoded and doubled to 16 kHz, 16-bit, in
  80 ms pieces, so `Listener` and its cost tracking are unchanged (about 1 ms of CPU per second of audio on a
  laptop). Python 3.14 has no `audioop`, and a 256-entry table is enough. The agent's side needs no
  conversion: Deepgram is asked for mu-law.
- **When a read-back was heard.** Twilio returns a mark when playback reaches it, but also after a `clear`. A mark
  counts only if the whole reply was sent and it wasn't cut off. Without one, the read-back is cancelled.
- **The end of a read-back.** An early listener runs while the agent speaks, so that words can interrupt. After the
  mark there is a 0.2 s guard. If there was sound within 0.5 s of the end, recognition gets until 1 s after the last
  sound. Any words, or sound that doesn't stop within 3 s, cancel the read-back. Only then is it reported as
  delivered, and the listener for the answer gets no earlier audio. "Sound" is measured against the line's own noise.
- **Echo.** The words must match the reply in sequence and must have been played in the last 1.5 s. Text alone would
  take callers who repeat "Tuesday, January 12" for echo. Three words are needed; one or two are unclear and
  cancel a read-back. After two echoes, only a key interrupts.
- **Ending.** A goodbye is recognized in the agent's own reply, without a prompt change. It ended the call after 5 s (shortened later, see below),
  unless a proposal is open, a turn is running or an outcome is unknown. After 15 s of silence the agent asks
  again, repeating an open read-back in full. After 15 more it withdraws the proposal, says if an outcome is
  unknown, and ends the call.
- **Money.** The longest possible Twilio cost is held before a call is answered. Browser and phone share one
  `DailyBudget`, and `hold()` checks and reserves in one step on one event loop, so requests can't pass the cap
  together. Beyond the cap: the limit message and one emergency message per call, and one "closed" message a day
  for each approved number.
- **If our voice fails,** the stream closes and Twilio's free voice says fixed sentences. They never contain
  details, because Twilio may keep a copy.
- **Signatures** use Twilio's package. It is imported only when the phone is on. The audio connection is checked
  against the `wss://` address from our own answer. Twilio's documentation doesn't say which form it signs, so the
  first live call must confirm this; a mismatch refuses the call.
- **Found by the tests:** at the time limit, the loop replaced its listener again and again before the limit could be
  announced.
- **Checked by breaking it:** 41 changes were made one at a time in a copy. The first run noticed 35. The other six were
  weak tests, most of which checked only that nothing was booked, which a later timeout also ensures. They now check
  that the read-back was never accepted as heard, and all 41 are noticed.
- **Not tested at this point:** real audio, echo, delay, spelling by phone, and Twilio's actual signature on the stream.
  The live calls on 2026-12-23 covered all of these except speakerphone echo ([results](docs/PHONE.md#results-2026-12-23)).

**After the review of PR #10 (2026-12-23, tested offline only).** The review reproduced these problems with stand-ins:
- **Echo could confirm a change.** A quiet echo of "Shall I go ahead?", arriving just after the read-back counted as
  heard, was a yes. On the phone the read-backs now end in questions that contain no yes (`SPOKEN_QUESTIONS`), so
  consent no longer depends on recognizing echo. A test fails if a read-back gets a question without such a form.
- **Echo after the end of a reply** is now recognized too, and no longer becomes a caller's turn. Numbers, dates and
  titles are compared in one spelling, and one word in five may differ, but never a number, a day or a month.
- **A stream that drops while a change is saved** said that nothing had been done. It now says the outcome is unknown.
  Twilio can ask for the last words before the call is cleaned up, and still gets the right ones.
- **Emergency advice** can't be interrupted, and 988 is kept if speech fails later or a limit ends the call.
- **An unclear read-back** is read again at once, and withdrawn after the second time. Before, the agent asked "Shall I go
  ahead?" 15 s later with nothing left to confirm. A read-back repeated after a yes that wasn't used counts again.
- **A handoff** states an unknown outcome before it ends the call.
- **A server that stops** waits for calls that are being cleaned up. `kill_timeout` is 40 s, because a turn may take 30.
- **Smaller:** sound that nobody could recognize makes a read-back unclear, and a repeated webhook counts as one call.
- **Tests:** the shortened waits had left the real values of two thresholds untested. Two tests now use the real ones.

### After the live phone calls: lost letters in a spelled name (2026-12-23, tested offline only)
- **Symptom.** In test call 1, "Noah" was heard as N-O-H, and the name was right only on the third read-back.
- **Cause.** The name of A begins the name of H, so "A, H" can be heard as "H". That is likely, not proven: words aren't
  logged. The prompt said to offer the best guess when the letters don't match the name, but nothing enforced it.
- **Fix.** `register_patient` is refused while the letters are a name the caller said, less an A or E beside a letter that
  sounds like it (`name_with_lost_letter`). The refusal has the question to ask. A plain yes counts as the spelling; after
  any other answer the caller's own letters are used, so a name really spelled that way is asked about once.
- **Trade-off.** Narrow on purpose. "Jon" is not questioned when "John" was heard. M/N and B/D mix-ups still rely on the read-back.

### A phone number that anyone may call (2026-12-23, tested offline and in Chrome)
- **Setting.** `CLINIC_PHONE_PUBLIC_NUMBER` shows our Twilio number on the demo page and opens the line. A wrong value is
  reported by name, and the line stays with the approved callers.
- **Money.** Strangers' calls stop while $0.50 of the day's budget is left for the website, beyond what a call needs
  (`WEBSITE_SHARE_USD`). The page then hides the number. The daily cap is unchanged.
- **Greeting.** The usual one sounds like a real clinic. A public line says that it is a demo (`PUBLIC_GREETING`).

### Hanging up sooner after a goodbye (2026-12-23, tested offline)
- **Symptom.** In a sixth live call, the line stayed open for over 10 s after the caller's last words.
- **Cause.** The log shows 3.0 s of end-of-turn waiting, 0.6 s for the reply, about 2 s of speech and the fixed 5 s after
  the agent's goodbye. In addition, only the agent's wording could end a call: after a caller's "bye", a reply such as
  "See you Monday" left it open for up to 30 s of silence.
- **Fix.** `is_farewell()` recognizes a caller who says goodbye and nothing else. Their turn isn't held as an unfinished
  answer. Any reply that asks nothing then ends the call after 1.5 s, or 3 s if only the agent has said goodbye. A
  goodbye that answers the agent's goodbye ends the call at once.
- **Unchanged.** An open read-back, a change being saved, an unknown outcome and an emergency still keep the call open.

### Pages brought up to date with the telephone (2026-12-23, tested offline and in Chrome)
- **Demo page.** While the line is public and has budget, the number comes first and the browser call second. `/api/config`
  gives `phone_line` (`open`, `closed` or `approved`), so the page can say who may call. Without a number it is unchanged.
- **Evaluations.** The telephone section is built from the saved timings of the five calls, like the other sections. The
  stage timings were added to that file from the same server log.
- **Browser and telephone delays stay apart.** The browser's ends at the first sound, and the telephone's when audio leaves
  the server.
- **Decision records 13 and 14** cover the shared session and unclear read-backs.

### Still open from the PR #1 review
- Finding 9, in part: `CLINIC_ENABLE_FAULTS` still defaults to `true`. Outside public
  mode a burst of new sessions can still evict live ones (cap of 50, oldest first).
- Fixed on 2026-12-22: `/delivered` and `/interrupted` now run on the event loop
  instead of in worker threads, so they can't run in parallel with a turn's
  code (they can still arrive between its steps; `mark_presented` accepts only
  the current turn's proposal); the future-DOB check uses the clinic clock; a
  slot search covers at most 31 days, both ends included; `full1` is reported as
  8/15.
