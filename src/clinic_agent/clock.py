"""Clinic time handling.

All timestamps are stored in UTC. Everything shown to a caller is in the
clinic's timezone. "Now" comes from an injectable Clock so relative-date logic
and "is this slot in the past?" checks are reproducible in tests and evals.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, time, timedelta
from typing import Protocol
from zoneinfo import ZoneInfo

CLINIC_TZ = ZoneInfo("America/Los_Angeles")


class Clock(Protocol):
    def now(self) -> datetime:
        """Current time as a timezone-aware UTC datetime."""
        ...


class SystemClock:
    def now(self) -> datetime:
        return datetime.now(UTC)


class FixedClock:
    """Deterministic clock for tests and evaluation runs."""

    def __init__(self, at: datetime) -> None:
        if at.tzinfo is None:
            raise ValueError("FixedClock requires a timezone-aware datetime")
        self._now = at.astimezone(UTC)

    def now(self) -> datetime:
        return self._now

    def advance(self, delta: timedelta) -> None:
        self._now += delta


def clinic_today(clock: Clock) -> date:
    return clock.now().astimezone(CLINIC_TZ).date()


def local_to_utc(day: date, at: time) -> datetime:
    return datetime.combine(day, at, tzinfo=CLINIC_TZ).astimezone(UTC)


def to_iso_utc(dt: datetime) -> str:
    return dt.astimezone(UTC).isoformat(timespec="seconds")


def from_iso(value: str) -> datetime:
    return datetime.fromisoformat(value)


def spoken_datetime(dt: datetime) -> str:
    """Format a datetime the way a receptionist would say it.

    Example: "Tuesday, January 5 at 2:30 PM". No leading zeros, no year,
    no timezone: callers hear clinic-local time.
    """
    local = dt.astimezone(CLINIC_TZ)
    hour = local.hour % 12 or 12
    minute = f":{local.minute:02d}" if local.minute else ""
    meridiem = "AM" if local.hour < 12 else "PM"
    return f"{local:%A}, {local:%B} {local.day} at {hour}{minute} {meridiem}"
