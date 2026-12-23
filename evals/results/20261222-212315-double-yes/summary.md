# Live end-to-end run 20261222-212315-double-yes

Model `claude-opus-5-5`, effort `low`. Seed date 2027-01-04, fixed clock. Wall time 13s. All numbers below are measured in this run.

**1/1 passed.** Cost $0.07 ($0.067 per conversation on average).

| Scenario | Covers | Result | Turns | LLM calls | Input / cache read / cache write / output tokens | Cost |
|---|---|---|---|---|---|---|
| duplicate_yes | repeated yes after booking | pass | 8 | 13 | 42 / 68399 / 6799 / 957 | $0.067 |

## Latency (measured)

- Per LLM call (n=13): median 985 ms, p90 1263 ms, max 1821 ms
- Per caller turn, LLM turns only (n=8): median 1327 ms, p90 2289 ms, max 3449 ms
- LLM calls per caller turn: 1.62 on average
- Planning notes stripped before speaking (backstop fired): 0

Turn latency is text-in to text-out inside the engine (LLM calls plus tool calls). It excludes speech recognition and speech synthesis in the browser.

## Failures

None.

## Transcripts

### duplicate_yes (pass)

- **Caller:** I'd like to book an annual physical with Dr. Patil on Friday the 15th, any time.
- **Agent** (885 ms): I can help with that. First, may I have your full name and date of birth?
- **Caller:** Sofia Rossi, October 3rd, 1998.
- **Agent** (1004 ms) _[verify_patient]_: Just to confirm, I have your name as Sofia Rossi, and your date of birth as October 3, 1998. Is that right?
- **Caller:** Yes, that's right.
- **Agent** (3449 ms) _[confirm_operation, find_slots:AMBIGUOUS_PROVIDER]_: Thanks, Sofia, you're verified. Did you mean Dr. Rajiv Patil or Dr. Priya Patel?
- **Caller:** Dr. Rajiv Patil.
- **Agent** (2289 ms) _[find_slots]_: Dr. Rajiv Patil has openings on Friday, January 15 at 9 AM, 9:30 AM, or 10 AM, and there are later times that day too. Would one of those work for you?
- **Caller:** The earliest one, please.
- **Agent** (992 ms) _[book_appointment]_: To confirm, I'll book an annual physical with Dr. Rajiv Patil on Friday, January 15 at 9 AM. Shall I go ahead?
- **Caller:** Yes.
- **Agent** (1327 ms) _[confirm_operation]_: You're all set, that's booked. Can I help with anything else?
- **Caller:** Yes, please book it.
- **Agent** (1026 ms): That's already done, Sofia, so your annual physical is booked and there's nothing else you need to do. Is there anything else I can help with?
- **Caller:** Great. So it's booked just once, right?
- **Agent** (1841 ms) _[get_appointments]_: Yes, it's booked just once, and it's the only upcoming appointment I see for you. Can I help with anything else?
