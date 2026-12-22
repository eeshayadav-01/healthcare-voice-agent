"""Naming the doctor picks the caller's own appointment (voice test of 2026-12-22).

James Wilson has appointments with Dr. Patel and Dr. Patil. He said "cancel
my appointment with Dr. Patil" and was still asked which one, twice. The two
names do sound alike, but the read-back names the doctor, day and time and
needs a yes, so a misheard name is caught there.
"""

import pytest

from clinic_agent.agent import guardrails
from clinic_agent.agent.prompt import system_prompt

from .conftest import JAMES, REF_DATE, verify
from .test_engine import make_engine

pytestmark = pytest.mark.anyio


@pytest.mark.parametrize(
    ("text", "words"),
    [
        ("I want to cancel my appointment with the Dr patil", {"patil"}),
        ("move my visit with Dr. Rajiv Patil", {"rajiv", "patil"}),
        ("cancel Doctor Patel's appointment", {"patel"}),
        ("Dr. Patel or Dr. Patil", {"patel", "patil"}),
        ("my name is Anna Patel", set()),
        ("I need a doctor", set()),
    ],
)
def test_doctors_named_by_the_caller(text, words):
    named = guardrails.named_doctors(text)
    assert words <= named and named & {"patel", "patil", "okafor"} == words & {"patel", "patil", "okafor"}


async def appointments(ex, *turns: str) -> dict:
    await verify(ex, JAMES)
    for text in turns:
        ex.state.note_doctors(guardrails.named_doctors(text))
    return await ex.execute("get_appointments", {})


async def test_the_named_doctors_appointment_is_pointed_out(executor):
    res = await appointments(executor, "cancel my appointment with the Dr patil", "Yes")
    patil = next(a for a in res["appointments"] if "Patil" in a["provider"])
    assert f"appointment_id {patil['appointment_id']}" in res["message"] and "Do not ask which" in res["message"]


@pytest.mark.parametrize("said", ["cancel an appointment", "Dr. Patel or Dr. Patil", "the one with Dr. Okafor"])
async def test_without_one_clear_match_nothing_is_pointed_out(executor, said):
    assert "message" not in await appointments(executor, said)


async def test_the_latest_doctor_named_counts(executor):
    res = await appointments(executor, "cancel Dr. Patel", "sorry, I meant Dr. Patil")
    patil = next(a for a in res["appointments"] if "Patil" in a["provider"])
    assert f"appointment_id {patil['appointment_id']}" in res["message"]


async def test_the_engine_takes_the_doctor_from_the_callers_words(app, faq, clock):
    engine, _ = make_engine(app, faq, clock, ["What's your date of birth?"])
    await engine.handle("I'm James Wilson, cancel my appointment with Dr. Patil")
    assert "patil" in engine.state.doctors_named


def test_the_prompt_goes_straight_to_the_named_doctors_appointment():
    assert "go straight to that appointment" in system_prompt(REF_DATE)
