"""Web session API (transport layer) with a scripted LLM."""

import hashlib
import json
import logging
import re

import httpx
import pytest

from clinic_agent.agent.llm import ScriptedProvider
from clinic_agent.config import Settings
from clinic_agent.web.server import create_web_app

from .conftest import MARIA_1, REF_DATE, booked_count, free_slot_ids

pytestmark = pytest.mark.anyio


@pytest.fixture
def script():
    return []


@pytest.fixture
async def web(db_path, clock, script):
    settings = Settings(db_path=db_path, reference_date=REF_DATE, enable_admin=True, backend_url="")
    def factory():
        provider = ScriptedProvider([])
        provider.script = script  # share the list so tests can append turns as they go
        return provider

    app = create_web_app(settings, clock, provider_factory=factory)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://demo") as c:
        yield c


async def start(web):
    r = await web.post("/api/sessions")
    assert r.status_code == 200
    return r.json()["session_id"]


async def test_index_and_config(web):
    assert "Sunrise Family Clinic" in (await web.get("/")).text
    page = (await web.get("/")).text
    assert page.index("/static/voice.js") < page.index("/static/app.js")  # app.js uses it
    for name in ("voice.js", "report.js", "app.js"):
        assert (await web.get(f"/static/{name}")).status_code == 200
    assert (await web.get("/api/config")).json()["mode"] == "scripted"


async def test_browsers_never_run_a_cached_old_script(web):
    # The 2026-12-16 retest ran Chrome's cached app.js from before CP9.
    page = await web.get("/")
    assert page.headers["cache-control"] == "no-cache"
    urls = re.findall(r'(?:src|href)="(/static/[^"]+)"', page.text)
    assert len(urls) == 5
    for url in urls:
        path, _, version = url.partition("?v=")
        body = await web.get(url)
        assert version == hashlib.sha256(body.content).hexdigest()[:12], path  # new content, new URL
        assert body.headers["cache-control"] == "no-cache"
        again = await web.get(url, headers={"If-None-Match": body.headers["etag"]})
        assert again.status_code == 304 and again.headers["cache-control"] == "no-cache"


async def turn(web, sid, text):
    return (await web.post(f"/api/sessions/{sid}/turn", json={"text": text, "source": "voice"})).json()


async def test_read_back_lifecycle_over_http(web, script, service, conn):
    sid = await start(web)
    script += [[("verify_patient", MARIA_1)]]
    r = await turn(web, sid, "Maria Garcia, March 14 1985")
    op = r["awaiting_confirmation"]
    assert op and "Is that right?" in r["reply"] and r["state"]["pending"]["kind"] == "verify"
    assert (await web.post(f"/api/sessions/{sid}/delivered", json={"operation_id": op})).json()["ok"]
    script += [[("confirm_operation", {"operation_id": op})], "Thanks, Maria. What can I do for you?"]
    r = await turn(web, sid, "yes")
    assert r["state"]["verified_as"] == "Maria" and r["awaiting_confirmation"] is None

    slot = free_slot_ids(service)[0]
    script += [[("book_appointment", {"slot_id": slot, "visit_type": "follow_up"})]]
    r = await turn(web, sid, "book me a follow-up")
    op = r["awaiting_confirmation"]
    assert op and r["reply"] == r["state"]["pending"]["read_back"] and r["state"]["pending"]["presented"] is False

    # Caller barged in during the read-back: the proposal is cancelled.
    i = (await web.post(f"/api/sessions/{sid}/interrupted", json={"operation_id": op})).json()
    assert i["state"]["pending"] is None
    before = booked_count(conn)
    script += [[("confirm_operation", {"operation_id": op})], "Let me read that again."]
    r = await turn(web, sid, "yes")
    assert r["tool_calls"][-1]["code"] == "STALE_CONFIRMATION" and booked_count(conn) == before
    # A late delivery report for the cancelled read-back changes nothing.
    assert (await web.post(f"/api/sessions/{sid}/delivered", json={"operation_id": op})).json()["ok"] is False

    # Proposed again, heard in full, then confirmed.
    script += [[("book_appointment", {"slot_id": slot, "visit_type": "follow_up"})]]
    op = (await turn(web, sid, "yes, book it again"))["awaiting_confirmation"]
    d = (await web.post(f"/api/sessions/{sid}/delivered", json={"operation_id": op})).json()
    assert d["ok"] and d["state"]["pending"]["presented"]
    script += [[("confirm_operation", {"operation_id": op})], "Booked."]
    r = await turn(web, sid, "yes")
    assert r["reply"] == "Booked." and booked_count(conn) == before + 1


async def test_delivered_with_wrong_operation_id_is_rejected(web):
    sid = await start(web)
    r = (await web.post(f"/api/sessions/{sid}/delivered", json={"operation_id": "op_madeup"})).json()
    assert r["ok"] is False


async def test_outage_switch(web, script):
    sid = await start(web)
    await web.post(f"/api/sessions/{sid}/faults", json={"backend_down": True})
    script += [[("list_providers", {})], "Our system is down."]
    r = (await web.post(f"/api/sessions/{sid}/turn", json={"text": "Which doctors do you have?"})).json()
    assert r["tool_calls"][0]["code"] == "BACKEND_FAILURE" and r["state"]["backend_down"]


async def test_clinic_backend_is_not_reachable_through_the_web_app(web, service, conn):
    # The browser may only talk to the session API; the backend trusts any patient_id it is given.
    r = await web.get("/clinic/patients/1/appointments")
    assert r.status_code in (401, 403, 404)

    before = booked_count(conn)
    slot = free_slot_ids(service)[0]
    r = await web.post(
        "/clinic/appointments",
        json={"patient_id": 2, "slot_id": slot, "visit_type": "follow_up"},
        headers={"Idempotency-Key": "outsider-0001"},
    )
    assert r.status_code in (401, 403, 404)
    assert booked_count(conn) == before


async def test_unknown_session_and_validation(web):
    assert (await web.post("/api/sessions/nope/turn", json={"text": "hi"})).status_code == 404
    sid = await start(web)
    assert (await web.post(f"/api/sessions/{sid}/turn", json={"text": "x" * 3000})).status_code == 422


async def test_reset_restores_seed(web, script, service, conn):
    sid = await start(web)
    before = booked_count(conn)
    conn.execute("UPDATE appointments SET status='cancelled'")
    conn.commit()
    assert (await web.post("/api/reset")).json()["ok"]
    assert booked_count(conn) == before
    assert (await web.post(f"/api/sessions/{sid}/turn", json={"text": "hi"})).status_code == 404


async def test_clinic_backend_is_mounted_only_when_asked_for(db_path, clock):
    settings = Settings(db_path=db_path, reference_date=REF_DATE, enable_admin=False, backend_url="", expose_backend=True)
    app = create_web_app(settings, clock, provider_factory=lambda: ScriptedProvider([]))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://demo") as c:
        assert (await c.get("/clinic/patients/1/appointments")).status_code == 200


def test_admin_and_backend_exposure_are_off_by_default(monkeypatch):
    from clinic_agent import config

    monkeypatch.setattr(config, "load_dotenv", lambda: None)  # ignore the developer's .env
    for var in ("CLINIC_ENABLE_ADMIN", "CLINIC_EXPOSE_BACKEND"):
        monkeypatch.delenv(var, raising=False)
    settings = config.load_settings()
    assert settings.enable_admin is False and settings.expose_backend is False


async def test_reset_is_refused_when_admin_is_disabled(db_path, clock):
    settings = Settings(db_path=db_path, reference_date=REF_DATE, enable_admin=False, backend_url="")
    app = create_web_app(settings, clock, provider_factory=lambda: ScriptedProvider([]))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://demo") as c:
        assert (await c.post("/api/reset")).status_code == 403


async def test_fault_modes_for_manual_outage_testing(web, script, service, conn):
    # CP7: besides "down", a lost response (written, but the agent can't tell) and a hang.
    sid = await start(web)
    r = (await web.post(f"/api/sessions/{sid}/faults", json={"backend_down": True, "mode": "lose_response"})).json()
    assert r["state"]["backend_down"] and r["state"]["fault_mode"] == "lose_response"
    script += [[("list_providers", {})], "Our system is having trouble."]
    r = await turn(web, sid, "Which doctors do you have?")
    assert r["tool_calls"][0]["code"] == "BACKEND_FAILURE"
    bad = await web.post(f"/api/sessions/{sid}/faults", json={"backend_down": True, "mode": "explode"})
    assert bad.status_code == 422
    r = (await web.post(f"/api/sessions/{sid}/faults", json={"backend_down": False})).json()
    assert not r["state"]["backend_down"] and r["state"]["fault_mode"] == "down"


# ------------------------------------------------------------------- CP9


async def test_replies_carry_the_segments_to_speak(web, script):
    started = (await web.post("/api/sessions")).json()
    assert " ".join(started["speech"]) == started["greeting"]
    script += ["You're seeing Dr. Patel at 9 AM. Anything else?"]
    r = await turn(web, started["session_id"], "who am I seeing?")
    assert r["reply"] == "You're seeing Dr. Patel at 9 AM. Anything else?"  # the transcript keeps "Dr."
    assert r["speech"] == ["You're seeing Doctor Patel at 9 AM.", "Anything else?"]


TIMING = {
    "recognition": "interim", "speech_detected": True, "endpointing_ms": 640, "request_ms": 1210,
    "speech_start_ms": 85, "response_gap_ms": 1935, "playback_ms": 4200,
}


async def test_timing_report_is_logged_as_numbers_and_changes_nothing(web):
    lines: list[str] = []
    handler = logging.Handler()
    handler.emit = lambda record: lines.append(record.getMessage())
    sid = await start(web)
    before = (await web.get(f"/api/sessions/{sid}/state")).json()
    logging.getLogger("clinic.events").addHandler(handler)
    try:
        r = await web.post(f"/api/sessions/{sid}/timing", json=TIMING)
    finally:
        logging.getLogger("clinic.events").removeHandler(handler)
    assert r.status_code == 200 and r.json() == {"ok": True}
    logged = [json.loads(m) for m in lines if '"client_timing"' in m]
    assert logged == [{"event": "client_timing", "session_id": sid, **TIMING}]
    assert (await web.get(f"/api/sessions/{sid}/state")).json() == before


@pytest.mark.parametrize(
    "body",
    [
        {"text": "my name is Maria"},  # words are never accepted here
        {"recognition": "Maria Garcia"},
        {"request_ms": -1},
        {"request_ms": 10_000_000},
    ],
)
async def test_timing_report_accepts_only_known_numbers(web, body):
    sid = await start(web)
    assert (await web.post(f"/api/sessions/{sid}/timing", json=body)).status_code == 422


async def test_timing_report_needs_a_session(web):
    assert (await web.post("/api/sessions/nope/timing", json=TIMING)).status_code == 404
