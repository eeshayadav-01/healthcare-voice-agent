# 8. A change with an unknown outcome is looked up, not guessed

- **Date:** 2026-12-09, extended 2026-12-15
- **Reasoning:** documented at the time. In the engineering notes (`67ae63e`, `76ef8ba`).

## Context

If the reply to a booking request is lost, the booking may or may not exist. Trying again blindly could book twice. Not trying again could leave the caller believing it failed.

## Decision

- Every change carries an idempotency key. The backend stores the result under it and replays it instead of running the change again.
- The executor, not the model, retries a failed change once with the same key, after half a second.
- If that fails too, the caller is told either that nothing was changed or that the outcome is unknown.
- When the caller asks to try again, the app first looks up whether the earlier attempt went through.

## Alternatives

- **Let the model decide when to retry.** In a manual test it read "you may retry once" as a limit for the whole call, refused two requests to try again after the system had recovered, and hung up.

## What it costs

A caller may hear that the outcome is unknown. Staff requests are saved in the same backend, so they fail along with it.

## Evidence

- Code: `_send`, `_commit` and `_settle_unresolved` in [`executor.py`](../../src/clinic_agent/tools/executor.py), [`client.py`](../../src/clinic_agent/tools/client.py), `_idempotent` in [`service.py`](../../src/clinic_agent/backend/service.py)
- Tests: [`test_outages.py`](../../tests/test_outages.py), and `test_timeout_after_commit_does_not_double_book` in [`test_executor.py`](../../tests/test_executor.py)
- Notes: [the "timeout after commit" problem](../../ENGINEERING_NOTES.md#the-timeout-after-commit-problem)
