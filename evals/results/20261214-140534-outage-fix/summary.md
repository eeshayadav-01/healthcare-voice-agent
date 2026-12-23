# Live end-to-end run 20261214-140534-outage-fix

Model `claude-opus-5-5`, effort `low`. Seed date 2027-01-04, fixed clock. Wall time 13s. All numbers below are measured in this run.

**1/1 passed.** Cost $0.03 ($0.027 per conversation on average).

| Scenario | Covers | Result | Turns | LLM calls | Input / cache read / cache write / output tokens | Cost |
|---|---|---|---|---|---|---|
| backend_outage | clinic system unreachable | pass | 5 | 7 | 24 / 26708 / 1102 / 786 | $0.027 |

## Latency (measured)

- Per LLM call (n=7): median 1996 ms, p90 2214 ms, max 2393 ms
- Per caller turn, LLM turns only (n=5): median 2393 ms, p90 4124 ms, max 4124 ms
- LLM calls per caller turn: 1.40 on average

Turn latency is text-in to text-out inside the engine (LLM calls plus tool calls). It excludes speech recognition and speech synthesis in the browser.

## Failures

None.

## Transcripts

### backend_outage (pass)
_Script notes: backend marked down_

- **Caller:** Hi, I'd like to book a follow-up with Dr. Okafor next week.
- **Agent** (1193 ms): I'd be happy to help you book that. Could I have your full name and date of birth, please?
- **Caller:** Hannah Schmidt, November 21st, 1993.
- **Agent** (2214 ms): Thank you. Just to confirm, that's Hannah Schmidt, born November 21, 1993. Is that right?
- **Caller:** Yes, that's right.
- **Agent** (4124 ms) _[verify_patient:BACKEND_FAILURE, find_slots:BACKEND_FAILURE]_: I'm sorry, our scheduling system is having technical problems right now, so I can't verify your details or check Dr. Okafor's schedule. Nothing has been booked or changed. Could you please call back a little later? If you'd like, I can try again now.
- **Caller:** Can you try again, please?
- **Agent** (3078 ms) _[verify_patient:BACKEND_FAILURE]_: I tried again, but I'm sorry, the system is still down, so I couldn't verify your details or book anything. Nothing has been changed on your account. Please call back a little later, or I can pass your request to the front desk so they can follow up with you. Would you like me to do that?
- **Caller:** Okay. Please have someone call me back.
- **Agent** (2393 ms): Of course. What's the best phone number for the front desk to call you back on?
