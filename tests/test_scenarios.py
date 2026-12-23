"""The guided calls: what they promise has to match the seed data, the rules and the page."""

import re
from pathlib import Path

import pytest
from pydantic import ValidationError

from clinic_agent.agent import guardrails
from clinic_agent.agent.prompt import system_prompt
from clinic_agent.backend.seed import PATIENTS, PROVIDERS, SCENARIO_APPOINTMENTS
from clinic_agent.config import SCENARIOS_PATH
from clinic_agent.tools.executor import MAX_SLOTS_OFFERED, MAX_VERIFY_ATTEMPTS
from clinic_agent.web.scenarios import Scenario, load_scenarios
from clinic_agent.web.trace import _FIELDS

from .conftest import REF_DATE
from .test_web import script, web  # noqa: F401

STATIC = Path(__file__).resolve().parent.parent / "src/clinic_agent/web/static"
SCENARIOS = {s.id: s for s in load_scenarios(SCENARIOS_PATH)}
MONTHS = "January February March April May June July August September October November December".split()


def says(scenario_id):
    return [s.say for s in SCENARIOS[scenario_id].steps if s.say]


def test_the_twelve_approved_calls_in_five_groups():
    assert [s.name for s in SCENARIOS.values()] == [
        "Book an appointment", "Reschedule", "Cancel, then say no", "Look up an appointment", "Register a new patient",
        "Fail an identity check", "Similar names", "Interrupt a read-back", "Clinic system outage", "Report an emergency",
        "Ask for medical advice", "Ask for a person",
    ]
    assert len({s.group for s in SCENARIOS.values()}) == 5


@pytest.mark.parametrize("scenario", SCENARIOS.values(), ids=lambda s: s.id)
def test_the_caller_and_the_lines_match_the_seed_data(scenario):
    if m := re.fullmatch(r"(\w+) (\w+), born (\w+) (\d+), (\d{4})", scenario.who):
        first, last, month, day, year = m.groups()
        dob = f"{year}-{MONTHS.index(month) + 1:02d}-{int(day):02d}"
        known = {p[:3] for p in PATIENTS}
        assert ((first, last, dob) in known) is (scenario.id != "register")
        # The birthday in the lines is the one on the card.
        assert any(re.search(rf"\b{month} {int(day)}(st|nd|rd|th),? {year}|\b{month} {int(day)}(st|nd|rd|th), {year}", s) for s in says(scenario.id))
    else:
        assert scenario.who in ("Anyone", "Maria Garcia, with the wrong birthday")
    doctors = {p[1] for p in PROVIDERS}
    assert set(re.findall(r"Dr\. (\w+)", " ".join(says(scenario.id)))) <= doctors


def test_the_appointments_the_calls_change_exist_once():
    for first, last, doctor in [("James", "Wilson", "Patil"), ("Robert", "Brown", "Patil")]:
        index = next(i for i, p in enumerate(PATIENTS) if p[:2] == (first, last))
        theirs = [a for a in SCENARIO_APPOINTMENTS if a[0] == index]
        assert len(theirs) == 2 and [a[4] for a in theirs if a[3] == doctor] == ["follow_up"]
    assert [a for a in SCENARIO_APPOINTMENTS if a[0] == 0]  # Maria Garcia, 1985


def test_the_wrong_birthday_is_nobodys_and_the_limits_are_the_codes():
    assert ("Maria", "Garcia", "1985-03-15") not in {p[:3] for p in PATIENTS}
    assert MAX_VERIFY_ATTEMPTS == 2 and "two attempts" in SCENARIOS["failed_identity"].expect
    assert MAX_SLOTS_OFFERED == 3 and "at most three" in SCENARIOS["book"].expect


def test_the_fixed_rules_react_to_the_lines():
    assert guardrails.detect_emergency(says("emergency")[0]).category == "medical"
    assert guardrails.is_handoff_request(says("person")[0])
    others = [line for i, s in SCENARIOS.items() if i != "emergency" for line in says(i)]
    assert not any(guardrails.detect_emergency(line) for line in others)
    assert guardrails.is_affirmation("Yes, go ahead.", "book") and guardrails.is_affirmation("Yes, that's right.", "verify")
    assert not guardrails.is_affirmation("No.", "cancel")
    assert "".join(guardrails.spelled_letters(says("register")[2])).lower() == "noahbecker"


def test_a_medical_question_is_answered_before_staff_are_offered():
    """Live, 4 of 6 calls got only the handoff offer: two rules overlapped, and the offer replaces the reply."""
    prompt = system_prompt(REF_DATE)
    assert "Don't call transfer_to_staff in that reply" in prompt and "prescription questions" not in prompt


@pytest.mark.anyio
async def test_the_page_can_load_the_calls(web):  # noqa: F811
    served = (await web.get("/api/scenarios")).json()
    assert [s["id"] for s in served] == list(SCENARIOS)
    assert served[8]["outage"] and {"do": "End the simulated outage.", "action": "end_outage"} in served[8]["steps"]


def test_steps_that_make_no_sense_are_refused():
    base = dict(id="x", group="g", name="n", who="Anyone", expect="e", shows="s", watch="w")
    for step in ({}, {"say": "a", "do": "b"}, {"say": "a", "action": "end_outage"}, {"say": "a", "extra": 1}):
        with pytest.raises(ValidationError):
            Scenario(**base, steps=[step])


def test_every_event_the_server_shows_has_words_on_the_page():
    text = (STATIC / "timeline.js").read_text(encoding="utf-8")
    worded = set(re.findall(r"^    (\w+): \(e?\) =>", text, re.M))
    assert worded == set(_FIELDS)


def test_every_reason_for_dropping_a_change_has_words():
    root = STATIC.parent.parent
    source = "".join((root / p).read_text(encoding="utf-8") for p in ("agent/state.py", "agent/engine.py", "tools/executor.py"))
    reasons = set(re.findall(r'invalidate_pending\("(\w+)"\)', source))
    text = (STATIC / "timeline.js").read_text(encoding="utf-8")
    block = text[text.index("const DROPPED"):text.index("const plain")]
    assert reasons and reasons <= set(re.findall(r"(\w+): \"", block))
