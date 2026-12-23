"""Race conditions, using real threads with separate SQLite connections."""

import sqlite3
import threading

import pytest

from clinic_agent.backend.db import connect
from clinic_agent.backend.models import ClinicError
from clinic_agent.backend.service import ClinicService

from .conftest import booked_count, free_slot_ids

N_THREADS = 8


def run_concurrently(db_path, clock, task) -> list:
    barrier = threading.Barrier(N_THREADS)
    results: list = [None] * N_THREADS

    def worker(i: int) -> None:
        conn = connect(db_path)
        svc = ClinicService(conn, clock)
        barrier.wait()  # release all threads at once to maximise contention
        try:
            results[i] = ("ok", task(svc, i))
        except ClinicError as exc:
            results[i] = ("error", exc.code)
        except Exception as exc:  # anything else (e.g. "database is locked") is a test failure
            results[i] = ("crash", repr(exc))
        finally:
            conn.close()

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(N_THREADS)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return results


def test_concurrent_bookings_of_same_slot_exactly_one_wins(db_path, clock, service, conn):
    slot = free_slot_ids(service)[0]
    results = run_concurrently(
        db_path,
        clock,
        lambda svc, i: svc.book(patient_id=10 + i, slot_id=slot, visit_type="follow_up", idempotency_key=f"race-key-{i}"),
    )
    outcomes = [r[0] for r in results]
    assert outcomes.count("ok") == 1, results
    assert all(r == ("error", "SLOT_ALREADY_TAKEN") for r in results if r[0] != "ok"), results
    assert conn.execute("SELECT COUNT(*) FROM appointments WHERE slot_id = ? AND status='booked'", (slot,)).fetchone()[0] == 1


def test_concurrent_retries_with_same_key_execute_once(db_path, clock, service, conn):
    slot = free_slot_ids(service)[0]
    results = run_concurrently(
        db_path,
        clock,
        lambda svc, i: svc.book(patient_id=10, slot_id=slot, visit_type="follow_up", idempotency_key="same-key-123"),
    )
    assert all(r[0] == "ok" for r in results), results
    assert sum(1 for r in results if r[1]["replayed"] is False) == 1
    assert len({r[1]["appointment"]["appointment_id"] for r in results}) == 1
    assert booked_count(conn, 10) == 1


def test_database_constraint_blocks_double_booking_without_app_code(conn):
    """The partial unique index holds even if application checks are bypassed."""
    slot_id, = conn.execute("SELECT slot_id FROM appointments WHERE status='booked' LIMIT 1").fetchone()
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO appointments (patient_id, slot_id, visit_type, status, created_at, updated_at)"
            " VALUES (10, ?, 'follow_up', 'booked', 'x', 'x')",
            (slot_id,),
        )
