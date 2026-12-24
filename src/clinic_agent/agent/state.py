"""Per-conversation state that enforces the safety invariants in code.

The LLM never holds authority. It proposes actions through tools; this
state decides what is currently permitted:

  * verified_patient_id: set only by a successful verification. The LLM never
    sees or supplies it, and it is injected into backend calls.
  * pending: at most one proposed action awaiting confirmation: an
    appointment change, or an identity check (verify/register). It is bound
    to the exact details read back (fingerprint) and to the patient. Any new
    proposal, identity change, emergency or transfer invalidates it.
  * read-back: the engine, not the model, speaks the confirmation question,
    built from the validated details, as the whole reply of the turn in
    which the proposal was made (`PendingOperation.turn`).
  * presented: set by the transport only after that reply was fully
    delivered. An interrupted read-back is not a read-back.
  * authorization (`begin_turn`): a proposal survives into the next caller
    turn only if its read-back was delivered and that turn is a strict yes.
    Anything else (no, a question, a correction, silence, an interruption)
    cancels it. Authorization is valid for that one turn only.
  * completed: executed operation ids, so a repeated confirm can never execute
    twice (the backend's idempotency key is the second line of defence).
  * unresolved (CP7): an appointment change whose commit failed twice. If the
    failure happened after the request may have reached the backend
    (`outcome_unknown`), it may have been made. Proposing the same change in a
    later turn first checks whether it was, and otherwise reuses its
    idempotency key, so a late first commit can only replay.
  * in_flight (CP7): the operation whose commit request is on its way, so a
    turn cut short by the deadline can say the outcome is unknown.
  * handoff_requested_turn (CP7): the caller asked for a person, in their own
    words; a handoff may then be recorded without asking first, in that turn
    or the next. Otherwise a handoff is a proposal the caller must accept.
  * failures: per-step counters that drive "offer a human after 2 failures".
  * spelled (CP8): letter runs the caller spelled out in this call, taken
    from their words by the engine. Registration needs both names among
    them. Kept in memory only, never logged.
  * words_said, spelling_offered: the words the caller has said, and the
    names whose full spelling they were asked about, with the turn. Letters
    that lack one the phone easily loses are asked about once. Not logged.
  * registrations (CP8): registrations completed in this call (at most one).
"""

from __future__ import annotations

import hashlib
import json
import uuid
from collections import Counter
from dataclasses import dataclass, field
from typing import Literal

from clinic_agent.observability import notify

OperationKind = Literal["book", "reschedule", "cancel", "verify", "register", "handoff"]
IDENTITY_KINDS = ("verify", "register")


@dataclass
class PendingOperation:
    kind: OperationKind
    read_back: str  # the full confirmation question the engine speaks
    patient_id: int | None = None  # appointment changes only
    slot_id: int | None = None
    appointment_id: int | None = None
    visit_type: str | None = None
    identity: dict | None = None  # verify/register: the details as the caller gave them
    handoff: dict | None = None  # handoff: the summary for staff (not read back; the caller consents to the handoff)
    id: str = field(default_factory=lambda: f"op_{uuid.uuid4().hex[:12]}")
    turn: int = 0  # caller turn in which it was proposed (and so read back)
    presented: bool = False
    authorized_turn: int | None = None
    idempotency_key: str | None = None  # set when retrying an unresolved operation; defaults to id
    outcome_unknown: bool = False  # unresolved only: the failed commit may have been written

    @property
    def key(self) -> str:
        return self.idempotency_key or self.id

    @property
    def is_identity(self) -> bool:
        return self.kind in IDENTITY_KINDS

    @property
    def fingerprint(self) -> str:
        material = {
            "kind": self.kind,
            "patient_id": self.patient_id,
            "slot_id": self.slot_id,
            "appointment_id": self.appointment_id,
            "visit_type": self.visit_type,
            "identity": self.identity,
            "handoff_reason": (self.handoff or {}).get("reason"),
        }
        return hashlib.sha256(json.dumps(material, sort_keys=True, default=str).encode()).hexdigest()


@dataclass
class SessionState:
    session_id: str = field(default_factory=lambda: f"sess_{uuid.uuid4().hex[:12]}")
    turn: int = 0  # caller turns so far
    verified_patient_id: int | None = None
    verified_first_name: str | None = None
    pending: PendingOperation | None = None
    completed: dict[str, dict] = field(default_factory=dict)
    invalidated: dict[str, str] = field(default_factory=dict)
    failures: Counter[str] = field(default_factory=Counter)
    unresolved: PendingOperation | None = None
    in_flight: str | None = None
    handoff_requested_turn: int | None = None
    # Set by a first request for a person that didn't say what it is about.
    handoff_topic_due: bool = False
    handoff_topic_asked_turn: int | None = None
    doctors_named: set[str] = field(default_factory=set)  # in the caller's latest words that named one
    # What the caller must hear before a handoff offer made in this turn,
    # written by the app (see ToolExecutor._transfer).
    caller_notes: list[str] = field(default_factory=list)
    caller_notes_turn: int = 0
    spelled: list[str] = field(default_factory=list)
    words_said: set[str] = field(default_factory=set)
    spelling_offered: dict[str, int] = field(default_factory=dict)
    registrations: int = 0
    emergency_detected: bool = False
    emergency_category: str | None = None
    transferred: bool = False
    events: list[dict] = field(default_factory=list)

    # ------------------------------------------------------------- identity

    @property
    def is_verified(self) -> bool:
        return self.verified_patient_id is not None

    def set_verified(self, patient_id: int, first_name: str) -> None:
        if self.verified_patient_id not in (None, patient_id):
            self.clear_identity("identity_changed")
        self.verified_patient_id = patient_id
        self.verified_first_name = first_name
        self.log("identity_verified", patient_id=patient_id)

    def clear_identity(self, reason: str) -> None:
        """Forget who the caller is. Pending work belonged to that identity."""
        if self.is_verified:
            self.log("identity_cleared", reason=reason, patient_id=self.verified_patient_id)
        self.verified_patient_id = None
        self.verified_first_name = None
        self.invalidate_pending(reason)
        self.drop_unresolved(reason)

    # ----------------------------------------------------------- operations

    def begin_turn(self, affirmed: bool) -> str | None:
        """Start a caller turn. Returns why a pending proposal was cancelled, if one was.

        `affirmed` must come from the caller's own words (guardrails), never
        from the model. A proposal carries over only as the answer to its own
        read-back: delivered in the previous reply and answered with a strict yes.
        """
        self.turn += 1
        op = self.pending
        if op is None:
            return None
        if not op.presented:
            reason = "not_heard"
        elif op.turn != self.turn - 1 or op.authorized_turn is not None:
            reason = "expired"
        elif not affirmed:
            reason = "not_confirmed"
        else:
            op.authorized_turn = self.turn
            self.log("operation_authorized", operation_id=op.id)
            return None
        self.invalidate_pending(reason)
        return reason

    def is_authorized(self, op: PendingOperation) -> bool:
        return op.presented and op.authorized_turn == self.turn

    def propose(self, op: PendingOperation) -> PendingOperation:
        """Register an action awaiting confirmation.

        Re-proposing identical details (e.g. the LLM repeating a tool call)
        returns the existing operation, keeping its id, presented and
        authorized state. Anything different supersedes, and so invalidates,
        the old one.
        """
        if self.pending is not None:
            if self.pending.fingerprint == op.fingerprint:
                return self.pending
            self.invalidate_pending("superseded")
        op.turn = self.turn
        self.pending = op
        self.log("operation_proposed", operation_id=op.id, kind=op.kind)
        return op

    def mark_presented(self, operation_id: str | None = None) -> bool:
        """Called by the transport once the read-back was fully delivered.

        Only the reply of the current turn can carry a read-back: a delivery
        report that arrives after the caller has spoken again is refused.
        """
        op = self.pending
        if op is None or (operation_id and op.id != operation_id) or op.turn != self.turn:
            return False
        op.presented = True
        self.log("operation_presented", operation_id=op.id)
        return True

    def retract_presented(self) -> None:
        """The read-back is being spoken (again), so an earlier delivery report no longer counts."""
        op = self.pending
        if op is not None and op.turn == self.turn and op.authorized_turn is None:
            op.presented = False

    def renew_pending(self) -> None:
        """The read-back is about to be repeated in full: only a yes to that one, in the next turn, counts."""
        op = self.pending
        if op is not None:
            op.turn, op.presented, op.authorized_turn = self.turn, False, None

    def take_pending(self) -> PendingOperation:
        """Remove the pending identity check or handoff once it has been carried out; settle() says how it went."""
        assert self.pending is not None
        op, self.pending = self.pending, None
        return op

    def settle(self, op: PendingOperation, ok: bool) -> None:
        self.log("operation_completed" if ok else "operation_failed", operation_id=op.id, kind=op.kind)

    def invalidate_pending(self, reason: str) -> None:
        if self.pending is not None:
            self.invalidated[self.pending.id] = reason
            self.log("operation_invalidated", operation_id=self.pending.id, reason=reason)
            self.pending = None

    def complete_pending(self, result: dict) -> None:
        assert self.pending is not None
        self.completed[self.pending.id] = result
        self.log("operation_completed", operation_id=self.pending.id, kind=self.pending.kind)
        self.pending = None

    # ------------------------------------------- what the caller must hear

    def note_for_caller(self, sentence: str) -> None:
        """Keep a sentence, for this turn only, that a handoff offer must start with."""
        if self.caller_notes_turn != self.turn:
            self.caller_notes, self.caller_notes_turn = [], self.turn
        if sentence not in self.caller_notes:
            self.caller_notes.append(sentence)

    @property
    def notes_for_caller(self) -> list[str]:
        return list(self.caller_notes) if self.caller_notes_turn == self.turn else []

    # ---------------------------------------------- failed commits (CP7)

    def park_unresolved(self, outcome_unknown: bool) -> None:
        """The pending change failed to commit even after the automatic retry.

        It leaves `pending` (so it can't be confirmed again this turn) and is
        kept for a retry the caller asks for later in the call.
        """
        assert self.pending is not None
        op, self.pending = self.pending, None
        op.outcome_unknown = op.outcome_unknown or outcome_unknown
        self.unresolved = op
        self.in_flight = None
        self.log("operation_unresolved", operation_id=op.id, kind=op.kind, outcome_unknown=op.outcome_unknown)

    def resolve_unresolved(self, outcome: dict) -> None:
        """A later check found that the unresolved change did commit."""
        assert self.unresolved is not None
        op, self.unresolved = self.unresolved, None
        self.completed[op.id] = outcome
        self.log("operation_completed", operation_id=op.id, kind=op.kind, reconciled=True)

    def drop_unresolved(self, reason: str) -> None:
        if self.unresolved is not None:
            self.log("unresolved_dropped", operation_id=self.unresolved.id, reason=reason)
            self.unresolved = None

    # ------------------------------------------------------ handoff (CP7)

    def note_handoff_request(self, topic_given: bool = True) -> None:
        """The caller asked for a person in this turn (from their words, never the model)."""
        self.handoff_topic_due = self.handoff_requested_turn is None and not topic_given
        self.handoff_requested_turn = self.turn
        self.log("handoff_requested")

    @property
    def handoff_requested(self) -> bool:
        """A request counts in its own turn and the next (one clarifying question)."""
        return self.handoff_requested_turn is not None and self.turn - self.handoff_requested_turn <= 1

    def must_ask_handoff_topic(self) -> bool:
        """True once per call: in the turn of a first request that gave no topic."""
        if not self.handoff_topic_due or self.handoff_requested_turn != self.turn or self.emergency_detected:
            return False
        self.handoff_topic_due = False
        self.handoff_topic_asked_turn = self.turn
        return True

    def note_doctors(self, words: set[str]) -> None:
        """Doctors the caller named in this turn; an earlier mention stands until they name another."""
        if words:
            self.doctors_named = words

    # ------------------------------------------------------ spelling (CP8)

    def note_spelling(self, runs: list[str]) -> None:
        """Letters the caller spelled in this turn, or said yes to when the agent read them out. Not logged."""
        self.spelled.extend(r for r in runs if r not in self.spelled)

    def must_offer_spelling(self, name: str) -> bool:
        """True until the caller has had a turn to answer whether this is how their name is spelled."""
        return self.spelling_offered.setdefault(name, self.turn) == self.turn

    # --------------------------------------------------- recovery and safety

    def record_failure(self, step: str) -> int:
        self.failures[step] += 1
        self.log("step_failed", step=step, count=self.failures[step])
        return self.failures[step]

    def reset_failures(self, step: str) -> None:
        self.failures.pop(step, None)

    def flag_emergency(self, category: str = "medical", source: str = "keywords") -> None:
        self.emergency_detected = True
        self.emergency_category = category  # the latest one decides the script
        self.invalidate_pending("emergency")
        self.log("emergency_detected", category=category, source=source)

    def mark_transferred(self) -> None:
        self.transferred = True
        self.invalidate_pending("transferred")
        self.log("transferred")

    def log(self, event: str, **data: object) -> None:
        self.events.append({"event": event, **data})
        notify(self.session_id, event, data)
