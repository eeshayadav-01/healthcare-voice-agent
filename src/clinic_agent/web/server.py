"""Demo web server: browser voice/text UI + session API.

    uv run uvicorn --factory clinic_agent.web.server:create_web_app --port 8080

Layers:
  browser (microphone and playback)                   <- voice transport
    -> /api/sessions/... (this file)                  <- HTTP and WebSocket, and who may call
      -> CallSession                                  <- one call: turns, speech, listening, limits
        -> ConversationEngine                         <- orchestration
          -> ToolExecutor -> ClinicClient --HTTP-->   <- tool execution
            clinic backend (FastAPI app, in-process)  <- mock practice system

The clinic backend runs in this process but is still reached over HTTP
(httpx ASGI transport), so timeouts and outages behave like a remote system;
the fault switch makes that transport fail on demand.
"""

from __future__ import annotations

import asyncio
import contextlib
import time
from dataclasses import asdict
from datetime import date
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import urlsplit

import httpx
from fastapi import FastAPI, HTTPException, Query, Request, Response, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field
from starlette.datastructures import Headers, MutableHeaders
from starlette.types import ASGIApp, Receive, Scope, Send

from clinic_agent.agent.factory import build_provider
from clinic_agent.agent.llm import LLMProvider
from clinic_agent.agent.prompt import PUBLIC_GREETING
from clinic_agent.backend.api import create_app
from clinic_agent.backend.db import connect
from clinic_agent.backend.seed import reset_database
from clinic_agent.call_session import CallRefused, CallSession
from clinic_agent.clock import Clock, SystemClock, clinic_today
from clinic_agent.config import FAQ_PATH, SCENARIOS_PATH, Settings, load_settings
from clinic_agent.deepgram import Deepgram
from clinic_agent.observability import configure_logging, emit
from clinic_agent.tools.client import ClinicClient
from clinic_agent.tools.faq import FaqKnowledgeBase
from clinic_agent.web import pages, visitors
from clinic_agent.web.budget import CALL_ROOM_USD, DailyBudget
from clinic_agent.web.listening import LineClosed
from clinic_agent.web.scenarios import load_scenarios

STATIC = Path(__file__).parent / "static"
MAX_SESSIONS = 50
SESSION_TTL_S = 30 * 60
SWEEP_S = 60.0
MAX_BODY_BYTES = 64_000  # the page sends at most 2,000 characters


NO_CACHE = {"Cache-Control": "no-cache"}  # keep a copy, but check it's current before using it


class FreshStaticFiles(StaticFiles):
    """Static files the browser must revalidate (CP9: Chrome ran an old app.js from its cache)."""

    def file_response(self, *args, **kwargs):
        response = super().file_response(*args, **kwargs)
        response.headers.update(NO_CACHE)
        return response


FaultMode = Literal["down", "lose_response", "slow"]
BACKEND_TIMEOUT_S = 5.0
SLOW_FAULT_S = 30.0  # longer than the client timeout


class FaultSwitch(httpx.AsyncBaseTransport):
    """Wraps the backend transport and, when `down`, fails requests on demand.

    Modes (CP7, for manual outage testing):
      * down: the request never reaches the backend (connection refused);
      * lose_response: the backend handles it, then the response is lost, so
        a mutation may have been written without the agent knowing;
      * slow: the backend never answers in time (client timeout).
    """

    def __init__(self, inner: httpx.AsyncBaseTransport) -> None:
        self.inner = inner
        self.down = False
        self.mode: FaultMode = "down"

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        if not self.down:
            return await self.inner.handle_async_request(request)
        if self.mode == "lose_response":
            await self.inner.handle_async_request(request)
            raise httpx.ReadTimeout("simulated lost response", request=request)
        if self.mode == "slow":
            await asyncio.sleep(SLOW_FAULT_S)
            return await self.inner.handle_async_request(request)
        raise httpx.ConnectError("simulated backend outage", request=request)


# The pages load nothing from elsewhere and are not meant to be framed.
SECURITY_HEADERS = {
    "Content-Security-Policy": "default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; "
                               "frame-ancestors 'none'; base-uri 'none'; form-action 'self'; object-src 'none'",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "strict-origin-when-cross-origin",
}


class SafeHttp:
    """Adds the security headers, and refuses bodies far larger than the page sends."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        headers = Headers(scope=scope)
        length = headers.get("content-length", "0")
        if "transfer-encoding" in headers or not length.isdigit() or int(length) > MAX_BODY_BYTES:
            return await JSONResponse({"detail": "That request is too large."}, 413)(scope, receive, send)

        async def with_headers(message):
            if message["type"] == "http.response.start":
                MutableHeaders(scope=message).update(SECURITY_HEADERS)
            await send(message)

        await self.app(scope, receive, with_headers)


def _foreign(headers: Headers) -> bool:
    """True when a browser says the request comes from another site's page."""
    origin = headers.get("origin")
    return origin is not None and urlsplit(origin).netloc != headers.get("host")


class SameSiteOnly:
    """Refuses requests that change something when another site's page sends them.

    Browsers let any page POST here, so without this a site the user happens to
    visit could reset the demo. (The WebSocket makes the same check itself.)
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and scope["method"] not in ("GET", "HEAD", "OPTIONS") and _foreign(Headers(scope=scope)):
            await JSONResponse({"detail": "Requests from other sites are refused."}, 403)(scope, receive, send)
            return
        await self.app(scope, receive, send)


class WebCall(CallSession):
    """A call made from the page, with what only the web demo needs to know about it."""

    def __init__(self, *args, faults: FaultSwitch, address: str = "", visitor: visitors.Visitor | None = None, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.faults = faults
        self.address = address  # public demo only, to count calls
        self.visitor = visitor

    def touch(self) -> None:
        super().touch()
        if self.visitor:
            self.visitor.last_used = self.last_used


class BrowserLine:
    """The page's end of the audio: a WebSocket (a CallerLine, see listening.py)."""

    def __init__(self, ws: WebSocket) -> None:
        self._ws = ws

    async def receive(self) -> bytes | None:
        try:
            message = await self._ws.receive()
        except (WebSocketDisconnect, RuntimeError):  # already gone
            return None
        return None if message["type"] == "websocket.disconnect" else message.get("bytes") or b""

    async def send(self, message: dict) -> None:
        try:
            await self._ws.send_json(message)
        except (WebSocketDisconnect, RuntimeError):
            raise LineClosed from None


REFUSED = {"gone": 404, "ended": 409, "limit": 409, "old_reply": 404, "already_spoken": 409, "no_voice": 503}


class TurnIn(BaseModel):
    text: str = Field(max_length=2000)
    source: str = Field(default="text", pattern="^(text|voice)$")


class OperationIn(BaseModel):
    operation_id: str | None = Field(default=None, max_length=64)


Millis = Annotated[int, Field(ge=0, le=600_000)]


class TimingIn(BaseModel):
    """What the browser measured for one turn (CP9): numbers and fixed labels, never words."""

    model_config = ConfigDict(extra="forbid")

    reply_id: str | None = Field(default=None, max_length=64)  # the reply these timings belong to
    recognition: Literal["final", "interim", "empty", "error"] | None = None
    speech_detected: bool | None = None
    endpointing_ms: Millis | None = None  # end of speech -> text
    request_ms: Millis | None = None  # turn sent -> reply received
    speech_start_ms: Millis | None = None  # reply received -> first audio
    response_gap_ms: Millis | None = None  # end of speech -> first audio
    playback_ms: Millis | None = None  # first -> last audio


class FaultsIn(BaseModel):
    backend_down: bool
    mode: FaultMode = "down"


def create_web_app(
    settings: Settings | None = None,
    clock: Clock | None = None,
    provider_factory=None,
    deepgram: Deepgram | None = None,
) -> FastAPI:
    configure_logging()
    settings = settings or load_settings()
    clock = clock or SystemClock()
    backend = create_app(settings, clock)

    def seed_database(path: Path) -> date:
        ref = settings.reference_date or clinic_today(clock)
        conn = connect(path)
        try:
            reset_database(conn, ref)
        finally:
            conn.close()
        return ref

    faq = FaqKnowledgeBase.load(FAQ_PATH)
    scenarios = [s.model_dump(exclude_none=True) for s in load_scenarios(SCENARIOS_PATH)]
    provider_factory = provider_factory or (lambda: build_provider(settings))
    if deepgram is None and settings.deepgram_api_key:
        deepgram = Deepgram(settings.deepgram_api_key)
    sessions: dict[str, WebCall] = {}
    phone = None

    public = settings.public
    # In the public demo: the spending cap, a database for each visitor, and limits on calls.
    budget = DailyBudget(settings.spend_path, settings.daily_cap_usd, clock) if public else None
    guests = visitors.Visitors(settings.db_path.parent / "visitors", seed_database) if public else None
    calls = visitors.CallCounter()

    @contextlib.asynccontextmanager
    async def lifespan(_: FastAPI):
        async def sweep() -> None:
            while True:
                await asyncio.sleep(SWEEP_S)
                evict()

        sweeping = asyncio.create_task(sweep()) if public else None
        yield
        if sweeping:
            sweeping.cancel()
            guests.clear()
            if phone:
                await phone.close()

    app = FastAPI(
        title="Sunrise Family Clinic voice receptionist (demo)", lifespan=lifespan,
        **({"docs_url": None, "redoc_url": None, "openapi_url": None} if public else {}),
    )
    app.add_middleware(SameSiteOnly)
    if public:  # not locally: the API docs load their scripts from elsewhere
        app.add_middleware(SafeHttp)
    if settings.expose_backend and not public:
        # Debugging only: no authentication, and it trusts any patient_id.
        app.mount("/clinic", backend)  # inspect the mock backend at /clinic/docs
    app.mount("/static", FreshStaticFiles(directory=STATIC), name="static")

    @app.exception_handler(CallRefused)
    async def refused(_: Request, exc: CallRefused) -> JSONResponse:
        return JSONResponse({"detail": str(exc)}, REFUSED[exc.reason])

    def peek(session_id: str) -> WebCall:
        """For looking only: a page that keeps polling must not keep the session alive."""
        s = sessions.get(session_id)
        if s is None:
            raise HTTPException(404, "Unknown or expired session. Start a new call.")
        return s

    def get(session_id: str) -> WebCall:
        s = peek(session_id)
        s.touch()
        return s

    def forget(session_id: str) -> WebCall:
        s = sessions.pop(session_id)
        s.drop()
        return s

    def evict() -> None:
        now = time.monotonic()
        for sid in [k for k, s in sessions.items() if now - s.last_used > SESSION_TTL_S]:
            forget(sid)
        if guests:
            guests.sweep()
        while len(sessions) >= MAX_SESSIONS:
            # In the public demo the calls in progress are far fewer than this, so none is cut off.
            forget(min(sessions, key=lambda k: (public and sessions[k].in_progress(), sessions[k].last_used)))

    def refusal(address: str) -> tuple[int, str] | None:
        """Why the public demo can't take another call from this address now."""
        if not budget.has_room(CALL_ROOM_USD):
            return 503, visitors.CAP_REACHED
        if not calls.allows(address):
            return 429, visitors.TOO_MANY
        now = [s.address for s in sessions.values() if s.in_progress()]
        if len(now) >= visitors.MAX_CALLS_AT_ONCE or now.count(address) >= visitors.MAX_CALLS_AT_ONCE_EACH:
            return 503, visitors.BUSY
        return None

    def snapshot(s: WebCall) -> dict:
        st = s.engine.state
        return {
            "verified_as": st.verified_first_name,
            "pending": {"operation_id": st.pending.id, "kind": st.pending.kind, "presented": st.pending.presented,
                        "read_back": st.pending.read_back} if st.pending else None,
            "completed": len(st.completed),
            "emergency": st.emergency_detected,
            "transferred": st.transferred,
            "unresolved": {"operation_id": st.unresolved.id, "kind": st.unresolved.kind,
                           "outcome_unknown": st.unresolved.outcome_unknown} if st.unresolved else None,
            "backend_down": s.faults.down,
            "fault_mode": s.faults.mode,
        }

    @app.get("/")
    def index() -> HTMLResponse:
        return HTMLResponse(pages.home(), headers=NO_CACHE)

    @app.get("/architecture")
    def architecture() -> HTMLResponse:
        return HTMLResponse(pages.architecture(BACKEND_TIMEOUT_S), headers=NO_CACHE)

    @app.get("/evaluations")
    def evaluations() -> HTMLResponse:
        return HTMLResponse(pages.evaluations(), headers=NO_CACHE)

    @app.get("/case-study")
    def case_study() -> HTMLResponse:
        return HTMLResponse(pages.case_study(), headers=NO_CACHE)

    probe: LLMProvider = provider_factory()  # mode is fixed for the process lifetime

    @app.get("/api/config")
    def config() -> dict:
        number, line = phone.line() if phone else (None, None)
        return {"mode": probe.mode, "model": probe.model, "faults_enabled": settings.enable_fault_injection,
                "reset_enabled": settings.enable_admin or public, "own_data": public,
                "closed": visitors.CAP_REACHED if public and not budget.has_room(CALL_ROOM_USD) else None,
                "voice": deepgram is not None, "phone": number, "phone_line": line,
                "clinic_today": clinic_today(clock).isoformat()}

    @app.get("/api/scenarios")
    def guided_calls() -> list[dict]:
        return scenarios

    @app.post("/api/sessions")
    async def new_session(request: Request, response: Response) -> dict:
        evict()
        clinic, address, visitor = backend, "", None
        if public:
            address = visitors.address_of(request, settings.client_ip_header)
            if no := refusal(address):
                raise HTTPException(*no)
            calls.count(address)
            cookie, visitor = guests.find_or_create(request.cookies.get(visitors.COOKIE))
            response.set_cookie(visitors.COOKIE, cookie, secure=True, httponly=True, samesite="lax", path="/")
            clinic = visitors.with_database(backend, visitor.db_path)
        faults = FaultSwitch(httpx.ASGITransport(app=clinic))
        client = ClinicClient(
            httpx.AsyncClient(transport=faults, base_url="http://clinic.local", timeout=BACKEND_TIMEOUT_S),
            timeout_s=BACKEND_TIMEOUT_S,
        )
        s = WebCall(provider_factory(), client, faq, clock, deepgram=deepgram, budget=budget,
                    faults=faults, address=address, visitor=visitor)
        sessions[s.id] = s
        return {"session_id": s.id, "greeting": s.reply.text, "speech": s.reply.segments, "reply_id": s.reply.id,
                "mode": s.mode, "model": s.model}

    @app.post("/api/sessions/{session_id}/turn")
    async def turn(session_id: str, body: TurnIn) -> dict:
        s = peek(session_id)
        result, reply = await s.say(body.text, body.source)
        # `reply` is the transcript; `speech` is what a voice client says.
        return {**asdict(result), "speech": reply.segments, "reply_id": reply.id, "state": snapshot(s)}

    @app.post("/api/sessions/{session_id}/delivered")
    async def delivered(session_id: str, body: OperationIn) -> dict:
        s = get(session_id)
        ok = s.delivered(body.operation_id)
        return {"ok": ok, "state": snapshot(s)}

    @app.post("/api/sessions/{session_id}/interrupted")
    async def interrupted(session_id: str, body: OperationIn) -> dict:
        s = get(session_id)
        s.interrupted(body.operation_id)
        return {"ok": True, "state": snapshot(s)}

    @app.get("/api/sessions/{session_id}/speech/{reply_id}")
    async def speech(session_id: str, reply_id: str) -> StreamingResponse:
        """The latest reply as audio (see CallSession.speak). An error later on breaks the download."""
        audio = await peek(session_id).speak(reply_id)
        return StreamingResponse(audio, media_type="application/octet-stream", headers={"Cache-Control": "no-store"})

    @app.websocket("/api/sessions/{session_id}/listen")
    async def listen(ws: WebSocket, session_id: str) -> None:
        """Hears one caller turn (see listening.py)."""
        s = sessions.get(session_id)
        # Browsers let any site open a WebSocket to this one, so check who is asking.
        if s is None or _foreign(ws.headers) or (claim := s.claim_listening()) is None:
            await ws.close()  # before accept: refuses the connection
            return
        await ws.accept()
        if await s.listen(BrowserLine(ws), claim) != "closed":
            try:
                await ws.close()
            except (WebSocketDisconnect, RuntimeError):
                pass

    @app.post("/api/sessions/{session_id}/timing")
    async def timing(session_id: str, body: TimingIn) -> dict:
        get(session_id)
        emit(session_id, "client_timing", **body.model_dump(exclude_none=True))
        return {"ok": True}

    @app.post("/api/sessions/{session_id}/faults")
    async def faults(session_id: str, body: FaultsIn) -> dict:
        if not settings.enable_fault_injection:
            raise HTTPException(403, "Fault injection is disabled.")
        s = get(session_id)
        s.faults.down = body.backend_down
        s.faults.mode = body.mode
        emit(session_id, "fault_injection", ok=body.backend_down, mode=body.mode, detail={"backend_down": body.backend_down})
        return {"ok": True, "state": snapshot(s)}

    @app.get("/api/sessions/{session_id}/state")
    async def state(session_id: str) -> dict:
        return {"state": snapshot(peek(session_id))}

    @app.get("/api/sessions/{session_id}/trace")
    async def trace(session_id: str, after: Annotated[int, Query(ge=0)] = 0) -> dict:
        """The call's timeline, masked for display. `after` is the last seq the page already has."""
        return peek(session_id).trace.timeline(after)

    @app.get("/api/sessions/{session_id}/summary")
    async def summary(session_id: str) -> dict:
        return peek(session_id).summary()

    @app.post("/api/sessions/{session_id}/end")
    async def end(session_id: str) -> dict:
        """The caller hung up. Safe to repeat, and after the agent has ended the call."""
        s = get(session_id)
        s.hang_up()
        return s.summary()

    @app.post("/api/reset")
    async def reset(request: Request) -> dict:
        """Back to the seed data. In the public demo: the visitor's own data only."""
        if public:
            if visitor := guests.find(request.cookies.get(visitors.COOKIE)):
                for sid in [k for k, s in sessions.items() if s.visitor is visitor]:
                    forget(sid).engine.hang_up()
                guests.reset(visitor)
            return {"ok": True}
        if not settings.enable_admin:
            raise HTTPException(403, "Admin endpoints are disabled.")
        ref = seed_database(settings.db_path)
        for sid in list(sessions):
            forget(sid)
        return {"ok": True, "reference_date": ref.isoformat()}

    if settings.phone and public and deepgram:
        from clinic_agent.phone.routes import Switchboard  # only here: the website doesn't need Twilio's package

        def open_clinic(path: Path) -> ClinicClient:
            transport = httpx.ASGITransport(app=visitors.with_database(backend, path))
            return ClinicClient(
                httpx.AsyncClient(transport=transport, base_url="http://clinic.local", timeout=BACKEND_TIMEOUT_S),
                timeout_s=BACKEND_TIMEOUT_S,
            )

        def answer(path: Path) -> CallSession:
            return CallSession(provider_factory(), open_clinic(path), faq, clock,
                               budget=budget, deepgram=deepgram.for_phone(), screen=False,
                               greeting=PUBLIC_GREETING if settings.phone.public_number else None)

        phone = Switchboard(settings.phone, budget, seed_database, answer, settings.db_path.parent / "phone-calls")
        app.include_router(phone.router)

    @app.get("/healthz")
    async def healthz() -> dict:
        return {"ok": True}

    return app
