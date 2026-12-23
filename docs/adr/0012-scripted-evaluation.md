# 12. Evaluate the live model with a deterministic scripted caller

- **Date:** 2026-12-14
- **Reasoning:** documented during development. In the evaluation script (`c6a776d`).

## Context

The offline tests replace the model with a scripted provider, so they cannot show how the real model responds or which tools it requests.

## Decision

A deterministic script plays the caller against the real model, with a fresh database and a fixed date for each scenario. Pass criteria are based on the resulting database and session state, with a few checks on the wording. Every transcript is also reviewed manually.

## Alternatives

- **Use a second model as the caller.** This would add variety, but it would cost more and make the caller's behavior less reproducible.

## Trade-offs

The scripted caller is more cooperative than a real caller and cannot answer a question it has no response for. On December 22 the agent asked a reasonable question that the script did not cover, and the scenario failed for that reason.

Automated checks can also miss defects that manual review finds. One run passed 19 of 19 while the agent was offering a callback that it could not save.

## Evidence

- Code: [`live_e2e.py`](../../evals/live_e2e.py)
- Results and method: [`evals/README.md`](../../evals/README.md)
- Tests of the checks themselves: [`test_eval_checks.py`](../../tests/test_eval_checks.py)
