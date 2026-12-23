# 8. Resolve unknown outcomes with idempotency keys and a status lookup

- **Date:** 2026-12-09, extended 2026-12-15
- **Reasoning:** documented during development. In the engineering notes (`67ae63e`, `76ef8ba`).

## Context

If the response to a booking request is lost, the client cannot tell whether the booking was saved. An unprotected retry could create a duplicate. Not retrying could leave the caller believing that the request failed.

## Decision

- Every change carries an idempotency key. The backend stores the result under that key and returns it for a repeated request instead of executing the change again.
- The executor, not the model, retries a failed change once with the same key, after half a second.
- If the retry also fails, the caller is told either that nothing was changed or that the outcome is unknown.
- When the caller asks to retry an appointment change with an unknown outcome, the application first looks up whether the earlier attempt was saved. A registration is resubmitted with the same key instead.

## Alternatives

- **Let the model decide when to retry.** In a manual test, the model interpreted "you may retry once" as a limit for the entire call. It refused two retry requests after the system had recovered, and ended the call.

## Trade-offs

A caller may be told that the outcome is unknown. Staff requests are stored in the same backend, so they are unavailable during the same outage.

## Evidence

- Code: `_send`, `_commit` and `_settle_unresolved` in [`executor.py`](../../src/clinic_agent/tools/executor.py), [`client.py`](../../src/clinic_agent/tools/client.py), `_idempotent` in [`service.py`](../../src/clinic_agent/backend/service.py)
- Tests: [`test_outages.py`](../../tests/test_outages.py), and `test_timeout_after_commit_does_not_double_book` in [`test_executor.py`](../../tests/test_executor.py)
- Notes: [the "timeout after commit" problem](../../ENGINEERING_NOTES.md#the-timeout-after-commit-problem)
