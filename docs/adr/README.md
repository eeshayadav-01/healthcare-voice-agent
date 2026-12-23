# Decision records

One page per decision: what was decided, why, what else was possible, and what it costs.

Each record says where its reasoning comes from:

- **Documented at the time:** the reason was written down in the notes, the code or a commit when the decision was made.
- **In hindsight:** the decision is real, but the reason was written later, from what the code shows.

The records themselves were written on December 22, 2026. The design log they draw on is [`ENGINEERING_NOTES.md`](../../ENGINEERING_NOTES.md).

| | Decision | Date | Reasoning |
|---|---|---|---|
| 1 | [Changes are proposed first and committed only after a plain yes](0001-two-step-changes.md) | 2026-12-09, tightened 2026-12-15 | Documented at the time |
| 2 | [The agent reaches the clinic system over HTTP, even in one process](0002-backend-over-http.md) | 2026-12-09 | Documented at the time |
| 3 | [The application runs its own tool loop](0003-own-tool-loop.md) | 2026-12-14 | Documented at the time |
| 4 | [Claude Opus 5.5 at low effort](0004-opus-at-low-effort.md) | 2026-12-14 | Documented at the time |
| 5 | [Browser speech first, instead of a streaming voice pipeline](0005-browser-speech-first.md) | 2026-12-14, partly replaced 2026-12-22 | Documented at the time |
| 6 | [Deepgram for speech, through our own server](0006-deepgram-through-our-server.md) | 2026-12-22 | Documented at the time |
| 7 | [Identity is read back, limited to two tries, and never explained](0007-identity-without-hints.md) | 2026-12-09, reworked 2026-12-15 | Documented at the time |
| 8 | [A change with an unknown outcome is looked up, not guessed](0008-unknown-outcomes.md) | 2026-12-09, extended 2026-12-15 | Documented at the time |
| 9 | [Emergency words are checked before the model runs](0009-emergencies-before-the-model.md) | 2026-12-14, refined 2026-12-15 | Documented at the time |
| 10 | [SQLite for the mock clinic](0010-sqlite.md) | 2026-12-09 | In hindsight |
| 11 | [Plain JavaScript, with no framework and no build step](0011-plain-javascript.md) | 2026-12-14, kept for the new page on 2026-12-22 | In hindsight |
| 12 | [Live evaluation with a scripted caller, judged on the database](0012-scripted-evaluation.md) | 2026-12-14 | Documented at the time |
