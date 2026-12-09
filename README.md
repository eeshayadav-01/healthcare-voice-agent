# healthcare-voice-agent

A real-time conversational voice AI receptionist for **Sunrise Family Clinic**,
a fictional medical practice. It handles administrative tasks only: booking,
rescheduling, cancelling, clinic FAQs and handoff to staff. It does not give
medical advice.

> Portfolio project. **All data is synthetic.** Identity checks are simulated
> (name + date of birth). This is not production authentication, the system is
> not HIPAA-compliant, and it is not medically validated.

**Status:** Milestone 1 is complete: the mock backend, session-aware tool layer
and safety invariants are implemented and tested. The text agent (M2), browser
voice (M3) and evaluations (M4–M5) are planned. A full case-study README comes
in Milestone 6. Design decisions are in [ENGINEERING_NOTES.md](ENGINEERING_NOTES.md).

## Requirements

- macOS 14+ (the voice dependencies need it) or Linux
- Python 3.14
- [uv](https://docs.astral.sh/uv/) (`brew install uv`)

## Setup

```bash
uv sync                      # creates .venv with the pinned dependencies (uv.lock)
cp .env.example .env         # Milestone 1 needs no API keys
```

## Run the mock backend

```bash
uv run python -m clinic_agent.backend.seed          # reset DB; availability starts today
uv run python -m clinic_agent.backend.seed --date 2027-01-04   # or a fixed reference date
uv run uvicorn --factory clinic_agent.backend.api:create_app --port 8000
```

Interactive API docs are at http://127.0.0.1:8000/docs. For example:

```bash
curl -s "localhost:8000/providers/resolve?query=Dr.%20Patel"     # -> ambiguous: Patel vs Patil
curl -s -X POST localhost:8000/patients/verify -H 'content-type: application/json' \
     -d '{"full_name": "Maria Garcia", "dob": "1985-03-14"}'
curl -s -X POST localhost:8000/admin/reset                         # back to seed state
```

## Tests

```bash
uv run pytest
```

All current tests run locally with **no credentials and no paid API calls**.
They use a temporary SQLite database per test, a fixed clock, and call the
FastAPI app in-process.

## Layout

```
src/clinic_agent/
  clock.py, config.py        clinic timezone, injectable clock, env config
  backend/                   FastAPI + SQLite mock practice-management system
    db.py  seed.py  service.py  api.py  models.py
  tools/                     what the LLM's tool calls go through
    client.py                async HTTP client (failures -> structured errors)
    executor.py              session-aware tool layer (auth, two-phase commit)
    faq.py                   deterministic lookup over data/clinic_faq.yaml
  agent/state.py             per-conversation state and safety invariants
data/clinic_faq.yaml         the only source for FAQ answers
tests/                       unit, API, concurrency and executor tests
```
