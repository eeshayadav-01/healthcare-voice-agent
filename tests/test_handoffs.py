"""CP7 handoffs: offering a handoff is not recording one.

Manual test issue 3: recording a handoff ended the call, and the model
recorded them without asking (calls 4, 5, 8, 9, 10), once while its reply
was asking "what day or time works best?". Since CP7 a handoff is recorded
only when the caller asked for a person (this turn or the one before), or
said yes to the app's own offer; and a call never ends on a question.
"""

import pytest

from clinic_agent.agent import guardrails
from clinic_agent.agent.engine import AFTER_TRANSFER

from .conftest import confirm
from .test_engine import make_engine
from .test_executor import code, propose_booking

pytestmark = pytest.mark.anyio

TRANSFER = {
    "reason": "repeated_failure",
    "caller_intent": "Check an upcoming appointment",
    "steps_attempted": ["verification failed twice"],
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
        [("transfer_to_staff", REQUESTED)],
        "I've passed your request to the front desk. What day or time works best for a callback?",
    ])
    res = await engine.handle("let me talk to a real person")
    assert res.ended and handoffs(conn) == 1
    assert res.reply == AFTER_TRANSFER and "?" not in res.reply


async def test_a_closing_without_a_question_is_kept(app, faq, clock, conn):
    closing = "I've passed your billing question to our front desk staff, and they will follow up. Goodbye."
    engine, _ = make_engine(app, faq, clock, [[("transfer_to_staff", REQUESTED)], closing])
    res = await engine.handle("I want to speak with someone at the front desk")
    assert res.ended and res.reply == closing


async def test_a_degraded_turn_after_a_recorded_handoff_does_not_ask_a_question(app, faq, clock, conn):
    # Found in review: an empty reply after the handoff fell back to "Could you say that again?" and ended the call.
    engine, _ = make_engine(app, faq, clock, [[("transfer_to_staff", REQUESTED)], ""])
    res = await engine.handle("let me talk to a real person")
    assert res.ended and handoffs(conn) == 1 and "?" not in res.reply
