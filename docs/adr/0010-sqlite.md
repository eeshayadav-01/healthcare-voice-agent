# 10. Use SQLite for the mock clinic backend

- **Date:** 2026-12-09
- **Reasoning:** retrospective. The notes recorded its limits at the time, but not why it was chosen.

## Context

The mock clinic needs transactions and constraints, because preventing double bookings is one of the behaviors the project demonstrates. It must also start from a clean state for each test.

## Decision

Use SQLite in WAL mode. Each write acquires the write lock at the start of its transaction, and a unique index permits only one active booking per slot, even if the application logic is wrong. Together they provide the transactional integrity the demo requires.

## Alternatives

No alternatives were recorded at the time. In retrospect, PostgreSQL is the main one. It would suit a deployment with several servers, but every test environment and every person running the repository would need a database server.

## Trade-offs

The design suits a single host. Name matching also loads all patients into Python, which is acceptable only at demonstration scale.

## Evidence

- Code: [`db.py`](../../src/clinic_agent/backend/db.py)
- Tests: [`test_concurrency.py`](../../tests/test_concurrency.py), with eight threads racing for one slot
- Notes: [section 9](../../ENGINEERING_NOTES.md#9-known-limitations)
