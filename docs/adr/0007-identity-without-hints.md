# 7. Identity is read back, limited to two tries, and never explained

- **Date:** 2026-12-09, reworked 2026-12-15
- **Reasoning:** documented at the time. In the engineering notes (`67ae63e`, `5c2cd33`, `22ae3ad`).

## Context

Speech recognition mishears names, and an agent that explains why a check failed tells a stranger who is a patient. An earlier version did leak: it hinted that a name "may have been misheard" only when a similar record existed.

## Decision

- The app reads the name and date of birth back, and looks them up only after a yes. A misheard name costs no attempt.
- Two failed checks lock verification, and registering as a new patient can't be used to get round the lock.
- Every failure gives the same answer. The request to spell the name follows every first failure, whether or not a similar record exists.
- The model never sees or supplies a patient id. The session holds it.

## Alternatives

- **Hint at near matches.** Built first, then removed because it revealed who has a record.
- **Merge likely duplicate records.** They are flagged for staff instead. The caller hears the same thing either way.

## What it costs

Callers with a misheard name have to spell it, and a new patient always spells both names. This is still a simulation: a name and a date of birth are not real authentication.

## Evidence

- Code: [`executor.py`](../../src/clinic_agent/tools/executor.py), [`service.py`](../../src/clinic_agent/backend/service.py)
- Tests: [`test_registration.py`](../../tests/test_registration.py), [`test_executor.py`](../../tests/test_executor.py)
- Notes: [section 4](../../ENGINEERING_NOTES.md#registration-duplicates-and-grounded-replies-cp8-implemented-and-tested)
