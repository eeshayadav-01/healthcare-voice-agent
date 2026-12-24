# Decision records

Each record describes one design decision: its context, the alternatives, the trade-offs and the supporting evidence.

The records distinguish between two sources of reasoning:

- **Documented during development:** the reason was recorded in the notes, the code or a commit when the decision was made.
- **Retrospective:** the decision was made during development, but its reasoning was written later from the implementation.

Records 1 to 12 were written on December 22, 2026, and records 13 and 14 on December 23. They are based on the design log in [`ENGINEERING_NOTES.md`](../../ENGINEERING_NOTES.md).

| | Decision | Date | Reasoning |
|---|---|---|---|
| 1 | [Separate proposing a change from committing it](0001-two-step-changes.md) | 2026-12-09, tightened 2026-12-15 | Documented during development |
| 2 | [Access the clinic backend through an HTTP boundary](0002-backend-over-http.md) | 2026-12-09 | Documented during development |
| 3 | [Implement the tool loop in the application](0003-own-tool-loop.md) | 2026-12-14 | Documented during development |
| 4 | [Use Claude Opus 5.5 at low effort](0004-opus-at-low-effort.md) | 2026-12-14 | Documented during development |
| 5 | [Use browser speech APIs before a streaming voice pipeline](0005-browser-speech-first.md) | 2026-12-14, partly replaced 2026-12-22 | Documented during development |
| 6 | [Route Deepgram speech services through the application server](0006-deepgram-through-our-server.md) | 2026-12-22 | Documented during development |
| 7 | [Verify identity without disclosing patient records](0007-identity-without-hints.md) | 2026-12-09, reworked 2026-12-15 | Documented during development |
| 8 | [Resolve unknown outcomes with idempotency keys and a status lookup](0008-unknown-outcomes.md) | 2026-12-09, extended 2026-12-15 | Documented during development |
| 9 | [Run deterministic emergency detection before the model](0009-emergencies-before-the-model.md) | 2026-12-14, refined 2026-12-15 | Documented during development |
| 10 | [Use SQLite for the mock clinic backend](0010-sqlite.md) | 2026-12-09 | Retrospective |
| 11 | [Use plain JavaScript without a build step](0011-plain-javascript.md) | 2026-12-14, kept for the new page on 2026-12-22 | Retrospective |
| 12 | [Evaluate the live model with a deterministic scripted caller](0012-scripted-evaluation.md) | 2026-12-14 | Documented during development |
| 13 | [Use one call session for browser and telephone calls](0013-one-session-for-both-transports.md) | 2026-12-23 | Documented during development |
| 14 | [Treat an unclear telephone read-back as not heard](0014-unclear-read-backs-by-telephone.md) | 2026-12-23 | Documented during development |
