# 10. SQLite for the mock clinic

- **Date:** 2026-12-09
- **Reasoning:** in hindsight. The notes recorded its limits at the time, but not why it was chosen.

## Context

The mock clinic needs real transactions and constraints, because preventing double bookings is one of the things being shown. It also has to start fresh for every test.

## Decision

SQLite in WAL mode. Every write takes the write lock at the start of its transaction, and a unique index allows one active booking per slot even if the application code is wrong.

## Alternatives

None were written down. In hindsight, the obvious alternative is PostgreSQL. It would suit several servers, but every test and every visitor to the repository would then need a database server.

## What it costs

It fits one machine, not several. Name matching loads all patients into Python, which is fine for a small demo only.

## Evidence

- Code: [`db.py`](../../src/clinic_agent/backend/db.py)
- Tests: [`test_concurrency.py`](../../tests/test_concurrency.py), with eight threads racing for one slot
- Notes: [section 9](../../ENGINEERING_NOTES.md#9-known-limitations)
