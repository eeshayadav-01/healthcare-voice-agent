# 2. Access the clinic backend through an HTTP boundary

- **Date:** 2026-12-09
- **Reasoning:** documented during development. In the engineering notes of the first milestone (`67ae63e`).

## Context

A production agent would integrate with an external scheduling system. The most difficult failures occur at that boundary: timeouts, unreachable hosts, and responses lost after a change was saved.

## Decision

The agent accesses the backend through an HTTP client. In the demo, requests are routed to the FastAPI application in memory, so no second server is needed. Wrapping that transport is sufficient to simulate an outage.

## Alternatives

- **Call the service class directly.** This is simpler, but it hides the boundary where the most difficult failures occur.

## Trade-offs

Each local call adds about 1 to 3 ms, which is small relative to a model call.

The in-process transport also introduced a defect. httpx does not apply its timeouts to in-memory requests, so the 5 second limit had no effect until the client enforced it directly (`76ef8ba`).

## Evidence

- Code: [`client.py`](../../src/clinic_agent/tools/client.py), and `FaultSwitch` in [`server.py`](../../src/clinic_agent/web/server.py)
- Tests: [`test_outages.py`](../../tests/test_outages.py), such as `test_client_timeout_applies_to_the_in_process_backend`
- Notes: [section 1](../../ENGINEERING_NOTES.md#why-the-agent-calls-the-backend-over-http-m1)
