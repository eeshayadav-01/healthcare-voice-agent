"""Error codes and request models shared by the backend service and API."""

from __future__ import annotations

from datetime import date
from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

VisitType = Literal["new_patient", "follow_up", "annual_physical", "sick_visit"]
PartOfDay = Literal["morning", "afternoon", "any"]
CLOCK_TIME = r"^([01]\d|2[0-3]):[0-5]\d$"  # "16:00"


class ErrorCode(StrEnum):
    PATIENT_NOT_FOUND = "PATIENT_NOT_FOUND"
    IDENTITY_VERIFICATION_FAILED = "IDENTITY_VERIFICATION_FAILED"
    AMBIGUOUS_IDENTITY = "AMBIGUOUS_IDENTITY"  # several records share this name and DOB
    MAX_ATTEMPTS_EXCEEDED = "MAX_ATTEMPTS_EXCEEDED"
    NOT_VERIFIED = "NOT_VERIFIED"
    PROVIDER_NOT_FOUND = "PROVIDER_NOT_FOUND"
    AMBIGUOUS_PROVIDER = "AMBIGUOUS_PROVIDER"
    APPOINTMENT_NOT_FOUND = "APPOINTMENT_NOT_FOUND"
    UNAUTHORIZED_APPOINTMENT_ACCESS = "UNAUTHORIZED_APPOINTMENT_ACCESS"
    SLOT_UNAVAILABLE = "SLOT_UNAVAILABLE"
    SLOT_ALREADY_TAKEN = "SLOT_ALREADY_TAKEN"
    CONFIRMATION_REQUIRED = "CONFIRMATION_REQUIRED"
    STALE_CONFIRMATION = "STALE_CONFIRMATION"
    DUPLICATE_OPERATION = "DUPLICATE_OPERATION"
    IDEMPOTENCY_CONFLICT = "IDEMPOTENCY_CONFLICT"
    VALIDATION_ERROR = "VALIDATION_ERROR"
    BACKEND_FAILURE = "BACKEND_FAILURE"
    EMERGENCY_ACTIVE = "EMERGENCY_ACTIVE"  # conversation-level only (executor); the backend never raises it
    SPELLING_REQUIRED = "SPELLING_REQUIRED"  # executor only: the caller hasn't spelled the names (CP8)
    REGISTRATION_LIMIT = "REGISTRATION_LIMIT"  # executor only: one registration per call (CP8)


HTTP_STATUS: dict[ErrorCode, int] = {
    ErrorCode.PATIENT_NOT_FOUND: 404,
    ErrorCode.IDENTITY_VERIFICATION_FAILED: 401,
    ErrorCode.AMBIGUOUS_IDENTITY: 409,
    ErrorCode.PROVIDER_NOT_FOUND: 404,
    ErrorCode.AMBIGUOUS_PROVIDER: 409,
    ErrorCode.APPOINTMENT_NOT_FOUND: 404,
    ErrorCode.UNAUTHORIZED_APPOINTMENT_ACCESS: 403,
    ErrorCode.SLOT_UNAVAILABLE: 409,
    ErrorCode.SLOT_ALREADY_TAKEN: 409,
    ErrorCode.IDEMPOTENCY_CONFLICT: 409,
    ErrorCode.VALIDATION_ERROR: 422,
    ErrorCode.BACKEND_FAILURE: 500,
}


class ClinicError(Exception):
    def __init__(self, code: ErrorCode, message: str, *, retryable: bool = False, details: dict | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.retryable = retryable
        self.details = details or {}

    def to_dict(self) -> dict:
        error = {"code": self.code.value, "message": self.message, "retryable": self.retryable}
        if self.details:
            error["details"] = self.details
        return error


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class VerifyRequest(_Strict):
    full_name: str = Field(min_length=3, max_length=100)
    dob: date


class RegisterRequest(_Strict):
    first_name: str = Field(min_length=1, max_length=50)
    last_name: str = Field(min_length=1, max_length=50)
    dob: date
    phone: str = Field(pattern=r"^[0-9()+\-. ]{7,20}$")


class BookRequest(_Strict):
    patient_id: int
    slot_id: int
    visit_type: VisitType


class RescheduleRequest(_Strict):
    patient_id: int
    new_slot_id: int


class CancelRequest(_Strict):
    patient_id: int


class HandoffRequest(_Strict):
    session_id: str = Field(min_length=1, max_length=100)
    reason: str = Field(min_length=1, max_length=100)
    summary: dict
