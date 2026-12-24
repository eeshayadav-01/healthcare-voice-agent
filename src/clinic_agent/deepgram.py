"""Deepgram: speech to text (Flux) and text to speech (Aura-2).

Only the server talks to Deepgram, so the key never reaches the browser. Every
failure becomes a VoiceUnavailable whose message is a fixed label or an error
type, never Deepgram's own text, which could repeat what the caller said.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from urllib.parse import urlencode

import httpx
import websockets

# Nothing callers say is kept to train Deepgram's models (their Model Improvement Program).
NO_TRAINING = {"mip_opt_out": "true"}
FLUX = {
    "model": "flux-general-en", "encoding": "linear16", "sample_rate": 16000,
    # Lower than the defaults (0.7, 5000 ms), which were too slow for a lone "no". See turns.py for the cost.
    "eot_threshold": 0.5, "eot_timeout_ms": 1500, **NO_TRAINING,
}
AURA = {"model": "aura-2-thalia-en", "encoding": "linear16", "sample_rate": 24000, "container": "none", **NO_TRAINING}
# What Twilio plays, so phone speech needs no conversion here.
AURA_PHONE = {**AURA, "encoding": "mulaw", "sample_rate": 8000}
MAX_TTS_CHARS = 2000  # per request, set by the API
CONNECT_TIMEOUT_S = 5.0
READ_TIMEOUT_S = 10.0


class VoiceUnavailable(Exception):
    """Deepgram can't be used right now. The message is safe to log."""


class FluxConnection:
    def __init__(self, ws: websockets.ClientConnection) -> None:
        self._ws = ws

    async def send(self, chunk: bytes) -> None:
        try:
            await self._ws.send(chunk)
        except websockets.ConnectionClosed:
            raise VoiceUnavailable("dropped") from None

    async def recv(self) -> dict:
        try:
            event = json.loads(await self._ws.recv())
        except websockets.ConnectionClosed:
            raise VoiceUnavailable("dropped") from None
        except ValueError:
            raise VoiceUnavailable("bad_message") from None
        if not isinstance(event, dict):
            raise VoiceUnavailable("bad_message")
        if event.get("type") == "Error":
            raise VoiceUnavailable("flux_error")
        return event


def _chunks(text: str) -> list[str]:
    """The text in pieces the API accepts, cut between sentences where possible."""
    pieces = []
    while len(text) > MAX_TTS_CHARS:
        window = text[:MAX_TTS_CHARS]
        cut = window.rfind(". ") + 1 or window.rfind(" ") + 1 or MAX_TTS_CHARS
        pieces.append(text[:cut].strip())
        text = text[cut:].strip()
    return [*pieces, text] if text else pieces


class Deepgram:
    def __init__(
        self,
        api_key: str,
        ws_base: str = "wss://api.deepgram.com",
        http_base: str = "https://api.deepgram.com",
        transport: httpx.AsyncBaseTransport | None = None,
        voice: dict = AURA,
    ) -> None:
        self._api_key, self._voice = api_key, voice
        self._headers = {"Authorization": f"Token {api_key}"}
        self._ws_base, self._http_base, self._transport = ws_base, http_base, transport

    def for_phone(self) -> Deepgram:
        """The same service, speaking in the phone network's format."""
        return Deepgram(self._api_key, self._ws_base, self._http_base, self._transport, AURA_PHONE)

    @asynccontextmanager
    async def listen(self) -> AsyncIterator[FluxConnection]:
        """One Flux connection, closed on exit."""
        connection = websockets.connect(
            f"{self._ws_base}/v2/listen?{urlencode(FLUX)}", additional_headers=self._headers,
            open_timeout=CONNECT_TIMEOUT_S, close_timeout=1,
        )
        try:
            ws = await connection.__aenter__()
        except websockets.InvalidStatus as exc:
            raise VoiceUnavailable(f"http_{exc.response.status_code}") from None
        except (OSError, TimeoutError, websockets.WebSocketException) as exc:
            raise VoiceUnavailable(type(exc).__name__) from None
        try:
            yield FluxConnection(ws)
        finally:
            await ws.close()

    async def speak(self, text: str) -> AsyncIterator[bytes]:
        """The spoken text as it is generated: 24 kHz 16-bit mono samples, or 8 kHz mu-law for a phone."""
        timeout = httpx.Timeout(READ_TIMEOUT_S, connect=CONNECT_TIMEOUT_S)
        try:
            async with httpx.AsyncClient(transport=self._transport, timeout=timeout, headers=self._headers) as http:
                for piece in _chunks(text):
                    heard = False
                    async with http.stream("POST", f"{self._http_base}/v1/speak", params=self._voice, json={"text": piece}) as r:
                        if r.status_code != 200:
                            raise VoiceUnavailable(f"http_{r.status_code}")
                        async for chunk in r.aiter_bytes():
                            heard = heard or bool(chunk)
                            yield chunk
                    if not heard:
                        raise VoiceUnavailable("empty")
        except httpx.HTTPError as exc:
            raise VoiceUnavailable(type(exc).__name__) from None
