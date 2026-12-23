# 11. Use plain JavaScript without a build step

- **Date:** 2026-12-14, kept for the new page on 2026-12-22
- **Reasoning:** retrospective. The notes say that it was done, not why.

## Context

The interface consists of a demo page with three views and three text pages. Most of its complexity is in microphone input, audio playback and turn-taking, not in rendering.

## Decision

FastAPI serves plain JavaScript and CSS files. The text pages are rendered on the server and remain readable without scripts.

## Alternatives

In retrospect, React is the main alternative. It would have required a build step and the migration of voice code that already worked and was tested.

## Trade-offs

Interface state is updated manually, which becomes harder to maintain as a page grows. The call page's script is the largest file in the interface, and most of it is checked in a browser instead of by unit tests.

## Evidence

- Code: [`static/`](../../src/clinic_agent/web/static)
- Tests: [`voice.test.mjs`](../../tests/voice.test.mjs), [`timeline.test.mjs`](../../tests/timeline.test.mjs), [`test_page.py`](../../tests/test_page.py)
