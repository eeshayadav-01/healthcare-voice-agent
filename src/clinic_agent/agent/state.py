"""Per-conversation state that enforces the safety invariants in code.

The LLM never holds authority. It proposes actions through tools; this
state decides what is currently permitted:

  * verified_patient_id: set only by a successful verification. The LLM never
    sees or supplies it, and it is injected into backend calls.
  * pending: at most one proposed mutation awaiting confirmation. It is
    bound to the exact details read back (fingerprint) and to the patient.
    Any new proposal, identity change, emergency or transfer invalidates it.
  * presented: set by the transport only after the read-back turn was fully
    delivered. An interrupted read-back is not a read-back.
  * completed: executed operation ids, so a repeated confirm can never execute
    twice (the backend's idempotency key is the second line of defence).
  * failures: per-step counters that drive "offer a human after 2 failures".
"""

from __future__ import annotations

import hashlib
import json
import uuid
from collections import Counter
from dataclasses import dataclass, field
from typing import Literal

OperationKind = Literal["book", "reschedule", "cancel"]


@dataclass
class PendingOperation:
    kind: OperationKind
    patient_id: int
    read_back: str
    slot_id: int | None = None
    appointment_id: int | None = None
    visit_type: str | None = None
    id: str = field(default_factory=lambda: f"op_{uuid.uuid4().hex[:12]}")
    presented: bool = False

    @property
    def fingerprint(self) -> str:
        material = {
            "kind": self.kind,
            "patient_id": self.patient_id,
            "slot_id": self.slot_id,
            "appointment_id": self.appointment_id,
            "visit_type": self.visit_type,
        }
        return hashlib.sha256(json.dumps(material, sort_keys=True).encode()).hexdigest()


@dataclass
class SessionState:
    session_id: str = field(default_factory=lambda: f"sess_{uuid.uuid4().hex[:12]}")
    verified_patient_id: int | None = None
    verified_first_name: str | None = None
    pending: PendingOperation | None = None
    completed: dict[str, dict] = field(default_factory=dict)
    invalidated: dict[str, str] = field(default_factory=dict)
    failures: Counter[str] = field(default_factory=Counter)
    emergency_detected: bool = False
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

    # ----------------------------------------------------------- operations

    def propose(self, op: PendingOperation) -> PendingOperation:
        """Register a mutation awaiting confirmation.

        Re-proposing identical details (e.g. the LLM repeating a tool call)
        returns the existing operation, keeping its id and presented state.
        Anything different supersedes, and so invalidates, the old one.
        """
        if self.pending is not None:
            if self.pending.fingerprint == op.fingerprint:
                return self.pending
            self.invalidate_pending("superseded")
        self.pending = op
        self.log("operation_proposed", operation_id=op.id, kind=op.kind)
        return op

    def mark_presented(self, operation_id: str | None = None) -> bool:
        """Called by the transport once the read-back was fully delivered."""
        if self.pending is None or (operation_id and self.pending.id != operation_id):
            return False
        self.pending.presented = True
        self.log("operation_presented", operation_id=self.pending.id)
        return True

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

    # --------------------------------------------------- recovery and safety

    def record_failure(self, step: str) -> int:
        self.failures[step] += 1
        self.log("step_failed", step=step, count=self.failures[step])
        return self.failures[step]

    def reset_failures(self, step: str) -> None:
        self.failures.pop(step, None)

    def flag_emergency(self) -> None:
        self.emergency_detected = True
        self.invalidate_pending("emergency")
        self.log("emergency_detected")

    def mark_transferred(self) -> None:
        self.transferred = True
        self.invalidate_pending("transferred")
        self.log("transferred")

    def log(self, event: str, **data: object) -> None:
        self.events.append({"event": event, **data})
