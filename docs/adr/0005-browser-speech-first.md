# 5. Use browser speech APIs before a streaming voice pipeline

- **Date:** 2026-12-14, partly replaced 2026-12-22
- **Reasoning:** documented during development. In the engineering notes (`db39a32`).

## Context

The initial plan was a server-side pipeline over WebRTC, using Pipecat with Deepgram for recognition and Cartesia for synthesis.

## Decision

Use Chrome's built-in speech recognition and synthesis, with one page and a small session API. The conversation engine accepts and returns text, so the voice layer can be replaced independently.

## Alternatives

- **The Pipecat pipeline.** It supports interruption by voice and a path to telephony, but it requires two more vendors, a media server and more operational complexity.

## Trade-offs

Chrome's recognition cannot be tuned, there is no path to telephony, and callers interrupt with a button.

This decision was partly reversed eight days later because Chrome repeatedly failed to return a short "no" ([decision 6](0006-deepgram-through-our-server.md)). The replacement did not require changes to the conversation engine.

## Evidence

- Code of the first version: commit `16ab036`
- Notes: [section 2](../../ENGINEERING_NOTES.md#voice-stack-the-plan-that-was-dropped-cp0)
