# 13. Use one call session for browser and telephone calls

- **Date:** 2026-12-23
- **Reasoning:** documented during development. In the engineering notes (`f71d893`, `6cce9b2`).

## Context

The rules of a call, such as when a read-back counts as heard, were partly in the web routes and partly in the page's JavaScript. A telephone call has neither. Its audio format, interruptions and playback reports also differ from the browser's.

## Decision

Move the rules of a call into `CallSession`, and make each transport carry only audio and events. The browser routes and the telephone code both call it. The conversation engine, guardrails, tool executor and spending limits are shared.

## Alternatives

- **A separate telephone agent.** The consent, identity and emergency rules would exist twice, and each fix would have to be made twice.

## Trade-offs

A change to `CallSession` affects both transports, so both must be tested. The refactor had to be completed before any telephone code could be written. Some shared modules remain in the `web` folder, because moving them would change many imports without changing behavior.

## Evidence

- Code: [`call_session.py`](../../src/clinic_agent/call_session.py), [`phone/call.py`](../../src/clinic_agent/phone/call.py), [`phone/routes.py`](../../src/clinic_agent/phone/routes.py)
- Tests: [`test_call_session.py`](../../tests/test_call_session.py), [`test_phone_call.py`](../../tests/test_phone_call.py)
- The same scripted calls gave identical responses, log events and spending totals before and after the refactor.
- Five real calls on 2026-12-23: [results](../PHONE.md#results-2026-12-23)
