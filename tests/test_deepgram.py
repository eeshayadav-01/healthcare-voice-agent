"""The Deepgram client against a local fake: no network, no real key."""

import json

import httpx
import pytest
import websockets
from urllib.parse import parse_qs, urlsplit

from clinic_agent import config
from clinic_agent.deepgram import Deepgram, FluxConnection, VoiceUnavailable

pytestmark = pytest.mark.anyio
KEY = "test-key-not-real"


async def test_flux_gets_the_agreed_settings_and_the_key_in_a_header():
    seen = {}

    async def flux(ws):
        seen.update(path=ws.request.path, auth=ws.request.headers["Authorization"])
        seen["audio"] = await ws.recv()
        await ws.send(json.dumps({"type": "Connected"}))
        await ws.send(json.dumps({"type": "TurnInfo", "event": "EndOfTurn", "transcript": "no"}))
        await ws.wait_closed()

    async with websockets.serve(flux, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        async with Deepgram(KEY, ws_base=f"ws://127.0.0.1:{port}").listen() as conn:
            await conn.send(b"\0" * 2560)
            assert (await conn.recv())["type"] == "Connected"
            assert (await conn.recv())["transcript"] == "no"
    url = urlsplit(seen["path"])
    assert url.path == "/v2/listen" and KEY not in seen["path"]
    assert {k: v[0] for k, v in parse_qs(url.query).items()} == {
        "model": "flux-general-en", "encoding": "linear16", "sample_rate": "16000",
        "eot_threshold": "0.5", "eot_timeout_ms": "1500", "mip_opt_out": "true",
    }
    assert seen["auth"] == f"Token {KEY}" and seen["audio"] == b"\0" * 2560


@pytest.mark.parametrize("last", [None, {"type": "Error", "code": "INTERNAL_SERVER_ERROR", "description": "said: my name"}])
async def test_a_dropped_or_failed_flux_connection_is_reported(last):
    async def flux(ws):
        if last:
            await ws.send(json.dumps(last))

    async with websockets.serve(flux, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        async with Deepgram(KEY, ws_base=f"ws://127.0.0.1:{port}").listen() as conn:
            with pytest.raises(VoiceUnavailable) as err:
                await conn.recv()
    assert "my name" not in str(err.value)


async def test_a_refused_flux_connection_is_reported_by_status():
    async with websockets.serve(lambda ws: None, "127.0.0.1", 0, process_request=lambda c, r: c.respond(401, "bad key")) as server:
        port = server.sockets[0].getsockname()[1]
        with pytest.raises(VoiceUnavailable, match="http_401"):
            async with Deepgram(KEY, ws_base=f"ws://127.0.0.1:{port}").listen():
                pass


async def test_nothing_listening_is_reported():
    with pytest.raises(VoiceUnavailable):
        async with Deepgram(KEY, ws_base="ws://127.0.0.1:1").listen():
            pass


def tts(handler) -> Deepgram:
    return Deepgram(KEY, transport=httpx.MockTransport(handler))


async def test_speech_uses_the_chosen_voice():
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(200, content=b"\1\2\3\4")

    assert b"".join([c async for c in tts(handler).speak("Doctor Patel is in.")]) == b"\1\2\3\4"
    (r,) = requests
    assert dict(r.url.params) == {
        "model": "aura-2-thalia-en", "encoding": "linear16", "sample_rate": "24000", "container": "none", "mip_opt_out": "true",
    }
    assert json.loads(r.content) == {"text": "Doctor Patel is in."} and r.headers["Authorization"] == f"Token {KEY}"


async def test_long_text_is_sent_in_requests_deepgram_accepts():
    sent = []

    def handler(request):
        sent.append(json.loads(request.content)["text"])
        return httpx.Response(200, content=b"\0\0")

    text = "This is a sentence. " * 250
    async for _ in tts(handler).speak(text):
        pass
    assert len(sent) == 3 and all(len(t) <= 2000 for t in sent)  # the API's limit
    assert " ".join(sent).split() == text.split()


def _refused(request):
    raise httpx.ConnectError("refused", request=request)


@pytest.mark.parametrize("handler, label", [
    (lambda r: httpx.Response(402, json={"err_msg": "no credit"}), "http_402"),
    (_refused, "ConnectError"),
    (lambda r: httpx.Response(200, content=b""), "empty"),
])
async def test_failed_speech_is_reported(handler, label):
    with pytest.raises(VoiceUnavailable, match=label):
        async for _ in tts(handler).speak("Hello."):
            pass


def test_the_key_comes_from_the_environment_and_is_not_printed(monkeypatch):
    monkeypatch.setattr(config, "load_dotenv", lambda: None)
    monkeypatch.setenv("DEEPGRAM_API_KEY", KEY)
    settings = config.load_settings()
    assert settings.deepgram_api_key == KEY and KEY not in repr(settings) and KEY not in repr(Deepgram(KEY))
    monkeypatch.setenv("DEEPGRAM_API_KEY", "  ")
    assert config.load_settings().deepgram_api_key is None


@pytest.mark.parametrize("message", ["not json", "[1, 2]"])
async def test_a_message_that_cannot_be_read_is_a_failure_with_a_label(message):
    class Socket:
        async def recv(self):
            return message

    with pytest.raises(VoiceUnavailable, match="bad_message"):
        await FluxConnection(Socket()).recv()


@pytest.mark.parametrize("phone", [False, True])
async def test_a_phone_gets_the_format_twilio_plays_and_the_page_its_own(phone):
    seen = []

    def handler(request):
        seen.append(dict(request.url.params))
        return httpx.Response(200, content=b"\1\2")

    deepgram = tts(handler).for_phone() if phone else tts(handler)
    assert b"".join([c async for c in deepgram.speak("Hi.")]) == b"\1\2"
    expected = ("mulaw", "8000") if phone else ("linear16", "24000")
    assert (seen[0]["encoding"], seen[0]["sample_rate"]) == expected
    assert seen[0]["container"] == "none" and seen[0]["mip_opt_out"] == "true"
