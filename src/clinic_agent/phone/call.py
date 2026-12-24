"""One phone call: Twilio's audio stream on one side, a CallSession on the other.

This is a transport. It moves audio, notices when the caller speaks, falls silent or
hangs up, and tells CallSession, which holds the rules of a call.

A call goes round in a circle: play the reply, hear the caller, take the turn.

  * While a reply plays, an Ear already listens, so that the caller can interrupt by
    speaking. Whatever it hears came too early to confirm anything.
  * Twilio sends a mark back once playback reaches it, and also when queued audio is
    cleared. A mark counts only for a reply that was sent in full and not cut off.
  * Only after a read-back's mark, and a moment to see whether the caller was already
    speaking (`_spoken_over`), is it reported as delivered. The Ear that hears the
    answer opens after that and gets no earlier audio.
  * Whatever is unclear counts as not heard: the read-back has to be repeated.
"""

from __future__ import annotations

import asyncio
import base64
import json
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import aclosing

from clinic_agent.agent import guardrails
from clinic_agent.call_session import NOT_DONE, OUTCOME_UNKNOWN, CallRefused, CallSession, Claim, Reply
from clinic_agent.deepgram import VoiceUnavailable
from clinic_agent.observability import emit
from clinic_agent.phone import audio
from clinic_agent.phone.echo import came_back, whose

SILENCE_S = 15.0  # then the agent asks again, and after as long again it says goodbye
GOODBYE_S = 3.0  # for the caller to add something after the agent's goodbye
BYE_S = 1.5  # the same, when the caller has said goodbye too
MARK_S = 5.0  # Twilio's confirmation may come this much later than the audio's length suggests
CHUNK_S = 0.08  # pieces of audio for Deepgram, the size it recommends

# Around the end of a read-back.
SOUND = 500  # louder than this (of 32,768), and than three times the line's own noise, may be speech
BEFORE_S = 0.5  # sound this shortly before the mark may be an answer that came too early
GUARD_S = 0.2  # so may sound this shortly after it: nobody answers that fast
RECOGNIZED_S = 1.0  # recognition has this long, after the last sound, to say what it was
SETTLE_S = 3.0  # wait this long for silence, then give up on the read-back

ECHOES = 2  # after this many, only a key press interrupts
SPEECH_CHARS_PER_S = 14  # for how long a reply takes, until all of its audio is there

TROUBLE = "I'm sorry, we're having technical trouble, so I have to end this call. If this is an emergency, please call 911. "
SAVED = "The changes I told you were made have been saved. "
TRY_AGAIN = "Please try again later. Goodbye."


class _Over(Exception):
    """The call can't go on, and there is nothing left to say."""


class Playback:
    """One reply on its way to the caller's ear."""

    def __init__(self, reply: Reply, now: float, interruptible: bool) -> None:
        self.reply, self.started, self.interruptible = reply, now, interruptible
        self.words = " ".join(reply.segments)
        self.bytes = 0
        self.sent = False  # all of it, and the mark
        self.marked = asyncio.Event()
        self.cut = asyncio.Event()
        self.settled = False  # whether it was heard has been decided
        self.unclear = False  # nobody can say whether it was heard: read it again

    def seconds(self) -> float:
        known = self.bytes / audio.RATE
        return known if self.sent else max(known, len(self.words) / SPEECH_CHARS_PER_S)


class Ear:
    """One spell of listening: a CallerLine (see web/listening.py) fed from the phone's audio."""

    def __init__(self, during: Playback | None, on_words: Callable[[Ear, str], Awaitable[None]]) -> None:
        self.during, self._on_words = during, on_words
        self.text = ""  # heard so far
        self.echo = False
        self.tail = False  # so far only the end of the reply, coming back after it was played
        self.result: asyncio.Future[dict] = asyncio.get_running_loop().create_future()
        self._audio: asyncio.Queue[bytes | None] = asyncio.Queue()
        self._upsampler, self._waiting = audio.Upsampler(), b""

    def hear(self, mulaw: bytes) -> None:
        self._waiting += mulaw
        if len(self._waiting) >= CHUNK_S * audio.RATE:
            self._audio.put_nowait(self._upsampler.convert(self._waiting))
            self._waiting = b""

    def close(self) -> None:
        self._audio.put_nowait(None)
        self.finish({"type": "closed"})

    def finish(self, message: dict) -> None:
        if not self.result.done():
            self.result.set_result(message)

    async def receive(self) -> bytes | None:
        return await self._audio.get()

    async def send(self, message: dict) -> None:
        if self.result.done():
            return
        if message["type"] in ("partial", "turn"):
            self.text = message["text"]
            await self._on_words(self, self.text)
        if message["type"] != "partial":
            self.finish({"type": "echo"} if message["type"] == "turn" and self.tail else message)


class PhoneCall:
    """Run it once. Afterwards `last_words` is what Twilio's own voice still has to say, if ours failed."""

    def __init__(
        self, session: CallSession, events: AsyncIterator[dict], send: Callable[[str], Awaitable[None]], stream_id: str,
    ) -> None:
        self.session, self._events, self._send_text, self._stream_id = session, events, send, stream_id
        self.last_words: str | None = None
        self.ended = "caller"
        self._loop = asyncio.get_running_loop()
        self._sending = asyncio.Lock()
        self._stopped = False  # by Twilio, because the call is over
        self._playing: Playback | None = None
        self._played: Playback | None = None  # the latest reply, whose echo may still be on its way
        self._unclear = 0  # read-backs in a row that nobody can say were heard
        self._ear: Ear | None = None
        self._ears: set[asyncio.Task] = set()
        self._sound_at = float("-inf")
        self._noise = 0.0
        self._echoes = 0
        self._heard: dict = {}  # timings of the turn being answered

    async def run(self) -> None:
        """Returns when the call is over and nothing of it is still running."""
        reading = asyncio.create_task(self._read())
        talking = asyncio.create_task(self._talk())
        try:
            await asyncio.wait({reading, talking}, return_when=asyncio.FIRST_COMPLETED)
            # If both ended at once, the caller is gone all the same.
            if not reading.done():
                self._wrap_up(talking.exception())
            elif error := reading.exception():
                self._wrap_up(error)
            elif not self._stopped:  # the stream dropped, and the caller may still be on the line
                self.ended, self.last_words = "dropped", self.apology()
        finally:
            self.session.hang_up()  # first, so that nothing new is paid for
            running = {reading, talking, *self._ears}
            for task in running:
                task.cancel()
            await asyncio.gather(*running, return_exceptions=True)

    def _wrap_up(self, error: BaseException | None) -> None:
        self.ended = "agent"
        if error is not None and not isinstance(error, _Over):
            self.ended = "failure"
            reason = str(error) if isinstance(error, VoiceUnavailable) else type(error).__name__
            emit(self.session.id, "phone_failed", error_type=reason)
            self.last_words = self.apology()
        self.session.end()

    def apology(self) -> str:
        """Fixed sentences only: Twilio keeps a copy of what its voice is asked to say."""
        session = self.session
        if session.reply.urgent == "limit":
            return session.reply.text
        state = session.engine.state
        urgent = state.emergency_category
        words = f"{guardrails.emergency_reply(urgent)} " if urgent else TROUBLE
        if session.outcome_unknown or session.saving:
            words += f"{OUTCOME_UNKNOWN} "
        elif state.pending:
            words += f"{NOT_DONE} "
        if state.completed or state.registrations:
            words += SAVED
        return words.strip() if urgent else words + TRY_AGAIN

    # ----------------------------------------------------------- Twilio's side

    async def _read(self) -> None:
        """Returns when the caller hangs up or the stream drops."""
        async for event in self._events:
            kind = event.get("event")
            if kind == "media":
                mulaw = base64.b64decode(event["media"]["payload"])
                level = audio.loudness(mulaw)
                if level > max(SOUND, 3 * self._noise):
                    self._sound_at = self._loop.time()
                # Follows a steady hum within seconds, and drops back in the gaps between words.
                self._noise += (level - self._noise) * (0.002 if level > self._noise else 0.5)
                if self._ear:
                    self._ear.hear(mulaw)
            elif kind == "mark":
                playback = self._playing
                if playback and playback.sent and event["mark"]["name"] == playback.reply.id:
                    playback.marked.set()
            elif kind == "dtmf" and self._playing:
                await self._interrupt(self._playing)
            elif kind == "stop":
                self._stopped = True
                return

    async def _send(self, event: str, **fields: dict) -> None:
        await self._send_text(json.dumps({"event": event, "streamSid": self._stream_id, **fields}))

    async def _interrupt(self, playback: Playback) -> None:
        if playback.settled or playback.cut.is_set() or not playback.interruptible:
            return
        playback.cut.set()  # from here on its mark means nothing
        self.session.interrupted(playback.reply.operation_id)
        async with self._sending:  # after any audio that is just being sent
            await self._send("clear")

    # ------------------------------------------------------------- the circle

    async def _talk(self) -> None:
        """Returns when the agent has ended the call."""
        reply, last, asked_again, farewell = self.session.reply, False, False, False
        while True:
            cut = await self._play(reply, last)
            if last:
                return
            if self._played.unclear:
                reply = self.session.read_again()
                continue
            closing = self.session.said_goodbye(farewell=farewell)
            goodbye = closing and not cut
            heard = await self._hear((BYE_S if farewell else GOODBYE_S) if goodbye else SILENCE_S)
            if heard is None and goodbye:
                return
            if heard is None:
                reply, last = (self.session.say_goodbye(), True) if asked_again else (self.session.check_in(), False)
                asked_again = True
            elif heard["type"] == "ended":  # a limit
                reply, last = self.session.reply, True
            else:
                asked_again, farewell = False, guardrails.is_farewell(heard["text"])
                if closing and farewell:  # both have said goodbye, so another reply would only delay the end
                    return
                reply, last = await self._answer(heard)

    async def _answer(self, heard: dict) -> tuple[Reply, bool]:
        self._close_ear()
        self._unclear = 0
        asked = self._loop.time()
        self._heard = {"endpointing_ms": heard.get("endpointing_ms")}
        try:
            result, reply = await self.session.say(heard["text"], "voice")
        except CallRefused as refused:
            if refused.reason != "limit":
                raise _Over from None
            return self.session.reply, True
        if not reply.text:  # hung up during the turn
            raise _Over
        self._heard["request_ms"] = round((self._loop.time() - asked) * 1000)
        return reply, result.ended

    # ---------------------------------------------------------------- playing

    async def _play(self, reply: Reply, last: bool) -> bool:
        """Speaks the reply. True if the caller cut it off. Raises VoiceUnavailable if it couldn't be spoken."""
        self._close_ear()
        asked = self._loop.time()
        try:
            speech = await self.session.speak(reply.id)
        except CallRefused as refused:
            if refused.reason == "ended":
                raise _Over from None
            raise VoiceUnavailable(refused.reason) from None
        # The 911 or 988 advice is played to the end: a word or an echo must not cut off the number.
        playback = Playback(reply, self._loop.time(), interruptible=not last and reply.urgent != "emergency")
        self._playing = self._played = playback
        self._report_delay(reply, round((playback.started - asked) * 1000))
        pumping = asyncio.create_task(self._pump(playback, speech))
        cut = asyncio.create_task(playback.cut.wait())
        marked = asyncio.create_task(playback.marked.wait())
        try:
            if playback.interruptible and self._echoes < ECHOES:
                self._open_ear(playback)
            await asyncio.wait({pumping, cut}, return_when=asyncio.FIRST_COMPLETED)
            if not playback.cut.is_set():
                pumping.result()  # raises what went wrong
                left = playback.started + playback.seconds() - self._loop.time()
                await asyncio.wait({marked, cut}, timeout=max(0, left) + MARK_S, return_when=asyncio.FIRST_COMPLETED)
            await self._decide(playback)
        finally:
            playback.settled = True
            self._playing = None
            for task in (pumping, cut, marked):
                task.cancel()
            await asyncio.gather(pumping, cut, marked, return_exceptions=True)
        return playback.cut.is_set()

    async def _decide(self, playback: Playback) -> None:
        """Was the reply heard to the end? For a read-back only a clear yes to that will do."""
        operation = playback.reply.operation_id
        if not playback.cut.is_set() and playback.interruptible:
            if not playback.marked.is_set() or (operation and await self._spoken_over(playback)):
                await self._not_heard(playback)
        if playback.cut.is_set():
            return
        # No waiting from here on, so nothing can come between the report and the end of the early Ear.
        playback.settled = True
        if operation:
            self.session.delivered(operation)
        if operation or (self._ear and self._ear.echo):
            self._close_ear()

    async def _not_heard(self, playback: Playback) -> None:
        """If the caller said something, that is their next turn. Otherwise a read-back is read again at once, and
        the second time in a row it is withdrawn."""
        said = self._ear and self._ear.text and not self._ear.echo
        if playback.reply.operation_id and not playback.cut.is_set() and not said:
            playback.unclear = True
            self._unclear += 1
            self._close_ear()
            if self._unclear == 1:  # still open, but not heard, so no yes can fit it before the next one was played
                playback.cut.set()
                async with self._sending:
                    await self._send("clear")
        await self._interrupt(playback)

    async def _spoken_over(self, playback: Playback) -> bool:
        """Was the caller already speaking as the read-back ended? Unclear counts as yes."""
        ended = self._loop.time()
        while not playback.cut.is_set():
            ear, now = self._ear, self._loop.time()
            listening = ear is not None and not ear.echo
            around_the_end = self._sound_at > ended - BEFORE_S
            quiet_for = now - self._sound_at
            if now - ended >= GUARD_S and (not around_the_end or quiet_for >= (RECOGNIZED_S if listening else BEFORE_S)):
                # Words that were neither clearly echo nor clearly the caller's are still words.
                if listening and ear.text:
                    return True
                # A sound that nobody could recognize, because recognition had failed.
                return bool(around_the_end and listening and ear.result.done() and ear.result.result()["type"] == "error")
            if now - ended >= SETTLE_S:  # still going on, so an answer could be cut in two here
                return True
            await asyncio.sleep(0.02)
        return True

    async def _pump(self, playback: Playback, speech: AsyncIterator[bytes]) -> None:
        async with aclosing(speech):
            async for chunk in speech:
                async with self._sending:
                    if playback.cut.is_set():
                        return
                    playback.bytes += len(chunk)
                    await self._send("media", media={"payload": base64.b64encode(chunk).decode()})
        async with self._sending:
            if not playback.cut.is_set():
                playback.sent = True
                await self._send("mark", mark={"name": playback.reply.id})

    def _report_delay(self, reply: Reply, speech_start_ms: int) -> None:
        """How long the caller waited, up to the audio leaving this server. The phone network adds to it."""
        if self._heard:
            parts = {**self._heard, "speech_start_ms": speech_start_ms}
            if parts["endpointing_ms"] is None:  # when the caller stopped speaking isn't known
                del parts["endpointing_ms"]
            else:
                parts["response_gap_ms"] = sum(parts.values())
            emit(self.session.id, "client_timing", reply_id=reply.id, **parts)
            self._heard = {}

    # -------------------------------------------------------------- listening

    def _open_ear(self, during: Playback | None = None) -> Ear:
        self._close_ear()
        claim = self.session.claim_listening()
        if claim is None:
            raise _Over
        ear = self._ear = Ear(during or self._played, self._words)
        task = asyncio.create_task(self._listen(ear, claim))
        self._ears.add(task)
        task.add_done_callback(self._ears.discard)
        return ear

    def _close_ear(self) -> None:
        if self._ear:
            self._ear.close()
            self._ear = None

    async def _listen(self, ear: Ear, claim: Claim) -> None:
        try:
            await self.session.listen(ear, claim)
        except Exception as exc:
            emit(self.session.id, "phone_failed", error_type=type(exc).__name__)
            ear.finish({"type": "error"})
        finally:
            ear.finish({"type": "closed"})

    async def _words(self, ear: Ear, text: str) -> None:
        playback = ear.during
        if playback is None or playback.cut.is_set() or ear.echo:
            return
        if playback.settled:
            speech = playback.reply.segments
            sure = bool(playback.reply.operation_id or self._echoes)
            known, played = ear.tail, self._loop.time() - playback.started
            ear.tail = came_back(text, speech, played, playback.seconds(), known=known, any_length=sure)
            self._echoes += ear.tail and not known
            return
        verdict = whose(text, playback.words, self._loop.time() - playback.started, playback.seconds())
        if verdict == "caller":
            await self._interrupt(playback)
        elif verdict == "echo":
            ear.echo = True
            self._echoes += 1
            ear.close()

    async def _hear(self, patience: float) -> dict | None:
        """The caller's next turn, {"type": "ended"} at a limit, or None if they stay silent."""
        quiet_since, failures, time_up = self._loop.time(), 0, False
        while True:
            ear = self._ear or self._open_ear()
            while not ear.result.done():
                now = self._loop.time()
                waited = now - quiet_since
                starting = now - self._sound_at < RECOGNIZED_S and waited < patience + SETTLE_S  # a word, perhaps
                if (not ear.text or ear.tail) and waited >= patience and not starting:
                    return None
                if not time_up and self.session.seconds_left() <= 0:
                    time_up = True
                    if not ear.tail and guardrails.detect_emergency(ear.text):
                        return {"type": "turn", "text": ear.text}
                    break  # listening again is refused, which announces the limit
                await asyncio.wait({ear.result}, timeout=0.05)
            message = ear.result.result() if ear.result.done() else {"type": "stopped"}
            self._close_ear()
            if message["type"] in ("turn", "ended"):
                return message
            if message["type"] == "error":
                failures += 1
                if failures == 2:
                    raise VoiceUnavailable("listening")
