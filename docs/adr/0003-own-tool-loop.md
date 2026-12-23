# 3. Implement the tool loop in the application

- **Date:** 2026-12-14
- **Reasoning:** documented during development. In the engineering notes (`db39a32`).

## Context

The application must intervene between model calls to speak its own read-back, enforce a deadline and log each call.

## Decision

The application implements the loop on the Messages API, with a limit of 8 rounds and 30 seconds per turn. Tool schemas are generated from the Pydantic models that perform input validation, so the interface shown to the model and the inputs accepted by the code stay consistent.

## Alternatives

- **The SDK's tool runner, or a hosted agent.** The application needs a loop that it can interrupt and take over.

## Trade-offs

There is more code to maintain and test. The application is responsible for the failure paths, including timeouts, empty replies and a turn interrupted during a commit.

## Evidence

- Code: [`engine.py`](../../src/clinic_agent/agent/engine.py), [`llm.py`](../../src/clinic_agent/agent/llm.py), [`prompt.py`](../../src/clinic_agent/agent/prompt.py)
- Tests: [`test_engine.py`](../../tests/test_engine.py), [`test_llm.py`](../../tests/test_llm.py)
- Notes: [section 5](../../ENGINEERING_NOTES.md#5-llm-orchestration-decisions-cp2-tuned-in-cp4)
