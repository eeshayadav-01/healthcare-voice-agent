"""Regression tests for the pre-merge code review of 2026-12-22 (16 findings)."""

import json
from datetime import date, datetime, timedelta

import anthropic
import httpx
import pytest

from clinic_agent import config
from clinic_agent.agent import guardrails
from clinic_agent.agent.engine import AFTER_TRANSFER, SORRY_NO_HANDOFF, strip_planning_note
from clinic_agent.agent.llm import AnthropicProvider, LLMTurn, LLMUnavailable, ScriptedProvider
from clinic_agent.backend.api import create_app
from clinic_agent.backend.db import connect
from clinic_agent.backend.models import ClinicError
from clinic_agent.clock import CLINIC_TZ, FixedClock
from clinic_agent.config import Settings
from clinic_agent.tools.executor import _name_case
from clinic_agent.web.server import FaultSwitch, create_web_app

from .conftest import JAMES, MARIA_1, REF_DATE, FaultyTransport, booked_count, confirm, make_executor, verify
from .test_engine import assert_history_valid, make_engine, pending_id
from .test_executor import code
from .test_outages import asgi, propose_booking, _slot_of

pytestmark = pytest.mark.anyio

REQUESTED = {"reason": "caller_requested", "caller_intent": "ask about a bill", "outstanding_issue": "billing question"}


def handoffs(conn) -> list:
    return [r["reason"] for r in conn.execute("SELECT reason FROM handoffs")]


# ------------------------------------------------ handoffs and model failures


async def test_a_failure_handoff_that_was_not_recorded_is_not_promised(app, faq, clock, conn):
    switch = FaultSwitch(asgi(app))
    switch.down = True
    engine, _ = make_engine(app, faq, clock, [LLMUnavailable("timeout"), LLMUnavailable("timeout")], switch)
    await engine.handle("hello")
    res = await engine.handle("hello?")
    assert handoffs(conn) == []
    assert res.ended and res.reply == SORRY_NO_HANDOFF
    assert "passed your request" not in res.reply and "?" not in res.reply
    assert (await engine.handle("are you there")).reply == SORRY_NO_HANDOFF  # nor afterwards


async def test_one_call_records_one_handoff(app, faq, clock, conn):
    engine, _ = make_engine(app, faq, clock, [
        LLMUnavailable("timeout"),
        [("lookup_faq", {"question": "What are your hours?"}), ("transfer_to_staff", REQUESTED)], LLMUnavailable("timeout"),
    ])
    await engine.handle("hello")
    res = await engine.handle("What are your hours? And I want to talk to a person about my bill")
    assert handoffs(conn) == ["caller_requested"]
    assert res.ended and res.reply == AFTER_TRANSFER


class RawProvider(ScriptedProvider):
    """Also accepts a ready-made LLMTurn."""

    async def complete(self, system, messages, tools):
        if self.script and isinstance(self.script[0], LLMTurn):
            self.calls.append(list(messages))
            return self.script.pop(0)
        return await super().complete(system, messages, tools)


@pytest.mark.parametrize("stop_reason", ["refusal", "end_turn"])
async def test_an_empty_model_response_does_not_poison_the_history(app, faq, clock, stop_reason):
    engine, _ = make_engine(app, faq, clock, [])
    engine.provider = RawProvider([LLMTurn([], "", [], stop_reason), "How can I help?"])
    assert (await engine.handle("hello")).degraded
    assert (await engine.handle("hello again")).reply == "How can I help?"
    assert all(m["content"] for m in engine.history)  # the API rejects empty content
    assert_history_valid(engine.history)


async def test_repeated_empty_replies_reach_the_staff_handoff(app, faq, clock, conn):
    engine, _ = make_engine(app, faq, clock, ["", ""])
    assert not (await engine.handle("hello")).ended
    assert (await engine.handle("hello?")).ended
    assert handoffs(conn) == ["repeated_failure"]


# ------------------------------------------------------------- lost answers


@pytest.mark.parametrize("text", [
    "Dr. Patel has openings Tuesday at 9 AM, 10 AM, and 2 PM.\n\nWhich works best for you?",
    "The clinic is open Monday through Friday, 8 AM to 5 PM.\n\nAnything else?",
    "Parking is free behind the building.\n\nAnything else?",
    "Check-in opens at 7:45 AM.\n\nAnything else?",
])
def test_a_real_answer_is_not_taken_for_a_planning_note(text):
    assert strip_planning_note(text) == text


async def test_a_question_asked_along_with_a_request_is_answered_next_turn(app, faq, clock):
    engine, provider = make_engine(app, faq, clock, [
        [("lookup_faq", {"question": "Do you take Aetna?"}), ("verify_patient", MARIA_1)],
    ])
    res = await engine.handle("Do you take Aetna? This is Maria Garcia, March 14 1985, I want to cancel")
    assert res.awaiting_confirmation  # the read-back itself is unchanged
    assert res.reply == engine.state.pending.read_back
    engine.mark_delivered(pending_id(engine))
    provider.script += [[("confirm_operation", {"operation_id": pending_id(engine)})], "Yes, we take Aetna."]
    await engine.handle("Yes")
    said = provider.calls[-1][-3]["content"]
    assert said[0]["text"] == "Yes" and "lookup_faq" in said[1]["text"] and "not spoken" in said[1]["text"]
    provider.script += ["Sure."]
    await engine.handle("thanks")
    assert provider.calls[-1][-1]["content"] == "thanks"  # said once


async def test_looking_up_the_appointment_being_cancelled_is_not_a_lost_answer(app, faq, clock):
    from .test_engine import verify as verify_in_call

    engine, provider = make_engine(app, faq, clock, [])
    await verify_in_call(engine)
    provider.script += [[("get_appointments", {})], [("cancel_appointment", {"appointment_id": 1})]]
    await engine.handle("cancel my appointment")
    engine.mark_delivered(pending_id(engine))
    provider.script += ["Okay, I'll leave it."]
    await engine.handle("no")
    assert "not spoken" not in json.dumps(provider.calls[-1][-1]["content"])


# --------------------------------------------------------- what callers say


@pytest.mark.parametrize("text", [
    "I think my husband is suffering from a stroke right now",
    "he's suffering from a stroke",
    "she can't move her arm after a stroke this morning",
    "she's been confused since her stroke an hour ago",
])
def test_a_current_stroke_escalates(text):
    assert guardrails.detect_emergency(text)


@pytest.mark.parametrize("text", [
    "I'm recovering from a stroke and need a follow-up",
    "I need a follow-up after a stroke",
    "he has weakness from a previous stroke",
    "she still has trouble from the stroke last year",
])
def test_a_past_stroke_does_not_escalate(text):
    assert guardrails.detect_emergency(text) is None


@pytest.mark.parametrize("text", ["change it", "Change that.", "okay change that"])
def test_change_it_is_not_a_yes_to_a_reschedule(text):
    assert not guardrails.is_affirmation(text, "reschedule")


def test_move_it_is_still_a_yes_to_a_reschedule():
    assert guardrails.is_affirmation("yes, move it", "reschedule")


@pytest.mark.parametrize(("text", "name"), [
    ("B-E-C-K-E-R. I was born January 12th", "becker"),
    ("b e c k e r i was born january 12th", "becker"),
    ("L-E-E, a short one", "lee"),
    ("M-A-R-I-A Lopez", "maria"),
])
def test_a_word_after_a_spelling_does_not_spoil_it(text, name):
    assert name in guardrails.spelled_letters(text)


def test_a_spelled_name_followed_by_a_connecting_word_is_not_shortened():
    assert guardrails.spelled_letters("A N A and then L O P E Z") == ["ana", "lopez"]


@pytest.mark.parametrize("name", ["María García", "MARÍA GARCÍA", "Mari\u0301a Garci\u0301a"])
async def test_accents_do_not_fail_verification(executor, name):
    assert (await verify(executor, {**MARIA_1, "full_name": name})).get("verified")


async def test_a_caller_registered_with_an_accent_or_curly_apostrophe_can_verify(service):
    dob = date(1990, 5, 5)
    new = service.register_patient("José", "O\u2019Brien", dob, "555-0190", idempotency_key="accent-key-1")
    assert service.verify_patient("Jose O'Brien", dob)["patient_id"] == new["patient_id"]


@pytest.mark.parametrize(("raw", "cased"), [
    ("MARÍA", "María"), ("muñoz", "Muñoz"), ("O\u2019BRIEN", "O\u2019Brien"), ("NOAH", "Noah"), ("McDonald", "McDonald"),
])
def test_names_with_accents_are_capitalised(raw, cased):
    assert _name_case(raw) == cased


# ------------------------------------------------------------------- outages


async def test_the_outage_note_never_says_nothing_changed_when_that_is_unknown(app, faq, clock, service):
    switch = FaultSwitch(asgi(app))
    ex = make_executor(app, faq, clock, switch)
    op = await propose_booking(ex, service)
    slot = _slot_of(ex, op)
    switch.down, switch.mode = True, "lose_response"
    assert code(await confirm(ex, op["operation_id"])) == "BACKEND_FAILURE"
    ex.state.begin_turn(affirmed=False)
    switch.mode = "down"
    message = (await ex.execute("book_appointment", {"slot_id": slot, "visit_type": "follow_up"}))["error"]["message"]
    assert "Do not call more tools now" in message
    assert "that nothing was changed" not in message


# -------------------------------------------------------------- later slots


async def test_a_later_time_the_same_day_can_be_found(executor):
    day = {"visit_type": "follow_up", "start_date": "2027-01-12", "end_date": "2027-01-12", "provider": "Priya Patel"}
    first = await executor.execute("find_slots", day)
    assert first["total_available"] > len(first["slots"]) and "earliest_time" in first["message"]
    later = await executor.execute("find_slots", {**day, "earliest_time": "16:00"})
    assert later["slots"] and all(s["start_local"][11:16] >= "16:00" for s in later["slots"])


@pytest.mark.parametrize("bad", ["4 PM", "25:00", "16:00Z"])
async def test_a_malformed_time_is_refused(executor, bad):
    res = await executor.execute("find_slots", {
        "visit_type": "follow_up", "start_date": "2027-01-12", "end_date": "2027-01-12", "earliest_time": bad})
    assert code(res) == "VALIDATION_ERROR"


# -------------------------------------------------------------- credentials


@pytest.mark.parametrize("exc", [
    TypeError('"Could not resolve authentication method. Expected one of api_key..."'),
    anthropic.AnthropicError("profile unreadable"),
])
async def test_missing_credentials_are_a_model_failure_not_a_crash(exc):
    class Broken:
        class messages:
            @staticmethod
            async def create(**_):
                raise exc

    with pytest.raises(LLMUnavailable) as caught:
        await AnthropicProvider(client=Broken(), fallbacks=False).complete("S", [{"role": "user", "content": "hi"}], [])
    assert caught.value.kind == "auth"


async def test_other_type_errors_are_not_hidden():
    class Broken:
        class messages:
            @staticmethod
            async def create(**_):
                raise TypeError("a bug")

    with pytest.raises(TypeError):
        await AnthropicProvider(client=Broken(), fallbacks=False).complete("S", [{"role": "user", "content": "hi"}], [])


# ------------------------------------------------------- web app and database


@pytest.fixture
async def web(db_path, clock):
    app = create_web_app(Settings(db_path=db_path, reference_date=REF_DATE, enable_admin=True, backend_url=""), clock,
                         provider_factory=lambda: ScriptedProvider([]))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://demo.test") as c:
        yield c


@pytest.mark.parametrize("origin", ["https://evil.example", "null"])
async def test_other_sites_cannot_change_anything(web, origin):
    sid = (await web.post("/api/sessions")).json()["session_id"]
    for path in ("/api/reset", "/api/sessions"):
        assert (await web.post(path, headers={"Origin": origin})).status_code == 403
    assert (await web.get(f"/api/sessions/{sid}/state")).status_code == 200  # the call survived


async def test_the_page_itself_can_reset(web):
    assert (await web.post("/api/reset", headers={"Origin": "http://demo.test"})).status_code == 200


def open_at(path, when, reference_date=None):
    clock = FixedClock(datetime(*when, tzinfo=CLINIC_TZ))
    create_app(Settings(db_path=path, reference_date=reference_date, enable_admin=False, backend_url=""), clock)
    from clinic_agent.backend.service import ClinicService

    conn = connect(path)
    return conn, ClinicService(conn, clock)


def test_an_expired_schedule_is_extended_without_losing_records(tmp_path):
    path = tmp_path / "demo.db"
    conn, service = open_at(path, (2027, 1, 4, 7))
    new = service.register_patient("Ana", "Lopez", date(2000, 2, 2), "555-0199", idempotency_key="keep-me-1")
    old = booked_count(conn)
    conn, service = open_at(path, (2027, 1, 25, 10))
    assert service.find_slots(start_date=date(2027, 1, 25), end_date=date(2027, 2, 20))["total_available"] > 0
    james = service.verify_patient(JAMES["full_name"], date.fromisoformat(JAMES["date_of_birth"]))["patient_id"]
    assert len(service.list_appointments(james)) == 2
    assert service.verify_patient("Ana Lopez", date(2000, 2, 2))["patient_id"] == new["patient_id"]
    assert booked_count(conn) == old + 9


def test_the_last_evening_of_a_schedule_extends_from_the_next_day(tmp_path):
    path = tmp_path / "demo.db"
    open_at(path, (2027, 1, 4, 7))
    conn, service = open_at(path, (2027, 1, 15, 18))  # the tenth business day, after closing
    assert service.find_slots(start_date=date(2027, 1, 15), end_date=date(2027, 2, 10))["total_available"] > 0


def test_a_current_or_pinned_schedule_is_left_alone(tmp_path):
    path = tmp_path / "demo.db"
    conn, _ = open_at(path, (2027, 1, 4, 7))
    before = conn.execute("SELECT COUNT(*) FROM slots").fetchone()[0]
    open_at(path, (2027, 1, 6, 7))
    open_at(path, (2027, 3, 1, 7), reference_date=REF_DATE)
    assert conn.execute("SELECT COUNT(*) FROM slots").fetchone()[0] == before


def test_an_empty_anthropic_folder_is_not_a_sign_in(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "load_dotenv", lambda: None)
    for name in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_PROFILE", "ANTHROPIC_CONFIG_DIR"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / ".config" / "anthropic").mkdir(parents=True)
    assert not config.has_anthropic_credentials()


# ------------------------------------------------ leftovers of the PR #1 review


async def test_a_future_date_of_birth_is_judged_by_the_clinic_clock(executor):
    # The clock says 2027-01-04; the machine running the tests may say anything.
    tomorrow = {"full_name": "Maria Garcia", "date_of_birth": "2027-01-05"}
    today = {"full_name": "Maria Garcia", "date_of_birth": "2027-01-04"}
    assert (await executor.execute("verify_patient", tomorrow))["ok"] is False
    assert (await executor.execute("verify_patient", today))["status"] == "awaiting_confirmation"


async def test_a_search_covers_at_most_31_days(service):
    start = date(2027, 1, 4)
    service.find_slots(start_date=start, end_date=start + timedelta(days=30))
    with pytest.raises(ClinicError):
        service.find_slots(start_date=start, end_date=start + timedelta(days=31))
