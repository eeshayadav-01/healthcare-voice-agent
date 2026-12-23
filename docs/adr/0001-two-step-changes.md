# 1. Changes are proposed first and committed only after a plain yes

- **Date:** 2026-12-09, tightened 2026-12-15
- **Reasoning:** documented at the time. In the engineering notes from the first milestone (`67ae63e`) and the rework (`5c2cd33`).

## Context

A language model can call a booking tool before the caller has agreed, or treat an unrelated "yes" as agreement. A prompt can ask it not to. It can't guarantee it.

The first version already split proposing from committing. A code review and a manual test then showed it was too loose: any reply counted as the read-back, and a yes could confirm it several turns later.

## Decision

The model can only propose a change. The application then:

1. ends the model's turn and speaks a read-back written from validated data;
2. keeps the proposal only into the caller's next turn, and only if the read-back was heard in full;
3. commits only if that whole turn is a plain yes, as judged by code.

Anything else cancels the proposal, and the model is told why.

## Alternatives

- **Let the model confirm in its own words.** Kept as the first line of defence in the prompt, but not as the guarantee.
- **Accept any reply that starts with "yes".** This was the first version. "Yes, the Thursday one" and "Sure, let me grab a pen" are not agreement.

## What it costs

An unusual way of saying yes cancels the proposal, so the caller hears the read-back again. That costs a turn. A false yes would be a wrong booking.

## Evidence

- Code: [`state.py`](../../src/clinic_agent/agent/state.py) (`begin_turn`), [`guardrails.py`](../../src/clinic_agent/agent/guardrails.py) (`is_affirmation`), [`engine.py`](../../src/clinic_agent/agent/engine.py)
- Tests: [`test_engine.py`](../../tests/test_engine.py), such as `test_yes_to_a_later_question_does_not_confirm_an_earlier_read_back`
- Notes: [section 4](../../ENGINEERING_NOTES.md#4-safety-invariants-and-how-each-is-enforced-m1--cp2cp4-tested)
