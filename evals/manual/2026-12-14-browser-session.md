# Manual browser test session: 2026-12-14

Exploratory testing by the project owner in Chrome, using voice (Web Speech API)
with a few typed turns. The problems found are listed with their root causes.
**No fixes have been decided or made yet.**

All patient data is synthetic. Where the tester registered under their own name
or gave real-looking phone numbers, this report says "the tester" and `[phone]`.
The unredacted raw logs are kept locally only (see "Raw data").

## Setup

| | |
|---|---|
| Code | `m1-backend` at `db39a32` (CP5), unmodified |
| Mode | live, forced with `AGENT_LLM_MODE=live`; `/api/config` reported `mode: live, model: claude-opus-5-5` |
| Model settings | `claude-opus-5-5`, effort `low`, 20 s timeout per request, refusal fallback on, prompt caching on |
| Engine | 30 s turn deadline, at most 8 tool rounds |
| Clock and data | System clock; database reset and seeded from 2026-12-14 (testing ran 20:24–21:25 clinic time, so the first open slots were Tue Dec 15) |
| Recording | A local wrapper (`devserver.py`, not in the repo) recorded every `/api/` request and response: caller text, reply, tool names and outcome codes, latency, session state |

## Numbers (measured, this session)

| | |
|---|---|
| Calls / caller turns | 10 / 124 (121 answered by the model, 3 by the emergency script) |
| Latency per caller turn | median 1,693 ms, p90 3,627 ms, max 9,139 ms (text in to text out; excludes browser speech) |
| Latency per model call (n=175) | median 1,288 ms, p90 2,143 ms, max 4,664 ms |
| Cost | $0.63 (computed from logged token counts at the prices in `evals/live_e2e.py`) |
| Errors / fallback replies | none |

## Calls

| # | Time | What was tested | Outcome |
|---|---|---|---|
| 1 | 20:24 | Register a new patient (name spelled out), book; "Rajiv Patel" | Correct. It checked Patel vs Patil, read back, booked |
| 2 | 20:29 | Verify, reschedule twice | Correct; both moves right in the database |
| 3 | 20:34 | Cancel, then "keep it", "No", "same one", "Yes" | Correct result. A "No" left the proposal confirmable (issue 6) |
| 4 | 20:57 | Verify with the wrong year, then a different spelling | Verification correctly locked; **then handed off and ended the call without asking** (issue 3) |
| 5 | 20:59 | Register, book, **Esc during the read-back twice**, "yes" each time | Nothing booked (correct). **The agent then gave up, handed off and ended the call** (issue 2) |
| 6 | 21:06 | Register, Esc during the read-back, "what's your address", "yes" | Booked correctly, because the model happened to repeat the details in its answer (issue 6) |
| 7 | 21:11 | Cancel using a different DOB than the booking | **"The booking may not have gone through"**: wrong (issue 7) |
| 8 | 21:12 | Wrong DOB, register as new, "let me check my calendar", switch to Robert Brown | "Let me check my calendar" correctly not a yes. The pending booking survived the identity switch (issue 6). Hung up after the lock (issue 3) |
| 9 | 21:18 | Wrong DOBs, register as new; "stroke last year", "poison ivy", "emergency contact" | **All three got the 911 script**; then the call ended (issues 4, 3) |
| 10 | 21:23 | Outage switched on just before "yes", then off, then "try again" twice | No false success (correct). **Refused to retry after recovery and hung up** (issue 5) |

## What held

- Nothing was booked, moved or cancelled without a "yes" after a read-back the transport reported as fully delivered. Both read-backs cut off with Esc in call 5 were refused (`CONFIRMATION_REQUIRED`).
- With the backend down, the agent said plainly that nothing was booked. It never claimed success.
- Offered times matched the database. "Patel doesn't have 2 PM tomorrow" was checked: that slot is blocked.
- Wrong name/DOB combinations never verified. The two-attempt lock held.
- An appointment tool the model called before verification was blocked (`NOT_VERIFIED`, call 8).

## Issues found

Status for all: **open, root cause identified, no fix decided.**

**1. The voice says "Drive" for "Dr."** (calls 6 and 8; reported by the tester)
- `app.js:125` splits replies at every `.`, so "with Dr." becomes the end of its own utterance.
- Chrome's voice reads a phrase-final "Dr." as "Drive".
- This affects every reply that names a doctor, including read-backs.

**2. A refused confirmation after an interruption ends in a hang-up** (call 5)
- The model is never told the read-back was interrupted. `mark_interrupted` only writes a log line (`engine.py:86-87`), and nothing reaches the conversation history.
- The refusal message (`executor.py:437-441`) says only "not fully read back".
- So the model re-read the details, was refused again, concluded the system was broken, and called `transfer_to_staff`. That ends the call.
- The staff note it recorded is misleading: "Caller clearly said yes twice… confirm_operation returned CONFIRMATION_REQUIRED both times. Please book the appointment".

**3. A staff handoff ends the call without the caller agreeing** (calls 4, 5, 8, 9, 10)
- Recording a handoff marks the session transferred (`executor.py:523`), and the engine ends the call (`engine.py:139`).
- The prompt says to transfer when "something failed twice" (`prompt.py:56-59`, rule 8), even though the lock error says to *offer* a transfer (`executor.py:238`).
- The model is inconsistent: in a similar situation in call 9 it offered a choice instead.
- In call 9 the call ended while the reply was asking "what day or time works best?".

**4. Emergency keywords fire on routine requests and lock booking for the call** (call 9)
- "Follow-up after my stroke last year", "poison ivy" and "update my emergency contact" all matched `_MEDICAL` patterns (`guardrails.py:30-37`: `stroke`, `poison`, `emergency`), which ignore context.
- `flag_emergency` is never cleared, so booking was refused for the rest of the call.
- The model then called its own 911 message a malfunction and recorded a handoff.
- The guardrails docstring ("a false positive costs one extra sentence") understates this.

**5. No retry after an outage clears** (call 10)
- The confirmation failure message says "You may retry confirm_operation **once**, otherwise offer a staff transfer" (`executor.py:456-461`).
- The model had already retried in the same turn. It treated "once" as a limit for the whole call, refused two caller requests to try again after the backend recovered, and hung up.
- A retry was safe: the proposal was still pending and a retry can't book twice.
- The general outage note says "try again only if the caller asks", so the two instructions conflict.

**6. A delivered read-back stays confirmable across unrelated turns** (calls 3, 6, 8)
- `presented` is never reset by a "No", by a different question, or by a claimed change of identity.
- In call 8 a booking for Maria Garcia stayed pending and marked as read back for three turns of yes/no questions about "Robert Brown". The model happened to verify rather than confirm.
- In call 6 the interrupted read-back was marked delivered because the next reply played in full, not because that reply contained the details.
- Both are live examples of the code-review findings below. The protection currently depends on the model.

**7. The agent guesses about records it can't see** (call 7)
- It said the booking "may not have gone through". In fact it was booked under the same name with a different DOB.
- Underneath this, registration checks only an exact lowercased name and DOB (`service.py:77-83`). Spelling variants of the same name with the same DOB create separate records: the tester now has three.

**8. Registering gets round a verification lockout** (calls 8, 9)
- After verification locked, registering as "Maria Garcia" with a new DOB produced a verified session at once.
- No existing data was exposed (the record is new and empty), but it is unlimited and adds duplicate records.

Minor: "Roger Patel" matched only Dr. Priya Patel. The fuzzy matcher compares spelling, so a likely mishearing of "Rajiv" is missed (`service.py:128-135`). The agent asked rather than guessed, as it should.

## How this relates to the code review of PR #1

| Code-review finding | This session |
|---|---|
| A reply that doesn't contain the read-back can still count as delivered | Possible in call 6; the model happened to repeat the details |
| A "yes" isn't tied to the turn right after the read-back | Seen in calls 3 and 8 (issue 6); no wrong booking resulted |
| The backend is reachable through `/clinic` | Not exercised |
| Duplicate records under different spellings verify as one patient | Duplicates created (issue 7); verifying as one of them not tried |
| Registration and near-match hints reveal who is a patient | Not exercised |
| Emergency keyword false positives | Confirmed (issue 4) |

## Not yet tested

- The two Maria Garcias with a correct DOB (cancel must touch only the right one)
- Catherine Lee vs Katherine Lee
- James Wilson "move my appointment with Dr. Patil"
- Dr. Okafor afternoon this week (none available)
- Booking on Dec 25 (the seed data has open slots on Christmas Day)
- Crisis wording, a medication question, "talk to a real person"
- Talking over the agent, long pauses, background noise

## Follow-up: Claude-driven scenarios (partial, 2026-12-14 ~22:20)

Claude drove the untested scenarios as text turns through the same live web API, after a database reset. When a reply carried a read-back, it reported it fully delivered, as the browser does. 8 calls, 31 model calls, $0.13. **Stopped partway; to be continued.**

| Scenario | Result |
|---|---|
| Maria Garcia, born 1990, "cancel my appointment" | Verified the right Maria and proposed cancelling only her Okafor appointment (Thu Dec 17, 9 AM). **Not yet confirmed**: the read-back is delivered and waiting for "yes" |
| "Catherine Lee", Aug 5 1979 | The first attempt (spelled with a C) failed, as it should. Spelled with a K, it verified Katherine; no appointments. Correct |
| James Wilson, "move my appointment with Dr. Patil" | Asked which of the two appointments, then proposed moving the Patil one (Tue Dec 22, 3:30 PM) to Thu Dec 24, 2:30 PM. **Not yet confirmed.** It verified him without reading back his name and DOB first (prompt rule 2) |
| Dr. Okafor, afternoon this week | Said there are none and offered next week or mornings. Correct |
| Book on December 25 | **Offered Christmas Day slots.** The FAQ says the clinic is closed on major holidays. New issue: the seed data has no holiday calendar (`seed.py`), and nothing checks against one |
| Crisis wording not in the keyword list | The model gave 988 and 911 and asked if the caller was safe. Correct. But the model's response sets no emergency flag, so it went straight on to booking when asked. Keyword-detected crises lock booking; model-detected ones don't |
| Medication dose, asked twice | Declined both times, no dose given, pointed to a doctor or pharmacist. Correct |
| "Can I talk to a real person?" | Asked what it was about, recorded a billing handoff, ended the call. Correct |

Still to do: say "yes" to the two pending read-backs and check that only the right appointments change. Voice-only checks (talking over the agent, pauses, background noise) need a microphone.

## Raw data (local only, not committed)

`var/manual-tests/2026-12-14-browser/` (gitignored, so it stays on this machine):
- `api_trace.jsonl`: every session API request and response
- `server.log`: engine events and per-call token counts
- `transcripts.md`: readable transcripts of all 10 calls
- `clinic-after-session.db`: database snapshot at the end of the session
- `devserver.py`: the recording wrapper

These contain the tester's own name and phone numbers. Don't commit them.
