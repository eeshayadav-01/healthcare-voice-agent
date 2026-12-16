"""Session-aware tool layer between the LLM and the clinic backend.

Every LLM tool call goes through `ToolExecutor.execute`, which:
  1. validates arguments against a strict schema (unknown fields rejected, so
     the LLM cannot smuggle in a patient_id);
  2. checks conversation authorization in SessionState (verified identity,
     pending operation, confirmation);
  3. injects trusted values (patient_id, idempotency key) from the session;
  4. returns a compact, LLM-facing dict, never raw backend rows, and never
     more patient data than the conversation needs.

Changes are two-phase: book/reschedule/cancel, and the identity checks
verify/register, only *propose*. The engine speaks a read-back built from the
validated details; `confirm_operation` carries the proposal out only in the
caller's next turn, after the transport reported that read-back as fully
delivered and the caller's words were a strict yes (SessionState.begin_turn,
fed by the engine from the transcript, never from LLM arguments).

Since CP7:
  * a handoff to staff is recorded only if the caller asked for a person
    (their own words, this turn or the last) or said yes to the app's offer;
  * `report_emergency` lets the model lock scheduling like the keyword check;
  * a failed commit is retried once here, with the same idempotency key, and
    then kept as `unresolved`. A retry the caller asks for later re-proposes:
    it first checks whether an outcome-unknown attempt committed, rechecks
    availability, needs a fresh read-back and yes, and reuses the key.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from datetime import date
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from clinic_agent.agent.state import PendingOperation, SessionState
from clinic_agent.backend.models import ErrorCode, PartOfDay, VisitType
from clinic_agent.clock import Clock, clinic_today
from clinic_agent.tools.client import BackendResult, ClinicClient
from clinic_agent.tools.faq import FaqKnowledgeBase

MAX_VERIFY_ATTEMPTS = 2
VERIFY_STEP = "verify_identity"
RETRY_DELAY_S = 0.5  # pause before the one automatic retry of a failed commit

VISIT_LABELS = {
    "new_patient": "new patient visit",
    "follow_up": "follow-up visit",
    "annual_physical": "annual physical",
    "sick_visit": "sick visit",
}

TransferReason = Literal[
    "caller_requested", "out_of_scope", "repeated_failure", "cannot_complete_safely", "unanswered_question"
]


# ---------------------------------------------------------------- tool inputs


class _Input(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


def _dob_not_future(v: date) -> date:
    if v > date.today():
        raise ValueError("date_of_birth is in the future")
    return v


class VerifyPatientInput(_Input):
    full_name: str = Field(min_length=3, max_length=100)
    date_of_birth: date
    check_dob = field_validator("date_of_birth")(_dob_not_future)


class RegisterPatientInput(_Input):
    first_name: str = Field(min_length=1, max_length=50)
    last_name: str = Field(min_length=1, max_length=50)
    date_of_birth: date
    phone: str = Field(pattern=r"^[0-9()+\-. ]{7,20}$")
    check_dob = field_validator("date_of_birth")(_dob_not_future)


class GetAppointmentsInput(_Input):
    pass


class FindSlotsInput(_Input):
    visit_type: VisitType
    start_date: date
    end_date: date
    provider: str | None = Field(default=None, max_length=100)
    part_of_day: PartOfDay = "any"


class BookInput(_Input):
    slot_id: int
    visit_type: VisitType


class RescheduleInput(_Input):
    appointment_id: int
    new_slot_id: int


class CancelInput(_Input):
    appointment_id: int


class ConfirmInput(_Input):
    operation_id: str = Field(min_length=1, max_length=64)


class ListProvidersInput(_Input):
    pass


class FaqInput(_Input):
    question: str = Field(min_length=1, max_length=500)


class ReportEmergencyInput(_Input):
    category: Literal["medical", "crisis"]


class TransferInput(_Input):
    reason: TransferReason
    caller_intent: str = Field(min_length=1, max_length=300)
    steps_attempted: list[str] = Field(default_factory=list, max_length=20)
    outstanding_issue: str = Field(min_length=1, max_length=500)


# ------------------------------------------------------------------- helpers


def error(code: ErrorCode | str, message: str, **extra: object) -> dict:
    return {"ok": False, "error": {"code": str(code), "message": message}, **extra}


def from_backend(res: BackendResult, message: str | None = None) -> dict:
    """Pass a backend error to the LLM without leaking backend details."""
    return error(res.code or ErrorCode.BACKEND_FAILURE, message or res.message, retryable=res.retryable)


def _appointment_view(a: dict) -> dict:
    """What the LLM may see about an appointment (no patient_id)."""
    return {
        "appointment_id": a["appointment_id"],
        "provider": a["provider"],
        "visit_type": a["visit_type"],
        "when": a["spoken"],
        "start_local": a["start_local"],
    }


def _slot_view(s: dict) -> dict:
    return {"slot_id": s["slot_id"], "provider": s["provider"], "when": s["spoken"], "start_local": s["start_local"]}


OUTAGE_STEP = "backend"
OUTAGE_NOTE = (
    "The clinic system appears to be down (repeated failures). Do not call more tools now. Tell the caller "
    "plainly that the system is having problems, that nothing was changed, and suggest calling back later. "
    "Try again only if the caller asks."
)

NOT_VERIFIED = error(
    ErrorCode.NOT_VERIFIED,
    "The caller's identity is not verified. Collect their full name and date of birth, read them back, then call verify_patient.",
)

EMERGENCY_ACTIVE = error(
    ErrorCode.EMERGENCY_ACTIVE,
    "The caller described a possible emergency in this call, so appointments cannot be booked or changed now. "
    "Do not offer to. Tell them again to call 911 (or 988 for a mental health crisis), and offer to have "
    "front desk staff follow up later.",
)

# Commit failures (CP7). The executor has already retried once by itself.
NOT_CHANGED = (
    "The clinic system did not respond (tried twice), so the change was not made. Nothing was changed. "
    "Do not tell the caller it succeeded. Tell them plainly. Do not retry now; if the caller asks you to try "
    "again later in the call, propose the same change again."
)
OUTCOME_UNKNOWN = (
    "The clinic system did not confirm the change (tried twice), and it may or may not have been made. "
    "Do not tell the caller it succeeded, and do not say nothing changed: say you couldn't confirm it. "
    "Do not retry now; if the caller asks you to try again later in the call, propose the same change again "
    "and the system will first check whether it went through."
)
RETRY_LATER = (
    "This change was already tried twice and the system did not confirm it. Do not retry it in this turn. "
    "If the caller asks to try again, propose the same change again."
)
ALREADY_COMPLETED = (
    "The earlier attempt did go through, so nothing new was proposed and the caller does not need to confirm. "
    "Tell the caller it is done. If they also want a different change, call the tool again."
)
STILL_UNKNOWN = (
    "The clinic system still can't confirm whether the earlier change went through, so nothing new can be "
    "proposed yet. Tell the caller plainly; do not say it succeeded or that nothing changed."
)

HANDOFF_OFFER = (
    "I can pass your request to our front desk staff so they can follow up with you. "
    "That will end this call. Would you like me to do that?"
)

# A handoff offer ends the turn with app-written text, so anything the model
# would have said first is dropped (CP7 live check, call 3: the caller heard
# the offer but not that verification had failed). The offer therefore starts
# with these sentences, chosen from tool results of the same turn.
CHANGE_LABELS = {"book": "booking", "reschedule": "change to your appointment", "cancel": "cancellation"}
SAY_NOT_VERIFIED = "I wasn't able to verify your identity with those details."
SAY_EMERGENCY = {
    "medical": "I can't book or change appointments on this call. If this is an emergency, please call 911 now.",
    "crisis": (
        "I can't book or change appointments on this call. Please call or text 988, "
        "or call 911 if you are in immediate danger."
    ),
}
SAY_SYSTEM_DOWN = "Our clinic system isn't responding right now."
SAY_NOT_MADE = SAY_SYSTEM_DOWN + " Your {label} was not made."
SAY_UNKNOWN = SAY_SYSTEM_DOWN + " I couldn't confirm whether your {label} went through."
SAY_NO_ANSWER = "I don't have that information."


def describe_outcome(outcome: dict) -> str:
    if "booked" in outcome:
        a = outcome["booked"]
        return f"Your appointment with {a['provider']} on {a['when']} is booked."
    if "rescheduled_to" in outcome:
        a = outcome["rescheduled_to"]
        return f"Your appointment has been moved to {a['when']} with {a['provider']}."
    a = outcome["cancelled"]
    return f"Your appointment with {a['provider']} on {a['when']} has been cancelled."

AWAITING_INSTRUCTION = (
    "The system itself has read this back to the caller and asked them to confirm; do not repeat it. "
    "Call confirm_operation with this operation_id only if the caller's next message is a clear yes. "
    "Otherwise the request is cancelled automatically: respond to what they said."
)

LOCKED_OUT = error(
    ErrorCode.MAX_ATTEMPTS_EXCEEDED,
    "Identity could not be verified after two attempts, so verifying or registering is not possible in this call. "
    "Do not try again; offer to pass the caller's request to staff.",
)


def _with_article(label: str) -> str:
    return f"{'an' if label[0] in 'aeiou' else 'a'} {label}"


def _spoken_date(d: date) -> str:
    return f"{d:%B} {d.day}, {d.year}"


class ToolExecutor:
    def __init__(self, client: ClinicClient, state: SessionState, faq: FaqKnowledgeBase, clock: Clock) -> None:
        self.client = client
        self.state = state
        self.faq = faq
        self.clock = clock
        self._tools: dict[str, tuple[type[_Input], Callable[..., Awaitable[dict]]]] = {
            "verify_patient": (VerifyPatientInput, self._verify_patient),
            "register_patient": (RegisterPatientInput, self._register_patient),
            "get_appointments": (GetAppointmentsInput, self._get_appointments),
            "find_slots": (FindSlotsInput, self._find_slots),
            "book_appointment": (BookInput, self._book),
            "reschedule_appointment": (RescheduleInput, self._reschedule),
            "cancel_appointment": (CancelInput, self._cancel),
            "confirm_operation": (ConfirmInput, self._confirm),
            "list_providers": (ListProvidersInput, self._list_providers),
            "lookup_faq": (FaqInput, self._lookup_faq),
            "transfer_to_staff": (TransferInput, self._transfer),
            "report_emergency": (ReportEmergencyInput, self._report_emergency),
        }
        self.retry_delay_s = RETRY_DELAY_S

    @property
    def tool_names(self) -> list[str]:
        return list(self._tools)

    async def execute(self, name: str, args: dict) -> dict:
        if name not in self._tools:
            return error(ErrorCode.VALIDATION_ERROR, f"Unknown tool: {name}")
        model, handler = self._tools[name]
        try:
            parsed = model.model_validate(args or {})
        except ValidationError as exc:
            problems = "; ".join(f"{'.'.join(map(str, e['loc'])) or 'input'}: {e['msg']}" for e in exc.errors())
            result = error(ErrorCode.VALIDATION_ERROR, f"Invalid arguments: {problems}")
        else:
            result = await handler(parsed)
        result = self._track_outage(name, result)
        self._note_for_caller(name, result)
        self.state.log("tool_result", tool=name, ok=result.get("ok"), code=(result.get("error") or {}).get("code"))
        return result

    def _track_outage(self, name: str, result: dict) -> dict:
        """After repeated backend failures, tell the model to stop retrying.

        Without this, the model retried every tool during an outage and kept
        the caller waiting for 10 s or more. confirm_operation keeps its own
        message: one retry there is safe (idempotency key) and can resolve a
        lost response.
        """
        err = result.get("error") or {}
        if err.get("code") != ErrorCode.BACKEND_FAILURE:
            if result.get("ok"):
                self.state.reset_failures(OUTAGE_STEP)
            return result
        if self.state.record_failure(OUTAGE_STEP) < 2 or name == "confirm_operation":
            return result
        err = {**err, "retryable": False, "message": err["message"] + " " + OUTAGE_NOTE}
        return {**result, "error": err}

    def _note_for_caller(self, name: str, result: dict) -> None:
        """Remember what the caller must hear if a handoff is offered later in this turn."""
        code = (result.get("error") or {}).get("code")
        state = self.state
        if code in (ErrorCode.IDENTITY_VERIFICATION_FAILED, ErrorCode.MAX_ATTEMPTS_EXCEEDED):
            state.note_for_caller(SAY_NOT_VERIFIED)
        elif code == ErrorCode.EMERGENCY_ACTIVE:
            state.note_for_caller(SAY_EMERGENCY.get(state.emergency_category or "medical", SAY_EMERGENCY["medical"]))
        elif code == ErrorCode.BACKEND_FAILURE:
            u = state.unresolved
            if u is not None and (u.outcome_unknown or name == "confirm_operation"):
                label = CHANGE_LABELS.get(u.kind, "change")
                state.note_for_caller((SAY_UNKNOWN if u.outcome_unknown else SAY_NOT_MADE).format(label=label))
            else:
                state.note_for_caller(SAY_SYSTEM_DOWN)
        elif result.get("status") in ("completed", "already_completed") and (
            {"booked", "rescheduled_to", "cancelled"} & result.keys()
        ):
            state.note_for_caller(describe_outcome(result))
        elif name == "lookup_faq" and result.get("found") is False:
            state.note_for_caller(SAY_NO_ANSWER)

    # ------------------------------------------------------------ identity

    @property
    def _locked_out(self) -> bool:
        return self.state.failures[VERIFY_STEP] >= MAX_VERIFY_ATTEMPTS

    async def _verify_patient(self, inp: VerifyPatientInput) -> dict:
        """Phase 1: propose. The caller confirms the read-back before any lookup,
        so a misheard name or date costs no verification attempt."""
        if self._locked_out:
            return LOCKED_OUT
        op = PendingOperation(
            kind="verify",
            identity={"full_name": inp.full_name, "date_of_birth": inp.date_of_birth.isoformat()},
            read_back=(
                f"Just to confirm, I have your name as {inp.full_name}, and your date of birth as "
                f"{_spoken_date(inp.date_of_birth)}. Is that right?"
            ),
        )
        return self._awaiting(self.state.propose(op))

    async def _register_patient(self, inp: RegisterPatientInput) -> dict:
        # Registering verifies the caller, so it must not get round a lockout.
        if self._locked_out:
            return LOCKED_OUT
        op = PendingOperation(
            kind="register",
            identity={
                "first_name": inp.first_name,
                "last_name": inp.last_name,
                "date_of_birth": inp.date_of_birth.isoformat(),
                "phone": inp.phone,
            },
            read_back=(
                f"Just to confirm, I'll create a new patient record for {inp.first_name} {inp.last_name}, "
                f"born {_spoken_date(inp.date_of_birth)}, with the phone number {inp.phone}. Is that right?"
            ),
        )
        return self._awaiting(self.state.propose(op))

    async def _commit_verify(self, op: PendingOperation) -> dict:
        if self._locked_out:
            self.state.invalidate_pending("locked_out")
            return LOCKED_OUT
        ident = op.identity
        res = await self._send(
            lambda: self.client.verify_patient(ident["full_name"], date.fromisoformat(ident["date_of_birth"]))
        )
        if res.code == ErrorCode.BACKEND_FAILURE:
            self.state.invalidate_pending("backend_failure")
            return from_backend(
                res,
                "Verification is temporarily unavailable (tried twice), so nothing was checked. Do not retry now; "
                "if the caller asks to try again, call verify_patient again.",
            )
        self.state.take_pending()

        if res.ok and res.data["patient_id"] == self.state.verified_patient_id:
            return {"ok": True, "verified": True, "first_name": res.data["first_name"]}
        # Any attempt to verify as someone else ends the previous identity,
        # whether or not the new attempt succeeds.
        self.state.clear_identity("identity_changed")

        if res.ok:
            self.state.set_verified(res.data["patient_id"], res.data["first_name"])
            self.state.reset_failures(VERIFY_STEP)
            return {"ok": True, "verified": True, "first_name": res.data["first_name"]}
        if res.code == ErrorCode.AMBIGUOUS_IDENTITY:
            return error(
                ErrorCode.IDENTITY_VERIFICATION_FAILED,
                "This caller can't be verified automatically. Do not try again or explain why; "
                "offer to pass their request to staff.",
            )
        if res.code in (ErrorCode.PATIENT_NOT_FOUND, ErrorCode.IDENTITY_VERIFICATION_FAILED):
            # Collapse "no such patient" and "wrong DOB" so callers can't probe
            # which names exist in the practice.
            count = self.state.record_failure(VERIFY_STEP)
            message = "No patient record matches that name and date of birth."
            if res.details.get("near_match") and count < MAX_VERIFY_ATTEMPTS:
                message += (
                    " The name may have been misheard. Ask the caller to spell their first and last name"
                    " letter by letter, then call verify_patient once more with the spelling."
                )
            return error(
                ErrorCode.IDENTITY_VERIFICATION_FAILED,
                message,
                attempts_remaining=max(0, MAX_VERIFY_ATTEMPTS - count),
            )
        return from_backend(res)

    async def _commit_register(self, op: PendingOperation) -> dict:
        if self._locked_out:
            self.state.invalidate_pending("locked_out")
            return LOCKED_OUT
        ident = op.identity
        # Registration has no idempotency key, so it is resent only if the
        # first attempt certainly wasn't written (an unknown outcome is CP8).
        res = await self._send(
            lambda: self.client.register_patient(
                ident["first_name"], ident["last_name"], date.fromisoformat(ident["date_of_birth"]), ident["phone"]
            ),
            idempotent=False,
        )
        if res.code == ErrorCode.BACKEND_FAILURE:
            self.state.invalidate_pending("backend_failure")
            if res.outcome_unknown:
                message = ("The system did not confirm whether the record was created. Do not say it was or wasn't. "
                           "If the caller asks to try again, call register_patient again.")
            else:
                message = ("The record was not created: the system is not responding. Do not retry now; if the "
                           "caller asks to try again, call register_patient again.")
            return from_backend(res, message)
        self.state.take_pending()
        if not res.ok:
            if res.code == ErrorCode.PATIENT_ALREADY_EXISTS:
                return from_backend(res, "This caller already has a record. Verify their identity with verify_patient instead.")
            return from_backend(res)
        self.state.clear_identity("identity_changed")
        self.state.set_verified(res.data["patient_id"], res.data["first_name"])
        return {"ok": True, "registered": True, "verified": True, "first_name": res.data["first_name"]}

    # ------------------------------------------------------------- reading

    async def _get_appointments(self, _: GetAppointmentsInput) -> dict:
        if not self.state.is_verified:
            return NOT_VERIFIED
        res = await self.client.list_appointments(self.state.verified_patient_id)
        if not res.ok:
            return from_backend(res)
        return {"ok": True, "appointments": [_appointment_view(a) for a in res.data["appointments"]]}

    async def _find_slots(self, inp: FindSlotsInput) -> dict:
        provider_id = None
        provider_name = None
        if inp.provider:
            res = await self.client.resolve_provider(inp.provider)
            if not res.ok:
                return from_backend(res)
            status = res.data["status"]
            if status == "ambiguous":
                names = [c["name"] for c in res.data["candidates"]]
                return error(
                    ErrorCode.AMBIGUOUS_PROVIDER,
                    "The provider name is ambiguous or may have been misheard. Ask the caller which provider they mean.",
                    candidates=names,
                )
            if status == "not_found":
                return error(ErrorCode.PROVIDER_NOT_FOUND, "No provider by that name works at the clinic.")
            provider_id = res.data["provider"]["provider_id"]
            provider_name = res.data["provider"]["name"]

        if inp.end_date < clinic_today(self.clock):
            return error(ErrorCode.VALIDATION_ERROR, "That date range is in the past.")
        res = await self.client.find_slots(
            start_date=inp.start_date, end_date=inp.end_date, provider_id=provider_id, part_of_day=inp.part_of_day
        )
        if not res.ok:
            return from_backend(res)
        result = {
            "ok": True,
            "slots": [_slot_view(s) for s in res.data["slots"]],
            "total_available": res.data["total_available"],
        }
        if provider_name:
            result["provider"] = provider_name
        if not result["slots"]:
            result["message"] = "No availability matches. Offer different dates, times, or providers."
        return result

    # ----------------------------------------------- mutations: phase 1 (propose)

    async def _available_slot(self, slot_id: int) -> dict | BackendResult:
        res = await self.client.get_slot(slot_id)
        if not res.ok:
            return res
        availability = res.data["availability"]
        if availability == "taken":
            return BackendResult(ok=False, code=ErrorCode.SLOT_ALREADY_TAKEN.value, message="That time is already taken.")
        if availability != "available":
            return BackendResult(ok=False, code=ErrorCode.SLOT_UNAVAILABLE.value, message="That time is not available.")
        return res.data

    async def _owned_active_appointment(self, appointment_id: int) -> dict | BackendResult:
        res = await self.client.get_appointment(self.state.verified_patient_id, appointment_id)
        if not res.ok:
            if res.code == ErrorCode.UNAUTHORIZED_APPOINTMENT_ACCESS:
                self.state.log("unauthorized_access_attempt", appointment_id=appointment_id)
                return BackendResult(ok=False, code=res.code, message="That appointment is not on this caller's record.")
            return res
        if res.data["status"] != "booked":
            return BackendResult(ok=False, code=ErrorCode.APPOINTMENT_NOT_FOUND.value, message="That appointment is no longer active.")
        return res.data

    async def _settle_unresolved(self) -> dict | None:
        """Before proposing an appointment change, settle an earlier one whose outcome is unknown.

        Returns a reply for the model if that earlier change did commit (or if
        it still can't be checked); None if proposing may go ahead.
        """
        u = self.state.unresolved
        if u is None or not u.outcome_unknown:
            return None
        res = await self.client.get_operation(u.key, u.patient_id)
        if not res.ok:
            return from_backend(res, STILL_UNKNOWN)
        if not res.data.get("found"):
            # Not written. Proposing the same change again reuses the key, so
            # a first request still in flight could only replay.
            u.outcome_unknown = False
            self.state.log("unresolved_not_committed", operation_id=u.id)
            return None
        outcome = self._outcome_view(u, res.data["result"])
        self.state.resolve_unresolved(outcome)
        return {"ok": True, "status": "already_completed", **outcome, "message": ALREADY_COMPLETED}

    def _propose_change(self, op: PendingOperation) -> dict:
        u = self.state.unresolved
        if u is not None:
            if u.fingerprint == op.fingerprint:  # the caller asked to retry the same change
                op.idempotency_key = u.key
            self.state.drop_unresolved("retried" if op.idempotency_key else "superseded")
        return self._awaiting(self.state.propose(op))

    def _awaiting(self, op: PendingOperation) -> dict:
        return {
            "ok": True,
            "status": "awaiting_confirmation",
            "operation_id": op.id,
            "read_back": op.read_back,
            "instruction": AWAITING_INSTRUCTION,
        }

    async def _book(self, inp: BookInput) -> dict:
        if not self.state.is_verified:
            return NOT_VERIFIED
        if self.state.emergency_detected:
            return EMERGENCY_ACTIVE
        if (settled := await self._settle_unresolved()) is not None:
            return settled
        slot = await self._available_slot(inp.slot_id)
        if isinstance(slot, BackendResult):
            return from_backend(slot)
        op = PendingOperation(
            kind="book",
            patient_id=self.state.verified_patient_id,
            slot_id=inp.slot_id,
            visit_type=inp.visit_type,
            read_back=(
                f"To confirm, I'll book {_with_article(VISIT_LABELS[inp.visit_type])} with {slot['provider']} "
                f"on {slot['spoken']}. Shall I go ahead?"
            ),
        )
        return self._propose_change(op)

    async def _reschedule(self, inp: RescheduleInput) -> dict:
        if not self.state.is_verified:
            return NOT_VERIFIED
        if self.state.emergency_detected:
            return EMERGENCY_ACTIVE
        if (settled := await self._settle_unresolved()) is not None:
            return settled
        appt = await self._owned_active_appointment(inp.appointment_id)
        if isinstance(appt, BackendResult):
            return from_backend(appt)
        slot = await self._available_slot(inp.new_slot_id)
        if isinstance(slot, BackendResult):
            return from_backend(slot)
        op = PendingOperation(
            kind="reschedule",
            patient_id=self.state.verified_patient_id,
            appointment_id=inp.appointment_id,
            slot_id=inp.new_slot_id,
            read_back=(
                f"To confirm, I'll move your {VISIT_LABELS[appt['visit_type']]} with {appt['provider']} "
                f"on {appt['spoken']} to {slot['provider']} on {slot['spoken']}. Shall I go ahead?"
            ),
        )
        return self._propose_change(op)

    async def _cancel(self, inp: CancelInput) -> dict:
        if not self.state.is_verified:
            return NOT_VERIFIED
        if self.state.emergency_detected:
            return EMERGENCY_ACTIVE
        if (settled := await self._settle_unresolved()) is not None:
            return settled
        appt = await self._owned_active_appointment(inp.appointment_id)
        if isinstance(appt, BackendResult):
            return from_backend(appt)
        op = PendingOperation(
            kind="cancel",
            patient_id=self.state.verified_patient_id,
            appointment_id=inp.appointment_id,
            read_back=(
                f"To confirm, I'll cancel your {VISIT_LABELS[appt['visit_type']]} with {appt['provider']} "
                f"on {appt['spoken']}. Shall I go ahead?"
            ),
        )
        return self._propose_change(op)

    # ----------------------------------------------- mutations: phase 2 (commit)

    async def _confirm(self, inp: ConfirmInput) -> dict:
        state = self.state
        if inp.operation_id in state.completed:
            return error(
                ErrorCode.DUPLICATE_OPERATION,
                "This operation was already completed. Do not repeat it; tell the caller it is already done.",
                original_result=state.completed[inp.operation_id],
            )
        if state.unresolved is not None and state.unresolved.id == inp.operation_id:
            return error(ErrorCode.STALE_CONFIRMATION, RETRY_LATER)
        op = state.pending
        if op is None or op.id != inp.operation_id:
            return error(
                ErrorCode.STALE_CONFIRMATION,
                "That confirmation no longer matches a current request. Re-check the details with the caller.",
            )
        is_change = op.kind in ("book", "reschedule", "cancel")
        not_permitted = state.transferred or (
            is_change and (state.emergency_detected or op.patient_id != state.verified_patient_id)
        )
        if not_permitted:
            state.invalidate_pending("not_permitted")
            return error(ErrorCode.STALE_CONFIRMATION, "This request can no longer be completed in this conversation.")
        if not state.is_authorized(op):
            return error(
                ErrorCode.CONFIRMATION_REQUIRED,
                "The caller has not yet answered the read-back with a clear yes. Wait for their reply; "
                "do not call confirm_operation in the same turn as the proposal.",
            )
        if op.kind == "verify":
            return await self._commit_verify(op)
        if op.kind == "register":
            return await self._commit_register(op)
        if op.kind == "handoff":
            return await self._commit_handoff(op)

        # Marked before sending, so a turn cut short mid-request can say the
        # outcome is unknown rather than "not executed" (review finding 8).
        state.in_flight = op.id
        res = await self._send(lambda: self._commit(op))
        state.in_flight = None
        if res.ok:
            outcome = self._outcome_view(op, res.data)
            state.complete_pending(outcome)
            return {"ok": True, "status": "completed", **outcome}
        if res.code == ErrorCode.BACKEND_FAILURE:
            # The automatic retry used the same key, so it could not execute
            # twice. Keep the operation for a retry the caller asks for.
            state.park_unresolved(res.outcome_unknown)
            unknown = state.unresolved.outcome_unknown
            return error(
                ErrorCode.BACKEND_FAILURE, OUTCOME_UNKNOWN if unknown else NOT_CHANGED,
                retryable=False, outcome_unknown=unknown,
            )
        state.invalidate_pending(res.code or "failed")
        if res.code == ErrorCode.SLOT_ALREADY_TAKEN:
            return from_backend(res, "That time was just taken by someone else. Nothing was booked. Offer to find another time.")
        return from_backend(res)

    async def _send(self, call: Callable[[], Awaitable[BackendResult]], *, idempotent: bool = True) -> BackendResult:
        """Send, and on a backend failure retry once after a short pause.

        The retry is bounded here, in code: the model never retries a commit
        itself. A request that isn't idempotent is resent only if the first
        attempt certainly wasn't written. The result says the outcome is
        unknown if either attempt may have been written.
        """
        res = await call()
        if res.code != ErrorCode.BACKEND_FAILURE or (res.outcome_unknown and not idempotent):
            return res
        first_unknown = res.outcome_unknown
        self.state.log("commit_retry", outcome_unknown=first_unknown)
        await asyncio.sleep(self.retry_delay_s)
        res = await call()
        if res.code == ErrorCode.BACKEND_FAILURE and first_unknown and not res.outcome_unknown:
            res = BackendResult.failure(res.message, outcome_unknown=True)
        return res

    async def _commit(self, op: PendingOperation) -> BackendResult:
        if op.kind == "book":
            return await self.client.book(
                patient_id=op.patient_id, slot_id=op.slot_id, visit_type=op.visit_type, idempotency_key=op.key
            )
        if op.kind == "reschedule":
            return await self.client.reschedule(
                patient_id=op.patient_id, appointment_id=op.appointment_id, new_slot_id=op.slot_id, idempotency_key=op.key
            )
        return await self.client.cancel(patient_id=op.patient_id, appointment_id=op.appointment_id, idempotency_key=op.key)

    @staticmethod
    def _outcome_view(op: PendingOperation, data: dict) -> dict:
        if op.kind == "book":
            return {"booked": _appointment_view(data["appointment"])}
        if op.kind == "reschedule":
            return {"rescheduled_to": _appointment_view(data["appointment"]), "previous": _appointment_view(data["previous"])}
        return {"cancelled": _appointment_view(data["appointment"])}

    # -------------------------------------------------------- faq and handoff

    async def _list_providers(self, _: ListProvidersInput) -> dict:
        res = await self.client.list_providers()
        if not res.ok:
            return from_backend(res)
        return {
            "ok": True,
            "providers": [{"name": p["name"], "specialty": p["specialty"]} for p in res.data["providers"]],
        }

    async def _lookup_faq(self, inp: FaqInput) -> dict:
        entries = self.faq.search(inp.question)
        if not entries:
            return {
                "ok": True,
                "found": False,
                "message": "The clinic knowledge file has no answer to this. Say you don't have that information and offer a staff transfer.",
            }
        return {"ok": True, "found": True, "answers": [{"topic": e.id, "answer": e.answer} for e in entries]}

    async def _report_emergency(self, inp: ReportEmergencyInput) -> dict:
        self.state.flag_emergency(inp.category, source="model")
        return {
            "ok": True,
            "status": "emergency_reported",
            "message": "The system itself now tells the caller to call 911 (or 988), and scheduling is stopped for this call.",
        }

    async def _transfer(self, inp: TransferInput) -> dict:
        details = {
            "reason": inp.reason,
            "caller_intent": inp.caller_intent,
            "steps_attempted": inp.steps_attempted,
            "outstanding_issue": inp.outstanding_issue,
        }
        # The model's stated reason grants nothing: only the caller's own
        # request, or their yes to the offer, lets a handoff be recorded.
        if self.state.handoff_requested:
            return await self.record_handoff(**details)
        read_back = " ".join([*self.state.notes_for_caller, HANDOFF_OFFER])
        op = self.state.propose(PendingOperation(kind="handoff", handoff=details, read_back=read_back))
        return {**self._awaiting(op), "message": "Nothing is recorded yet: the caller is being asked whether they want this."}

    async def _commit_handoff(self, op: PendingOperation) -> dict:
        self.state.take_pending()
        return await self.record_handoff(**op.handoff)

    async def record_handoff(
        self, *, reason: str, caller_intent: str, steps_attempted: list[str], outstanding_issue: str
    ) -> dict:
        """Record the handoff and end the session. Callers of this method have
        established consent (or, for the engine's failure handoff, that the
        assistant can't continue)."""
        summary = {
            "reason": reason,
            "caller_intent": caller_intent,
            "steps_attempted": steps_attempted,
            "outstanding_issue": outstanding_issue,
            # Taken from trusted session state, not from LLM arguments.
            "verified_patient_id": self.state.verified_patient_id,
            "failed_steps": dict(self.state.failures),
        }
        if u := self.state.unresolved:
            summary["unresolved_operation"] = {
                "kind": u.kind, "outcome_unknown": u.outcome_unknown, "slot_id": u.slot_id, "appointment_id": u.appointment_id,
            }
        res = await self.client.record_handoff(session_id=self.state.session_id, reason=reason, summary=summary)
        if not res.ok:
            return from_backend(
                res,
                "The handoff could not be recorded. Apologise and ask the caller to call the clinic back during business hours.",
            )
        self.state.mark_transferred()
        return {
            "ok": True,
            "status": "handoff_recorded",
            "message": (
                "A handoff note was recorded for clinic staff. This demo has no live call transfer: do not claim a staff "
                "member is on the line. Tell the caller their request has been passed to the clinic staff, then end the "
                "call politely. Do not ask them anything more: the call ends after your reply."
            ),
        }
