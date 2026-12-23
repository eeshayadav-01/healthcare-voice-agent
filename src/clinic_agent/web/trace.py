"""What happened in one call, for the page's inspector and the call summary.

The trace listens to the events the engine, the tools and the server already
report (observability.py) and keeps a timeline with timestamps. It is made to be
shown on a public page, so everything goes through an allow-list:

  * an event or field that isn't listed here is left out;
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

from clinic_agent import pricing
from clinic_agent.agent.state import SessionState

MAX_EVENTS = 1000
# Failures after the model had answered, so its tokens are already counted.
_ANSWERED_FAILURES = {"empty_reply", "refusal", "max_tool_rounds"}
HIDDEN = "[hidden]"

# Event -> fields shown. Everything else about these events stays out.
_FIELDS: dict[str, tuple[str, ...]] = {
    "session_started": ("mode", "model"),
    "turn_started": ("source",),
    "turn": ("latency_ms", "degraded", "emergency_category", "tool_calls"),
    "llm_call": ("round", "latency_ms", "model", "served_by", "stop_reason", *pricing.TOKEN_FIELDS.values()),
    "llm_failure": ("error_type", "count"),
    "tool_call": ("tool", "ok", "code", "latency_ms"),
    "commit_retry": ("outcome_unknown",),
    "operation_proposed": ("kind",),
    "operation_authorized": (),
    "operation_completed": ("kind", "reconciled"),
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
    "planning_note_stripped": (),
    "closing_replaced": (),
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


def _matching(pattern: str) -> Callable[[object], object]:
    """Shows a value only if it looks as it should: the model can put anything in any argument."""
    return lambda v: v if isinstance(v, str) and re.fullmatch(pattern, v) else HIDDEN


def _length(v: object) -> str:
    return f"[text, {len(v)} characters]" if isinstance(v, str) else HIDDEN


_NAME = re.compile(r"[^\W\d_]([^\W\d_]|[ .,'\u2019-]){0,99}")
MAX_NAME_WORDS = 5
# A date of birth or phone number can also be written out. A real "April" is
# hidden too: that costs the inspector a name, the other mistake shows a birthday.
_SPOKEN_NUMBER = re.compile(
    r"\b(born|birth\w*|phone|january|february|march|april|may|june|july|august|september|october|november|december"
    r"|zero|oh|double|triple|hundred|thousand|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve"
    r"|(thir|four|fif|six|seven|eigh|nine)teen(th)?|(twen|thir|for|fif|six|seven|eigh|nine)t(y|ies|ieth)"
    r"|first|second|third|fourth|fifth|sixth|seventh|eighth|ninth|tenth|eleventh|twelfth)\b",
    re.I,
)


def _name(v: object) -> object:
    ok = isinstance(v, str) and _NAME.fullmatch(v) and len(v.split()) <= MAX_NAME_WORDS and not _SPOKEN_NUMBER.search(v)
    return v if ok else HIDDEN


_date = _matching(r"\d{4}-\d\d-\d\d")
_label = _matching(r"[a-z_]{1,30}")
_clock_time = _matching(r"\d\d:\d\d")

_INPUTS: dict[str, Callable[[object], object]] = {
    "full_name": _name, "first_name": _name, "last_name": _name, "provider": _name,
    "start_date": _date, "end_date": _date,
    "part_of_day": _label, "visit_type": _label, "reason": _label, "category": _label, "earliest_time": _clock_time,
    "question": _length, "caller_intent": _length, "outstanding_issue": _length,
}
# Named so the inspector can say the tool got them. Any other name is only counted.
_HIDDEN_INPUTS = {"date_of_birth", "phone", "slot_id", "new_slot_id", "appointment_id", "operation_id"}


def masked_input(args: dict) -> dict:
    shown: dict = {}
    for name, value in args.items():
        if name in _INPUTS:
            shown[name] = None if value is None else _INPUTS[name](value)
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

    def __init__(self, now: Callable[[], float] = time.monotonic) -> None:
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
        self.handoff_recorded = False
        self.emergency: str | None = None
        self.reply_ms: list[int] = []  # turns that called the model
        self._reply_turns: dict[str, int] = {}  # reply id -> turn, for reports that arrive late
        self.voice_ms: dict[int, int] = {}  # by turn, so a repeated report counts once
        self.tokens = dict.fromkeys(pricing.TOKEN_FIELDS.values(), 0)
        self.llm_calls = self.llm_failures = self.unreported_calls = self.unpriced_calls = 0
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
        if event not in _FIELDS:
            return
        if event == "turn_started":
            if self.ended_ms is not None:  # talking on after the call ended is not part of it
                return
            self.turns[fields["source"]] += 1
            self._turn_open, self._called_model = True, False
        elif event == "turn" and not self._turn_open:
            return
        at = self._ms()
        shown = {k: fields[k] for k in _FIELDS[event] if fields.get(k) is not None}
        if event == "tool_call":
            shown["input"] = masked_input(fields.get("args") or {})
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

    def _add_up(self, event: str, fields: dict, shown: dict) -> None:
        if event == "session_started":
            self.mode, self.model = fields.get("mode"), fields.get("model")
        elif event == "llm_call":
            self.llm_calls += 1
            self._called_model = True
            for name in self.tokens:
                self.tokens[name] += fields.get(name) or 0
            cost = pricing.claude_usd(fields.get("served_by") or fields.get("model"), fields)
            if cost is None:
                self.unpriced_calls += 1
            else:
                self.claude_usd += cost
                shown["estimated_usd"] = round(cost, 6)
        elif event == "llm_failure":
            self.llm_failures += 1
            self.unreported_calls += fields.get("error_type") not in _ANSWERED_FAILURES
            self._called_model = True  # the caller waited for the model all the same
        elif event == "turn":
            self._turn_open = False
            if self._called_model:
                self.reply_ms.append(fields["latency_ms"])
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

    def cost(self) -> dict:
        """An estimate from actual usage. `missing` says what it leaves out."""
        listening = pricing.listening_usd(self.audio_seconds)
        speech = pricing.speech_usd(self.speech_characters)
        missing = []
        if self.unpriced_calls:
            missing.append("model calls at an unknown price")
        if self.unreported_calls:
            missing.append("failed model calls, whose tokens were not reported")
        return {
            "estimated_usd": round(self.claude_usd + listening + speech, 5),
            "claude_usd": round(self.claude_usd, 5),
            "listening_usd": round(listening, 5),
            "speech_usd": round(speech, 5),
            "prices_as_of": pricing.PRICED_ON,
            "missing": missing,
        }

    def summary(self, state: SessionState) -> dict:
        kinds = {"booked": "book", "rescheduled_to": "reschedule", "cancelled": "cancel"}
        actions = [
            {"kind": next(kind for key, kind in kinds.items() if key in outcome), **_outcome(outcome)}
            for outcome in state.completed.values()
        ]
        if state.registrations:
            actions.append({"kind": "register"})
        if self.handoff_recorded:
            actions.append({"kind": "handoff"})
        u = state.unresolved
        return {
            "mode": self.mode,
            "model": self.model,
            "ended_by": self.ended_by,
            "duration_ms": self._ms() if self.ended_ms is None else self.ended_ms,
            "turns": {**self.turns, "total": self.turn},
            "completed_actions": actions,
            "unresolved": {"kind": u.kind, "outcome_unknown": u.outcome_unknown} if u else None,
            "emergency": self.emergency,
            "reply_latency": _spread(self.reply_ms),  # text in to text out, in the engine
            "voice_delay": _spread(list(self.voice_ms.values())),  # end of speech to first sound, measured by the page
            "usage": {
                "llm_calls": self.llm_calls, "llm_failures": self.llm_failures, **self.tokens,
                "audio_seconds": round(self.audio_seconds, 1), "speech_characters": self.speech_characters,
            },
            "cost": self.cost(),
        }


def _spread(values: list[int]) -> dict | None:
    if not values:
        return None
    return {"median_ms": round(statistics.median(values)), "max_ms": max(values), "turns": len(values)}
