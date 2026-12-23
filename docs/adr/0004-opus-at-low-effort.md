# 4. Use Claude Opus 5.5 at low effort

- **Date:** 2026-12-14
- **Reasoning:** documented during development. In the engineering notes (`db39a32`), with the measurements.

## Context

Model latency is heard as silence on a call. The task is narrow, and thinking cannot be disabled for this model, so effort is the setting that controls latency.

## Decision

Use `claude-opus-5-5` at low effort. With the first prompt, this setting produced an internal planning note at the start of the reply in 12 of 12 test calls ("Need identity first."). One additional prompt instruction reduced this to 0 of 12. As a secondary control, the application removes a leading planning note when an actual reply follows it.

## Alternatives

- **Medium effort.** With the first prompt it produced 0 notes in 12 calls, but the median opening reply took 2.0 s, compared with 1.4 s at low effort with the same prompt. Low effort with the additional instruction took 0.65 s. The notes contain no measurement of medium effort with that instruction.

## Trade-offs

Only one model and one effort setting have completed the full evaluation. The comparison above covers a single opening turn, with 12 calls per setting. Its raw output is not in the repository: the figures are recorded in the notes, and the cost is in the ledger.

## Evidence

- Code: [`config.py`](../../src/clinic_agent/config.py), `strip_planning_note` in [`engine.py`](../../src/clinic_agent/agent/engine.py)
- Measurements: [notes, section 6, bug 4](../../ENGINEERING_NOTES.md#cp4-found-by-live-testing-each-has-a-regression-test), [`spend_ledger.jsonl`](../../evals/results/spend_ledger.jsonl)
