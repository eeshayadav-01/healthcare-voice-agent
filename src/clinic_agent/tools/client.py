"""Async HTTP client for the clinic backend.

The agent always talks to the backend through this client, never through
the database, mirroring a real integration with a practice-management
system. For tests and evals, `ClinicClient.in_process(app)` routes the same
HTTP requests to the FastAPI app in-memory (no server process needed).

Every failure, whether network error, timeout, malformed response or backend
error, comes back as a BackendResult with a code. Nothing is raised to the
conversation layer, so a failed call can never be mistaken for success.

A failure also says whether the request may have been written (CP7):
`outcome_unknown` is False only when it certainly wasn't (the connection
was never made, or the backend answered with an error, which rolls its
transaction back). A timeout or a lost or unreadable response is unknown.

The timeout is enforced here, around the whole request, as well as by
httpx: httpx's own timeouts are applied by its network layer, so the
in-process ASGI transport ignores them (PR #1 review, finding 7).
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import date

import httpx

from clinic_agent.backend.models import ErrorCode


@dataclass(frozen=True)
class BackendResult:
    ok: bool
    data: dict = field(default_factory=dict)
    code: str | None = None
    message: str = ""
    retryable: bool = False
    details: dict = field(default_factory=dict)
    outcome_unknown: bool = False  # failures only: the request may have been written

    @classmethod
    def failure(cls, message: str, *, retryable: bool = True, outcome_unknown: bool = False) -> BackendResult:
        return cls(
            ok=False, code=ErrorCode.BACKEND_FAILURE.value, message=message, retryable=retryable,
            outcome_unknown=outcome_unknown,
        )


HEALTH_TIMEOUT_S = 2.0  # shorter than a real request: the caller is waiting

# The request certainly never reached the backend.
_NOT_SENT = (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)


class ClinicClient:
    def __init__(self, http: httpx.AsyncClient, timeout_s: float = 5.0) -> None:
        self.http = http
        self.timeout_s = timeout_s

    @classmethod
    def for_url(cls, base_url: str, timeout: float = 5.0) -> ClinicClient:
        return cls(httpx.AsyncClient(base_url=base_url, timeout=timeout), timeout_s=timeout)

    @classmethod
    def in_process(cls, app, timeout: float = 5.0) -> ClinicClient:
        transport = httpx.ASGITransport(app=app)
        return cls(httpx.AsyncClient(transport=transport, base_url="http://clinic.local", timeout=timeout), timeout_s=timeout)

    async def aclose(self) -> None:
        await self.http.aclose()

    async def _request(self, method: str, path: str, **kwargs) -> BackendResult:
        try:
            async with asyncio.timeout(self.timeout_s):
                resp = await self.http.request(method, path, **kwargs)
        except _NOT_SENT as exc:
            return BackendResult.failure(f"Backend unreachable: {type(exc).__name__}.")
        except (httpx.TimeoutException, TimeoutError):
            # For a mutation, a timeout is ambiguous: it may have committed.
            # Retrying with the same idempotency key resolves the ambiguity.
            return BackendResult.failure("Backend request timed out.", outcome_unknown=True)
        except httpx.HTTPError as exc:
            return BackendResult.failure(f"Backend connection failed: {type(exc).__name__}.", outcome_unknown=True)
        try:
            body = resp.json()
        except ValueError:
            return BackendResult.failure(f"Malformed backend response (HTTP {resp.status_code}).", outcome_unknown=True)
        if isinstance(body, dict) and body.get("ok") is True and isinstance(body.get("data"), dict):
            return BackendResult(ok=True, data=body["data"])
        err = body.get("error") if isinstance(body, dict) else None
        if isinstance(err, dict) and "code" in err:
            return BackendResult(
                ok=False,
                code=err["code"],
                message=err.get("message", ""),
                retryable=bool(err.get("retryable", False)),
                details=err.get("details", {}),
            )
        return BackendResult.failure(f"Malformed backend response (HTTP {resp.status_code}).", outcome_unknown=True)

    async def is_up(self) -> bool:
        """Is the clinic system answering at all? (read-only)"""
        try:
            async with asyncio.timeout(HEALTH_TIMEOUT_S):
                return (await self._request("GET", "/health")).ok
        except TimeoutError:
            return False

    # Read operations
    async def verify_patient(self, full_name: str, dob: date) -> BackendResult:
        return await self._request("POST", "/patients/verify", json={"full_name": full_name, "dob": dob.isoformat()})

    async def list_appointments(self, patient_id: int) -> BackendResult:
        return await self._request("GET", f"/patients/{patient_id}/appointments")

    async def get_appointment(self, patient_id: int, appointment_id: int) -> BackendResult:
        return await self._request("GET", f"/patients/{patient_id}/appointments/{appointment_id}")

    async def list_providers(self) -> BackendResult:
        return await self._request("GET", "/providers")

    async def resolve_provider(self, query: str) -> BackendResult:
        return await self._request("GET", "/providers/resolve", params={"query": query})

    async def find_slots(
        self,
        *,
        start_date: date,
        end_date: date,
        provider_id: int | None = None,
        part_of_day: str = "any",
        limit: int = 5,
        earliest_time: str | None = None,
    ) -> BackendResult:
        params: dict = {
            "start_date": start_date.isoformat(),
            "end_date": end_date.isoformat(),
            "part_of_day": part_of_day,
            "limit": limit,
        }
        if provider_id is not None:
            params["provider_id"] = provider_id
        if earliest_time is not None:
            params["earliest_time"] = earliest_time
        return await self._request("GET", "/slots", params=params)

    async def get_slot(self, slot_id: int) -> BackendResult:
        return await self._request("GET", f"/slots/{slot_id}")

    async def get_operation(self, idempotency_key: str, patient_id: int) -> BackendResult:
        """Did the mutation with this idempotency key commit? (read-only)"""
        return await self._request("GET", f"/operations/{idempotency_key}", params={"patient_id": patient_id})

    # Mutations (all carry an idempotency key)
    async def register_patient(
        self, first_name: str, last_name: str, dob: date, phone: str, *, idempotency_key: str
    ) -> BackendResult:
        body = {"first_name": first_name, "last_name": last_name, "dob": dob.isoformat(), "phone": phone}
        return await self._request("POST", "/patients", json=body, headers={"Idempotency-Key": idempotency_key})

    async def book(self, *, patient_id: int, slot_id: int, visit_type: str, idempotency_key: str) -> BackendResult:
        return await self._request(
            "POST",
            "/appointments",
            json={"patient_id": patient_id, "slot_id": slot_id, "visit_type": visit_type},
            headers={"Idempotency-Key": idempotency_key},
        )

    async def reschedule(
        self, *, patient_id: int, appointment_id: int, new_slot_id: int, idempotency_key: str
    ) -> BackendResult:
        return await self._request(
            "POST",
            f"/appointments/{appointment_id}/reschedule",
            json={"patient_id": patient_id, "new_slot_id": new_slot_id},
            headers={"Idempotency-Key": idempotency_key},
        )

    async def cancel(self, *, patient_id: int, appointment_id: int, idempotency_key: str) -> BackendResult:
        return await self._request(
            "POST",
            f"/appointments/{appointment_id}/cancel",
            json={"patient_id": patient_id},
            headers={"Idempotency-Key": idempotency_key},
        )

    async def record_handoff(self, *, session_id: str, reason: str, summary: dict) -> BackendResult:
        return await self._request(
            "POST", "/handoffs", json={"session_id": session_id, "reason": reason, "summary": summary}
        )
