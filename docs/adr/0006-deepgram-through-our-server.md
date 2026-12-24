# 6. Route Deepgram speech services through the application server

- **Date:** 2026-12-22
- **Reasoning:** documented during development. In the engineering notes (`1c71847`).

## Context

Chrome's synthesized voice sounded robotic, and its recognizer often returned no text for a short "no". The page had no way to recover a word that was never reported.

## Decision

Use Deepgram Flux for recognition and Aura-2 for synthesis, and route both through the application server:

- the API key is never exposed to the browser;
- recognized speech enters the engine through the same path as typed text, so voice input cannot bypass the safety rules;
- the server synthesizes only its own latest reply, so the page cannot be used to generate other speech;
- each caller turn uses a separate recognition connection, so audio from an earlier turn cannot affect a later one.

In the browser, the microphone is muted while the agent speaks. Telephone calls use the same speech services, but can be interrupted by speaking ([decision 14](0014-unclear-read-backs-by-telephone.md)).

## Alternatives

- **Keep Chrome's speech APIs.** The page cannot recover a word that Chrome does not report.

## Trade-offs

In the browser, callers interrupt with a button or the Esc key, not by voice. Audio is sent to a third party. Flux is configured to end turns quickly, so the server holds each turn for 0.9 s in case the caller continues (0.4 s after a complete answer since 2026-12-24, 1.2 s after a yes to a read-back, and 3 s during an incomplete number, date or spelling). This hold contributes to the voice delay.

## Evidence

- Code: [`deepgram.py`](../../src/clinic_agent/deepgram.py), [`listening.py`](../../src/clinic_agent/web/listening.py), [`turns.py`](../../src/clinic_agent/turns.py)
- Tests: [`test_voice_web.py`](../../tests/test_voice_web.py), [`test_turn_taking.py`](../../tests/test_turn_taking.py), [`test_deepgram.py`](../../tests/test_deepgram.py)
- Notes: [Deepgram speech](../../ENGINEERING_NOTES.md#deepgram-speech-2026-12-22-implemented-tested-and-run-in-chrome-with-synthetic-voices)
