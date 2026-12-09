from datetime import date, timedelta

from clinic_agent.backend.db import TABLES, connect
from clinic_agent.backend.seed import reset_database
from clinic_agent.clock import CLINIC_TZ, from_iso

from .conftest import REF_DATE, free_slot_ids


def dump(conn) -> dict:
    return {t: [tuple(r) for r in conn.execute(f"SELECT * FROM {t} ORDER BY rowid")] for t in TABLES}


def fresh_dump(tmp_path, name: str, ref: date = REF_DATE) -> dict:
    conn = connect(tmp_path / name)
    reset_database(conn, ref)
    data = dump(conn)
    conn.close()
    return data


def test_seed_counts(conn):
    count = lambda t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]  # noqa: E731
    assert count("providers") == 3
    assert count("patients") == 20
    assert count("slots") == 3 * 10 * 16  # providers x business days x 30-min slots (8-5, lunch off)
    assert count("appointments") == 9


def test_seed_is_deterministic(tmp_path):
    assert fresh_dump(tmp_path, "a.db") == fresh_dump(tmp_path, "b.db")


def test_reset_restores_known_state(tmp_path, conn, service):
    slot_id = free_slot_ids(service)[0]
    service.book(patient_id=10, slot_id=slot_id, visit_type="follow_up", idempotency_key="test-key-1")
    reset_database(conn, REF_DATE)
    assert dump(conn) == fresh_dump(tmp_path, "fresh.db")


def test_weekend_reference_date_starts_on_monday(tmp_path):
    saturday = date(2027, 1, 2)
    conn = connect(tmp_path / "w.db")
    reset_database(conn, saturday)
    first = from_iso(conn.execute("SELECT MIN(start_utc) FROM slots").fetchone()[0]).astimezone(CLINIC_TZ)
    assert first.date() == saturday + timedelta(days=2)
    assert first.hour == 8


def test_scenario_appointment_slots_are_not_blocked(conn):
    blocked = conn.execute(
        "SELECT COUNT(*) FROM appointments a JOIN slots s ON s.id = a.slot_id WHERE s.is_blocked = 1"
    ).fetchone()[0]
    assert blocked == 0


def test_okafor_has_no_afternoons_in_week_one(service):
    okafor = service.resolve_provider("James Okafor")["provider"]["provider_id"]
    result = service.find_slots(
        start_date=REF_DATE, end_date=REF_DATE + timedelta(days=4), provider_id=okafor, part_of_day="afternoon"
    )
    assert result["total_available"] == 0
