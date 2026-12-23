# 3. The application runs its own tool loop

- **Date:** 2026-12-14
- **Reasoning:** documented at the time. In the engineering notes (`db39a32`).

## Context

The application has to step in between model calls: to speak its own read-back, to stop at a deadline, and to log every call.

## Decision

A hand-written loop on the Messages API, limited to 8 rounds and 30 seconds per turn. Tool schemas are generated from the same Pydantic models that validate the calls, so what the model sees and what the code accepts can't drift apart.

## Alternatives

- **The SDK's tool runner, or a hosted agent.** The loop has to be one the application can stop and take over.

## What it costs

More code to own and test. The failure paths (timeouts, empty replies, a turn cut off in the middle of a change) are ours to handle.

## Evidence

- Code: [`engine.py`](../../src/clinic_agent/agent/engine.py), [`llm.py`](../../src/clinic_agent/agent/llm.py), [`prompt.py`](../../src/clinic_agent/agent/prompt.py)
- Tests: [`test_engine.py`](../../tests/test_engine.py), [`test_llm.py`](../../tests/test_llm.py)
- Notes: [section 5](../../ENGINEERING_NOTES.md#5-llm-orchestration-decisions-cp2-tuned-in-cp4)
