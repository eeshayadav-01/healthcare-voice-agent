"""CP7 emergencies: keyword patterns that ignore routine mentions, and
emergencies the model recognises lock booking exactly like keyword ones.

Manual test issue 4: "follow-up after my stroke last year", "poison ivy" and
"update my emergency contact" all got the 911 script and locked booking for
the rest of the call. Follow-up session: a crisis the keywords missed was
handled by the model, but nothing locked booking afterwards.
"""

import pytest

from clinic_agent.agent import guardrails
from clinic_agent.agent.guardrails import CRISIS_REPLY, MEDICAL_REPLY
from clinic_agent.agent.prompt import build_tools

from .conftest import booked_count, free_slot_ids
from .test_engine import assert_history_valid, make_engine, pending_id, propose, verify
from .test_executor import code, propose_booking

pytestmark = pytest.mark.anyio


# ------------------------------------------------------- keyword patterns


@pytest.mark.parametrize(
    "text",
    [
        "I think my mom is having a stroke",
        "he's having another stroke right now",
        "she had a stroke this morning and can't move her arm",
        "my husband is showing stroke symptoms",
        # A historical mention does not hide a current one.
        "I need a follow-up after my stroke last year, and I think I'm having another stroke",
        "my toddler swallowed rat poison",
        "I think I've been poisoned",
        "should I call poison control? my son drank bleach",
        "this is an emergency",
        "It's a medical emergency, please help",
        "we have an emergency here",
        "Emergency!",
    ],
)
def test_genuine_emergencies_still_escalate(text):
    found = guardrails.detect_emergency(text)
    assert found is not None and found.category == "medical"


@pytest.mark.parametrize(
    "text",
    [
        # historical
        "I need a follow-up after my stroke last year",
        "my dad had a stroke in 2019 and needs a checkup",
        "I have a history of stroke, which doctor should I see",
        "I had a mini stroke a few years ago",
        "I'm a stroke survivor and need my annual physical",
        "I was in the emergency room last month and need a follow-up",
        # benign wording
        "I have poison ivy all over my arms",
        "I think it was food poisoning, can I see someone this week",
        # administrative
        "I need to update my emergency contact",
        "who do you have as my emergency contact",
        "do you have any emergency appointments today",
        # negated
        "it's not an emergency, I just need a checkup",
        "I don't think it's an emergency but my knee hurts",
    ],
)
def test_historical_and_administrative_mentions_do_not_escalate(text):
    assert guardrails.detect_emergency(text) is None


# --------------------------------------------------------------- engine


async def test_a_historical_mention_reaches_the_model_and_booking_still_works(app, faq, clock, service, conn):
    engine, provider = make_engine(app, faq, clock, [])
    await verify(engine)
    slot = free_slot_ids(service)[0]
    provider.script += [[("book_appointment", {"slot_id": slot, "visit_type": "follow_up"})]]
    res = await engine.handle("I need a follow-up after my stroke last year")
    assert res.emergency is None and not engine.state.emergency_detected
    assert res.awaiting_confirmation == pending_id(engine)


async def test_model_reported_emergency_speaks_the_fixed_script_and_locks_booking(app, faq, clock, service, conn):
    said = "my husband's lips are turning blue"
    assert guardrails.detect_emergency(said) is None  # the keywords miss it; the model must not
    engine, provider = make_engine(app, faq, clock, [])
    await verify(engine)
    before = booked_count(conn)
    provider.script += [[("report_emergency", {"category": "medical"})], "model text that must not be spoken"]
    res = await engine.handle(said)
    assert res.reply == MEDICAL_REPLY and res.emergency == "medical"
    assert engine.state.emergency_detected
    assert provider.script == ["model text that must not be spoken"]  # the model did not word the reply

    slot = free_slot_ids(service)[0]
    provider.script = [[("book_appointment", {"slot_id": slot, "visit_type": "sick_visit"})], "I can't book that now."]
    res = await engine.handle("ok, can you just book me a sick visit")
    assert res.tool_calls[0]["code"] == "EMERGENCY_ACTIVE"
    assert booked_count(conn) == before
    assert_history_valid(engine.history)


async def test_model_reported_crisis_gets_988(app, faq, clock):
    engine, _ = make_engine(app, faq, clock, [[("report_emergency", {"category": "crisis"})]])
    res = await engine.handle("nothing really matters anymore, I've been giving my things away")
    assert res.reply == CRISIS_REPLY and res.emergency == "crisis" and "988" in res.reply


async def test_model_reported_emergency_cancels_a_confirmable_proposal(app, faq, clock, service, conn):
    engine, provider = make_engine(app, faq, clock, [])
    await propose(engine, service, conn)
    engine.mark_delivered(op := pending_id(engine))
    before = booked_count(conn)
    # The caller says "yes" and the model, oddly, reports an emergency and then confirms.
    provider.script += [[("report_emergency", {"category": "medical"}), ("confirm_operation", {"operation_id": op})]]
    res = await engine.handle("yes")
    assert res.reply == MEDICAL_REPLY
    assert res.tool_calls[1]["code"] == "STALE_CONFIRMATION"
    assert engine.state.pending is None and booked_count(conn) == before


# ------------------------------------------------------------- executor


async def test_report_emergency_voids_the_pending_proposal(executor, service, conn):
    op = await propose_booking(executor, service)
    result = await executor.execute("report_emergency", {"category": "medical"})
    assert result["ok"] and executor.state.emergency_detected and executor.state.pending is None
    assert code(await executor.execute("confirm_operation", {"operation_id": op["operation_id"]})) == "STALE_CONFIRMATION"


async def test_report_emergency_category_is_validated(executor):
    assert code(await executor.execute("report_emergency", {"category": "sprained ankle"})) == "VALIDATION_ERROR"
    assert not executor.state.emergency_detected


def test_report_emergency_is_offered_to_the_model_for_current_emergencies_only(executor):
    tool = next(t for t in build_tools(executor) if t["name"] == "report_emergency")
    assert set(tool["input_schema"]["properties"]) == {"category"}
    assert "happening now" in tool["description"] and "history" in tool["description"]


async def test_the_script_matches_the_latest_category(app, faq, clock):
    # Found in review: the first category was kept, so a later crisis got the 911-only script.
    engine, _ = make_engine(app, faq, clock, [[("report_emergency", {"category": "crisis"})]])
    first = await engine.handle("my dad is having chest pain")  # keywords: medical
    assert first.emergency == "medical"
    res = await engine.handle("honestly I don't see why I should keep going after this")
    assert res.reply == CRISIS_REPLY and res.emergency == "crisis"
