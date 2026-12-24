"""A stand-in for clinic_agent.deepgram.Deepgram: scripted events, no network."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager

from clinic_agent.deepgram import VoiceUnavailable


def end(text: str, end_s: float | None = None) -> dict:
    words = [{"word": w, "end": end_s} for w in text.split()] if end_s is not None else []
    return {"type": "TurnInfo", "event": "EndOfTurn", "transcript": text, "words": words}


def start(text: str) -> dict:
    return {"type": "TurnInfo", "event": "StartOfTurn", "transcript": text}


def update(text: str) -> dict:
    return {"type": "TurnInfo", "event": "Update", "transcript": text}


DROP = object()  # the connection to Deepgram breaks here


class FakeFlux:
    def __init__(self) -> None:
        self.events: asyncio.Queue = asyncio.Queue()
        self.audio: list[bytes] = []
        self.closed = asyncio.Event()

    def hears(self, *events) -> None:
        for e in events:
            self.events.put_nowait(e)

    async def send(self, chunk: bytes) -> None:
        self.audio.append(chunk)

    async def recv(self) -> dict:
        event = await self.events.get()
        if event is DROP:
            raise VoiceUnavailable("dropped")
        return event


class FakeDeepgram:
    """`flux` is the connection the next listen() opens; `connections` keeps them all."""

    def __init__(self) -> None:
        self.flux = FakeFlux()
        self.connections: list[FakeFlux] = []
        self.refuse: str | None = None  # label of the error every request gets
        self.spoken: list[str] = []
        self.audio: list[bytes | object] = [b"\x01\x02" * 100, b"\x03\x04" * 100]
        self.speech_closed = 0

    @asynccontextmanager
    async def listen(self):
        if self.refuse:
            raise VoiceUnavailable(self.refuse)
        flux, self.flux = self.flux, FakeFlux()
        self.connections.append(flux)
        try:
            yield flux
        finally:
            flux.closed.set()

    async def speak(self, text: str):
        if self.refuse:
            raise VoiceUnavailable(self.refuse)
        self.spoken.append(text)
        try:
            for chunk in self.audio:
                if chunk is DROP:
                    raise VoiceUnavailable("dropped")
                await asyncio.sleep(0)  # as real network reads do
                yield chunk
        finally:
            self.speech_closed += 1

    def for_phone(self) -> FakeDeepgram:
        return self
