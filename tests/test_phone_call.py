"""One phone call with stand-ins for Twilio, Deepgram and Claude: no network, nothing paid.

The rules themselves are tested in test_call_session.py. Here: whether the phone
keeps them, above all around the end of a read-back, where timing decides.
"""

import asyncio
import contextlib
import logging
import math
import struct
import time

import httpx
import pytest

from clinic_agent import call_session, turns
from clinic_agent.agent.guardrails import CRISIS_REPLY, MEDICAL_REPLY, is_affirmation, is_farewell, is_goodbye
from clinic_agent.agent.llm import LLMUnavailable
from clinic_agent.call_session import (
    EMERGENCY_GOODBYE, HEAR_AGAIN, NO_ANSWER, NOT_DONE, OUTCOME_UNKNOWN, READ_AGAIN, SILENT_GOODBYE, SPOKEN_LIMIT,
    SPOKEN_LIMIT_CRISIS, SPOKEN_QUESTIONS, STILL_THERE, CallSession, without_a_yes,
)
from clinic_agent.phone import audio, call as phone_call
from clinic_agent.phone.call import TROUBLE, PhoneCall
from clinic_agent.phone.echo import came_back, whose
from clinic_agent.tools.client import ClinicClient
from clinic_agent.web import listening, visitors
from clinic_agent.web.budget import DailyBudget

from .conftest import MARIA_1, FaultyTransport, booked_count, free_slot_ids
from .fake_deepgram import DROP, FakeDeepgram, end, start, update
from .fake_twilio import VOICE, FakeTwilio
from .test_public import Live

pytestmark = pytest.mark.anyio
EMERGENCY = "I'm having chest pain right now."
REAL = {name: getattr(phone_call, name) for name in (
    "SILENCE_S", "GOODBYE_S", "BYE_S", "MARK_S", "GUARD_S", "BEFORE_S", "RECOGNIZED_S", "SETTLE_S", "SPEECH_CHARS_PER_S")}


@pytest.fixture
def real_time(monkeypatch):
    """Call it to go on with the waits of a real call."""
    def switch():
        for name, value in REAL.items():
            monkeypatch.setattr(phone_call, name, value)
        monkeypatch.setattr(listening, "hold_seconds", turns.hold_seconds)
    return switch


def tone(level):
    """20 ms of mu-law at about this loudness."""
    return bytes([min(range(128, 256), key=lambda b: abs(audio._decode(b) - level))]) * 160


@pytest.fixture(autouse=True)
def quick(monkeypatch):
    """The same steps as in a real call, with shorter waits."""
    for name, seconds in {"SILENCE_S": 0.5, "GOODBYE_S": 0.3, "BYE_S": 0.1, "MARK_S": 0.3, "GUARD_S": 0.05, "BEFORE_S": 0.15,
                          "RECOGNIZED_S": 0.2, "SETTLE_S": 0.6}.items():
        monkeypatch.setattr(phone_call, name, seconds)
    monkeypatch.setattr(phone_call, "SPEECH_CHARS_PER_S", 10_000)
    monkeypatch.setattr(listening, "hold_seconds", lambda *_, **__: 0)


@contextlib.contextmanager
def patient():
    """The real wait for silence while a test sets up its call: on a slow machine, the steps can outlast the short one."""
    short, phone_call.SILENCE_S = phone_call.SILENCE_S, REAL["SILENCE_S"]
    try:
        yield
    finally:
        phone_call.SILENCE_S = short


class Phone:
    """A caller, with everything they are connected to."""

    def __init__(self, session, deepgram, script):
        self.session, self.deepgram, self.script = session, deepgram, script
        self.twilio = FakeTwilio()
        self.call = PhoneCall(session, self.twilio.events(), self.twilio.send, "MZ1")
        self.taken_as_heard: list[str] = []  # read-backs whose delivery was accepted, even for a moment
        mark_delivered = session.engine.mark_delivered

        def recorded(operation):
            if ok := mark_delivered(operation):
                self.taken_as_heard.append(operation)
            return ok

        session.engine.mark_delivered = recorded
        self.opened, open_ear = 0, self.call._open_ear

        def counted(*args):
            self.opened += 1
            return open_ear(*args)

        self.call._open_ear = counted
        self.task = asyncio.create_task(self.call.run())

    async def until(self, ready, what="that"):
        try:
            async with asyncio.timeout(3):
                while not ready():
                    assert not self.task.done() or ready(), f"the call ended before {what}"
                    await asyncio.sleep(0.002)
        except TimeoutError:
            raise AssertionError(f"never happened: {what}; spoken: {self.deepgram.spoken}") from None

    @property
    def replies(self):
        return len(self.deepgram.spoken)

    async def spoken(self, count):
        await self.until(lambda: self.replies >= count, f"reply {count}")

    async def played(self, count):
        """Reply number `count` is over and a listener that opened afterwards is waiting."""
        await self.spoken(count)
        await self.until(lambda: self.twilio.count("mark") >= count and self.call._playing is None and self.ear(), f"end of reply {count}")

    def ear(self):
        """The connection that hears the caller now. None while one is being replaced."""
        connections = self.deepgram.connections
        ready = self.call._ear and self.opened == len(connections) and connections and not connections[-1].closed.is_set()
        return connections[-1] if ready else None

    async def says(self, words, *model):
        """Waits for the agent to finish, speaks, and waits for the next reply. `model` is what the model does."""
        self.script.extend(model)
        await self.until(lambda: self.call._playing is None and self.ear(), f"a chance to say {words!r}")
        count = self.replies
        self.ear().hears(start(words), end(words))
        await self.spoken(count + 1)
        return self.deepgram.spoken[-1]

    async def over(self):
        async with asyncio.timeout(4):
            await self.task

    async def propose_cancel(self):
        """Up to the moment the cancellation's read-back starts to play."""
        with patient():
            await self.played(1)
            await self.says("Maria Garcia, March 14 1985", [("verify_patient", MARIA_1)])
            await self.says("yes", self.confirm, "Thanks.")
            await self.played(3)
            self.twilio.holding = True
            said = await self.says("cancel my appointment", [("cancel_appointment", {"appointment_id": 1})])
            assert said.startswith("To confirm")
            await self.until(lambda: self.twilio.sent[-1]["event"] == "mark" and self.ear(), "the read-back on its way")
        self.read_back = self.op

    @property
    def op(self):
        return self.session.engine.state.pending

    @property
    def confirm(self):
        """The model asks for the change, whatever was heard."""
        return Confirm(self.session)


class Confirm(list):
    """confirm_operation for whatever is, or was last, pending when the model is asked."""

    def __init__(self, session):
        super().__init__()
        self.session = session

    def __iter__(self):
        state = self.session.engine.state
        op = state.pending.id if state.pending else next(reversed(state.invalidated), "op_none")
        return iter([("confirm_operation", {"operation_id": op})])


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
async def dial(app, faq, clock, script, deepgram, budget):
    calls = []

    def start_call(transport=None, voice=deepgram, lines=script):
        provider = Live([])
        provider.script = lines
        transport = transport or httpx.ASGITransport(app=app)
        client = ClinicClient(httpx.AsyncClient(transport=transport, base_url="http://clinic.local"))
        session = CallSession(provider, client, faq, clock, deepgram=voice, budget=budget, screen=False)
        calls.append(Phone(session, voice, lines))
        return calls[-1]

    yield start_call
    for phone in calls:
        phone.task.cancel()
        await asyncio.gather(phone.task, return_exceptions=True)
        # Nothing of a call is left running, however it ended.
        assert not phone.call._ears and all(f.closed.is_set() for f in phone.deepgram.connections)
        assert phone.deepgram.speech_closed == len(phone.deepgram.spoken)
        assert phone.session.hung_up and budget._held.get(budget.today(), 0) == pytest.approx(0)


# ------------------------------------------------------------------- whole calls


async def test_a_cancellation_by_phone(dial, conn):
    phone, before = dial(), booked_count(conn)
    await phone.propose_cancel()
    phone.twilio.holding = False
    phone.twilio.finish_playing()
    assert await phone.says("yes", phone.confirm, "That's cancelled.") == "That's cancelled."
    assert booked_count(conn) == before - 1


async def test_a_booking_by_phone(dial, conn, service):
    phone, before = dial(), booked_count(conn)
    [slot] = free_slot_ids(service)
    await phone.played(1)
    await phone.says("Maria Garcia, March 14 1985", [("verify_patient", MARIA_1)])
    await phone.says("yes", phone.confirm, "Thanks.")
    said = await phone.says("a follow-up please", [("book_appointment", {"slot_id": slot, "visit_type": "follow_up"})])
    assert "Should I put this through?" in said
    await phone.says("yes", phone.confirm, "You're all set.")
    assert booked_count(conn) == before + 1


async def test_the_greeting_is_spoken_first_and_what_was_said_is_never_logged(dial, caplog):
    log = logging.getLogger("clinic.events")
    log.propagate = True
    with caplog.at_level(logging.INFO, logger="clinic.events"):
        phone = dial()
        await phone.played(1)
        assert phone.deepgram.spoken == [phone.session.engine.greeting]
        await phone.says("my name is Zebulon", "Hello.")
        phone.twilio.hang_up()
        await phone.over()
    log.propagate = False
    assert "turn" in caplog.text and "Zebulon" not in caplog.text


async def test_the_delay_is_measured(dial):
    phone = dial()
    await phone.played(1)
    phone.script.append("We open at 8.")
    phone.ear().hears(start("when do you open"), end("when do you open", end_s=0.0))
    await phone.played(2)
    [timing] = [e for e in phone.session.trace.timeline()["events"] if e["event"] == "client_timing"]
    assert timing["response_gap_ms"] == timing["endpointing_ms"] + timing["request_ms"] + timing["speech_start_ms"]
    assert phone.session.summary()["voice_delay"]["turns"] == 1


# --------------------------------------------- a yes counts only after the read-back


async def refuses_the_change(phone, conn, before, heard_earlier=0):
    """The read-back was never taken as heard, not even briefly, so nothing could confirm it."""
    op = phone.read_back
    await phone.until(lambda: op.id in phone.session.engine.state.invalidated, "the read-back's cancellation")
    assert phone.taken_as_heard.count(op.id) == heard_earlier and phone.session.engine.state.invalidated[op.id] == "interrupted"
    assert booked_count(conn) == before


async def test_a_yes_spoken_over_the_read_back_confirms_nothing(dial, conn, script):
    phone, before = dial(), booked_count(conn)
    await phone.propose_cancel()
    script += [phone.confirm, "Let me repeat that."]
    phone.ear().hears(start("yes"), end("yes"))  # while it plays
    await phone.spoken(5)
    await refuses_the_change(phone, conn, before)
    assert phone.twilio.count("clear") == 1 and phone.deepgram.spoken[-1] == "Let me repeat that."


async def test_the_mark_that_a_clear_returns_is_not_a_delivery(dial, conn):
    phone, before = dial(), booked_count(conn)
    await phone.propose_cancel()
    op, reports = phone.op.id, []
    phone.session.delivered = lambda operation: reports.append(operation)
    phone.ear().hears(start("wait"))
    await phone.until(lambda: phone.twilio.count("clear") == 1, "the clear")
    await asyncio.sleep(0.1)  # its mark has come back by now
    assert reports == [] and phone.session.engine.state.invalidated[op] == "interrupted"
    assert booked_count(conn) == before


async def test_a_mark_already_on_its_way_when_the_caller_interrupts_does_not_count(dial, conn, script):
    phone, before = dial(), booked_count(conn)
    await phone.propose_cancel()
    script += [phone.confirm, "Let me repeat that."]
    phone.twilio.finish_playing()  # both arrive together
    phone.ear().hears(start("yes"), end("yes"))
    await phone.spoken(5)
    await refuses_the_change(phone, conn, before)


@pytest.mark.parametrize("late", [0.0, 0.03])
async def test_speech_recognized_just_after_the_read_back_ended_came_too_early(dial, conn, script, late):
    """Recognition lags behind: the yes was said over the read-back and arrives after its mark."""
    phone, before = dial(), booked_count(conn)
    await phone.propose_cancel()
    script += [phone.confirm, "Let me repeat that."]
    early = phone.ear()
    phone.twilio.finish_playing()
    await asyncio.sleep(late)
    early.hears(start("yes"), end("yes"))
    await phone.spoken(5)
    await refuses_the_change(phone, conn, before)


async def test_after_a_sound_across_the_end_recognition_gets_time_to_catch_up(dial, conn, script):
    phone, before = dial(), booked_count(conn)
    await phone.propose_cancel()
    script += [phone.confirm, "Let me repeat that."]
    early = phone.ear()
    phone.twilio.hears(VOICE)
    phone.twilio.finish_playing()
    await asyncio.sleep(0.12)  # longer than the ordinary guard
    assert not phone.op.presented
    early.hears(start("yes"), end("yes"))
    await phone.spoken(5)
    await refuses_the_change(phone, conn, before)


async def test_speech_recognized_much_too_late_reaches_nobody(dial, conn):
    phone, before = dial(), booked_count(conn)
    await phone.propose_cancel()
    early = phone.ear()
    phone.twilio.finish_playing()
    await phone.until(lambda: early.closed.is_set() and phone.ear(), "a new listener")
    turns = phone.session.trace.turn
    early.hears(start("yes"), end("yes"))
    await asyncio.sleep(0.1)
    assert phone.session.trace.turn == turns and booked_count(conn) == before
    assert not phone.ear().audio  # the new listener got none of the earlier audio


async def test_a_sound_that_goes_on_across_the_end_makes_the_read_back_unclear(dial, conn):
    phone, before = dial(), booked_count(conn)
    await phone.propose_cancel()
    op = phone.op.id

    async def talk():
        while True:
            phone.twilio.hears(VOICE, 1)
            await asyncio.sleep(0.01)

    talking = asyncio.create_task(talk())
    phone.twilio.finish_playing()
    await refuses_the_change(phone, conn, before)
    talking.cancel()
    assert phone.session.engine.state.invalidated[op] == "interrupted"


async def test_a_short_noise_without_words_does_not_spoil_the_read_back(dial, conn):
    phone, before = dial(), booked_count(conn)
    await phone.propose_cancel()
    phone.twilio.hears(VOICE, 2)
    phone.twilio.finish_playing()
    await phone.says("yes", phone.confirm, "Cancelled.")
    assert booked_count(conn) == before - 1


async def test_a_steady_hum_is_not_taken_for_speech(dial):
    phone = dial()
    await phone.played(1)
    hum = bytes([0xA8]) * 160
    assert audio.loudness(hum) > phone_call.SOUND
    phone.twilio.hears(hum, 3000)  # a minute of it
    await phone.until(phone.twilio.inbox.empty, "all of the hum")
    phone.call._sound_at = 0.0
    phone.twilio.hears(hum, 20)
    await phone.until(phone.twilio.inbox.empty, "more hum")
    assert phone.call._sound_at == 0.0


async def test_a_word_that_could_be_echo_still_spoils_the_read_back(dial, conn, monkeypatch):
    phone, before = dial(), booked_count(conn)
    await phone.propose_cancel()
    monkeypatch.setattr(phone_call, "whose", lambda *_: "unsure")
    op = phone.op.id
    phone.ear().hears(start("go ahead"))
    await asyncio.sleep(0.05)
    assert phone.twilio.count("clear") == 0
    phone.twilio.finish_playing()
    await refuses_the_change(phone, conn, before)
    assert phone.session.engine.state.invalidated[op] == "interrupted"


async def test_playback_that_is_never_confirmed_does_not_count(dial, conn, script):
    phone, before = dial(), booked_count(conn)
    await phone.propose_cancel()
    op = phone.op.id
    phone.twilio.confirms = False
    await refuses_the_change(phone, conn, before)
    assert phone.session.engine.state.invalidated[op] == "interrupted"
    phone.twilio.confirms, phone.twilio.holding = True, False
    await phone.says("yes", phone.confirm, "Let me repeat that.")
    assert booked_count(conn) == before


async def test_the_mark_of_another_reply_does_not_count(dial):
    phone = dial()
    await phone.propose_cancel()
    phone.twilio.inbox.put_nowait({"event": "mark", "mark": {"name": "something-else"}})
    await asyncio.sleep(0.1)
    assert not phone.op.presented and phone.call._playing


async def test_a_mark_before_everything_was_sent_does_not_count(dial, conn, deepgram):
    phone, before = dial(), booked_count(conn)
    await phone.played(1)
    await phone.says("Maria Garcia, March 14 1985", [("verify_patient", MARIA_1)])
    await phone.says("yes", phone.confirm, "Thanks.")
    await phone.played(3)
    phone.twilio.confirms = False
    deepgram.audio = [b"\xff"] * 3000
    await phone.says("cancel my appointment", [("cancel_appointment", {"appointment_id": 1})])
    phone.read_back = phone.op
    await phone.until(lambda: phone.call._playing, "the read-back")
    assert not phone.call._playing.sent
    phone.twilio.inbox.put_nowait({"event": "mark", "mark": {"name": phone.session.reply.id}})
    await phone.until(phone.twilio.inbox.empty, "the early mark")
    assert not phone.call._playing.sent
    await refuses_the_change(phone, conn, before)


async def test_a_read_back_that_breaks_off_is_not_delivered(dial, conn, deepgram):
    phone, before = dial(), booked_count(conn)
    with patient():
        await phone.played(1)
        await phone.says("Maria Garcia, March 14 1985", [("verify_patient", MARIA_1)])
        await phone.says("yes", phone.confirm, "Thanks.")
        await phone.played(3)
        deepgram.audio = [b"\xff" * 80, DROP]
        await phone.says("cancel my appointment", [("cancel_appointment", {"appointment_id": 1})])
    await phone.over()
    assert booked_count(conn) == before and TROUBLE in phone.call.last_words and NOT_DONE in phone.call.last_words


# ---------------------------------------------------------- interrupting and echo


async def test_the_callers_words_stop_the_agent_and_become_the_next_turn(dial, script):
    phone = dial()
    phone.twilio.holding = True
    await phone.spoken(1)
    await phone.until(phone.ear, "a listener during the greeting")
    script.append("We open at 8.")
    phone.ear().hears(start("when do"), update("when do you open"), end("when do you open"))
    await phone.spoken(2)
    assert phone.twilio.count("clear") == 1 and phone.deepgram.spoken[-1] == "We open at 8."


async def test_noise_does_not_stop_the_agent_but_a_key_does(dial):
    phone = dial()
    phone.twilio.holding = True
    await phone.spoken(1)
    phone.twilio.hears(VOICE, 20)
    await asyncio.sleep(0.05)
    assert phone.twilio.count("clear") == 0
    phone.twilio.key()
    await phone.until(lambda: phone.twilio.count("clear") == 1, "the clear")


async def test_no_audio_is_sent_after_an_interruption(dial, deepgram):
    deepgram.audio = [b"\xff" * 80] * 5000
    phone = dial()
    await phone.until(lambda: phone.twilio.count("media") > 5, "some audio")
    phone.twilio.key()
    await phone.until(lambda: phone.twilio.count("clear") == 1, "the clear")
    await asyncio.sleep(0.05)
    assert phone.twilio.sent[-1]["event"] == "clear" and phone.twilio.count("mark") == 0


SENTENCE = "To confirm, I'll book a sick visit with Doctor Priya Patel on Tuesday, January 12 at 2:30 PM. Shall I go ahead?"


def finished(words, total=9.0):
    """When these words of SENTENCE have been played."""
    until = SENTENCE[:SENTENCE.index(words) + len(words)]
    return len(until) / len(SENTENCE) * total


@pytest.mark.parametrize("lag", [0.2, 0.7, 1.2])
@pytest.mark.parametrize("words", ["I'll book a sick visit", "Doctor Priya Patel", "Tuesday, January 12", "Shall I go ahead?"])
def test_words_that_come_back_as_they_are_played_are_echo(words, lag):
    assert whose(words, SENTENCE, finished(words) + lag, 9.0) == "echo"


@pytest.mark.parametrize("words", ["Doctor Priya Patel", "Tuesday, January 12", "a sick visit", "January 12 at 2:30 PM"])
def test_a_caller_repeating_details_is_not_taken_for_echo(words):
    """They hear the words first, react, and then say them at about the same speed."""
    saying = len(words) / len(SENTENCE) * 9.0
    heard = finished(words) + 0.3 + saying + 0.5  # reaction, speaking, recognition
    assert whose(words, SENTENCE, heard, 9.0) == "caller"


@pytest.mark.parametrize("words", ["yes", "no, not Tuesday", "Tuesday January 13", "stop", "wait a minute"])
@pytest.mark.parametrize("at", [0.5, 5.0, 9.0])
def test_other_words_are_the_callers(words, at):
    assert whose(words, SENTENCE, at, 9.0) == "caller"


def test_words_not_played_yet_cannot_be_echo_and_short_matches_are_unclear():
    assert whose("Tuesday, January 12", SENTENCE, 1.0, 9.0) == "caller"
    assert whose("go ahead", SENTENCE, 9.2, 9.0) == "unsure" == whose("", SENTENCE, 1.0, 9.0)


async def test_a_caller_repeating_details_interrupts_and_confirms_nothing(dial, conn, script, monkeypatch):
    monkeypatch.setattr(phone_call, "SPEECH_CHARS_PER_S", 14)
    phone, before = dial(), booked_count(conn)
    await phone.propose_cancel()
    words = " ".join(phone.session.reply.segments).split(" with ")[1].split(" on ")[0]  # the doctor's name
    phone.call._playing.started -= 20  # long after it was played
    script.append("Yes, that one. Shall I read it again?")
    phone.ear().hears(start(words), end(words))
    await phone.spoken(5)
    await refuses_the_change(phone, conn, before)
    assert phone.call._echoes == 0


async def test_a_caller_mistaken_for_echo_confirms_nothing_and_can_still_answer(dial, conn, monkeypatch):
    phone, before = dial(), booked_count(conn)
    await phone.propose_cancel()
    monkeypatch.setattr(phone_call, "whose", lambda *_: "echo")
    phone.ear().hears(start("with doctor priya patel yes"))
    await phone.until(lambda: phone.call._echoes == 1, "the mistake")
    assert phone.twilio.count("clear") == 0 and booked_count(conn) == before
    phone.twilio.holding = False
    phone.twilio.finish_playing()
    monkeypatch.setattr(phone_call, "whose", whose)
    await phone.says("yes", phone.confirm, "Cancelled.")
    assert booked_count(conn) == before - 1


async def test_echo_heard_as_a_whole_turn_cancels_the_read_back(dial, conn, monkeypatch):
    phone, before = dial(), booked_count(conn)
    await phone.propose_cancel()
    monkeypatch.setattr(phone_call, "whose", lambda *_: "echo")
    phone.ear().hears(end("shall i go ahead"))
    await refuses_the_change(phone, conn, before)
    assert phone.session.trace.turn == 3  # and it isn't taken for something the caller said


async def test_after_two_echoes_only_a_key_interrupts(dial, monkeypatch):
    monkeypatch.setattr(phone_call, "whose", lambda *_: "echo")
    phone = dial()
    phone.twilio.holding = True
    for reply in (1, 2):
        await phone.spoken(reply)
        await phone.until(lambda: phone.call._playing and phone.ear(), "an ear")
        phone.ear().hears(start("thank you for calling"))
        await phone.until(lambda: phone.call._echoes == reply, "the echo")
        phone.twilio.finish_playing()
        await phone.says("hello", "Hi.")
    await phone.until(lambda: phone.twilio.count("mark") == 3, "the third reply")
    assert phone.call._playing and phone.call._ear is None and phone.twilio.count("clear") == 0
    phone.twilio.key()
    await phone.until(lambda: phone.twilio.count("clear") == 1, "the clear")


async def test_without_an_early_listener_a_sound_across_the_end_is_still_unclear(dial, conn):
    phone, before = dial(), booked_count(conn)
    phone.call._echoes = phone_call.ECHOES
    await phone.played(1)
    await phone.says("Maria Garcia, March 14 1985", [("verify_patient", MARIA_1)])
    await phone.says("yes", phone.confirm, "Thanks.")
    await phone.played(3)
    phone.twilio.holding = True
    await phone.says("cancel my appointment", [("cancel_appointment", {"appointment_id": 1})])
    await phone.until(lambda: phone.twilio.count("mark") == 4, "the read-back")
    phone.read_back = phone.op

    async def talk():
        while True:
            phone.twilio.hears(VOICE, 1)
            await asyncio.sleep(0.01)

    talking = asyncio.create_task(talk())
    phone.twilio.finish_playing()
    await refuses_the_change(phone, conn, before)
    talking.cancel()


# ------------------------------------------------------------- ending the call


async def test_a_goodbye_ends_the_call_after_a_moment(dial):
    phone = dial()
    await phone.played(1)
    await phone.says("that's all, thanks", "You're welcome. Have a good day!")
    began = time.monotonic()
    await phone.over()
    assert time.monotonic() - began >= phone_call.GOODBYE_S
    assert phone.call.ended == "agent" and phone.session.trace.ended_by == "agent" and phone.call.last_words is None
    assert phone.replies == 2


async def test_a_callers_goodbye_ends_the_call_sooner(dial, monkeypatch):
    monkeypatch.setattr(phone_call, "GOODBYE_S", 60)
    phone = dial()
    await phone.played(1)
    await phone.says("no, that's all. Bye!", "Goodbye.")
    await phone.over()
    assert phone.call.ended == "agent" and phone.replies == 2


async def test_a_callers_goodbye_ends_the_call_however_the_agent_words_its_reply(dial, monkeypatch):
    monkeypatch.setattr(phone_call, "SILENCE_S", 60)
    phone = dial()
    await phone.played(1)
    await phone.says("okay, bye", "See you on Monday.")  # not a goodbye by itself
    await phone.over()
    assert phone.call.ended == "agent" and phone.replies == 2


@pytest.mark.parametrize("over_it", [False, True])
async def test_a_goodbye_that_answers_the_agents_goodbye_ends_the_call_at_once(dial, monkeypatch, over_it):
    monkeypatch.setattr(phone_call, "GOODBYE_S", 60)
    phone = dial()
    await phone.played(1)
    phone.twilio.holding = over_it
    await phone.says("that's all", "Have a good day!")
    if not over_it:
        await phone.played(2)
    else:
        await phone.until(phone.ear, "a listener during the goodbye")
    phone.ear().hears(start("you too, bye"), end("you too, bye"))
    await phone.over()
    assert phone.call.ended == "agent" and phone.replies == 2  # no second goodbye


@pytest.mark.parametrize("reply", ["Before you go, is Monday still right?", "Bye! Shall I send that to our staff?"])
async def test_a_question_after_the_callers_goodbye_keeps_the_call_open(dial, reply):
    phone = dial()
    await phone.played(1)
    await phone.says("okay, bye", reply)
    await phone.played(2)
    await asyncio.sleep(phone_call.BYE_S + 0.1)
    assert not phone.task.done()


async def test_a_goodbye_does_not_hide_an_open_change_or_an_emergency(dial):
    phone = dial()
    await phone.propose_cancel()
    session = phone.session
    session.reply = call_session.Reply("See you on Monday.")
    assert not session.said_goodbye(farewell=True)  # a read-back waits
    session.engine.state.invalidate_pending("test")
    assert session.said_goodbye(farewell=True) and not session.said_goodbye()
    session.engine.state.emergency_category = "medical"
    assert not session.said_goodbye(farewell=True)


@pytest.mark.parametrize(("words", "farewell"), [
    ("Bye.", True), ("Bye-bye!", True), ("Good bye", True), ("No, that's all, thank you so much. Bye!", True),
    ("You too, take care.", True), ("Okay, have a good one", True), ("See you then, bye", True),
    ("Thank you.", False), ("That's all.", False), ("No.", False), ("Yes, bye", False), ("", False),
    ("Cancel my appointment, bye", False), ("Actually, when do you open? Bye", False),
    ("I have chest pain, bye", False), ("Goodbye Dr. Patel", False), ("Can I see you on a good day", False),
])
def test_what_counts_as_the_callers_farewell(words, farewell):
    assert is_farewell(words) is farewell


async def test_the_goodbye_plays_to_the_end_first(dial):
    phone = dial()
    await phone.played(1)
    phone.twilio.holding = True
    phone.deepgram.audio = [b"\xff" * 8000]  # one second
    await phone.says("bye", "Goodbye.")
    await asyncio.sleep(phone_call.GOODBYE_S + 0.1)
    assert not phone.task.done()
    phone.twilio.finish_playing()
    await phone.over()


async def test_another_request_after_the_goodbye_continues_the_call(dial):
    phone = dial()
    await phone.played(1)
    await phone.says("that's all", "Have a good day!")
    assert await phone.says("oh, when do you open?", "At 8.") == "At 8."
    await asyncio.sleep(phone_call.GOODBYE_S + 0.05)
    assert not phone.task.done()  # an ordinary reply gets the ordinary patience


@pytest.mark.parametrize(("reply", "ends"), [
    ("You're welcome, Noah. Thanks for calling Sunrise Family Clinic, and have a great day!", True),
    ("Feel free to call back anytime, and have a good day.", True), ("Take care, Maria.", True), ("Goodbye.", True),
    ("Have a good day! Is there anything else?", False), ("We'll take care of that.", False),
    ("Goodbye messages can be changed. I can do that for you.", False), ("We're open every day.", False),
    ("Would you like to say goodbye?", False), ("", False),
])
def test_what_counts_as_a_goodbye(reply, ends):
    assert is_goodbye(reply) is ends


async def test_no_goodbye_while_something_is_open(dial, script):
    phone = dial()
    await phone.propose_cancel()
    session = phone.session
    session.reply = call_session.Reply("Goodbye.")
    assert not session.said_goodbye()  # a read-back waits
    session.engine.state.invalidate_pending("test")
    assert session.said_goodbye()
    session.engine.state.in_flight = "op"
    assert not session.said_goodbye()  # a change is being saved
    session.engine.state.in_flight = None
    async with session.lock:
        assert not session.said_goodbye()  # a turn is running
    session.trace.record("operation_unresolved", {"operation_id": "x", "kind": "book", "outcome_unknown": True})
    assert not session.said_goodbye()


async def test_a_long_silence_ends_the_call_with_a_goodbye(dial):
    phone = dial()
    await phone.over()
    question = phone.session.engine.greeting.split(". ")[-1]
    assert phone.deepgram.spoken[1:] == [f"{STILL_THERE} {question}", SILENT_GOODBYE]
    assert phone.session.trace.ended_by == "agent"


async def test_an_answer_after_are_you_still_there_continues_the_call(dial):
    phone = dial()
    await phone.played(2)
    await phone.says("sorry, yes, when do you open", "At 8.")
    await phone.spoken(4)  # asked again after the next silence, rather than ended
    assert phone.deepgram.spoken[3] == STILL_THERE


async def test_silence_after_a_read_back_repeats_it_and_then_a_yes_counts(dial, conn):
    phone, before = dial(), booked_count(conn)
    await phone.propose_cancel()
    phone.twilio.holding = False
    phone.twilio.finish_playing()
    await phone.spoken(5)
    assert phone.deepgram.spoken[4].startswith(NO_ANSWER) and phone.deepgram.spoken[4].endswith("Should I put this through?")
    await phone.says("yes", phone.confirm, "Cancelled.")
    assert booked_count(conn) == before - 1


async def test_a_yes_over_the_repeated_read_back_confirms_nothing(dial, conn, script):
    phone, before = dial(), booked_count(conn)
    await phone.propose_cancel()
    phone.twilio.finish_playing()  # the next one is held again
    await phone.spoken(5)
    await phone.until(lambda: phone.call._playing and phone.ear(), "the repeated read-back")
    script += [phone.confirm, "Let me repeat that."]
    phone.ear().hears(start("yes"), end("yes"))
    await phone.spoken(6)
    await refuses_the_change(phone, conn, before, heard_earlier=1)  # the first time, before the silence


async def test_an_unanswered_read_back_is_withdrawn_before_the_goodbye(dial, conn):
    phone, before = dial(), booked_count(conn)
    await phone.propose_cancel()
    phone.twilio.holding = False
    phone.twilio.finish_playing()
    await phone.over()
    assert phone.deepgram.spoken[-1] == f"{NOT_DONE} {SILENT_GOODBYE}"
    assert not phone.session.engine.state.pending and booked_count(conn) == before


async def test_an_unknown_outcome_is_said_before_the_call_ends(dial, app, monkeypatch):
    transport = FaultyTransport(httpx.ASGITransport(app=app), "/appointments", "after", times=5)
    phone = dial(transport)
    phone.session.engine.executor.retry_delay_s = 0
    await phone.propose_cancel()
    phone.twilio.holding = False
    phone.twilio.finish_playing()
    await phone.says("yes", phone.confirm, "I couldn't confirm that. Goodbye.")
    assert phone.session.outcome_unknown
    await phone.over()
    # The model's goodbye was not enough: the call went on until the app had said so itself.
    assert phone.deepgram.spoken[-2] == STILL_THERE
    assert phone.deepgram.spoken[-1] == f"{OUTCOME_UNKNOWN} {SILENT_GOODBYE}"


async def test_a_handoff_ends_the_call_after_its_last_words(dial, script):
    phone = dial()
    await phone.played(1)
    said = await phone.says("I want to talk to a person about my bill", [("transfer_to_staff", {
        "reason": "caller_requested", "caller_intent": "billing", "outstanding_issue": "bill"})])
    assert said.endswith("Goodbye.")
    await phone.over()
    assert phone.session.trace.ended_by == "agent" and phone.replies == 2


# ------------------------------------------------------------------- emergencies


@pytest.mark.parametrize(("words", "advice", "goodbye"), [
    (EMERGENCY, MEDICAL_REPLY, EMERGENCY_GOODBYE["medical"]), ("I want to kill myself", CRISIS_REPLY, EMERGENCY_GOODBYE["crisis"]),
])
async def test_an_emergency_gets_the_fixed_advice_and_again_when_the_caller_is_silent(dial, words, advice, goodbye):
    phone = dial()
    await phone.played(1)
    assert await phone.says(words) == advice  # the model wasn't asked
    await phone.over()
    assert phone.deepgram.spoken[-1] == goodbye


async def test_an_emergency_over_a_read_back_is_answered_at_once(dial, conn):
    phone, before = dial(), booked_count(conn)
    await phone.propose_cancel()
    phone.ear().hears(start(EMERGENCY), end(EMERGENCY))
    await phone.spoken(5)
    assert phone.deepgram.spoken[-1] == MEDICAL_REPLY and booked_count(conn) == before


async def test_at_the_spending_cap_an_emergency_is_still_answered_aloud(dial, budget):
    phone = dial()
    await phone.played(1)
    budget.hold(budget.cap_usd - budget._total(budget.today()), past_cap=True).settle(budget.cap_usd)
    assert await phone.says(EMERGENCY) == MEDICAL_REPLY
    await phone.over()  # listening on would cost money
    assert phone.deepgram.spoken[-1] == SPOKEN_LIMIT


async def test_if_speech_fails_twilio_says_the_emergency_advice(dial, deepgram):
    phone = dial()
    await phone.played(1)
    phone.ear().hears(start(EMERGENCY))
    deepgram.refuse = "http_500"
    phone.ear().hears(end(EMERGENCY))
    await phone.over()
    assert phone.call.last_words == MEDICAL_REPLY and phone.call.ended == "failure"


# ------------------------------------------------------------------------ limits


@pytest.mark.parametrize("limit", ["turns", "length", "cap"])
async def test_a_limit_is_announced_and_then_the_call_ends(dial, monkeypatch, budget, limit):
    phone = dial()
    await phone.played(1)
    if limit == "turns":
        monkeypatch.setattr(visitors, "MAX_CALL_TURNS", 1)
        await phone.says("hello", "Hi.")
    elif limit == "length":
        monkeypatch.setattr(visitors, "MAX_CALL_S", 0)  # while the caller is being listened to
    else:
        budget.hold(budget.cap_usd, past_cap=True).settle(budget.cap_usd)
        phone.ear().hears(start("hello"), end("hello"))
    await phone.over()
    assert phone.deepgram.spoken[-1] == SPOKEN_LIMIT and phone.session.trace.ended_by == "agent"


async def test_an_emergency_being_said_when_the_time_is_up_is_answered(dial, monkeypatch):
    phone = dial()
    await phone.played(1)
    phone.ear().hears(start(EMERGENCY))
    await phone.until(lambda: phone.call._ear.text, "the words so far")
    monkeypatch.setattr(visitors, "MAX_CALL_S", 0)
    await phone.over()
    assert phone.deepgram.spoken[-2:] == [MEDICAL_REPLY, SPOKEN_LIMIT]


# ------------------------------------------------------- hang-ups and failures


@pytest.mark.parametrize("ending", ["hang_up", "drop"])
@pytest.mark.parametrize("stage", ["greeting", "listening", "thinking", "read_back", "goodbye", "silence"])
async def test_a_hang_up_or_a_dropped_stream_stops_everything(dial, conn, stage, ending, monkeypatch, script):
    before = booked_count(conn)
    phone = dial()
    answered = asyncio.Event()
    if stage == "greeting":
        phone.twilio.holding = True
        await phone.spoken(1)
    elif stage == "listening":
        await phone.played(1)
        phone.ear().hears(start("I would like"))
    elif stage == "thinking":
        await phone.played(1)
        asked = asyncio.Event()

        async def slow(*_):
            asked.set()
            await answered.wait()
            raise LLMUnavailable("timeout")

        phone.session.engine.provider.provider.complete = slow
        phone.ear().hears(start("hello"), end("hello"))
        await asked.wait()
    elif stage == "read_back":
        await phone.propose_cancel()
    elif stage == "goodbye":
        await phone.played(1)
        await phone.says("bye", "Goodbye.")
    else:
        await phone.spoken(2)
    replies = phone.replies
    getattr(phone.twilio, ending)()
    await phone.over()
    answered.set()
    await phone.session.settled()
    assert phone.session.hung_up and phone.session.trace.ended_by == "caller" and phone.replies == replies
    assert booked_count(conn) == before
    if ending == "drop":  # the caller may still be there: Twilio's own voice explains
        assert phone.call.ended == "dropped" and phone.call.last_words.startswith(TROUBLE)
    else:
        assert phone.call.ended == "caller" and phone.call.last_words is None


async def test_a_change_being_saved_is_finished_after_a_hang_up(dial, conn, app):
    saving, go_on = asyncio.Event(), asyncio.Event()

    class Slow(httpx.AsyncBaseTransport):
        inner = httpx.ASGITransport(app=app)

        async def handle_async_request(self, request):
            if request.method == "POST" and request.url.path.startswith("/appointments"):
                saving.set()
                await go_on.wait()
            return await self.inner.handle_async_request(request)

    phone, before = dial(Slow()), booked_count(conn)
    await phone.propose_cancel()
    phone.twilio.finish_playing()
    phone.script += [phone.confirm, "never asked for"]
    await phone.until(lambda: phone.op.presented and phone.ear() and not phone.call._playing, "the delivery")
    phone.ear().hears(start("yes"), end("yes"))
    await saving.wait()
    phone.twilio.hang_up()
    await phone.over()
    settled = asyncio.create_task(phone.session.settled())
    await asyncio.sleep(0.02)
    assert not settled.done()  # so its data must wait
    go_on.set()
    await settled
    assert booked_count(conn) == before - 1 and phone.script == ["never asked for"]


async def test_listening_that_fails_once_is_tried_again_and_twice_ends_the_call(dial):
    phone = dial()
    await phone.played(1)
    phone.ear().hears(DROP)
    await phone.until(lambda: len(phone.deepgram.connections) == 2, "a second listener")
    await phone.says("hello", "Hi.")
    await phone.played(2)
    phone.deepgram.refuse = "http_500"
    phone.ear().hears(DROP)
    await phone.over()
    assert phone.call.ended == "failure" and phone.call.last_words.startswith(TROUBLE)


async def test_a_message_that_makes_no_sense_ends_the_call_with_an_apology(dial):
    phone = dial()
    await phone.played(1)
    phone.twilio.inbox.put_nowait({"event": "media"})
    await phone.over()
    assert phone.call.ended == "failure" and phone.call.last_words.startswith(TROUBLE)


async def test_twilios_voice_never_repeats_details(dial, deepgram):
    phone = dial()
    await phone.propose_cancel()
    phone.twilio.holding = False
    phone.twilio.finish_playing()
    await phone.until(lambda: phone.ear() and not phone.call._playing, "the end of the read-back")
    deepgram.refuse = "http_500"
    phone.script += [phone.confirm, "Cancelled, Maria."]
    phone.ear().hears(start("yes"), end("yes"))
    await phone.over()
    assert phone_call.SAVED in phone.call.last_words and "Maria" not in phone.call.last_words


async def test_two_calls_at_once_share_nothing_but_the_budget(dial, budget, conn):
    one, two = dial(lines=[]), dial(voice=FakeDeepgram(), lines=[])
    before = booked_count(conn)
    await asyncio.gather(one.propose_cancel(), two.played(1))
    await two.says("yes", "Yes to what?")
    assert booked_count(conn) == before and one.op and not two.op and two.replies == 2
    two.twilio.hang_up()
    await two.over()
    assert not one.task.done() and one.op and budget.spent() > 0


# ------------------------------------------------------ after the review of PR #10


class SlowSave(httpx.AsyncBaseTransport):
    """Changes to appointments wait for `go_on`."""

    def __init__(self, app):
        self.inner, self.saving, self.go_on = httpx.ASGITransport(app=app), asyncio.Event(), asyncio.Event()

    async def handle_async_request(self, request):
        if request.method == "POST" and request.url.path.startswith("/appointments"):
            self.saving.set()
            await self.go_on.wait()
        return await self.inner.handle_async_request(request)


async def heard_in_full(phone):
    phone.twilio.holding = False
    phone.twilio.finish_playing()
    await phone.until(lambda: phone.op.presented and phone.ear() and not phone.call._playing, "the delivery")


async def test_the_quiet_echo_of_a_read_backs_question_confirms_nothing(dial, conn, real_time):
    phone, before = dial(), booked_count(conn)
    await phone.propose_cancel()
    op, question = phone.op, phone.session.reply.segments[-1]
    real_time()
    playback = phone.call._playing
    playback.bytes = int(len(playback.words) / 14 * audio.RATE)
    playback.started = time.monotonic() - playback.seconds()
    phone.twilio.hears(tone(300), 10)  # too quiet to be noticed as sound
    phone.twilio.finish_playing()
    await phone.until(lambda: op.presented and phone.ear(), "the delivery")
    phone.script.append("never asked for")
    tail = " ".join(question.split()[-2:])
    phone.ear().hears(start(tail), end(tail))
    await phone.until(lambda: phone.call._echoes == 1 and phone.ear() and not phone.call._ear.text, "a new listener")
    assert booked_count(conn) == before and phone.op is op and phone.script == ["never asked for"]


@pytest.mark.parametrize("question", SPOKEN_QUESTIONS.values())
def test_no_part_of_a_spoken_question_is_a_yes(question):
    words = question.rstrip("?").split()
    parts = [" ".join(words[i:j]) for i in range(len(words)) for j in range(i + 1, len(words) + 1)]
    assert not [p for p in parts for kind in (None, "book", "cancel", "reschedule", "register", "verify", "handoff") if is_affirmation(p, kind)]


def test_every_read_back_has_a_question_for_the_phone():
    """If one is reworded in the executor, the phone must not go back to asking it with a yes in it."""
    import inspect
    import re

    from clinic_agent.tools import executor
    asked = re.findall(r"[A-Z][^.?{}\"]*\?(?=\")", "".join(re.findall(r"read_back=\(.*?\n            \)", inspect.getsource(executor), re.S)))
    assert len(asked) == 5 and all(without_a_yes(q) == SPOKEN_QUESTIONS[q] for q in asked)
    assert without_a_yes(executor.HANDOFF_OFFER).endswith("Would you like that?")


async def test_a_sound_right_after_the_read_back_came_too_early(dial, conn, real_time):
    """Nobody answers within a fifth of a second. An ordinary voice, not a shout, has to be noticed."""
    phone = dial()
    await phone.propose_cancel()
    real_time()
    op = phone.op
    phone.twilio.finish_playing()
    await asyncio.sleep(0.1)
    phone.twilio.hears(tone(1000), 2)
    await asyncio.sleep(0.4)
    assert not op.presented and not phone.taken_as_heard[1:]


async def test_a_stream_that_drops_while_a_change_is_saved_does_not_deny_the_change(dial, conn, app):
    slow = SlowSave(app)
    phone, before = dial(slow), booked_count(conn)
    await phone.propose_cancel()
    await heard_in_full(phone)
    phone.script += [phone.confirm, "x"]
    phone.ear().hears(start("yes"), end("yes"))
    await slow.saving.wait()
    phone.twilio.drop()
    await phone.over()
    slow.go_on.set()
    await phone.session.settled()
    assert booked_count(conn) == before - 1
    assert OUTCOME_UNKNOWN in phone.call.last_words and NOT_DONE not in phone.call.last_words


async def test_a_question_that_echoes_after_it_was_played_is_not_the_callers_turn(dial, script):
    phone = dial()
    phone.twilio.holding = True
    await phone.spoken(1)
    await phone.until(lambda: phone.ear() and phone.twilio.count("mark"), "an ear")
    early, question = phone.ear(), phone.session.reply.segments[-1]
    phone.twilio.finish_playing()
    await phone.until(lambda: phone.call._playing is None, "the end")
    early.hears(start(question), end(question))
    await phone.until(lambda: phone.ear() not in (None, early), "a new listener")
    assert phone.session.trace.turn == 0 and phone.call._echoes == 1
    assert await phone.says(f"{question} I'd like to book", "Sure.") == "Sure."  # with more after it, it is


async def test_an_unclear_read_back_is_read_again_at_once_and_a_yes_to_that_counts(dial, conn):
    phone, before = dial(), booked_count(conn)
    await phone.propose_cancel()
    phone.twilio.confirms = False
    await phone.spoken(5)
    phone.twilio.confirms, phone.twilio.holding = True, False
    assert phone.deepgram.spoken[4].startswith(f"{READ_AGAIN} To confirm") and phone.op and not phone.taken_as_heard[1:]
    await phone.until(lambda: phone.twilio.count("mark") >= 5, "the mark")
    phone.twilio.finish_playing()
    await phone.says("yes", phone.confirm, "Cancelled.")
    assert booked_count(conn) == before - 1


async def test_after_two_unclear_read_backs_it_is_withdrawn_and_offered(dial, conn):
    phone, before = dial(), booked_count(conn)
    await phone.propose_cancel()
    phone.twilio.confirms = False
    await phone.spoken(6)
    assert phone.deepgram.spoken[5] == HEAR_AGAIN and phone.op is None and booked_count(conn) == before


async def test_silence_after_a_key_stopped_a_read_back_does_not_ask_about_nothing(dial):
    phone = dial()
    await phone.propose_cancel()
    phone.twilio.key()
    await phone.until(lambda: phone.op is None, "the withdrawal")
    phone.twilio.holding = False
    await phone.spoken(5)
    assert phone.deepgram.spoken[4] == f"{STILL_THERE} {HEAR_AGAIN}"


async def test_nothing_cuts_off_the_emergency_advice(dial):
    phone = dial()
    await phone.played(1)
    phone.twilio.holding = True
    assert await phone.says(EMERGENCY) == MEDICAL_REPLY
    await phone.until(lambda: phone.twilio.count("mark") == 2, "the advice")
    phone.twilio.key()
    await asyncio.sleep(0.05)
    assert phone.call._playing and phone.call._ear is None and phone.twilio.count("clear") == 0


async def test_a_handoff_says_the_unknown_outcome_first(dial, app):
    phone = dial(FaultyTransport(httpx.ASGITransport(app=app), "/appointments", "after", times=5))
    phone.session.engine.executor.retry_delay_s = 0
    await phone.propose_cancel()
    await heard_in_full(phone)
    await phone.says("yes", phone.confirm, "Something went wrong.")
    said = await phone.says("I want to talk to a person about my bill", [("transfer_to_staff", {
        "reason": "caller_requested", "caller_intent": "billing", "outstanding_issue": "bill"})])
    assert said.startswith(OUTCOME_UNKNOWN) and said.endswith("Goodbye.")


async def test_988_is_still_said_when_speech_fails_later_and_at_a_limit(dial, deepgram, monkeypatch):
    one, two = dial(lines=[]), dial(voice=FakeDeepgram(), lines=[])
    for phone in (one, two):
        await phone.played(1)
        await phone.says("I want to kill myself")
        await phone.played(2)
    deepgram.refuse = "http_500"
    monkeypatch.setattr(visitors, "MAX_CALL_S", 0)
    await one.over()
    await two.over()
    assert "988" in one.call.last_words and two.deepgram.spoken[-1] == SPOKEN_LIMIT_CRISIS


async def test_speech_over_the_end_that_nobody_could_recognize_is_unclear(dial):
    phone = dial()
    await phone.propose_cancel()
    phone.ear().hears(DROP)
    await phone.until(lambda: phone.call._ear.result.done(), "the failure")
    phone.twilio.hears(VOICE, 10)
    phone.twilio.finish_playing()
    await phone.spoken(5)
    assert phone.deepgram.spoken[4].startswith(READ_AGAIN) and not phone.taken_as_heard[1:]


async def test_a_read_back_repeated_after_a_yes_that_was_not_used_can_be_confirmed(dial, conn):
    phone, before = dial(), booked_count(conn)
    await phone.propose_cancel()
    await heard_in_full(phone)
    await phone.says("yes", "One moment.")
    await phone.spoken(6)
    assert "To confirm" in phone.deepgram.spoken[5]
    await phone.says("yes", phone.confirm, "Cancelled.")
    assert booked_count(conn) == before - 1


@pytest.mark.parametrize(("heard", "played"), [
    ("Tuesday, January twelfth", "Tuesday, January 12"), ("Tuesday January 12th", "Tuesday, January 12"),
    ("Dr. Priya Patel on Tuesday", "Doctor Priya Patel on Tuesday"), ("at two thirty p.m.", "at 2:30 PM"),
    ("to confirm I will book a sick visit", "To confirm, I'll book a sick visit"),
    ("a sick visit with doctor pria patel", "a sick visit with Doctor Priya Patel"),
])
def test_echo_is_known_however_it_is_spelled(heard, played):
    assert whose(heard, SENTENCE, finished(played) + 0.6, 9.0) == "echo"


@pytest.mark.parametrize("words", [
    "a sick visit with doctor priya patel stop", "doctor priya patel on Wednesday January 12", "on Tuesday January 13 at 2:30 PM"])
def test_a_correction_is_never_echo(words):
    assert whose(words, SENTENCE, finished("2:30 PM"), 9.0) == "caller" == whose(words, SENTENCE, finished("January 12") + 0.5, 9.0)


@pytest.mark.parametrize(("heard", "after", "known", "any_length", "echo"), [
    ("afternoon", 0.5, False, False, False), ("afternoon", 0.5, False, True, True), ("afternoon", 2.0, False, True, False),
    ("a morning or an afternoon", 0.5, False, False, True), ("a morning or an afternoon", 3.0, True, False, True),
    ("a morning or an afternoon yes", 0.5, True, True, False), ("yes", 0.1, False, True, False), ("", 0.1, False, True, False),
])
def test_what_counts_as_echo_after_a_reply(heard, after, known, any_length, echo):
    segments = ["We have both.", "Would you like a morning or an afternoon?"]
    assert came_back(heard, segments, 4.0 + after, 4.0, known=known, any_length=any_length) is echo


def test_a_goodbye_that_echoes_is_not_an_answer():
    assert came_back("goodbye", ["You're welcome.", "Goodbye."], 2.5, 2.0, known=False, any_length=False)


# ------------------------------------------------------------------------- audio


def test_mu_law_becomes_16_khz_16_bit():
    # Reference values from the G.711 table.
    known = {0x00: -32124, 0x80: 32124, 0xFF: 0, 0x7F: 0, 0x90: 15996, 0x10: -15996, 0xF0: 120, 0xA8: 5884}
    assert {b: audio._decode(b) for b in known} == known
    out = audio.Upsampler().convert(bytes([0xFF, 0x80]))
    assert struct.unpack("<4h", out) == (0, 0, 16062, 32124)


def test_audio_split_anywhere_converts_the_same():
    sound = bytes(range(256))
    whole, pieces = audio.Upsampler(), audio.Upsampler()
    assert whole.convert(sound) == b"".join(pieces.convert(sound[i:i + 7]) for i in range(0, 256, 7))


def test_a_tone_keeps_its_pitch_and_level():
    decoded = {audio._decode(b): b for b in range(256)}
    tone = bytes(decoded[min(decoded, key=lambda v: abs(v - 8000 * math.sin(2 * math.pi * 500 * i / 8000)))] for i in range(800))
    samples = struct.unpack("<1600h", audio.Upsampler().convert(tone))
    crossings = sum(a < 0 <= b for a, b in zip(samples, samples[1:]))
    assert crossings in (49, 50)  # 500 Hz for a tenth of a second, at 16 kHz
    assert max(samples) == pytest.approx(8000, rel=0.05) and audio.loudness(tone) == pytest.approx(5657, rel=0.05)


async def test_the_listener_gets_pieces_of_80_ms(dial):
    phone = dial()
    await phone.played(1)
    ear = phone.ear()
    phone.twilio.hears(VOICE, 8)
    await phone.until(lambda: len(ear.audio) == 2, "two pieces")
    assert [len(chunk) for chunk in ear.audio] == [2560, 2560]
