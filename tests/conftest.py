from __future__ import annotations

from datetime import date, datetime, timedelta

import httpx
import pytest

from clinic_agent.agent.state import SessionState
from clinic_agent.backend.api import create_app
from clinic_agent.backend.db import connect
from clinic_agent.backend.seed import reset_database
from clinic_agent.backend.service import ClinicService
from clinic_agent.clock import CLINIC_TZ, FixedClock
from clinic_agent.config import FAQ_PATH, Settings
from clinic_agent.tools.client import ClinicClient
from clinic_agent.tools.executor import ToolExecutor
from clinic_agent.tools.faq import FaqKnowledgeBase

REF_DATE = date(2027, 1, 4)  # a Monday; seed covers 10 business days from here
SEARCH_END = REF_DATE + timedelta(days=13)

# Seeded identities (see backend/seed.py)
MARIA_1 = {"full_name": "Maria Garcia", "date_of_birth": "1985-03-14"}  # patient 1, appt 1
MARIA_2 = {"full_name": "Maria Garcia", "date_of_birth": "1990-07-22"}  # patient 2, appt 2
JAMES = {"full_name": "James Wilson", "date_of_birth": "1972-11-02"}  # patient 3, appts 3 & 4


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
def clock() -> FixedClock:
    return FixedClock(datetime(2027, 1, 4, 7, 0, tzinfo=CLINIC_TZ))  # before opening on day one


@pytest.fixture
def db_path(tmp_path):
    path = tmp_path / "clinic.db"
    conn = connect(path)
    reset_database(conn, REF_DATE)
    conn.close()
    return path


@pytest.fixture
def conn(db_path):
    c = connect(db_path)
    yield c
    c.close()


@pytest.fixture
def service(conn, clock) -> ClinicService:
    return ClinicService(conn, clock)


@pytest.fixture
def app(db_path, clock):
    settings = Settings(db_path=db_path, reference_date=REF_DATE, enable_admin=True, backend_url="")
    return create_app(settings, clock)


@pytest.fixture
async def http(app):
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://clinic.local") as c:
        yield c


@pytest.fixture
def faq() -> FaqKnowledgeBase:
    return FaqKnowledgeBase.load(FAQ_PATH)


class FaultyTransport(httpx.AsyncBaseTransport):
    """Injects network faults into POSTs whose path starts with `path_prefix`.

    mode="before": the request never reaches the backend (connection error).
    mode="after":  the backend processes it, then the response is lost
                   (timeout), the ambiguous case for mutations.
    """

    def __init__(self, inner: httpx.AsyncBaseTransport, path_prefix: str, mode: str, times: int = 1) -> None:
        self.inner, self.path_prefix, self.mode, self.remaining = inner, path_prefix, mode, times

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        if self.remaining > 0 and request.method == "POST" and request.url.path.startswith(self.path_prefix):
            self.remaining -= 1
            if self.mode == "after":
                await self.inner.handle_async_request(request)
                raise httpx.ReadTimeout("simulated timeout after commit", request=request)
            raise httpx.ConnectError("simulated connection failure", request=request)
        return await self.inner.handle_async_request(request)


def make_executor(app, faq, clock, transport: httpx.AsyncBaseTransport | None = None) -> ToolExecutor:
    transport = transport or httpx.ASGITransport(app=app)
    client = ClinicClient(httpx.AsyncClient(transport=transport, base_url="http://clinic.local"))
    executor = ToolExecutor(client, SessionState(), faq, clock)
    executor.retry_delay_s = 0  # the automatic commit retry waits briefly in real calls
    return executor


@pytest.fixture
def executor(app, faq, clock) -> ToolExecutor:
    return make_executor(app, faq, clock)


def free_slot_ids(service: ClinicService, n: int = 1, **filters) -> list[int]:
    result = service.find_slots(start_date=REF_DATE, end_date=SEARCH_END, limit=20, **filters)
    return [s["slot_id"] for s in result["slots"][:n]]


def booked_count(conn, patient_id: int | None = None) -> int:
    sql = "SELECT COUNT(*) FROM appointments WHERE status = 'booked'"
    params: tuple = ()
    if patient_id is not None:
        sql += " AND patient_id = ?"
        params = (patient_id,)
    return conn.execute(sql, params).fetchone()[0]


# ------------------------------------------- playing transport and caller
# Proposals (appointment changes and identity checks) are confirmed only in
# the caller's next turn, after the read-back reply was delivered in full.
# The engine does this in real calls; executor-level tests use these helpers.


async def confirm(ex: ToolExecutor, op_id: str, *, heard: bool = True, yes: bool = True) -> dict:
    """The read-back reply is delivered (or not), then the caller's next turn is a strict yes (or not)."""
    if heard:
        ex.state.mark_presented(op_id)
    ex.state.begin_turn(affirmed=yes)
    return await ex.execute("confirm_operation", {"operation_id": op_id})


async def verify(ex: ToolExecutor, identity: dict) -> dict:
    """verify_patient, then the caller confirms the identity read-back."""
    res = await ex.execute("verify_patient", identity)
    if res.get("status") != "awaiting_confirmation":
        return res
    return await confirm(ex, res["operation_id"])
