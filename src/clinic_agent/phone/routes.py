"""What Twilio calls: a webhook for each incoming call, and a WebSocket with its audio.

    caller dials --> POST /phone/incoming --> <Connect><Stream> --> WS /phone/audio
                                                                 --> POST /phone/ended

Every request must be signed by Twilio (https://www.twilio.com/docs/usage/webhooks/webhooks-security).
The WebSocket must also bring the one-time code that was given to that same call.

The caller's number decides who may call when the line isn't public, and nothing else: it can be forged, so the
agent never learns it and still asks for a name and date of birth. Each call gets
fresh demo data, which is deleted when the call is over.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import secrets
import time
from collections import OrderedDict
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import parse_qsl

from fastapi import APIRouter, Request, Response, WebSocket, WebSocketDisconnect
from twilio.request_validator import RequestValidator
from twilio.twiml.voice_response import Connect, VoiceResponse

from clinic_agent import pricing
from clinic_agent.call_session import CallSession
from clinic_agent.config import PhoneSettings
from clinic_agent.observability import emit
from clinic_agent.phone.call import TROUBLE, TRY_AGAIN, PhoneCall
from clinic_agent.web import visitors
from clinic_agent.web.budget import CALL_ROOM_USD, DailyBudget, Hold

INCOMING, AUDIO, ENDED = "/phone/incoming", "/phone/audio", "/phone/ended"
MAX_PHONE_CALLS = 2  # at once, apart from the website's calls
CONNECT_S = 30.0  # for Twilio to open the audio stream, and so the life of its code
START_S = 10.0  # for the stream to say which call it belongs to
WRAP_UP_S = 90.0  # after the limit on a call's length: a last reply, and the limit message
LAST_WORDS_S = 30.0  # for Twilio's own voice, after the stream
MAX_BILLED_S = visitors.MAX_CALL_S + CONNECT_S + WRAP_UP_S + LAST_WORDS_S
MAX_MESSAGE = 65_536

WEBSITE_SHARE_USD = 0.50  # strangers' phone calls stop while the day's budget still has this much for the website

CLOSED = (
    "Thank you for calling. This demo has reached its daily spending limit, so it can't take calls until tomorrow. "
    "If this is an emergency, please hang up and call 911. Goodbye."
)


def masked(number: str) -> str:
    return f"***{number[-2:]}" if number.startswith("+") else "unknown"


@dataclass
class Expected:
    """A call Twilio was told to connect."""

    code: str
    hold: Hold  # Twilio's price for the longest possible call
    caller: str  # masked
    answered: float
    connected: bool = False


class Switchboard:
    def __init__(
        self, settings: PhoneSettings, budget: DailyBudget, seed: Callable[[Path], object],
        answer: Callable[[Path], CallSession], folder: Path,
    ) -> None:
        self._settings, self._budget, self._seed, self._answer, self._folder = settings, budget, seed, answer, folder
        self._validator = RequestValidator(settings.auth_token)
        self._calls: dict[str, Expected] = {}  # by Twilio's id for the call
        self._live: set[asyncio.Task] = set()
        self._finishing: set[asyncio.Task] = set()  # cleaning up after a call, even while the server stops
        self._talks: dict[str, PhoneCall] = {}  # by call id
        self._counter = visitors.CallCounter()
        self._told_closed: dict[tuple[str, str], str] = {}  # (day, number) -> the call that was told
        self._last_words: OrderedDict[str, str | None] = OrderedDict()  # by call id, until Twilio asks
        folder.mkdir(parents=True, exist_ok=True)
        for left_over in folder.glob("call-*.db*"):
            left_over.unlink(missing_ok=True)
        self.router = APIRouter()
        self.router.add_api_route(INCOMING, self.incoming, methods=["POST"], include_in_schema=False)
        self.router.add_api_route(ENDED, self.after_stream, methods=["POST"], include_in_schema=False)
        self.router.add_api_websocket_route(AUDIO, self.audio)

    async def close(self) -> None:
        """The server is stopping."""
        for task in list(self._live):
            task.cancel()
        await asyncio.gather(*self._live, return_exceptions=True)
        await asyncio.gather(*self._finishing, return_exceptions=True)

    # ------------------------------------------------------------- the webhooks

    async def _form(self, request: Request, path: str) -> dict[str, str] | None:
        """The request's fields, or None if Twilio didn't sign it."""
        pairs = parse_qsl((await request.body()).decode("utf-8", "replace"), keep_blank_values=True)
        fields = dict(pairs)
        signature = request.headers.get("x-twilio-signature", "")
        # A repeated field would be checked once and could be read differently.
        if len(fields) != len(pairs) or request.url.query:
            return None
        return fields if self._validator.validate(self._settings.url + path, fields, signature) else None

    async def incoming(self, request: Request) -> Response:
        fields = await self._form(request, INCOMING)
        if fields is None or not (call_id := fields.get("CallSid")):
            return Response(status_code=403)
        answer = VoiceResponse()
        number = fields.get("From", "")
        why = self._refusal(call_id, number)
        if why:
            emit("phone", "phone_refused", reason=why, caller=masked(number))
        if why == "closed":
            answer.say(CLOSED, voice="woman")
            answer.hangup()
        elif why:  # Twilio doesn't bill a call that is rejected before it is answered
            answer.reject(reason="rejected" if why == "not_approved" else "busy")
        else:
            connect = Connect(action=self._settings.url + ENDED)
            stream = connect.stream(url=self._settings.url.replace("https://", "wss://", 1) + AUDIO)
            stream.parameter(name="code", value=self._calls[call_id].code)
            answer.append(connect)
        return Response(str(answer), media_type="application/xml")

    def _room_for_strangers(self) -> bool:
        return self._budget.has_room(pricing.phone_usd(MAX_BILLED_S) + CALL_ROOM_USD + WEBSITE_SHARE_USD)

    def line(self) -> tuple[str | None, str]:
        """For the demo page: the number, while anyone may call it, and who can call now."""
        if not self._settings.public_number:
            return None, "approved"
        return (self._settings.public_number, "open") if self._room_for_strangers() else (None, "closed")

    def _refusal(self, call_id: str, number: str) -> str | None:
        """Why this call can't be taken. If it can, its place and Twilio's price are set aside."""
        approved = number in self._settings.callers
        if not approved and not self._settings.public_number:
            return "not_approved"
        again = (known := self._calls.get(call_id)) is not None and not known.connected  # Twilio asked twice
        if again:
            self._forget(call_id, 0.0)
        if len(self._calls) >= MAX_PHONE_CALLS or call_id in self._calls or not (again or self._counter.allows(number)):
            return "busy"
        if not approved and not self._room_for_strangers():
            return "website_share"
        price = pricing.phone_usd(MAX_BILLED_S)
        hold = self._budget.hold(price) if self._budget.has_room(price + CALL_ROOM_USD) else None
        if hold is None:
            return self._say_closed_once(call_id, number)
        if not again:
            self._counter.count(number)
        self._calls[call_id] = Expected(secrets.token_urlsafe(24), hold, masked(number), time.monotonic())
        asyncio.get_running_loop().call_later(CONNECT_S, self._expire, call_id, self._calls[call_id])
        return None

    def _say_closed_once(self, call_id: str, number: str) -> str:
        """Saying it takes a minute of Twilio's time beyond the cap: once a day for each approved number."""
        key = (self._budget.today(), number)
        if key in self._told_closed:
            return "closed" if self._told_closed[key] == call_id else "busy"  # the same call: Twilio asked twice
        self._told_closed = {k: v for k, v in self._told_closed.items() if k[0] == key[0]} | {key: call_id}
        price = pricing.phone_usd(LAST_WORDS_S)
        self._budget.hold(price, past_cap=True).settle(price)
        return "closed"

    def _expire(self, call_id: str, expected: Expected) -> None:
        if self._calls.get(call_id) is expected and not expected.connected:
            self._forget(call_id, pricing.phone_usd(CONNECT_S))

    def _forget(self, call_id: str, usd: float) -> None:
        self._calls.pop(call_id).hold.settle(usd)

    async def after_stream(self, request: Request) -> Response:
        """The stream is over and Twilio asks what to do with the call."""
        fields = await self._form(request, ENDED)
        if fields is None:
            return Response(status_code=403)
        answer = VoiceResponse()
        call_id = fields.get("CallSid", "")
        if call := self._talks.get(call_id):  # the stream dropped, and we haven't finished cleaning up
            words = call.last_words or call.apology()
        else:  # a call nobody knows was cut off by a restart, or its stream never opened
            words = self._last_words.pop(call_id, TROUBLE + TRY_AGAIN)
        if words:
            answer.say(words, voice="woman")
        answer.hangup()
        return Response(str(answer), media_type="application/xml")

    # ---------------------------------------------------------------- the audio

    async def audio(self, ws: WebSocket) -> None:
        signed_url = self._settings.url.replace("https://", "wss://", 1) + AUDIO
        if ws.url.query or not self._validator.validate(signed_url, {}, ws.headers.get("x-twilio-signature", "")):
            emit("phone", "phone_refused", reason="stream_signature")
            await ws.close()  # before accept: refuses the connection
            return
        await ws.accept()
        events = _events(ws)
        call_id = None
        try:
            async with asyncio.timeout(START_S):
                async for event in events:
                    if event.get("event") == "start":
                        call_id = self._claim(event["start"])
                        break
        except (TimeoutError, ValueError, KeyError, TypeError, AttributeError):
            pass
        if call_id is None:
            emit("phone", "phone_refused", reason="stream_code")
            await _close(ws)
            return
        task = asyncio.current_task()
        self._live.add(task)
        try:
            await self._run(call_id, ws, events, event["start"]["streamSid"])
        finally:
            self._live.discard(task)

    def _claim(self, start: dict) -> str | None:
        """The call this stream belongs to, if it brings that call's code. A code works once."""
        call_id, code = start["callSid"], start["customParameters"]["code"]
        expected = self._calls.get(call_id)
        if expected is None or expected.connected or not isinstance(start["streamSid"], str):
            return None
        if not secrets.compare_digest(expected.code.encode(), str(code).encode()):
            return None
        expected.connected = True
        return call_id

    async def _run(self, call_id: str, ws: WebSocket, events: AsyncIterator[dict], stream_id: str) -> None:
        expected = self._calls[call_id]
        path = self._folder / f"call-{secrets.token_hex(8)}.db"
        session = call = None
        words: str | None = TROUBLE + TRY_AGAIN  # unless it ends well
        try:
            self._seed(path)
            session = self._answer(path)
            emit(session.id, "phone_answered", caller=expected.caller)
            call = self._talks[call_id] = PhoneCall(session, events, ws.send_text, stream_id)
            async with asyncio.timeout(visitors.MAX_CALL_S + WRAP_UP_S):
                await call.run()
            words = call.last_words
        except BaseException as exc:
            if call:
                words = call.apology()
            if not isinstance(exc, TimeoutError):
                raise
            emit(session.id if session else "phone", "phone_failed", error_type="too_long")
        finally:
            self._talks.pop(call_id, None)
            self._remember(call_id, words)
            # A task of its own, so that a server that stops can't cut it short (see close).
            finishing = asyncio.create_task(self._finish(call_id, ws, path, session, call, words))
            self._finishing.add(finishing)
            finishing.add_done_callback(self._finishing.discard)
            await asyncio.shield(finishing)

    async def _finish(
        self, call_id: str, ws: WebSocket, path: Path, session: CallSession | None, call: PhoneCall | None, words: str | None,
    ) -> None:
        await _close(ws)
        if session:
            await session.settled()  # a change being saved is finished before its data goes
        for file in path.parent.glob(f"{path.name}*"):
            file.unlink(missing_ok=True)
        seconds = time.monotonic() - self._calls[call_id].answered
        price = pricing.phone_usd(seconds + (LAST_WORDS_S if words else 0.0))
        self._forget(call_id, price)
        if session:
            summary = session.summary()
            emit(session.id, "phone_ended", reason=call.ended if call else "failure", seconds=round(seconds),
                 turns=summary["turns"]["total"], estimated_usd=round(summary["cost"]["estimated_usd"] + price, 4))

    def _remember(self, call_id: str, words: str | None) -> None:
        self._last_words[call_id] = words
        while len(self._last_words) > 50:
            self._last_words.popitem(last=False)


async def _events(ws: WebSocket) -> AsyncIterator[dict]:
    """Twilio's messages, until the connection is gone."""
    with contextlib.suppress(WebSocketDisconnect, RuntimeError):
        while True:
            text = await ws.receive_text()
            if len(text) > MAX_MESSAGE:
                raise ValueError("message too long")
            event = json.loads(text)
            if isinstance(event, dict):
                yield event


async def _close(ws: WebSocket) -> None:
    with contextlib.suppress(WebSocketDisconnect, RuntimeError):
        await ws.close()
