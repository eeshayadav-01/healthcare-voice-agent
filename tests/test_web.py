"""Web session API (transport layer) with a scripted LLM."""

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
    assert (await web.get("/static/app.js")).status_code == 200
    assert (await web.get("/api/config")).json()["mode"] == "scripted"


async def test_read_back_lifecycle_over_http(web, script, service, conn):
    sid = await start(web)
    slot = free_slot_ids(service)[0]
    script += [
        [("verify_patient", MARIA_1)],
        [("book_appointment", {"slot_id": slot, "visit_type": "follow_up"})],
        "Follow-up Monday at 8 with Dr. Patel. Shall I go ahead?",
    ]
    r = (await web.post(f"/api/sessions/{sid}/turn", json={"text": "book me", "source": "voice"})).json()
    op = r["awaiting_confirmation"]
    assert op and r["state"]["pending"]["presented"] is False and r["state"]["verified_as"] == "Maria"

    # Caller barged in during the read-back: reported, but not delivered.
    await web.post(f"/api/sessions/{sid}/interrupted", json={"operation_id": op})
    before = booked_count(conn)
    script += [[("confirm_operation", {"operation_id": op})], "Let me read that again."]
    r = (await web.post(f"/api/sessions/{sid}/turn", json={"text": "yes"})).json()
    assert r["tool_calls"][-1]["code"] == "CONFIRMATION_REQUIRED" and booked_count(conn) == before

    # Re-read fully this time, then confirm.
    d = (await web.post(f"/api/sessions/{sid}/delivered", json={"operation_id": op})).json()
    assert d["ok"] and d["state"]["pending"]["presented"]
    script += [[("confirm_operation", {"operation_id": op})], "Booked."]
    r = (await web.post(f"/api/sessions/{sid}/turn", json={"text": "yes"})).json()
    assert r["reply"] == "Booked." and booked_count(conn) == before + 1


async def test_delivered_with_wrong_operation_id_is_rejected(web):
    sid = await start(web)
    r = (await web.post(f"/api/sessions/{sid}/delivered", json={"operation_id": "op_madeup"})).json()
    assert r["ok"] is False


async def test_outage_switch(web, script):
    sid = await start(web)
    await web.post(f"/api/sessions/{sid}/faults", json={"backend_down": True})
    script += [[("verify_patient", MARIA_1)], "Our system is down."]
    r = (await web.post(f"/api/sessions/{sid}/turn", json={"text": "Maria Garcia March 14 1985"})).json()
    assert r["tool_calls"][0]["code"] == "BACKEND_FAILURE" and r["state"]["backend_down"]


@pytest.mark.xfail(strict=True, reason="Known defect (code review finding 3): /clinic backend mounted publicly. Fix in CP6.")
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
