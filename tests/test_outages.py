"""CP7 outages: a bounded automatic retry, and a retry the caller asks for.

Manual test issue 5: the failure message said "retry confirm_operation once",
the model had already retried, and it refused the caller's later "try again"
after the backend recovered. Under CP6 a caller-requested retry also had to
re-propose with a new idempotency key, so if the first attempt had in fact
committed, the retry reported "that time is already taken".

Since CP7:
  * the executor retries a failed commit once, itself, with the same key;
  * a failure is classified as "not sent" or "outcome unknown";
  * after a new caller turn, re-proposing first checks whether an
    outcome-unknown attempt committed, then rechecks availability and needs
    a fresh read-back and yes, reusing the original key.
Also PR #1 review findings 7 (client timeouts ignored by the in-process
transport) and 8 (turn deadline labels a possibly-committed confirm "Not
executed").
"""

import asyncio
import json
import time

import httpx
import pytest

from clinic_agent.tools.client import ClinicClient
from clinic_agent.tools.executor import NO_STAFF_MESSAGES, OUTAGE_STEP
from clinic_agent.web.server import FaultSwitch

from .conftest import JAMES, FaultyTransport, booked_count, confirm, free_slot_ids, make_executor, verify
from .test_engine import assert_history_valid, make_engine, pending_id, propose
from .test_executor import code, propose_booking

pytestmark = pytest.mark.anyio


class SlowTransport(httpx.AsyncBaseTransport):
    """Hangs on matching POSTs, before (request never arrives) or after forwarding (response lost)."""

    def __init__(self, inner, path_prefix: str, *, after: bool, delay: float = 10.0, times: int = 1) -> None:
        self.inner, self.path_prefix, self.after, self.delay, self.remaining = inner, path_prefix, after, delay, times

    async def handle_async_request(self, request):
        if self.remaining > 0 and request.method == "POST" and request.url.path.startswith(self.path_prefix):
            self.remaining -= 1
            if self.after:
                await self.inner.handle_async_request(request)
            await asyncio.sleep(self.delay)
        return await self.inner.handle_async_request(request)


class Counting(httpx.AsyncBaseTransport):
    def __init__(self, inner, path_prefix: str) -> None:
        self.inner, self.path_prefix, self.posts = inner, path_prefix, 0

    async def handle_async_request(self, request):
        if request.method == "POST" and request.url.path.startswith(self.path_prefix):
            self.posts += 1
        return await self.inner.handle_async_request(request)


def asgi(app):
    return httpx.ASGITransport(app=app)


def executor_with(app, faq, clock, transport, timeout_s=5.0):
    ex = make_executor(app, faq, clock, transport)
    ex.client.timeout_s = timeout_s
    return ex


# ------------------------------------------------------- client (finding 7)


async def test_client_timeout_applies_to_the_in_process_backend(app):
    slow = SlowTransport(asgi(app), "/appointments", after=False, delay=2.0)
    client = ClinicClient(httpx.AsyncClient(transport=slow, base_url="http://clinic.local"), timeout_s=0.1)
    started = time.perf_counter()
    res = await client.book(patient_id=1, slot_id=1, visit_type="follow_up", idempotency_key="op_timeout_test")
    assert time.perf_counter() - started < 1.0
    assert res.code == "BACKEND_FAILURE" and res.outcome_unknown  # timed out: it may have been written


@pytest.mark.parametrize(("mode", "unknown"), [("before", False), ("after", True)])
async def test_failures_say_whether_the_request_may_have_been_written(app, service, mode, unknown):
    client = ClinicClient(httpx.AsyncClient(transport=FaultyTransport(asgi(app), "/appointments", mode),
                                            base_url="http://clinic.local"))
    slot = free_slot_ids(service)[0]
    res = await client.book(patient_id=1, slot_id=slot, visit_type="follow_up", idempotency_key="op_classify_1")
    assert res.code == "BACKEND_FAILURE" and res.outcome_unknown is unknown


# ---------------------------------------- bounded automatic retry (same turn)


async def test_a_failure_before_the_write_is_retried_once_automatically(app, faq, clock, service, conn):
    ex = make_executor(app, faq, clock, FaultyTransport(asgi(app), "/appointments", "before", times=1))
    op = await propose_booking(ex, service)
    done = await confirm(ex, op["operation_id"])
    assert done["status"] == "completed" and booked_count(conn, 1) == 2


async def test_a_lost_response_is_resolved_by_the_automatic_retry(app, faq, clock, service, conn):
    ex = make_executor(app, faq, clock, FaultyTransport(asgi(app), "/appointments", "after", times=1))
    op = await propose_booking(ex, service)
    done = await confirm(ex, op["operation_id"])
    assert done["status"] == "completed"
    assert booked_count(conn, 1) == 2  # the retry replayed the first commit; it did not book again


async def test_the_automatic_retry_is_bounded_and_says_nothing_changed(app, faq, clock, service, conn):
    counter = Counting(FaultyTransport(asgi(app), "/appointments", "before", times=5), "/appointments")
    ex = make_executor(app, faq, clock, counter)
    op = await propose_booking(ex, service)
    failed = await confirm(ex, op["operation_id"])
    assert code(failed) == "BACKEND_FAILURE"
    message = failed["error"]["message"]
    assert "Nothing was changed" in message and "Do not tell the caller it succeeded" in message
    assert "once" not in message  # V1's "retry once" was read as a limit for the whole call
    assert counter.posts == 2
    assert ex.state.pending is None and ex.state.unresolved.id == op["operation_id"]
    assert ex.state.unresolved.outcome_unknown is False

    again = await ex.execute("confirm_operation", {"operation_id": op["operation_id"]})  # same turn
    assert code(again) == "STALE_CONFIRMATION" and "try again" in again["error"]["message"]
    assert counter.posts == 2 and booked_count(conn, 1) == 1


async def test_an_outcome_unknown_failure_does_not_say_nothing_changed(app, faq, clock, service, conn):
    ex = make_executor(app, faq, clock, FaultyTransport(asgi(app), "/appointments", "after", times=2))
    op = await propose_booking(ex, service)
    failed = await confirm(ex, op["operation_id"])
    assert code(failed) == "BACKEND_FAILURE"
    message = failed["error"]["message"]
    assert "Nothing was changed" not in message and "may or may not" in message
    assert ex.state.unresolved.outcome_unknown is True
    assert booked_count(conn, 1) == 2  # it did commit, once


# -------------------------------------- retry the caller asks for (next turn)


async def test_caller_retry_after_an_unknown_outcome_finds_it_already_done(app, faq, clock, service, conn):
    ex = make_executor(app, faq, clock, FaultyTransport(asgi(app), "/appointments", "after", times=2))
    op = await propose_booking(ex, service)
    slot = _slot_of(ex, op)
    assert code(await confirm(ex, op["operation_id"])) == "BACKEND_FAILURE"

    ex.state.begin_turn(affirmed=False)  # "can you try again?"
    again = await ex.execute("book_appointment", {"slot_id": slot, "visit_type": "follow_up"})
    assert again["ok"] and again["status"] == "already_completed" and "booked" in again
    assert ex.state.pending is None and ex.state.unresolved is None
    assert op["operation_id"] in ex.state.completed
    assert booked_count(conn, 1) == 2


async def test_caller_retry_after_an_unknown_outcome_that_did_not_commit(app, faq, clock, service, conn):
    # The request timed out before reaching the backend: unknown to the agent, not written.
    ex = executor_with(app, faq, clock, SlowTransport(asgi(app), "/appointments", after=False, times=2), timeout_s=0.05)
    op = await propose_booking(ex, service)
    slot = _slot_of(ex, op)
    failed = await confirm(ex, op["operation_id"])
    assert code(failed) == "BACKEND_FAILURE" and ex.state.unresolved.outcome_unknown
    assert booked_count(conn, 1) == 1

    ex.state.begin_turn(affirmed=False)  # "try again please"
    again = await ex.execute("book_appointment", {"slot_id": slot, "visit_type": "follow_up"})
    assert again["status"] == "awaiting_confirmation"  # a fresh read-back
    new_id = again["operation_id"]
    assert code(await ex.execute("confirm_operation", {"operation_id": new_id})) == "CONFIRMATION_REQUIRED"
    done = await confirm(ex, new_id)  # delivered, then a yes in the next turn
    assert done["status"] == "completed" and booked_count(conn, 1) == 2
    # The original idempotency key was reused, so a late first commit could only replay.
    keys = [r[0] for r in conn.execute("SELECT idempotency_key FROM operations")]
    assert keys == [op["operation_id"]]


async def test_caller_retry_rechecks_availability(app, faq, clock, service, conn):
    ex = make_executor(app, faq, clock, FaultyTransport(asgi(app), "/appointments", "before", times=2))
    op = await propose_booking(ex, service)
    slot = _slot_of(ex, op)
    assert code(await confirm(ex, op["operation_id"])) == "BACKEND_FAILURE"
    service.book(patient_id=2, slot_id=slot, visit_type="follow_up", idempotency_key="someone-else-1")

    ex.state.begin_turn(affirmed=False)
    again = await ex.execute("book_appointment", {"slot_id": slot, "visit_type": "follow_up"})
    assert code(again) == "SLOT_ALREADY_TAKEN" and booked_count(conn, 1) == 1


async def test_caller_retry_while_still_down_keeps_the_operation_unresolved(app, faq, clock, service, conn):
    from clinic_agent.web.server import FaultSwitch

    switch = FaultSwitch(asgi(app))
    ex = make_executor(app, faq, clock, switch)
    op = await propose_booking(ex, service)
    slot = _slot_of(ex, op)
    ex.state.mark_presented(op["operation_id"])
    ex.state.begin_turn(affirmed=True)
    switch.down, switch.mode = True, "lose_response"
    assert code(await ex.execute("confirm_operation", {"operation_id": op["operation_id"]})) == "BACKEND_FAILURE"

    ex.state.begin_turn(affirmed=False)
    switch.mode = "down"
    again = await ex.execute("book_appointment", {"slot_id": slot, "visit_type": "follow_up"})
    assert code(again) == "BACKEND_FAILURE" and ex.state.unresolved is not None

    switch.down = False
    done = await ex.execute("book_appointment", {"slot_id": slot, "visit_type": "follow_up"})
    assert done["status"] == "already_completed" and booked_count(conn, 1) == 2


async def test_the_demo_outage_never_reaches_the_clinic_and_a_retry_needs_a_new_yes(app, faq, clock, service, conn):
    """What the guided outage call promises. The page's switch uses the default mode, "down"."""
    counter = Counting(asgi(app), "/appointments")
    switch = FaultSwitch(counter)
    ex = make_executor(app, faq, clock, switch)
    op = await propose_booking(ex, service)
    slot = _slot_of(ex, op)
    switch.down = True
    failed = await confirm(ex, op["operation_id"])
    assert code(failed) == "BACKEND_FAILURE" and "Nothing was changed" in failed["error"]["message"]
    assert counter.posts == 0 and ex.state.unresolved.outcome_unknown is False

    switch.down = False
    ex.state.begin_turn(affirmed=False)  # "Can you try again?"
    again = await ex.execute("book_appointment", {"slot_id": slot, "visit_type": "follow_up"})
    assert again["status"] == "awaiting_confirmation" and booked_count(conn, 1) == 1
    assert (await confirm(ex, again["operation_id"]))["status"] == "completed" and booked_count(conn, 1) == 2


async def test_an_unresolved_operation_is_dropped_when_the_identity_changes(app, faq, clock, service, conn):
    ex = make_executor(app, faq, clock, FaultyTransport(asgi(app), "/appointments", "after", times=2))
    op = await propose_booking(ex, service)
    assert code(await confirm(ex, op["operation_id"])) == "BACKEND_FAILURE"
    await verify(ex, JAMES)
    assert ex.state.unresolved is None


async def test_handoff_summary_names_the_unresolved_operation(app, faq, clock, service, conn):
    ex = make_executor(app, faq, clock, FaultyTransport(asgi(app), "/appointments", "after", times=2))
    op = await propose_booking(ex, service)
    slot = _slot_of(ex, op)
    assert code(await confirm(ex, op["operation_id"])) == "BACKEND_FAILURE"
    ex.state.begin_turn(affirmed=False)
    ex.state.note_handoff_request()
    await ex.execute("transfer_to_staff", {"reason": "repeated_failure", "caller_intent": "book",
                                           "outstanding_issue": "booking outcome unknown"})
    summary = json.loads(conn.execute("SELECT summary_json FROM handoffs").fetchone()[0])
    assert summary["unresolved_operation"] == {"kind": "book", "outcome_unknown": True,
                                               "slot_id": slot, "appointment_id": None}


# ------------------------------------- no callback offers during an outage
# Staff messages are saved in the clinic system too. In live run cp10-a the
# agent offered a callback while it was down, which it could not have saved.

CALLBACK = {"reason": "caller_requested", "caller_intent": "book", "outstanding_issue": "clinic system down"}


def _down(app, faq, clock, mode="down"):
    switch = FaultSwitch(asgi(app))
    switch.down, switch.mode = True, mode
    return make_executor(app, faq, clock, switch), switch


def _handoffs(conn):
    return conn.execute("SELECT COUNT(*) FROM handoffs").fetchone()[0]


@pytest.mark.parametrize("asked, topic_given", [(False, False), (True, False), (True, True)])
@pytest.mark.parametrize("mode", ["down", "lose_response"])
async def test_no_handoff_is_offered_or_recorded_during_an_outage(app, faq, clock, conn, asked, topic_given, mode):
    ex, _ = _down(app, faq, clock, mode)
    ex.state.begin_turn(affirmed=False)
    if asked:
        ex.state.note_handoff_request(topic_given=topic_given)
    result = await ex.execute("transfer_to_staff", CALLBACK)
    assert code(result) == "BACKEND_FAILURE" and "could not be recorded" in result["error"]["message"]
    assert ex.state.pending is None and not ex.state.transferred and ex.state.handoff_topic_asked_turn is None
    assert _handoffs(conn) == 0


async def test_the_check_before_a_handoff_is_quick_when_the_system_hangs(app, faq, clock, monkeypatch):
    monkeypatch.setattr("clinic_agent.tools.client.HEALTH_TIMEOUT_S", 0.05)
    ex, _ = _down(app, faq, clock, "slow")
    started = time.perf_counter()
    assert code(await ex.execute("transfer_to_staff", CALLBACK)) == "BACKEND_FAILURE"
    assert time.perf_counter() - started < 1


async def test_handoffs_work_again_after_the_outage(app, faq, clock, conn):
    ex, switch = _down(app, faq, clock)
    ex.state.begin_turn(affirmed=False)
    ex.state.note_handoff_request(topic_given=False)
    assert code(await ex.execute("transfer_to_staff", CALLBACK)) == "BACKEND_FAILURE"
    switch.down = False
    assert (await ex.execute("transfer_to_staff", CALLBACK))["status"] == "topic_needed"
    ex.state.begin_turn(affirmed=False)
    assert (await ex.execute("transfer_to_staff", CALLBACK))["status"] == "handoff_recorded"
    assert _handoffs(conn) == 1


async def test_an_outage_between_the_offer_and_the_yes_is_not_reported_as_saved(app, faq, clock, conn):
    ex, switch = _down(app, faq, clock)
    switch.down = False
    ex.state.begin_turn(affirmed=False)
    offer = await ex.execute("transfer_to_staff", CALLBACK)
    switch.down = True
    result = await confirm(ex, offer["operation_id"])
    assert code(result) == "BACKEND_FAILURE" and "could not be recorded" in result["error"]["message"]
    assert not ex.state.transferred and _handoffs(conn) == 0


@pytest.mark.parametrize("mode, saved", [("before", 0), ("after", 1)])
async def test_a_lost_reply_to_a_handoff_is_not_called_a_failure(app, faq, clock, conn, mode, saved):
    ex = make_executor(app, faq, clock, FaultyTransport(asgi(app), "/handoffs", mode))
    ex.state.begin_turn(affirmed=False)
    ex.state.note_handoff_request()
    message = (await ex.execute("transfer_to_staff", CALLBACK))["error"]["message"]
    assert _handoffs(conn) == saved
    assert ("Nothing was passed to staff" in message) is not (mode == "after")
    assert ("may or may not have been saved" in message) is (mode == "after")


async def test_a_lost_handoff_reply_after_another_failure_does_not_say_nothing_changed(app, faq, clock, conn):
    ex = make_executor(app, faq, clock, FaultyTransport(asgi(app), "/handoffs", "after"))
    ex.state.begin_turn(affirmed=False)
    ex.state.note_handoff_request()
    ex.state.record_failure(OUTAGE_STEP)  # an earlier tool had already failed
    err = (await ex.execute("transfer_to_staff", CALLBACK))["error"]
    assert _handoffs(conn) == 1 and ex.state.failures[OUTAGE_STEP] == 2
    assert "may or may not have been saved" in err["message"]
    assert "nothing was changed" not in err["message"].lower()


async def test_a_failed_handoff_is_never_marked_retryable(app, faq, clock):
    # It has no idempotency key: a second try could save it twice.
    ex = make_executor(app, faq, clock, FaultyTransport(asgi(app), "/handoffs", "after"))
    ex.state.begin_turn(affirmed=False)
    ex.state.note_handoff_request()
    assert (await ex.execute("transfer_to_staff", CALLBACK))["retryable"] is False


async def test_every_outage_error_says_staff_cannot_be_offered(app, faq, clock):
    ex, _ = _down(app, faq, clock)
    for _ in range(2):  # the first failure and the repeated one
        assert NO_STAFF_MESSAGES in (await verify(ex, JAMES))["error"]["message"]


async def test_in_a_conversation_the_app_does_not_ask_for_a_topic_it_cannot_save(app, faq, clock, conn):
    switch = FaultSwitch(asgi(app))
    switch.down = True
    honest = "I'm sorry, I can't take a message right now. Please call back during business hours."
    engine, _ = make_engine(app, faq, clock, [[("transfer_to_staff", CALLBACK)], honest], switch)
    res = await engine.handle("Okay. Please have someone call me back.")
    assert res.reply == honest and not res.ended and _handoffs(conn) == 0



async def test_operation_lookup_is_scoped_to_the_patient(http, service):
    slot = free_slot_ids(service)[0]
    service.book(patient_id=1, slot_id=slot, visit_type="follow_up", idempotency_key="op_lookup_1")
    found = (await http.get("/operations/op_lookup_1", params={"patient_id": 1})).json()["data"]
    assert found["found"] is True and found["kind"] == "book" and found["result"]["appointment"]["slot_id"] == slot
    assert (await http.get("/operations/op_lookup_1", params={"patient_id": 2})).json()["data"] == {"found": False}
    assert (await http.get("/operations/op_unknown_9", params={"patient_id": 1})).json()["data"] == {"found": False}


# ------------------------------------------ turn deadline mid-commit (finding 8)


async def test_deadline_during_a_commit_is_reported_as_unknown_not_as_not_executed(app, faq, clock, service, conn):
    hang = SlowTransport(asgi(app), "/appointments", after=True, delay=10.0)  # commits, then the response never comes
    engine, provider = make_engine(app, faq, clock, [], transport=hang, deadline_s=0.5)
    slot = await propose(engine, service, conn)
    before = booked_count(conn)
    engine.mark_delivered(op := pending_id(engine))
    provider.script += [[("confirm_operation", {"operation_id": op})]]
    res = await engine.handle("yes")
    assert res.degraded and "couldn't confirm" in res.reply
    results = [b for m in engine.history if m["role"] == "user" and isinstance(m["content"], list)
               for b in m["content"] if b.get("type") == "tool_result"]
    assert "may or may not" in results[-1]["content"] and "Not executed" not in results[-1]["content"]
    assert engine.state.unresolved.id == op and engine.state.unresolved.outcome_unknown
    assert booked_count(conn) == before + 1
    assert_history_valid(engine.history)

    # The caller asks to try again: the agent finds it done, books nothing more.
    provider.script += [[("book_appointment", {"slot_id": slot, "visit_type": "follow_up"})], "Good news: it's booked."]
    res = await engine.handle("can you try that again?")
    assert res.tool_calls[0]["ok"] and res.awaiting_confirmation is None
    assert res.reply == "Good news: it's booked." and booked_count(conn) == before + 1


def _slot_of(ex, op) -> int:
    """The slot of the proposal `op` (kept on the unresolved or pending operation)."""
    for candidate in (ex.state.unresolved, ex.state.pending):
        if candidate is not None and candidate.id == op["operation_id"]:
            return candidate.slot_id
    raise AssertionError("operation not found")
