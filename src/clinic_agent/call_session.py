"""CallSession: one call, whatever carries it.

    browser routes (web/server.py) --> CallSession --> ConversationEngine

A transport brings the caller's words and audio in and takes replies and speech
out. The rules of a call are here, so that every transport gets the same ones:

  * a read-back counts as heard only when the transport says it was played to the
    end, and never if part of its audio didn't leave the server;
  * words from a listener that opened before the read-back was heard interrupt it,
    so a "yes" spoken over it confirms nothing: report the delivery, then listen;
  * a reply is spoken once, and only while it is the latest;
  * limits end a call, but an emergency is always answered, and spoken even at the cap;
  * money is set aside before every paid request (Claude, listening, speech);
  * after a hang-up nothing new is paid for;
  * a turn that has started runs to its end, even if whoever asked for it stops waiting.

Requests that can't be met raise CallRefused, and the transport decides how to
say so. `budget` has no default: None means no spending cap and no limit on a call's
length. `screen` says whether the caller can read; without one (a phone), a read-back
counts only once it was spoken, and a limit is announced as a spoken reply.
"""

from __future__ import annotations

import asyncio
import math
import sys
import time
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Literal

from clinic_agent import pricing
from clinic_agent.agent import guardrails
from clinic_agent.agent.engine import TurnResult
from clinic_agent.agent.factory import build_engine
from clinic_agent.agent.llm import LLMProvider
from clinic_agent.agent.state import PendingOperation
from clinic_agent.clock import Clock, clinic_today
from clinic_agent.deepgram import Deepgram, VoiceUnavailable
from clinic_agent.observability import emit, notify, watch
from clinic_agent.speech import speech_segments
from clinic_agent.tools.client import ClinicClient
from clinic_agent.tools.faq import FaqKnowledgeBase
from clinic_agent.web import visitors
from clinic_agent.web.budget import TURN_ROOM_USD, BudgetedProvider, DailyBudget
from clinic_agent.web.listening import BYTES_PER_S, MAX_LISTEN_S, CallerLine, LineClosed, Listener
from clinic_agent.web.trace import Trace

Refusal = Literal["gone", "ended", "limit", "old_reply", "already_spoken", "no_voice"]


# For a caller who can't read the page. Words said after this are not listened to.
SPOKEN_LIMIT = (
    "I'm sorry, this call has reached its limit, so I have to end it here. "
    "If this is an emergency, please hang up and call 911. Goodbye."
)


SPOKEN_LIMIT_CRISIS = (
    "I'm sorry, this call has reached its limit, so I have to end it here. "
    "Please call or text 988, or call 911 if you are in immediate danger. Goodbye."
)

# A phone can send the agent's own question back as an echo, and "go ahead" would then be a yes. So without a
# screen the questions of the read-backs are asked in words that contain no yes.
SPOKEN_QUESTIONS = {
    "Shall I go ahead?": "Should I put this through?",
    "Is that right?": "Are these details accurate?",
    "Would you like me to do that?": "Would you like that?",
}

# Said by a transport without a screen when the caller has gone quiet (see check_in and say_goodbye).
STILL_THERE = "Are you still there?"
NO_ANSWER = "Sorry, I didn't hear an answer."
READ_AGAIN = "Sorry, let me read that again."
HEAR_AGAIN = "I haven't gone ahead with that. Would you like to hear the details again?"
SILENT_GOODBYE = "I haven't heard anything for a while, so I'll end the call here. Thank you for calling. Goodbye."
NOT_DONE = "I didn't get a clear answer, so I haven't gone ahead with your last request."
OUTCOME_UNKNOWN = (
    "I couldn't confirm whether your last change went through. "
    "Please call the clinic during business hours to check."
)
EMERGENCY_GOODBYE = {
    "medical": "If this is an emergency, please call 911 right now. I'll end the call here so that you can. Goodbye.",
    "crisis": "Please call or text 988, or call 911 if you are in immediate danger. "
              "I'll end the call here so that you can. Goodbye.",
}


class CallRefused(Exception):
    """The call can't do this. `reason` is for the transport, the message for the caller."""

    def __init__(self, reason: Refusal, message: str) -> None:
        super().__init__(message)
        self.reason = reason


def without_a_yes(read_back: str) -> str:
    """The read-back with a question whose echo can't be taken for a yes (see SPOKEN_QUESTIONS)."""
    for question, spoken in SPOKEN_QUESTIONS.items():
        if read_back.endswith(question):
            return read_back.removesuffix(question) + spoken
    return read_back


def _label(group: BaseExceptionGroup) -> str:
    """The first error's label (task groups wrap errors in groups)."""
    first = group.exceptions[0]
    return _label(first) if isinstance(first, BaseExceptionGroup) else str(first)


@dataclass
class Reply:
    """The agent's latest reply: the only thing the server will speak, and only once."""

    text: str
    id: str = field(default_factory=lambda: uuid.uuid4().hex[:12])
    speech: Literal["not_requested", "partial", "sent"] = "not_requested"
    urgent: Literal["emergency", "limit"] | None = None  # fixed words that are spoken even at the cap
    operation_id: str | None = None  # the proposal this reply reads back

    @property
    def segments(self) -> list[str]:
        """What a voice says. `text` is the transcript."""
        return speech_segments(self.text)


@dataclass(eq=False)
class Claim:
    """The right to hear the caller's next turn (see CallSession.claim_listening)."""

    unheard: str | None  # the read-back that had not been heard in full when listening began


class CallSession:
    def __init__(
        self, provider: LLMProvider, client: ClinicClient, faq: FaqKnowledgeBase, clock: Clock,
        *, budget: DailyBudget | None, deepgram: Deepgram | None = None, screen: bool = True,
        greeting: str | None = None,
    ) -> None:
        # Wrapped here, not by the transport, so no call can reach the model without the budget.
        self.engine = build_engine(BudgetedProvider(provider, budget) if budget else provider, client, faq, clock)
        self.id = self.engine.session_id
        self.mode, self.model = provider.mode, provider.model
        self.reply = Reply(greeting or self.engine.greeting)
        self.trace = Trace(clinic_today(clock))
        self.lock = asyncio.Lock()  # one turn at a time
        self.started = self.last_used = time.monotonic()
        self.hung_up = False  # by the caller; trace.ended_by keeps whoever ended the call first
        self._deepgram, self._budget, self._screen = deepgram, budget, screen
        self._past_cap: set[str] = set()  # urgent replies already spoken over the cap: one of each
        self._turn: asyncio.Task | None = None  # the event loop keeps only a weak reference
        self._answered: PendingOperation | None = None  # the read-back that the latest turn answered
        self._dropped = False
        self._hearing: set[Listener] = set()  # open now, so their audio isn't in the trace yet
        self._listening: Claim | None = None  # whoever may listen now; a new listener replaces it
        watch(self.id, self.trace)
        emit(self.id, "session_started", mode=self.mode, model=self.model)

    # ------------------------------------------------------- state and limits

    def touch(self) -> None:
        self.last_used = time.monotonic()

    def in_progress(self) -> bool:
        now = time.monotonic()
        return not (self.hung_up or self.trace.ended_by or now - self.last_used > visitors.IDLE_CALL_S)

    def _check_open(self) -> None:
        """For requests that cost money: refused once the call is over."""
        if self._dropped:
            raise CallRefused("gone", "Unknown or expired session. Start a new call.")
        self.touch()
        if self.hung_up:
            raise CallRefused("ended", "This call has ended. Start a new call.")

    def _over_limit(self) -> str | None:
        """Why the call can't go on."""
        if self._budget is None:
            return None
        if time.monotonic() - self.started > visitors.MAX_CALL_S or self.trace.turn >= visitors.MAX_CALL_TURNS:
            return visitors.CALL_TOO_LONG
        return None if self._budget.has_room(TURN_ROOM_USD) else visitors.CAP_REACHED

    def _announce_limit(self) -> None:
        """Without a screen the caller must hear that the call is over."""
        if not self._screen:
            words = SPOKEN_LIMIT_CRISIS if self.engine.state.emergency_category == "crisis" else SPOKEN_LIMIT
            if self.outcome_unknown:
                words = f"{OUTCOME_UNKNOWN} {words}"
            self.reply = Reply(words, urgent="limit")

    def seconds_left(self) -> float:
        """Until the limit on a call's length."""
        return math.inf if self._budget is None else visitors.MAX_CALL_S - (time.monotonic() - self.started)

    @property
    def outcome_unknown(self) -> bool:
        """A change may or may not have been made."""
        return self.trace.outcome_unknown

    @property
    def saving(self) -> bool:
        """The running turn has the caller's yes to a change, and it isn't known yet whether it was made."""
        op, state = self._answered, self.engine.state
        return (self.lock.locked() and op is not None and op.kind != "verify" and op.authorized_turn == state.turn
                and op.id not in state.completed and op.id not in state.invalidated)

    # ------------------------------------------------------------------ turns

    async def say(self, text: str, source: Literal["text", "voice"]) -> tuple[TurnResult, Reply]:
        """One caller turn. Cancelling this stops the waiting, not the turn: it may be saving a change."""
        self._check_open()
        await self.lock.acquire()
        try:
            self._check_open()  # the caller may have hung up while this waited
            # An emergency is always answered: the fixed message costs nothing.
            if (why := self._over_limit()) and not guardrails.detect_emergency(text):
                self._announce_limit()
                raise CallRefused("limit", why)
        except BaseException:
            self.lock.release()
            raise
        self._turn = asyncio.create_task(self._take_turn(text, source))
        self._turn.add_done_callback(lambda _: self.lock.release())
        return await asyncio.shield(self._turn)

    async def _take_turn(self, text: str, source: str) -> tuple[TurnResult, Reply]:
        over = self.trace.ended_ms is not None
        self.trace.record("turn_started", {"source": source})
        self._answered = self.engine.state.pending
        try:
            result = await self.engine.handle(text)
        except Exception as exc:
            self.trace.record("turn_failed", {"error_type": type(exc).__name__})
            raise
        words = result.reply
        if not self._screen and result.awaiting_confirmation:
            words = without_a_yes(words)
        elif not self._screen and result.ended and self.outcome_unknown and words:  # the last chance to say it
            words = f"{words} {OUTCOME_UNKNOWN}" if result.emergency else f"{OUTCOME_UNKNOWN} {words}"
        reply = self.reply = Reply(
            words, urgent="emergency" if result.emergency else None, operation_id=result.awaiting_confirmation)
        if over and not result.emergency:  # after a hang-up, speak() refuses anyway
            reply.speech = "sent"  # text only: speech after the call's last words would be new spending
        self.trace.replied(reply.id)
        if result.ended:
            self.trace.end("agent")
        return result, reply

    def delivered(self, operation_id: str | None) -> bool:
        """The transport says this read-back was shown or played in full. False if that doesn't count."""
        if self.reply.speech == "partial":
            # Part of the audio never left the server, so the caller can't have heard it all.
            self.engine.mark_interrupted(operation_id)
            return False
        if not self._screen and self.reply.speech != "sent":
            return False  # never spoken, and the caller can't read it
        return bool(operation_id) and self.engine.mark_delivered(operation_id)

    def interrupted(self, operation_id: str | None) -> None:
        """The caller cut the reply off, so a read-back in it can't be confirmed.

        A missing or unknown id means the latest reply. Two reports are about an earlier
        one: an id already dealt with, and any that comes while a turn is running.
        """
        state = self.engine.state
        earlier = self.lock.locked() or operation_id in state.invalidated or operation_id in state.completed
        if state.pending and not earlier:
            operation_id = state.pending.id
        self.engine.mark_interrupted(operation_id)

    # ----------------------------------------------------------------- speech

    async def speak(self, reply_id: str) -> AsyncIterator[bytes]:
        """The latest reply as audio (24 kHz 16-bit mono). The transport can't choose the words.

        Returns once the first audio is there, so a failure before that is a refusal. A later
        one raises VoiceUnavailable from the iterator. Close the iterator if you stop early.
        """
        self._check_open()
        reply = self.reply
        if reply_id != reply.id:
            raise CallRefused("old_reply", "That reply is no longer current.")
        if self._deepgram is None:
            raise CallRefused("no_voice", "Voice is not available.")
        if reply.speech != "not_requested":
            raise CallRefused("already_spoken", "That reply was already spoken.")
        words = " ".join(reply.segments)
        price = pricing.speech_usd(len(words))
        hold = self._budget.hold(price) if self._budget else None
        if self._budget and not hold and reply.urgent and reply.urgent not in self._past_cap:
            self._past_cap.add(reply.urgent)  # once per call, so it can't be used to keep spending
            hold = self._budget.hold(price, past_cap=True)
        if self._budget and not hold:
            raise CallRefused("no_voice", "Voice is not available.")
        reply.speech = "partial"
        self.engine.speech_started()  # a delivery reported before the speech doesn't count
        audio = self._deepgram.speak(words)
        try:
            first = await anext(audio)
        except VoiceUnavailable as exc:
            if hold:
                hold.settle(0.0)
            emit(self.id, "speech_failed", error_type=str(exc))
            raise CallRefused("no_voice", "Voice is not available.") from None
        except BaseException:  # cancelled while waiting: the request may be billed
            if hold:
                hold.settle(hold.usd)
            raise
        notify(self.id, "speech_requested", {"characters": len(words)})  # billed from here on, even if cut off
        if hold:
            hold.settle(hold.usd)

        async def stream() -> AsyncIterator[bytes]:
            try:
                yield first
                async for chunk in audio:
                    yield chunk
                reply.speech = "sent"
            except VoiceUnavailable as exc:
                emit(self.id, "speech_failed", error_type=str(exc))
                raise  # so the transport can't take it for a complete reply
            finally:
                await audio.aclose()

        return stream()

    # -------------------------------------------------------------- listening

    def claim_listening(self) -> Claim | None:
        """Take the caller's next turn, replacing whoever was listening. None if the call is over.

        Separate from listen() because connecting takes time: a hang-up or a newer
        listener during that time must still win. Claim only after reporting how the
        reply was delivered: see the module's note on words spoken over a read-back.
        """
        if self._dropped or self.hung_up or self.engine.state.transferred or self.trace.ended_by:
            return None
        self.touch()
        op = self.engine.state.pending
        self._listening = Claim(op.id if op and not op.presented else None)
        return self._listening

    async def listen(self, line: CallerLine, claim: Claim | None) -> str:
        """Hear one caller turn (see listening.py). Returns why it ended."""
        if claim is None:
            return "refused"  # the call was over when this was claimed
        hold = self._budget.hold(pricing.listening_usd(MAX_LISTEN_S)) if self._budget else None
        why = self._over_limit() or (visitors.CAP_REACHED if self._budget and not hold else None)
        if why:
            if hold:
                hold.settle(0.0)
            self._announce_limit()
            return await self._tell(line, {"type": "ended", "text": why}) or "refused"
        def turn_heard() -> None:  # before the transport gets the words
            op = self.engine.state.pending
            if op and op.id == claim.unheard:
                self.interrupted(op.id)

        reason, error, listener = None, None, None
        try:
            if self._deepgram is None:
                raise VoiceUnavailable("no_key")
            async with self._deepgram.listen() as flux:
                listener = Listener(
                    line, flux, asked=self.reply.text, confirming=self.engine.state.pending is not None,
                    still_wanted=lambda: self._listening is claim, turn_heard=turn_heard,
                )
                self._hearing.add(listener)
                reason = await listener.run()
        except* VoiceUnavailable as failed:
            reason, error = "error", _label(failed)
        except* LineClosed:
            reason = "closed"  # the caller went away while we were writing to them
        finally:
            if reason is None:  # cancelled, or a bug: it goes on to whoever called this
                cancelled = isinstance(sys.exception(), asyncio.CancelledError)
                reason, error = ("closed", None) if cancelled else ("error", "unexpected")
            self._hearing.discard(listener)
            seconds = listener.audio_bytes / BYTES_PER_S if listener else 0.0
            if hold:
                hold.settle(pricing.listening_usd(seconds))
            emit(self.id, "listening_ended", reason=reason, error_type=error, detail={"audio_seconds": round(seconds, 2)})
        if error and reason != "closed":
            return await self._tell(line, {"type": "error"}) or reason
        return reason

    @staticmethod
    async def _tell(line: CallerLine, message: dict) -> Literal["closed"] | None:
        try:
            await line.send(message)
        except LineClosed:
            return "closed"
        return None

    # ----------------------------------------------------------------- ending

    def said_goodbye(self, *, farewell: bool = False) -> bool:
        """The latest reply was a goodbye and nothing is left open, so the call may end if the caller adds nothing.

        `farewell`: it answers a caller who said goodbye. Then any reply will do that asks nothing.
        """
        state = self.engine.state
        open_work = self.lock.locked() or state.pending or state.in_flight or self.outcome_unknown
        answered = farewell and not state.emergency_category and "?" not in self.reply.text
        return not open_work and (answered or guardrails.is_goodbye(self.reply.text))

    def check_in(self) -> Reply:
        """The caller has gone quiet: ask again. A read-back is repeated in full, and has to be heard in full again."""
        self._check_quiet()
        if self.engine.state.pending:
            self._read_back_again(NO_ANSWER)
        elif self.reply.operation_id:  # cut off, so its question alone would ask about nothing
            self.reply = Reply(f"{STILL_THERE} {HEAR_AGAIN}")
        else:  # with the question itself, so that a yes answers it and not "are you still there"
            question = self.reply.segments[-1]
            asks = question.endswith("?") and question != STILL_THERE
            self.reply = Reply(f"{STILL_THERE} {question}" if asks else STILL_THERE)
        return self.reply

    def read_again(self) -> Reply:
        """It isn't clear whether the caller heard the read-back: repeat it, or offer to if it was withdrawn."""
        self._check_quiet()
        if self.engine.state.pending:
            self._read_back_again(READ_AGAIN)
        else:
            self.reply = Reply(HEAR_AGAIN)
        return self.reply

    def _read_back_again(self, opening: str) -> None:
        op = self.engine.state.pending
        self.engine.state.renew_pending()
        self.reply = Reply(f"{opening} {without_a_yes(op.read_back)}", operation_id=op.id)

    def say_goodbye(self) -> Reply:
        """The caller is still quiet. Withdraws an unanswered read-back; the transport ends the call after these words."""
        self._check_quiet()
        state = self.engine.state
        words = [EMERGENCY_GOODBYE.get(state.emergency_category or "", SILENT_GOODBYE)]
        if self.outcome_unknown:
            words.insert(0, OUTCOME_UNKNOWN)
        if state.pending:
            self.interrupted(state.pending.id)
            words.insert(0, NOT_DONE)
        self.reply = Reply(" ".join(words))
        return self.reply

    def _check_quiet(self) -> None:
        self._check_open()
        if self.lock.locked():
            raise RuntimeError("a turn is running")

    def end(self) -> None:
        """The agent ends the call: it has said its last words."""
        self.trace.end("agent")
        self.hang_up()

    async def settled(self) -> None:
        """Returns once no turn is running, so that the call's data can go."""
        async with self.lock:
            pass

    def hang_up(self) -> None:
        """The caller is gone. Safe to repeat, and after the agent has ended the call."""
        self.hung_up = True
        self.engine.hang_up()
        self.trace.end("caller")
        self._listening = None  # stops anyone still listening

    def drop(self) -> None:
        """The server has forgotten this call: nothing waiting for it may go on."""
        self._dropped = True
        self._listening = None

    def summary(self) -> dict:
        # A turn cut off by hanging up still finishes the step it is on, which may change something.
        hearing = sum(listener.audio_bytes for listener in self._hearing) / BYTES_PER_S
        return {**self.trace.summary(self.engine.state, hearing), "verified_as": self.engine.state.verified_first_name,
                "turn_in_progress": self.lock.locked()}
