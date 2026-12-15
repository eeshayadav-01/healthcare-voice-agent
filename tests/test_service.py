from datetime import date, datetime, timedelta

import pytest

from clinic_agent.backend.models import ClinicError, ErrorCode
from clinic_agent.clock import CLINIC_TZ, from_iso

from .conftest import REF_DATE, SEARCH_END, booked_count, free_slot_ids


def code_of(fn, *args, **kwargs) -> ErrorCode:
    with pytest.raises(ClinicError) as exc:
        fn(*args, **kwargs)
    return exc.value.code


# ----------------------------------------------------------------- identity


def test_verify_matches_name_and_dob_ignoring_case_and_titles(service):
    assert service.verify_patient("maria GARCIA", date(1985, 3, 14))["patient_id"] == 1
    assert service.verify_patient("Ms. Maria Garcia", date(1990, 7, 22))["patient_id"] == 2


def test_verify_distinguishes_unknown_name_and_wrong_dob(service):
    assert code_of(service.verify_patient, "Maria Garcia", date(1985, 3, 15)) == ErrorCode.IDENTITY_VERIFICATION_FAILED
    assert code_of(service.verify_patient, "Nobody Here", date(1985, 3, 14)) == ErrorCode.PATIENT_NOT_FOUND


def test_verify_does_not_fuzzy_match_names(service):
    # A misheard name must fail and be clarified, not silently matched.
    assert code_of(service.verify_patient, "Mario Garcia", date(1985, 3, 14)) == ErrorCode.PATIENT_NOT_FOUND


def test_register_then_verify_and_reject_duplicate(service):
    new = service.register_patient("Test", "Person", date(1999, 9, 9), "555-0199")
    assert service.verify_patient("Test Person", date(1999, 9, 9))["patient_id"] == new["patient_id"]
    assert code_of(service.register_patient, "test", "PERSON", date(1999, 9, 9), "555-0199") == ErrorCode.PATIENT_ALREADY_EXISTS


@pytest.mark.xfail(strict=True, reason="Known defect (code review finding 4): registration and verification normalise names differently. Fix in CP6.")
@pytest.mark.parametrize(("first", "last"), [("Mary-Ann", "Smith"), ("Mary", "Ann Smith"), ("Mary Ann", "Smith.")])
def test_register_rejects_a_name_that_verifies_as_an_existing_patient(service, first, last):
    # Verification compares normalised full names, so registration must too.
    service.register_patient("Mary Ann", "Smith", date(1980, 1, 1), "555-0150")
    code = code_of(service.register_patient, first, last, date(1980, 1, 1), "555-0151")
    assert code == ErrorCode.PATIENT_ALREADY_EXISTS


@pytest.mark.xfail(strict=True, reason="Known defect (code review finding 4): registration and verification normalise names differently. Fix in CP6.")
def test_verify_refuses_when_several_records_match_name_and_dob(service, conn):
    # Records that bypassed registration (imports, staff entry) can still collide;
    # verification must not pick one of them.
    conn.executemany(
        "INSERT INTO patients (first_name, last_name, dob, phone, created_at) VALUES (?, ?, '1980-01-01', ?, ?)",
        [("Mary Ann", "Smith", "555-0150", "2026-01-01T00:00:00+00:00"),
         ("Mary-Ann", "Smith", "555-0151", "2026-01-01T00:00:00+00:00")],
    )
    with pytest.raises(ClinicError):
        service.verify_patient("Mary-Ann Smith", date(1980, 1, 1))


# ---------------------------------------------------------------- providers


@pytest.mark.parametrize(
    ("query", "status", "names"),
    [
        ("Dr. Patel", "ambiguous", {"Dr. Priya Patel", "Dr. Rajiv Patil"}),  # confusable surnames
        ("Patil", "ambiguous", {"Dr. Priya Patel", "Dr. Rajiv Patil"}),
        ("Priya Patel", "resolved", {"Dr. Priya Patel"}),
        ("Dr. Rajiv", "resolved", {"Dr. Rajiv Patil"}),
        ("Okafor", "resolved", {"Dr. James Okafor"}),
        ("Dr. Okafur", "ambiguous", {"Dr. James Okafor"}),  # likely mishearing: confirm, don't guess
        ("Priya Patil", "ambiguous", {"Dr. Priya Patel", "Dr. Rajiv Patil"}),  # conflicting parts
        ("Dr. Smith", "not_found", set()),
    ],
)
def test_resolve_provider(service, query, status, names):
    result = service.resolve_provider(query)
    assert result["status"] == status
    found = {result["provider"]["name"]} if status == "resolved" else {c["name"] for c in result["candidates"]}
    assert found == names


# -------------------------------------------------------------------- slots


def test_find_slots_returns_only_open_slots(service, conn):
    result = service.find_slots(start_date=REF_DATE, end_date=SEARCH_END, limit=20)
    assert result["total_available"] > 0
    for s in result["slots"]:
        assert service.get_slot(s["slot_id"])["availability"] == "available"
    booked = {r[0] for r in conn.execute("SELECT slot_id FROM appointments WHERE status='booked'")}
    assert not booked & {s["slot_id"] for s in result["slots"]}


@pytest.mark.parametrize("part", ["morning", "afternoon"])
def test_find_slots_part_of_day(service, part):
    for s in service.find_slots(start_date=REF_DATE, end_date=SEARCH_END, part_of_day=part, limit=20)["slots"]:
        hour = from_iso(s["start_utc"]).astimezone(CLINIC_TZ).hour
        assert (hour < 12) == (part == "morning")


def test_find_slots_excludes_past_slots(service, clock):
    clock.advance(timedelta(hours=5, minutes=30))  # 12:30 local on day one
    for s in service.find_slots(start_date=REF_DATE, end_date=REF_DATE, limit=20)["slots"]:
        assert from_iso(s["start_utc"]) > clock.now()


def test_find_slots_validates_range(service):
    assert code_of(service.find_slots, start_date=SEARCH_END, end_date=REF_DATE) == ErrorCode.VALIDATION_ERROR
    assert code_of(service.find_slots, start_date=REF_DATE, end_date=REF_DATE + timedelta(days=60)) == ErrorCode.VALIDATION_ERROR
    assert code_of(service.find_slots, start_date=REF_DATE, end_date=SEARCH_END, provider_id=999) == ErrorCode.PROVIDER_NOT_FOUND


def test_spoken_format(service):
    slot = service.find_slots(start_date=REF_DATE, end_date=REF_DATE, limit=1)["slots"][0]
    local = datetime.fromisoformat(slot["start_local"])
    assert slot["spoken"].startswith(f"Monday, January 4 at {local.hour % 12 or 12}")


# ------------------------------------------------------------------ booking


def test_book_and_idempotent_replay(service, conn):
    slot = free_slot_ids(service)[0]
    first = service.book(patient_id=10, slot_id=slot, visit_type="follow_up", idempotency_key="key-book-1")
    again = service.book(patient_id=10, slot_id=slot, visit_type="follow_up", idempotency_key="key-book-1")
    assert first["replayed"] is False and again["replayed"] is True
    assert again["appointment"]["appointment_id"] == first["appointment"]["appointment_id"]
    assert booked_count(conn, 10) == 1


def test_idempotency_key_reuse_for_different_request_is_rejected(service):
    a, b = free_slot_ids(service, 2)
    service.book(patient_id=10, slot_id=a, visit_type="follow_up", idempotency_key="key-reuse-1")
    assert code_of(service.book, patient_id=10, slot_id=b, visit_type="follow_up", idempotency_key="key-reuse-1") == ErrorCode.IDEMPOTENCY_CONFLICT


def test_double_booking_rejected(service, conn):
    slot = free_slot_ids(service)[0]
    service.book(patient_id=10, slot_id=slot, visit_type="follow_up", idempotency_key="key-a-00001")
    assert code_of(service.book, patient_id=11, slot_id=slot, visit_type="follow_up", idempotency_key="key-b-00001") == ErrorCode.SLOT_ALREADY_TAKEN
    assert booked_count(conn, 11) == 0


def test_book_unavailable_slots(service, conn, clock):
    blocked = conn.execute("SELECT id FROM slots WHERE is_blocked = 1 LIMIT 1").fetchone()[0]
    assert code_of(service.book, patient_id=10, slot_id=blocked, visit_type="follow_up", idempotency_key="key-blk-001") == ErrorCode.SLOT_UNAVAILABLE
    assert code_of(service.book, patient_id=10, slot_id=99999, visit_type="follow_up", idempotency_key="key-none-001") == ErrorCode.SLOT_UNAVAILABLE
    slot = free_slot_ids(service)[0]
    clock.advance(timedelta(days=30))
    assert code_of(service.book, patient_id=10, slot_id=slot, visit_type="follow_up", idempotency_key="key-past-001") == ErrorCode.SLOT_UNAVAILABLE


# ---------------------------------------------------------------- ownership


def test_list_appointments_is_scoped_to_patient(service):
    appts = service.list_appointments(3)
    assert [a["appointment_id"] for a in appts] == [3, 4]
    assert all(a["patient_id"] == 3 for a in appts)


def test_ownership_enforced_for_read_and_mutations(service, conn):
    slot = free_slot_ids(service)[0]
    # Appointment 1 belongs to patient 1; patient 2 must not touch it.
    assert code_of(service.get_appointment, 2, 1) == ErrorCode.UNAUTHORIZED_APPOINTMENT_ACCESS
    assert code_of(service.cancel, patient_id=2, appointment_id=1, idempotency_key="key-own-001") == ErrorCode.UNAUTHORIZED_APPOINTMENT_ACCESS
    assert code_of(service.reschedule, patient_id=2, appointment_id=1, new_slot_id=slot, idempotency_key="key-own-002") == ErrorCode.UNAUTHORIZED_APPOINTMENT_ACCESS
    assert service.get_appointment(1, 1)["status"] == "booked"


# ------------------------------------------------------ cancel and reschedule


def test_cancel_frees_slot_and_cannot_repeat(service):
    appt = service.get_appointment(1, 1)
    service.cancel(patient_id=1, appointment_id=1, idempotency_key="key-cxl-001")
    assert service.get_appointment(1, 1)["status"] == "cancelled"
    assert service.get_slot(appt["slot_id"])["availability"] == "available"
    assert code_of(service.cancel, patient_id=1, appointment_id=1, idempotency_key="key-cxl-002") == ErrorCode.APPOINTMENT_NOT_FOUND


def test_reschedule_moves_appointment(service):
    slot = free_slot_ids(service)[0]
    result = service.reschedule(patient_id=3, appointment_id=4, new_slot_id=slot, idempotency_key="key-rs-0001")
    new_id = result["appointment"]["appointment_id"]
    old = service.get_appointment(3, 4)
    assert old["status"] == "rescheduled"
    assert service.get_appointment(3, new_id)["slot_id"] == slot
    assert result["appointment"]["visit_type"] == old["visit_type"]


def test_reschedule_to_taken_slot_keeps_original(service, conn):
    taken_slot = service.get_appointment(1, 1)["slot_id"]
    assert code_of(service.reschedule, patient_id=3, appointment_id=4, new_slot_id=taken_slot, idempotency_key="key-rs-0002") == ErrorCode.SLOT_ALREADY_TAKEN
    assert service.get_appointment(3, 4)["status"] == "booked"
    assert booked_count(conn, 3) == 2


def test_reschedule_is_atomic_when_a_later_write_fails(service, conn):
    """Force a failure *after* the new booking is inserted; nothing may persist."""
    slot = free_slot_ids(service)[0]
    conn.execute(
        "CREATE TEMP TRIGGER fail_mark_rescheduled BEFORE UPDATE OF status ON appointments"
        " WHEN NEW.status = 'rescheduled' BEGIN SELECT RAISE(ABORT, 'injected failure'); END"
    )
    with pytest.raises(Exception, match="injected failure"):
        service.reschedule(patient_id=3, appointment_id=4, new_slot_id=slot, idempotency_key="key-rs-0003")
    assert service.get_appointment(3, 4)["status"] == "booked"
    assert service.get_slot(slot)["availability"] == "available"
    assert conn.execute("SELECT COUNT(*) FROM operations").fetchone()[0] == 0


def test_cannot_modify_past_appointment(service, clock):
    clock.advance(timedelta(days=30))
    assert code_of(service.cancel, patient_id=1, appointment_id=1, idempotency_key="key-past-002") == ErrorCode.VALIDATION_ERROR


def test_record_handoff(service, conn):
    result = service.record_handoff(session_id="sess_x", reason="caller_requested", summary={"k": "v"})
    row = conn.execute("SELECT * FROM handoffs WHERE id = ?", (result["handoff_id"],)).fetchone()
    assert row["reason"] == "caller_requested"


def test_verify_flags_near_match_only_with_same_dob(service):
    with pytest.raises(ClinicError) as exc:
        service.verify_patient("Catherine Lee", date(1979, 8, 5))
    assert exc.value.details == {"near_match": True}
    with pytest.raises(ClinicError) as exc:
        service.verify_patient("Catherine Lee", date(1979, 8, 6))
    assert exc.value.details == {}
