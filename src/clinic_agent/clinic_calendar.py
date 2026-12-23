"""The clinic's holiday closures: the one list the seed, slot search, booking and the FAQ all read (CP8).

A holiday that falls on a Saturday is observed the Friday before, and one on
a Sunday the Monday after, so a closure is always a weekday. Rules rather
than a table of dates, so any reference date works. A production system
would keep closures in the practice-management system, where staff can add
one-off closures; this demo has no staff interface.
"""

from __future__ import annotations

from datetime import date, timedelta

HOLIDAY_NAMES = (
    "New Year's Day",
    "Memorial Day",
    "Independence Day",
    "Labor Day",
    "Thanksgiving Day",
    "Christmas Day",
)


def _nth_weekday(year: int, month: int, weekday: int, n: int) -> date:
    """The n-th given weekday (Mon=0) of a month; n=-1 is the last one."""
    if n > 0:
        first = date(year, month, 1)
        return first + timedelta(days=(weekday - first.weekday()) % 7 + 7 * (n - 1))
    last = date(year + month // 12, month % 12 + 1, 1) - timedelta(days=1)
    return last - timedelta(days=(last.weekday() - weekday) % 7)


def _holidays(year: int) -> dict[date, str]:
    return {
        date(year, 1, 1): "New Year's Day",
        _nth_weekday(year, 5, 0, -1): "Memorial Day",
        date(year, 7, 4): "Independence Day",
        _nth_weekday(year, 9, 0, 1): "Labor Day",
        _nth_weekday(year, 11, 3, 4): "Thanksgiving Day",
        date(year, 12, 25): "Christmas Day",
    }


def _closures(year: int) -> dict[date, str]:
    days: dict[date, str] = {}
    for day, name in _holidays(year).items():
        if day.weekday() == 5:
            days[day - timedelta(days=1)] = f"{name} (observed)"
        elif day.weekday() == 6:
            days[day + timedelta(days=1)] = f"{name} (observed)"
        else:
            days[day] = name
    return days


def closure_on(day: date) -> str | None:
    """The holiday the clinic is closed for on `day`, or None if it isn't a closure."""
    # Next year's New Year's Day can be observed on December 31.
    return _closures(day.year).get(day) or _closures(day.year + 1).get(day)


def closures_between(start: date, end: date) -> list[tuple[date, str]]:
    days = []
    day = start
    while day <= end:
        if name := closure_on(day):
            days.append((day, name))
        day += timedelta(days=1)
    return days


def spoken_day(day: date) -> str:
    return f"{day:%A, %B} {day.day}"


def holiday_list() -> str:
    """ "New Year's Day, Memorial Day, ... and Christmas Day" """
    return ", ".join(HOLIDAY_NAMES[:-1]) + " and " + HOLIDAY_NAMES[-1]


def holiday_policy() -> str:
    return (
        f"We're closed on {holiday_list()}. When one of those falls on a weekend, "
        "we close on the nearest weekday instead."
    )


def upcoming_closures(today: date, days: int = 60) -> str:
    """A sentence naming the closures in the next `days` days, or "" if there are none."""
    found = closures_between(today, today + timedelta(days=days))
    if not found:
        return ""
    names = [f"{spoken_day(d)} ({n})" for d, n in found]
    joined = names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]
    return f"Our next {'closure is' if len(names) == 1 else 'closures are'} {joined}."
