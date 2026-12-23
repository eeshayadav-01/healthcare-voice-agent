# 5. Browser speech first, instead of a streaming voice pipeline

- **Date:** 2026-12-14, partly replaced 2026-12-22
- **Reasoning:** documented at the time. In the engineering notes (`db39a32`).

## Context

The first plan was a server-side pipeline: Pipecat, Deepgram for listening and Cartesia for speaking, over WebRTC.

## Decision

Use the speech recognition and voice built into Chrome, with one page and a small session API. The conversation engine takes text and returns text, so the voice layer can be swapped later.

## Alternatives

- **The Pipecat pipeline.** It offers real interruption by voice and a path to telephony, at the price of two more vendors, a media server, and much more to run.

## What it costs

Chrome's recognition can't be tuned, there is no path to a phone line, and callers interrupt with a button.

Eight days later this was partly reversed, because Chrome kept losing a short "no" ([decision 6](0006-deepgram-through-our-server.md)). The engine didn't have to change for that, which is what the split was for.

## Evidence

- Code of the first version: commit `16ab036`
- Notes: [section 2](../../ENGINEERING_NOTES.md#voice-stack-the-plan-that-was-dropped-cp0)
