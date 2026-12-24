"""When is the caller finished? Flux ends turns early (eot_threshold 0.5), so a
turn that is plainly incomplete is held and joined with what comes next.

The pieces below are what Flux returned on 2026-12-22 for synthetic slow speech.
"""

import pytest

from clinic_agent.turns import DETAIL_HOLD_S, GRACE_S, UNMARKED_NO_S, YES_HOLD_S, hold_seconds, unmarked_seconds

PHONE = "Thanks. What's the best phone number to reach you?"
SPELL = "Could you spell your last name for me, one letter at a time?"
BIRTH = "And what's your date of birth?"
OPEN = "How can I help you today?"


@pytest.mark.parametrize(
    "text, asked",
    [
        ("five three o", PHONE),
        ("My number is", PHONE),
        ("My number is five three o five five", PHONE),
        ("Five three zero five five five zero one four", PHONE),
        ("530-555", PHONE),
        ("1 530 555 014", PHONE),
        ("five three o five five five", OPEN),  # a number nobody asked for
        ("n.", SPELL),
        ("Noah.", SPELL),
        ("n o a", SPELL),
        ("B-E-C-K", SPELL),
        ("n o a", OPEN),
        ("e double l", SPELL),
        ("b k?", SPELL),  # Flux guesses a question mark
        ("five three o?", PHONE),
        ("March fourteenth.", BIRTH),
        ("March 14th", BIRTH),
        ("March", BIRTH),
        ("three fourteen", BIRTH),
        ("I'd like to book it and", OPEN),
        ("um", OPEN),
    ],
)
def test_an_unfinished_answer_is_held(text, asked):
    assert hold_seconds(text, asked, confirming=False) == DETAIL_HOLD_S


@pytest.mark.parametrize(
    "text, asked",
    [
        ("no", OPEN),
        ("No.", PHONE),
        ("no", BIRTH),
        ("five three zero five five five zero one four two", PHONE),
        ("530-555-0142.", PHONE),
        ("one five three zero five five five zero one four two", PHONE),
        ("", OPEN),
    ],
)
def test_a_no_or_a_whole_phone_number_is_not_delayed(text, asked):
    assert hold_seconds(text, asked, confirming=False) == 0


@pytest.mark.parametrize(
    "text, asked",
    [
        ("This is James Wilson.", OPEN),  # "..., born November second" was still to come
        ("What are your hours?", OPEN),
        ("Yes.", OPEN),
        ("March fourteenth nineteen eighty five.", BIRTH),
        ("November 2nd, 1972", BIRTH),
        ("3/14/1985", BIRTH),
        ("I'd rather not say that right now", BIRTH),
        ("Tuesday at 9 a.m.", OPEN),
        ("nine a m", OPEN),
        ("Thursday at nine", OPEN),
        ("March 14th", OPEN),  # a day to book, not a birth date
        ("Can I talk to a real person?", OPEN),
    ],
)
def test_other_answers_get_a_short_grace(text, asked):
    # Flux cut 13 of 48 ordinary synthetic sentences at a comma; the rest came within 0.76 s.
    assert hold_seconds(text, asked, confirming=False) == GRACE_S
    assert 0.8 <= GRACE_S < YES_HOLD_S < DETAIL_HOLD_S


def test_a_name_without_the_birth_date_that_was_asked_for_is_held():
    asked = "Could I have your full name and date of birth?"
    assert hold_seconds("James Wilson.", asked, confirming=False) == DETAIL_HOLD_S


@pytest.mark.parametrize("text", ["yes", "Yes.", "Yeah, that's right.", "yes, cancel it", "that's me", "book it"])
def test_a_yes_to_a_read_back_waits_for_a_but(text):
    # "Yes... but not Tuesday" came back as two turns; the first alone would commit the change.
    assert hold_seconds(text, "To confirm, ... Shall I go ahead?", confirming=True) == YES_HOLD_S


def test_a_no_to_a_read_back_is_not_delayed():
    assert hold_seconds("no", "To confirm, ... Shall I go ahead?", confirming=True) == 0


@pytest.mark.parametrize("text", ["yes", "no", "No."])
def test_a_yes_or_no_to_an_offered_spelling_waits_briefly(text):
    assert hold_seconds(text, "Is your last name spelled B-E-C-K-E-R?", confirming=False) == YES_HOLD_S


def test_only_the_question_decides_what_was_asked():
    assert hold_seconds("I'd rather not say", "Thanks for spelling that. What's the reason?", confirming=False) == GRACE_S


@pytest.mark.parametrize("text, asked", [
    ("Noah, n o a h", SPELL),
    ("N-O-A-H", "Thanks, Noah. Could you spell your first name?"),
])
def test_letters_that_already_spell_the_name_do_not_wait_long(text, asked):
    assert hold_seconds(text, asked, confirming=False) == GRACE_S


@pytest.mark.parametrize("text, asked, wait", [
    ("no", OPEN, UNMARKED_NO_S),
    ("No.", PHONE, UNMARKED_NO_S),
    ("Nope", OPEN, UNMARKED_NO_S),
    ("no, thanks", OPEN, UNMARKED_NO_S),
    ("b e", SPELL, DETAIL_HOLD_S),
    ("b.", SPELL, DETAIL_HOLD_S),
    ("five three", PHONE, DETAIL_HOLD_S),
    ("yes", OPEN, None),  # a yes can commit a change, so it needs a real turn
    ("yes", SPELL, None),
    ("now", OPEN, None),
    ("no but", OPEN, None),
    ("no, the other one", OPEN, None),
    ("b e", OPEN, None),
    ("and the", SPELL, None),
])
def test_what_counts_when_flux_never_calls_it_a_turn(text, asked, wait):
    assert unmarked_seconds(text, asked, confirming=False) == wait


@pytest.mark.parametrize("asked", [
    "How do you spell your last name?", "What's your date of birth?", "What's a good phone number?", "Have a good day!"])
def test_a_goodbye_is_not_held_like_an_unfinished_answer(asked):
    assert hold_seconds("Okay, bye.", asked, confirming=False) == GRACE_S
