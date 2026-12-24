"""A stand-in for Twilio's audio stream: plays what it is sent and returns marks, like the real one.

After a clear, the real one returns the marks of everything it threw away. So does this.
"""

from __future__ import annotations

import asyncio
import base64
import json

SILENCE = b"\xff" * 160  # 20 ms of mu-law
VOICE = b"\x90\x10" * 80  # loud


class FakeTwilio:
    """Set `holding` to decide by hand when playback ends (finish_playing)."""

    def __init__(self) -> None:
        self.inbox: asyncio.Queue = asyncio.Queue()  # what our server will receive
        self.sent: list[dict] = []
        self.holding = False
        self.confirms = True  # False: marks never come back
        self.play_s = 0.01
        self._waiting: list[str] = []

    async def events(self):
        while (event := await self.inbox.get()) is not None:
            yield event

    async def send(self, text: str) -> None:
        message = json.loads(text)
        assert message["streamSid"] == "MZ1"
        self.sent.append(message)
        if message["event"] == "mark":
            self._waiting.append(message["mark"]["name"])
            if not self.holding:
                asyncio.get_running_loop().call_later(self.play_s, self.finish_playing)
        elif message["event"] == "clear":
            self.finish_playing()

    def finish_playing(self) -> None:
        names, self._waiting = self._waiting, []
        for name in names if self.confirms else ():
            self.inbox.put_nowait({"event": "mark", "streamSid": "MZ1", "mark": {"name": name}})

    def hears(self, mulaw: bytes = SILENCE, frames: int = 4) -> None:
        for _ in range(frames):
            payload = base64.b64encode(mulaw).decode()
            self.inbox.put_nowait({"event": "media", "media": {"track": "inbound", "payload": payload}})

    def key(self) -> None:
        self.inbox.put_nowait({"event": "dtmf", "dtmf": {"track": "inbound", "digit": "1"}})

    def hang_up(self) -> None:
        self.inbox.put_nowait({"event": "stop", "stop": {"callSid": "CA1"}})

    def drop(self) -> None:
        self.inbox.put_nowait(None)

    def count(self, event: str) -> int:
        return sum(m["event"] == event for m in self.sent)
