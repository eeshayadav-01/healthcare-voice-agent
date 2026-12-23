"""CP7 handoffs: offering a handoff is not recording one.

Manual test issue 3: recording a handoff ended the call, and the model
recorded them without asking (calls 4, 5, 8, 9, 10), once while its reply
was asking "what day or time works best?". Since CP7 a handoff is recorded
only when the caller asked for a person (this turn or the one before), or
said yes to the app's own offer; and a call never ends on a question.
"""

import json

import pytest

from clinic_agent.agent import guardrails
from clinic_agent.agent.engine import AFTER_TRANSFER, NOTHING_PASSED_ON, ConversationEngine
from clinic_agent.agent.llm import LLMUnavailable, ScriptedProvider

from clinic_agent.tools.executor import HANDOFF_OFFER, HANDOFF_TOPIC

from .conftest import FaultyTransport, confirm, make_executor, verify
from .test_engine import assert_history_valid, make_engine
from .test_executor import code, propose_booking
from .test_outages import asgi

pytestmark = pytest.mark.anyio

TRANSFER = {
    "reason": "repeated_failure",
    "caller_intent": "Check an upcoming appointment",
    "outstanding_issue": "Caller could not be verified",
}
REQUESTED = {**TRANSFER, "reason": "caller_requested", "outstanding_issue": "Caller asked for a person"}


def handoffs(conn) -> int:
    return conn.execute("SELECT COUNT(*) FROM handoffs").fetchone()[0]


# ---------------------------------------------------- caller's own words


@pytest.mark.parametrize(
    "text",
    [
        "Can I talk to a real person?",
        "let me talk to a real person",
        "I want to speak with someone at the front desk",
        "I'd like to speak to a human",
        "transfer me please",
        "can you connect me to the front desk",
        "can I get a real person",
        "get me a person",
        "just give me a human",
        "please have someone call me back",
        "operator",
        "representative please",
    ],
)
def test_requests_for_a_person(text):
    assert guardrails.is_handoff_request(text)


@pytest.mark.parametrize(
    "text",
    [
        "is the front desk open on Saturday",
        "do you have anyone available Friday afternoon",
        "I need someone to look at my knee",
        "who should I talk to about my test results",
        "is this a real person?",
        "I'll talk to my husband and call back",
        "can you get me an appointment",
        "give me the first one",
        "yes",
    ],
)
def test_not_requests_for_a_person(text):
    assert not guardrails.is_handoff_request(text)


# ------------------------------------------------------------- executor


@pytest.mark.parametrize("args", [TRANSFER, REQUESTED])  # the model's stated reason grants nothing
async def test_without_a_request_the_tool_only_offers(executor, conn, args):
    executor.state.begin_turn(affirmed=False)
    result = await executor.execute("transfer_to_staff", args)
    assert result["status"] == "awaiting_confirmation"
    assert "front desk" in result["read_back"] and result["read_back"].endswith("?")
    assert handoffs(conn) == 0 and not executor.state.transferred


async def test_an_offer_is_recorded_after_a_yes(executor, conn):
    offer = await executor.execute("transfer_to_staff", TRANSFER)
    done = await confirm(executor, offer["operation_id"])
    assert done["status"] == "handoff_recorded"
    assert executor.state.transferred and handoffs(conn) == 1


async def test_an_offer_without_a_yes_records_nothing(executor, conn):
    offer = await executor.execute("transfer_to_staff", TRANSFER)
    result = await confirm(executor, offer["operation_id"], yes=False)
    assert code(result) == "STALE_CONFIRMATION"
    assert handoffs(conn) == 0 and not executor.state.transferred


async def test_an_offer_cannot_be_accepted_in_the_turn_it_was_made(executor, conn):
    offer = await executor.execute("transfer_to_staff", TRANSFER)
    executor.state.mark_presented(offer["operation_id"])
    result = await executor.execute("confirm_operation", {"operation_id": offer["operation_id"]})
    assert code(result) == "CONFIRMATION_REQUIRED" and handoffs(conn) == 0


async def test_an_explicit_request_is_recorded_at_once(executor, conn):
    executor.state.begin_turn(affirmed=False)
    executor.state.note_handoff_request()
    result = await executor.execute("transfer_to_staff", REQUESTED)
    assert result["status"] == "handoff_recorded" and handoffs(conn) == 1


async def test_a_request_covers_the_next_turn_but_not_later(executor, conn):
    st = executor.state
    st.begin_turn(affirmed=False)
    st.note_handoff_request()
    st.begin_turn(affirmed=False)  # the agent asked what it is about; this is the answer
    st.begin_turn(affirmed=False)  # one more turn: the request no longer counts
    result = await executor.execute("transfer_to_staff", REQUESTED)
    assert result["status"] == "awaiting_confirmation" and handoffs(conn) == 0


async def test_handoff_records_trusted_state_for_a_verified_caller(executor, service, conn):
    await propose_booking(executor, service)
    offer = await executor.execute("transfer_to_staff", TRANSFER)  # supersedes the booking proposal
    done = await confirm(executor, offer["operation_id"])
    assert done["status"] == "handoff_recorded"
    assert "do not claim a staff member is on the line" in done["message"]
    row = conn.execute("SELECT * FROM handoffs").fetchone()
    assert row["session_id"] == executor.state.session_id
    assert '"verified_patient_id": 1' in row["summary_json"]


async def test_handoff_still_possible_after_an_emergency_or_a_lockout(executor, conn):
    executor.state.flag_emergency()
    executor.state.failures["verify_identity"] = 2
    offer = await executor.execute("transfer_to_staff", TRANSFER)
    assert (await confirm(executor, offer["operation_id"]))["status"] == "handoff_recorded"


# ------------------------------------- the offer says why (CP7 live check)
# Call 3: after the second failed verification the model offered staff in the
# same turn. A proposal ends the turn with the app's read-back, so the caller
# heard the offer but was never told their details couldn't be verified.

BAD_ID = {"full_name": "Maria Garcia", "date_of_birth": "1985-03-15"}


async def offer(ex) -> str:
    res = await ex.execute("transfer_to_staff", TRANSFER)
    assert res["status"] == "awaiting_confirmation"
    return res["read_back"]


async def test_offer_after_a_failed_verification_says_so(executor):
    await verify(executor, BAD_ID)
    await verify(executor, BAD_ID)
    read_back = await offer(executor)
    assert read_back == "I wasn't able to verify your identity with those details. " + HANDOFF_OFFER


async def test_the_reason_is_only_for_the_turn_it_happened_in(executor):
    await verify(executor, BAD_ID)
    await verify(executor, BAD_ID)
    executor.state.begin_turn(affirmed=False)  # the model explained it then; this is a later turn
    assert await offer(executor) == HANDOFF_OFFER


async def test_a_plain_offer_has_no_reason(executor):
    assert await offer(executor) == HANDOFF_OFFER


async def test_offer_after_an_emergency_refusal_repeats_the_safety_advice(executor, service):
    await propose_booking(executor, service)
    executor.state.begin_turn(affirmed=False)
    executor.state.flag_emergency("medical")
    refused = await executor.execute("book_appointment", {"slot_id": 1, "visit_type": "follow_up"})
    assert code(refused) == "EMERGENCY_ACTIVE"
    read_back = await offer(executor)
    assert "call 911" in read_back and "can't book or change appointments" in read_back


async def test_offer_after_a_crisis_refusal_names_988(executor, service):
    await propose_booking(executor, service)
    executor.state.begin_turn(affirmed=False)
    executor.state.flag_emergency("crisis")
    await executor.execute("book_appointment", {"slot_id": 1, "visit_type": "follow_up"})
    assert "988" in await offer(executor)


@pytest.mark.parametrize(
    "mode, says, never",
    [
        ("before", "Your booking was not made", "couldn't confirm"),
        ("after", "couldn't confirm whether your booking went through", "was not made"),
    ],
)
async def test_offer_after_a_failed_commit_says_what_happened(app, faq, clock, service, mode, says, never):
    ex = make_executor(app, faq, clock, FaultyTransport(asgi(app), "/appointments", mode, times=2))
    op = await propose_booking(ex, service)
    assert code(await confirm(ex, op["operation_id"])) == "BACKEND_FAILURE"
    read_back = await offer(ex)
    assert says in read_back and never not in read_back and read_back.endswith(HANDOFF_OFFER)


async def test_offer_after_a_read_failure_says_the_system_is_down(app, faq, clock):
    ex = make_executor(app, faq, clock, FaultyTransport(asgi(app), "/patients", "before", times=2))
    assert code(await verify(ex, BAD_ID)) == "BACKEND_FAILURE"  # an outage, not a failed verification
    assert (await offer(ex)).startswith("Our clinic system isn't responding right now.")


async def test_offer_after_a_completed_change_keeps_the_confirmation(executor, service):
    op = await propose_booking(executor, service)
    assert (await confirm(executor, op["operation_id"]))["status"] == "completed"
    read_back = await offer(executor)
    assert "is booked." in read_back and read_back.endswith(HANDOFF_OFFER)


async def test_offer_after_an_unanswered_question_says_so(executor):
    res = await executor.execute("lookup_faq", {"question": "Do you offer acupuncture?"})
    assert res["found"] is False
    assert await offer(executor) == "I don't have that information. " + HANDOFF_OFFER


async def test_reasons_are_not_repeated(executor):
    executor.state.failures["verify_identity"] = 2
    executor.state.begin_turn(affirmed=False)
    assert code(await executor.execute("verify_patient", BAD_ID)) == "MAX_ATTEMPTS_EXCEEDED"
    assert code(await executor.execute("verify_patient", BAD_ID)) == "MAX_ATTEMPTS_EXCEEDED"
    read_back = await offer(executor)
    assert read_back.count("verify your identity") == 1


# --------------------------------------- the summary for staff (CP9)


def summary(conn) -> dict:
    return json.loads(conn.execute("SELECT summary_json FROM handoffs").fetchone()["summary_json"])


async def test_staff_see_the_steps_the_session_recorded(executor, conn):
    await verify(executor, BAD_ID)
    await verify(executor, BAD_ID)
    offer = await executor.execute("transfer_to_staff", TRANSFER)
    await confirm(executor, offer["operation_id"])
    assert summary(conn)["steps_attempted"] == [
        "verify_patient: read back",
        "confirm_operation (verify): IDENTITY_VERIFICATION_FAILED",
        "verify_patient: read back",
        "confirm_operation (verify): IDENTITY_VERIFICATION_FAILED",
    ]


async def test_repeated_steps_are_counted_and_the_list_is_bounded(executor, conn):
    for _ in range(3):
        await executor.execute("list_providers", {})
    executor.state.note_handoff_request()
    await executor.execute("transfer_to_staff", REQUESTED)
    assert summary(conn)["steps_attempted"] == ["list_providers: ok (3 times)"]


async def test_only_the_latest_steps_are_kept(executor, conn):
    for _ in range(15):
        await executor.execute("list_providers", {})
        await executor.execute("get_appointments", {})
    executor.state.note_handoff_request()
    await executor.execute("transfer_to_staff", REQUESTED)
    steps = summary(conn)["steps_attempted"]
    assert len(steps) == 20 and steps[-1] == "get_appointments: NOT_VERIFIED"


async def test_staff_see_that_the_assistant_itself_failed(app, faq, clock, conn):
    engine, _ = make_engine(app, faq, clock, [LLMUnavailable("timeout"), LLMUnavailable("http_529")])
    await engine.handle("hello")
    assert (await engine.handle("hello?")).ended
    assert summary(conn)["steps_attempted"] == ["llm_failure: http_529"]


async def test_the_model_no_longer_writes_the_steps(executor):
    result = await executor.execute("transfer_to_staff", {**TRANSFER, "steps_attempted": ["made up"]})
    assert code(result) == "VALIDATION_ERROR"


# --------------------------------------------------------------- engine


async def test_offer_is_spoken_by_the_app_and_does_not_end_the_call(app, faq, clock, conn):
    engine, provider = make_engine(app, faq, clock, [[("transfer_to_staff", TRANSFER)]])
    res = await engine.handle("I really can't remember which birthday I used")
    assert res.awaiting_confirmation and res.reply == engine.state.pending.read_back
    assert not res.ended and handoffs(conn) == 0

    engine.mark_delivered(op := res.awaiting_confirmation)
    provider.script += [[("confirm_operation", {"operation_id": op})], "I've passed your request to the front desk. Goodbye."]
    res = await engine.handle("yes please")
    assert res.ended and handoffs(conn) == 1


async def test_live_call_3_the_caller_hears_why_before_the_offer(app, faq, clock, conn):
    engine, provider = make_engine(app, faq, clock, [[("verify_patient", BAD_ID)]])
    engine.state.failures["verify_identity"] = 1  # the first wrong date of birth was earlier in the call
    res = await engine.handle("Maria Garcia, March 15 1985")
    engine.mark_delivered(op := res.awaiting_confirmation)
    provider.script += [[("confirm_operation", {"operation_id": op})], [("transfer_to_staff", TRANSFER)]]
    res = await engine.handle("yes")
    assert res.reply == "I wasn't able to verify your identity with those details. " + HANDOFF_OFFER
    assert res.awaiting_confirmation and not res.ended and handoffs(conn) == 0


async def test_a_declined_offer_keeps_the_call_going(app, faq, clock, conn):
    engine, provider = make_engine(app, faq, clock, [[("transfer_to_staff", TRANSFER)]])
    res = await engine.handle("I can't remember my date of birth on file")
    engine.mark_delivered(res.awaiting_confirmation)
    provider.script += ["No problem. Is there anything else I can help with?"]
    res = await engine.handle("no, I'll keep trying")
    assert not res.ended and handoffs(conn) == 0 and engine.state.pending is None
    provider.script += ["We're open 8 to 5."]
    res = await engine.handle("what are your hours")
    assert not res.ended and res.reply == "We're open 8 to 5."


async def test_request_then_one_question_then_recorded(app, faq, clock, conn):
    engine, provider = make_engine(app, faq, clock, ["Of course. Briefly, what is it about, so staff can follow up?"])
    res = await engine.handle("Can I talk to a real person?")
    assert not res.ended and handoffs(conn) == 0
    provider.script += [[("transfer_to_staff", REQUESTED)], "I've passed your request to the front desk. Goodbye."]
    res = await engine.handle("It's about a bill I got")
    assert res.ended and handoffs(conn) == 1


async def test_the_call_never_ends_on_a_question(app, faq, clock, conn):
    engine, _ = make_engine(app, faq, clock, [
        [("lookup_faq", {"question": "What are your hours?"}), ("transfer_to_staff", REQUESTED)],
        "I've passed your request to the front desk. What day or time works best for a callback?",
    ])
    res = await engine.handle("let me talk to a real person about my bill")
    assert res.ended and handoffs(conn) == 1
    assert res.reply == AFTER_TRANSFER and "?" not in res.reply


async def test_a_recorded_handoff_ends_the_turn_with_the_apps_closing(app, faq, clock, conn):
    # CP9: the closing used to cost another model call, on the slowest turns of the call.
    engine, provider = make_engine(app, faq, clock, [[("transfer_to_staff", REQUESTED)], "not needed"])
    res = await engine.handle("I want to speak with someone at the front desk about my bill")
    assert res.ended and handoffs(conn) == 1 and res.reply == AFTER_TRANSFER
    assert provider.script == ["not needed"]  # no second model call
    assert_history_valid(engine.history)
    assert engine.history[-1] == {"role": "assistant", "content": AFTER_TRANSFER}


async def test_the_closing_says_what_happened_earlier_in_the_turn(app, faq, clock, conn, service):
    ex = make_executor(app, faq, clock)
    op = await propose_booking(ex, service)
    provider = ScriptedProvider([
        [("confirm_operation", {"operation_id": op["operation_id"]}), ("transfer_to_staff", REQUESTED)],
    ])
    engine = ConversationEngine(provider, ex)
    engine.mark_delivered(op["operation_id"])
    engine.state.handoff_requested_turn = engine.state.turn  # they asked for a person just before
    res = await engine.handle("yes")
    assert res.ended and handoffs(conn) == 1
    assert "is booked." in res.reply and res.reply.endswith(AFTER_TRANSFER) and res.reply.count("is booked.") == 1


async def test_a_question_answered_in_the_same_turn_is_not_lost(app, faq, clock, conn):
    # "What are your hours? And I want a person": the fixed closing would drop the answer.
    closing = "We're open 8 to 5. I've passed your request to our front desk staff, and they will follow up. Goodbye."
    engine, _ = make_engine(app, faq, clock, [
        [("lookup_faq", {"question": "What are your hours?"}), ("transfer_to_staff", REQUESTED)], closing,
    ])
    res = await engine.handle("What are your hours? And I want to speak with someone at the front desk about my bill")
    assert res.ended and res.reply == closing


async def test_a_degraded_turn_after_a_recorded_handoff_does_not_ask_a_question(app, faq, clock, conn):
    # Found in review: an empty reply after the handoff fell back to "Could you say that again?" and ended the call.
    engine, _ = make_engine(app, faq, clock, [
        [("lookup_faq", {"question": "What are your hours?"}), ("transfer_to_staff", REQUESTED)], "",
    ])
    res = await engine.handle("let me talk to a real person about my bill")
    assert res.ended and handoffs(conn) == 1 and "?" not in res.reply


# ------------------------------- what is it about? (voice test of 2026-12-22)
# "Can I talk to a real person" was recorded and the call ended at once: the
# prompt said to ask what it was about first, but nothing enforced it.


@pytest.mark.parametrize(
    ("text", "given"),
    [
        ("Can I talk to a real person about a bill?", True),
        ("I want to speak with someone regarding my test results", True),
        ("get me a person because my refill is late", True),
        ("Can I talk to a real person", False),
        ("I want to speak with someone at the front desk", False),
        ("This is ridiculous, get me a person", False),
        ("I need to talk to someone about something", False),
        ("Can I talk to someone about it", False),
    ],
)
def test_whether_a_request_says_what_it_is_about(text, given):
    assert guardrails.handoff_topic_given(text) is given


async def test_a_bare_request_is_asked_what_it_is_about_before_it_is_recorded(app, faq, clock, conn):
    engine, provider = make_engine(app, faq, clock, [[("transfer_to_staff", REQUESTED)], "not needed"])
    res = await engine.handle("Can I talk to a real person")
    assert res.reply == HANDOFF_TOPIC and res.reply.endswith("?")
    assert not res.ended and handoffs(conn) == 0 and provider.script == ["not needed"]
    assert_history_valid(engine.history)

    provider.script[:] = [[("transfer_to_staff", REQUESTED)]]
    res = await engine.handle("A billing question")
    assert res.ended and handoffs(conn) == 1 and res.reply == AFTER_TRANSFER


async def test_the_topic_is_asked_only_once(app, faq, clock, conn):
    engine, provider = make_engine(app, faq, clock, [[("transfer_to_staff", REQUESTED)]])
    await engine.handle("Can I talk to a real person")
    provider.script += [[("transfer_to_staff", REQUESTED)]]
    res = await engine.handle("Just get me a person")
    assert res.ended and handoffs(conn) == 1


async def test_the_topic_is_not_asked_again_if_the_model_asked(app, faq, clock, conn):
    engine, provider = make_engine(app, faq, clock, ["Of course. What is it about?"])
    await engine.handle("Can I talk to a real person")
    provider.script += [[("transfer_to_staff", REQUESTED)]]
    res = await engine.handle("I just want to talk to a person")
    assert res.ended and handoffs(conn) == 1


async def test_after_an_emergency_the_topic_is_not_asked(app, faq, clock, conn):
    engine, provider = make_engine(app, faq, clock, [])
    await engine.handle("I'm having chest pain right now")
    provider.script += [[("transfer_to_staff", REQUESTED)]]
    res = await engine.handle("get me a person")
    assert res.ended and handoffs(conn) == 1


async def test_an_answer_in_the_same_turn_is_kept_when_the_topic_is_asked(app, faq, clock, conn):
    reply = "We're open 8 to 5. What would you like to talk to staff about?"
    engine, _ = make_engine(app, faq, clock, [
        [("lookup_faq", {"question": "What are your hours?"}), ("transfer_to_staff", REQUESTED)], reply,
    ])
    res = await engine.handle("What are your hours? And can I talk to a real person?")
    assert res.reply == reply and not res.ended and handoffs(conn) == 0


async def test_the_topic_question_starts_with_what_the_caller_must_hear(app, faq, clock, conn):
    engine, _ = make_engine(app, faq, clock, [[("transfer_to_staff", REQUESTED)]])
    engine.state.note_for_caller("Your booking was not made.")
    engine.state.caller_notes_turn = 1  # noted in the turn about to start
    res = await engine.handle("get me a person")
    assert res.reply == "Your booking was not made. " + HANDOFF_TOPIC


# ------------------------------ saying staff were told when they were not (review of PR #9)


@pytest.mark.parametrize(("text", "claim"), [
    ("I'll send you to our front desk now, and they'll follow up.", True),
    ("I've passed that on to our staff.", True),
    ("Let me transfer you to the front desk.", True),
    ("Someone will call you back.", True),
    ("Would you like me to pass this to our front desk?", False),
    ("I can pass your request to our front desk.", False),
    ("If you'd like, I'll pass it to our staff.", False),
    ("I couldn't pass your request to our staff.", False),
    ("I'll send you a reminder.", False),
])
def test_claims_are_told_from_offers(text, claim):
    assert guardrails.claims_handoff(text) is claim


CLAIM = "I don't see any appointments. I'll send you to our front desk now."


async def test_a_claim_with_nothing_recorded_is_not_spoken(app, faq, clock, conn):
    engine, _ = make_engine(app, faq, clock, [CLAIM, "I don't see any appointments. Can I help with anything else?"])
    res = await engine.handle("cancel my appointment")
    assert res.reply == "I don't see any appointments. Can I help with anything else?" and handoffs(conn) == 0
    assert_history_valid(engine.history)


async def test_a_claim_can_be_put_right_with_a_real_offer(app, faq, clock, conn):
    engine, provider = make_engine(app, faq, clock, [CLAIM, [("transfer_to_staff", TRANSFER)]])
    res = await engine.handle("cancel my appointment")
    assert res.reply.endswith(HANDOFF_OFFER) and handoffs(conn) == 0
    engine.mark_delivered(res.awaiting_confirmation)
    provider.script += [[("confirm_operation", {"operation_id": res.awaiting_confirmation})]]
    assert (await engine.handle("yes")).ended and handoffs(conn) == 1


async def test_a_repeated_claim_is_replaced_by_the_truth(app, faq, clock, conn):
    engine, _ = make_engine(app, faq, clock, [CLAIM, CLAIM])
    res = await engine.handle("cancel my appointment")
    assert res.reply == NOTHING_PASSED_ON and handoffs(conn) == 0
    assert_history_valid(engine.history)
