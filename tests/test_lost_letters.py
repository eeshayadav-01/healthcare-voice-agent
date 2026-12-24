"""Live phone test call 1 (2026-12-23): "Noah" was heard as N-O-H and took three read-backs.

The name of the letter A begins the name of H, so "A, H" can be heard as "H". When the
letters are a name the caller said, less such a letter, the app has the agent offer the full
spelling once before it reads anything back.
"""

import pytest

from clinic_agent.agent import guardrails

from .test_engine import make_engine, pending_id

pytestmark = pytest.mark.anyio

NOAH = {"first_name": "Noah", "last_name": "Becker", "date_of_birth": "1990-05-04", "phone": "555-010-0199"}
NOH = {**NOAH, "first_name": "Noh"}
QUESTION = "Is that Noah, spelled N-O-A-H?"


@pytest.mark.parametrize("letters, said, name", [
    ("noh", {"my", "name", "is", "noah", "becker"}, "noah"),
    ("bcker", {"noah", "becker"}, "becker"),     # B, E: both end in "ee"
    ("jmes", {"james"}, "james"),                # J, A: both end in "ay"
    ("noah", {"noah"}, None),                    # nothing is missing
    ("noh", {"becker"}, None),                   # the caller never said such a name
    ("jon", {"john"}, None),                     # O, H, N sound different: a spelling of its own
    ("ana", {"anna"}, None),
    ("sara", {"sarah"}, None),
    ("nh", {"noah"}, None),                      # more than one letter is missing
])
def test_which_name_lost_a_letter(letters, said, name):
    assert guardrails.name_with_lost_letter(letters, said) == name


async def heard_noh(app, faq, clock, details):
    """The caller says the name, then spells it, and N-O-H arrives. The model calls register_patient."""
    engine, provider = make_engine(app, faq, clock, ["Please spell your first name.", "And your last name?"])
    await engine.handle("I'm new. My name is Noah Becker, born May 4 1990, 555-010-0199.")
    await engine.handle("N, O, H")
    provider.script += [[("register_patient", details)], QUESTION]
    return engine, provider, await engine.handle("B-E-C-K-E-R")


@pytest.mark.parametrize("details", [NOH, NOAH])  # the letters as heard, or the name as said
async def test_the_full_spelling_is_offered_before_any_read_back(app, faq, clock, details):
    engine, _, res = await heard_noh(app, faq, clock, details)
    assert res.tool_calls[0]["code"] == "SPELLING_REQUIRED" and engine.state.pending is None
    assert str(engine.history).count(QUESTION) == 2  # in the refusal, and then in the reply


async def test_a_yes_settles_it_and_the_read_back_has_the_right_letters(app, faq, clock):
    engine, provider, _ = await heard_noh(app, faq, clock, NOH)
    provider.script += [[("register_patient", NOAH)]]
    res = await engine.handle("Yes")
    assert res.awaiting_confirmation == pending_id(engine) and "N-O-A-H, B-E-C-K-E-R" in res.reply


async def test_a_name_really_spelled_that_way_is_asked_about_once(app, faq, clock):
    engine, provider, _ = await heard_noh(app, faq, clock, NOH)
    provider.script += [[("register_patient", NOH)]]
    res = await engine.handle("No, it's N-O-H")
    assert res.awaiting_confirmation == pending_id(engine) and "N-O-H, B-E-C-K-E-R" in res.reply


async def test_the_question_is_not_repeated_when_the_model_already_asked_it(app, faq, clock):
    engine, provider = make_engine(app, faq, clock, [QUESTION])
    await engine.handle("I'm Noah Becker, N-O-H")
    provider.script += [[("register_patient", NOH)]]
    res = await engine.handle("No. N-O-H, and then B-E-C-K-E-R")
    assert res.awaiting_confirmation == pending_id(engine)


async def test_the_model_cannot_skip_the_question_by_calling_again_in_the_same_turn(app, faq, clock):
    engine, provider = make_engine(app, faq, clock, [[("register_patient", NOH)], [("register_patient", NOH)], QUESTION])
    res = await engine.handle("I'm Noah Becker, N-O-H, then B-E-C-K-E-R")
    assert [c["code"] for c in res.tool_calls] == ["SPELLING_REQUIRED"] * 2 and engine.state.pending is None


async def test_without_a_yes_the_offered_letters_do_not_count(app, faq, clock):
    engine, provider, _ = await heard_noh(app, faq, clock, NOH)
    provider.script += [[("register_patient", NOAH)], "Could you spell it once more?"]
    res = await engine.handle("What time do you open?")
    assert res.tool_calls[0]["code"] == "SPELLING_REQUIRED" and engine.state.pending is None


async def test_words_the_caller_said_are_not_logged(app, faq, clock):
    engine, _, _ = await heard_noh(app, faq, clock, NOH)
    assert "noah" not in str(engine.state.events).lower()


async def test_both_names_spelled_in_one_go_are_checked_too(app, faq, clock):
    engine, _ = make_engine(app, faq, clock, [[("register_patient", NOH)], QUESTION])
    res = await engine.handle("I'm Noah Becker. N-O-H-B-E-C-K-E-R")
    assert res.tool_calls[0]["code"] == "SPELLING_REQUIRED" and engine.state.pending is None
