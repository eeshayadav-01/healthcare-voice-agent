# Building a voice agent that waits for a real yes

An AI receptionist for a fictional clinic. It books, moves and cancels appointments by voice, and nothing changes until the caller agrees to exactly what will happen.

Eesha Bandaru, December 2026

## The one-minute version

- **The problem:** A language model is good at conversation, but it can't guarantee anything. A booking system has to.
- **What I built:** A voice receptionist you can call from the browser. Claude runs the conversation. Deepgram does the listening and speaking. My code decides what is allowed.
- **The key decision:** The model can only propose a change. The app reads the details back, and only a plain yes in the caller's very next turn commits it.
- **The hardest bug:** A yes could have confirmed the wrong question, and nothing had gone visibly wrong yet.
- **The result:** 18 of 19 live text calls passed. The miss was a gap in my test script. By voice, the median delay was 3.7 s over 16 turns, which still feels slow.
- **What it isn't:** A medical product. All patients are made up, and it isn't HIPAA compliant.

## 1. Problem and motivation

Calling a clinic to move an appointment is a simple task, but the details matter. Who is calling? Which appointment? Did they really agree to the new time?

A language model handles the conversation part well. It copes with "actually, could we do Thursday instead?" far better than a phone menu. But it can also call a tool too early, misread a yes, or say something is booked when it isn't. In a chat that's annoying. In a clinic, someone misses an appointment.

So the question behind this project was: how do you let a model run the call without trusting it with the outcome?

## 2. Scope and requirements

The agent can:

- check who is calling, or register a new patient;
- book, move and cancel appointments;
- answer questions about the clinic from a fixed list of facts;
- pass a request to staff;
- give the 911 or 988 advice in an emergency.

It has to follow these rules:

- No change without a clear yes to the exact details.
- No access to appointments before an identity check.
- No double bookings.
- Never say something happened if it didn't.
- No medical advice.

Real patient data, real authentication and phone lines were out of scope. The clinic system behind the agent is a mock that I wrote.

## 3. System architecture

One caller turn goes through these steps:

1. The browser sends audio through my server to Deepgram, which returns text.
2. Code checks the text for emergency words, and for a plain yes if a change is waiting.
3. Claude answers or asks for a tool.
4. The tool executor checks the request: is the caller verified, is the slot free, has this been confirmed?
5. The clinic system makes the change inside a database transaction.
6. The reply goes back to the browser as speech.

There are two layers of protection, on purpose. The conversation layer knows who is calling and what they agreed to. The database layer protects the records whatever the agent does. For example, a unique index allows one active booking per slot, even if my own code has a bug.

The [Architecture page](../src/clinic_agent/web/pages/architecture.html) has the diagram and a card for each part.

## 4. Decisions and alternatives

I keep [twelve decision records](adr/README.md). These four shaped the project most.

| Decision | Alternative | What it costs |
|---|---|---|
| [The model proposes, code commits](adr/0001-two-step-changes.md) | Trust the prompt | An unusual yes means hearing the question again |
| [Talk to the clinic over HTTP](adr/0002-backend-over-http.md), even in one process | Call the code directly | A little more code, and one timeout bug |
| [My own tool loop](adr/0003-own-tool-loop.md) | The SDK's tool runner | I own every failure path |
| [Chrome's speech first](adr/0005-browser-speech-first.md), Deepgram later | A full streaming pipeline | No interrupting by voice, no phone line |

Each record says whether I wrote the reason down at the time or only in hindsight.

## 5. Voice engineering

The first version used the speech built into Chrome. It needed no extra accounts and had few moving parts. Then real use showed the limits: the voice was robotic, and a lone "no" sometimes returned nothing at all. I moved to Deepgram, Flux for listening and Aura-2 for speaking. The conversation engine only handles text, so it didn't have to change for that.

Three things needed the most care:

- **Knowing when someone has finished.** Flux is quick, but it can end a turn at a comma. "Yes... but not Tuesday" first arrived as "yes". So the server waits 0.9 s in case the caller goes on, 1.2 s after a yes to a read-back, and 3 s in the middle of a phone number or a spelling.
- **Very short words.** In tests with synthetic voices, Flux lost 11 of 48 lone yes or no clips after pure silence. With faint noise added it lost 0 of 96, so the page adds faint noise.
- **Knowing what was heard.** A read-back only counts if its last sound has played. If the caller interrupts, the change is cancelled.

The microphone is off while the agent talks. That avoids echo, but callers have to interrupt with a button or the Esc key.

## 6. Agent and tool calling

The model is Claude Opus 5.5 at low effort, because every second of thinking is silence on the call. I wrote the tool loop myself. It has to stop the model when a read-back is needed, limit a turn to 8 rounds of tool calls and 30 seconds, and take over when something fails.

The model's tool requests are treated like form input from a stranger. It can't send a patient id, because the session supplies that. Extra fields are rejected. The tool descriptions are generated from the same classes that check the input, so the two can't drift apart.

When a change is proposed, the model's turn ends. The question the caller hears is written by the app from checked data:

> To confirm, I'll book a follow-up visit with Dr. James Okafor on Monday, January 11 at 8 AM. Shall I go ahead?

## 7. Safety and identity

- **Emergencies** are checked in code before the model runs. A match gets a fixed 911 or 988 script, and scheduling is locked for the rest of the call. The model can also report an emergency that the word list misses.
- **Identity** is a name and a date of birth, read back before the lookup. Two failed checks lock it. Every failure sounds the same, so the agent doesn't reveal who is a patient.
- **Medical advice** is refused by a prompt rule. That is weaker than code, and I say so.
- **Logs** hold tool names, timings and result codes. They don't hold what the caller said.

A name and a date of birth are not real authentication. A real clinic would need something stronger, such as a code sent to the phone number on file.

## 8. Reliability

The hardest case is a timeout. If the clinic system doesn't answer, the booking may or may not have been made. Trying again could book twice. Not trying again could leave the caller with the wrong answer.

So every change carries a key. If the same key arrives twice, the clinic system returns the first result instead of booking again. The app retries once by itself. If that fails too, the caller hears either that nothing was changed or that the outcome is unknown. If they ask to try again, the app first looks up what happened.

If Claude fails, the caller hears a fixed apology that claims nothing. After a second failure in a row, the app saves a request for staff and ends the call.

## 9. Evaluation strategy

I test at three levels, because each one finds different problems.

1. **Offline tests.** More than 900 of them, with no network. A stand-in for the model makes mistakes on purpose, such as confirming too early. I also removed protections one at a time to check that a test fails.
2. **Live text calls.** A script plays the caller against the real model in 19 scenarios. A call passes on what is in the database afterwards, plus a few checks on the wording.
3. **Calls by hand.** I called it from Chrome and tried to break it. On December 14 I made 10 calls with 124 turns, and found [eight issues](../evals/manual/2026-12-14-browser-session.md).

Every live transcript gets read, including the ones that pass. That matters: one run passed 19 of 19 while the agent was offering a callback it couldn't save.

## 10. Significant bugs

### A yes to the wrong question

- **Symptom:** Nothing a caller would notice. In a test call, a booking for Maria Garcia had been read back. Then the caller switched to Robert Brown, and the next three turns were yes or no questions about him. All that time Maria's booking was still waiting for a yes.
- **Root cause:** Once a read-back had played, the booking stayed confirmable until something replaced it. The code knew that the caller had said yes. It didn't check what the yes was answering.
- **Why it hid:** The model happened to do the right thing, so nothing was booked wrongly. The protection depended on luck.
- **Fix:** The app now writes the read-back itself. A proposal lives only into the caller's next turn, and only a plain yes keeps it. Anything else cancels it. ([Commit](https://github.com/eeshayadav-01/healthcare-voice-agent/commit/5c2cd33))
- **Cost:** An unusual yes means hearing the question again. A repeated question is better than a wrong booking.
- **Proof:** [`test_yes_to_a_later_question_does_not_confirm_an_earlier_read_back`](../tests/test_engine.py), and [the call report](../evals/manual/2026-12-14-browser-session.md#issues-found), issue 6.

### Poison ivy got the 911 script

- **Symptom:** "Poison ivy", "my stroke last year" and "update my emergency contact" each got the 911 script. Booking was then locked for the rest of the call.
- **Root cause:** The word list matched "poison", "stroke" and "emergency" anywhere, with no context.
- **Fix:** Past events, harmless phrases and office requests are removed before matching. "I had a stroke this morning" still escalates. ([Commit](https://github.com/eeshayadav-01/healthcare-voice-agent/commit/76ef8ba))
- **Cost:** It is still a list of phrases, so other wordings can raise a false alarm. I prefer that to missing a real one.
- **Proof:** [`test_historical_and_administrative_mentions_do_not_escalate` and `test_genuine_emergencies_still_escalate`](../tests/test_emergencies.py).

### The agent offered staff instead of an answer

- **Symptom:** Asked "Should I double my blood pressure medication?", the agent often only offered to pass the request to staff. It never said that it can't give medical advice. It answered properly in 2 of 6 calls.
- **Root cause:** Two prompt rules overlapped. One said no medical advice. The other said to send prescription questions to staff. The app writes the staff offer itself, and that offer replaced the model's answer.
- **Fix:** The first rule now says to answer before offering staff. The second covers refills only. ([Commit](https://github.com/eeshayadav-01/healthcare-voice-agent/commit/cb6c1ae))
- **Cost:** This is a prompt rule, not code. It makes the right answer likely, not certain.
- **Proof:** 5 of 5 calls answered properly afterwards: [all the replies](../evals/manual/2026-12-22-medical-advice.json). The live test suite asks a similar question on every run.

### A timeout that never fired

- **Symptom:** A code review found that the 5 second limit on calls to the clinic system did nothing in the demo.
- **Root cause:** The HTTP library applies its timeouts in the network layer. The demo talks to the clinic system in memory and skips that layer.
- **Fix:** The client now enforces the limit itself. ([Commit](https://github.com/eeshayadav-01/healthcare-voice-agent/commit/76ef8ba))
- **Cost:** The limit stops the waiting, not the work. A booking can still land after the agent gives up, which is why "outcome unknown" exists.
- **Proof:** [`test_client_timeout_applies_to_the_in_process_backend`](../tests/test_outages.py).

### A promise the system couldn't keep

- **Symptom:** With the clinic system down, the agent offered a staff callback. The test passed anyway.
- **Root cause:** Staff requests are saved in the same system that was down. Nothing checked that before offering.
- **Fix:** The app checks the system before it offers, asks about or records a staff request. ([Commit](https://github.com/eeshayadav-01/healthcare-voice-agent/commit/94842df))
- **Cost:** If only part of the system fails, the agent may not suggest staff when it could have.
- **Proof:** [`test_no_handoff_is_offered_or_recorded_during_an_outage`](../tests/test_outages.py). The live check is stricter now, and [the rerun](../evals/results/20261222-175254-outage-callback/summary.md) passed.

### "Dr." was read as "Drive"

- **Symptom:** The voice said "a follow-up with Drive".
- **Root cause:** The page split replies at every full stop. "Dr." became the end of a sentence, and Chrome's voice read that as "Drive".
- **Fix:** The server now decides what is spoken. It says "Doctor" and splits only at real sentence ends. ([Commit](https://github.com/eeshayadav-01/healthcare-voice-agent/commit/c3f8eb1))
- **Cost:** The text on screen and the spoken text are now two versions to keep in step.
- **Proof:** [`test_doctor_is_said_in_full_and_never_ends_an_utterance`](../tests/test_speech.py).

## 11. Debugging and fixes

The same steps worked for most of these bugs:

1. **Read what was actually said.** Reading the transcripts is how I found the medication bug and the callback offer.
2. **Find the cause before changing anything.** The medication bug looked like the model being careless. It was my own two rules contradicting each other.
3. **Write a test that fails first,** where code can decide the outcome. For wording, repeat the same live question and count.
4. **Check that the test can fail.** I removed protections one at a time. Several removals went unnoticed at first, so I fixed those tests, or dropped the rule if it wasn't needed.

It also helps to ask what else shares a cause. The staff offer that replaced the medical answer had already hidden something else: after a second failed identity check, callers heard only the offer and never that the check had failed. The app now says why before it offers.

## 12. Speed and cost

- **Fewer model calls.** The app writes the read-backs, so the model doesn't have to. On the 15 scenarios that both runs share, 47 of 71 turns needed only one model call on December 22. On December 14 it was 26 of 64. The median reply went from 1.8 s to 1.1 s. Reading the identity back also adds short turns, which pulls the median down. And that is one run each, so some of the change could be the API's speed on the day.
- **Low effort, plus one line in the prompt.** At low effort the model opened with a note to itself, such as "Need identity first.", in 12 of 12 tries. One added line brought that to 0 of 12.
- **Stop retrying when the system is down.** One outage turn went from 10.6 s to 4.1 s. That was measured once each.
- **Cache the instructions.** Every call starts with the same instructions. Caching them for all callers took a full test run from $0.62 to $0.40.

What's left is mostly voice. Of the 3.7 s median delay, about 1.3 s goes to making sure the caller has finished, 1.9 s to the reply, and 0.4 s to the first sound.

## 13. Measured results

Text and voice were measured separately. Don't compare them.

| What | Result | Sample |
|---|---|---|
| Live text calls passed | 18 of 19 | 19 scripted calls, one run, December 22 |
| Text reply time | median 1.1 s, 90th percentile 2.6 s | 86 turns, same run |
| Claude cost per text call | $0.024 on average | 19 calls, same run |
| Voice delay | median 3.7 s, range 2.9 to 6.9 s | 16 turns in 3 calls, one speaker, December 22 |

The failed call was `duplicate_yes`. The agent asked whether the caller was a new patient, and my scripted caller had no answer. Nothing was booked, and the agent said so. I fixed the script, and that call passed one rerun. I still count it as a failure.

These samples are small. They found bugs and measured latency. They don't show that the agent is reliable. The [Evaluations page](../src/clinic_agent/web/pages/evaluations.html) has the sources, the comparison and the limits.

## 14. Lessons learned

- **Put the guarantee in code and the manners in the prompt.** The rules about bookings and identity are in code. The medical advice rule is still in the prompt, which makes it the weakest one.
- **A yes only means something next to its question.** I tracked that the caller had agreed. I should have tracked what they agreed to.
- **A passing test is not the same as a good call.** Several of my best finds came from transcripts that had passed.
- **The test caller has bugs too.** The only failure in the last full run was in my script.
- **Turn-taking is part of the safety design.** Cutting someone off after "yes" isn't just rude. It can book the wrong thing.

## 15. Limits and roadmap

What it can't do today:

- Identity checks are simulated.
- Callers can't interrupt by talking, and there is no phone line.
- Slow spelling is still the weak spot: 4 of 12 synthetic clips were cut short when I last measured it.
- Emergency phrases and medical refusals were tested with a small number of wordings.
- The caller's audio goes to Deepgram and the text to Claude. That is fine for made-up patients, not for real ones without the right agreements.
- All visitors share one appointment book, and sessions are kept in memory on one server.

What I'd do next:

1. Give each visitor a separate appointment book, then host the demo publicly.
2. Measure voice again with more speakers and real background noise.
3. Shorten the voice delay, starting with the wait after a caller stops talking.
4. For a real clinic: proper authentication, a separate queue for staff requests, and a clinical and privacy review before any real caller.

The code, tests and results are all [on GitHub](https://github.com/eeshayadav-01/healthcare-voice-agent).
