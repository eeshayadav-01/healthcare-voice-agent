# 6. Deepgram for speech, through our own server

- **Date:** 2026-12-22
- **Reasoning:** documented at the time. In the engineering notes (`1c71847`).

## Context

Chrome's voice sounded robotic, and its recognition often returned nothing at all for a lone "no". The page had no way to recover the lost word.

## Decision

Deepgram Flux listens and Aura-2 speaks. Both go through our server:

- the API key never reaches the browser;
- recognised speech enters the engine the same way as typed text, so voice has no path around the safety rules;
- the server speaks only its own latest reply, so the page can't be used to generate other speech;
- there is one listening connection per caller turn, so nothing heard earlier leaks into a later turn.

The microphone is off while the agent talks.

## Alternatives

- **Keep Chrome's speech.** The page can't recover a word that Chrome never reports.

## What it costs

Callers interrupt with a button or Esc, not by talking. Audio goes to a third party. Flux is set to end turns quickly, so the server waits 0.9 s in case the caller goes on (1.2 s after a yes, 3 s in the middle of a number or a spelling), and that wait is part of every spoken reply.

## Evidence

- Code: [`deepgram.py`](../../src/clinic_agent/deepgram.py), [`listening.py`](../../src/clinic_agent/web/listening.py), [`turns.py`](../../src/clinic_agent/turns.py)
- Tests: [`test_voice_web.py`](../../tests/test_voice_web.py), [`test_turn_taking.py`](../../tests/test_turn_taking.py), [`test_deepgram.py`](../../tests/test_deepgram.py)
- Notes: [Deepgram speech](../../ENGINEERING_NOTES.md#deepgram-speech-2026-12-22-implemented-tested-and-run-in-chrome-with-synthetic-voices)
