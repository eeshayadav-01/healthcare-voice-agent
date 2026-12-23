# 2. The agent reaches the clinic system over HTTP, even in one process

- **Date:** 2026-12-09
- **Reasoning:** documented at the time. In the engineering notes of the first milestone (`67ae63e`).

## Context

A real receptionist agent would talk to somebody else's scheduling system. The hard failures happen at that boundary: timeouts, unreachable hosts, and replies that get lost after the change was saved.

## Decision

The agent uses an HTTP client. In the demo, the requests go to the FastAPI app in memory, so no second server is needed. Wrapping that transport is enough to simulate an outage.

## Alternatives

- **Call the service class directly.** Simpler, but it hides the boundary that causes the hardest bugs.

## What it costs

About 1 to 3 ms per local call, which is small next to a model call.

It also caused a bug of its own: httpx's timeouts don't apply to in-memory requests, so the 5 second limit did nothing until the client enforced it itself (`76ef8ba`).

## Evidence

- Code: [`client.py`](../../src/clinic_agent/tools/client.py), and `FaultSwitch` in [`server.py`](../../src/clinic_agent/web/server.py)
- Tests: [`test_outages.py`](../../tests/test_outages.py), such as `test_client_timeout_applies_to_the_in_process_backend`
- Notes: [section 1](../../ENGINEERING_NOTES.md#why-the-agent-calls-the-backend-over-http-m1)
