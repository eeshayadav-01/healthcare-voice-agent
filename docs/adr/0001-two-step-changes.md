# 1. Separate proposing a change from committing it

- **Date:** 2026-12-09, tightened 2026-12-15
- **Reasoning:** documented during development. In the engineering notes from the first milestone (`67ae63e`) and the rework (`5c2cd33`).

## Context

A language model can call a booking tool before the caller has agreed, or treat an unrelated "yes" as consent. A prompt can discourage this but cannot prevent it.

The first version already separated proposals from commits, but a code review and a manual test showed that its authorization rule was too permissive. Any reply counted as the read-back, and a yes could confirm the operation several turns later.

## Decision

The model can only propose a change. The application then:

1. ends the model's turn and speaks a read-back generated from validated data;
2. keeps the proposal only into the caller's next turn, and only if the read-back was delivered in full;
3. commits only if a deterministic check classifies that entire turn as an unambiguous yes.

Any other response cancels the proposal, and the model is told why.

## Alternatives

- **Let the model obtain confirmation in its own words.** The prompt still instructs the model to wait for a clear yes, but this is not the enforcement mechanism.
- **Accept any reply that begins with "yes".** This was the first implementation. "Yes, the Thursday one" and "Sure, let me grab a pen" do not constitute consent to the operation.

## Trade-offs

An unrecognized form of yes cancels the proposal and requires another read-back, which costs a turn. The alternative error, a false yes, would produce an incorrect booking.

## Evidence

- Code: [`state.py`](../../src/clinic_agent/agent/state.py) (`begin_turn`), [`guardrails.py`](../../src/clinic_agent/agent/guardrails.py) (`is_affirmation`), [`engine.py`](../../src/clinic_agent/agent/engine.py)
- Tests: [`test_engine.py`](../../tests/test_engine.py), such as `test_yes_to_a_later_question_does_not_confirm_an_earlier_read_back`
- Notes: [section 4](../../ENGINEERING_NOTES.md#4-safety-invariants-and-how-each-is-enforced-m1--cp2cp4-tested)
