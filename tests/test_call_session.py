"""One call, driven directly: no HTTP routes, no browser, no sockets.

Every transport uses CallSession, so the safety rules are checked here once for
all of them. How the web server passes requests on is tested in test_web.py,
test_voice_web.py and test_public.py.
"""

import asyncio
import time

import httpx
import pytest

from clinic_agent import pricing
from clinic_agent.backend.api import create_app
from clinic_agent.backend.db import connect
from clinic_agent.backend.seed import reset_database
from clinic_agent import call_session
from clinic_agent.call_session import SPOKEN_LIMIT, CallRefused, CallSession
from clinic_agent.config import Settings
from clinic_agent.tools.client import ClinicClient
from clinic_agent.web import listening, visitors
from clinic_agent.web.budget import MAX_OUTPUT_USD, DailyBudget
from clinic_agent.web.listening import LineClosed

from .conftest import MARIA_1, REF_DATE, booked_count
from .fake_deepgram import DROP, FakeDeepgram, end, start
from .test_public import COST, Live

pytestmark = pytest.mark.anyio
AUDIO = b"\0" * 32_000  # one second
EMERGENCY = "I'm having chest pain right now."


@pytest.fixture
def script():
    return []


@pytest.fixture
def deepgram():
    return FakeDeepgram()


@pytest.fixture
def budget(tmp_path, clock):
    return DailyBudget(tmp_path / "spend.db", 2.0, clock)


@pytest.fixture
def new_call(app, faq, clock, script, deepgram):
    def build(backend=app, **options):
        provider = Live([])
        provider.script = script
        client = ClinicClient(httpx.AsyncClient(transport=httpx.ASGITransport(app=backend), base_url="http://clinic.local"))
        return CallSession(provider, client, faq, clock, **{"deepgram": deepgram, "budget": None, **options})

    return build


class Line:
    """A caller on some transport that isn't a browser."""

    def __init__(self, *audio):
        self.audio: asyncio.Queue = asyncio.Queue()
        self.sent: list[dict] = []
        self.gone = False
        for chunk in audio:
            self.audio.put_nowait(chunk)

    async def receive(self):
        return await self.audio.get()

    async def send(self, message):
        if self.gone:
            raise LineClosed
        self.sent.append(message)


async def hear(call, line):
    async with asyncio.timeout(3):
        return await call.listen(line, call.claim_listening())


async def play(call, reply):
    return b"".join([chunk async for chunk in await call.speak(reply.id)])


async def propose_cancel(call, script):
    """Verified as Maria, with a cancellation proposed but not yet heard. Returns the operation id and its reply."""
    script += [[("verify_patient", MARIA_1)]]
    result, _ = await call.say("Maria Garcia, March 14 1985", "voice")
    assert call.delivered(result.awaiting_confirmation)
    script += [[("confirm_operation", {"operation_id": result.awaiting_confirmation})], "Thanks."]
    await call.say("yes", "voice")
    script += [[("cancel_appointment", {"appointment_id": 1})]]
    result, reply = await call.say("cancel my appointment", "voice")
    assert result.awaiting_confirmation
    return result.awaiting_confirmation, reply


async def try_to_confirm(call, script, op, text="yes"):
    """The model asks for the change whatever the caller said. Returns the code of the refusal, or None."""
    script += [[("confirm_operation", {"operation_id": op})], "Done."]
    result, _ = await call.say(text, "voice")
    return result.tool_calls[-1]["code"]


async def refused(awaitable):
    with pytest.raises(CallRefused) as caught:
        await awaitable
    return caught.value


# ------------------------------- a change needs a read-back heard in full, then a yes


async def test_a_read_back_played_in_full_and_a_yes_make_the_change(new_call, script, conn):
    call, before = new_call(), booked_count(conn)
    op, reply = await propose_cancel(call, script)
    await play(call, reply)
    assert call.delivered(op)
    assert await try_to_confirm(call, script, op) is None
    assert booked_count(conn) == before - 1


async def test_a_read_back_nobody_reported_as_heard_cannot_be_confirmed(new_call, script, conn):
    call, before = new_call(), booked_count(conn)
    op, reply = await propose_cancel(call, script)
    await play(call, reply)  # sent, but the transport never said it had been played
    assert await try_to_confirm(call, script, op) == "STALE_CONFIRMATION"
    assert booked_count(conn) == before


@pytest.mark.parametrize("answer", ["yes, but not that one", "maybe", ""])
async def test_only_a_clear_yes_counts(new_call, script, conn, answer):
    call, before = new_call(), booked_count(conn)
    op, _ = await propose_cancel(call, script)
    call.delivered(op)
    if answer:
        assert await try_to_confirm(call, script, op, answer) == "STALE_CONFIRMATION"
    else:
        await call.say(answer, "voice")
        assert call.engine.state.pending is None
    assert booked_count(conn) == before


async def test_a_yes_counts_only_in_the_next_turn(new_call, script, conn):
    call, before = new_call(), booked_count(conn)
    op, _ = await propose_cancel(call, script)
    call.delivered(op)
    script += ["We open at 8."]
    await call.say("when do you open?", "voice")
    assert await try_to_confirm(call, script, op) == "STALE_CONFIRMATION"
    assert booked_count(conn) == before


async def test_an_interrupted_read_back_cannot_be_confirmed_even_if_reported_as_heard_later(new_call, script, conn):
    call, before = new_call(), booked_count(conn)
    op, _ = await propose_cancel(call, script)
    call.interrupted(op)
    assert not call.delivered(op)
    assert await try_to_confirm(call, script, op) == "STALE_CONFIRMATION"
    assert booked_count(conn) == before


@pytest.mark.parametrize("cut", ["by Deepgram", "by the transport"])
async def test_a_read_back_not_sent_in_full_cannot_be_confirmed(new_call, script, deepgram, conn, cut):
    call, before = new_call(), booked_count(conn)
    op, reply = await propose_cancel(call, script)
    if cut == "by Deepgram":
        deepgram.audio = [b"\1\2", DROP]
        with pytest.raises(Exception, match="dropped"):
            await play(call, reply)
    else:
        audio = await call.speak(reply.id)
        await anext(audio)
        await audio.aclose()
    assert not call.delivered(op)  # the transport claims it was heard
    assert await try_to_confirm(call, script, op) == "STALE_CONFIRMATION"
    assert booked_count(conn) == before


# --------------------------------------------------------- limits and emergencies


@pytest.mark.parametrize(("limit", "why"), [
    ("cap", visitors.CAP_REACHED), ("time", visitors.CALL_TOO_LONG), ("turns", visitors.CALL_TOO_LONG),
])
async def test_every_limit_stops_a_call_but_not_an_emergency(new_call, script, budget, monkeypatch, limit, why):
    call = new_call(budget=budget)
    script += ["never said"]
    if limit == "cap":
        budget.hold(1.9).settle(1.9)
    elif limit == "time":
        call.started = time.monotonic() - visitors.MAX_CALL_S - 1
    else:
        monkeypatch.setattr(visitors, "MAX_CALL_TURNS", 0)
    no = await refused(call.say("What are your hours?", "voice"))
    assert (no.reason, str(no)) == ("limit", why)
    result, reply = await call.say(EMERGENCY, "voice")
    assert result.emergency and "911" in reply.text
    line = Line()
    await hear(call, line)
    assert line.sent == [{"type": "ended", "text": why}]
    assert script == ["never said"]


async def test_without_a_budget_there_are_no_limits(new_call, script, monkeypatch):
    monkeypatch.setattr(visitors, "MAX_CALL_TURNS", 0)
    script += ["Hello."]
    assert (await new_call().say("hi", "text"))[1].text == "Hello."


# ---------------------------------------------- money is set aside before it is spent


def set_aside(budget):
    return sum(budget._held.values())


async def test_a_model_call_is_paid_for_in_advance(new_call, script, budget, monkeypatch):
    held, complete = [], Live.complete

    async def watched(self, *args):
        held.append(set_aside(budget))
        return await complete(self, *args)

    monkeypatch.setattr(Live, "complete", watched)
    script += ["Hello."]
    await new_call(budget=budget).say("hi", "voice")
    assert len(held) == 1 and held[0] >= MAX_OUTPUT_USD
    assert set_aside(budget) == pytest.approx(0) and budget.spent() == pytest.approx(COST)


async def test_speech_is_paid_for_in_advance(new_call, deepgram, budget, monkeypatch):
    call, held, speak = new_call(budget=budget), [], deepgram.speak

    def watched(words):
        held.append(set_aside(budget))
        return speak(words)

    monkeypatch.setattr(deepgram, "speak", watched)
    await play(call, call.reply)
    price = pricing.speech_usd(len(deepgram.spoken[0]))
    assert held == [pytest.approx(price)] and budget.spent() == pytest.approx(price)


async def test_speech_that_never_started_costs_nothing(new_call, deepgram, budget):
    call = new_call(budget=budget)
    deepgram.refuse = "http_503"
    assert (await refused(call.speak(call.reply.id))).reason == "no_voice"
    assert budget.spent() == 0 == set_aside(budget)


async def test_listening_is_paid_for_in_advance_and_settled_by_the_second(new_call, deepgram, budget, monkeypatch):
    call, held, listen = new_call(budget=budget), [], deepgram.listen
    flux = deepgram.flux

    def watched():
        held.append(set_aside(budget))
        return listen()

    monkeypatch.setattr(deepgram, "listen", watched)
    line = Line(AUDIO)
    task = asyncio.create_task(hear(call, line))
    while not flux.audio:
        await asyncio.sleep(0)
    flux.hears(end("no"))
    assert await task == "turn"
    assert held == [pytest.approx(pricing.listening_usd(listening.MAX_LISTEN_S))]
    assert budget.spent() == pytest.approx(pricing.listening_usd(1))


async def test_nothing_is_sent_without_room_for_it(new_call, deepgram, budget):
    call = new_call(budget=budget)
    budget.hold(2.0).settle(2.0)
    assert (await refused(call.speak(call.reply.id))).reason == "no_voice"
    line = Line(AUDIO)
    await hear(call, line)
    assert line.sent == [{"type": "ended", "text": visitors.CAP_REACHED}]
    assert deepgram.spoken == [] == deepgram.connections


# ------------------------------------------------------------------------- speech


async def test_only_the_latest_reply_is_spoken_and_only_once(new_call, script, deepgram):
    call = new_call()
    greeting = call.reply
    script += ["You're seeing Dr. Patel."]
    _, reply = await call.say("who?", "voice")
    assert (await refused(call.speak(greeting.id))).reason == "old_reply"
    await play(call, reply)
    assert (await refused(call.speak(reply.id))).reason == "already_spoken"
    assert deepgram.spoken == ["You're seeing Doctor Patel."]


async def test_a_call_the_agent_ended_answers_in_text_only(new_call, script, deepgram):
    call = new_call()
    script += [[("transfer_to_staff", {"reason": "caller_requested", "caller_intent": "billing", "outstanding_issue": "bill"})]]
    result, goodbye = await call.say("I want to talk to a person about my bill", "voice")
    assert result.ended
    await play(call, goodbye)
    _, more = await call.say("hello?", "voice")
    assert more.text and (await refused(call.speak(more.id))).reason == "already_spoken"
    assert len(deepgram.spoken) == 1


# ---------------------------------------------------------------------- listening


async def test_audio_from_any_source_becomes_a_turn(new_call, deepgram):
    flux, line = deepgram.flux, Line(AUDIO, b"", AUDIO)
    task = asyncio.create_task(hear(new_call(), line))
    while len(flux.audio) < 2:
        await asyncio.sleep(0)
    flux.hears(start("no"), end("No.", 1.5))
    assert await task == "turn"
    assert flux.audio == [AUDIO, AUDIO]  # the empty piece was not passed on
    assert line.sent == [{"type": "partial", "text": "no"}, {"type": "turn", "text": "No.", "endpointing_ms": 500}]


async def test_half_a_turn_is_never_sent(new_call, deepgram):
    line = Line()
    deepgram.flux.hears(start("yes"), DROP)
    assert await hear(new_call(), line) == "error"
    assert [m["type"] for m in line.sent] == ["partial", "error"]


@pytest.mark.parametrize("noticed", ["receiving", "sending"])
async def test_a_caller_who_is_gone_ends_the_listening(new_call, deepgram, budget, noticed):
    line, flux = Line(), deepgram.flux
    if noticed == "receiving":
        line.audio.put_nowait(None)
    else:
        line.gone = True
        flux.hears(start("hello"))
    assert await hear(new_call(budget=budget), line) == "closed"
    assert flux.closed.is_set() and line.sent == [] and budget.spent() == 0 == set_aside(budget)


async def test_a_new_listener_replaces_the_one_before(new_call, deepgram):
    call, line = new_call(), Line()
    first = asyncio.create_task(hear(call, line))
    while not deepgram.connections:
        await asyncio.sleep(0)
    call.claim_listening()
    line.audio.put_nowait(AUDIO)
    assert await first == "replaced"
    assert deepgram.connections[0].audio == []


# ------------------------------------------------------------------------ hang-up


async def test_nothing_is_paid_for_after_the_caller_hangs_up(new_call, script, deepgram):
    call, line = new_call(), Line()
    script += ["never said"]
    task = asyncio.create_task(hear(call, line))
    while not deepgram.connections:
        await asyncio.sleep(0)
    call.hang_up()
    line.audio.put_nowait(AUDIO)
    assert await task == "replaced" and deepgram.connections[0].audio == []
    assert (await refused(call.say("hello?", "voice"))).reason == "ended"
    assert (await refused(call.speak(call.reply.id))).reason == "ended"
    assert call.claim_listening() is None
    assert call.summary()["ended_by"] == "caller" and script == ["never said"] and deepgram.spoken == []


async def test_hanging_up_between_connecting_and_listening_stops_the_audio(new_call, deepgram):
    call = new_call()
    claim = call.claim_listening()
    call.hang_up()
    line = Line(AUDIO)
    async with asyncio.timeout(3):
        assert await call.listen(line, claim) == "replaced"
    assert deepgram.connections[0].audio == []


@pytest.mark.parametrize(("finish", "reason"), [("hang_up", "ended"), ("drop", "gone")])
async def test_a_turn_that_waited_is_refused_once_the_call_is_over(new_call, script, finish, reason):
    call = new_call()
    script += ["never said"]
    await call.lock.acquire()  # as if another turn were running
    waiting = asyncio.create_task(refused(call.say("hello?", "voice")))
    await asyncio.sleep(0)
    getattr(call, finish)()
    call.lock.release()
    assert (await waiting).reason == reason and script == ["never said"]


# ---------------------------------------------------------- calls are kept apart


async def test_calls_share_nothing(new_call, script, tmp_path, clock):
    backend = create_app(Settings(db_path=tmp_path / "unused.db", reference_date=REF_DATE, enable_admin=False, backend_url=""), clock)
    paths = [tmp_path / "one.db", tmp_path / "two.db"]
    for path in paths:
        conn = connect(path)
        reset_database(conn, REF_DATE)
        conn.close()
    one, two = (new_call(visitors.with_database(backend, path)) for path in paths)
    op, reply = await propose_cancel(one, script)
    assert not two.delivered(op)
    two.interrupted(op)
    assert (await refused(two.speak(reply.id))).reason == "old_reply"
    assert one.delivered(op) and await try_to_confirm(one, script, op) is None

    def booked(path):
        conn = connect(path)
        try:
            return booked_count(conn)
        finally:
            conn.close()

    assert booked(paths[0]) == booked(paths[1]) - 1
    assert one.summary()["verified_as"] == "Maria" and two.summary()["verified_as"] is None
    assert one.trace.turn == 4 and two.trace.turn == 0


# ------------------------------------------- found in the review of PR #9


async def ticks(until):
    async with asyncio.timeout(3):
        while not until():
            await asyncio.sleep(0)


async def test_a_yes_spoken_over_the_read_back_confirms_nothing(new_call, script, deepgram, conn):
    call, before, flux, line = new_call(), booked_count(conn), deepgram.flux, Line(AUDIO)
    op, reply = await propose_cancel(call, script)
    audio = await call.speak(reply.id)
    listening_ = asyncio.create_task(hear(call, line))
    await ticks(lambda: flux.audio)
    flux.hears(end("yes"))
    assert await listening_ == "turn"
    async for _ in audio:
        pass
    assert not call.delivered(op)  # it did play to the end, but the caller had already answered
    assert await try_to_confirm(call, script, op) == "STALE_CONFIRMATION"
    assert booked_count(conn) == before


async def test_a_delivery_reported_just_before_the_early_yes_arrives_does_not_save_it(new_call, script, deepgram, conn):
    call, before, flux, line = new_call(), booked_count(conn), deepgram.flux, Line(AUDIO)
    op, reply = await propose_cancel(call, script)
    listening_ = asyncio.create_task(hear(call, line))
    await ticks(lambda: flux.audio)
    await play(call, reply)
    assert call.delivered(op)
    flux.hears(end("yes"))
    await listening_
    assert await try_to_confirm(call, script, op) == "STALE_CONFIRMATION"
    assert booked_count(conn) == before


async def test_a_yes_heard_after_the_read_back_counts(new_call, script, deepgram, conn):
    call, before, flux, line = new_call(), booked_count(conn), deepgram.flux, Line(AUDIO)
    op, reply = await propose_cancel(call, script)
    await play(call, reply)
    assert call.delivered(op)
    flux.hears(end("yes"))
    assert await hear(call, line) == "turn"
    assert await try_to_confirm(call, script, op, line.sent[-1]["text"]) is None
    assert booked_count(conn) == before - 1


@pytest.mark.parametrize("said", [None, "op_unknown"])
async def test_an_interruption_without_the_right_id_still_cancels_the_read_back(new_call, script, conn, said):
    call, before = new_call(), booked_count(conn)
    op, reply = await propose_cancel(call, script)
    await play(call, reply)
    call.interrupted(said)
    assert not call.delivered(op)
    assert await try_to_confirm(call, script, op) == "STALE_CONFIRMATION"
    assert booked_count(conn) == before


async def test_a_late_interruption_report_leaves_the_next_read_back_alone(new_call, script):
    call = new_call()
    old, _ = await propose_cancel(call, script)
    script += [[("cancel_appointment", {"appointment_id": 1})]]
    result, _ = await call.say("wait, which one? cancel it", "voice")
    call.interrupted(old)
    async with call.lock:  # a turn is running: this is about the reply before it
        call.interrupted(None)
    assert call.delivered(result.awaiting_confirmation)


async def test_an_interruption_also_drops_a_spelling_question(new_call):
    call = new_call()
    call.engine._offered_spelling = ["noah"]
    call.interrupted(None)
    assert call.engine._offered_spelling == []


async def test_a_delivery_report_must_name_its_read_back(new_call, script):
    call = new_call()
    await propose_cancel(call, script)
    assert not call.delivered(None) and not call.engine.state.pending.presented


async def test_a_delivery_reported_before_the_speech_does_not_count(new_call, script, conn):
    call, before = new_call(), booked_count(conn)
    op, reply = await propose_cancel(call, script)
    assert call.delivered(op)  # shown on the page
    audio = await call.speak(reply.id)  # then spoken, and cut off
    await anext(audio)
    await audio.aclose()
    assert await try_to_confirm(call, script, op) == "STALE_CONFIRMATION"
    assert booked_count(conn) == before


async def test_without_a_screen_a_read_back_must_be_spoken(new_call, script):
    call = new_call(screen=False)
    script += [[("verify_patient", MARIA_1)]]
    result, reply = await call.say("Maria Garcia, March 14 1985", "voice")
    assert not call.delivered(result.awaiting_confirmation)
    await play(call, reply)
    assert call.delivered(result.awaiting_confirmation)


async def test_at_the_cap_an_emergency_is_spoken_once(new_call, deepgram, budget):
    call = new_call(budget=budget)
    budget.hold(2.0).settle(2.0)
    _, reply = await call.say(EMERGENCY, "voice")
    assert await play(call, reply) and "911" in deepgram.spoken[0]
    assert budget.spent() > 2.0 and set_aside(budget) == pytest.approx(0)
    _, again = await call.say(EMERGENCY, "voice")
    assert (await refused(call.speak(again.id))).reason == "no_voice"  # or it could be used to keep spending


@pytest.mark.parametrize("found_by", ["listen", "say"])
async def test_without_a_screen_a_limit_is_announced_with_what_to_do_in_an_emergency(new_call, deepgram, budget, found_by):
    call = new_call(budget=budget, screen=False)
    budget.hold(2.0).settle(2.0)
    if found_by == "listen":
        await hear(call, Line())
    else:
        await refused(call.say("What are your hours?", "voice"))
    assert call.reply.text == SPOKEN_LIMIT and "911" in SPOKEN_LIMIT
    assert await play(call, call.reply)


async def test_an_emergency_after_a_handoff_is_answered_and_spoken(new_call, script, deepgram):
    call = new_call()
    script += [[("transfer_to_staff", {"reason": "caller_requested", "caller_intent": "billing", "outstanding_issue": "bill"})]]
    await call.say("I want to talk to a person about my bill", "voice")
    result, reply = await call.say(EMERGENCY, "voice")
    assert result.emergency and result.ended and "911" in reply.text
    assert await play(call, reply)


@pytest.mark.parametrize("finish", ["hang_up", "drop"])
async def test_a_call_that_is_over_cannot_be_listened_to(new_call, deepgram, budget, finish):
    call, line = new_call(budget=budget), Line(AUDIO)
    getattr(call, finish)()
    assert call.claim_listening() is None
    assert await call.listen(line, None) == "refused"
    assert deepgram.connections == [] and budget.spent() == 0


async def test_cancelling_speech_before_its_first_sound_settles_the_hold(new_call, deepgram, budget, monkeypatch):
    call, asked = new_call(budget=budget), asyncio.Event()

    async def silent(words):
        asked.set()
        await asyncio.Event().wait()
        yield b""

    monkeypatch.setattr(deepgram, "speak", silent)
    task = asyncio.create_task(call.speak(call.reply.id))
    await asked.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert set_aside(budget) == pytest.approx(0) and budget.spent() > 0  # it may be billed


def listening_events(call):
    return [e for e in call.trace.timeline()["events"] if e["event"] == "listening_ended"]


async def test_cancelling_listening_settles_and_records_it(new_call, deepgram, budget):
    call, flux = new_call(budget=budget), deepgram.flux
    task = asyncio.create_task(hear(call, Line(AUDIO)))
    await ticks(lambda: flux.audio)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert set_aside(budget) == pytest.approx(0) and budget.spent() == pytest.approx(pricing.listening_usd(1))
    assert call._hearing == set() and [e["reason"] for e in listening_events(call)] == ["closed"]


async def test_a_bug_in_a_transport_is_not_taken_for_a_hang_up(new_call, budget):
    call, line = new_call(budget=budget), Line()

    async def broken():
        raise RuntimeError("a bug")

    line.receive = broken
    with pytest.raises(ExceptionGroup):
        await hear(call, line)
    assert set_aside(budget) == pytest.approx(0)
    assert [(e["reason"], e["error_type"]) for e in listening_events(call)] == [("error", "unexpected")]


async def test_a_cancelled_turn_still_finishes_and_tells_the_truth(new_call, script, conn, monkeypatch):
    call, before = new_call(), booked_count(conn)
    op, reply = await propose_cancel(call, script)
    await play(call, reply)
    call.delivered(op)
    client = call.engine.executor.client
    cancel, saved, answer = client.cancel, asyncio.Event(), asyncio.Event()

    async def slow(**details):
        done = await cancel(**details)
        saved.set()
        await answer.wait()
        return done

    monkeypatch.setattr(client, "cancel", slow)
    script += [[("confirm_operation", {"operation_id": op})], "That's cancelled.", "Yes, it's cancelled."]
    task = asyncio.create_task(call.say("yes", "voice"))
    await saved.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert call.summary()["turn_in_progress"]
    waiting = asyncio.create_task(call.say("did that go through?", "voice"))  # waits for the turn that is running
    answer.set()
    await waiting
    assert booked_count(conn) == before - 1 and op in call.engine.state.completed
    assert "nothing was changed" not in str(call.engine.history[-2:])


async def test_a_turn_cancelled_while_it_waits_is_not_taken(new_call, script):
    call = new_call()
    script += ["never said"]
    async with call.lock:
        task = asyncio.create_task(call.say("hello", "voice"))
        await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert script == ["never said"] and not call.lock.locked()


async def test_two_requests_for_the_same_speech_pay_once(new_call, deepgram, budget):
    call = new_call(budget=budget)
    got = await asyncio.gather(call.speak(call.reply.id), call.speak(call.reply.id), return_exceptions=True)
    assert [type(g) for g in got].count(CallRefused) == 1 and len(deepgram.spoken) == 1


async def test_speech_cut_off_closes_the_request_to_deepgram(new_call, deepgram, monkeypatch):
    call, kept, speak = new_call(), [], deepgram.speak
    monkeypatch.setattr(deepgram, "speak", lambda words: kept.append(speak(words)) or kept[0])  # not left to the garbage collector
    audio = await call.speak(call.reply.id)
    await anext(audio)
    await audio.aclose()
    assert deepgram.speech_closed == 1


async def test_listening_refused_at_a_limit_gives_the_money_back(new_call, budget):
    call = new_call(budget=budget)
    call.started = time.monotonic() - visitors.MAX_CALL_S - 1
    await hear(call, Line())
    assert budget.spent() == 0 == set_aside(budget)


async def test_the_listener_knows_when_a_yes_or_no_is_expected(new_call, script, deepgram, monkeypatch):
    seen = []

    class Watched(listening.Listener):
        def __init__(self, *args, **options):
            seen.append(options["confirming"])
            super().__init__(*args, **options)

    monkeypatch.setattr(call_session, "Listener", Watched)
    call = new_call()
    deepgram.flux.hears(end("no"))
    await hear(call, Line())
    op, _ = await propose_cancel(call, script)
    call.delivered(op)
    deepgram.flux.hears(end("no"))
    await hear(call, Line())
    assert seen == [False, True]


async def test_listening_keeps_the_call_in_use(new_call):
    call = new_call()
    call.last_used = 0.0
    call.claim_listening()
    assert call.last_used > 0


async def test_leaving_out_the_budget_is_an_error(faq, clock):
    with pytest.raises(TypeError, match="budget"):
        CallSession(Live([]), None, faq, clock)
