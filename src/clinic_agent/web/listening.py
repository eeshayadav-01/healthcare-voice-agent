"""One spell of listening: the caller's audio -> this server -> Deepgram Flux.

The audio can come from anywhere that provides a CallerLine. In the browser demo
that is a WebSocket (BrowserLine in server.py).

A connection is opened each time the transport starts listening and lasts until the
caller finishes one turn, so no audio is sent while the agent thinks or talks
and nothing heard earlier can leak into a later turn. The finished text goes
back to the transport, which sends it through CallSession.say() like typed text:
speech gets no path of its own around the safety rules.

Caller -> server: pieces of 16 kHz 16-bit mono audio.
Server -> caller: {"type": "partial", "text"}, then exactly one of
  {"type": "turn", "text", "endpointing_ms"?}   the caller finished
  {"type": "stopped", "reason"}                 silence, limit or replaced
  {"type": "error"}                             speech recognition is unavailable
Text that was not finished is never sent as a turn: "yes, but ..." cut off by a
dropped connection must not become "yes".
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Protocol

from clinic_agent.deepgram import FLUX, FluxConnection
from clinic_agent.turns import hold_seconds, unmarked_seconds

NO_SPEECH_S = 30.0
MAX_LISTEN_S = 120.0
BYTES_PER_S = FLUX["sample_rate"] * 2
MAX_AUDIO_BYTES = int(MAX_LISTEN_S * BYTES_PER_S)


class LineClosed(Exception):
    """The caller's connection is gone."""


class CallerLine(Protocol):
    """The caller's end of the audio, whatever carries it."""

    async def receive(self) -> bytes | None:
        """The next piece of audio, empty if there is nothing to pass on, or None once the caller is gone."""

    async def send(self, message: dict) -> None:
        """Pass on one of the messages above. Raises LineClosed if the caller is gone."""


class _Ended(Exception):
    def __init__(self, reason: str) -> None:
        self.reason = reason


class Listener:
    def __init__(
        self, line: CallerLine, flux: FluxConnection, asked: str, confirming: bool, still_wanted: Callable[[], bool],
        turn_heard: Callable[[], None] = lambda: None,
    ) -> None:
        self.line, self.flux, self.asked, self.confirming = line, flux, asked, confirming
        self.still_wanted, self.turn_heard = still_wanted, turn_heard
        self.audio_bytes = 0

    async def run(self) -> str:
        """Listen for one turn. Returns why it ended; raises VoiceUnavailable if Deepgram fails."""
        try:
            async with asyncio.timeout(MAX_LISTEN_S), asyncio.TaskGroup() as tasks:
                tasks.create_task(self._pass_audio_on())
                tasks.create_task(self._hear())
        except* _Ended as ended:
            reason = ended.exceptions[0].reason
        except* TimeoutError:
            reason = "limit"
        if reason not in ("turn", "closed"):
            await self.line.send({"type": "stopped", "reason": reason})
        return reason

    async def _pass_audio_on(self) -> None:
        while True:
            chunk = await self.line.receive()
            if chunk is None:
                raise _Ended("closed")
            if not self.still_wanted():
                raise _Ended("replaced")
            if not chunk:
                continue
            if self.audio_bytes + len(chunk) > MAX_AUDIO_BYTES:
                raise _Ended("limit")
            self.audio_bytes += len(chunk)
            await self.flux.send(chunk)

    async def _hear(self) -> None:
        loop = asyncio.get_running_loop()
        held = ""  # turns Flux ended that look unfinished
        hold = 0.0  # how long they wait for more
        heard = ""  # `held` and what is being said now
        speech_end: float | None = None  # position in the audio, seconds
        unmarked = False  # words outside any turn that count anyway (see unmarked_seconds)
        silence = loop.time() + NO_SPEECH_S
        deadline: float | None = silence  # None while the caller is speaking
        while True:
            try:
                async with asyncio.timeout_at(deadline):
                    event = await self.flux.recv()
            except TimeoutError:
                if held or unmarked:
                    await self._send_turn(heard, speech_end)
                raise _Ended("silence") from None
            transcript = (event.get("transcript") or "").strip()
            if event.get("type") != "TurnInfo":
                continue
            if not transcript:
                if event.get("event") == "EndOfTurn" and deadline is None:  # it was nothing after all
                    deadline = loop.time() + hold if held else silence
                continue
            text = f"{held} {transcript}".strip()
            changed, heard = text != heard, text
            if words := event.get("words"):
                speech_end = words[-1].get("end")
            if event.get("event") == "EndOfTurn":
                held = text
                hold = hold_seconds(held, self.asked, confirming=self.confirming)
                if not hold:
                    await self._send_turn(held, speech_end)
                deadline = loop.time() + hold
            elif event.get("event") == "StartOfTurn":
                deadline, unmarked = None, False
            elif deadline is not None and changed:  # words outside any turn
                if held:
                    deadline = loop.time() + hold
                else:
                    wait = unmarked_seconds(text, self.asked, confirming=self.confirming)
                    unmarked = wait is not None
                    deadline = loop.time() + wait if unmarked else silence
            if changed:
                await self._send({"type": "partial", "text": text})

    async def _send_turn(self, text: str, speech_end: float | None) -> None:
        message: dict = {"type": "turn", "text": text}
        if speech_end is not None:
            message["endpointing_ms"] = max(0, round((self.audio_bytes / BYTES_PER_S - speech_end) * 1000))
        self.turn_heard()
        await self._send(message)
        raise _Ended("turn")

    async def _send(self, message: dict) -> None:
        try:
            await self.line.send(message)
        except LineClosed:
            raise _Ended("closed") from None
