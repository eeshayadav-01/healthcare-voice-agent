# 12. Live evaluation with a scripted caller, judged on the database

- **Date:** 2026-12-14
- **Reasoning:** documented at the time. In the evaluation script (`c6a776d`).

## Context

The offline tests use a scripted stand-in for the model, so they can't show what the real model says or tries.

## Decision

A script plays the caller against the real model, with a fresh database and a fixed date for every scenario. A scenario passes on what is in the database and the session afterwards, plus a few checks on the wording. Every transcript is also read by hand.

## Alternatives

- **A second model as the caller.** It would be more varied, but it would cost more and behave differently on every run.

## What it costs

The scripted caller is more cooperative than a real person, and it can go off script. On December 22 the agent asked it a fair question it had no answer for, and the scenario failed for that reason alone.

Checks also miss things that reading finds. One run passed 19 of 19 while the agent was offering a callback it couldn't save.

## Evidence

- Code: [`live_e2e.py`](../../evals/live_e2e.py)
- Results and method: [`evals/README.md`](../../evals/README.md)
- Tests of the checks themselves: [`test_eval_checks.py`](../../tests/test_eval_checks.py)
