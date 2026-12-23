"""The session trace: timeline, masking, cost estimate and call summary."""

import asyncio
import json
import logging
import re
import time
from pathlib import Path

import pytest
import websockets

from clinic_agent import pricing
from clinic_agent.agent.llm import LLMTurn, LLMUnavailable, ScriptedProvider
from clinic_agent.agent.state import SessionState
from clinic_agent.observability import emit, watch
from clinic_agent.web import server
from clinic_agent.web import trace as trace_module
from clinic_agent.web.trace import HIDDEN, Trace, masked_input, masked_output

from .conftest import JAMES, MARIA_1, REF_DATE, booked_count, free_slot_ids
from .test_voice_web import deepgram, listen, messages, new_call, short_holds  # noqa: F401
from .test_voice_web import web as voice_web  # noqa: F401
from .test_web import script, start, turn, web  # noqa: F401
from .fake_deepgram import end

pytestmark = pytest.mark.anyio
RESULTS = Path(__file__).resolve().parent.parent / "evals" / "results"


async def get(web, sid, what, **params):
    r = await web.get(f"/api/sessions/{sid}/{what}", params=params)
    assert r.status_code == 200
    return r.json()


async def confirmed(web, script, sid, text, call, *more):
    """Propose with `call`, deliver the read-back, say yes."""
    script += [[call]]
    op = (await turn(web, sid, text))["awaiting_confirmation"]
    await web.post(f"/api/sessions/{sid}/delivered", json={"operation_id": op})
    script += [[("confirm_operation", {"operation_id": op})], *more]
    return await turn(web, sid, "yes")


def names(timeline):
    return [e["event"] for e in timeline["events"]]


# ---------------------------------------------------------------- timeline


async def test_a_booking_is_traced_from_start_to_finish(web, script, service, conn):
    sid = await start(web)
    await confirmed(web, script, sid, "Maria Garcia, March 14 1985", ("verify_patient", MARIA_1), "Thanks, Maria.")
    slot = free_slot_ids(service)[0]
    before = booked_count(conn)
    await confirmed(web, script, sid, "a follow-up", ("book_appointment", {"slot_id": slot, "visit_type": "follow_up"}), "Booked.")
    assert booked_count(conn) == before + 1

    t = await get(web, sid, "trace")
    seen = names(t)
    for a, b in (("session_started", "turn_started"), ("operation_proposed", "read_back_delivered"),
                 ("read_back_delivered", "operation_authorized"), ("operation_authorized", "operation_completed")):
        assert seen.index(a) < seen.index(b)
    assert [e["seq"] for e in t["events"]] == list(range(1, t["last_seq"] + 1)) and t["dropped"] == 0
    assert all(0 <= e["start_ms"] <= e["end_ms"] for e in t["events"])
    # The steps of the second operation carry the same number, and no id.
    steps = [e["event"] for e in t["events"] if e.get("operation") == 2]
    assert steps == ["operation_proposed", "read_back_spoken", "read_back_delivered", "operation_authorized", "operation_completed"]

    newer = await get(web, sid, "trace", after=t["last_seq"] - 2)
    assert newer["events"] == t["events"][-2:]

    s = await get(web, sid, "summary")
    [action] = s["completed_actions"]
    assert action["kind"] == "book" and set(action["booked"]) == {"provider", "when", "visit_type"}
    assert s["turns"] == {"voice": 4, "text": 0, "total": 4} and s["reply_latency"]["turns"] == 4
    assert s["tool_calls"] == {"total": 4, "not_ok": 0} and s["verified_as"] == "Maria"
    assert s["usage"]["llm_calls"] == 6 and s["ended_by"] is None and s["turn_in_progress"] is False


async def test_a_session_sees_only_its_own_events(web, script):
    a, b = await start(web), await start(web)
    script += ["Hello."]
    await turn(web, a, "hi")
    assert "turn" in names(await get(web, a, "trace"))
    assert names(await get(web, b, "trace")) == ["session_started"]


async def test_unknown_sessions_and_bad_cursors_are_refused(web):
    assert (await web.get("/api/sessions/sess_nope/trace")).status_code == 404
    assert (await web.get("/api/sessions/sess_nope/summary")).status_code == 404
    assert (await web.post("/api/sessions/sess_nope/end")).status_code == 404
    sid = await start(web)
    assert (await web.get(f"/api/sessions/{sid}/trace", params={"after": -1})).status_code == 422


def test_a_very_long_call_drops_old_events_but_keeps_its_totals(monkeypatch):
    monkeypatch.setattr(trace_module, "MAX_EVENTS", 10)
    t = Trace(REF_DATE)
    for _ in range(25):
        t.record("llm_call", {"model": "claude-opus-5-5", "output_tokens": 1000, "latency_ms": 5})
    timeline = t.timeline()
    assert len(timeline["events"]) == 10 and timeline["dropped"] == 15 and timeline["last_seq"] == 25
    assert t.summary(SessionState())["cost"]["claude_usd"] == 0.5


# ----------------------------------------------------------------- masking


async def test_no_private_value_or_id_reaches_the_page_or_the_log(web, script, caplog):
    log = logging.getLogger("clinic.events")
    log.addHandler(caplog.handler)
    try:
        sid = await start(web)
        await confirmed(web, script, sid, "James Wilson, November 2nd 1972", ("verify_patient", JAMES),
                        [("get_appointments", {})], "You have two appointments.")
        script += [[("cancel_appointment", {"appointment_id": 3})]]
        op = (await turn(web, sid, "cancel the first"))["awaiting_confirmation"]
        script += [
            [("register_patient", {"first_name": "Noah", "last_name": "Becker", "date_of_birth": "2002-01-12", "phone": "530-555-0142"})],
            [("lookup_faq", {"question": "call me on 530-555-0142 about parking"})],
            [("find_slots", {"visit_type": "born 1972-11-02", "start_date": "530-555-0142", "provider": "James 1972-11-02", "dob": "1972-11-02"})],
            [("transfer_to_staff", {"reason": "out_of_scope", "caller_intent": "born 1972-11-02", "outstanding_issue": "530-555-0142"})],
        ]
        await turn(web, sid, "my number is 530-555-0142")
        shown = json.dumps([await get(web, sid, "trace"), await get(web, sid, "summary")])
    finally:
        log.removeHandler(caplog.handler)
    for private in ("1972", "November 2", "530-555", "2002-01-12", "patient_id", "slot_id\": 1", "\"op_", op, "read_back\"", "message\""):
        assert private not in shown, private
    assert '"appointment_id": "[hidden]"' in shown and '"unexpected_fields": 1' in shown
    logged = re.sub(r"\b(op|sess)_[0-9a-f]{12}\b", "", caplog.text)  # random, so an id can contain "1972"
    for private in ("1972", "530-555", "Noah", "James", "Okafor", "Patil"):
        assert private not in logged, private


def test_arguments_are_shown_only_if_they_look_as_they_should():
    shown = masked_input({
        "full_name": "Zoë O'Brien-Lee", "date_of_birth": "1990-01-01", "phone": 5305550142, "provider": None,
        "start_date": "2027-01-04", "reason": "caller_requested", "question": "Where?", "earliest_time": ["16:00"],
    }, REF_DATE)
    assert shown == {
        "full_name": "Zoë O'Brien-Lee", "date_of_birth": HIDDEN, "phone": HIDDEN, "provider": None,
        "start_date": "2027-01-04", "reason": "caller_requested", "question": "[text, 6 characters]", "earliest_time": HIDDEN,
    }


@pytest.mark.parametrize("name, shown", [
    ("Maria Garcia born March fourteenth nineteen eighty five", False),
    ("Maria Garcia March fourteenth", False),
    ("James Wilson seventy two", False),
    ("five three zero five five five", False),
    ("a b c d e f", False),
    ("Maria Garcia Sept", False),
    ("Garcia, twentyfirst Dec", False),
    ("M-A-R-C-H", False),
    ("Maria \u00b2\u00b3", False),
    ("Maria del Carmen de Garcia", True),
    ("Augustine Mayer", True),
    ("Dr. Rajiv Patil", True),
])
def test_a_birthday_or_number_in_words_is_not_shown_as_a_name(name, shown):
    for field in ("full_name", "last_name"):
        assert masked_input({field: name}, REF_DATE) == {field: name if shown else HIDDEN}


def test_results_keep_what_the_caller_hears_and_drop_the_rest():
    a = {"appointment_id": 3, "provider": "Dr. A", "visit_type": "follow_up", "when": "Monday", "start_local": "x"}
    assert masked_output({"ok": True, "appointments": [a], "message": "only appointment_id 3 is with them"}) == {
        "ok": True, "appointments": [{"provider": "Dr. A", "when": "Monday", "visit_type": "follow_up"}]}
    assert masked_output({"ok": False, "error": {"code": "NOT_VERIFIED", "message": "secret"}}) == {"ok": False, "code": "NOT_VERIFIED"}


def test_an_event_or_field_nobody_listed_is_left_out():
    t = Trace(REF_DATE)
    t.record("brand_new_event", {"name": "Maria"})
    t.record("operation_invalidated", {"reason": "superseded", "patient_id": 7})
    [e] = t.timeline()["events"]
    assert e["reason"] == "superseded" and "patient_id" not in e


def test_an_operation_id_made_up_by_the_page_is_not_repeated():
    t = Trace(REF_DATE)
    t.record("playback_interrupted", {"operation_id": "call 530-555-0142"})
    assert "530" not in json.dumps(t.timeline())


def test_details_go_to_the_observer_and_not_to_the_log(caplog):
    log = logging.getLogger("clinic.events")
    log.addHandler(caplog.handler)
    level, log.level = log.level, logging.INFO
    try:
        t = Trace(REF_DATE)
        watch("sess_x", t)
        record = emit("sess_x", "tool_call", tool="lookup_faq", ok=True, detail={"args": {"question": "secret"}, "result": {"ok": True}})
        assert "secret" not in json.dumps(record) + caplog.text
        assert t.timeline()["events"][0]["input"] == {"question": "[text, 6 characters]"}
        del t
        emit("sess_x", "turn")  # the observer is gone with its session: nothing to do, nothing breaks
    finally:
        log.setLevel(level)
        log.removeHandler(caplog.handler)


async def test_a_broken_trace_does_not_break_the_call(web, script, service, conn, monkeypatch):
    sid = await start(web)
    await confirmed(web, script, sid, "Maria Garcia, March 14 1985", ("verify_patient", MARIA_1), "Thanks.")

    def broken(*_):
        raise RuntimeError("bug in the trace")
    monkeypatch.setattr(trace_module, "masked_output", broken)
    before = booked_count(conn)
    slot = free_slot_ids(service)[0]
    r = await confirmed(web, script, sid, "book", ("book_appointment", {"slot_id": slot, "visit_type": "follow_up"}), "Booked.")
    assert r["reply"] == "Booked." and booked_count(conn) == before + 1


# -------------------------------------------------------------------- cost


def test_the_estimate_matches_what_the_live_evaluation_logged():
    for run in ("20261214-142206-final-d", "20261222-172040-cp10-a"):
        for r in json.loads((RESULTS / run / "results.json").read_text()):
            t = Trace(REF_DATE)
            for call in r["llm_calls"]:
                t.record("llm_call", call)
            assert t.cost()["claude_usd"] == pytest.approx(r["cost_usd"], abs=1.1e-5), r["scenario"]


def test_voice_is_priced_by_audio_sent_and_characters_spoken():
    t = Trace(REF_DATE)
    t.record("listening_ended", {"reason": "turn", "audio_seconds": 90.0})
    t.record("speech_requested", {"characters": 500})
    c = t.cost()
    assert (c["listening_usd"], c["speech_usd"]) == (0.00975, 0.015)
    assert c["estimated_usd"] == 0.02475 and c["missing"] == [] and c["prices_as_of"] == pricing.PRICED_ON


def test_the_estimate_says_what_it_leaves_out():
    t = Trace(REF_DATE)
    t.record("llm_call", {"model": "claude-opus-5-5", "served_by": "claude-next", "input_tokens": 10})
    t.record("llm_failure", {"error_type": "timeout", "count": 1})
    assert t.cost()["claude_usd"] == 0 and len(t.cost()["missing"]) == 2


@pytest.mark.parametrize("kind, unreported", [
    ("empty_reply", False), ("refusal", False), ("max_tool_rounds", False), ("timeout", True), ("turn_deadline", True),
])
def test_only_calls_without_reported_tokens_are_called_missing(kind, unreported):
    t = Trace(REF_DATE)
    t.record("llm_failure", {"error_type": kind, "count": 1})
    assert bool(t.cost()["missing"]) is unreported and t.llm_failures == 1


async def test_model_usage_reaches_the_summary(web, script, monkeypatch):
    async def complete(self, *_):
        return LLMTurn([{"type": "text", "text": "Hi."}], "Hi.", [], "end_turn",
                       {"input_tokens": 100, "output_tokens": 50, "cache_read_tokens": 1000, "cache_write_tokens": 0,
                        "served_by": "claude-opus-4-8"})
    monkeypatch.setattr(ScriptedProvider, "complete", complete)
    sid = await start(web)
    await turn(web, sid, "hello")
    s = await get(web, sid, "summary")
    # At the prices of the model that answered: 100 x $5 + 50 x $25 + 1000 x $0.50 per million.
    assert s["cost"]["claude_usd"] == 0.00225 and s["usage"]["output_tokens"] == 50


# ----------------------------------------------------------------- summary


async def test_hanging_up_fixes_the_length_and_stops_further_spending(web, script):
    sid = await start(web)
    script += ["Hello."]
    await turn(web, sid, "hi")
    first = (await web.post(f"/api/sessions/{sid}/end")).json()
    assert first["ended_by"] == "caller"
    script += ["This must not be used."]
    r = await web.post(f"/api/sessions/{sid}/turn", json={"text": "still there?"})
    assert r.status_code == 409 and len(script) == 1
    assert (await web.post(f"/api/sessions/{sid}/end")).json() == first == await get(web, sid, "summary")
    assert names(await get(web, sid, "trace")).count("call_ended") == 1


async def test_a_call_ended_by_a_handoff(web, script, conn):
    sid = await start(web)
    script += [[("transfer_to_staff", {"reason": "caller_requested", "caller_intent": "billing", "outstanding_issue": "a bill"})]]
    assert (await turn(web, sid, "Let me talk to a real person about my bill"))["ended"]
    s = (await web.post(f"/api/sessions/{sid}/end")).json()
    assert s["ended_by"] == "agent" and s["completed_actions"] == [{"kind": "handoff"}]
    await turn(web, sid, "hello?")  # answered with the closing, but no longer part of the call
    assert await get(web, sid, "summary") == s


async def test_a_handoff_that_could_not_be_saved_is_not_listed_as_done(web, script):
    sid = await start(web)
    await web.post(f"/api/sessions/{sid}/faults", json={"backend_down": True})
    script += [LLMUnavailable("timeout"), LLMUnavailable("timeout")]
    await turn(web, sid, "hi")
    assert (await turn(web, sid, "hello?"))["ended"]
    s = await get(web, sid, "summary")
    assert s["completed_actions"] == [] and s["ended_by"] == "agent" and s["usage"]["llm_failures"] == 2


async def test_a_change_that_may_have_been_made_is_reported_as_unresolved(web, script, service):
    sid = await start(web)
    await confirmed(web, script, sid, "Maria Garcia, March 14 1985", ("verify_patient", MARIA_1), "Thanks.")
    script += [[("book_appointment", {"slot_id": free_slot_ids(service)[0], "visit_type": "follow_up"})]]
    op = (await turn(web, sid, "book"))["awaiting_confirmation"]
    await web.post(f"/api/sessions/{sid}/delivered", json={"operation_id": op})
    await web.post(f"/api/sessions/{sid}/faults", json={"backend_down": True, "mode": "lose_response"})
    script += [[("confirm_operation", {"operation_id": op})], "I couldn't confirm it."]
    await turn(web, sid, "yes")
    # Still true when the session forgets it, because someone else is verified.
    await web.post(f"/api/sessions/{sid}/faults", json={"backend_down": False})
    await confirmed(web, script, sid, "James Wilson, November 2 1972", ("verify_patient", JAMES), "Thanks.")
    s = await get(web, sid, "summary")
    assert s["completed_actions"] == [] and s["unresolved"] == [{"kind": "book", "outcome_unknown": True}]


async def test_the_timeline_shows_that_the_safety_check_ran_before_the_model(web, script):
    sid = await start(web)
    script += ["Hello."]
    await turn(web, sid, "hello")
    await turn(web, sid, "I'm having chest pain right now")
    events = (await get(web, sid, "trace"))["events"]
    first, second = ([e for e in events if e["turn"] == n] for n in (1, 2))
    assert [e["event"] for e in first] == ["turn_started", "safety_check", "llm_call", "turn"]
    assert [e["found"] for e in first + second if e["event"] == "safety_check"] == [False, True]
    assert "llm_call" not in [e["event"] for e in second]


async def test_an_emergency_answered_without_the_model_has_no_reply_latency(web):
    sid = await start(web)
    await turn(web, sid, "I'm having crushing chest pain right now")
    s = await get(web, sid, "summary")
    assert s["emergency"] == "medical" and s["reply_latency"] is None and s["cost"]["estimated_usd"] == 0


async def test_the_voice_delay_counts_once_per_turn(web, script):
    sid = await start(web)
    for gap in (3000, 5000):
        script += ["Okay."]
        reply = (await turn(web, sid, "hi"))["reply_id"]
        for _ in range(2):
            await web.post(f"/api/sessions/{sid}/timing", json={"reply_id": reply, "response_gap_ms": gap})
    assert (await get(web, sid, "summary"))["voice_delay"] == {"median_ms": 4000, "max_ms": 5000, "turns": 2}


async def test_a_late_voice_delay_belongs_to_the_reply_it_measured(web, script):
    sid = await start(web)
    script += ["One.", "Two."]
    first = (await turn(web, sid, "hi"))["reply_id"]
    second = (await turn(web, sid, "wait"))["reply_id"]  # typed over the first reply
    for reply, gap in ((first, 3000), (second, 9000), ("made_up", 1), (None, 1)):
        r = await web.post(f"/api/sessions/{sid}/timing", json={"reply_id": reply, "response_gap_ms": gap})
        assert r.status_code == 200
    assert (await get(web, sid, "summary"))["voice_delay"] == {"median_ms": 6000, "max_ms": 9000, "turns": 2}
    timings = [e for e in (await get(web, sid, "trace"))["events"] if e["event"] == "client_timing"]
    assert [e["turn"] for e in timings[:2]] == [1, 2] and "made_up" not in json.dumps(timings)


async def test_the_page_says_which_reply_it_timed(web):
    assert "reportTiming(session, { reply_id: res.reply_id," in (await web.get("/static/app.js")).text


async def test_looking_at_a_call_does_not_keep_it_alive(web, monkeypatch):
    now = [time.monotonic()]  # a session notes its start with the real clock
    monkeypatch.setattr(server.time, "monotonic", lambda: now[0])
    sid = await start(web)
    now[0] += server.SESSION_TTL_S - 1
    for what in ("trace", "summary", "state"):
        await get(web, sid, what)
    now[0] += 2
    await start(web)  # expired calls are cleared when a new one starts
    assert (await web.get(f"/api/sessions/{sid}/trace")).status_code == 404


async def test_audio_heard_and_spoken_is_counted(voice_web, deepgram):  # noqa: F811
    call = await new_call(voice_web)
    sid = call["session_id"]
    url = f"/api/sessions/{sid}/speech/{call['reply_id']}"
    assert (await voice_web.get(url)).status_code == 200
    async with listen(voice_web, sid) as ws:
        await ws.send(b"\0" * 32000)  # one second
        while not (deepgram.connections and deepgram.connections[0].audio):
            await asyncio.sleep(0.005)
        deepgram.connections[0].hears(end("What are your hours?", 0.5))
        await messages(ws)
    for _ in range(100):
        s = await get(voice_web, sid, "summary")
        if s["usage"]["audio_seconds"]:
            break
        await asyncio.sleep(0.01)
    assert s["usage"]["audio_seconds"] == 1.0
    assert s["usage"]["speech_characters"] == len(deepgram.spoken[0])


async def test_refused_speech_costs_nothing_and_a_finished_call_cannot_listen(voice_web, deepgram):  # noqa: F811
    call = await new_call(voice_web)
    sid, url = call["session_id"], f"/api/sessions/{call['session_id']}/speech/{call['reply_id']}"
    deepgram.refuse = "http_402"
    assert (await voice_web.get(url)).status_code == 503
    s = (await voice_web.post(f"/api/sessions/{sid}/end")).json()
    assert s["cost"]["speech_usd"] == 0
    r = await voice_web.get(url)
    assert r.status_code == 409 and "ended" in r.json()["detail"]
    with pytest.raises(websockets.InvalidStatus):
        async with listen(voice_web, sid):
            pass


# ------------------------------------------- found in the review of PR #3


@pytest.mark.parametrize("field, value, shown", [
    ("start_date", "1985-03-14", False), ("end_date", "2026-12-01", False), ("start_date", "2027-02-01", True),
    ("reason", "born_march_fourteenth", False), ("reason", "out_of_scope", True),
    ("category", "maria_garcia", False), ("category", "crisis", True),
    ("visit_type", "five_three_zero", False), ("part_of_day", "maria", False), ("part_of_day", "morning", True),
    ("earliest_time", "19:85", False), ("earliest_time", "16:00", True),
    ("provider", "chest pain and bleeding", False), ("provider", "Maria Garcia", False),
    ("provider", "Dr. Patel", True), ("provider", "james okafor", True),
])
def test_only_values_the_tool_accepts_are_shown(field, value, shown):
    assert masked_input({field: value}, REF_DATE) == {field: value if shown else HIDDEN}


async def test_a_call_the_agent_ended_cannot_buy_more_speech(voice_web, script, deepgram):  # noqa: F811
    sid = (await new_call(voice_web))["session_id"]

    async def say():
        r = await voice_web.post(f"/api/sessions/{sid}/turn", json={"text": "Let me talk to a real person about my bill"})
        return r, await voice_web.get(f"/api/sessions/{sid}/speech/{r.json().get('reply_id')}")

    script += [[("transfer_to_staff", {"reason": "caller_requested", "caller_intent": "billing", "outstanding_issue": "a bill"})]]
    r, spoken = await say()
    assert r.json()["ended"] and spoken.status_code == 200  # the goodbye is part of the call
    r, spoken = await say()
    assert r.status_code == 200 and spoken.status_code == 409
    s = (await voice_web.post(f"/api/sessions/{sid}/end")).json()
    assert s["ended_by"] == "agent"
    r, spoken = await say()
    assert r.status_code == spoken.status_code == 409 and len(deepgram.spoken) == 1


@pytest.fixture
def slow_model(monkeypatch):
    """The first model call waits until the test lets it go."""
    entered, go, complete = asyncio.Event(), asyncio.Event(), ScriptedProvider.complete

    async def slow(self, *args):
        entered.set()
        await go.wait()
        return await complete(self, *args)
    monkeypatch.setattr(ScriptedProvider, "complete", slow)
    return entered, go


async def test_hanging_up_mid_turn_stops_the_model_calls_and_refuses_a_waiting_turn(web, script, slow_model):
    entered, go = slow_model
    sid = await start(web)
    script += [[("list_providers", {})], "Never paid for."]
    first = asyncio.create_task(turn(web, sid, "who works there?"))
    await entered.wait()
    waiting = asyncio.create_task(web.post(f"/api/sessions/{sid}/turn", json={"text": "hello?"}))
    await asyncio.sleep(0.02)
    assert (await web.post(f"/api/sessions/{sid}/end")).json()["turn_in_progress"] is True
    go.set()
    assert (await first)["reply"] == "" and (await waiting).status_code == 409
    s = await get(web, sid, "summary")
    assert script == ["Never paid for."] and s["usage"]["llm_calls"] == 1 and s["turns"]["total"] == 1
    assert s["turn_in_progress"] is False and s["reply_latency"] is None


async def test_hanging_up_does_not_interrupt_a_change_the_caller_confirmed(web, script, service, conn, slow_model):
    entered, go = slow_model
    go.set()
    sid = await start(web)
    await confirmed(web, script, sid, "Maria Garcia, March 14 1985", ("verify_patient", MARIA_1), "Thanks.")
    script += [[("book_appointment", {"slot_id": free_slot_ids(service)[0], "visit_type": "follow_up"})]]
    op = (await turn(web, sid, "book"))["awaiting_confirmation"]
    await web.post(f"/api/sessions/{sid}/delivered", json={"operation_id": op})
    script += [[("confirm_operation", {"operation_id": op})], "Never paid for."]
    before = booked_count(conn)
    entered.clear()
    go.clear()
    yes = asyncio.create_task(turn(web, sid, "yes"))
    await entered.wait()
    await web.post(f"/api/sessions/{sid}/end")
    go.set()
    await yes
    assert booked_count(conn) == before + 1 and script == ["Never paid for."]
    assert [a["kind"] for a in (await get(web, sid, "summary"))["completed_actions"]] == ["book"]


async def test_hanging_up_while_listening_counts_the_audio_and_stops_it(voice_web, deepgram):  # noqa: F811
    sid = (await new_call(voice_web))["session_id"]
    async with listen(voice_web, sid) as ws:
        await ws.send(b"\0" * 64000)  # two seconds
        while not (deepgram.connections and deepgram.connections[0].audio):
            await asyncio.sleep(0.005)
        s = (await voice_web.post(f"/api/sessions/{sid}/end")).json()
        assert s["usage"]["audio_seconds"] == 2.0 and s["cost"]["listening_usd"] > 0
        await ws.send(b"\0" * 320)
        assert (await messages(ws))[-1] == {"type": "stopped", "reason": "replaced"}
    for _ in range(100):
        if "listening_ended" in names(await get(voice_web, sid, "trace")):
            break
        await asyncio.sleep(0.01)
    assert (await get(voice_web, sid, "summary"))["usage"]["audio_seconds"] == 2.0  # not twice


async def test_a_handoff_whose_answer_was_lost_is_unresolved(web, script):
    sid = await start(web)
    script += [[("transfer_to_staff", {"reason": "out_of_scope", "caller_intent": "a", "outstanding_issue": "b"})]]
    op = (await turn(web, sid, "what about my bill"))["awaiting_confirmation"]
    await web.post(f"/api/sessions/{sid}/delivered", json={"operation_id": op})
    await web.post(f"/api/sessions/{sid}/faults", json={"backend_down": True, "mode": "lose_response"})
    script += [[("confirm_operation", {"operation_id": op})], "I couldn't confirm it."]
    await turn(web, sid, "yes")
    s, seen = await get(web, sid, "summary"), names(await get(web, sid, "trace"))
    assert s["unresolved"] == [{"kind": "handoff", "outcome_unknown": True}] and s["completed_actions"] == []
    assert "operation_failed" in seen and "operation_completed" not in seen


def test_a_retry_that_succeeds_settles_the_change_it_retried():
    t = Trace(REF_DATE)
    t.record("operation_proposed", {"operation_id": "op_1", "kind": "register"})
    t.record("operation_unresolved", {"operation_id": "op_1", "kind": "register", "outcome_unknown": True})
    t.record("unresolved_dropped", {"operation_id": "op_1", "reason": "retried"})
    t.record("operation_proposed", {"operation_id": "op_2", "kind": "register"})
    assert len(t.summary(SessionState())["unresolved"]) == 1  # the caller may still say no
    t.record("operation_completed", {"operation_id": "op_2", "kind": "register"})
    assert t.summary(SessionState())["unresolved"] == []


async def test_a_failed_identity_check_is_not_shown_as_completed(web, script):
    sid = await start(web)
    await confirmed(web, script, sid, "Maria Garcia, January 1 1985",
                    ("verify_patient", {"full_name": "Maria Garcia", "date_of_birth": "1985-01-01"}), "No match.")
    seen = names(await get(web, sid, "trace"))
    assert "operation_failed" in seen and "operation_completed" not in seen
    assert (await get(web, sid, "summary"))["tool_calls"] == {"total": 2, "not_ok": 1}


async def test_a_crashed_turn_is_shown(voice_web, monkeypatch):
    async def broken(self, *_):
        raise ValueError("a bug, with private text")
    monkeypatch.setattr(ScriptedProvider, "complete", broken)
    sid = (await new_call(voice_web))["session_id"]
    assert (await voice_web.post(f"/api/sessions/{sid}/turn", json={"text": "hi"})).status_code == 500
    last = (await get(voice_web, sid, "trace"))["events"][-1]
    assert (last["event"], last["error_type"]) == ("turn_failed", "ValueError") and "private" not in json.dumps(last)
    s = await get(voice_web, sid, "summary")
    assert s["failed_turns"] == 1 and s["turn_in_progress"] is False


async def test_a_registration_is_a_completed_action(web, script):
    sid = await start(web)
    await turn_with(web, script, sid, "My name is Noah Becker, N-O-A-H, B-E-C-K-E-R", "Thanks.")
    await confirmed(web, script, sid, "January 12 2002, 530-555-0142", ("register_patient", {
        "first_name": "Noah", "last_name": "Becker", "date_of_birth": "2002-01-12", "phone": "530-555-0142"}), "Welcome.")
    assert (await get(web, sid, "summary"))["completed_actions"] == [{"kind": "register"}]


async def turn_with(web, script, sid, text, *steps):
    script += steps
    return await turn(web, sid, text)


def test_steps_start_when_they_started():
    now = [0.0]
    t = Trace(REF_DATE, now=lambda: now[0])
    now[0] = 25.0
    t.record("llm_call", {"model": "claude-opus-5-5", "latency_ms": 2000})
    t.record("llm_failure", {"error_type": "timeout", "count": 1, "latency_ms": 20000})
    assert [(e["start_ms"], e["end_ms"]) for e in t.timeline()["events"]] == [(23000, 25000), (5000, 25000)]


async def test_a_failed_model_call_shows_how_long_the_caller_waited(web, monkeypatch):
    async def slow_failure(self, *_):
        await asyncio.sleep(0.05)
        raise LLMUnavailable("timeout")
    monkeypatch.setattr(ScriptedProvider, "complete", slow_failure)
    sid = await start(web)
    await turn(web, sid, "hi")
    [e] = [e for e in (await get(web, sid, "trace"))["events"] if e["event"] == "llm_failure"]
    assert e["end_ms"] - e["start_ms"] >= 45


async def test_the_state_has_no_events_and_no_patient_id(web, script):
    sid = await start(web)
    await confirmed(web, script, sid, "Maria Garcia, March 14 1985", ("verify_patient", MARIA_1), "Thanks.")
    body = await get(web, sid, "state")
    assert set(body) == {"state"} and "patient_id" not in json.dumps(body)


def test_a_model_that_declined_first_is_named_as_missing_from_the_estimate():
    t = Trace(REF_DATE)
    t.record("llm_call", {"model": "claude-opus-5-5", "served_by": "claude-opus-4-8", "input_tokens": 10, "declined_attempts": 1})
    assert t.cost()["missing"] == ["models that declined before another one answered"]
