"""The public demo: the daily spending cap, data for each visitor, and limits on calls."""

import asyncio
import json
import time

import httpx
import pytest
import websockets

from clinic_agent import pricing
from clinic_agent.agent.llm import LLMTurn, LLMUnavailable, ScriptedProvider
from clinic_agent.backend.db import connect
from clinic_agent.config import Settings, load_settings
from clinic_agent.web import budget as budgets
from clinic_agent.web import server, visitors
from clinic_agent.web.budget import BudgetedProvider, DailyBudget
from clinic_agent.web.server import create_web_app

from .conftest import MARIA_1, REF_DATE
from .fake_deepgram import FakeDeepgram, end

pytestmark = pytest.mark.anyio
DAY = REF_DATE.isoformat()
USAGE = {"input_tokens": 1000, "output_tokens": 100, "cache_read_tokens": 0, "cache_write_tokens": 0}
COST = pricing.claude_usd("claude-opus-5-5", USAGE)


class Live(ScriptedProvider):
    """Scripted replies that are counted and paid for like live ones."""

    mode, model = "live", "claude-opus-5-5"
    usage = USAGE

    async def complete(self, *args) -> LLMTurn:
        turn = await super().complete(*args)
        turn.usage = dict(self.usage)
        return turn


@pytest.fixture
def make(tmp_path, clock):
    """Builds the public app; `script` is shared by all calls."""
    def build(script=(), cap=2.0, deepgram=None, **changes):
        settings = Settings(db_path=tmp_path / "clinic.db", reference_date=REF_DATE, enable_admin=False, backend_url="",
                            public=True, daily_cap_usd=cap, spend_path=tmp_path / "spend.db",
                            client_ip_header="fly-client-ip", **changes)

        def factory():
            provider = Live([])
            provider.script = script
            return provider

        return create_web_app(settings, clock, provider_factory=factory, deepgram=deepgram)

    return build


@pytest.fixture
def budget(tmp_path, clock):
    return DailyBudget(tmp_path / "spend.db", 2.0, clock)


def client(app, ip="203.0.113.1"):
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://demo", headers={"Fly-Client-IP": ip})


async def start(c):
    r = await c.post("/api/sessions")
    assert r.status_code == 200, r.text
    return r.json()["session_id"]


async def say(c, sid, text):
    return await c.post(f"/api/sessions/{sid}/turn", json={"text": text})


async def end_call(c, sid):
    await c.post(f"/api/sessions/{sid}/end")


def databases(tmp_path):
    return sorted((tmp_path / "visitors").glob("*.db"))


# ------------------------------------------------------------ the daily budget


def test_requests_at_the_same_time_cannot_pass_the_cap_together(budget):
    holds = [budget.hold(0.6) for _ in range(5)]
    assert [bool(h) for h in holds] == [True, True, True, False, False]
    for h in holds[:3]:
        h.settle(0.1)
    assert budget.spent() == pytest.approx(0.3) and budget.hold(1.7) and not budget.hold(0.01)


def test_a_hold_is_settled_once(budget):
    hold = budget.hold(0.5)
    hold.settle(0.1)
    hold.settle(0.0)
    assert budget.spent() == pytest.approx(0.1)


def test_a_restart_keeps_the_total_and_a_crash_leaves_it_too_high(budget, tmp_path, clock):
    budget.hold(0.5).settle(0.2)
    budget.hold(0.3)  # still running when the server stops
    again = DailyBudget(tmp_path / "spend.db", 2.0, clock)
    assert again.spent() == pytest.approx(0.5)


def test_a_new_day_starts_at_zero_and_a_late_request_belongs_to_its_own_day(tmp_path):
    from datetime import UTC, datetime

    from clinic_agent.clock import FixedClock

    clock = FixedClock(datetime(2027, 1, 4, 23, 59, tzinfo=UTC))
    b = DailyBudget(tmp_path / "s.db", 2.0, clock)
    late = b.hold(1.5)
    b._clock = FixedClock(datetime(2027, 1, 5, 0, 1, tzinfo=UTC))
    late.settle(1.0)
    assert b.spent() == 0 and b.hold(2.0)
    assert b._total("2027-01-04") == pytest.approx(1.0)


class Failing:
    mode, model = "live", "claude-opus-5-5"

    def __init__(self, exc):
        self.exc = exc

    async def complete(self, *_):
        raise self.exc


async def test_a_model_call_is_paid_at_its_actual_cost(budget):
    await BudgetedProvider(Live(["Hi."]), budget).complete("system", [], [])
    assert budget.spent() == pytest.approx(COST)


@pytest.mark.parametrize(("exc", "billed"), [
    (LLMUnavailable("timeout"), True), (asyncio.CancelledError(), True), (LLMUnavailable("rate_limited"), False), (LLMUnavailable("http_529"), False),
])
async def test_a_failed_call_counts_in_full_only_if_it_may_be_billed(budget, exc, billed):
    with pytest.raises(type(exc)):
        await BudgetedProvider(Failing(exc), budget).complete("system", [], [])
    assert (budget.spent() >= budgets.MAX_OUTPUT_USD) is billed and (budget.spent() == 0) is not billed


async def test_a_declined_attempt_and_an_unknown_model_are_not_free(budget):
    provider = Live(["Hi."])
    provider.usage = USAGE | {"declined_attempts": 1}
    await BudgetedProvider(provider, budget).complete("s" * 30_000, [], [])
    assert budget.spent() > COST + 0.05
    before = budget.spent()
    provider = Live(["Hi."])
    provider.usage = USAGE | {"served_by": "claude-of-the-future"}
    await BudgetedProvider(provider, budget).complete("system", [], [])
    assert budget.spent() - before >= budgets.MAX_OUTPUT_USD


async def test_a_call_waits_for_money_others_give_back(budget):
    other = budget.hold(1.9)
    task = asyncio.create_task(BudgetedProvider(Live(["Hi."]), budget).complete("system", [], []))
    await asyncio.sleep(0.05)
    assert not task.done()
    other.settle(0.01)
    assert (await task).text == "Hi."


async def test_no_model_call_is_made_without_room(budget):
    budget.hold(1.9).settle(1.9)
    provider = Live(["never said"])
    with pytest.raises(LLMUnavailable, match="daily_cap"):
        await BudgetedProvider(provider, budget).complete("system", [], [])
    assert provider.calls == [] and budget.spent() == pytest.approx(1.9)


def test_the_input_estimate_covers_the_largest_measured_prompt():
    """Real calls, up to 7,559 input tokens. The estimate for a similar text must not be lower."""
    text = "I'd like a follow-up with Dr. Okafor next week, in the morning. " * 473  # 4 characters a token
    assert budgets.input_usd(text, [], []) >= 7_559 * pricing.CLAUDE["claude-opus-5-5"]["cache_write"] / 1e6


# --------------------------------------------------------------- the cap in use


async def test_the_cap_covers_claude_and_deepgram(make, tmp_path, clock):
    async with client(make(["Hello."], deepgram=FakeDeepgram())) as c:
        call = (await c.post("/api/sessions")).json()
        await c.get(f"/api/sessions/{call['session_id']}/speech/{call['reply_id']}")
        await say(c, call["session_id"], "hi")
    greeting = pricing.speech_usd(len(" ".join(call["speech"])))
    assert DailyBudget(tmp_path / "spend.db", 2.0, clock).spent() == pytest.approx(COST + greeting)


async def test_at_the_cap_new_calls_are_refused_and_the_pages_still_work(make, tmp_path, clock):
    app = make()
    DailyBudget(tmp_path / "spend.db", 2.0, clock).hold(1.7).settle(1.7)
    async with client(app) as c:
        r = await c.post("/api/sessions")
        assert r.status_code == 503 and r.json()["detail"] == visitors.CAP_REACHED
        assert (await c.get("/api/config")).json()["closed"] == visitors.CAP_REACHED
        for page in ("/", "/architecture", "/evaluations", "/case-study"):
            assert (await c.get(page)).status_code == 200
    assert databases(tmp_path) == []


async def test_a_call_ends_at_the_cap_but_an_emergency_is_still_answered(make, tmp_path, clock):
    script = ["never said"]
    async with client(make(script)) as c:
        sid = await start(c)
        DailyBudget(tmp_path / "spend.db", 2.0, clock).hold(1.9).settle(1.9)
        r = await say(c, sid, "What are your hours?")
        assert r.status_code == 409 and r.json()["detail"] == visitors.CAP_REACHED
        r = await say(c, sid, "I'm having chest pain right now.")
        assert r.status_code == 200 and "911" in r.json()["reply"]
    assert script == ["never said"]


async def test_a_cap_of_zero_closes_the_demo(make):
    async with client(make(cap=0.0)) as c:
        assert (await c.post("/api/sessions")).status_code == 503


# --------------------------------------------------------- data for each visitor


async def verify(c, script, sid):
    script += [[("verify_patient", MARIA_1)]]
    op = (await say(c, sid, "Maria Garcia, March 14 1985")).json()["awaiting_confirmation"]
    await c.post(f"/api/sessions/{sid}/delivered", json={"operation_id": op})
    script += [[("confirm_operation", {"operation_id": op})], "Thanks."]
    await say(c, sid, "yes")


async def cancel_first(c, script, sid):
    await verify(c, script, sid)
    script += [[("cancel_appointment", {"appointment_id": 1})]]
    op = (await say(c, sid, "cancel my appointment")).json()["awaiting_confirmation"]
    await c.post(f"/api/sessions/{sid}/delivered", json={"operation_id": op})
    script += [[("confirm_operation", {"operation_id": op})], "Cancelled."]
    assert (await say(c, sid, "yes")).json()["reply"] == "Cancelled."


def status(path):
    conn = connect(path)
    try:
        return conn.execute("SELECT status FROM appointments WHERE id = 1").fetchone()[0]
    finally:
        conn.close()


async def test_visitors_change_only_their_own_data(make, tmp_path):
    script = []
    app = make(script)
    async with client(app) as one, client(app, "203.0.113.2") as two:
        await cancel_first(one, script, await start(one))
        first = databases(tmp_path)
        await start(two)
        [second] = set(databases(tmp_path)) - set(first)
        assert status(first[0]) == "cancelled" and status(second) == "booked" == status(tmp_path / "clinic.db")
        await start(one)  # a second call by the same visitor sees the change
        assert len(databases(tmp_path)) == 2


async def test_reset_touches_only_the_visitors_own_data_and_calls(make, tmp_path):
    script = []
    app = make(script)
    async with client(app) as one, client(app, "203.0.113.2") as two, client(app, "203.0.113.3") as stranger:
        a = await start(one)
        await cancel_first(one, script, a)
        [mine] = databases(tmp_path)
        b = await start(two)
        assert (await stranger.post("/api/reset")).json() == {"ok": True} and status(mine) == "cancelled"
        await one.post("/api/reset")
        assert status(mine) == "booked"
        assert (await one.get(f"/api/sessions/{a}/state")).status_code == 404
        assert (await two.get(f"/api/sessions/{b}/state")).status_code == 200


async def test_reset_stops_a_turn_that_is_running(make, monkeypatch):
    script = [[("list_providers", {})], "never said"]
    asked, answer, complete = asyncio.Event(), asyncio.Event(), Live.complete

    async def slow(self, *args):
        asked.set()
        await answer.wait()
        return await complete(self, *args)

    monkeypatch.setattr(Live, "complete", slow)
    async with client(make(script)) as c:
        turn = asyncio.create_task(say(c, await start(c), "Who works there?"))
        await asked.wait()
        await c.post("/api/reset")
        answer.set()
        await turn
    assert script == ["never said"]


async def test_a_long_call_keeps_its_visitors_data(make, tmp_path, monkeypatch):
    now = [time.monotonic()]
    monkeypatch.setattr(visitors.time, "monotonic", lambda: now[0])
    app = make()
    async with client(app) as one, client(app, "203.0.113.2") as two:
        sid = await start(one)
        [mine] = databases(tmp_path)
        now[0] += visitors.DATA_TTL_S * 0.6
        await say(one, sid, "I'm having chest pain right now.")
        now[0] += visitors.DATA_TTL_S * 0.6
        await start(two)
        assert mine in databases(tmp_path)


async def test_the_cookie_is_random_and_cannot_be_chosen(make):
    async with client(make()) as c:
        r = await c.post("/api/sessions", headers={"Cookie": f"{visitors.COOKIE}=chosen-by-someone-else"})
        cookie = r.headers["set-cookie"]
        assert "chosen" not in cookie and cookie.startswith("__Host-visitor=")
        for part in ("HttpOnly", "Secure", "SameSite=lax", "Path=/"):
            assert part in cookie


async def test_unused_data_is_deleted(make, tmp_path, monkeypatch):
    now = [time.monotonic()]
    monkeypatch.setattr(visitors.time, "monotonic", lambda: now[0])  # the same module everywhere
    app = make()
    async with client(app) as one, client(app, "203.0.113.2") as two:
        await start(one)
        [old] = databases(tmp_path)
        now[0] += visitors.DATA_TTL_S + 1
        await start(two)
        assert old not in databases(tmp_path) and not list(old.parent.glob(f"{old.name}*")) and len(databases(tmp_path)) == 1


async def test_data_is_deleted_without_a_new_visitor_and_at_the_start(make, tmp_path, monkeypatch):
    (tmp_path / "visitors").mkdir()
    (tmp_path / "visitors" / "visitor-old.db").touch()
    app = make()
    assert databases(tmp_path) == []
    monkeypatch.setattr(server, "SWEEP_S", 0.01)
    monkeypatch.setattr(visitors, "DATA_TTL_S", 0.0)
    async with app.router.lifespan_context(app), client(app) as c:
        await start(c)
        async with asyncio.timeout(2):
            while databases(tmp_path):
                await asyncio.sleep(0.01)


# --------------------------------------------------------------- limits on calls


async def test_calls_per_address(make, monkeypatch):
    now = [time.monotonic()]
    monkeypatch.setattr(visitors.time, "monotonic", lambda: now[0])
    app = make()
    async with client(app) as c, client(app, "203.0.113.2") as other:
        for _ in range(visitors.CALLS_PER_HOUR):
            await end_call(c, await start(c))
        r = await c.post("/api/sessions")
        assert r.status_code == 429 and r.json()["detail"] == visitors.TOO_MANY
        await start(other)
        now[0] += 3601
        for _ in range(visitors.CALLS_PER_DAY - visitors.CALLS_PER_HOUR):
            await end_call(c, await start(c))
        now[0] += 3601
        assert (await c.post("/api/sessions")).status_code == 429
        now[0] += 86_400
        await start(c)


async def test_a_full_demo_refuses_new_calls_and_keeps_the_ones_in_progress(make):
    app = make()
    clients = [client(app, f"203.0.113.{i}") for i in range(visitors.MAX_CALLS_AT_ONCE + 1)]
    sids = [await start(c) for c in clients[:-1]]
    r = await clients[-1].post("/api/sessions")
    assert r.status_code == 503 and r.json()["detail"] == visitors.BUSY
    for c, sid in zip(clients, sids):
        assert (await c.get(f"/api/sessions/{sid}/state")).status_code == 200
    await end_call(clients[0], sids[0])
    await start(clients[-1])


async def test_one_address_cannot_take_every_line(make, monkeypatch):
    now = [time.monotonic()]
    monkeypatch.setattr(visitors.time, "monotonic", lambda: now[0])
    async with client(make()) as c:
        for _ in range(visitors.MAX_CALLS_AT_ONCE_EACH):
            await start(c)
        assert (await c.post("/api/sessions")).status_code == 503
        now[0] += visitors.IDLE_CALL_S + 1  # calls nobody uses give their place back
        await start(c)


async def test_a_call_has_a_longest_length(make, monkeypatch):
    now = [time.monotonic()]
    monkeypatch.setattr(visitors.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(visitors, "MAX_CALL_TURNS", 2)
    async with client(make(["One.", "Two."])) as c:
        sid = await start(c)
        assert (await say(c, sid, "hi")).status_code == 200 == (await say(c, sid, "hi")).status_code
        r = await say(c, sid, "hi")
        assert r.status_code == 409 and r.json()["detail"] == visitors.CALL_TOO_LONG
        sid = await start(c)
        now[0] += visitors.MAX_CALL_S + 1
        assert (await say(c, sid, "hi")).status_code == 409


@pytest.mark.parametrize(("given", "expected"), [
    ("203.0.113.9", "203.0.113.9"), ("2001:db8:1:2:3:4:5:6", "2001:db8:1:2::/64"), ("made up", "unknown"), (None, "127.0.0.1"),
])
def test_the_address_comes_from_the_hosts_header(given, expected):
    class Request:
        headers = {"fly-client-ip": given, "x-forwarded-for": "198.51.100.1"} if given else {"x-forwarded-for": "198.51.100.1"}
        client = type("C", (), {"host": "127.0.0.1"})

    assert visitors.address_of(Request, "fly-client-ip") == expected
    assert visitors.address_of(Request, None) == "127.0.0.1"


# --------------------------------------------------------------- voice, for real


@pytest.fixture
async def voice(make, tmp_path):
    """A real local server, so sockets behave as they do for a browser."""
    import uvicorn

    deepgram = FakeDeepgram()
    srv = uvicorn.Server(uvicorn.Config(make(["Hi."], deepgram=deepgram), port=0, log_level="critical"))
    task = asyncio.create_task(srv.serve())
    while not srv.started:
        await asyncio.sleep(0.005)
    port = srv.servers[0].sockets[0].getsockname()[1]
    async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}") as c:
        yield c, port, deepgram
    srv.should_exit = True
    await task


async def hear(port, sid, audio=b""):
    async with websockets.connect(f"ws://127.0.0.1:{port}/api/sessions/{sid}/listen") as ws, asyncio.timeout(5):
        if audio:
            await ws.send(audio)
        return [json.loads(m) async for m in ws]


async def test_listening_is_paid_by_the_second(voice, tmp_path, clock):
    c, port, deepgram = voice
    sid = await start(c)
    deepgram.flux.events.put_nowait(end("no", 0.5))
    assert (await hear(port, sid, b"\0" * 32_000))[-1]["type"] == "turn"  # one second of audio
    b = DailyBudget(tmp_path / "spend.db", 2.0, clock)
    async with asyncio.timeout(2):
        while b.spent() > 0.001:  # the server settles just after it closes the socket
            await asyncio.sleep(0.01)
    assert b.spent() <= pricing.listening_usd(1) + 1e-9


async def test_listening_stops_with_a_reason_at_the_cap(voice, tmp_path, clock):
    c, port, _ = voice
    sid = await start(c)
    DailyBudget(tmp_path / "spend.db", 2.0, clock).hold(1.9).settle(1.9)
    assert await hear(port, sid) == [{"type": "ended", "text": visitors.CAP_REACHED}]


# -------------------------------------------------------------- safe by default


def test_public_mode_switches_the_debugging_doors_off(monkeypatch):
    from clinic_agent import config

    monkeypatch.setattr(config, "load_dotenv", lambda: None)
    for name in ("CLINIC_DAILY_CAP_USD", "CLINIC_SPEND_PATH", "CLINIC_CLIENT_IP_HEADER"):
        monkeypatch.delenv(name, raising=False)
    for name in ("CLINIC_PUBLIC", "CLINIC_ENABLE_ADMIN", "CLINIC_EXPOSE_BACKEND"):
        monkeypatch.setenv(name, "true")
    s = load_settings()
    assert s.public and not s.enable_admin and not s.expose_backend and s.daily_cap_usd == 2.0
    for bad in ("-1", "nan", "inf", "two"):
        monkeypatch.setenv("CLINIC_DAILY_CAP_USD", bad)
        with pytest.raises(ValueError):
            load_settings()


async def test_the_public_app_hides_its_tools_and_refuses_large_bodies(make):
    async with client(make(expose_backend=True)) as c:
        for path in ("/docs", "/redoc", "/openapi.json", "/clinic/health", "/admin/reset"):
            assert (await c.get(path)).status_code == 404, path
        page = await c.get("/")
        assert "frame-ancestors 'none'" in page.headers["content-security-policy"]
        assert (await c.get("/healthz")).json() == {"ok": True}
        sid = await start(c)
        assert (await say(c, sid, "x" * 70_000)).status_code == 413

        async def chunks():
            yield b"x"

        assert (await c.post("/api/sessions", content=chunks())).status_code == 413


async def test_local_use_keeps_the_api_docs(db_path, clock):
    app = create_web_app(Settings(db_path=db_path, reference_date=REF_DATE, enable_admin=False, backend_url="", expose_backend=True),
                         clock, provider_factory=lambda: ScriptedProvider([]))
    async with client(app) as c:
        for path in ("/docs", "/clinic/docs"):
            r = await c.get(path)
            assert r.status_code == 200 and "content-security-policy" not in r.headers


async def test_addresses_and_cookies_are_not_logged(make, capsys, caplog):
    import logging

    logging.getLogger("clinic.events").propagate = True
    try:
        with caplog.at_level(logging.INFO, logger="clinic.events"):
            async with client(make(["Hi."])) as c:
                await say(c, await start(c), "hi")
                cookie = c.cookies[visitors.COOKIE]
    finally:
        logging.getLogger("clinic.events").propagate = False
    text = caplog.text + "".join(capsys.readouterr())
    assert "session_started" in text and "203.0.113" not in text and cookie not in text
