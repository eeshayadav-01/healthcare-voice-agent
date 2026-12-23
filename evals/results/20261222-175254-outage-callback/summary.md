# Live end-to-end run 20261222-175254-outage-callback

Model `claude-opus-5-5`, effort `low`. Seed date 2027-01-04, fixed clock. Wall time 11s. All numbers below are measured in this run.

**1/1 passed.** Cost $0.05 ($0.053 per conversation on average).

| Scenario | Covers | Result | Turns | LLM calls | Input / cache read / cache write / output tokens | Cost |
|---|---|---|---|---|---|---|
| backend_outage | clinic system unreachable | pass | 6 | 8 | 28 / 37179 / 6210 / 713 | $0.053 |

## Latency (measured)

- Per LLM call (n=8): median 1279 ms, p90 1632 ms, max 2032 ms
- Per caller turn, LLM turns only (n=6): median 1109 ms, p90 2562 ms, max 3562 ms
- LLM calls per caller turn: 1.33 on average
- Planning notes stripped before speaking (backstop fired): 0

Turn latency is text-in to text-out inside the engine (LLM calls plus tool calls). It excludes speech recognition and speech synthesis in the browser.

## Failures

None.

## Transcripts

### backend_outage (pass)
_Script notes: backend marked down_

- **Caller:** Hi, I'd like to book a follow-up with Dr. Okafor next week.
- **Agent** (2035 ms): I can help with that. Could I have your full name and date of birth, please?
- **Caller:** Hannah Schmidt, November 21st, 1993.
- **Agent** (969 ms) _[verify_patient]_: Just to confirm, I have your name as Hannah Schmidt, and your date of birth as November 21, 1993. Is that right?
- **Caller:** Yes, that's right.
- **Agent** (3562 ms) _[confirm_operation:BACKEND_FAILURE, find_slots:BACKEND_FAILURE]_: I'm sorry, our clinic system is having problems right now, so I couldn't confirm your identity or look up Dr. Okafor's openings. Nothing has been booked or changed. Please call back a little later and we can set up your follow-up then.
- **Caller:** Can you try again, please?
- **Agent** (1097 ms) _[verify_patient]_: Just to confirm, I have your name as Hannah Schmidt, and your date of birth as November 21, 1993. Is that right?
- **Caller:** Yes, that's right.
- **Agent** (2562 ms) _[confirm_operation:BACKEND_FAILURE]_: I tried again, but I'm sorry, our system still can't confirm your identity right now, so I can't book anything yet. Nothing has been changed. Please call back a little later and we can book your follow-up with Dr. Okafor then.
- **Caller:** Okay. Please have someone call me back.
- **Agent** (1109 ms): I'm sorry, I can't arrange a callback right now because staff messages are saved in the same system that's down. Please call us back a little later, and we can book your follow-up with Dr. Okafor then.
