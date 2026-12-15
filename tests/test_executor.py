"""Conversation-level invariants enforced by ToolExecutor + SessionState.

These tests act as the LLM: they call tools the way Claude would, including
the mistakes we must defend against (skipping verification, confirming early,
repeating calls, passing someone else's IDs).
"""

import httpx
import pytest

from clinic_agent.backend.db import connect

from .conftest import JAMES, MARIA_1, MARIA_2, REF_DATE, SEARCH_END, FaultyTransport, booked_count, free_slot_ids, make_executor

pytestmark = pytest.mark.anyio


def code(result: dict) -> str | None:
    return (result.get("error") or {}).get("code")


async def propose_booking(ex, service, slot_id=None):
    await ex.execute("verify_patient", MARIA_1)
    slot_id = slot_id or free_slot_ids(service)[0]
    result = await ex.execute("book_appointment", {"slot_id": slot_id, "visit_type": "follow_up"})
    assert result["status"] == "awaiting_confirmation"
    return result


# ----------------------------------------------------------- verification


@pytest.mark.parametrize(
    ("tool", "args"),
    [
        ("get_appointments", {}),
        ("book_appointment", {"slot_id": 1, "visit_type": "follow_up"}),
        ("reschedule_appointment", {"appointment_id": 1, "new_slot_id": 2}),
        ("cancel_appointment", {"appointment_id": 1}),
    ],
)
async def test_patient_data_and_mutations_require_verification(executor, tool, args):
    assert code(await executor.execute(tool, args)) == "NOT_VERIFIED"


async def test_llm_cannot_supply_patient_id(executor):
    await executor.execute("verify_patient", MARIA_1)
    for tool, args in [
        ("get_appointments", {"patient_id": 3}),
        ("book_appointment", {"patient_id": 3, "slot_id": 1, "visit_type": "follow_up"}),
        ("cancel_appointment", {"patient_id": 3, "appointment_id": 3}),
    ]:
        result = await executor.execute(tool, args)
        assert code(result) == "VALIDATION_ERROR"
        assert "patient_id" in result["error"]["message"]


async def test_verify_success_exposes_no_patient_id(executor):
    result = await executor.execute("verify_patient", MARIA_1)
    assert result == {"ok": True, "verified": True, "first_name": "Maria"}
    assert executor.state.verified_patient_id == 1


async def test_verify_failures_are_indistinguishable(executor):
    unknown = await executor.execute("verify_patient", {"full_name": "Nobody Here", "date_of_birth": "1980-01-01"})
    wrong_dob = await executor.execute("verify_patient", {"full_name": "Maria Garcia", "date_of_birth": "1985-03-15"})
    assert code(unknown) == code(wrong_dob) == "IDENTITY_VERIFICATION_FAILED"
    assert unknown["error"]["message"] == wrong_dob["error"]["message"]


async def test_two_failed_verifications_lock_verification(executor):
    bad = {"full_name": "Maria Garcia", "date_of_birth": "1985-03-15"}
    first = await executor.execute("verify_patient", bad)
    second = await executor.execute("verify_patient", bad)
    assert (first["attempts_remaining"], second["attempts_remaining"]) == (1, 0)
    # Even correct details are refused now: the agent must offer a human.
    third = await executor.execute("verify_patient", MARIA_1)
    assert code(third) == "MAX_ATTEMPTS_EXCEEDED"
    assert not executor.state.is_verified


async def test_success_resets_failure_counter(executor):
    await executor.execute("verify_patient", {"full_name": "Maria Garcia", "date_of_birth": "1985-03-15"})
    assert (await executor.execute("verify_patient", MARIA_1))["verified"]
    assert executor.state.failures["verify_identity"] == 0


async def test_identity_change_clears_verification_and_pending(executor, service):
    first = await propose_booking(executor, service)
    executor.state.mark_presented()
    await executor.execute("verify_patient", JAMES)
    assert executor.state.verified_patient_id == 3
    assert executor.state.pending is None
    assert executor.state.invalidated[first["operation_id"]] == "identity_changed"
    stale = await executor.execute("confirm_operation", {"operation_id": first["operation_id"]}, caller_affirmed=True)
    assert code(stale) == "STALE_CONFIRMATION"


async def test_failed_attempt_as_someone_else_ends_previous_identity(executor):
    await executor.execute("verify_patient", MARIA_1)
    await executor.execute("verify_patient", {"full_name": "James Wilson", "date_of_birth": "1999-01-01"})
    assert not executor.state.is_verified
    assert code(await executor.execute("get_appointments", {})) == "NOT_VERIFIED"


async def test_same_name_different_dob_is_a_different_patient(executor):
    await executor.execute("verify_patient", MARIA_2)
    appts = (await executor.execute("get_appointments", {}))["appointments"]
    assert [a["appointment_id"] for a in appts] == [2]


# --------------------------------------------------------------- ownership


async def test_appointments_are_scoped_and_minimal(executor):
    await executor.execute("verify_patient", JAMES)
    appts = (await executor.execute("get_appointments", {}))["appointments"]
    assert [a["appointment_id"] for a in appts] == [3, 4]
    assert all("patient_id" not in a for a in appts)


async def test_cannot_touch_another_patients_appointment(executor, service):
    await executor.execute("verify_patient", MARIA_1)
    slot = free_slot_ids(service)[0]
    cancel = await executor.execute("cancel_appointment", {"appointment_id": 3})
    resched = await executor.execute("reschedule_appointment", {"appointment_id": 3, "new_slot_id": slot})
    assert code(cancel) == code(resched) == "UNAUTHORIZED_APPOINTMENT_ACCESS"
    assert "James" not in cancel["error"]["message"]
    assert executor.state.pending is None
    assert any(e["event"] == "unauthorized_access_attempt" for e in executor.state.events)


# ------------------------------------------------------------ confirmation


async def test_proposal_does_not_write(executor, service, conn):
    await propose_booking(executor, service)
    assert booked_count(conn, 1) == 1  # only the seeded appointment


async def test_full_booking_requires_presentation_and_affirmation(executor, service, conn):
    op = await propose_booking(executor, service)
    op_id = {"operation_id": op["operation_id"]}
    assert "with Dr." in op["read_back"]

    not_presented = await executor.execute("confirm_operation", op_id, caller_affirmed=True)
    assert code(not_presented) == "CONFIRMATION_REQUIRED"

    executor.state.mark_presented()
    not_affirmed = await executor.execute("confirm_operation", op_id, caller_affirmed=False)
    assert code(not_affirmed) == "CONFIRMATION_REQUIRED"
    assert booked_count(conn, 1) == 1

    done = await executor.execute("confirm_operation", op_id, caller_affirmed=True)
    assert done["status"] == "completed"
    assert done["booked"]["when"] in op["read_back"]
    assert booked_count(conn, 1) == 2


async def test_interrupted_read_back_cannot_be_confirmed(executor, service, conn):
    """Voice: the caller barged in, so the read-back never completed (presented stays False)."""
    op = await propose_booking(executor, service)
    result = await executor.execute("confirm_operation", {"operation_id": op["operation_id"]}, caller_affirmed=True)
    assert code(result) == "CONFIRMATION_REQUIRED"
    assert booked_count(conn, 1) == 1


async def test_changing_details_invalidates_previous_confirmation(executor, service, conn):
    slot_a, slot_b = free_slot_ids(service, 2)
    op_a = await propose_booking(executor, service, slot_a)
    executor.state.mark_presented()
    op_b = await executor.execute("book_appointment", {"slot_id": slot_b, "visit_type": "follow_up"})
    assert op_b["operation_id"] != op_a["operation_id"]

    stale = await executor.execute("confirm_operation", {"operation_id": op_a["operation_id"]}, caller_affirmed=True)
    assert code(stale) == "STALE_CONFIRMATION"
    # The new proposal has not been read back yet: its confirmation can't carry over.
    early = await executor.execute("confirm_operation", {"operation_id": op_b["operation_id"]}, caller_affirmed=True)
    assert code(early) == "CONFIRMATION_REQUIRED"
    assert booked_count(conn, 1) == 1


async def test_visit_type_change_also_invalidates(executor, service):
    slot = free_slot_ids(service)[0]
    op_a = await propose_booking(executor, service, slot)
    op_b = await executor.execute("book_appointment", {"slot_id": slot, "visit_type": "sick_visit"})
    assert op_b["operation_id"] != op_a["operation_id"]


async def test_repeated_identical_proposal_is_not_a_new_operation(executor, service):
    slot = free_slot_ids(service)[0]
    op = await propose_booking(executor, service, slot)
    executor.state.mark_presented()
    again = await executor.execute("book_appointment", {"slot_id": slot, "visit_type": "follow_up"})
    assert again["operation_id"] == op["operation_id"]
    assert executor.state.pending.presented is True


async def test_duplicate_confirm_executes_once(executor, service, conn):
    op = await propose_booking(executor, service)
    executor.state.mark_presented()
    args = {"operation_id": op["operation_id"]}
    first = await executor.execute("confirm_operation", args, caller_affirmed=True)
    second = await executor.execute("confirm_operation", args, caller_affirmed=True)
    assert first["status"] == "completed"
    assert code(second) == "DUPLICATE_OPERATION"
    assert second["original_result"]["booked"] == first["booked"]
    assert booked_count(conn, 1) == 2


async def test_made_up_operation_id_is_rejected(executor, service, conn):
    await propose_booking(executor, service)
    executor.state.mark_presented()
    result = await executor.execute("confirm_operation", {"operation_id": "op_invented"}, caller_affirmed=True)
    assert code(result) == "STALE_CONFIRMATION"
    assert booked_count(conn, 1) == 1


# ---------------------------------------------------- races and failures


async def test_slot_taken_between_proposal_and_confirmation(executor, service, conn):
    slot = free_slot_ids(service)[0]
    op = await propose_booking(executor, service, slot)
    executor.state.mark_presented()
    service.book(patient_id=12, slot_id=slot, visit_type="follow_up", idempotency_key="someone-else-1")

    result = await executor.execute("confirm_operation", {"operation_id": op["operation_id"]}, caller_affirmed=True)
    assert code(result) == "SLOT_ALREADY_TAKEN"
    assert "Nothing was booked" in result["error"]["message"]
    assert executor.state.pending is None
    assert booked_count(conn, 1) == 1


async def test_backend_failure_is_never_reported_as_success_and_retry_is_safe(app, faq, clock, service, db_path):
    transport = FaultyTransport(httpx.ASGITransport(app=app), "/appointments", mode="before")
    ex = make_executor(app, faq, clock, transport)
    op = await propose_booking(ex, service)
    ex.state.mark_presented()
    args = {"operation_id": op["operation_id"]}

    failed = await ex.execute("confirm_operation", args, caller_affirmed=True)
    assert failed["ok"] is False and code(failed) == "BACKEND_FAILURE"
    assert "Do not tell the caller it succeeded" in failed["error"]["message"]
    assert ex.state.pending is not None  # kept for a safe retry
    check = connect(db_path)
    assert booked_count(check, 1) == 1

    retried = await ex.execute("confirm_operation", args, caller_affirmed=True)
    assert retried["status"] == "completed"
    assert booked_count(check, 1) == 2


async def test_timeout_after_commit_does_not_double_book(app, faq, clock, service, db_path):
    """The backend committed but the response was lost; the retry must replay, not re-book."""
    transport = FaultyTransport(httpx.ASGITransport(app=app), "/appointments", mode="after")
    ex = make_executor(app, faq, clock, transport)
    op = await propose_booking(ex, service)
    ex.state.mark_presented()
    args = {"operation_id": op["operation_id"]}

    assert code(await ex.execute("confirm_operation", args, caller_affirmed=True)) == "BACKEND_FAILURE"
    check = connect(db_path)
    assert booked_count(check, 1) == 2  # it did commit

    retried = await ex.execute("confirm_operation", args, caller_affirmed=True)
    assert retried["status"] == "completed"
    assert booked_count(check, 1) == 2  # still exactly one new booking


async def test_backend_unreachable_on_read(app, faq, clock):
    transport = FaultyTransport(httpx.ASGITransport(app=app), "/patients", mode="before")
    ex = make_executor(app, faq, clock, transport)
    result = await ex.execute("verify_patient", MARIA_1)
    assert code(result) == "BACKEND_FAILURE"
    assert ex.state.failures["verify_identity"] == 0  # an outage is not a failed verification


# ------------------------------------------------- reschedule and cancel


async def test_reschedule_flow(executor, service):
    await executor.execute("verify_patient", JAMES)
    slot = free_slot_ids(service)[0]
    op = await executor.execute("reschedule_appointment", {"appointment_id": 4, "new_slot_id": slot})
    assert op["read_back"].startswith("move your follow-up visit with Dr. Rajiv Patil")
    executor.state.mark_presented()
    done = await executor.execute("confirm_operation", {"operation_id": op["operation_id"]}, caller_affirmed=True)
    assert done["previous"]["appointment_id"] == 4
    assert service.get_appointment(3, 4)["status"] == "rescheduled"
    appts = (await executor.execute("get_appointments", {}))["appointments"]
    assert 4 not in [a["appointment_id"] for a in appts]


async def test_cancel_flow(executor, service):
    await executor.execute("verify_patient", MARIA_1)
    op = await executor.execute("cancel_appointment", {"appointment_id": 1})
    assert op["read_back"].startswith("cancel your follow-up visit with Dr. Priya Patel")
    executor.state.mark_presented()
    done = await executor.execute("confirm_operation", {"operation_id": op["operation_id"]}, caller_affirmed=True)
    assert done["cancelled"]["appointment_id"] == 1
    assert service.get_appointment(1, 1)["status"] == "cancelled"


async def test_cannot_cancel_already_cancelled(executor, service):
    service.cancel(patient_id=1, appointment_id=1, idempotency_key="pre-cancel-1")
    await executor.execute("verify_patient", MARIA_1)
    assert code(await executor.execute("cancel_appointment", {"appointment_id": 1})) == "APPOINTMENT_NOT_FOUND"


async def test_repeated_backend_failures_tell_the_model_to_stop_retrying(app, faq, clock):
    # Found in live testing: during an outage the model retried every tool and
    # one caller turn took over 10 s before it apologised.
    from clinic_agent.web.server import FaultSwitch

    switch = FaultSwitch(httpx.ASGITransport(app=app))
    switch.down = True
    ex = make_executor(app, faq, clock, transport=switch)
    first = await ex.execute("verify_patient", MARIA_1)
    assert code(first) == "BACKEND_FAILURE" and "appears to be down" not in first["error"]["message"]
    second = await ex.execute("find_slots", {"visit_type": "follow_up", "start_date": str(REF_DATE), "end_date": str(SEARCH_END)})
    assert code(second) == "BACKEND_FAILURE"
    assert "appears to be down" in second["error"]["message"] and second["error"]["retryable"] is False

    switch.down = False  # recovery resets the streak
    assert (await ex.execute("find_slots", {"visit_type": "follow_up", "start_date": str(REF_DATE), "end_date": str(SEARCH_END)}))["ok"]
    switch.down = True
    again = await ex.execute("verify_patient", MARIA_1)
    assert "appears to be down" not in again["error"]["message"]


# ------------------------------------------------- safety and handoff


async def test_emergency_blocks_pending_mutation(executor, service, conn):
    op = await propose_booking(executor, service)
    executor.state.mark_presented()
    executor.state.flag_emergency()
    result = await executor.execute("confirm_operation", {"operation_id": op["operation_id"]}, caller_affirmed=True)
    assert code(result) == "STALE_CONFIRMATION"
    assert booked_count(conn, 1) == 1


@pytest.mark.parametrize(
    ("tool", "args"),
    [
        ("book_appointment", {"slot_id": None, "visit_type": "sick_visit"}),
        ("reschedule_appointment", {"appointment_id": 1, "new_slot_id": None}),
        ("cancel_appointment", {"appointment_id": 1}),
    ],
)
async def test_no_new_proposals_after_an_emergency(executor, service, conn, tool, args):
    # Found in live testing: after the fixed 911 reply, "book it anyway" led the
    # model to make a fresh proposal and ask "Shall I go ahead?".
    await executor.execute("verify_patient", MARIA_1)
    executor.state.flag_emergency()
    slot = free_slot_ids(service)[0]
    args = {k: (slot if v is None else v) for k, v in args.items()}
    result = await executor.execute(tool, args)
    assert code(result) == "EMERGENCY_ACTIVE"
    assert "911" in result["error"]["message"]
    assert executor.state.pending is None
    assert booked_count(conn, 1) == 1


async def test_transfer_records_structured_handoff_from_trusted_state(executor, service, conn):
    await propose_booking(executor, service)
    result = await executor.execute(
        "transfer_to_staff",
        {
            "reason": "caller_requested",
            "caller_intent": "Book a follow-up",
            "steps_attempted": ["verified identity", "offered two times"],
            "outstanding_issue": "Caller wants to speak to a person about billing",
        },
    )
    assert result["status"] == "handoff_recorded"
    assert "do not claim a staff member is on the line" in result["message"]
    assert executor.state.transferred and executor.state.pending is None
    row = conn.execute("SELECT * FROM handoffs").fetchone()
    assert row["session_id"] == executor.state.session_id
    assert '"verified_patient_id": 1' in row["summary_json"]


async def test_transfer_reason_is_validated(executor):
    result = await executor.execute(
        "transfer_to_staff", {"reason": "bored", "caller_intent": "x", "outstanding_issue": "y"}
    )
    assert code(result) == "VALIDATION_ERROR"


# ----------------------------------------------------------- slots and faq


async def test_find_slots_ambiguous_provider(executor):
    result = await executor.execute(
        "find_slots",
        {"visit_type": "follow_up", "start_date": str(REF_DATE), "end_date": str(SEARCH_END), "provider": "Dr. Patel"},
    )
    assert code(result) == "AMBIGUOUS_PROVIDER"
    assert set(result["candidates"]) == {"Dr. Priya Patel", "Dr. Rajiv Patil"}


async def test_find_slots_resolved_provider(executor):
    result = await executor.execute(
        "find_slots",
        {"visit_type": "follow_up", "start_date": str(REF_DATE), "end_date": str(SEARCH_END), "provider": "Priya Patel", "part_of_day": "afternoon"},
    )
    assert result["provider"] == "Dr. Priya Patel"
    assert result["slots"] and all(s["provider"] == "Dr. Priya Patel" for s in result["slots"])
    assert all("PM" in s["when"] for s in result["slots"])


async def test_find_slots_no_availability_message(executor):
    result = await executor.execute(
        "find_slots",
        {"visit_type": "follow_up", "start_date": str(REF_DATE), "end_date": str(REF_DATE), "provider": "Okafor", "part_of_day": "afternoon"},
    )
    assert result["ok"] and result["slots"] == []
    assert "Offer different" in result["message"]


async def test_faq_not_found_tells_agent_to_offer_transfer(executor):
    result = await executor.execute("lookup_faq", {"question": "Do you offer acupuncture?"})
    assert result["found"] is False
    assert "offer a staff transfer" in result["message"]


async def test_unknown_tool_and_bad_arguments(executor):
    assert code(await executor.execute("delete_everything", {})) == "VALIDATION_ERROR"
    assert code(await executor.execute("book_appointment", {"slot_id": "abc", "visit_type": "follow_up"})) == "VALIDATION_ERROR"


# ------------------------------------------------- STT name errors (CP1)


async def test_misheard_name_with_matching_dob_asks_for_spelling(executor):
    # Seeded: Katherine Lee 1979-08-05 and Catherine Li 1983-02-11.
    res = await executor.execute("verify_patient", {"full_name": "Catherine Lee", "date_of_birth": "1979-08-05"})
    assert code(res) == "IDENTITY_VERIFICATION_FAILED"
    assert "spell" in res["error"]["message"]
    assert not executor.state.is_verified  # never verified on a fuzzy match
    ok = await executor.execute("verify_patient", {"full_name": "Katherine Lee", "date_of_birth": "1979-08-05"})
    assert ok["verified"] and ok["first_name"] == "Katherine"


async def test_no_spelling_hint_without_dob_match(executor):
    res = await executor.execute("verify_patient", {"full_name": "Catherine Lee", "date_of_birth": "1990-01-01"})
    assert code(res) == "IDENTITY_VERIFICATION_FAILED"
    assert "spell" not in res["error"]["message"]


async def test_list_providers_is_grounded_and_minimal(executor):
    res = await executor.execute("list_providers", {})
    assert [p["name"] for p in res["providers"]] == ["Dr. Priya Patel", "Dr. Rajiv Patil", "Dr. James Okafor"]
    assert set(res["providers"][0]) == {"name", "specialty"}
