"""Structured, synthetic-data-safe event logging.

One JSON line per event on the `clinic.events` logger. Logged fields are
operational metadata only: event names, tool names, outcome codes, latencies
and token counts. Caller utterances, names, dates of birth and tool argument
*values* are never logged (argument *keys* are), so this logging pattern would
stay safe if the data were real. Each session also keeps its events in memory
for the demo UI's debug panel.
"""

from __future__ import annotations

import json
import logging
import time
from contextlib import contextmanager
from collections.abc import Iterator

log = logging.getLogger("clinic.events")

_ALLOWED_KEYS = {
    "session_id", "event", "tool", "ok", "code", "latency_ms", "arg_keys", "round", "mode", "model",
    "stop_reason", "input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens", "served_by", "error_type", "operation_id",
    "kind", "reason", "rounds", "tool_calls", "degraded", "emergency_category", "affirmed", "count", "source",
    # Client timings (CP9): numbers and fixed labels reported by the browser.
    "recognition", "speech_detected", "endpointing_ms", "request_ms", "speech_start_ms", "response_gap_ms", "playback_ms",
}


def emit(session_id: str, event: str, **fields: object) -> dict:
    """Log an event, dropping any field not on the allow-list."""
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
