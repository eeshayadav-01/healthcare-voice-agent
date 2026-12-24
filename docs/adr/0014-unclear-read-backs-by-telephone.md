# 14. Treat an unclear telephone read-back as not heard

- **Date:** 2026-12-23
- **Reasoning:** documented during development. In the engineering notes (`6cce9b2`, `5be12bf`).

## Context

On the telephone, a caller can speak while the agent speaks. A yes can therefore overlap the end of a read-back, and a speakerphone can return the agent's own words. Twilio confirms that playback finished, but sends the same confirmation when queued audio was discarded.

## Decision

A read-back counts as heard only if all of it was sent, it was not interrupted, Twilio confirmed the playback, and no words crossed its end. Anything unclear is read again once and then withdrawn.

Echo is recognized by comparing words and timing. Because that is an estimate, consent does not depend on it: on the telephone, confirmation questions contain no words that count as a yes, such as "Should I put this through?" instead of "Shall I go ahead?"

## Alternatives

- **Trust Twilio's playback confirmation.** It would accept a read-back that had been cut off.
- **Rely on echo recognition.** This was the first implementation. A review showed offline that a quiet echo could still confirm a change.

## Trade-offs

Some callers hear a read-back twice. Constant background speech can prevent a confirmation, in which case nothing is changed.

## Evidence

- Code: [`phone/call.py`](../../src/clinic_agent/phone/call.py), [`phone/echo.py`](../../src/clinic_agent/phone/echo.py)
- Tests: [`test_phone_call.py`](../../tests/test_phone_call.py)
- In a real call on 2026-12-23, an early yes stopped the read-back and changed nothing ([results](../PHONE.md#results-2026-12-23)). Echo on a speakerphone has been tested offline only.
