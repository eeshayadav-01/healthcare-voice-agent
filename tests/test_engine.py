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


async def verify(engine, identity=MARIA_1):
    """Turns 1-2: the caller gives name and DOB, hears the identity read-back, says yes."""
    engine.provider.script[:0] = [[("verify_patient", identity)]]
    res = await engine.handle("Hi, it's Maria Garcia, March 14 1985")
    assert res.awaiting_confirmation == pending_id(engine) and "Is that right?" in res.reply
    engine.mark_delivered(res.awaiting_confirmation)
    engine.provider.script[:0] = [[("confirm_operation", {"operation_id": pending_id(engine)})], "Thanks, Maria. What can I do for you?"]
    res = await engine.handle("Yes, that's right.")
    assert engine.state.is_verified, res
    return res


async def propose(engine, service, conn):
    """Verify, then propose a booking (its read-back not yet delivered); return the slot id."""
    await verify(engine)
    slot = free_slot_ids(service)[0]
    engine.provider.script[:0] = [[("book_appointment", {"slot_id": slot, "visit_type": "follow_up"})]]
    res = await engine.handle("Book a follow-up Monday at 8")
    assert res.awaiting_confirmation == pending_id(engine)
    assert res.reply == engine.state.pending.read_back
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
    op = pending_id(engine)
    # Transport never reported delivery (e.g. caller barged in mid read-back).
    engine.provider.script += [[("confirm_operation", {"operation_id": op})], "Let me repeat that."]
    res = await engine.handle("yes")
    assert res.tool_calls[-1]["code"] == "STALE_CONFIRMATION"
    assert booked_count(conn) == before


async def test_hedged_yes_is_not_confirmation(app, faq, clock, service, conn):
    engine, _ = make_engine(app, faq, clock, [])
    before = booked_count(conn)
    await propose(engine, service, conn)
    engine.mark_delivered(op := pending_id(engine))
    engine.provider.script += [[("confirm_operation", {"operation_id": op})], "Which time instead?"]
    res = await engine.handle("Yes, but actually make it 3 PM instead")
    assert res.tool_calls[-1]["code"] == "STALE_CONFIRMATION"
    assert booked_count(conn) == before


async def test_model_cannot_propose_and_confirm_in_one_turn(app, faq, clock, service, conn):
    # A proposal ends the model's turn: it gets no further round in which to confirm.
    engine, provider = make_engine(app, faq, clock, [])
    await verify(engine)
    before = booked_count(conn)
    slot = free_slot_ids(service)[0]
    engine.provider.script += [
        [("book_appointment", {"slot_id": slot, "visit_type": "follow_up"})],
        lambda: [("confirm_operation", {"operation_id": pending_id(engine)})],
        "Done!",
    ]
    res = await engine.handle("Yes, book Monday at 8")
    assert [c["tool"] for c in res.tool_calls] == ["book_appointment"]
    assert res.reply == engine.state.pending.read_back
    assert len(provider.script) == 2  # the scripted confirm was never requested
    assert booked_count(conn) == before


async def test_confirm_in_the_same_round_as_the_proposal_is_refused(app, faq, clock, service, conn):
    engine, _ = make_engine(app, faq, clock, [])
    await verify(engine)
    before = booked_count(conn)
    slot = free_slot_ids(service)[0]
    engine.provider.script += [[
        ("book_appointment", {"slot_id": slot, "visit_type": "follow_up"}),
        ("confirm_operation", {"operation_id": "op_guess"}),
    ]]
    res = await engine.handle("Yes, book Monday at 8")
    assert res.tool_calls[-1]["ok"] is False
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
        lambda: [("confirm_operation", {"operation_id": old})],
        "Sorry, let me re-check.",
    ]
    res = await engine.handle("Actually, make it 8:30")
    assert res.awaiting_confirmation and res.awaiting_confirmation != old
    engine.mark_delivered(res.awaiting_confirmation)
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


async def test_proposal_reply_is_always_the_read_back_not_model_text(app, faq, clock, service, conn):
    # Before CP6 the model wrote the read-back, and a reply that omitted the
    # provider, day and time could still be confirmed. Now the engine speaks
    # the read-back from validated data, and a model question asked in the
    # same turn is never spoken.
    engine, provider = make_engine(app, faq, clock, [])
    await verify(engine)
    slot = free_slot_ids(service)[0]
    engine.provider.script += [
        [("book_appointment", {"slot_id": slot, "visit_type": "follow_up"})],
        "Before I book that, is this about a new problem?",  # no provider, day or time spoken
    ]
    res = await engine.handle("a follow-up Monday at 8 please")
    op = engine.state.pending
    assert res.reply == op.read_back and "Dr. " in res.reply and "Shall I go ahead?" in res.reply
    assert provider.script == ["Before I book that, is this about a new problem?"]  # never requested
    assert engine.history[-1] == {"role": "assistant", "content": op.read_back}
    assert_history_valid(engine.history)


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
    transport = FaultyTransport(httpx.ASGITransport(app=app), "/patients/verify", "before", times=2)
    engine, provider = make_engine(app, faq, clock, [[("verify_patient", MARIA_1)]], transport=transport)
    res = await engine.handle("Maria Garcia, March 14 1985")
    assert res.tool_calls[0]["ok"] and res.awaiting_confirmation  # proposing makes no backend call
    engine.mark_delivered(op := res.awaiting_confirmation)
    engine.provider.script += [[("confirm_operation", {"operation_id": op})], "Our system is down, sorry."]
    res = await engine.handle("yes")
    assert res.tool_calls[0]["code"] == "BACKEND_FAILURE"
    assert not engine.state.is_verified
    assert engine.state.failures["verify_identity"] == 0  # an outage is not a failed attempt


async def test_after_transfer_session_is_over(app, faq, clock):
    engine, _ = make_engine(app, faq, clock, [
        [("transfer_to_staff", {"reason": "caller_requested", "caller_intent": "talk to a person",
                                "outstanding_issue": "wants a human"})],
        "I've passed your request to the front desk.",
    ])
    res = await engine.handle("let me talk to a real person about my bill")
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
    assert not guardrails.is_affirmation(text, "book")


# The live eval's scripted caller says these; real callers do too.
@pytest.mark.parametrize("text", ["Yes, please go ahead.", "Yes, that's right, go ahead.", "Please.", "Yes go ahead please"])
def test_polite_confirmations(text):
    assert guardrails.is_affirmation(text)


@pytest.mark.parametrize(
    ("text", "action", "expected"),
    [
        ("Yes, please cancel it.", "cancel", True),
        ("Yes, please cancel it.", "book", False),  # names a different action
        ("Go ahead and book it", "book", True),
        ("Book it", "cancel", False),
        ("Yes, move it", "reschedule", True),
        ("Yes, cancel it", None, False),
        ("Yes, cancel it and book Friday", "cancel", False),
    ],
)
def test_naming_the_action_counts_only_for_that_action(text, action, expected):
    assert guardrails.is_affirmation(text, action) is expected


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


# ------------------------------------ cancelled proposals are explained (CP6)


def last_user_text(provider) -> str:
    """The caller's message (plus any system note) in the latest turn, skipping tool results."""
    for msg in reversed(provider.calls[-1]):
        content = msg["content"]
        if msg["role"] == "user" and (isinstance(content, str) or content[0].get("type") == "text"):
            return content if isinstance(content, str) else " ".join(b["text"] for b in content)
    return ""


async def test_interruption_cancels_the_proposal_and_the_model_is_told(app, faq, clock, service, conn):
    # Manual test issue 2: the model was never told, kept re-confirming and hung up.
    engine, provider = make_engine(app, faq, clock, [])
    await propose(engine, service, conn)
    op = pending_id(engine)
    engine.mark_interrupted(op)
    assert engine.state.pending is None and engine.state.invalidated[op] == "interrupted"
    engine.provider.script += ["Sorry, go ahead."]
    await engine.handle("wait, what time was that")
    assert "interrupted the read-back" in last_user_text(provider)


async def test_a_no_cancels_the_proposal_and_the_model_is_told(app, faq, clock, service, conn):
    engine, provider = make_engine(app, faq, clock, [])
    await propose(engine, service, conn)
    engine.mark_delivered(op := pending_id(engine))
    engine.provider.script += ["No problem. What would work better?"]
    await engine.handle("No, not Monday")
    assert engine.state.invalidated[op] == "not_confirmed"
    assert "did not answer the read-back with a clear yes" in last_user_text(provider)


async def test_an_empty_turn_ends_the_confirmation_window(app, faq, clock, service, conn):
    engine, provider = make_engine(app, faq, clock, [])
    before = booked_count(conn)
    await propose(engine, service, conn)
    engine.mark_delivered(op := pending_id(engine))
    assert (await engine.handle("")).reply  # silence / nothing recognised
    engine.provider.script += [[("confirm_operation", {"operation_id": op})], "Hmm."]
    res = await engine.handle("yes")
    assert res.tool_calls[-1]["code"] == "STALE_CONFIRMATION" and booked_count(conn) == before
    assert "clear yes" in last_user_text(provider) or "not acted on" in last_user_text(provider)


async def test_identity_read_back_answered_with_a_correction_verifies_nobody(app, faq, clock):
    engine, _ = make_engine(app, faq, clock, [[("verify_patient", {"full_name": "Maria Gracia", "date_of_birth": "1985-03-14"})]])
    res = await engine.handle("Maria Gracia, March 14 1985")
    engine.mark_delivered(op := res.awaiting_confirmation)
    engine.provider.script += [[("confirm_operation", {"operation_id": op})], "Sorry, could you spell that?"]
    res = await engine.handle("No, it's Garcia, G A R C I A")
    assert res.tool_calls[-1]["code"] == "STALE_CONFIRMATION"
    assert not engine.state.is_verified and engine.state.failures["verify_identity"] == 0


# Found in the live CP6 session: a natural answer to the identity read-back.
@pytest.mark.parametrize("text", ["Yes that's me.", "That's me", "Yep, it's me", "Yes, that is me, thanks"])
def test_thats_me_confirms_an_identity_read_back(text):
    assert guardrails.is_affirmation(text, "verify")
    assert guardrails.is_affirmation(text, "register")


@pytest.mark.parametrize("action", ["book", "cancel", "reschedule", None])
def test_thats_me_is_not_a_yes_to_an_appointment_read_back(action):
    assert not guardrails.is_affirmation("Yes that's me", action)
