"""CallSession: one call, whatever carries it.

    browser routes (web/server.py) --> CallSession --> ConversationEngine

A transport brings the caller's words and audio in and takes replies and speech
out. The rules of a call are here, so that every transport gets the same ones:

  * a read-back counts as heard only when the transport says it was played to the
    end, and never if part of its audio didn't leave the server;
  * a reply is spoken once, and only while it is the latest;
  * limits end a call, but an emergency is always answered;
  * money is set aside before every paid request (Claude, listening, speech);
  * after a hang-up nothing new is paid for.

Requests that can't be met raise CallRefused, and the transport decides how to
say so. Without a budget there is no spending cap and no limit on a call's length.
"""

from __future__ import annotations

import asyncio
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


class CallRefused(Exception):
    """The call can't do this. `reason` is for the transport, the message for the caller."""

    def __init__(self, reason: Refusal, message: str) -> None:
        super().__init__(message)
        self.reason = reason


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

    @property
    def segments(self) -> list[str]:
        """What a voice says. `text` is the transcript."""
        return speech_segments(self.text)


class CallSession:
    def __init__(
        self, provider: LLMProvider, client: ClinicClient, faq: FaqKnowledgeBase, clock: Clock,
        *, deepgram: Deepgram | None = None, budget: DailyBudget | None = None,
    ) -> None:
        # Wrapped here, not by the transport, so no call can reach the model without the budget.
        self.engine = build_engine(BudgetedProvider(provider, budget) if budget else provider, client, faq, clock)
        self.id = self.engine.session_id
        self.mode, self.model = provider.mode, provider.model
        self.reply = Reply(self.engine.greeting)
        self.trace = Trace(clinic_today(clock))
        self.lock = asyncio.Lock()  # one turn at a time
        self.started = self.last_used = time.monotonic()
        self.hung_up = False  # by the caller; trace.ended_by keeps whoever ended the call first
        self._deepgram, self._budget = deepgram, budget
        self._dropped = False
        self._hearing: set[Listener] = set()  # open now, so their audio isn't in the trace yet
        self._listening: object | None = None  # whoever may listen now; a new listener replaces it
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

    # ------------------------------------------------------------------ turns

    async def say(self, text: str, source: Literal["text", "voice"]) -> tuple[TurnResult, Reply]:
        """One caller turn."""
        self._check_open()
        async with self.lock:
            self._check_open()  # the caller may have hung up while this waited
            # An emergency is always answered: the fixed message costs nothing.
            if (why := self._over_limit()) and not guardrails.detect_emergency(text):
                raise CallRefused("limit", why)
            over = self.trace.ended_ms is not None
            self.trace.record("turn_started", {"source": source})
            try:
                result = await self.engine.handle(text)
            except Exception as exc:
                self.trace.record("turn_failed", {"error_type": type(exc).__name__})
                raise
            reply = self.reply = Reply(result.reply)
            if over or self.hung_up:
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
        return bool(operation_id) and self.engine.mark_delivered(operation_id)

    def interrupted(self, operation_id: str | None) -> None:
        """The caller cut the reply off, so a read-back in it can't be confirmed."""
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
        hold = self._budget.hold(pricing.speech_usd(len(words))) if self._budget else None
        if self._budget and not hold:
            raise CallRefused("no_voice", "Voice is not available.")
        reply.speech = "partial"
        audio = self._deepgram.speak(words)
        try:
            first = await anext(audio)
        except VoiceUnavailable as exc:
            if hold:
                hold.settle(0.0)
            emit(self.id, "speech_failed", error_type=str(exc))
            raise CallRefused("no_voice", "Voice is not available.") from None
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

    def claim_listening(self) -> object | None:
        """Take the caller's next turn, replacing whoever was listening. None if the call is over.

        Separate from listen() because connecting takes time: a hang-up or a newer
        listener during that time must still win.
        """
        if self.engine.state.transferred or self.trace.ended_by:
            return None
        self.touch()
        self._listening = object()
        return self._listening

    async def listen(self, line: CallerLine, claim: object) -> str:
        """Hear one caller turn (see listening.py). Returns why it ended."""
        hold = self._budget.hold(pricing.listening_usd(MAX_LISTEN_S)) if self._budget else None
        why = self._over_limit() or (visitors.CAP_REACHED if self._budget and not hold else None)
        if why:
            if hold:
                hold.settle(0.0)
            return await self._tell(line, {"type": "ended", "text": why}) or "refused"
        reason, error, listener = "error", None, None
        try:
            if self._deepgram is None:
                raise VoiceUnavailable("no_key")
            async with self._deepgram.listen() as flux:
                listener = Listener(
                    line, flux, asked=self.reply.text, confirming=self.engine.state.pending is not None,
                    still_wanted=lambda: self._listening is claim,
                )
                self._hearing.add(listener)
                reason = await listener.run()
        except* VoiceUnavailable as failed:
            error = _label(failed)
        except* (LineClosed, RuntimeError):
            reason = "closed"  # the caller went away while we were writing to them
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
