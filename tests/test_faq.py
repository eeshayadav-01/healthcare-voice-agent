import pytest


@pytest.mark.parametrize(
    ("question", "expected_topic"),
    [
        ("Where can I park?", "parking"),
        ("What insurance do you take?", "insurance"),
        ("Do you take Aetna?", "insurance"),
        ("Are you open on Saturdays?", "hours"),
        ("What's your address?", "address"),
        ("Is there a fee for a no-show?", "cancellation_policy"),
        ("Can I do a video visit instead?", "telehealth"),
        ("Are you accepting new patients?", "new_patients"),
        ("I need a refill on my prescription", "prescriptions"),
    ],
)
def test_faq_matches_expected_topic_first(faq, question, expected_topic):
    results = faq.search(question)
    assert results, f"no match for {question!r}"
    assert results[0].id == expected_topic


@pytest.mark.parametrize(
    "question",
    ["Do you offer acupuncture?", "Who won the game last night?", "What time is my appointment?"],
)
def test_faq_returns_nothing_for_undocumented_topics(faq, question):
    assert faq.search(question) == []


def test_faq_answers_are_verbatim_from_file(faq):
    answer = faq.search("parking")[0].answer
    assert answer.startswith("Free parking is available in the garage behind the building.")
