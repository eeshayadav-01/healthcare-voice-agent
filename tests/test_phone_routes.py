"""Phone calls through the real server, with a stand-in for Twilio: who gets in, and what it may cost."""

import asyncio
import json
import logging
import re
import subprocess
import sys
import xml.etree.ElementTree as ET
from contextlib import asynccontextmanager

import httpx
import pytest
import uvicorn
import websockets
from twilio.request_validator import RequestValidator

from clinic_agent import config, pricing
from clinic_agent.agent.llm import LLMUnavailable
from clinic_agent.call_session import SPOKEN_LIMIT
from clinic_agent.config import PhoneSettings, Settings, load_settings
from clinic_agent.phone import call as phone_call
from clinic_agent.phone import routes
from clinic_agent.web import budget as budgets
from clinic_agent.web import listening, server, visitors
from clinic_agent.web.budget import DailyBudget
from clinic_agent.web.server import create_web_app

from .conftest import MARIA_1, REF_DATE
from .fake_deepgram import FakeDeepgram, end
from .fake_twilio import FakeTwilio
from .test_public import Live

pytestmark = pytest.mark.anyio
TOKEN = "not-a-real-token"
URL = "https://clinic.example"
WSS = "wss://clinic.example/phone/audio"
CALLER, OTHER, STRANGER = "+15551230001", "+15551230002", "+15559990003"
PHONE = PhoneSettings(TOKEN, URL, frozenset({CALLER, OTHER}))
PRICE = pricing.phone_usd(routes.MAX_BILLED_S)
sign = RequestValidator(TOKEN).compute_signature


@pytest.fixture(autouse=True)
def quick(monkeypatch):
    for name, seconds in {"SILENCE_S": 0.6, "GOODBYE_S": 0.2, "GUARD_S": 0.05}.items():
        monkeypatch.setattr(phone_call, name, seconds)
    monkeypatch.setattr(listening, "hold_seconds", lambda *_, **__: 0)


class World:
    """The server, and Twilio on the other side of it."""

    def __init__(self, web, deepgram, script, budget, folder, port):
        self.web, self.deepgram, self.script, self.budget, self.folder, self.port = web, deepgram, script, budget, folder, port

    async def post(self, path, fields, signature=None, url=URL):
        headers = {"X-Twilio-Signature": sign(url + path, fields) if signature is None else signature}
        return await self.web.post(path, data=fields, headers=headers)

    async def dial(self, call_id="CA1", number=CALLER):
        """The TwiML answer to an incoming call."""
        r = await self.post("/phone/incoming", {"CallSid": call_id, "From": number, "To": "+15550000000"})
        assert r.status_code == 200 and r.headers["content-type"].startswith("application/xml")
        return ET.fromstring(r.text)

    async def code(self, call_id="CA1", number=CALLER):
        return (await self.dial(call_id, number)).find("Connect/Stream/Parameter").get("value")

    async def after(self, call_id="CA1"):
        return ET.fromstring((await self.post("/phone/ended", {"CallSid": call_id})).text)

    def socket(self, signature=None, path="/phone/audio"):
        signature = sign(WSS, {}) if signature is None else signature
        return websockets.connect(f"ws://127.0.0.1:{self.port}{path}", additional_headers={"X-Twilio-Signature": signature})

    @asynccontextmanager
    async def on_the_line(self, call_id="CA1", number=CALLER, code=None):
        """A connected call. Yields the stand-in, whose `gone` is set when our server closes the stream."""
        code = code or await self.code(call_id, number)
        twilio = FakeTwilio()
        async with self.socket() as ws:
            await ws.send(json.dumps({"event": "connected", "protocol": "Call", "version": "1.0.0"}))
            await ws.send(json.dumps({"event": "start", "start": {
                "streamSid": "MZ1", "callSid": call_id, "customParameters": {"code": code}}}))
            twilio.gone = asyncio.Event()

            async def play():
                async for text in ws:
                    await twilio.send(text)
                twilio.gone.set()

            async def speak():
                async for event in twilio.events():
                    await ws.send(json.dumps(event))
                await ws.close()

            tasks = [asyncio.create_task(play()), asyncio.create_task(speak())]
            try:
                yield twilio
            finally:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)

    async def until(self, ready, what="that"):
        try:
            async with asyncio.timeout(3):
                while not ready():
                    await asyncio.sleep(0.005)
        except TimeoutError:
            raise AssertionError(f"never happened: {what}; {self.deepgram.spoken}") from None

    async def idle(self):
        """Every call is over and its data is gone."""
        await self.until(lambda: not self.data() and self.set_aside() < 1e-9, "the clean-up")

    def set_aside(self):
        return self.budget._held.get(self.budget.today(), 0.0)

    def data(self):
        return list(self.folder.glob("call-*"))


@asynccontextmanager
async def running_world(tmp_path, clock, monkeypatch, phone):
    budgets = []

    class Watched(DailyBudget):
        def __init__(self, *args):
            super().__init__(*args)
            self.most = 0.0
            budgets.append(self)

        def _add(self, day, usd):
            super()._add(day, usd)
            self.most = max(self.most, self._total(day))

    monkeypatch.setattr(server, "DailyBudget", Watched)
    script, deepgram = [], FakeDeepgram()

    def factory():
        provider = Live([])
        provider.script = script
        return provider

    settings = Settings(db_path=tmp_path / "clinic.db", reference_date=REF_DATE, enable_admin=False, backend_url="",
                        public=True, spend_path=tmp_path / "spend.db", client_ip_header="fly-client-ip", phone=phone)
    app = create_web_app(settings, clock, provider_factory=factory, deepgram=deepgram)
    running = uvicorn.Server(uvicorn.Config(app, port=0, log_level="critical", lifespan="on"))
    task = asyncio.create_task(running.serve())
    while not running.started:
        await asyncio.sleep(0.005)
    port = running.servers[0].sockets[0].getsockname()[1]
    async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}") as web:
        yield World(web, deepgram, script, budgets[0], tmp_path / "phone-calls", port)
    running.should_exit = True
    async with asyncio.timeout(5):
        await task


@pytest.fixture
async def world(tmp_path, clock, monkeypatch):
    async with running_world(tmp_path, clock, monkeypatch, PHONE) as world:
        yield world


# ------------------------------------------------------------- only from Twilio


def test_the_signature_check_agrees_with_twilios_published_example():
    # https://www.twilio.com/docs/usage/security
    fields = {"CallSid": "CA1234567890ABCDE", "Caller": "+12349013030", "Digits": "1234", "From": "+12349013030", "To": "+18005551212"}
    check = RequestValidator("12345")
    signature = check.compute_signature("https://mycompany.com/myapp.php?foo=1&bar=2", fields)
    assert signature == "0/KCTR6DLpKmkAf8muzZqo1nDgQ="
    assert check.validate("https://mycompany.com/myapp.php?foo=1&bar=2", fields, signature)


@pytest.mark.parametrize("path", ["/phone/incoming", "/phone/ended"])
@pytest.mark.parametrize("fault", ["none", "wrong", "other_token", "other_url", "changed", "repeated", "query", "not_ascii"])
async def test_requests_twilio_did_not_sign_are_refused(world, path, fault):
    fields = {"CallSid": "CA1", "From": CALLER}
    good = sign(URL + path, fields)
    signature = {"none": "", "wrong": good[:-2] + "x=", "other_token": RequestValidator("other").compute_signature(URL + path, fields),
                 "other_url": sign("https://elsewhere.example" + path, fields)}.get(fault, good)
    body, target = "CallSid=CA1&From=%2B15551230001", path
    if fault == "changed":
        body = body.replace("0001", "0002")
    elif fault == "repeated":
        body = "From=%2B15559990003&" + body
    elif fault == "query":
        target += "?From=x"
    headers = {"Content-Type": "application/x-www-form-urlencoded", "X-Twilio-Signature": signature}
    if fault == "not_ascii":
        headers["X-Twilio-Signature"] = "\u00e9" * 28
        headers = {k: v.encode("latin-1") for k, v in headers.items()}
    r = await world.web.post(target, content=body, headers=headers)
    assert r.status_code == 403 and not r.content
    assert world.budget._total(world.budget.today()) == 0


async def test_the_same_request_with_the_right_signature_is_answered(world):
    connect = (await world.dial()).find("Connect")
    assert connect.get("action") == URL + "/phone/ended" and connect.find("Stream").get("url") == WSS


@pytest.mark.parametrize("signature", ["", "wrong", sign("https://clinic.example/phone/audio", {})])
async def test_the_audio_cannot_be_opened_without_twilios_signature(world, signature):
    await world.code()
    with pytest.raises(websockets.InvalidStatus) as refused:
        async with world.socket(signature):
            pass
    assert refused.value.response.status_code == 403


async def refused_stream(world, *messages):
    async with world.socket() as ws:
        for message in messages:
            await ws.send(message if isinstance(message, str) else json.dumps(message))
        async with asyncio.timeout(3):
            await ws.wait_closed()
    assert not world.deepgram.spoken and not world.data()


async def test_a_stream_needs_the_code_of_its_own_call(world):
    one, two = await world.code("CA1"), await world.code("CA2", OTHER)

    def begin(call_id, **parameters):
        return {"event": "start", "start": {"streamSid": "MZ1", "callSid": call_id, "customParameters": parameters}}

    for message in (begin("CA1", code=two), begin("CA1", code="x"), begin("CA1"), begin("CA9", code=one), "not json",
                    {"event": "start"}, {"event": "start", "start": None}):
        await refused_stream(world, message)
    async with world.on_the_line("CA1", code=one):  # the right one still works
        await world.until(lambda: world.deepgram.spoken, "the greeting")


async def test_a_code_works_once(world):
    code = await world.code()
    async with world.on_the_line(code=code):
        await world.until(lambda: world.deepgram.spoken, "the greeting")
        async with world.socket() as ws:
            await ws.send(json.dumps({"event": "start", "start": {
                "streamSid": "MZ2", "callSid": "CA1", "customParameters": {"code": code}}}))
            async with asyncio.timeout(3):
                await ws.wait_closed()
    assert len(world.deepgram.spoken) == 1


async def test_a_stream_that_says_nothing_is_closed(world, monkeypatch):
    monkeypatch.setattr(routes, "START_S", 0.05)
    await refused_stream(world, {"event": "connected"})


async def test_a_code_expires_and_gives_its_place_back(world, monkeypatch):
    monkeypatch.setattr(routes, "CONNECT_S", 0.05)
    code = await world.code()
    await world.until(lambda: world.set_aside() < 1e-9, "the end of the wait")
    assert world.budget.spent() == pytest.approx(pricing.phone_usd(1))  # Twilio did answer the call
    await refused_stream(world, {"event": "start", "start": {"streamSid": "MZ1", "callSid": "CA1", "customParameters": {"code": code}}})


# ----------------------------------------------------------------- who may call


@pytest.mark.parametrize("number", [STRANGER, "", "anonymous", "+266696687", CALLER[1:], CALLER + "0"])
async def test_only_approved_callers_are_answered(world, number):
    answer = await world.dial(number=number)
    assert [e.tag for e in answer] == ["Reject"]  # not billed
    assert world.budget._total(world.budget.today()) == 0


async def test_the_agent_is_not_told_who_is_calling(world, caplog):
    log = logging.getLogger("clinic.events")
    log.propagate = True
    seen = []
    complete = Live.complete

    async def watched(self, system, messages, tools):
        seen.append(system + json.dumps(messages, default=str))
        return await complete(self, system, messages, tools)

    Live.complete = watched
    try:
        with caplog.at_level(logging.INFO):
            world.script.append("What is your name and date of birth?")
            async with world.on_the_line() as twilio:
                await world.until(lambda: twilio.count("mark") == 1 and world.deepgram.connections, "the greeting")
                world.deepgram.connections[-1].hears(end("cancel my appointment"))
                await world.until(lambda: len(world.deepgram.spoken) == 2, "the reply")
                twilio.hang_up()
                await world.idle()
            await world.dial("CA7", STRANGER)
    finally:
        Live.complete = complete
        log.propagate = False
    assert seen and not any("5551230001" in s or "123-0001" in s for s in seen)
    # Logs: masked numbers, no words, no keys.
    assert "***01" in caplog.text and "***03" in caplog.text
    for secret in ("15551230001", "5559990003", "cancel my appointment", TOKEN):
        assert secret not in caplog.text


async def test_two_phone_calls_at_once_and_a_third_is_busy(world):
    async with world.on_the_line("CA1") as one, world.on_the_line("CA2", OTHER) as two:
        await world.until(lambda: len(world.deepgram.spoken) == 2 and len(world.data()) >= 2, "both greetings")
        databases = [p for p in world.data() if p.suffix == ".db"]
        assert len(databases) == 2  # each has its own
        third = await world.dial("CA3", OTHER)
        assert third.find("Reject").get("reason") == "busy"
        one.hang_up()
        await world.until(lambda: len([p for p in world.data() if p.suffix == ".db"]) == 1, "the first call's end")
        assert not two.gone.is_set()
        assert (await world.dial("CA4", OTHER)).find("Connect") is not None  # its place is free


async def test_calls_per_hour_are_limited(world, monkeypatch):
    monkeypatch.setattr(visitors, "CALLS_PER_HOUR", 1)
    async with world.on_the_line() as twilio:
        await world.until(lambda: world.deepgram.spoken, "the greeting")
        twilio.hang_up()
        await world.idle()
    assert (await world.dial("CA2")).find("Reject") is not None
    assert (await world.dial("CA3", OTHER)).find("Connect") is not None


async def test_twilio_asking_twice_about_a_call_takes_one_place(world):
    first, second = await world.code(), await world.code()
    assert first != second
    assert world.budget._total(world.budget.today()) == pytest.approx(PRICE)
    async with world.on_the_line(code=second):
        await world.until(lambda: world.deepgram.spoken, "the greeting")
        assert (await world.dial()).find("Reject") is not None  # already talking


# --------------------------------------------------------------- a call's life


async def test_a_whole_call_leaves_no_data_and_costs_what_it_used(world):
    world.script.append("You're welcome. Have a good day!")
    async with world.on_the_line() as twilio:
        await world.until(lambda: twilio.count("mark") == 1 and world.deepgram.connections, "the greeting")
        assert world.data()
        world.deepgram.connections[-1].hears(end("that's all"))
        async with asyncio.timeout(3):
            await twilio.gone.wait()
    await world.idle()
    answer = await world.after()
    assert [e.tag for e in answer] == ["Hangup"]
    assert pricing.phone_usd(1) < world.budget.spent() < pricing.phone_usd(1) + 0.02


async def test_the_data_waits_for_a_change_that_is_being_saved(world, monkeypatch):
    asked, answer = asyncio.Event(), asyncio.Event()
    complete = Live.complete

    async def slow(self, *args):
        asked.set()
        await answer.wait()
        return await complete(self, *args)

    monkeypatch.setattr(Live, "complete", slow)
    world.script.append("Hello.")
    async with world.on_the_line() as twilio:
        await world.until(lambda: twilio.count("mark") == 1 and world.deepgram.connections, "the greeting")
        world.deepgram.connections[-1].hears(end("hello"))
        await asked.wait()
        twilio.hang_up()
        await twilio.gone.wait()
        assert world.data() and world.set_aside() > 0  # the turn is still running
        answer.set()
        await world.idle()
    assert len(world.deepgram.spoken) == 1


async def test_a_limit_is_spoken_because_the_caller_has_no_screen(world, monkeypatch):
    monkeypatch.setattr(visitors, "MAX_CALL_TURNS", 0)
    async with world.on_the_line() as twilio:
        async with asyncio.timeout(3):
            await twilio.gone.wait()
    await world.idle()
    assert world.deepgram.spoken[-1] == SPOKEN_LIMIT


async def test_a_new_call_starts_with_fresh_data(world):
    from clinic_agent.backend.db import connect

    counts = []
    for call_id in ("CA1", "CA2"):
        async with world.on_the_line(call_id) as twilio:
            await world.until(lambda: twilio.count("mark") == 1, "the greeting")
            [path] = [p for p in world.data() if p.suffix == ".db"]
            conn = connect(path)
            counts.append(conn.execute("SELECT COUNT(*) FROM appointments WHERE status = 'booked'").fetchone()[0])
            conn.execute("UPDATE appointments SET status = 'cancelled'")
            conn.commit()
            conn.close()
            twilio.hang_up()
            await world.idle()
    assert counts[0] == counts[1] > 0


async def test_a_dropped_stream_is_explained_by_twilio(world):
    async with world.on_the_line() as twilio:
        await world.until(lambda: twilio.count("mark") == 1, "the greeting")
        twilio.drop()
        await world.idle()
    answer = await world.after()
    assert [e.tag for e in answer] == ["Say", "Hangup"] and "911" in answer.find("Say").text
    assert [e.tag for e in await world.after("CA-unknown")] == ["Say", "Hangup"]  # such as after a restart


async def test_the_page_cannot_see_phone_calls(world, monkeypatch):
    answered = []
    monkeypatch.setattr(routes, "PhoneCall", lambda session, *rest: answered.append(session) or phone_call.PhoneCall(session, *rest))
    async with world.on_the_line():
        await world.until(lambda: answered, "the call")
        for path in ("trace", "summary", "state"):
            assert (await world.web.get(f"/api/sessions/{answered[0].id}/{path}")).status_code == 404


async def test_a_server_that_stops_ends_its_calls(world):
    async with world.on_the_line() as twilio:
        await world.until(lambda: twilio.count("mark") == 1, "the greeting")
        # The fixture stops the server next; it must not hang.


async def test_a_server_that_stops_waits_for_a_call_that_is_being_cleaned_up(world, monkeypatch):
    boards, asked, answer = [], asyncio.Event(), asyncio.Event()
    run = routes.Switchboard._run

    async def watched(self, *args):
        boards.append(self)
        await run(self, *args)

    async def slow(self, *_):
        asked.set()
        await answer.wait()
        raise LLMUnavailable("refusal")

    monkeypatch.setattr(routes.Switchboard, "_run", watched)
    monkeypatch.setattr(Live, "complete", slow)
    async with world.on_the_line() as twilio:
        await world.until(lambda: twilio.count("mark") == 1 and world.deepgram.connections, "the greeting")
        world.deepgram.connections[-1].hears(end("hello"))
        await asked.wait()
        twilio.hang_up()
        await twilio.gone.wait()
        closing = asyncio.create_task(boards[0].close())
        await asyncio.sleep(0.05)
        assert not closing.done() and world.data()
        answer.set()
        async with asyncio.timeout(3):
            await closing
        assert not world.data() and world.set_aside() < 1e-9


async def test_after_a_drop_twilio_can_ask_before_the_call_is_cleaned_up(world, monkeypatch):
    listen = FakeDeepgram.listen

    @asynccontextmanager
    async def slow_to_close(self):
        async with listen(self) as flux:
            try:
                yield flux
            finally:
                await asyncio.sleep(0.4)

    async with world.on_the_line() as twilio:
        await world.until(lambda: twilio.count("mark") == 1 and world.deepgram.connections, "the greeting")
        monkeypatch.setattr(FakeDeepgram, "listen", slow_to_close)
        world.deepgram.connections[-1].hears(end("I want to kill myself"))
        await world.until(lambda: len(world.deepgram.spoken) == 2 and len(world.deepgram.connections) > 1, "the advice")
        twilio.drop()
        assert "988" in (await world.after()).find("Say").text
        await world.idle()


async def test_a_repeated_webhook_counts_as_one_call(world, monkeypatch):
    monkeypatch.setattr(visitors, "CALLS_PER_HOUR", 1)
    assert await world.code() != await world.code()  # the second answer is a yes as well
    assert (await world.dial("CA2")).find("Reject") is not None


async def test_a_repeated_webhook_at_the_cap_gets_the_same_message_and_costs_nothing_more(world):
    world.budget.hold(1.7).settle(1.7)
    first, spent = await world.dial(), world.budget.spent()
    assert [e.tag for e in first] == [e.tag for e in await world.dial()] == ["Say", "Hangup"]
    assert world.budget.spent() == spent


# -------------------------------------------------------------- the shared cap


async def test_twilios_cost_is_set_aside_before_the_call_is_answered(world):
    await world.dial()
    assert world.budget._total(world.budget.today()) == pytest.approx(PRICE)


async def test_at_the_cap_approved_callers_are_told_once_a_day(world):
    world.budget.hold(1.7).settle(1.7)
    answer = await world.dial()
    assert [e.tag for e in answer] == ["Say", "Hangup"] and "911" in answer.find("Say").text
    spent = world.budget.spent()
    assert spent == pytest.approx(1.7 + pricing.phone_usd(1))
    assert (await world.dial("CA2")).find("Reject") is not None  # free
    assert (await world.dial("CA3", STRANGER)).find("Reject") is not None
    assert world.budget.spent() == spent


async def test_browser_and_phone_calls_together_stay_under_the_cap(world, monkeypatch):
    """Each side tries to spend the same last money at the same time, with expensive answers."""
    monkeypatch.setattr(Live, "usage", {"input_tokens": 1000, "output_tokens": 800, "cache_read_tokens": 0, "cache_write_tokens": 0})
    monkeypatch.setattr(budgets, "WAIT_FOR_ROOM_S", 0.05)
    world.budget.hold(1.0).settle(1.0)
    pages = [httpx.AsyncClient(base_url=world.web.base_url, headers={"Fly-Client-IP": f"203.0.113.{i}"}) for i in range(3)]
    world.script.extend(["We open at 8."] * 500)
    sids = [(await page.post("/api/sessions")).json()["session_id"] for page in pages]

    async def browse(page, sid):
        for _ in range(12):
            await page.post(f"/api/sessions/{sid}/turn", json={"text": "when do you open"})

    async with world.on_the_line("CA1"), world.on_the_line("CA2", OTHER):
        async def chat():
            for _ in range(60):
                for flux in world.deepgram.connections:
                    if not flux.closed.is_set() and flux.events.empty():
                        flux.hears(end("when do you open"))
                await asyncio.sleep(0.02)

        await asyncio.gather(chat(), *(browse(p, s) for p, s in zip(pages, sids)))
    for page in pages:
        await page.aclose()
    await world.idle()
    beyond = 2 * pricing.speech_usd(len(SPOKEN_LIMIT))  # the limit message, once in each phone call
    assert 1.5 < world.budget.most <= world.budget.cap_usd + beyond
    assert world.budget.spent() <= world.budget.cap_usd + beyond


# ------------------------------------------------------------- off by default

GOOD = {"TWILIO_AUTH_TOKEN": TOKEN, "CLINIC_PHONE_URL": URL + "/", "CLINIC_PHONE_CALLERS": f"{CALLER}, {OTHER}",
        "CLINIC_PUBLIC": "true", "DEEPGRAM_API_KEY": "not-real"}


@pytest.fixture
def env(monkeypatch):
    monkeypatch.setattr(config, "load_dotenv", lambda: None)
    for name in (*GOOD, "CLINIC_PHONE_PUBLIC_NUMBER"):
        monkeypatch.delenv(name, raising=False)
    return lambda **values: [monkeypatch.setenv(k, v) for k, v in values.items()]


def test_with_every_setting_the_phone_is_on(env):
    env(**GOOD)
    settings = load_settings()
    assert settings.phone == PHONE
    assert not any(secret in repr(settings) for secret in (TOKEN, CALLER, "not-real"))


@pytest.mark.parametrize(("name", "value"), [
    *((name, "") for name in GOOD), ("CLINIC_PHONE_URL", "http://clinic.example"), ("CLINIC_PHONE_URL", URL + "/phone"),
    ("CLINIC_PHONE_URL", "https://"), ("CLINIC_PHONE_CALLERS", "555-0100"), ("CLINIC_PHONE_CALLERS", f"{CALLER},*"),
])
def test_a_missing_or_wrong_setting_turns_only_the_phone_off(env, caplog, name, value):
    env(**{**GOOD, name: value})
    settings = load_settings()
    assert settings.phone is None and name in caplog.text
    assert TOKEN not in caplog.text and CALLER not in caplog.text


def test_without_twilio_settings_nothing_is_said_about_the_phone(env, caplog):
    env(CLINIC_PUBLIC="true", DEEPGRAM_API_KEY="not-real")
    assert load_settings().phone is None and not caplog.text


@pytest.mark.parametrize("changes", [{"phone": None}, {"public": False}])
def test_the_phone_routes_exist_only_when_it_is_on(tmp_path, clock, changes):
    settings = {"db_path": tmp_path / "c.db", "reference_date": REF_DATE, "enable_admin": False, "backend_url": "",
                "public": True, "spend_path": tmp_path / "s.db", "phone": PHONE, "llm_mode": "mock"}
    paths = lambda **c: {getattr(r, "path", "") for r in create_web_app(Settings(**{**settings, **c}), clock, deepgram=FakeDeepgram()).routes}
    assert not any(re.match("/phone", p) for p in paths(**changes)) and not (tmp_path / "phone-calls").exists()


def test_without_the_phone_twilios_package_is_not_even_loaded(tmp_path):
    code = ("import sys, pathlib; from clinic_agent.config import Settings; from clinic_agent.web.server import create_web_app;"
            f"create_web_app(Settings(db_path=pathlib.Path({str(tmp_path / 'c.db')!r}), reference_date=None, enable_admin=False,"
            "backend_url='', llm_mode='mock')); print('twilio' in sys.modules)")
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    assert out.stdout.strip() == "False"


@pytest.mark.parametrize(("seconds", "minutes"), [(0, 1), (1, 1), (60, 1), (61, 2), (600, 10)])
def test_twilio_bills_every_started_minute(seconds, minutes):
    assert pricing.phone_usd(seconds) == pytest.approx(minutes * (0.0085 + 0.0044))


# ------------------------------------------------- a number that anyone may call

PUBLIC = "+15305550100"


@pytest.fixture
async def opened(tmp_path, clock, monkeypatch):
    phone = PhoneSettings(TOKEN, URL, frozenset({CALLER}), public_number=PUBLIC)
    async with running_world(tmp_path, clock, monkeypatch, phone) as world:
        yield world


@pytest.mark.parametrize("number", [STRANGER, "anonymous", ""])
async def test_anyone_may_call_a_public_number(opened, number):
    assert (await opened.dial(number=number)).find("Connect") is not None


async def test_callers_of_a_public_number_are_told_that_it_is_a_demo(opened):
    async with opened.on_the_line(number=STRANGER) as twilio:
        await opened.until(lambda: opened.deepgram.spoken, "the greeting")
        greeting = opened.deepgram.spoken[0]
        assert "demo" in greeting and "real personal details" in greeting
        twilio.hang_up()
        await opened.idle()


async def test_strangers_leave_money_for_the_website_but_approved_callers_get_in(opened):
    opened.budget.hold(1.0).settle(1.0)
    assert (await opened.dial("CA1", STRANGER)).find("Reject") is not None  # free
    assert opened.budget.spent() == 1.0
    assert (await opened.dial("CA2", CALLER)).find("Connect") is not None


async def line(world):
    config = (await world.web.get("/api/config")).json()
    return config["phone"], config["phone_line"]


async def test_the_page_shows_the_number_only_while_strangers_can_call(opened):
    assert await line(opened) == (PUBLIC, "open")
    opened.budget.hold(1.0).settle(1.0)
    assert await line(opened) == (None, "closed")


async def test_without_a_public_number_the_page_says_that_callers_must_be_approved(world):
    assert await line(world) == (None, "approved")


@pytest.mark.parametrize("value, number", [(PUBLIC, PUBLIC), ("", None), ("530-555-0100", None)])
def test_a_wrong_public_number_leaves_the_line_to_approved_callers(env, caplog, value, number):
    env(**GOOD, CLINIC_PHONE_PUBLIC_NUMBER=value)
    phone = load_settings().phone
    assert phone.public_number == number and phone.callers == {CALLER, OTHER}
    assert ("CLINIC_PHONE_PUBLIC_NUMBER" in caplog.text) == (value == "530-555-0100")
    assert "555-0100" not in caplog.text
