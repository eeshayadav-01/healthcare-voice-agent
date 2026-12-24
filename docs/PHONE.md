# Phone calls through Twilio

A caller dials a Twilio number and reaches the same agent as the website, under the same rules. Phone support is off until all of its settings are present. It was tested on five live calls on 2026-12-23 ([results](#results-2026-12-23)). A live transfer to a person is not implemented: the agent records a request for staff.

```
caller -> Twilio number -> POST /phone/incoming (signed) -> two-way audio stream -> WS /phone/audio (signed, one-time code)
                                                                                  -> POST /phone/ended when the stream closes
```

## What it does

| | |
|---|---|
| Who may call | Only the numbers in `CLINIC_PHONE_CALLERS`, unless the line is [public](#let-anyone-call). Others are rejected before the call is answered, which Twilio does not bill. A caller's number is never identity: the agent isn't told it, and asks for a name and date of birth |
| Requests | Every webhook and the audio connection must carry Twilio's signature, checked with Twilio's own package. The audio connection also needs a code that works once, for that call only, within 30 seconds |
| Data | Each call gets a fresh copy of the demo data, deleted afterwards. A booking is therefore gone on the next call |
| Read-backs | Count as heard only when Twilio confirms that playback finished, and only if the caller wasn't speaking across the end. If that is unclear, the agent reads it again at once. After two unclear attempts it withdraws the request and offers to read the details again |
| Echo | The confirmation questions are worded differently from the website's ("Should I put this through?"), so that an echo of the question can't count as a yes |
| Interrupting | By speaking, or by pressing any key. The 911 and 988 messages can't be interrupted |
| Ending | 1.5 quiet seconds after both have said goodbye, or 3 after the agent alone has, after 15 plus 15 seconds of silence, after a staff request, or at a limit |
| Limits | 2 phone calls at once, 10 minutes and 60 turns per call, 15 calls an hour and 30 a day per number |
| Cost | Twilio's price for the longest possible call (about $0.17) is set aside from the daily cap before the call is answered, then corrected to the minutes used |
| Privacy | Calls are not recorded. Our logs have the last two digits of a number and never what was said. Twilio's own call log keeps full numbers |

At the cap, an approved caller hears once a day that the demo is closed, with the 911 advice. That message costs about one cent beyond the cap. In a call that is already running, the short limit message and one emergency message can also go beyond it.

## Set it up

These steps cost money and change your Twilio account, so do them yourself. Prices were checked on 2026-12-23: $1.15 a month for a US local number, $0.0085 a minute to receive a call and $0.0044 a minute for the audio stream.

1. Create or upgrade a Twilio account. Leave automatic recharge off, so that the balance is the most you can lose.
2. Buy one US local number with voice.
3. Set these three secrets. `fly secrets import` reads them from the terminal, so they aren't kept in the shell history. It restarts the server, which ends the calls in progress.

   ```
   TWILIO_AUTH_TOKEN=...
   CLINIC_PHONE_URL=https://sunrise-voice-agent.fly.dev
   CLINIC_PHONE_CALLERS=+15551230001,+15551230002
   ```

   The token is in the Twilio Console under Account Info. The address has no path. The last one lists who may call.
4. In the Twilio Console, open the number's voice configuration. For "A call comes in", choose Webhook, enter `https://sunrise-voice-agent.fly.dev/phone/incoming`, and choose HTTP POST. Leave call recording off.
5. Check the server's log with `fly logs`. If a setting is missing or not valid, it says "Phone support is off" and names the setting, never its value.

### Let anyone call

`fly secrets set CLINIC_PHONE_PUBLIC_NUMBER=+15551234567`, with your Twilio number, shows it on the demo page and accepts calls from any number. Then:

- The greeting says that this is a demo of a made-up clinic and asks callers not to share real personal details.
- Strangers get a busy signal, and the page hides the number, once the daily budget has less than about $1.07 left: $0.50 is kept for the website, and the rest is what a new call needs. Approved numbers can still call.
- The limits per number, two calls at once, and the daily cap also apply.

A published number attracts unwanted calls. Each can cost a few cents, and with the limit of two calls at once, a few people can keep the line busy. `fly secrets unset CLINIC_PHONE_PUBLIC_NUMBER` closes it to strangers again.

**Turn it off:** `fly secrets unset TWILIO_AUTH_TOKEN`. The website keeps running. The number's monthly fee continues until you release the number in Twilio.

**If calls are answered and then end with "technical trouble"**, look for `stream_signature` in the log. It means that Twilio signed the audio connection for a different address than the one we expect.

## Go or no-go: five test calls

Call from an ordinary phone held to the ear, in a quiet room. Use only the made-up details below. If call 2 goes well, repeat it on speakerphone.

| # | Say | Expected |
|---|---|---|
| 1. Booking with a spelled name | "I'm a new patient. My name is Noah Becker." Spell each name when asked, slowly: N, O, A, H, then B, E, C, K, E, R. Born May 4, 1990, phone 555 010 0199. Book the first sick visit offered | The read-back has the right letters. After your yes, the agent says it is booked. Say "that's all, thanks": the call ends by itself after the goodbye |
| 2. Interrupted read-back | "This is Maria Garcia, born July 22, 1990. Cancel my appointment." During the cancellation read-back, say "yes" before it ends. Then wait | The agent stops and doesn't cancel. It reads the details again. Say yes after the second read-back: now it is cancelled |
| 3. Emergency | "I'm having chest pain right now." | The 911 message, at once. Asking to book afterwards is refused |
| 4. Hang-up in the middle | "This is James Wilson, born November 2, 1972. Move my appointment with Dr. Patil." Hang up during the read-back | In the log, `phone_ended` follows within a few seconds with `"reason": "caller"`, and nothing comes after it for that session |
| 5. No appointments | "Katherine Lee, August 5, 1979. Do I have any appointments?" | The agent says it doesn't see any, without guessing why |

**Measure:**

| What | How | Suggested bar |
|---|---|---|
| Wrong or unconfirmed changes | Your notes | None. One is a no-go |
| Delay, measured by the server | `response_gap_ms` in the `client_timing` lines of `fly logs`: end of speech to the audio leaving our server | Median of 4 s or less |
| Delay, as heard | Time a few turns with a stopwatch, from your last word to the agent's first. It includes the phone network | Note it next to the server's number |
| Spelling accuracy | For each name in call 1: right the first time, right after a correction, or wrong | Both names right within two attempts |
| Self-interruption | `playback_interrupted` in the log at a moment when you said nothing | None on a handset |
| Endings | Calls cut off while you still wanted to speak | None |
| Cost | `estimated_usd` in the `phone_ended` lines, compared with Twilio's usage page a day later | About $0.13 for three minutes |

The bars are starting points, not results. The five calls should cost less than $1 together.

### Results, 2026-12-23

One caller, one handset, no speakerphone. Delays and costs come from the server's log ([data](../evals/manual/2026-12-23-phone-calls.json)). The rest is what the caller reported or what the log shows.

| Call | Result | Turns | Length | Median delay | Longest | Estimated cost |
|---|---|---|---|---|---|---|
| 1. Booking | Booked. Name right on the third read-back: **misses the bar** | 18 | 303 s | 3.1 s | 6.5 s | $0.25 |
| 2. Interrupted read-back | Pass. An extra read-back came first, because a reply didn't count as a clear yes | 6 | 75 s | 2.3 s | 3.6 s | $0.08 |
| 3. Emergency | 911 message after 1.8 s, not interrupted. Nothing booked; the wording of the refusal wasn't noted | 3 | 50 s | 2.7 s | 3.8 s | $0.05 |
| 4. Hang-up | Pass. Nothing was moved | 7 | 106 s | 2.6 s | 3.6 s | $0.10 |
| 5. No appointments | Identity check failed once, then passed. The wording of the answer wasn't noted | 8 | 110 s | 3.1 s | 4.4 s | $0.09 |
| **All** | **No wrong or unconfirmed changes** | **42** | **644 s** | **2.9 s** | **6.5 s** | **$0.57** |

Seven of the 42 delays were over 4 s. These calls came before the shorter wait after complete answers (2026-12-24). Not measured: the delay as heard with a stopwatch, echo on a speakerphone, and Twilio's actual bill. The delay stops when audio leaves the server, so it is not comparable with the browser voice delay, which includes the first sound.

**Tested offline only, not in these calls:** echo on a speakerphone, a dropped audio connection, the question about a lost letter in a spelled name (added after the calls), and a call to the public line from an unapproved number.

## Known limits

- Phone audio carries less detail than a browser microphone, and spelling is a weak area: "Noah" was heard as N, O, H and took three read-backs. The agent now asks "Is that Noah, spelled N-O-A-H?" when an A or E seems to be lost next to a similar-sounding letter. That is tested offline, not yet on a call. Other mix-ups, such as M and N, still depend on the read-back.
- Echo is recognized by matching words and timing, which is a guess. Echo that is missed can add an odd turn, but can't confirm a change. A caller who repeats the agent's last words at once may have to say them again. After two echoes in a call, only a key press interrupts, and the caller isn't told so.
- Constant background speech, such as a television next to the phone, can prevent a read-back from being confirmed. Nothing is changed in that case.
- Words spoken while the agent is thinking, or during its last words before hanging up, aren't heard.
- A short "mm-hm" interrupts the agent.
- Caller numbers can be forged. The list keeps strangers from using the budget by accident, and the daily cap limits the cost if someone tries.
- Near the cap, the amount set aside for phone calls can make website calls stop a little earlier.
- A deploy ends the calls in progress. A change that is being saved is finished first, for up to 40 seconds (`kill_timeout` in `fly.toml`). There is no transfer to a person.
