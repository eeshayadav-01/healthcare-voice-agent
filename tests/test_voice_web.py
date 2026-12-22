"""Listening and speaking through the web server, with a fake Deepgram.

A real local server is used so that dropped sockets and cut-off downloads
behave as they do for a browser.
"""

import asyncio
import json
import logging
from contextlib import asynccontextmanager

import httpx
import pytest
import uvicorn
import websockets

from clinic_agent.agent.llm import ScriptedProvider
from clinic_agent.config import Settings
from clinic_agent.web import listening
from clinic_agent.web.server import create_web_app

from .conftest import JAMES, MARIA_1, REF_DATE, booked_count
from .fake_deepgram import DROP, FakeDeepgram, end, start, update

pytestmark = pytest.mark.anyio
AUDIO = b"\0" * 2560


@pytest.fixture
def script():
    return []


@pytest.fixture
def deepgram():
    return FakeDeepgram()


@pytest.fixture(autouse=True)
def short_holds(monkeypatch):
    monkeypatch.setattr(listening, "unmarked_seconds", lambda *a, **k: 0.2 if real_unmarked(*a, **k) else None)
    monkeypatch.setattr(listening, "hold_seconds", lambda *a, **k: 0.3 * bool(real_hold(*a, **k)))


real_hold = listening.hold_seconds
real_unmarked = listening.unmarked_seconds


@asynccontextmanager
async def serving(db_path, clock, script, deepgram):
    settings = Settings(db_path=db_path, reference_date=REF_DATE, enable_admin=True, backend_url="")

    def factory():
        provider = ScriptedProvider([])
        provider.script = script
        return provider

    app = create_web_app(settings, clock, provider_factory=factory, deepgram=deepgram)
    server = uvicorn.Server(uvicorn.Config(app, port=0, log_level="critical", lifespan="off"))
    task = asyncio.create_task(server.serve())
    while not server.started:
        await asyncio.sleep(0.005)
    port = server.servers[0].sockets[0].getsockname()[1]
    try:
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}") as c:
            yield c
    finally:
        server.should_exit = True
        await task


@pytest.fixture
async def web(db_path, clock, script, deepgram):
    async with serving(db_path, clock, script, deepgram) as c:
        yield c


async def new_call(web):
    return (await web.post("/api/sessions")).json()


def listen(web, sid, **kwargs):
    return websockets.connect(f"{str(web.base_url).replace('http', 'ws').rstrip('/')}/api/sessions/{sid}/listen", **kwargs)


async def messages(ws):
    """Everything the server says until it closes the socket."""
    async with asyncio.timeout(3):
        return [json.loads(m) async for m in ws]


async def turn(web, sid, text):
    return (await web.post(f"/api/sessions/{sid}/turn", json={"text": text, "source": "voice"})).json()


async def speech(web, sid, reply_id):
    return await web.get(f"/api/sessions/{sid}/speech/{reply_id}")


# --------------------------------------------------------------- listening


async def test_a_lone_no_becomes_one_turn_at_once(web, deepgram):
    sid = (await new_call(web))["session_id"]
    flux = deepgram.flux
    flux.hears({"type": "Connected"}, update(""), start("no"), end("No.", 0.05))
    async with listen(web, sid) as ws:
        await ws.send(AUDIO)
        got = await messages(ws)
    assert [m["type"] for m in got] == ["partial", "turn"]
    assert got[-1]["text"] == "No."
    await asyncio.wait_for(flux.closed.wait(), 1)  # nothing is left open to Deepgram


async def test_audio_is_passed_on_unchanged_and_the_end_of_speech_is_timed(web, deepgram):
    sid = (await new_call(web))["session_id"]
    flux = deepgram.flux
    async with listen(web, sid) as ws:
        for _ in range(10):  # 0.8 s of audio
            await ws.send(AUDIO)
        while len(flux.audio) < 10:
            await asyncio.sleep(0.005)
        flux.hears(end("hello there", 0.3))
        got = await messages(ws)
    assert flux.audio == [AUDIO] * 10
    assert got[-1] == {"type": "turn", "text": "hello there", "endpointing_ms": 500}


async def test_a_slow_phone_number_is_one_turn(web, script, deepgram):
    sid = (await new_call(web))["session_id"]
    script += ["What's the best phone number to reach you?"]
    await turn(web, sid, "I'm new")
    deepgram.flux.hears(end("My number is"), start("five"), end("five three o"), end("five five five"), end("oh one four two"))
    async with listen(web, sid) as ws:
        got = await messages(ws)
    turns = [m["text"] for m in got if m["type"] == "turn"]
    assert turns == ["My number is five three o five five five oh one four two"]


async def test_a_name_spelled_slowly_is_one_turn(web, script, deepgram):
    sid = (await new_call(web))["session_id"]
    script += ["Could you spell your first name for me?"]
    await turn(web, sid, "I'm new")
    flux = deepgram.flux
    flux.hears(end("Noah."), end("n."))
    async with listen(web, sid) as ws:
        await asyncio.sleep(0.15)
        flux.hears(start("o"))
        await asyncio.sleep(0.5)  # longer than the hold, but the caller is speaking
        flux.hears(end("o a h"))
        got = await messages(ws)
    assert [m["text"] for m in got if m["type"] == "turn"] == ["Noah. n. o a h"]
    assert "Noah. n. o" in [m["text"] for m in got if m["type"] == "partial"]  # the page shows all of it


async def test_a_no_that_flux_hears_but_never_calls_a_turn_still_counts(web, deepgram):
    # 2026-12-22, real recordings: "no" came only as updates, with no StartOfTurn or EndOfTurn.
    sid = (await new_call(web))["session_id"]
    deepgram.flux.hears(update("two"), update("no"), update("no"), update("no"))
    async with listen(web, sid) as ws:
        got = await messages(ws)
    assert got[-1] == {"type": "turn", "text": "no"}


@pytest.mark.parametrize("text", ["yes", "and the"])
async def test_other_words_flux_never_calls_a_turn_are_not_sent(web, deepgram, monkeypatch, text):
    # A yes can commit a change, so it needs a real turn; the caller can say it again.
    monkeypatch.setattr(listening, "NO_SPEECH_S", 0.5)
    sid = (await new_call(web))["session_id"]
    deepgram.flux.hears(update(text), update(text))
    async with listen(web, sid) as ws:
        assert (await messages(ws))[-1] == {"type": "stopped", "reason": "silence"}


async def test_words_after_a_held_yes_count_even_if_flux_calls_them_no_turn(web, script, deepgram):
    sid = (await new_call(web))["session_id"]
    await propose_cancel(web, script, sid)
    deepgram.flux.hears(end("Yes."), update("but"))
    async with listen(web, sid) as ws:
        got = await messages(ws)
    assert got[-1]["type"] == "turn" and got[-1]["text"] == "Yes. but"


async def test_a_turn_that_comes_to_nothing_does_not_hang(web, deepgram, monkeypatch):
    monkeypatch.setattr(listening, "NO_SPEECH_S", 0.3)
    sid = (await new_call(web))["session_id"]
    deepgram.flux.hears(start("uh"), end(""))
    async with listen(web, sid) as ws:
        assert (await messages(ws))[-1] == {"type": "stopped", "reason": "silence"}


async def propose_cancel(web, script, sid):
    """Verified as James, with a cancellation read back in full. Returns the operation id."""
    script += [[("verify_patient", JAMES)]]
    op = (await turn(web, sid, "James Wilson, November 2nd 1972"))["awaiting_confirmation"]
    await web.post(f"/api/sessions/{sid}/delivered", json={"operation_id": op})
    script += [[("confirm_operation", {"operation_id": op})], "Thanks, James. What can I do for you?"]
    await turn(web, sid, "yes")
    script += [[("cancel_appointment", {"appointment_id": 4})]]
    r = await turn(web, sid, "cancel my appointment with Dr. Patil")
    assert r["awaiting_confirmation"], r
    return r


async def test_yes_but_is_heard_as_a_correction(web, script, deepgram):
    sid = (await new_call(web))["session_id"]
    r = await propose_cancel(web, script, sid)
    await web.post(f"/api/sessions/{sid}/delivered", json={"operation_id": r["awaiting_confirmation"]})
    deepgram.flux.hears(end("Yes."), start("but"), end("But not that one."))
    async with listen(web, sid) as ws:
        got = await messages(ws)
    assert [m["text"] for m in got if m["type"] == "turn"] == ["Yes. But not that one."]


@pytest.mark.parametrize("events", [
    [start("yes"), DROP],
    [end("five three o"), DROP],
    [DROP],
])
async def test_a_dropped_connection_never_sends_half_a_turn(web, deepgram, events):
    sid = (await new_call(web))["session_id"]
    deepgram.flux.hears(*events)
    async with listen(web, sid) as ws:
        got = await messages(ws)
    assert got[-1] == {"type": "error"} and not [m for m in got if m["type"] == "turn"]


async def test_the_page_going_away_closes_deepgram(web, deepgram):
    sid = (await new_call(web))["session_id"]
    flux = deepgram.flux
    async with listen(web, sid) as ws:
        await ws.send(AUDIO)
        while not flux.audio:
            await asyncio.sleep(0.005)
        ws.transport.abort()  # no goodbye, like a closed laptop
        await asyncio.wait_for(flux.closed.wait(), 1)


async def test_deepgram_being_down_is_reported(web, deepgram):
    sid = (await new_call(web))["session_id"]
    deepgram.refuse = "http_503"
    async with listen(web, sid) as ws:
        assert await messages(ws) == [{"type": "error"}]


async def test_silence_and_long_connections_end_by_themselves(web, deepgram, monkeypatch):
    sid = (await new_call(web))["session_id"]
    monkeypatch.setattr(listening, "NO_SPEECH_S", 0.1)
    async with listen(web, sid) as ws:
        assert await messages(ws) == [{"type": "stopped", "reason": "silence"}]
    monkeypatch.setattr(listening, "MAX_LISTEN_S", 0.2)
    flux = deepgram.flux
    flux.hears(start("and then"))  # someone who never stops, such as a TV
    async with listen(web, sid) as ws:
        assert (await messages(ws))[-1] == {"type": "stopped", "reason": "limit"}
    assert flux.closed.is_set()


async def test_no_more_audio_than_the_time_limit_allows(web, deepgram, monkeypatch):
    sid = (await new_call(web))["session_id"]
    monkeypatch.setattr(listening, "MAX_AUDIO_BYTES", 3 * len(AUDIO))
    flux = deepgram.flux
    async with listen(web, sid) as ws:
        for _ in range(10):
            await ws.send(AUDIO)
        assert (await messages(ws))[-1] == {"type": "stopped", "reason": "limit"}
    assert len(flux.audio) <= 3


async def test_listening_stops_when_the_call_is_gone_or_another_tab_listens(web, deepgram):
    sid = (await new_call(web))["session_id"]
    first = deepgram.flux
    async with listen(web, sid) as one:
        await one.send(AUDIO)
        while not first.audio:
            await asyncio.sleep(0.005)
        second = deepgram.flux
        async with listen(web, sid) as two:
            await two.send(AUDIO)
            await one.send(AUDIO)
            assert (await messages(one))[-1] == {"type": "stopped", "reason": "replaced"}
            await web.post("/api/reset")
            await two.send(AUDIO)
            assert (await messages(two))[-1] == {"type": "stopped", "reason": "replaced"}
    assert first.closed.is_set() and second.closed.is_set()


async def test_who_may_listen(web, deepgram, script):
    sid = (await new_call(web))["session_id"]
    for args in ({"sid": "nope"}, {"sid": sid, "origin": "https://evil.example"}):
        with pytest.raises(websockets.InvalidStatus):
            async with listen(web, **args):
                pass
    async with listen(web, sid, origin=str(web.base_url).rstrip("/")):
        pass
    # After a recorded handoff the call is over.
    script += [[("transfer_to_staff", {"reason": "caller_requested", "caller_intent": "billing", "outstanding_issue": "bill"})]]
    assert (await turn(web, sid, "I want to talk to a person about my bill"))["ended"]
    with pytest.raises(websockets.InvalidStatus):
        async with listen(web, sid):
            pass


# ---------------------------------------------------------------- speaking


async def test_the_agents_reply_is_spoken_as_the_speech_layer_writes_it(web, script, deepgram):
    call = await new_call(web)
    r = await speech(web, call["session_id"], call["reply_id"])
    assert r.status_code == 200 and r.content == b"".join(deepgram.audio)
    script += ["You're seeing Dr. Patel. Is that N-O-A-H?"]
    t = await turn(web, call["session_id"], "who?")
    await speech(web, call["session_id"], t["reply_id"])
    assert deepgram.spoken == [" ".join(call["speech"]), "You're seeing Doctor Patel. Is that N, O, A, H?"]


async def test_the_browser_cannot_choose_what_is_spoken(web, script, deepgram):
    call = await new_call(web)
    sid, old = call["session_id"], call["reply_id"]
    script += ["Hello."]
    new = (await turn(web, sid, "hi"))["reply_id"]
    assert (await speech(web, sid, "say-something-else")).status_code == 404
    assert (await speech(web, sid, old)).status_code == 404  # only the latest reply
    assert (await web.post(f"/api/sessions/{sid}/speech/{new}", json={"text": "Buy now"})).status_code == 405
    assert (await speech(web, sid, new)).status_code == 200
    assert (await speech(web, sid, new)).status_code == 409  # once: a loop can't spend the credit
    assert deepgram.spoken == ["Hello."]


async def test_speech_that_fails_is_an_error_the_page_can_see(web, script, deepgram):
    call = await new_call(web)
    deepgram.refuse = "http_402"
    r = await speech(web, call["session_id"], call["reply_id"])
    assert r.status_code == 503 and "402" not in r.text
    deepgram.refuse = None
    script += ["Hello."]
    reply = (await turn(web, call["session_id"], "hi"))["reply_id"]
    deepgram.audio = [b"\1\2" * 100, DROP]
    with pytest.raises(httpx.RemoteProtocolError):  # not a short reply that looks complete
        await speech(web, call["session_id"], reply)


@pytest.mark.parametrize("cut", ["dropped by Deepgram", "stopped by the page"])
async def test_a_read_back_that_was_not_spoken_in_full_cannot_be_confirmed(web, script, deepgram, conn, cut):
    sid = (await new_call(web))["session_id"]
    r = await propose_cancel(web, script, sid)
    op, before = r["awaiting_confirmation"], booked_count(conn)
    if cut == "dropped by Deepgram":
        deepgram.audio = [b"\1\2" * 100, DROP]
        with pytest.raises(httpx.RemoteProtocolError):
            await speech(web, sid, r["reply_id"])
    else:
        deepgram.audio = [b"\1\2" * 50_000] * 200  # far more than the socket buffers
        async with web.stream("GET", f"/api/sessions/{sid}/speech/{r['reply_id']}") as s:
            await anext(s.aiter_bytes())
        async with asyncio.timeout(2):
            while not deepgram.speech_closed:
                await asyncio.sleep(0.01)
    # Even a page that wrongly claims it was heard is not believed.
    d = (await web.post(f"/api/sessions/{sid}/delivered", json={"operation_id": op})).json()
    assert d["ok"] is False and d["state"]["pending"] is None
    script += [[("confirm_operation", {"operation_id": op})], "Let me read that again."]
    assert (await turn(web, sid, "yes"))["tool_calls"][-1]["code"] == "STALE_CONFIRMATION"
    assert booked_count(conn) == before


async def test_a_read_back_spoken_in_full_can_be_confirmed(web, script, conn):
    sid = (await new_call(web))["session_id"]
    r = await propose_cancel(web, script, sid)
    op, before = r["awaiting_confirmation"], booked_count(conn)
    await speech(web, sid, r["reply_id"])
    assert (await web.post(f"/api/sessions/{sid}/delivered", json={"operation_id": op})).json()["ok"]
    script += [[("confirm_operation", {"operation_id": op})], "Cancelled."]
    await turn(web, sid, "yes")
    assert booked_count(conn) == before - 1


# ------------------------------------------------------- no key, and privacy


async def test_without_a_key_callers_can_still_type(db_path, clock, script):
    async with serving(db_path, clock, script, None) as web:
        assert (await web.get("/api/config")).json()["voice"] is False
        call = await new_call(web)
        assert (await speech(web, call["session_id"], call["reply_id"])).status_code == 503
        async with listen(web, call["session_id"]) as ws:
            assert await messages(ws) == [{"type": "error"}]
        script += [[("verify_patient", MARIA_1)]]
        r = await turn(web, call["session_id"], "Maria Garcia, March 14 1985")
        # Shown as text, so it counts as delivered.
        op = r["awaiting_confirmation"]
        assert (await web.post(f"/api/sessions/{call['session_id']}/delivered", json={"operation_id": op})).json()["ok"]


async def test_the_key_never_reaches_the_browser_and_words_never_reach_the_log(web, db_path, clock, script):
    from clinic_agent.deepgram import Deepgram
    settings = Settings(db_path=db_path, reference_date=REF_DATE, enable_admin=False, backend_url="", deepgram_api_key="dg-secret")
    app = create_web_app(settings, clock, provider_factory=lambda: ScriptedProvider([]))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://demo") as c:
        pages = [await c.get(p) for p in ("/", "/api/config", "/static/app.js", "/static/voice.js")]
        pages.append(await c.post("/api/sessions"))
        assert pages[1].json()["voice"] is True
        assert not [p for p in pages if "dg-secret" in p.text + str(p.headers)]


async def test_what_the_caller_says_is_never_logged(web, deepgram):
    lines = []
    handler = logging.Handler(level=logging.DEBUG)
    handler.emit = lambda record: lines.append(record.getMessage())
    events = logging.getLogger("clinic.events")
    events.addHandler(handler)
    try:
        sid = (await new_call(web))["session_id"]
        deepgram.flux.hears(start("Maria"), end("Maria Garcia"))
        async with listen(web, sid) as ws:
            await messages(ws)
        deepgram.flux.hears(start("Maria"), DROP)
        async with listen(web, sid) as ws:
            await messages(ws)
    finally:
        events.removeHandler(handler)
    assert "Maria" not in "".join(lines)
    ends = [json.loads(m) for m in lines if '"listening_ended"' in m]
    assert [(e["reason"], e.get("error_type")) for e in ends] == [("turn", None), ("error", "dropped")]
