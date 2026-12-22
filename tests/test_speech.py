"""CP9 speech layer: reply text -> the segments the browser speaks.

Manual tests (2026-12-14 and 2026-12-16): "...with Dr." was cut off as its
own utterance and read as "Drive", and the hyphenated spelling in the
registration read-back ("N-O-A-H") came out choppy.
"""

import pytest

from clinic_agent.speech import speech_segments

REGISTER_READ_BACK = (
    "Just to confirm, I'll register you as Noah Becker, spelled N-O-A-H, B-E-C-K-E-R, born January 12, 2002, "
    "with the phone number 530-555-0142. Is that right?"
)


def test_doctor_is_said_in_full_and_never_ends_an_utterance():
    # The reply from the 2026-12-16 voice call.
    text = (
        "I see two upcoming appointments: an annual physical with Dr. Priya Patel tomorrow, Thursday, December 17 "
        "at 9 AM, and a follow-up with Dr. Rajiv Patil on Thursday, December 24 at 3:30 PM. Which one would you "
        "like to cancel?"
    )
    assert speech_segments(text) == [
        "I see two upcoming appointments: an annual physical with Doctor Priya Patel tomorrow, Thursday, December 17 "
        "at 9 AM, and a follow-up with Doctor Rajiv Patil on Thursday, December 24 at 3:30 PM.",
        "Which one would you like to cancel?",
    ]


@pytest.mark.parametrize(
    "text, spoken",
    [
        ("Dr Patel is in.", "Doctor Patel is in."),
        ("Drs. Patel and Okafor are in.", "Doctors Patel and Okafor are in."),
        ("Is that with Dr. Patel?", "Is that with Doctor Patel?"),
        ("Please drive to Suite 200.", "Please drive to Suite 200."),
    ],
)
def test_doctor_titles(text, spoken):
    assert speech_segments(text) == [spoken]


@pytest.mark.parametrize(
    "text",
    [
        "The fee is 2.5 percent of the bill.",
        "Mr. Lee and Mrs. Garcia are on Main St. Suite 4.",
        "We open at 8 a.m. Monday through Friday.",
    ],
)
def test_periods_inside_a_sentence_do_not_split_it(text):
    assert speech_segments(text) == [text]


def test_sentences_are_split():
    assert speech_segments("Thanks, Noah! You're all set. Anything else?") == [
        "Thanks, Noah!", "You're all set.", "Anything else?",
    ]


def test_a_spelled_name_is_read_letter_by_letter_with_a_break_after_each_name():
    assert speech_segments(REGISTER_READ_BACK) == [
        "Just to confirm, I'll register you as Noah Becker, spelled N, O, A, H.",
        "B, E, C, K, E, R.",
        "born January 12, 2002, with the phone number 530-555-0142.",
        "Is that right?",
    ]


def test_a_name_spelled_in_lower_case_is_read_letter_by_letter_too():
    assert speech_segments("So that's l-e-e, right?") == ["So that's l, e, e.", "right?"]


def test_a_spelled_name_at_the_end_of_a_sentence_keeps_its_punctuation():
    assert speech_segments("Is it spelled L-I? Or L-E-E?") == ["Is it spelled L, I?", "Or L, E, E?"]


@pytest.mark.parametrize("text", ["You need an X-ray.", "Bring a T-shirt.", "Book a follow-up.", "Call 530-555-0142."])
def test_other_hyphens_are_left_alone(text):
    assert speech_segments(text) == [text]


@pytest.mark.parametrize("letters", ["N... O... A... H", "N…O…A…H", "N ... O ... A ... H"])
def test_letters_separated_by_dots_are_one_run(letters):
    # Voice call of 2026-12-16: each "O..." was its own utterance.
    assert speech_segments(f"Slowly, like {letters}? Thanks.") == ["Slowly, like N, O, A, H?", "Thanks."]


def test_dots_between_words_are_left_alone():
    assert speech_segments("One moment... I see it.") == ["One moment...", "I see it."]


def test_whitespace_and_empty_text():
    assert speech_segments("One moment.\n\nAll done.") == ["One moment.", "All done."]
    assert speech_segments("  ") == []


def test_no_words_are_lost():
    said = " ".join(speech_segments(REGISTER_READ_BACK))
    for word in ("Noah Becker", "January 12, 2002", "530-555-0142", "Is that right?"):
        assert word in said
