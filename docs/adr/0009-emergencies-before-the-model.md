# 9. Run deterministic emergency detection before the model

- **Date:** 2026-12-14, refined 2026-12-15
- **Reasoning:** documented during development. In the engineering notes (`db39a32`, `76ef8ba`).

## Context

An emergency response must be immediate and consistent. A phrase list alone can miss unusual wording and can match harmless requests.

## Decision

- The application checks every caller turn for emergency and crisis phrases first. A match returns a fixed 911 or 988 script without a model call.
- The model has a `report_emergency` tool for emergencies that the phrase list misses. The application still supplies the script.
- In both cases, scheduling is locked for the rest of the call.
- Historical and administrative mentions ("my stroke last year", "my emergency contact") are excluded.

## Alternatives

- **Rely on the model.** It responded appropriately to the crisis phrasings that were tested, but its output is not guaranteed.
- **Match emergency words in any context.** This was the first implementation. "Poison ivy" triggered the 911 script.

## Trade-offs

A false positive prevents scheduling for the rest of the call. The detector is deliberately biased toward escalation. It has been checked only against the phrasings in the tests.

## Evidence

- Code: `detect_emergency` in [`guardrails.py`](../../src/clinic_agent/agent/guardrails.py), `flag_emergency` in [`state.py`](../../src/clinic_agent/agent/state.py)
- Tests: [`test_emergencies.py`](../../tests/test_emergencies.py)
- Notes: [emergencies, handoffs and outages](../../ENGINEERING_NOTES.md#emergencies-handoffs-and-outages-cp7-implemented-and-tested)
