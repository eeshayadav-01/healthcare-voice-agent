# 7. Verify identity without disclosing patient records

- **Date:** 2026-12-09, reworked 2026-12-15
- **Reasoning:** documented during development. In the engineering notes (`67ae63e`, `5c2cd33`, `22ae3ad`).

## Context

Speech recognition can misinterpret names, and an agent that explains why verification failed can reveal who is a patient. An earlier version had this defect: it suggested that a name "may have been misheard" only when a similar record existed.

## Decision

- The application reads the name and date of birth back, and performs the lookup only after a yes. A misrecognized name that the caller corrects does not consume an attempt.
- Two failed checks lock verification, and registering as a new patient cannot bypass the lock.
- Failure responses do not reveal which detail was wrong. The request to spell the name follows every first failure, whether or not a similar record exists.
- The model never receives or supplies a patient ID. The application stores it in the session state.

## Alternatives

- **Provide hints for near matches.** This was implemented first and then removed, because it disclosed whether a similar patient record existed.
- **Merge likely duplicate records.** They are flagged for staff review instead. The caller receives the same response in either case.

## Trade-offs

A caller whose name is misrecognized has to spell it, and a new patient always spells both names. The process remains a simulation: a name and a date of birth do not constitute authentication.

## Evidence

- Code: [`executor.py`](../../src/clinic_agent/tools/executor.py), [`service.py`](../../src/clinic_agent/backend/service.py)
- Tests: [`test_registration.py`](../../tests/test_registration.py), [`test_executor.py`](../../tests/test_executor.py)
- Notes: [section 4](../../ENGINEERING_NOTES.md#registration-duplicates-and-grounded-replies-cp8-implemented-and-tested)
