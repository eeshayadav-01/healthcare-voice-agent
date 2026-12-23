# 11. Plain JavaScript, with no framework and no build step

- **Date:** 2026-12-14, kept for the new page on 2026-12-22
- **Reasoning:** in hindsight. The notes say that it was done, not why.

## Context

The demo is one page with three views and four small text pages. The hard parts are the microphone, audio playback and turn-taking, not the interface.

## Decision

Plain JavaScript and CSS files served by FastAPI. The text pages are rendered on the server and work without scripts.

## Alternatives

In hindsight, the alternative was React. It would have meant a build step and moving voice code that already worked and was tested.

## What it costs

State is updated by hand, which gets harder as a page grows. The call page's script is the largest file in the interface, and most of it is checked in a browser rather than by unit tests.

## Evidence

- Code: [`static/`](../../src/clinic_agent/web/static)
- Tests: [`voice.test.mjs`](../../tests/voice.test.mjs), [`timeline.test.mjs`](../../tests/timeline.test.mjs), [`test_page.py`](../../tests/test_page.py)
