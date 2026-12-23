"""CP8: clinic holiday closures come from one source.

Found in the 2026-12-14 follow-up: the agent offered Christmas Day slots.
`business_days` in the seed skipped only weekends, nothing in slot search or
booking knew about closures, and the FAQ said "closed on major holidays"
without saying which. `clinic_agent.clinic_calendar` is now the only list of
closures; the seed, slot search, booking and the FAQ all read it.
"""

from datetime import date, datetime, time, timedelta

import pytest

from clinic_agent import clinic_calendar as cal
from clinic_agent.backend.api import create_app
from clinic_agent.backend.db import connect
from clinic_agent.backend.models import ClinicError, ErrorCode
from clinic_agent.backend.seed import reset_database
from clinic_agent.backend.service import ClinicService
from clinic_agent.clock import CLINIC_TZ, FixedClock, from_iso, local_to_utc, to_iso_utc
from clinic_agent.config import Settings

from .conftest import MARIA_1, REF_DATE, make_executor, verify
from .test_executor import code

DEC_14 = date(2026, 12, 14)  # the live session's seed date
CHRISTMAS = date(2026, 12, 25)


# --------------------------------------------------------------- the calendar


@pytest.mark.parametrize(
    ("day", "name"),
    [
        (date(2026, 11, 26), "Thanksgiving Day"),
        (date(2026, 12, 25), "Christmas Day"),
        (date(2027, 1, 1), "New Year's Day"),
        (date(2027, 5, 31), "Memorial Day"),
        (date(2027, 7, 5), "Independence Day (observed)"),  # July 4, 2027 is a Sunday
        (date(2027, 9, 6), "Labor Day"),
        (date(2027, 12, 24), "Christmas Day (observed)"),  # Dec 25, 2027 is a Saturday
        (date(2027, 12, 31), "New Year's Day (observed)"),  # Jan 1, 2028 is a Saturday
    ],
)
def test_closures_follow_the_holiday_rules(day, name):
    assert cal.closure_on(day) == name


@pytest.mark.parametrize("day", [date(2026, 12, 24), date(2026, 11, 27), date(2027, 7, 4), date(2027, 1, 4)])
def test_ordinary_days_and_weekend_holidays_are_not_closures(day):
    assert cal.closure_on(day) is None


def test_the_test_seed_window_has_no_closures():
    # Tests and evals pin 2027-01-04; their seed must not change.
    assert cal.closures_between(REF_DATE, REF_DATE + timedelta(days=13)) == []


# ------------------------------------------------- seed, search and booking


@pytest.fixture
def dec_clock() -> FixedClock:
    return FixedClock(datetime(2026, 12, 14, 7, 0, tzinfo=CLINIC_TZ))


@pytest.fixture
def dec_db(tmp_path):
    path = tmp_path / "dec.db"
    conn = connect(path)
    reset_database(conn, DEC_14)
    conn.close()
    return path


@pytest.fixture
def dec_conn(dec_db):
    c = connect(dec_db)
    yield c
    c.close()


@pytest.fixture
def dec_service(dec_conn, dec_clock) -> ClinicService:
    return ClinicService(dec_conn, dec_clock)


def slot_days(conn) -> set[date]:
    return {from_iso(r[0]).astimezone(CLINIC_TZ).date() for r in conn.execute("SELECT start_utc FROM slots")}


def add_slot(conn, day: date, provider_id: int = 1) -> int:
    """A slot on `day`, as a database seeded before CP8 (or edited by hand) could hold."""
    start = local_to_utc(day, time(10))
    cur = conn.execute(
        "INSERT INTO slots (provider_id, start_utc, end_utc, is_blocked) VALUES (?,?,?,0)",
        (provider_id, to_iso_utc(start), to_iso_utc(start + timedelta(minutes=30))),
    )
    conn.commit()
    return cur.lastrowid


def test_the_seed_creates_no_slots_on_closures(dec_conn):
    days = slot_days(dec_conn)
    assert CHRISTMAS not in days and date(2027, 1, 1) not in days
    assert len(days) == 10  # still ten business days


def test_search_never_offers_a_closed_day_and_says_why(dec_service, dec_conn):
    slot = add_slot(dec_conn, CHRISTMAS)
    result = dec_service.find_slots(start_date=CHRISTMAS, end_date=date(2026, 12, 28), limit=20)
    assert slot not in [s["slot_id"] for s in result["slots"]]
    assert all(not s["start_local"].startswith("2026-12-25") for s in result["slots"])
    assert result["closed_days"] == [{"date": "2026-12-25", "spoken": "Friday, December 25", "name": "Christmas Day"}]


def test_booking_a_closed_day_is_refused_at_commit(dec_service, dec_conn):
    slot = add_slot(dec_conn, CHRISTMAS)
    assert dec_service.get_slot(slot)["availability"] == "closed"
    with pytest.raises(ClinicError) as exc:
        dec_service.book(patient_id=1, slot_id=slot, visit_type="follow_up", idempotency_key="xmas-1")
    assert exc.value.code == ErrorCode.SLOT_UNAVAILABLE and "Christmas Day" in exc.value.message


def test_rescheduling_onto_a_closed_day_is_refused(dec_service, dec_conn):
    slot = add_slot(dec_conn, CHRISTMAS)
    with pytest.raises(ClinicError) as exc:
        dec_service.reschedule(patient_id=1, appointment_id=1, new_slot_id=slot, idempotency_key="xmas-2")
    assert exc.value.code == ErrorCode.SLOT_UNAVAILABLE


@pytest.fixture
def dec_executor(dec_db, dec_clock, faq):
    app = create_app(Settings(db_path=dec_db, reference_date=DEC_14, enable_admin=False, backend_url=""), dec_clock)
    return make_executor(app, faq, dec_clock)


@pytest.mark.anyio
async def test_the_agent_cannot_propose_a_closed_day(dec_executor, dec_conn):
    slot = add_slot(dec_conn, CHRISTMAS)
    await verify(dec_executor, MARIA_1)
    res = await dec_executor.execute("book_appointment", {"slot_id": slot, "visit_type": "follow_up"})
    assert code(res) == "SLOT_UNAVAILABLE"
    assert "closed" in res["error"]["message"] and "Christmas Day" in res["error"]["message"]
    assert dec_executor.state.pending is None


@pytest.mark.anyio
async def test_the_agent_hears_which_days_are_closed(dec_executor):
    res = await dec_executor.execute(
        "find_slots", {"visit_type": "follow_up", "start_date": "2026-12-25", "end_date": "2026-12-25"}
    )
    assert res["slots"] == []
    assert res["closed_days"] == ["Friday, December 25 (Christmas Day)"]
    assert "closed" in res["message"]


# ---------------------------------------------------------------------- FAQ


def test_the_faq_lists_exactly_the_calendars_holidays(faq):
    hours = next(e for e in faq.entries if e.id == "hours")
    holidays = next(e for e in faq.entries if e.id == "holidays")
    for name in cal.HOLIDAY_NAMES:
        assert name in hours.answer and name in holidays.answer
    assert "{" not in hours.answer and "{" not in holidays.answer


@pytest.mark.parametrize("question", ["Are you open on Christmas?", "What holidays are you closed?", "open on Thanksgiving?"])
def test_holiday_questions_find_the_holiday_entry(faq, question):
    assert faq.search(question)[0].id == "holidays"


@pytest.mark.anyio
async def test_the_holiday_answer_names_the_next_closures(dec_executor):
    res = await dec_executor.execute("lookup_faq", {"question": "Are you open on Christmas?"})
    answer = next(a["answer"] for a in res["answers"] if a["topic"] == "holidays")
    assert "Friday, December 25 (Christmas Day)" in answer
    assert "Friday, January 1 (New Year's Day)" in answer
