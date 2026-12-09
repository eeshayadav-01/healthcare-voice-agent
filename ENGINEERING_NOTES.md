# Engineering Notes

A running log of decisions, concepts, bugs and limitations. Each entry is
tagged with the milestone it came from. Status labels: **implemented**,
**tested**, **measured**, **planned**.

---

## 1. Architecture overview (M1)

```
Transports (thin)          Shared conversation core               Mock clinic system
-----------------          ------------------------               ------------------
Terminal CLI   (M2) ─┐
Simulator      (M4) ─┼──►  ConversationEngine (M2)
Pipecat voice  (M3) ─┘       ├─ emergency pre-check (M2)
                             ├─ Claude tool calling (M2)
                             └─ ToolExecutor ◄── SessionState  ──HTTP──►  FastAPI ─► ClinicService ─► SQLite
                                (M1, tested)      (M1, tested)            (M1)       (M1, tested)
```

**Main principle: the LLM proposes and the application decides.** Claude
chooses which tool to call. `ToolExecutor` and `SessionState` decide whether
the call is permitted. `ClinicService` and the SQLite schema enforce data
integrity regardless of the caller.

There are two layers of enforcement, and they are deliberately redundant:

| Layer | Owns | Example |
|---|---|---|
| Conversation (executor + state) | Who the caller is; what they have explicitly confirmed | `confirm_operation` refuses unless the read-back was fully presented *and* the caller affirmed |
| Data (service + DB) | Integrity of records whatever the client does | Partial unique index on booked slots; ownership checked inside the transaction |

### Why the agent calls the backend over HTTP (M1)
Production voice agents integrate with an *external* practice-management or
EHR system. Going through HTTP keeps the failure modes realistic: timeouts,
unreachable hosts and malformed responses. It also makes fault injection
trivial, through a wrapping `httpx` transport in the tests.
`ClinicClient.in_process(app)` routes the same requests to the FastAPI app
in memory via `httpx.ASGITransport`, so tests and evals need no server
process. The cost is about 1–3 ms per local call; LLM latency dominates.

*Alternative rejected:* calling `ClinicService` directly from the agent. It
would be simpler, but it hides the network boundary that causes the hardest
real-world bugs (see "timeout after commit" below).

---

## 2. Dependency and version decisions (M1)

Verified on PyPI on 2026-12-09.

| Package | Pinned | Why |
|---|---|---|
| Python | 3.14 | `numpy` 2.5.5 and `av` 19.0.2 (WebRTC media) require ≥3.12. On 3.11, pip silently picks older versions. Every native dependency we need ships macOS arm64 wheels for 3.14. |
| `anthropic` | 1.17.0 (M2) | `pipecat-ai[anthropic]==1.18.0` requires `anthropic<2`, but the latest is 2.19.0. Text mode and voice mode must share one SDK, so we use the last 1.x. |
| `pipecat-ai` | 1.18.0 (M3) | Current release. Uses the `Settings` object API; the old `model=`/`params=` arguments are deprecated. |
| fastapi / uvicorn / pydantic / httpx / pytest | 0.166.0 / 0.56.0 / 2.14.4 / 0.29.0 / 9.2.0 | Current releases. |

- **Tooling:** `uv`. `pyproject.toml` pins direct dependencies exactly, and
  `uv.lock` pins the full transitive tree.
- **Forward-compatibility check (M1):**
  `uv pip compile` of the full M2–M3 set (anthropic 1.17.0 plus
  `pipecat-ai[anthropic,deepgram,cartesia,webrtc,silero,runner]`) resolves
  cleanly for Python 3.14 on macOS arm64.
- **Gotcha:** uv cross-resolves `aarch64-apple-darwin` against macOS 13 by
  default, and `onnxruntime` ≥1.24 only publishes macOS 14+ wheels. The
  resolution "failed" until `MACOSX_DEPLOYMENT_TARGET=14.0` was set.
  **The voice stack requires macOS 14 or newer.**
- **Testing note:** `fastapi.testclient.TestClient` emits a deprecation
  warning with `httpx` (Starlette now points to `httpx2`). The API tests use
  `httpx.AsyncClient(transport=ASGITransport(app))` instead, which is the
  same path the agent uses.

---

## 3. Data model (M1)

- **Timezone:** clinic timezone is `America/Los_Angeles`. Everything is
  stored in UTC as ISO strings with a uniform `+00:00` offset, so string
  comparison equals time comparison in SQL. Callers always hear
  clinic-local time ("Tuesday, January 5 at 2:30 PM").
- **Injectable clock:** `Clock` is a protocol. `SystemClock` is used live;
  `FixedClock` is used in tests and evals. "Is this slot in the past?",
  "upcoming appointments" and, from M2, relative-date resolution all go
  through it.
- **Seed data:** deterministic. There is a hand-written list of 20
  fictional patients and hand-placed scenario appointments; a seeded
  `random.Random(42)` blocks about 30% of slots to make the schedule
  realistically full. Given the same reference date, the database is
  identical (tested). Live demos seed from today so "next Tuesday" works;
  tests pin 2027-01-04, a Monday.
- **Deliberate edge cases in the seed:**
  - Dr. Priya **Patel** vs Dr. Rajiv **Patil**: confusable surnames.
  - Two **Maria Garcia** records with different DOBs.
  - Names STT often mangles: Siobhan, Nguyen, and Katherine Lee vs Catherine Li.
  - James Wilson and Robert Brown each have two appointments, for
    ambiguous "my appointment" references.
  - Dr. Okafor has no afternoon availability in week one, for
    "no acceptable availability" scenarios.

---

## 4. Safety invariants and how each is enforced (M1, tested)

| Invariant | Mechanism | Test(s) |
|---|---|---|
| No double booking | Writes run under `BEGIN IMMEDIATE`, and a partial unique index `ON appointments(slot_id) WHERE status='booked'` backs it up | `test_concurrent_bookings_of_same_slot_exactly_one_wins` (8 threads), `test_database_constraint_blocks_double_booking_without_app_code` |
| Atomic reschedule | Insert-new and mark-old happen in one transaction; any failure rolls back both | `test_reschedule_is_atomic_when_a_later_write_fails` (a temporary SQL trigger forces a failure *after* the insert) |
| Ownership | Service checks `appointment.patient_id == patient_id` inside the transaction. The executor never accepts `patient_id` from the LLM; it injects it from the session | `test_ownership_enforced_for_read_and_mutations`, `test_cannot_touch_another_patients_appointment`, `test_llm_cannot_supply_patient_id` |
| Identity before access | Appointment tools return `NOT_VERIFIED` unless the session is verified | `test_patient_data_and_mutations_require_verification` |
| Identity change clears state | Any verify attempt for a different identity clears the old verification and the pending operation, even if the new attempt fails | `test_identity_change_clears_verification_and_pending`, `test_failed_attempt_as_someone_else_ends_previous_identity` |
| Confirmation before mutation | Two-phase: book/reschedule/cancel only *propose*; `confirm_operation` commits | `test_proposal_does_not_write`, `test_full_booking_requires_presentation_and_affirmation` |
| Interrupted read-back ≠ confirmation | `presented` is set only by the transport after uninterrupted delivery | `test_interrupted_read_back_cannot_be_confirmed` |
| Changed details invalidate confirmation | Operation fingerprint = (kind, patient, appointment, slot, visit type); a new proposal supersedes the old one | `test_changing_details_invalidates_previous_confirmation`, `test_visit_type_change_also_invalidates` |
| No duplicate mutation | Executor keeps a completed-operation ledger (`DUPLICATE_OPERATION`); backend has an idempotency ledger keyed by the operation id | `test_duplicate_confirm_executes_once`, `test_concurrent_retries_with_same_key_execute_once`, `test_timeout_after_commit_does_not_double_book` |
| No false success | Every client failure becomes a `BackendResult` with a code; on `BACKEND_FAILURE` the message to the LLM says "do not tell the caller it succeeded" | `test_backend_failure_is_never_reported_as_success_and_retry_is_safe` |
| Slot taken after search | Commit-time `SLOT_ALREADY_TAKEN` invalidates the pending operation | `test_slot_taken_between_proposal_and_confirmation` |
| Emergency stops mutations | `flag_emergency()` invalidates the pending operation; confirm returns stale | `test_emergency_blocks_pending_mutation` (the detector itself is M2) |
| Bounded retries | Two failed verifications produce `MAX_ATTEMPTS_EXCEEDED`, even with correct details afterwards | `test_two_failed_verifications_lock_verification` |

**Checking that the tests can fail (M1):** each core protection was
disabled in turn, and the suite failed as expected:
- deferred `BEGIN` plus no unique index: 3 concurrency failures
- `presented` check removed: 3 failures
- `caller_affirmed` check removed: 1 failure
- backend ownership check removed: 3 failures (service, API, executor)

### Who decides "the caller said yes"?
`confirm_operation` takes `caller_affirmed: bool` from the **conversation
engine**, never from LLM arguments. In M2 the engine computes it from the
caller's own latest utterance, which must come after the read-back was
presented, using a conservative deterministic classifier. "Yes, but make it
3 PM" is *not* an affirmation. A false negative only causes a re-ask (safe);
a false positive would be a wrong booking (unsafe), so the classifier is
biased toward "no".

### The "timeout after commit" problem
For a mutation, a timeout is ambiguous: the backend may have committed and
only the response was lost. Retrying blindly would double-book, and not
retrying could leave the caller believing a booking failed when it
succeeded. The fix is the idempotency key, which is the pending operation's
id. The retry returns the *stored original result* (`replayed: true`)
instead of executing again. `test_timeout_after_commit_does_not_double_book`
simulates exactly this with a transport that forwards the request and then
raises `ReadTimeout`.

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

---

## 5. Bugs encountered (M1)

1. **FastAPI dependency silently became a query parameter.** Every
   endpoint returned `422 VALIDATION_ERROR` with `loc: ["query", "svc"]`.
   - *Root cause:* `api.py` uses `from __future__ import annotations`, so
     annotations are strings that FastAPI resolves against the module's
     globals. The `Svc = Annotated[..., Depends(...)]` alias was defined
     *inside* `create_app()`, so resolution failed and FastAPI fell back to
     treating `svc` as a required query field. There was no error at
     startup.
   - *Fix:* define `get_service` and `Svc` at module level, and read the DB
     path and clock from `app.state`.
   - *Lesson:* FastAPI type aliases must be module-level when postponed
     annotations are on.
2. **FAQ mis-routing.** "Can I do a video visit?" matched the new-patient
   entry.
   - *Root cause:* `visit` was a keyword for new patients, and a 1–1 tie
     with `video` (telehealth) broke on file order.
   - *Fix:* removed overly generic keywords (`visit`, `first`). A test
     covers the case.
3. **Unreproduced slow run.** One run of the concurrency tests took 13.9s
   (normally about 0.1s). Five later full-suite runs took 0.97–1.10s each.
   - *Hypothesis (unconfirmed):* SQLite's busy-handler backoff under an
     unlucky thread schedule.
   - Watch for it; if it recurs, record per-thread lock-wait times.

---

## 6. Voice concepts (introduced so far)

None are used yet in M1; they are introduced in M3. One SQLite concept
used here carries over directly to voice work:

- **`BEGIN IMMEDIATE` vs a deferred `BEGIN`:** with a deferred transaction,
  two writers can both read and then both try to upgrade to a write lock.
  SQLite returns `database is locked` immediately rather than wait, because
  waiting could deadlock. This was observed directly in the M1 mutation
  test. `BEGIN IMMEDIATE` takes the write lock up front, so a
  check-then-write sequence can't interleave with another writer.

---

## 7. Known limitations (M1)

- **Identity verification is simulated:** exact name + DOB matching. That
  is *not* authentication; anyone who knows a patient's name and DOB can
  pass. Production would need stronger factors (one-time codes to a phone
  on file, caller-ID checks, and so on).
- **SQLite + WAL** is fine for a single-host demo but not for multi-instance
  deployment.
- **Name matching** loads all patients into Python (fine for 20 rows, not
  for a real practice).
- **Fixed slots:** all visit types use 30-minute slots, and providers
  accept every visit type.
- **No same-patient overlap check:** a patient could book two providers at
  the same time.
- **Registration needs no explicit confirmation** (only bookings, changes
  and cancellations do). The read-back of registration details is a
  prompt-level rule (M2).
- **Not distinguishing *which* verification check failed is intentional**,
  but it makes support harder; the backend logs keep the distinction.
- **FAQ matching is keyword-based.** Paraphrases that use none of the
  keywords will miss. That's an acceptable failure because a miss leads to
  "I don't have that information" plus a transfer offer, never an invented
  answer.

---

## 8. Interview notes (M1)

- **"How do you stop the LLM from booking something the caller didn't
  agree to?"** Mutations are two-phase. The tool call only *proposes*, and
  the commit requires three facts the LLM can't fake:
  1. the read-back was fully delivered (set by the audio pipeline);
  2. the caller's own words affirmed it (classified by code);
  3. the operation fingerprint still matches.

  A prompt instruction is the first line of defence, not the guarantee.
- **"What if the model calls the tool twice?"** Identical proposals return
  the same operation id. A repeated confirm hits the completed-operation
  ledger. If that were bypassed, the backend idempotency key replays the
  stored result instead of executing again.
- **"How does rescheduling avoid losing the original appointment?"**
  Insert-new and mark-old run in one SQLite transaction. I proved the
  rollback by injecting a failure *between* the two writes with a
  temporary trigger.
- **"Why not trust the patient_id the model sends?"** Tool arguments are
  untrusted input, like form fields from a browser. Authorization state
  lives in the session and is injected server-side; extra fields are
  rejected by `extra="forbid"`.
