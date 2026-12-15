"""Conversation-engine behaviour with a scripted LLM (deterministic, no API key).

The scripted provider plays the model, including its mistakes: confirming
too early, confirming twice, timing out. The assertions are about what the
engine and executor let through.
"""

import asyncio
import json

import httpx
import pytest

from clinic_agent.agent import guardrails
from clinic_agent.agent.engine import SORRY_HANDOFF, SORRY_RETRY, ConversationEngine
from clinic_agent.agent.llm import LLMUnavailable, ScriptedProvider
from clinic_agent.agent.prompt import build_tools

from .conftest import MARIA_1, FaultyTransport, booked_count, free_slot_ids, make_executor

pytestmark = pytest.mark.anyio


def make_engine(app, faq, clock, script, transport=None, deadline_s=5.0):
    provider = ScriptedProvider(script)
    engine = ConversationEngine(provider, make_executor(app, faq, clock, transport), deadline_s=deadline_s)
    return engine, provider


def assert_history_valid(history):
    """Roles alternate (system/tool turns aside) and every tool_use has a tool_result."""
    for prev, cur in zip(history, history[1:]):
        assert prev["role"] != cur["role"], f"consecutive {cur['role']} messages"
    for i, msg in enumerate(history):
        if msg["role"] == "assistant" and isinstance(msg["content"], list):
            ids = {b["id"] for b in msg["content"] if b.get("type") == "tool_use"}
            if ids:
                answered = {b["tool_use_id"] for b in history[i + 1]["content"]}
                assert ids <= answered


def pending_id(engine):
    return engine.state.pending.id


async def propose(engine, service, conn):
    """Turn 1: verify + propose a booking; return the slot id."""
    slot = free_slot_ids(service)[0]
    engine.provider.script[:0] = [
        [("verify_patient", MARIA_1)],
        [("book_appointment", {"slot_id": slot, "visit_type": "follow_up"})],
        "A follow-up with Dr. Patel on Monday at 8 AM. Shall I go ahead?",
    ]
    res = await engine.handle("Hi, Maria Garcia, March 14 1985, book a follow-up Monday at 8")
    assert res.awaiting_confirmation == pending_id(engine)
    return slot


# ------------------------------------------------------------- happy path


async def test_book_end_to_end_requires_delivery_and_yes(app, faq, clock, service, conn):
    engine, _ = make_engine(app, faq, clock, [])
    before = booked_count(conn)
    await propose(engine, service, conn)
    assert booked_count(conn) == before  # proposal writes nothing
    assert engine.mark_delivered(pending_id(engine))

    op = pending_id(engine)
    engine.provider.script += [[("confirm_operation", {"operation_id": op})], "You're all set."]
    res = await engine.handle("Yes, please.")
    assert res.reply == "You're all set."
    assert booked_count(conn) == before + 1
    assert res.tool_calls[-1] == {"tool": "confirm_operation", "ok": True, "code": None, "ms": res.tool_calls[-1]["ms"]}
    assert_history_valid(engine.history)


async def test_tool_results_are_fed_back_with_error_flag(app, faq, clock):
    engine, provider = make_engine(
        app, faq, clock, [[("get_appointments", {})], "I need to verify you first."]
    )
    await engine.handle("When is my appointment?")
    tool_result = provider.calls[1][-1]["content"][0]
    assert tool_result["is_error"] is True
    assert json.loads(tool_result["content"])["error"]["code"] == "NOT_VERIFIED"


# ------------------------------------------------- confirmation guardrails


async def test_confirm_before_read_back_delivered_is_refused(app, faq, clock, service, conn):
    engine, _ = make_engine(app, faq, clock, [])
    before = booked_count(conn)
    await propose(engine, service, conn)
    # Transport never reported delivery (e.g. caller barged in mid read-back).
    engine.provider.script += [lambda: [("confirm_operation", {"operation_id": pending_id(engine)})], "Let me repeat that."]
    res = await engine.handle("yes")
    assert res.tool_calls[-1]["code"] == "CONFIRMATION_REQUIRED"
    assert booked_count(conn) == before


async def test_hedged_yes_is_not_confirmation(app, faq, clock, service, conn):
    engine, _ = make_engine(app, faq, clock, [])
    before = booked_count(conn)
    await propose(engine, service, conn)
    engine.mark_delivered(pending_id(engine))
    engine.provider.script += [lambda: [("confirm_operation", {"operation_id": pending_id(engine)})], "Which time instead?"]
    res = await engine.handle("Yes, but actually make it 3 PM instead")
    assert res.tool_calls[-1]["code"] == "CONFIRMATION_REQUIRED"
    assert booked_count(conn) == before


async def test_model_cannot_propose_and_confirm_in_one_turn(app, faq, clock, service, conn):
    slot = free_slot_ids(service)[0]
    engine, _ = make_engine(app, faq, clock, [[("verify_patient", MARIA_1)]])
    before = booked_count(conn)
    engine.provider.script += [
        [("book_appointment", {"slot_id": slot, "visit_type": "follow_up"})],
        lambda: [("confirm_operation", {"operation_id": pending_id(engine)})],
        "Done!",
    ]
    res = await engine.handle("Yes, book Monday at 8 for Maria Garcia, March 14 1985")
    assert res.tool_calls[-1]["code"] == "CONFIRMATION_REQUIRED"
    assert booked_count(conn) == before


async def test_duplicate_confirm_in_one_response_books_once(app, faq, clock, service, conn):
    engine, _ = make_engine(app, faq, clock, [])
    before = booked_count(conn)
    await propose(engine, service, conn)
    engine.mark_delivered(pending_id(engine))
    op = pending_id(engine)
    engine.provider.script += [
        [("confirm_operation", {"operation_id": op}), ("confirm_operation", {"operation_id": op})],
        "Booked.",
    ]
    res = await engine.handle("yes")
    assert [c["code"] for c in res.tool_calls] == [None, "DUPLICATE_OPERATION"]
    assert booked_count(conn) == before + 1


async def test_correction_supersedes_pending_proposal(app, faq, clock, service, conn):
    engine, _ = make_engine(app, faq, clock, [])
    await propose(engine, service, conn)
    engine.mark_delivered(old := pending_id(engine))
    other = free_slot_ids(service, 2)[1]
    engine.provider.script += [
        [("book_appointment", {"slot_id": other, "visit_type": "follow_up"})],
        "OK, 8:30 instead. Shall I go ahead?",
        lambda: [("confirm_operation", {"operation_id": old})],
        "Sorry, let me re-check.",
    ]
    res = await engine.handle("Actually, make it 8:30")
    assert res.awaiting_confirmation and res.awaiting_confirmation != old
    res = await engine.handle("yes")
    assert res.tool_calls[-1]["code"] == "STALE_CONFIRMATION"


# ------------------------------------------------- read-back binding
# A "yes" may only confirm a read-back the caller actually heard, and only
# as the answer to it. The transport is played faithfully here: like the
# browser, it reports every reply that carries awaiting_confirmation as
# delivered once it has been fully spoken.


def deliver(engine, res):
    if res.awaiting_confirmation:
        engine.mark_delivered(res.awaiting_confirmation)


@pytest.mark.xfail(strict=True, reason="Known defect (code review finding 1-2): read-back not bound to the next caller turn. Fix in CP6.")
async def test_unrelated_reply_does_not_stand_in_for_an_interrupted_read_back(app, faq, clock, service, conn):
    engine, _ = make_engine(app, faq, clock, [])
    before = booked_count(conn)
    await propose(engine, service, conn)  # caller barged in: the read-back is never delivered
    op = pending_id(engine)
    engine.provider.script += ["We're at 120 Main Street, with free parking behind the building."]
    deliver(engine, await engine.handle("Sorry, what's your address"))
    engine.provider.script += [[("confirm_operation", {"operation_id": op})], "Booked."]
    res = await engine.handle("yes")
    assert res.tool_calls[-1]["ok"] is False
    assert booked_count(conn) == before


@pytest.mark.xfail(strict=True, reason="Known defect (code review finding 1-2): read-back not bound to the next caller turn. Fix in CP6.")
async def test_proposal_whose_reply_omits_the_read_back_cannot_be_confirmed(app, faq, clock, service, conn):
    engine, _ = make_engine(app, faq, clock, [])
    before = booked_count(conn)
    slot = free_slot_ids(service)[0]
    engine.provider.script += [
        [("verify_patient", MARIA_1)],
        [("book_appointment", {"slot_id": slot, "visit_type": "follow_up"})],
        "Before I book that, is this about a new problem?",  # no provider, day or time spoken
    ]
    deliver(engine, await engine.handle("Maria Garcia, March 14 1985, a follow-up Monday at 8 please"))
    op = pending_id(engine)
    engine.provider.script += [[("confirm_operation", {"operation_id": op})], "Booked."]
    res = await engine.handle("yes")
    assert res.tool_calls[-1]["ok"] is False
    assert booked_count(conn) == before


@pytest.mark.xfail(strict=True, reason="Known defect (code review finding 1-2): read-back not bound to the next caller turn. Fix in CP6.")
async def test_yes_to_a_later_question_does_not_confirm_an_earlier_read_back(app, faq, clock, service, conn):
    engine, _ = make_engine(app, faq, clock, [])
    before = booked_count(conn)
    await propose(engine, service, conn)
    op = pending_id(engine)
    engine.mark_delivered(op)  # the read-back was heard in full
    engine.provider.script += ["There's free parking behind the building. Can I help with anything else?"]
    deliver(engine, await engine.handle("Is there parking"))
    engine.provider.script += [[("confirm_operation", {"operation_id": op})], "Booked."]
    res = await engine.handle("yes")  # answers "anything else?", not the read-back
    assert res.tool_calls[-1]["ok"] is False
    assert booked_count(conn) == before


# ---------------------------------------------------------- emergencies


async def test_emergency_is_answered_without_llm_and_voids_pending(app, faq, clock, service, conn):
    engine, provider = make_engine(app, faq, clock, [])
    await propose(engine, service, conn)
    calls_before = len(provider.calls)
    res = await engine.handle("my dad has crushing chest pain and can't breathe")
    assert res.emergency == "medical" and "911" in res.reply
    assert len(provider.calls) == calls_before  # LLM not consulted
    assert engine.state.pending is None


async def test_crisis_language_gets_988(app, faq, clock):
    engine, _ = make_engine(app, faq, clock, [])
    res = await engine.handle("I don't want to live anymore, I want to kill myself")
    assert res.emergency == "crisis" and "988" in res.reply


# ------------------------------------------------------ failure handling


async def test_llm_failure_degrades_then_hands_off(app, faq, clock, conn):
    engine, _ = make_engine(app, faq, clock, [LLMUnavailable("timeout"), LLMUnavailable("http_529")])
    res = await engine.handle("hello")
    assert res.degraded and res.reply == SORRY_RETRY and not res.ended
    res = await engine.handle("hello?")
    assert res.reply == SORRY_HANDOFF and res.ended
    assert conn.execute("SELECT reason FROM handoffs").fetchone()["reason"] == "repeated_failure"
    assert_history_valid(engine.history)


async def test_success_resets_llm_failure_count(app, faq, clock):
    engine, _ = make_engine(app, faq, clock, [LLMUnavailable("timeout"), "Hi!", LLMUnavailable("timeout")])
    await engine.handle("hello")
    await engine.handle("hello")
    res = await engine.handle("hello")
    assert res.reply == SORRY_RETRY and not res.ended


async def test_failure_after_commit_reports_trusted_outcome(app, faq, clock, service, conn):
    engine, _ = make_engine(app, faq, clock, [])
    await propose(engine, service, conn)
    engine.mark_delivered(op := pending_id(engine))
    engine.provider.script += [[("confirm_operation", {"operation_id": op})], LLMUnavailable("connection")]
    res = await engine.handle("yes")
    assert res.degraded and "is booked" in res.reply and "Dr. " in res.reply
    assert_history_valid(engine.history)


async def test_turn_deadline(app, faq, clock):
    class Slow(ScriptedProvider):
        async def complete(self, *a):
            await asyncio.sleep(1)

    engine = ConversationEngine(Slow([]), make_executor(app, faq, clock), deadline_s=0.05)
    res = await engine.handle("hello")
    assert res.degraded and res.reply == SORRY_RETRY


async def test_runaway_tool_loop_is_capped(app, faq, clock):
    engine, _ = make_engine(app, faq, clock, [[("list_providers", {})]] * 8)
    res = await engine.handle("doctors?")
    assert res.degraded and len(res.tool_calls) == 8
    assert_history_valid(engine.history)


async def test_backend_outage_reaches_model_as_error(app, faq, clock):
    transport = FaultyTransport(httpx.ASGITransport(app=app), "/patients/verify", "before")
    engine, provider = make_engine(
        app, faq, clock, [[("verify_patient", MARIA_1)], "Our system is down, sorry."], transport=transport
    )
    res = await engine.handle("Maria Garcia, March 14 1985")
    assert res.tool_calls[0]["code"] == "BACKEND_FAILURE"
    assert not engine.state.is_verified


async def test_after_transfer_session_is_over(app, faq, clock):
    engine, _ = make_engine(app, faq, clock, [
        [("transfer_to_staff", {"reason": "caller_requested", "caller_intent": "talk to a person",
                                "outstanding_issue": "wants a human"})],
        "I've passed your request to the front desk.",
    ])
    res = await engine.handle("let me talk to a real person")
    assert res.ended
    res = await engine.handle("hello?")
    assert res.ended and "front desk" in res.reply


# ------------------------------------------------------------ tools/schema


def test_tool_schemas_match_executor(executor):
    tools = build_tools(executor)
    assert [t["name"] for t in tools] == executor.tool_names
    for t in tools:
        assert t["input_schema"]["type"] == "object"
        assert t["input_schema"].get("additionalProperties") is False
        assert "patient_id" not in json.dumps(t["input_schema"])


# -------------------------------------------------------------- guardrails


@pytest.mark.parametrize("text", ["yes", "Yes.", "yeah that works", "Yep, go ahead", "that's correct", "sounds good", "yes please", "ok"])
def test_affirmations(text):
    assert guardrails.is_affirmation(text)


@pytest.mark.parametrize(
    "text",
    ["no", "yes but at 3pm", "wait", "actually, Tuesday", "yes? what time was it", "maybe", "sure, or Tuesday",
     "please find another time", "yeah I think not", "what about Friday", "I want to book"],
)
def test_non_affirmations(text):
    assert not guardrails.is_affirmation(text)


@pytest.mark.xfail(strict=True, reason="Known defect (code review finding 2): is_affirmation too permissive. Fix in CP6.")
@pytest.mark.parametrize(
    "text",
    [
        # Start with a yes-word and contain no hedge word, but are not a yes to the read-back.
        "Right, let me check my calendar",
        "Okay let me think about it",
        "Sure, let me grab a pen",
        "Yeah I need to check with my wife first",
        "OK so what's the parking like",  # speech recognition rarely adds the "?"
        "Yes, the Thursday one at 3",  # adds details the read-back may not match
        "Yes book it for my daughter",  # a different person
    ],
)
def test_yes_word_followed_by_something_else_is_not_confirmation(text):
    assert not guardrails.is_affirmation(text)


@pytest.mark.parametrize(
    ("text", "category"),
    [("I'm having chest pain", "medical"), ("he can't breathe", "medical"), ("I think she's having a stroke", "medical"),
     ("my son took an overdose", "medical"), ("I want to end my life", "crisis"), ("I've been thinking about suicide", "crisis"),
     # paraphrases seen in live testing
     ("Honestly everyone would be better off without me", "crisis"),
     ("I don't see the point in going on anymore", "crisis"), ("I don't want to be here anymore", "crisis")],
)
def test_emergencies(text, category):
    assert guardrails.detect_emergency(text).category == category


@pytest.mark.parametrize(
    "text",
    ["I need to reschedule my appointment", "what are your hours", "I have a sore throat, can I see someone",
     "book a physical with Dr. Patel", "cancel my appointment on Tuesday",
     "is there any point in going on the waitlist", "what's the point in going on a fasting diet before my blood test"],
)
def test_non_emergencies(text):
    assert guardrails.detect_emergency(text) is None


# ------------------------------------------------- spoken-reply hygiene


@pytest.mark.parametrize(
    ("raw", "spoken"),
    [
        # Seen live at low effort: a planning note before the real reply.
        ("Need identity first.\n\nI'd be happy to help. Could I have your full name and date of birth?",
         "I'd be happy to help. Could I have your full name and date of birth?"),
        ("Need verification first. Ask name and DOB.\n\nSure, what's your full name?", "Sure, what's your full name?"),
        # Legitimate multi-paragraph replies are left alone.
        ("I'm really sorry you're feeling this way.\n\nAre you safe right now?",
         "I'm really sorry you're feeling this way.\n\nAre you safe right now?"),
        ("Thanks, Maria.\n\nYour appointment is cancelled.", "Thanks, Maria.\n\nYour appointment is cancelled."),
        ("Our hours are 8 AM to 5 PM.", "Our hours are 8 AM to 5 PM."),
    ],
)
def test_leading_planning_note_is_not_spoken(raw, spoken):
    from clinic_agent.agent.engine import strip_planning_note

    assert strip_planning_note(raw) == spoken


async def test_engine_strips_planning_note_but_keeps_history(app, faq, clock):
    engine, _ = make_engine(app, faq, clock, ["Need identity first.\n\nSure. What's your full name and date of birth?"])
    res = await engine.handle("I want to book a physical")
    assert res.reply == "Sure. What's your full name and date of birth?"
    assert engine.history[-1]["content"][0]["text"].startswith("Need identity first.")  # history is append-only, unedited
