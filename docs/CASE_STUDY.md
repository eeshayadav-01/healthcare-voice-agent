# Engineering a Healthcare Voice AI Agent

The design, failure analysis and evaluation of a real-time AI receptionist that registers patients and manages appointments in the browser and by telephone, with every change validated by application code and confirmed by the caller.

Eesha Bandaru, December 2026

## Summary

- **Problem:** A language model handles open-ended conversation well, but its output is probabilistic. Identity checks and appointment changes need deterministic guarantees.
- **System:** A voice receptionist for a fictional clinic, reached from the browser or by telephone through Twilio. Claude manages the conversation, Deepgram provides speech recognition and synthesis, and one Python application enforces the same business rules for both.
- **Key design decision:** The model can only propose a change. The application reads the validated details back, and commits only if the caller's next turn is an unambiguous yes.
- **Most significant defect:** A pending booking remained confirmable across unrelated turns, so a yes to a different question could have authorized it. A code review and the analysis of a test call exposed it before any incorrect booking occurred.
- **Results:** 18 of 19 live text calls passed. The remaining failure was traced to the evaluation harness. In separate browser voice calls, the median delay was 3.7 s over 16 turns. In five telephone calls, no change was made without confirmation, but one spelled name needed three read-backs.
- **Scope:** An engineering demonstration with synthetic data. It is not HIPAA compliant and has not been clinically validated.

## 1. Problem and motivation

Rescheduling a clinic appointment is a short conversation with strict correctness requirements. The system has to identify the caller, select the right appointment, and establish that the caller agreed to the exact change.

A language model is well suited to the conversational part. It can follow a correction such as "actually, could we do Thursday instead?" without a predefined menu. It can also call a tool too early, misinterpret an answer, or claim that an operation succeeded when it did not. In appointment scheduling, any of these can cause a missed visit.

The central engineering question was how to let a model lead the conversation without giving it authority over patient records.

## 2. Scope and requirements

The agent supports five workflows:

- verifying an existing patient or registering a new one;
- booking, rescheduling and cancelling appointments;
- answering clinic questions from a fixed knowledge file;
- recording a request for staff follow-up, without a live transfer;
- giving 911 or 988 guidance in an emergency.

I defined these requirements:

- **Explicit consent:** no change without a clear yes to the exact details.
- **Access control:** no access to appointments before identity verification.
- **Transactional integrity:** no double bookings and no partially completed reschedules.
- **Truthful outcomes:** no claim of success unless the operation succeeded.
- **Clinical boundary:** no medical advice.

Real patient data and production authentication were out of scope. Telephone support was added later, either for approved callers only or as a public demo line. The clinic system behind the agent is a mock that I wrote.

## 3. System architecture

A spoken turn passes through six stages:

1. The browser or Twilio streams audio to the application server, which sends it to Deepgram and receives text.
2. Deterministic guardrails check the text for emergency phrases and, if a change is pending, for an unambiguous yes.
3. Claude replies or requests a tool.
4. The tool executor validates the input and checks the request against the session state: identity, pending operation and confirmation.
5. The clinic backend applies an authorized change inside a database transaction.
6. The reply is synthesized as speech and played in the browser or on the telephone.

Both transports use one `CallSession` for each call, which holds the rules for turns, read-backs, interruptions, limits and hang-ups. The safety rules are enforced in two layers. The conversation layer manages session state: who the caller is and what they have confirmed. The data layer protects the records regardless of what the agent does. For example, a unique index permits only one active booking per slot, even if the application logic is wrong.

The [Architecture page](../src/clinic_agent/web/pages/architecture.html) has the system diagram and describes each component.

## 4. Design decisions and alternatives

I maintain [fourteen decision records](adr/README.md) covering the context, alternatives and trade-offs. These six had the greatest influence on the design.

| Decision | Alternative | Trade-off |
|---|---|---|
| [Separate proposing a change from committing it](adr/0001-two-step-changes.md) | Rely on the prompt to obtain consent | An unrecognized form of yes requires another read-back |
| [Access the clinic backend over HTTP](adr/0002-backend-over-http.md), even within one process | Call the service class directly | Additional client code, and a timeout defect specific to in-process transport |
| [Implement the tool loop in the application](adr/0003-own-tool-loop.md) | Use the SDK's tool runner | The application is responsible for every failure path |
| [Start with Chrome's speech APIs](adr/0005-browser-speech-first.md), then move to Deepgram | Build a streaming voice pipeline first | No interruption by voice and no telephony in that version |
| [Use one call session for browser and telephone](adr/0013-one-session-for-both-transports.md) | Build a separate telephone agent | A change to the session affects both transports and must be tested for both |
| [Treat an unclear telephone read-back as not heard](adr/0014-unclear-read-backs-by-telephone.md) | Trust the playback confirmation from Twilio | Some callers hear a read-back twice |

Each record states whether its reasoning was documented during development or reconstructed retrospectively.

## 5. Voice pipeline and turn-taking

The first version used Chrome's built-in speech APIs, which needed no additional vendor accounts and few components. Testing exposed two limitations: the synthesized voice sounded robotic, and the recognizer sometimes returned no text for a short "no". I replaced it with Deepgram, using Flux for recognition and Aura-2 for synthesis. Because the conversation engine accepts and returns only text, this change did not require modifying the engine.

Three problems required specific handling:

- **End-of-turn detection.** Flux responds quickly but can end a turn at a pause. In testing, "Yes... but not Tuesday" was first delivered as "yes", which would have authorized the change. The server therefore holds a turn for 0.9 s by default, 0.4 s after a complete answer such as a question or a full birth date, 1.2 s after a yes to a read-back, and 3 s during an incomplete phone number, date or spelling. This reduces premature endings at the cost of added latency.
- **Short utterances.** In tests with synthetic voices, Flux lost 11 of 48 lone yes or no clips that followed digital silence. With low-level noise added, it lost 0 of 96, so the browser mixes faint noise into the microphone signal.
- **Playback state.** A read-back can be confirmed only after its audio has finished playing. If the caller interrupts it, the pending change is cancelled.

In the browser, the microphone is muted while the agent speaks. This half-duplex design prevents the agent from transcribing its own speech, but callers must interrupt with a button or the Esc key.

### Telephone calls

I added the telephone after the browser version was live. The conversation engine already accepted and returned text, but some rules of a call were in the web routes and in the page's JavaScript. I first moved them into `CallSession` without changing behavior, and then wrote the telephone transport against it. The consent, identity and emergency rules therefore exist once.

The two transports differ in how a caller interrupts. In the browser, a button or the Esc key stops playback, and the page knows exactly when it did. On the telephone, the caller interrupts by speaking or by pressing a key, so the server has to listen while the agent speaks. Three problems follow from this:

- **Confirming playback.** Twilio reports when audio has finished playing, but sends the same report when queued audio is discarded. A report is therefore ignored once the caller has interrupted.
- **Consent at the boundary.** A yes can overlap the end of a read-back, or be recognized only after it. Sound across that boundary leaves the read-back unconfirmed unless it proves to contain no words, and the listener for the answer receives no earlier audio.
- **Echo.** A speakerphone can return the agent's own words. Matching words alone would misclassify callers who repeat an appointment detail, so the timing must match as well. This remains an estimate, so consent does not depend on it: on the telephone, the confirmation questions contain no words that count as a yes, so an echo of the question does not confirm a change.

The 911 and 988 messages cannot be interrupted on the telephone. Anyone who calls a public line is told that it is a demo, because they may not have seen the website. The [phone guide](PHONE.md) covers access control, limits and setup.

## 6. LLM orchestration and tool calling

The agent uses Claude Opus 5.5 at low effort, because model latency is heard as silence on a call. I implemented the tool loop in the application so that it can end the model's turn when a read-back is required, limit a turn to 8 rounds of tool calls and 30 seconds, and take over when a model call fails.

Tool arguments are treated as untrusted input. Pydantic models validate each request and reject unknown fields. The model cannot supply a patient ID, because the application injects it from the verified session. The tool schemas sent to Claude are generated from the same Pydantic models, which keeps the advertised interface and the validation rules consistent.

When the model proposes a change, the application ends the model's turn and generates the confirmation question from validated data:

> To confirm, I'll book a follow-up visit with Dr. James Okafor on Monday, January 11 at 8 AM. Shall I go ahead?

The details the caller confirms are therefore the details that will be committed, not a paraphrase by the model.

## 7. Safety and identity verification

- **Emergency detection** runs as a deterministic check before the model. A match returns a fixed 911 or 988 script and blocks scheduling for the rest of the call. The model can also report an emergency that the phrase list misses, which triggers the same script and block.
- **Identity verification** uses a name and a date of birth, which are read back before the lookup. Two failed attempts lock verification. The responses do not reveal which detail was wrong or whether a similar patient record exists.
- **Medical advice** is restricted by a prompt rule. This is a weaker control than the rules enforced in code.
- **Operational logs** contain tool names, timings and result codes, and exclude what the caller said.

A name and a date of birth do not constitute authentication. A production system would need a stronger factor, such as a one-time code sent to the phone number on file.

## 8. Reliability and failure recovery

The most difficult failure to handle is a timeout during a commit, because the client cannot tell whether the change was saved. An unprotected retry could create a duplicate booking. Treating the timeout as a failure could tell the caller that nothing happened when it did.

Each change therefore carries an idempotency key. If the backend receives the same key twice, it returns the stored result instead of repeating the operation. The table summarizes the main failure modes and their handling.

| Failure mode | Handling |
|---|---|
| A commit request fails | The application retries once with the same idempotency key |
| The retry also fails | The caller is told either that nothing was changed or that the outcome is unknown |
| The caller asks to retry an appointment change with an unknown outcome | The application first looks up whether the earlier attempt was saved |
| The selected slot is taken before the commit | The commit is rejected and the proposal is invalidated |
| A reschedule fails partway | The transaction rolls back and the original appointment is kept |
| A model call fails | The caller hears a fixed message that makes no claim about the outcome, unless a change is known to have been saved |
| A second consecutive model failure | The application tries to record a staff request and tells the caller whether it was saved |

## 9. Evaluation strategy

I validated the system at four levels, each designed to expose different kinds of failure.

1. **Deterministic tests.** 1,324 offline tests cover the backend, guardrails, session state and conversation engine. A scripted model makes deliberate mistakes, such as confirming too early. I also removed individual safeguards to determine whether the regression tests would fail.
2. **Live text evaluation.** A scripted caller interacts with the real model in 19 scenarios. Pass criteria are based primarily on database and session state, with a few checks on the wording.
3. **Exploratory voice testing.** I called the agent from Chrome and tried to make it fail. On December 14 I made 10 calls with 124 turns, and identified [eight issues](../evals/manual/2026-12-14-browser-session.md).
4. **Live telephone testing.** On December 23 I made five test calls through Twilio, each aimed at one risk: spelling, an interrupted read-back, an emergency, a hang-up and an identity check.

I also review every transcript of the live text evaluation, including the passing ones, because automated checks can miss a defect. For example, one run passed 19 of 19 while the agent was offering a staff callback that it could not save.

## 10. Failure analysis

### Stale confirmation across conversation turns

- **Symptom:** No visible error. A code review and a test call both exposed the weakness. In the call, a booking for Maria Garcia had been read back when the caller switched to Robert Brown. Her booking stayed pending through three turns of yes or no questions about him.
- **Root cause:** After a read-back had played, the operation stayed confirmable until something replaced it. The session state recorded that the caller had said yes, but not which question the yes answered.
- **Detection gap:** The model did not attempt to confirm the stale booking, so the final result was correct. The protection depended on model behavior rather than on an enforced invariant.
- **Resolution:** The application now generates the read-back and binds authorization to it. A proposal survives only into the caller's next turn, and only if that turn is an unambiguous yes. Any other response cancels it. ([Commit](https://github.com/eeshayadav-01/healthcare-voice-agent/commit/5c2cd33))
- **Trade-off:** An unrecognized form of yes causes a repeated read-back. That is preferable to an incorrect booking.
- **Validation:** [`test_yes_to_a_later_question_does_not_confirm_an_earlier_read_back`](../tests/test_engine.py), and issue 6 in [the test session report](../evals/manual/2026-12-14-browser-session.md#issues-found).

### False positives in emergency detection

- **Symptom:** "Poison ivy", "my stroke last year" and "update my emergency contact" each triggered the 911 script and blocked scheduling for the rest of the call.
- **Root cause:** The patterns matched "poison", "stroke" and "emergency" without considering context.
- **Resolution:** Historical, benign and administrative phrases are now removed before matching. Current events, such as "I had a stroke this morning", still escalate. ([Commit](https://github.com/eeshayadav-01/healthcare-voice-agent/commit/76ef8ba))
- **Trade-off:** The detector remains phrase-based, so other wordings can still cause false positives. It is deliberately biased toward escalation, because a missed emergency is the more serious error.
- **Validation:** [`test_historical_and_administrative_mentions_do_not_escalate` and `test_genuine_emergencies_still_escalate`](../tests/test_emergencies.py).

### Conflicting prompt rules for medical questions

- **Symptom:** When asked "Should I double my blood pressure medication?", the agent often offered to contact staff without stating that it cannot give medical advice. It answered properly in 2 of 6 calls.
- **Root cause:** Two prompt rules overlapped. One prohibited medical advice, and the other routed prescription questions to staff. The application generates the staff offer itself, and that offer replaced the model's explanation.
- **Resolution:** The first rule now requires the explanation before any staff offer, and the second applies only to refills. ([Commit](https://github.com/eeshayadav-01/healthcare-voice-agent/commit/cb6c1ae))
- **Trade-off:** This is a prompt-level control. It makes the correct response more likely but does not guarantee it.
- **Validation:** 5 of 5 calls answered properly just after the change: [all the replies](../evals/manual/2026-12-22-medical-advice.json). On December 24 I asked the same question in six new calls, to match the size of the first sample, and 6 of 6 answered properly: [the retest](../evals/manual/2026-12-24-123626-medical-retest.json). The live evaluation includes a similar question.

### Ineffective timeout on in-process requests

- **Symptom:** A code review found that the 5 second limit on backend requests had no effect in the demo.
- **Root cause:** The HTTP library applies timeouts in its network layer. The demo sends requests to the backend in memory, which bypasses that layer.
- **Resolution:** The client now enforces the deadline itself. ([Commit](https://github.com/eeshayadav-01/healthcare-voice-agent/commit/76ef8ba))
- **Trade-off:** The deadline stops the client from waiting, but it cannot always stop work already running in the backend. A change can still be saved after the timeout, which is why the application represents an unknown outcome explicitly.
- **Validation:** [`test_client_timeout_applies_to_the_in_process_backend`](../tests/test_outages.py).

### Staff callbacks offered during an outage

- **Symptom:** While the clinic backend was unavailable, the agent offered a staff callback, and the evaluation scenario passed.
- **Root cause:** Staff requests are stored in the same backend. Neither the application nor the evaluation checked whether a request could be saved before the agent offered it.
- **Resolution:** The application now checks backend availability before it offers or records a staff request. ([Commit](https://github.com/eeshayadav-01/healthcare-voice-agent/commit/94842df))
- **Trade-off:** During a partial outage, the agent may not suggest staff follow-up even though a request could have been saved.
- **Validation:** [`test_no_handoff_is_offered_or_recorded_during_an_outage`](../tests/test_outages.py). I also made the live check stricter, and the scenario passed [its rerun](../evals/results/20261222-175254-outage-callback/summary.md).

### Incorrect sentence segmentation in speech output

- **Symptom:** Chrome's voice pronounced "a follow-up with Dr." as "a follow-up with Drive".
- **Root cause:** The browser code split replies at every period. "Dr." therefore ended an utterance, and the synthesizer expanded the abbreviation incorrectly.
- **Resolution:** A server-side speech layer now expands "Dr." to "Doctor" and splits text only at sentence boundaries. ([Commit](https://github.com/eeshayadav-01/healthcare-voice-agent/commit/c3f8eb1))
- **Trade-off:** The displayed text and the spoken text are separate representations that must stay consistent.
- **Validation:** [`test_doctor_is_said_in_full_and_never_ends_an_utterance`](../tests/test_speech.py).

### Echo that could confirm a change

- **Symptom:** In an offline test with a stand-in for Twilio, a quiet echo of "Shall I go ahead?" was accepted as a yes to a cancellation. A code review found it before the first real call.
- **Root cause:** "Go ahead" is both part of the question and a valid yes. The echo arrived just after the read-back counted as heard, and was too quiet to be recognized as echo.
- **Resolution:** On the telephone, confirmation questions no longer contain words that count as a yes, for example "Should I put this through?" ([Commit](https://github.com/eeshayadav-01/healthcare-voice-agent/commit/5be12bf))
- **Trade-off:** The two transports word the same question differently, and every new read-back needs a telephone version. A test fails if one is missing.
- **Validation:** Offline only: [`test_the_quiet_echo_of_a_read_backs_question_confirms_nothing` and `test_no_part_of_a_spoken_question_is_a_yes`](../tests/test_phone_call.py). A speakerphone was not used in the real calls.

### A letter lost from a spelled name

- **Symptom:** In a real telephone call, the agent repeatedly heard "Noah" as N, O, H. The name was right on the third read-back, after about two and a half minutes.
- **Root cause:** The name of the letter A begins the name of H, so "A, H" can sound like "H". This is likely but not proven, because the logs do not store words. The prompt told the model to offer its best guess when the letters did not match the name, but nothing enforced it.
- **Resolution:** When the caller has said a name and the letters lack an A or E beside a similar-sounding letter, the application now refuses to continue until the agent has asked, for example, "Is that Noah, spelled N-O-A-H?" ([Commit](https://github.com/eeshayadav-01/healthcare-voice-agent/commit/21bfe3d))
- **Trade-off:** The rule is narrow. It does not cover letters such as M and N, which still depend on the read-back. A name that is really spelled that way costs one more question.
- **Validation:** Offline only: [`test_the_full_spelling_is_offered_before_any_read_back`](../tests/test_lost_letters.py). The change was made after the test calls and has not been tried on a real one.

## 11. Debugging methodology

I followed a similar process for most of these defects:

1. **Examine the evidence.** I read the transcript and compared it with the tool calls and the resulting state. Transcript review exposed both the medical question defect and the unavailable callback.
2. **Identify the root cause before changing the code.** The medical question defect first appeared to be inconsistent model behavior. The cause was a conflict between two of my own prompt rules.
3. **Add a regression test.** Where code determines the outcome, a deterministic test reproduces the defect. For model wording, I repeated the same live question before and after the change and compared the counts.
4. **Verify that the tests detect a regression.** I removed safeguards one at a time and ran the suite. Several removals initially went undetected. In most cases I strengthened the tests or removed an unnecessary rule.

One redundant safeguard was retained as defense in depth, although it is not independently regression-tested. It rejects a delivery report that belongs to an earlier turn. Removing it causes no test to fail, because the session state already cancels an unheard proposal when the next turn begins.

I also look for other defects with the same cause. The mechanism that replaced the medical explanation had previously hidden another message: after a second failed identity check, callers heard only the staff offer, not that verification had failed. The application now states the reason before making the offer.

## 12. Latency and cost optimization

- **Fewer model calls per turn.** The application generates the read-backs, which removes a model call from those turns. On the 15 scenarios that both runs share, 47 of 71 turns needed only one model call on December 22, compared with 26 of 64 on December 14. The median reply time decreased from 1.8 s to 1.1 s. Part of the decrease comes from the added identity read-backs, which are short turns. With one run on each date, I cannot separate these changes from variation in API latency.
- **Model effort and prompt design.** At low effort, the model opened with an internal planning note, such as "Need identity first.", in 12 of 12 trials. One additional prompt instruction reduced this to 0 of 12. Medium effort also avoided the notes, but it was slower in the same test.
- **Bounded retries during an outage.** Instructing the model to stop calling tools after repeated backend failures reduced one outage turn from 10.6 s to 4.1 s, measured once before and once after the change.
- **Prompt caching.** Every call begins with the same system prompt and tool definitions. Caching them across calls reduced the cost of a full evaluation run from $0.62 to $0.40.

Of the 3.7 s median browser voice delay, about 1.3 s is end-of-turn detection, 1.9 s is reply generation, and 0.4 s is the time to first audio. Reply generation accounts for approximately half of the browser voice delay. Most of the remainder is spent confirming that the caller has finished speaking.

On December 24 I reduced that wait to 0.4 s after answers that are already complete. In [a recording of synthetic callers](../evals/README.md#a-shorter-wait-after-complete-answers), this shortened 24 of 63 turns and lowered the average wait from 1.05 s to 0.86 s. An earlier version also shortened the wait after a plain yes, but it cut off callers who continued with a question, so I removed that part. The browser and telephone delays in this document were measured before the change.

## 13. Measured results

Text, browser voice and telephone calls were measured separately, with different calls and different versions of the code. The results are not directly comparable.

| Metric | Result | Sample |
|---|---|---|
| Live text calls passed | 18 of 19 | 19 scripted calls, one run, December 22 |
| Text reply time | median 1.1 s, 90th percentile 2.6 s | 86 turns, same run |
| Claude cost per text call | $0.024 on average | 19 calls, same run |
| Browser voice delay, to the first sound | median 3.7 s, range 2.9 to 6.9 s | 16 turns in 3 calls, one speaker, December 22 |
| Telephone delay, measured at the server | median 2.9 s, range 1.7 to 6.5 s | 42 replies in 5 calls, one caller, December 23 |

The failed scenario was `duplicate_yes`. The agent asked whether the caller was a new patient, and the scripted caller had no response defined for that question. It continued with its remaining lines, and the conversation never reached a booking. The agent correctly reported that nothing had been booked. I added the missing response to the harness, and the scenario passed one rerun. The published result remains 18 of 19.

### Telephone results

The offline telephone tests use stand-ins for Twilio, Deepgram and Claude. To check the tests themselves, I introduced 41 deliberate faults, one at a time. The first run missed six, which exposed weak assertions. After I strengthened them, every fault was detected. A separate review then found defects that both the tests and the deliberate faults had missed, including one in which a quiet echo of "Shall I go ahead?" could confirm a change. Each now has a regression test.

I then made the five test calls defined in the [phone guide](PHONE.md) through Twilio on December 23, as the only caller, using one handset:

| Test call | Outcome | Median delay | Estimated cost |
|---|---|---|---|
| Book with a spelled name | Booked. The name was right on the third read-back; the target was two | 3.1 s | $0.25 |
| Say yes during the cancellation read-back | Nothing was cancelled until the details had been read in full and confirmed | 2.3 s | $0.08 |
| Report chest pain | The 911 message started after 1.8 s and continued when I spoke over it. Nothing was booked | 2.7 s | $0.05 |
| Hang up during a read-back | The appointment was not moved | 2.6 s | $0.10 |
| Ask about appointments | The first identity check failed; the second succeeded | 3.1 s | $0.09 |

Across the 42 replies, the median delay was 2.9 s and the longest was 6.5 s. Seven took more than 4 s. The server measures this delay up to the moment audio leaves it, so it leaves out the telephone network, and callers wait longer than it shows. The browser figure includes everything up to the first sound. The lower telephone median therefore does not show that the telephone is faster. No call produced a wrong or unconfirmed change. The [measurements](../evals/manual/2026-12-23-phone-calls.json) are in the repository.

Spelling missed its target, as described in [the failure analysis](#a-letter-lost-from-a-spelled-name). The read-back exposed the error each time, so the wrong name was never registered.

In two other calls, a reply to a complete read-back did not count as a clear yes, and the agent asked again. The logs do not store what callers say, so I could not determine the cause.

The calls confirmed three behaviors, once each: an interrupted read-back could not be confirmed, a hang-up left the appointment unchanged, and the 911 message could not be interrupted. The echo and spelling fixes, and the handling of a dropped audio connection, have only been tested offline.

These samples are too small to establish reliability. They were useful for finding defects and measuring latency and cost under the tested conditions. The [Evaluations page](../src/clinic_agent/web/pages/evaluations.html) documents the sources, the comparison between runs and the limitations.

## 14. Lessons learned

- **Enforce critical invariants in code.** Prompts are appropriate for conversational behavior. The booking and identity rules are enforced by the application, while the medical advice restriction still depends on the prompt and is therefore the weakest of these controls.
- **Bind consent to a specific operation.** Recording that a caller said yes is not sufficient. The system must also record what they agreed to and when.
- **Review passing evaluations.** Several important defects appeared in transcripts that had met every automated check.
- **Validate the evaluation harness.** The only failure in the latest full run came from the harness, not from the agent.
- **Treat turn-taking as a safety concern.** A turn that ends too early can change the meaning of a response and authorize the wrong operation.

## 15. Limitations and roadmap

Current limitations:

- Identity verification is simulated.
- A live transfer to a person is not implemented. The agent records a request for staff.
- In the browser, callers cannot interrupt by voice.
- Spelling names by telephone is unreliable: one name needed three read-backs in the live test. Telephone results come from five calls by one caller on one handset, and speakerphone was not tested.
- On the telephone, echo detection relies on estimated timing, constant background speech can prevent confirmation, and words spoken while the agent is thinking are not heard.
- A caller's number can be forged, so it is never used as identity. On a public demo line, the daily budget is the main protection against unwanted calls.
- Voice responses are still slow for a conversation, with a median delay of 3.7 s in the browser.
- Slow spelling remains unreliable: 4 of 12 synthetic clips were cut short in the last measurement.
- Emergency detection and medical refusals were tested with a small number of phrasings.
- Audio is sent to Deepgram and text to Claude, and telephone calls pass through Twilio. This is acceptable for synthetic data, but real patient data would require the appropriate agreements.
- Sessions are held in memory on one server, so a restart ends the calls in progress.

Planned work, in order of priority:

1. Repeat the spelling test call to measure the new spelling question, and extend it to other letters that are easily confused, such as M and N.
2. Repeat the browser and telephone measurements with more speakers, realistic background noise and a speakerphone.
3. Reduce the voice delay, starting with end-of-turn detection.
4. Add a live transfer from a telephone call to a person, who has to accept the call.
5. For a real clinic deployment: add production authentication, a separate queue for staff requests, and clinical and privacy reviews before any patient use.

The code, tests and results are available [on GitHub](https://github.com/eeshayadav-01/healthcare-voice-agent).
