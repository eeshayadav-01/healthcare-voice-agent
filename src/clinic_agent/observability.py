"""Structured, synthetic-data-safe event logging.

One JSON line per event on the `clinic.events` logger. Logged fields are
operational metadata only: event names, tool names, outcome codes, latencies
and token counts. Caller utterances, names, dates of birth and tool argument
*values* are never logged (argument *keys* are), so this logging pattern would
stay safe if the data were real.

A session can also be watched: its observer gets every event, plus details that
must never be logged. The web server's trace is one (web/trace.py); it masks what
it keeps.
"""

from __future__ import annotations

import json
import logging
import time
from contextlib import contextmanager
from collections.abc import Iterator
from typing import Protocol
from weakref import WeakValueDictionary

log = logging.getLogger("clinic.events")

_ALLOWED_KEYS = {
    "session_id", "event", "tool", "ok", "code", "latency_ms", "arg_keys", "round", "mode", "model",
    "stop_reason", "input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens", "served_by", "error_type", "operation_id",
    "kind", "reason", "rounds", "tool_calls", "degraded", "emergency_category", "affirmed", "count", "source",
    # Client timings (CP9): numbers and fixed labels reported by the browser.
    "recognition", "speech_detected", "endpointing_ms", "request_ms", "speech_start_ms", "response_gap_ms", "playback_ms",
    # Phone calls (T2): `caller` is masked before it gets here.
    "caller", "seconds", "turns", "estimated_usd",
}


class Observer(Protocol):
    def record(self, event: str, fields: dict) -> None: ...


# Weak, so an observer goes away with its session.
_observers: WeakValueDictionary[str, Observer] = WeakValueDictionary()


def watch(session_id: str, observer: Observer) -> None:
    _observers[session_id] = observer


def notify(session_id: str, event: str, fields: dict) -> None:
    """Tell the session's observer, if it has one. The event itself is not logged.

    An observer only watches: if it breaks, the call goes on, perhaps with a
    change that has just been saved. Only the error's type is logged.
    """
    if (observer := _observers.get(session_id)) is None:
        return
    try:
        observer.record(event, fields)
    except Exception as exc:
        log.error(json.dumps({"session_id": session_id, "event": "observer_failed", "error_type": type(exc).__name__}))


def emit(session_id: str, event: str, *, detail: dict | None = None, **fields: object) -> dict:
    """Log an event, dropping any field not on the allow-list.

    `detail` goes to the session's observer only, never to the log.
    """
    notify(session_id, event, {**fields, **(detail or {})})
    record = {"session_id": session_id, "event": event}
    record.update({k: v for k, v in fields.items() if k in _ALLOWED_KEYS})
    log.info(json.dumps(record, default=str, sort_keys=True))
    return record


@contextmanager
def timer() -> Iterator[dict]:
    """`with timer() as t: ...` then read `t["ms"]`."""
    box: dict = {}
    start = time.perf_counter()
    try:
        yield box
    finally:
        box["ms"] = round((time.perf_counter() - start) * 1000)


def configure_logging(level: int = logging.INFO) -> None:
    if not log.handlers:
        handler = logging.StreamHandler()
        handler.setFormatter(logging.Formatter("%(asctime)s %(message)s"))
        log.addHandler(handler)
    log.setLevel(level)
    log.propagate = False
