"""What happened in one call, for the page's inspector and the call summary.

The trace listens to the events the engine, the tools and the server already
report (observability.py) and keeps a timeline with timestamps. It is made to be
shown on a public page, so everything goes through an allow-list:

  * an event or field that isn't listed here is left out;
  * a tool argument is shown only if it is a value the tool accepts;
  * dates of birth and phone numbers are masked, and free text written by the
    model or the caller is replaced by its length;
  * patient, slot, appointment and operation ids are hidden (an operation gets a
    number of its own, so that its steps can be followed);
  * the model's reasoning never reaches this module.

Values are masked before they are stored. Totals are counted as events arrive,
so they stay right after the oldest events of a very long call are dropped.
"""

from __future__ import annotations

import re
import statistics
import time
from collections import deque
from collections.abc import Callable
from datetime import date, timedelta
from typing import get_args

from clinic_agent import pricing
from clinic_agent.agent.state import SessionState
from clinic_agent.backend.models import CLOCK_TIME, PartOfDay, VisitType
from clinic_agent.backend.seed import PROVIDERS
from clinic_agent.tools.executor import ReportEmergencyInput, TransferReason

MAX_EVENTS = 1000
# Failures after the model had answered, so its tokens are already counted.
_ANSWERED_FAILURES = {"empty_reply", "refusal", "max_tool_rounds"}
HIDDEN = "[hidden]"

# Event -> fields shown. Everything else about these events stays out.
_FIELDS: dict[str, tuple[str, ...]] = {
    "session_started": ("mode", "model"),
    "turn_started": ("source",),
    "turn_failed": ("error_type",),
    "safety_check": ("found", "latency_ms"),  # the keyword check, before the model
    "turn": ("latency_ms", "degraded", "emergency_category", "tool_calls"),
    "llm_call": ("round", "latency_ms", "model", "served_by", "stop_reason", *pricing.TOKEN_FIELDS.values(),
                 "declined_attempts"),
    "llm_failure": ("error_type", "count", "latency_ms"),
    "tool_call": ("tool", "ok", "code", "latency_ms"),
    "commit_retry": ("outcome_unknown",),
    "operation_proposed": ("kind",),
    "operation_authorized": (),
    "operation_completed": ("kind", "reconciled"),
    "operation_failed": ("kind",),
    "operation_invalidated": ("reason",),
    "operation_unresolved": ("kind", "outcome_unknown"),
    "read_back_spoken": ("kind",),
    "read_back_delivered": ("ok",),
    "playback_interrupted": (),
    "identity_verified": (),
    "identity_cleared": ("reason",),
    "unauthorized_access_attempt": (),
    "emergency_escalation": ("emergency_category", "source"),
    "handoff_requested": (),
    "handoff_recorded": (),
    "handoff_failed": ("outcome_unknown",),
    "planning_note_stripped": (),
    "closing_replaced": (),
    "handoff_claim_stopped": (),
    "listening_ended": ("reason", "error_type", "audio_seconds"),
    "speech_requested": ("characters",),
    "speech_failed": ("error_type",),
    "client_timing": (
        "recognition", "speech_detected", "endpointing_ms", "request_ms", "speech_start_ms", "response_gap_ms", "playback_ms",
    ),
    "fault_injection": ("backend_down", "mode"),
    "call_ended": ("by",),
}


# ------------------------------------------------------------------ masking


# The model can put anything in any argument, so a value is shown only if it is one the tool accepts.
def _one_of(choices: object) -> Callable[[object], object]:
    allowed = get_args(choices)
    return lambda v: v if v in allowed else HIDDEN


def _clock_time(v: object) -> object:
    return v if isinstance(v, str) and re.fullmatch(CLOCK_TIME, v) else HIDDEN


def _search_date(v: object, today: date) -> object:
    """A date worth searching is in the coming year. A date of birth is not."""
    try:
        ok = today <= date.fromisoformat(v) <= today + timedelta(days=366)
    except (TypeError, ValueError):
        ok = False
    return v if ok else HIDDEN


def _length(v: object) -> str:
    return f"[text, {len(v)} characters]" if isinstance(v, str) else HIDDEN


_NAME = re.compile(r"[^\W\d_]([^\W\d_]|[ .,'\u2019-]){0,99}")
_LETTER_BY_LETTER = re.compile(r"\b\w([ .,-]+\w\b){3}")
MAX_NAME_WORDS = 5
# A date of birth or phone number can also be written out. A real "April" is
# hidden too: that costs the inspector a name, the other mistake shows a birthday.
_SPOKEN_NUMBER = re.compile(
    r"\b(born|birth\w*|phone|january|february|march|april|may|june|july|august|september|october|november|december"
    r"|jan|feb|mar|apr|jun|jul|aug|sept?|oct|nov|dec|(twenty|thirty)\w+|nought|naught|aught|nil"
    r"|zero|oh|double|triple|hundred|thousand|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve"
    r"|(thir|four|fif|six|seven|eigh|nine)teen(th)?|(twen|thir|for|fif|six|seven|eigh|nine)t(y|ies|ieth)"
    r"|first|second|third|fourth|fifth|sixth|seventh|eighth|ninth|tenth|eleventh|twelfth)\b",
    re.I,
)


def _name(v: object) -> object:
    ok = (
        isinstance(v, str) and _NAME.fullmatch(v) and not any(c.isnumeric() for c in v)
        and len(v.split()) <= MAX_NAME_WORDS and not _SPOKEN_NUMBER.search(v) and not _LETTER_BY_LETTER.search(v)
    )
    return v if ok else HIDDEN


_DOCTOR_WORDS = {"dr", "doctor"} | {w.lower() for first, last, *_ in PROVIDERS for w in (first, last)}


def _doctor(v: object) -> object:
    words = re.findall(r"\w+", v.lower()) if isinstance(v, str) else []
    return v if words and set(words) <= _DOCTOR_WORDS else HIDDEN

_INPUTS: dict[str, Callable[[object], object]] = {
    "full_name": _name, "first_name": _name, "last_name": _name, "provider": _doctor,
    "part_of_day": _one_of(PartOfDay), "visit_type": _one_of(VisitType), "reason": _one_of(TransferReason),
    "category": _one_of(ReportEmergencyInput.model_fields["category"].annotation), "earliest_time": _clock_time,
    "question": _length, "caller_intent": _length, "outstanding_issue": _length,
}
# Named so the inspector can say the tool got them. Any other name is only counted.
_HIDDEN_INPUTS = {"date_of_birth", "phone", "slot_id", "new_slot_id", "appointment_id", "operation_id"}


def masked_input(args: dict, today: date) -> dict:
    shown: dict = {}
    for name, value in args.items():
        if name in _INPUTS:
            shown[name] = None if value is None else _INPUTS[name](value)
        elif name in ("start_date", "end_date"):
            shown[name] = _search_date(value, today)
        elif name in _HIDDEN_INPUTS:
            shown[name] = HIDDEN
    if unknown := len(args) - len(shown):
        shown["unexpected_fields"] = unknown
    return shown


def _appointment(a: dict) -> dict:
    return {k: a[k] for k in ("provider", "when", "visit_type") if k in a}


def _outcome(result: dict) -> dict:
    return {k: _appointment(result[k]) for k in ("booked", "rescheduled_to", "previous", "cancelled") if k in result}


def masked_output(result: dict) -> dict:
    """Clinic data the caller hears anyway, without ids, messages to the model or read-backs."""
    shown = {k: result[k] for k in (
        "ok", "status", "verified", "found", "total_available", "provider", "closed_days", "candidates", "attempts_remaining",
        "outcome_unknown",
    ) if k in result}
    if error := result.get("error"):
        shown["code"] = error.get("code")
    for key in ("slots", "appointments"):
        if key in result:
            shown[key] = [_appointment(a) for a in result[key]]
    if "providers" in result:
        shown["providers"] = [p["name"] for p in result["providers"]]
    if "answers" in result:
        shown["answers"] = [a["topic"] for a in result["answers"]]
    return {**shown, **_outcome(result)}


# -------------------------------------------------------------------- trace


class Trace:
    """The events of one call, in order. Fed through observability.watch()."""

    def __init__(self, today: date, now: Callable[[], float] = time.monotonic) -> None:
        self._today = today  # at the clinic
        self._now = now
        self._started = now()
        self._events: deque[dict] = deque(maxlen=MAX_EVENTS)
        self._count = 0
        self._operations: dict[str, int] = {}
        self.ended_ms: int | None = None
        self.ended_by: str | None = None
        self.mode = self.model = None
        self.turns = {"voice": 0, "text": 0}
        self._turn_open = False
        self._called_model = False  # in the open turn
        self.failed_turns = 0
        self.handoff_recorded = False
        self._handoff_unknown = self._handoff_was_unknown = False
        self._unknown: dict[str, str] = {}  # changes that may have been made: operation id -> kind
        self._retried: str | None = None  # one of them, about to be proposed again
        self._retries: dict[str, str] = {}  # the new operation id -> the one it retries
        self.emergency: str | None = None
        self.reply_ms: list[int] = []  # turns that called the model
        self._reply_turns: dict[str, int] = {}  # reply id -> turn, for reports that arrive late
        self.voice_ms: dict[int, int] = {}  # by turn, so a repeated report counts once
        self.tokens = dict.fromkeys(pricing.TOKEN_FIELDS.values(), 0)
        self.llm_calls = self.llm_failures = self.unreported_calls = self.unpriced_calls = self.declined_attempts = 0
        self.tool_calls = self.tools_not_ok = 0
        self.claude_usd = 0.0
        self.audio_seconds = 0.0
        self.speech_characters = 0

    def _ms(self) -> int:
        return round((self._now() - self._started) * 1000)

    @property
    def turn(self) -> int:
        return sum(self.turns.values())

    def replied(self, reply_id: str) -> None:
        """The current turn was answered with this reply."""
        if self.ended_ms is None:
            self._reply_turns[reply_id] = self.turn

    def record(self, event: str, fields: dict) -> None:
        self._follow_outcomes(event, fields)
        if event not in _FIELDS:
            return
        if event == "turn_started":
            if self.ended_ms is not None:  # talking on after the call ended is not part of it
                return
            self.turns[fields["source"]] += 1
            self._turn_open, self._called_model = True, False
        elif event in ("turn", "turn_failed") and not self._turn_open:
            return
        at = self._ms()
        shown = {k: fields[k] for k in _FIELDS[event] if fields.get(k) is not None}
        if event == "tool_call":
            shown["input"] = masked_input(fields.get("args") or {}, self._today)
            shown["output"] = masked_output(fields.get("result") or {})
        if operation := fields.get("operation_id"):
            # Only ids the app made; the page can report any string as delivered.
            if event == "operation_proposed":
                self._operations.setdefault(operation, len(self._operations) + 1)
            if operation in self._operations:
                shown["operation"] = self._operations[operation]
        turn = self.turn
        if event == "client_timing":  # may arrive after the caller has started the next turn
            turn = self._reply_turns.get(fields.get("reply_id"), turn)
        self._add_up(event, fields, shown)
        self._count += 1
        self._events.append({
            "seq": self._count, "turn": turn, "event": event,
            "start_ms": max(0, at - (fields.get("latency_ms") or 0)), "end_ms": at, **shown,
        })

    def _follow_outcomes(self, event: str, fields: dict) -> None:
        """Which changes may have been made without anyone knowing. The session forgets
        them when the caller moves on or someone else is verified; the summary must not."""
        operation = fields.get("operation_id")
        if event == "operation_unresolved" and fields.get("outcome_unknown"):
            self._unknown.pop(self._retries.get(operation), None)
            self._unknown[operation] = fields["kind"]
        elif event in ("operation_completed", "unresolved_not_committed"):
            self._unknown.pop(operation, None)
            if event == "operation_completed":
                self._unknown.pop(self._retries.get(operation), None)
        elif event == "unresolved_dropped" and fields.get("reason") == "retried":
            self._retried = operation
        elif event == "operation_proposed" and self._retried:
            self._retries[operation], self._retried = self._retried, None
        elif event == "handoff_sent":
            self._handoff_was_unknown, self._handoff_unknown = self._handoff_unknown, True
        elif event == "handoff_failed" and not fields.get("outcome_unknown"):
            self._handoff_unknown = self._handoff_was_unknown
        elif event == "handoff_recorded":
            self._handoff_unknown = False

    def _add_up(self, event: str, fields: dict, shown: dict) -> None:
        if event == "session_started":
            self.mode, self.model = fields.get("mode"), fields.get("model")
        elif event == "llm_call":
            self.llm_calls += 1
            self._called_model = True
            self.declined_attempts += fields.get("declined_attempts") or 0
            for name in self.tokens:
                self.tokens[name] += fields.get(name) or 0
            cost = pricing.claude_usd(fields.get("served_by") or fields.get("model"), fields)
            if cost is None:
                self.unpriced_calls += 1
            else:
                self.claude_usd += cost
                shown["estimated_usd"] = round(cost, 6)
        elif event == "tool_call":
            self.tool_calls += 1
            self.tools_not_ok += not fields.get("ok")
        elif event == "llm_failure":
            self.llm_failures += 1
            self.unreported_calls += fields.get("error_type") not in _ANSWERED_FAILURES
            self._called_model = True  # the caller waited for the model all the same
        elif event == "turn":
            self._turn_open = False
            if self._called_model and self.ended_ms is None:  # nobody waited for a reply after hanging up
                self.reply_ms.append(fields["latency_ms"])
        elif event == "turn_failed":
            self._turn_open = False
            self.failed_turns += 1
        elif event == "client_timing":
            answered = self._reply_turns.get(fields.get("reply_id"))
            if answered is not None and (gap := fields.get("response_gap_ms")) is not None:
                self.voice_ms.setdefault(answered, gap)
        elif event == "listening_ended":
            self.audio_seconds += fields.get("audio_seconds") or 0
        elif event == "speech_requested":
            self.speech_characters += fields["characters"]
        elif event == "emergency_escalation":
            self.emergency = fields.get("emergency_category")
        elif event == "handoff_recorded":
            self.handoff_recorded = True

    @property
    def outcome_unknown(self) -> bool:
        """Something was sent to be saved, and nobody knows whether it was."""
        return bool(self._unknown) or self._handoff_unknown

    def end(self, by: str) -> None:
        """The first ending counts: it fixes the length of the call."""
        if self.ended_ms is None:
            self.record("call_ended", {"by": by})
            self.ended_ms, self.ended_by = self._ms(), by

    def timeline(self, after: int = 0) -> dict:
        return {
            "events": [e for e in self._events if e["seq"] > after],
            "last_seq": self._count,
            "dropped": self._count - len(self._events),  # the oldest ones of a very long call
        }

    # ---------------------------------------------------------------- summary

    def cost(self, hearing_seconds: float = 0.0) -> dict:
        """An estimate from actual usage. `missing` says what it leaves out."""
        listening = pricing.listening_usd(self.audio_seconds + hearing_seconds)
        speech = pricing.speech_usd(self.speech_characters)
        missing = []
        if self.unpriced_calls:
            missing.append("model calls at an unknown price")
        if self.unreported_calls:
            missing.append("failed model calls, whose tokens were not reported")
        if self.declined_attempts:
            missing.append("models that declined before another one answered")
        return {
            "estimated_usd": round(self.claude_usd + listening + speech, 5),
            "claude_usd": round(self.claude_usd, 5),
            "listening_usd": round(listening, 5),
            "speech_usd": round(speech, 5),
            "prices_as_of": pricing.PRICED_ON,
            "missing": missing,
        }

    def summary(self, state: SessionState, hearing_seconds: float = 0.0) -> dict:
        """`hearing_seconds`: audio of a connection that is still open, which has not been reported yet."""
        kinds = {"booked": "book", "rescheduled_to": "reschedule", "cancelled": "cancel"}
        actions = [
            {"kind": next(kind for key, kind in kinds.items() if key in outcome), **_outcome(outcome)}
            for outcome in state.completed.values()
        ]
        if state.registrations:
            actions.append({"kind": "register"})
        if self.handoff_recorded:
            actions.append({"kind": "handoff"})
        unresolved = [{"kind": kind, "outcome_unknown": True} for kind in self._unknown.values()]
        if self._handoff_unknown:
            unresolved.append({"kind": "handoff", "outcome_unknown": True})
        if (u := state.unresolved) and not u.outcome_unknown:  # failed for certain, and not retried since
            unresolved.append({"kind": u.kind, "outcome_unknown": False})
        return {
            "mode": self.mode,
            "model": self.model,
            "ended_by": self.ended_by,
            "duration_ms": self._ms() if self.ended_ms is None else self.ended_ms,
            "turns": {**self.turns, "total": self.turn},
            "failed_turns": self.failed_turns,  # the server broke, so the caller got no reply
            "completed_actions": actions,
            "unresolved": unresolved,
            "emergency": self.emergency,
            "reply_latency": _spread(self.reply_ms),  # text in to text out, in the engine
            "voice_delay": _spread(list(self.voice_ms.values())),  # end of speech to first sound, measured by the page
            "tool_calls": {"total": self.tool_calls, "not_ok": self.tools_not_ok},  # refused by the rules, or failed
            "usage": {
                "llm_calls": self.llm_calls, "llm_failures": self.llm_failures, **self.tokens,
                "audio_seconds": round(self.audio_seconds + hearing_seconds, 1), "speech_characters": self.speech_characters,
            },
            "cost": self.cost(hearing_seconds),
        }


def _spread(values: list[int]) -> dict | None:
    if not values:
        return None
    return {"median_ms": round(statistics.median(values)), "max_ms": max(values), "turns": len(values)}
