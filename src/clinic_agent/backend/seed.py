"""Deterministic synthetic seed data. All people here are fictional.

Given the same reference date, `reset_database` always produces a
byte-identical database, so evaluation runs are reproducible.

Usage:
    uv run python -m clinic_agent.backend.seed                 # reference date = today
    uv run python -m clinic_agent.backend.seed --date 2027-01-04
"""

from __future__ import annotations

import argparse
import random
import sqlite3
from datetime import date, datetime, time, timedelta

from clinic_agent.backend.db import connect, drop_all, init_schema, transaction
from clinic_agent.clinic_calendar import closure_on
from clinic_agent.clock import CLINIC_TZ, SystemClock, clinic_today, from_iso, local_to_utc, to_iso_utc
from clinic_agent.config import load_settings

RNG_SEED = 42
BUSINESS_DAYS = 10  # two working weeks
SLOT_MINUTES = 30
CLINIC_OPEN, LUNCH_START, LUNCH_END, CLINIC_CLOSE = time(8), time(12), time(13), time(17)
BLOCKED_FRACTION = 0.30

# Patel / Patil are deliberately confusable, both visually and acoustically.
PROVIDERS = [
    ("Priya", "Patel", "Dr. Priya Patel", "Family Medicine"),
    ("Rajiv", "Patil", "Dr. Rajiv Patil", "Family Medicine"),
    ("James", "Okafor", "Dr. James Okafor", "Family Medicine"),
]

# (first, last, dob, phone). Phones use the fictional 555-01xx range.
# Notable cases: two Maria Garcias with different DOBs; names that STT
# commonly mangles (Siobhan, Nguyen, Katherine/Catherine).
PATIENTS = [
    ("Maria", "Garcia", "1985-03-14", "555-0101"),
    ("Maria", "Garcia", "1990-07-22", "555-0102"),
    ("James", "Wilson", "1972-11-02", "555-0103"),
    ("Aisha", "Khan", "1995-05-30", "555-0104"),
    ("David", "Nguyen", "1968-09-18", "555-0105"),
    ("Emily", "Johnson", "2001-01-09", "555-0106"),
    ("Robert", "Brown", "1955-12-24", "555-0107"),
    ("Siobhan", "Murphy", "1988-04-17", "555-0108"),
    ("Katherine", "Lee", "1979-08-05", "555-0109"),
    ("Catherine", "Li", "1983-02-11", "555-0110"),
    ("Michael", "Thompson", "1964-06-28", "555-0111"),
    ("Sofia", "Rossi", "1998-10-03", "555-0112"),
    ("Daniel", "Kim", "1991-12-15", "555-0113"),
    ("Olivia", "Martinez", "1976-03-22", "555-0114"),
    ("Ethan", "Clarke", "2003-07-07", "555-0115"),
    ("Grace", "Okonkwo", "1959-01-30", "555-0116"),
    ("Lucas", "Silva", "1987-09-09", "555-0117"),
    ("Hannah", "Schmidt", "1993-11-21", "555-0118"),
    ("Benjamin", "Adams", "1970-05-12", "555-0119"),
    ("Zoe", "Patterson", "2000-02-29", "555-0120"),
]

# Existing appointments for reschedule/cancel scenarios:
# (patient index, business-day offset, local time, provider last name, visit type)
# James Wilson and Robert Brown have two appointments each (ambiguous references).
SCENARIO_APPOINTMENTS = [
    (0, 2, time(10, 0), "Patel", "follow_up"),
    (1, 3, time(9, 0), "Okafor", "sick_visit"),
    (2, 1, time(9, 0), "Patel", "annual_physical"),
    (2, 6, time(15, 30), "Patil", "follow_up"),
    (3, 4, time(11, 0), "Patil", "sick_visit"),
    (4, 5, time(9, 30), "Okafor", "follow_up"),
    (5, 7, time(13, 30), "Patel", "follow_up"),
    (6, 2, time(16, 0), "Patil", "follow_up"),
    (6, 8, time(10, 30), "Patel", "annual_physical"),
]


def business_days(start: date, count: int) -> list[date]:
    """Weekdays the clinic is open, skipping holiday closures (CP8)."""
    days: list[date] = []
    day = start
    while len(days) < count:
        if day.weekday() < 5 and not closure_on(day):
            days.append(day)
        day += timedelta(days=1)
    return days


def slot_times() -> list[time]:
    times: list[time] = []
    minutes = CLINIC_OPEN.hour * 60
    while minutes < CLINIC_CLOSE.hour * 60:
        t = time(minutes // 60, minutes % 60)
        if not (LUNCH_START <= t < LUNCH_END):
            times.append(t)
        minutes += SLOT_MINUTES
    return times


def _created_at(reference_date: date) -> str:
    return to_iso_utc(local_to_utc(reference_date - timedelta(days=7), time(9)))


def seed(conn: sqlite3.Connection, reference_date: date) -> None:
    created_at = _created_at(reference_date)
    with transaction(conn):
        conn.executemany(
            "INSERT INTO providers (first_name, last_name, display_name, specialty) VALUES (?,?,?,?)",
            PROVIDERS,
        )
        conn.executemany(
            "INSERT INTO patients (first_name, last_name, dob, phone, created_at) VALUES (?,?,?,?,?)",
            [(*p, created_at) for p in PATIENTS],
        )
        _add_schedule(conn, reference_date)


def _add_schedule(conn: sqlite3.Connection, reference_date: date) -> None:
    """Two weeks of slots and the scenario appointments. Runs inside the caller's transaction."""
    rng = random.Random(RNG_SEED)
    days = business_days(reference_date, BUSINESS_DAYS)
    created_at = _created_at(reference_date)
    provider_ids = {row["last_name"]: row["id"] for row in conn.execute("SELECT id, last_name FROM providers")}
    scenario_keys = {
        (provider_ids[prov], days[offset], t) for _, offset, t, prov, _ in SCENARIO_APPOINTMENTS
    }

    for provider_id in sorted(provider_ids.values()):
        for day_index, day in enumerate(days):
            for t in slot_times():
                start = local_to_utc(day, t)
                end = start + timedelta(minutes=SLOT_MINUTES)
                blocked = rng.random() < BLOCKED_FRACTION
                # Dr. Okafor has no afternoon availability in week one, which
                # supports "no acceptable availability" scenarios.
                if provider_id == provider_ids["Okafor"] and day_index < 5 and t >= LUNCH_END:
                    blocked = True
                if (provider_id, day, t) in scenario_keys:
                    blocked = False
                conn.execute(
                    "INSERT INTO slots (provider_id, start_utc, end_utc, is_blocked) VALUES (?,?,?,?)",
                    (provider_id, to_iso_utc(start), to_iso_utc(end), int(blocked)),
                )

    for patient_index, offset, t, prov, visit_type in SCENARIO_APPOINTMENTS:
        slot_id = conn.execute(
            "SELECT id FROM slots WHERE provider_id = ? AND start_utc = ?",
            (provider_ids[prov], to_iso_utc(local_to_utc(days[offset], t))),
        ).fetchone()["id"]
        conn.execute(
            "INSERT INTO appointments (patient_id, slot_id, visit_type, status, created_at, updated_at)"
            " VALUES (?,?,?,'booked',?,?)",
            (patient_index + 1, slot_id, visit_type, created_at, created_at),
        )


def extend_expired_schedule(conn: sqlite3.Connection, now: datetime) -> bool:
    """Add a new schedule if no slot is left in the future. Existing records are kept.

    The seed covers two weeks, so a demo restarted later had nothing to book
    and no appointments to change. Returns whether anything was added.
    """
    with transaction(conn):
        last = conn.execute("SELECT MAX(start_utc) FROM slots").fetchone()[0]
        if last is not None and last > to_iso_utc(now):
            return False
        start = now.astimezone(CLINIC_TZ).date()
        if last is not None and from_iso(last).astimezone(CLINIC_TZ).date() == start:
            start += timedelta(days=1)  # today's slots exist already
        _add_schedule(conn, start)
    return True


def reset_database(conn: sqlite3.Connection, reference_date: date) -> None:
    """Drop everything and rebuild the known seed state."""
    drop_all(conn)
    init_schema(conn)
    seed(conn, reference_date)


def main() -> None:
    parser = argparse.ArgumentParser(description="Reset the clinic database to its seed state.")
    parser.add_argument("--date", type=date.fromisoformat, help="clinic-local reference date (default: today)")
    args = parser.parse_args()
    settings = load_settings()
    ref = args.date or settings.reference_date or clinic_today(SystemClock())
    settings.db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = connect(settings.db_path)
    reset_database(conn, ref)
    print(f"Seeded {settings.db_path} with reference date {ref} ({CLINIC_TZ.key})")


if __name__ == "__main__":
    main()
