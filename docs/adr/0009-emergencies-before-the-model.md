# 9. Emergency words are checked before the model runs

- **Date:** 2026-12-14, refined 2026-12-15
- **Reasoning:** documented at the time. In the engineering notes (`db39a32`, `76ef8ba`).

## Context

An emergency answer has to be immediate and always the same. But a word list alone misses unusual wording, and it can fire on harmless requests.

## Decision

- Code checks every caller turn for emergency and crisis phrases first. A match gets a fixed 911 or 988 script with no model call.
- The model has a `report_emergency` tool for what the list misses. The app still speaks the script.
- Either way, scheduling is locked for the rest of the call.
- Past events and administrative mentions ("my stroke last year", "my emergency contact") don't count.

## Alternatives

- **Leave it to the model.** It did well on the crisis wordings we tried, but its answers are not guaranteed.
- **Match the words anywhere.** This was the first version. "Poison ivy" got the 911 script.

## What it costs

A false alarm still ends scheduling for that call. That is deliberate: it is better to escalate too often than too rarely. Only the phrasings in the tests have been checked.

## Evidence

- Code: `detect_emergency` in [`guardrails.py`](../../src/clinic_agent/agent/guardrails.py), `flag_emergency` in [`state.py`](../../src/clinic_agent/agent/state.py)
- Tests: [`test_emergencies.py`](../../tests/test_emergencies.py)
- Notes: [emergencies, handoffs and outages](../../ENGINEERING_NOTES.md#emergencies-handoffs-and-outages-cp7-implemented-and-tested)
