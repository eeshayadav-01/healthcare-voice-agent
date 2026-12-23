"""HTTP API for the mock clinic backend: a thin layer over ClinicService.

Every response uses one envelope:
    {"ok": true,  "data": {...}}
    {"ok": false, "error": {"code": "...", "message": "...", "retryable": bool}}

Run:  uv run uvicorn --factory clinic_agent.backend.api:create_app --port 8000
"""

from __future__ import annotations

import logging
from collections.abc import Iterator
from datetime import date
from typing import Annotated

from fastapi import Depends, FastAPI, Header, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from clinic_agent.backend import models as m
from clinic_agent.backend.db import connect, init_schema
from clinic_agent.backend.seed import extend_expired_schedule, reset_database
from clinic_agent.backend.service import ClinicService
from clinic_agent.clock import Clock, SystemClock, clinic_today
from clinic_agent.config import Settings, load_settings

log = logging.getLogger("clinic.backend")

IdempotencyKey = Annotated[str, Header(alias="Idempotency-Key", min_length=8, max_length=100)]


def ok(data: object) -> dict:
    return {"ok": True, "data": data}


def error_response(err: m.ClinicError) -> JSONResponse:
    return JSONResponse(status_code=m.HTTP_STATUS.get(err.code, 400), content={"ok": False, "error": err.to_dict()})


def get_service(request: Request) -> Iterator[ClinicService]:
    """One SQLite connection per request; closed when the request finishes."""
    # The public demo gives each visitor a database of their own (web/visitors.py).
    conn = connect(request.scope.get("clinic_db") or request.app.state.db_path)
    try:
        yield ClinicService(conn, request.app.state.clock)
    finally:
        conn.close()


# Must live at module level: with postponed annotations FastAPI resolves this
# name from module globals; a local alias silently degrades to a query param.
Svc = Annotated[ClinicService, Depends(get_service)]


def create_app(settings: Settings | None = None, clock: Clock | None = None) -> FastAPI:
    settings = settings or load_settings()
    clock = clock or SystemClock()

    settings.db_path.parent.mkdir(parents=True, exist_ok=True)
    bootstrap = connect(settings.db_path)
    init_schema(bootstrap)
    if bootstrap.execute("SELECT COUNT(*) FROM providers").fetchone()[0] == 0:
        reset_database(bootstrap, settings.reference_date or clinic_today(clock))
    elif settings.reference_date is None and extend_expired_schedule(bootstrap, clock.now()):
        log.warning("The demo schedule had run out: added new openings and appointments from today.")
    bootstrap.close()

    app = FastAPI(title="Sunrise Family Clinic mock backend")
    app.state.db_path = settings.db_path
    app.state.clock = clock

    @app.exception_handler(m.ClinicError)
    async def clinic_error(_: Request, exc: m.ClinicError) -> JSONResponse:
        return error_response(exc)

    @app.exception_handler(RequestValidationError)
    async def validation_error(_: Request, exc: RequestValidationError) -> JSONResponse:
        details = [{"loc": list(e["loc"]), "msg": e["msg"]} for e in exc.errors()]
        return error_response(m.ClinicError(m.ErrorCode.VALIDATION_ERROR, "Invalid request.", details={"errors": details}))

    @app.middleware("http")
    async def unexpected_errors(request: Request, call_next):
        # Anything unanticipated (including SQLite "database is locked") becomes
        # a retryable BACKEND_FAILURE rather than a bare 500 or a leaked trace.
        try:
            return await call_next(request)
        except Exception:
            log.exception("Unhandled backend error on %s %s", request.method, request.url.path)
            return error_response(
                m.ClinicError(m.ErrorCode.BACKEND_FAILURE, "Backend error. Please retry.", retryable=True)
            )

    @app.get("/health")
    def health() -> dict:
        return ok({"status": "up"})

    @app.post("/patients/verify")
    def verify(body: m.VerifyRequest, svc: Svc) -> dict:
        return ok(svc.verify_patient(body.full_name, body.dob))

    @app.post("/patients")
    def register(body: m.RegisterRequest, svc: Svc, key: IdempotencyKey) -> dict:
        return ok(svc.register_patient(body.first_name, body.last_name, body.dob, body.phone, idempotency_key=key))

    @app.get("/patients/{patient_id}/appointments")
    def list_appointments(patient_id: int, svc: Svc) -> dict:
        return ok({"appointments": svc.list_appointments(patient_id)})

    @app.get("/patients/{patient_id}/appointments/{appointment_id}")
    def get_appointment(patient_id: int, appointment_id: int, svc: Svc) -> dict:
        return ok(svc.get_appointment(patient_id, appointment_id))

    @app.get("/providers")
    def providers(svc: Svc) -> dict:
        return ok({"providers": svc.list_providers()})

    @app.get("/providers/resolve")
    def resolve_provider(svc: Svc, query: Annotated[str, Query(min_length=1, max_length=100)]) -> dict:
        return ok(svc.resolve_provider(query))

    @app.get("/slots")
    def find_slots(
        svc: Svc,
        start_date: date,
        end_date: date,
        provider_id: int | None = None,
        part_of_day: m.PartOfDay = "any",
        limit: Annotated[int, Query(ge=1, le=20)] = 5,
        earliest_time: Annotated[str | None, Query(pattern=m.CLOCK_TIME)] = None,
    ) -> dict:
        return ok(
            svc.find_slots(
                start_date=start_date, end_date=end_date, provider_id=provider_id, part_of_day=part_of_day, limit=limit,
                earliest_time=earliest_time,
            )
        )

    @app.get("/slots/{slot_id}")
    def get_slot(slot_id: int, svc: Svc) -> dict:
        return ok(svc.get_slot(slot_id))

    @app.get("/operations/{idempotency_key}")
    def operation(idempotency_key: str, patient_id: int, svc: Svc) -> dict:
        return ok(svc.get_operation(idempotency_key, patient_id))

    @app.post("/appointments")
    def book(body: m.BookRequest, svc: Svc, key: IdempotencyKey) -> dict:
        return ok(svc.book(patient_id=body.patient_id, slot_id=body.slot_id, visit_type=body.visit_type, idempotency_key=key))

    @app.post("/appointments/{appointment_id}/reschedule")
    def reschedule(appointment_id: int, body: m.RescheduleRequest, svc: Svc, key: IdempotencyKey) -> dict:
        return ok(
            svc.reschedule(
                patient_id=body.patient_id, appointment_id=appointment_id, new_slot_id=body.new_slot_id, idempotency_key=key
            )
        )

    @app.post("/appointments/{appointment_id}/cancel")
    def cancel(appointment_id: int, body: m.CancelRequest, svc: Svc, key: IdempotencyKey) -> dict:
        return ok(svc.cancel(patient_id=body.patient_id, appointment_id=appointment_id, idempotency_key=key))

    @app.post("/handoffs")
    def handoff(body: m.HandoffRequest, svc: Svc) -> dict:
        return ok(svc.record_handoff(session_id=body.session_id, reason=body.reason, summary=body.summary))

    if settings.enable_admin:

        @app.post("/admin/reset")
        def admin_reset(svc: Svc, reference_date: date | None = None) -> dict:
            ref = reference_date or settings.reference_date or clinic_today(clock)
            reset_database(svc.conn, ref)
            return ok({"reference_date": ref.isoformat()})

    return app
