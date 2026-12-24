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

Since CP8:
  * registration needs the caller's own spelling of both names (taken from
    their words by the engine), its read-back spells them, it is limited to
    one per call, and it carries an idempotency key like the other changes;
  * a registration's result never says whether the record already existed;
  * "nothing found" results tell the model to say only that, never why.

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
import re
import unicodedata
from collections.abc import Awaitable, Callable
from datetime import date
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, ValidationInfo, field_validator

from clinic_agent.agent.guardrails import name_with_lost_letter, name_words, spelled_words
from clinic_agent.agent.state import PendingOperation, SessionState
from clinic_agent.backend.models import CLOCK_TIME, ErrorCode, PartOfDay, VisitType
from clinic_agent.clinic_calendar import upcoming_closures
from clinic_agent.clock import Clock, clinic_today
from clinic_agent.tools.client import BackendResult, ClinicClient
from clinic_agent.tools.faq import FaqKnowledgeBase

MAX_VERIFY_ATTEMPTS = 2
MAX_REGISTRATIONS = 1  # per call (CP8)
VERIFY_STEP = "verify_identity"
RETRY_DELAY_S = 0.5  # pause before the one automatic retry of a failed commit
CHANGE_KINDS = ("book", "reschedule", "cancel")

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


def _dob_not_future(v: date, info: ValidationInfo) -> date:
    if v > info.context["today"]:  # the clinic's date, not this machine's
        raise ValueError("date_of_birth is in the future")
    return v


def _name_case(v: str) -> str:
    """ "NOAH" / "noah" -> "Noah", "O'BRIEN" -> "O'Brien"; mixed case ("McDonald") is kept.

    CP8 live check, call 6: a caller who spelled in capitals was read back,
    stored and greeted as "NOAH BECKER".
    """
    if v.isupper() or v.islower():
        return re.sub(r"[^\W\d_]+", lambda m: m.group().capitalize(), unicodedata.normalize("NFC", v.lower()))
    return v


class VerifyPatientInput(_Input):
    full_name: str = Field(min_length=3, max_length=100)
    date_of_birth: date
    check_dob = field_validator("date_of_birth")(_dob_not_future)
    check_name = field_validator("full_name")(_name_case)


class RegisterPatientInput(_Input):
    first_name: str = Field(min_length=1, max_length=50)
    last_name: str = Field(min_length=1, max_length=50)
    date_of_birth: date
    phone: str = Field(pattern=r"^[0-9()+\-. ]{7,20}$")
    check_dob = field_validator("date_of_birth")(_dob_not_future)
    check_names = field_validator("first_name", "last_name")(_name_case)


class GetAppointmentsInput(_Input):
    pass


class FindSlotsInput(_Input):
    visit_type: VisitType
    start_date: date
    end_date: date
    provider: str | None = Field(default=None, max_length=100)
    part_of_day: PartOfDay = "any"
    earliest_time: str | None = Field(
        default=None, pattern=CLOCK_TIME, description='Only slots at or after this time each day, 24-hour, e.g. "16:00".'
    )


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
    # Short on purpose (CP9): writing this summary was most of a slow handoff
    # turn. What was tried comes from the session, not from the model.
    caller_intent: str = Field(min_length=1, max_length=300, description="One short sentence.")
    outstanding_issue: str = Field(
        min_length=1, max_length=500, description="One short sentence. Don't list what was tried: the system adds it."
    )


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
# Added to every backend failure. Without it the model offered callbacks during
# an outage in its own words (live run cp10-a).
NO_STAFF_MESSAGES = (
    "Messages for staff are saved in the same system, so while it is failing do not offer to pass anything to "
    "staff or to arrange a callback."
)
HANDOFF_NOT_RECORDED = (
    "The handoff could not be recorded, because the clinic system is not responding. Nothing was passed to staff. "
    "Tell the caller plainly that you can't take a message or arrange a callback right now, and ask them to call "
    "the clinic back during business hours."
)
# The request was sent but the reply was lost.
HANDOFF_UNCONFIRMED = (
    "The clinic system did not confirm the handoff: it may or may not have been saved. Tell the caller plainly that "
    "you couldn't confirm their message reached the staff, and ask them to call the clinic back during business hours."
)
OUTAGE_NOTE = (
    "The clinic system appears to be down (repeated failures). Do not call more tools now. Tell the caller "
    "plainly that the system is having problems, that nothing was changed, and suggest calling back later. "
    "Try again only if the caller asks."
)
# When an earlier change may have been written, "nothing was changed" could be false.
OUTAGE_NOTE_UNKNOWN = (
    "The clinic system appears to be down (repeated failures). Do not call more tools now. Tell the caller "
    "plainly that the system is having problems and that you still can't confirm whether their earlier request went "
    "through, and suggest calling back later. Try again only if the caller asks."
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

HANDOFF_TOPIC = "Of course. What is it about, so our staff can follow up with you?"

# A handoff offer ends the turn with app-written text, so anything the model
# would have said first is dropped (CP7 live check, call 3: the caller heard
# the offer but not that verification had failed). The offer therefore starts
# with these sentences, chosen from tool results of the same turn.
CHANGE_LABELS = {
    "book": "booking", "reschedule": "change to your appointment", "cancel": "cancellation", "register": "registration",
}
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
SAY_NO_APPOINTMENTS = "I don't see any upcoming appointments under the name and date of birth you gave."

# Grounded replies (CP8, live call 7): with no appointments on the record it
# verified, the model guessed that a booking "may not have gone through".
NO_APPOINTMENTS = (
    "No upcoming appointments were found on this caller's record. Tell them only that you don't see any upcoming "
    "appointments under the name and date of birth they gave. Do not guess why: never say a booking failed, didn't "
    "go through, was cancelled or may be under other details. If they believe they have one, call "
    "transfer_to_staff: the system tells them this and asks whether they want the front desk to follow up."
)
NOT_ON_RECORD = (
    "That appointment is not among this caller's upcoming appointments. Call get_appointments and tell the caller "
    "only what it returns; do not guess why."
)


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

CANT_VERIFY = error(
    ErrorCode.IDENTITY_VERIFICATION_FAILED,
    "This caller can't be verified automatically. Do not try again or explain why; offer to pass their request to staff.",
)
VERIFY_RETRY = (
    "No patient record matches those details. Ask the caller to spell their first and last name letter by letter "
    "and to say their date of birth again, then call verify_patient once more."
)
VERIFY_FAILED = "No patient record matches that name and date of birth."

# Registration (CP8). The result is the same whether the record was created,
# created and flagged as a likely duplicate, or already existed.
REGISTERED = (
    "The caller's details are on file and they are verified. Do not say whether a new record was created or "
    "whether one was on file before."
)
REGISTRATION_LIMIT = error(
    ErrorCode.REGISTRATION_LIMIT,
    "Only one registration can be made per call. Offer to pass the request to front desk staff instead.",
)
REGISTER_NOT_MADE = (
    "The clinic system did not respond (tried twice), so the record was not created. Tell the caller plainly. "
    "Do not retry now; if the caller asks to try again later in the call, call register_patient again."
)
REGISTER_UNKNOWN = (
    "The clinic system did not confirm the registration (tried twice), and it may or may not have been made. "
    "Do not say it succeeded or that it failed: say you couldn't confirm it. Do not retry now; if the caller asks "
    "to try again later in the call, call register_patient again with the same details."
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


def _spelled(*names: str) -> str:
    """ "Elisa", "De La Cruz" -> "E-L-I-S-A, D-E, L-A, C-R-U-Z" """
    return ", ".join("-".join(word.upper()) for name in names for word in name_words(name))


MAX_SLOTS_OFFERED = 3  # as many as the prompt lets the agent offer at once
MAX_HANDOFF_STEPS = 20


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
        kind = self.state.pending.kind if name == "confirm_operation" and self.state.pending else None
        try:
            parsed = model.model_validate(args or {}, context={"today": clinic_today(self.clock)})
        except ValidationError as exc:
            problems = "; ".join(f"{'.'.join(map(str, e['loc'])) or 'input'}: {e['msg']}" for e in exc.errors())
            result = error(ErrorCode.VALIDATION_ERROR, f"Invalid arguments: {problems}")
        else:
            result = await handler(parsed)
        result = self._track_outage(name, result)
        self._note_for_caller(name, result)
        self.state.log(
            "tool_result", tool=name, ok=result.get("ok"), code=(result.get("error") or {}).get("code"),
            kind=kind, status=result.get("status"),
        )
        return result

    def _track_outage(self, name: str, result: dict) -> dict:
        """After repeated backend failures, tell the model to stop retrying.

        Without this, the model retried every tool during an outage and kept
        the caller waiting for 10 s or more. confirm_operation keeps its own
        message: one retry there is safe (idempotency key) and can resolve a
        lost response. So does transfer_to_staff: the note's "nothing was
        changed" would contradict a handoff that may have been saved.
        """
        err = result.get("error") or {}
        if err.get("code") != ErrorCode.BACKEND_FAILURE:
            if result.get("ok"):
                self.state.reset_failures(OUTAGE_STEP)
            return result
        repeated = self.state.record_failure(OUTAGE_STEP) >= 2
        err = {**err, "message": f"{err['message']} {NO_STAFF_MESSAGES}"}
        result = {**result, "error": err}
        if not repeated or name in ("confirm_operation", "transfer_to_staff"):
            return result
        u = self.state.unresolved
        note = OUTAGE_NOTE_UNKNOWN if u is not None and u.outcome_unknown else OUTAGE_NOTE
        err = {**err, "retryable": False, "message": err["message"] + " " + note}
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
        elif name == "get_appointments" and result.get("ok") and result.get("appointments") == []:
            state.note_for_caller(SAY_NO_APPOINTMENTS)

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
        if self.state.registrations >= MAX_REGISTRATIONS:
            return REGISTRATION_LIMIT
        # The caller must have spelled both names, or said yes to a spelling read out to them (CP9):
        # the model's arguments can't stand in for that.
        first, last = name_words(inp.first_name), name_words(inp.last_name)
        covered = spelled_words(first + last, self.state.spelled)
        missing = [label for label, indexes in (("first", range(len(first))), ("last", range(len(first), len(first + last))))
                   if not indexes or not set(indexes) <= covered]
        if (name := self._name_to_offer(first + last, covered)) is not None:
            return error(
                ErrorCode.SPELLING_REQUIRED,
                f"The caller said the name {name.capitalize()}, but the letters heard lack one that is easily lost in "
                f"speech. Ask only this: \"Is that {name.capitalize()}, spelled {_spelled(name)}?\" If they say yes, "
                "call register_patient with those letters. If not, use the letters they give.",
            )
        if missing:
            what = "first and last name" if len(missing) == 2 else f"{missing[0]} name"
            then = ", then their last name in the next turn" if len(missing) == 2 else ""
            return error(
                ErrorCode.SPELLING_REQUIRED,
                f"The caller has not yet spelled their {what}. Ask them to spell only their {missing[0]} name, letter "
                f"by letter{then}. If you can't make out a spelling, read out your best guess as a yes-or-no question "
                "(\"Is that N-O-A-H?\"); a plain yes counts as the caller's spelling. Then call register_patient again "
                "with exactly those letters.",
            )
        op = PendingOperation(
            kind="register",
            identity={
                "first_name": inp.first_name,
                "last_name": inp.last_name,
                "date_of_birth": inp.date_of_birth.isoformat(),
                "phone": inp.phone,
            },
            read_back=(
                f"Just to confirm, I'll register you as {inp.first_name} {inp.last_name}, spelled "
                f"{_spelled(inp.first_name, inp.last_name)}, born {_spoken_date(inp.date_of_birth)}, "
                f"with the phone number {inp.phone}. Is that right?"
            ),
        )
        u = self.state.unresolved
        if u is not None and u.kind == "register":
            # The caller asked to try again: the same details reuse the key, so
            # a registration that did go through is replayed, not made twice.
            if u.fingerprint == op.fingerprint:
                op.idempotency_key = u.key
            self.state.drop_unresolved("retried" if op.idempotency_key else "superseded")
        return self._awaiting(self.state.propose(op))

    def _name_to_offer(self, words: list[str], covered: set[int]) -> str | None:
        """A name the caller said whose spelling seems to have lost a letter, and who hasn't been asked about it yet.

        The model may pass the letters as heard ("Noh") or the name as said ("Noah").
        """
        state = self.state
        for i, word in enumerate(words):
            if i in covered:
                name = name_with_lost_letter(word, state.words_said)
            else:
                name = word if any(name_with_lost_letter(run, {word}) for run in state.spelled) else None
            if name and name not in state.spelled and state.must_offer_spelling(name):
                return name
        return None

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
        self.state.settle(self.state.take_pending(), ok=res.ok)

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
            return CANT_VERIFY
        if res.code in (ErrorCode.PATIENT_NOT_FOUND, ErrorCode.IDENTITY_VERIFICATION_FAILED):
            # Collapse "no such patient" and "wrong DOB" so callers can't probe
            # which names exist in the practice. The spelling request follows
            # every first failure (CP8): when it depended on a similar record
            # existing, it told the caller that one did.
            count = self.state.record_failure(VERIFY_STEP)
            return error(
                ErrorCode.IDENTITY_VERIFICATION_FAILED,
                VERIFY_RETRY if count < MAX_VERIFY_ATTEMPTS else VERIFY_FAILED,
                attempts_remaining=max(0, MAX_VERIFY_ATTEMPTS - count),
            )
        return from_backend(res)

    async def _commit_register(self, op: PendingOperation) -> dict:
        if self._locked_out:
            self.state.invalidate_pending("locked_out")
            return LOCKED_OUT
        ident = op.identity
        # Idempotent since CP8, so it is retried like an appointment change and
        # marked in flight, so a turn cut short says the outcome is unknown.
        self.state.in_flight = op.id
        res = await self._send(
            lambda: self.client.register_patient(
                ident["first_name"], ident["last_name"], date.fromisoformat(ident["date_of_birth"]), ident["phone"],
                idempotency_key=op.key,
            )
        )
        self.state.in_flight = None
        if res.code == ErrorCode.BACKEND_FAILURE:
            self.state.park_unresolved(res.outcome_unknown)
            unknown = self.state.unresolved.outcome_unknown
            return error(
                ErrorCode.BACKEND_FAILURE, REGISTER_UNKNOWN if unknown else REGISTER_NOT_MADE,
                retryable=False, outcome_unknown=unknown,
            )
        self.state.settle(self.state.take_pending(), ok=res.ok)
        if not res.ok:
            return CANT_VERIFY if res.code == ErrorCode.AMBIGUOUS_IDENTITY else from_backend(res)
        self.state.clear_identity("identity_changed")
        self.state.set_verified(res.data["patient_id"], res.data["first_name"])
        self.state.registrations += 1
        return {"ok": True, "verified": True, "first_name": res.data["first_name"], "message": REGISTERED}

    # ------------------------------------------------------------- reading

    async def _get_appointments(self, _: GetAppointmentsInput) -> dict:
        if not self.state.is_verified:
            return NOT_VERIFIED
        res = await self.client.list_appointments(self.state.verified_patient_id)
        if not res.ok:
            return from_backend(res)
        result = {"ok": True, "appointments": [_appointment_view(a) for a in res.data["appointments"]]}
        if not result["appointments"]:
            result["message"] = NO_APPOINTMENTS
        elif match := self._named_appointment(result["appointments"]):
            result["message"] = (
                f"The caller named {match['provider']}, and only appointment_id {match['appointment_id']} is with them. "
                "If they want to cancel or move it, go straight on with that one. Do not ask which appointment they "
                "mean: the read-back names the doctor and time, so they can correct it."
            )
        return result

    def _named_appointment(self, appointments: list[dict]) -> dict | None:
        """The one appointment, of several, whose doctor's surname the caller said."""
        if len(appointments) < 2:
            return None
        matches = [a for a in appointments if name_words(a["provider"])[-1] in self.state.doctors_named]
        return matches[0] if len(matches) == 1 else None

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
            start_date=inp.start_date, end_date=inp.end_date, provider_id=provider_id, part_of_day=inp.part_of_day,
            limit=MAX_SLOTS_OFFERED, earliest_time=inp.earliest_time,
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
        closed = [f"{d['spoken']} ({d['name']})" for d in res.data.get("closed_days", [])]
        if closed:
            result["closed_days"] = closed
        if result["total_available"] > len(result["slots"]):
            result["message"] = (
                "Only the earliest matches are listed; there are more. Never say another time is unavailable without "
                "searching for it: use earliest_time for a later time that day, or other dates."
            )
        if not result["slots"]:
            result["message"] = "No availability matches. Offer different dates, times, or providers."
            if closed:
                result["message"] += " The clinic is closed on the days in closed_days; say so if the caller asked for one."
        return result

    # ----------------------------------------------- mutations: phase 1 (propose)

    async def _available_slot(self, slot_id: int) -> dict | BackendResult:
        res = await self.client.get_slot(slot_id)
        if not res.ok:
            return res
        availability = res.data["availability"]
        if availability == "closed":
            return BackendResult(
                ok=False, code=ErrorCode.SLOT_UNAVAILABLE.value,
                message=f"The clinic is closed that day ({res.data['closure']}). Offer a time on another day.",
            )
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
            if res.code == ErrorCode.APPOINTMENT_NOT_FOUND:
                return BackendResult(ok=False, code=res.code, message=NOT_ON_RECORD)
            return res
        if res.data["status"] != "booked":
            return BackendResult(ok=False, code=ErrorCode.APPOINTMENT_NOT_FOUND.value, message=NOT_ON_RECORD)
        return res.data

    async def _settle_unresolved(self) -> dict | None:
        """Before proposing an appointment change, settle an earlier one whose outcome is unknown.

        Returns a reply for the model if that earlier change did commit (or if
        it still can't be checked); None if proposing may go ahead.
        """
        u = self.state.unresolved
        if u is None or not u.outcome_unknown or u.kind not in CHANGE_KINDS:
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
        is_change = op.kind in CHANGE_KINDS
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

    async def _send(self, call: Callable[[], Awaitable[BackendResult]]) -> BackendResult:
        """Send, and on a backend failure retry once after a short pause.

        The retry is bounded here, in code: the model never retries a commit
        itself. Every request sent here is a lookup (verification) or carries
        an idempotency key (since CP8, registration too), so the retry can't
        execute twice. The result says the outcome is unknown if either
        attempt may have been written.
        """
        res = await call()
        if res.code != ErrorCode.BACKEND_FAILURE:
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
        answers = []
        for e in entries:
            answer = e.answer
            if e.id == "holidays":  # dates from the clinic calendar, not from the model
                answer = f"{answer} {upcoming_closures(clinic_today(self.clock))}".strip()
            answers.append({"topic": e.id, "answer": answer})
        return {"ok": True, "found": True, "answers": answers}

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
            "outstanding_issue": inp.outstanding_issue,
        }
        # Before offering, asking or recording: the handoff queue is in the same system.
        if not await self.client.is_up():
            return error(ErrorCode.BACKEND_FAILURE, HANDOFF_NOT_RECORDED, retryable=False)
        # The model's stated reason grants nothing: only the caller's own
        # request, or their yes to the offer, lets a handoff be recorded.
        if self.state.handoff_requested:
            if self.state.must_ask_handoff_topic():
                return {
                    "ok": True,
                    "status": "topic_needed",
                    "message": (
                        "Nothing is recorded yet. The caller is being asked what their request is about; if you write "
                        "the reply, end it with that question. When they answer, call transfer_to_staff again."
                    ),
                }
            return await self.record_handoff(**details)
        read_back = " ".join([*self.state.notes_for_caller, HANDOFF_OFFER])
        op = self.state.propose(PendingOperation(kind="handoff", handoff=details, read_back=read_back))
        return {**self._awaiting(op), "message": "Nothing is recorded yet: the caller is being asked whether they want this."}

    async def _commit_handoff(self, op: PendingOperation) -> dict:
        self.state.take_pending()
        result = await self.record_handoff(**op.handoff)
        self.state.settle(op, ok=result["ok"])
        return result

    def _steps_attempted(self) -> list[str]:
        """What was tried in this call, for staff, from the session's own tool outcomes."""
        steps: list[list] = []
        for e in self.state.events:
            if e["event"] != "tool_result" or e["tool"] == "transfer_to_staff" or e["kind"] == "handoff":
                continue
            outcome = e["code"] or ("read back" if e["status"] == "awaiting_confirmation" else "ok")
            step = f"{e['tool']}{f' ({e["kind"]})' if e['kind'] else ''}: {outcome}"
            if steps and steps[-1][0] == step:
                steps[-1][1] += 1
            else:
                steps.append([step, 1])
        return [step if n == 1 else f"{step} ({n} times)" for step, n in steps[-MAX_HANDOFF_STEPS:]]

    async def record_handoff(
        self, *, reason: str, caller_intent: str, outstanding_issue: str, extra_steps: tuple[str, ...] = ()
    ) -> dict:
        """Record the handoff and end the session. Callers of this method have
        established consent (or, for the engine's failure handoff, that the
        assistant can't continue)."""
        summary = {
            "reason": reason,
            "caller_intent": caller_intent,
            "outstanding_issue": outstanding_issue,
            # Taken from trusted session state, not from LLM arguments.
            "steps_attempted": [*self._steps_attempted(), *extra_steps],
            "verified_patient_id": self.state.verified_patient_id,
            "failed_steps": dict(self.state.failures),
        }
        if u := self.state.unresolved:
            summary["unresolved_operation"] = {
                "kind": u.kind, "outcome_unknown": u.outcome_unknown, "slot_id": u.slot_id, "appointment_id": u.appointment_id,
            }
        self.state.log("handoff_sent")  # so a turn cut short here leaves a trace of it
        res = await self.client.record_handoff(session_id=self.state.session_id, reason=reason, summary=summary)
        if not res.ok:
            self.state.log("handoff_failed", outcome_unknown=res.outcome_unknown)
            message = HANDOFF_UNCONFIRMED if res.outcome_unknown else HANDOFF_NOT_RECORDED
            # Never retryable: a handoff has no idempotency key, so a retry could save it twice.
            return error(res.code or ErrorCode.BACKEND_FAILURE, message, retryable=False)
        self.state.mark_transferred()
        self.state.log("handoff_recorded")
        return {
            "ok": True,
            "status": "handoff_recorded",
            "message": (
                "A handoff note was recorded for clinic staff. This demo has no live call transfer: do not claim a staff "
                "member is on the line. Tell the caller their request has been passed to the clinic staff, then end the "
                "call politely. Do not ask them anything more: the call ends after your reply."
            ),
        }
