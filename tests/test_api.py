"""HTTP contract: envelope shape, status codes, validation, unexpected errors."""

import pytest

from clinic_agent.backend.service import ClinicService

from .conftest import REF_DATE, SEARCH_END

pytestmark = pytest.mark.anyio


async def test_success_envelope(http):
    resp = await http.get("/health")
    assert resp.status_code == 200
    assert resp.json() == {"ok": True, "data": {"status": "up"}}


async def test_error_envelope_and_status(http):
    resp = await http.post("/patients/verify", json={"full_name": "Maria Garcia", "dob": "1985-03-15"})
    assert resp.status_code == 401
    body = resp.json()
    assert body["ok"] is False
    assert body["error"]["code"] == "IDENTITY_VERIFICATION_FAILED"
    assert body["error"]["retryable"] is False


@pytest.mark.parametrize(
    ("method", "path", "kwargs"),
    [
        ("POST", "/patients/verify", {"json": {"full_name": "Maria Garcia", "dob": "not-a-date"}}),
        ("POST", "/patients/verify", {"json": {"full_name": "Maria Garcia", "dob": "1985-03-14", "extra": 1}}),
        ("POST", "/appointments", {"json": {"patient_id": 1, "slot_id": 1, "visit_type": "follow_up"}}),  # no key
        ("POST", "/appointments", {"json": {"patient_id": 1, "slot_id": 1, "visit_type": "surgery"}, "headers": {"Idempotency-Key": "abcdefgh"}}),
        ("GET", "/slots", {"params": {"start_date": "2027-01-04"}}),  # missing end_date
    ],
)
async def test_validation_errors_use_envelope(http, method, path, kwargs):
    resp = await http.request(method, path, **kwargs)
    assert resp.status_code == 422
    assert resp.json()["error"]["code"] == "VALIDATION_ERROR"


async def test_unauthorized_appointment_access_is_403(http):
    resp = await http.post("/appointments/1/cancel", json={"patient_id": 2}, headers={"Idempotency-Key": "key-api-001"})
    assert resp.status_code == 403
    assert resp.json()["error"]["code"] == "UNAUTHORIZED_APPOINTMENT_ACCESS"


async def test_book_through_api_is_idempotent(http):
    slots = (await http.get("/slots", params={"start_date": str(REF_DATE), "end_date": str(SEARCH_END)})).json()["data"]["slots"]
    body = {"patient_id": 10, "slot_id": slots[0]["slot_id"], "visit_type": "follow_up"}
    first = await http.post("/appointments", json=body, headers={"Idempotency-Key": "key-api-002"})
    second = await http.post("/appointments", json=body, headers={"Idempotency-Key": "key-api-002"})
    assert first.status_code == second.status_code == 200
    assert first.json()["data"]["appointment"] == second.json()["data"]["appointment"]
    assert second.json()["data"]["replayed"] is True


async def test_unexpected_exception_becomes_retryable_backend_failure(http, monkeypatch):
    def boom(self):
        raise RuntimeError("simulated crash")

    monkeypatch.setattr(ClinicService, "list_providers", boom)
    resp = await http.get("/providers")
    assert resp.status_code == 500
    assert resp.json()["error"] == {"code": "BACKEND_FAILURE", "message": "Backend error. Please retry.", "retryable": True}


async def test_admin_reset_restores_seed(http):
    await http.post("/appointments/1/cancel", json={"patient_id": 1}, headers={"Idempotency-Key": "key-api-003"})
    reset = await http.post("/admin/reset", params={"reference_date": str(REF_DATE)})
    assert reset.json()["data"]["reference_date"] == str(REF_DATE)
    appts = (await http.get("/patients/1/appointments")).json()["data"]["appointments"]
    assert [a["appointment_id"] for a in appts] == [1]
