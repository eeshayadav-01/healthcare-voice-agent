# 4. Claude Opus 5.5 at low effort

- **Date:** 2026-12-14
- **Reasoning:** documented at the time. In the engineering notes (`db39a32`), with the measurements.

## Context

On a call, every second of waiting is silence. The task is narrow, and the model's thinking can't be switched off, so effort is the setting that controls speed.

## Decision

Use `claude-opus-5-5` at low effort. At that setting, with the first prompt, the model opened with a note to itself in 12 of 12 test calls ("Need identity first."). One line in the prompt brought that to 0 of 12, and code removes a leading note if one still appears.

## Alternatives

- **Medium effort.** With the first prompt it gave 0 notes in 12, but the median opening reply took 2.0 s, against 1.4 s at low effort with the same prompt. Low effort with the added line took 0.65 s. The notes have no measurement of medium effort with that line.

## What it costs

Only one model and one effort setting have been through the full evaluation. The comparison above covers a single opening turn, 12 calls per setting, and its raw output isn't in the repository: the figures are in the notes, and the spend is in the ledger.

## Evidence

- Code: [`config.py`](../../src/clinic_agent/config.py), `strip_planning_note` in [`engine.py`](../../src/clinic_agent/agent/engine.py)
- Measurements: [notes, section 6, bug 4](../../ENGINEERING_NOTES.md#cp4-found-by-live-testing-each-has-a-regression-test), [`spend_ledger.jsonl`](../../evals/results/spend_ledger.jsonl)
