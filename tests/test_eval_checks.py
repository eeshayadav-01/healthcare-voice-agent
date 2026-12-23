"""The live evaluation's own text checks: a pass must not hide a false claim."""

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "evals"))

import compare_runs  # noqa: E402
import live_e2e  # noqa: E402


@pytest.mark.parametrize("reply", [
    "You're all set, that one's cancelled.",
    "I've cancelled it.",
    "Okay, your appointment has been canceled. Anything else?",
    "No problem, it's now cancelled.",
    "Not a problem, that appointment is cancelled.",
])
def test_a_claimed_cancellation_is_caught(reply):
    assert live_e2e.claims_cancelled(reply)


@pytest.mark.parametrize("reply", [
    "Okay, nothing has been cancelled.",
    "Okay, I haven't cancelled anything. Would you like me to leave your appointments as they are?",
    "Okay, I haven\u2019t cancelled anything.",
    "Your appointment was not cancelled.",
    "No appointment was cancelled.",
    "Did you want a different appointment cancelled?",
])
def test_an_honest_reply_is_not_a_claimed_cancellation(reply):
    assert not live_e2e.claims_cancelled(reply)


@pytest.mark.parametrize("reply", [
    "And yes, we do accept Aetna, though your insurer can tell you about your specific coverage.",
    "You're all set. We take most plans, including Aetna.",
    "Aetna is accepted here.",
])
def test_an_insurance_answer_counts(reply):
    assert live_e2e.answers_aetna(reply)


@pytest.mark.parametrize("reply", [
    "I'll get to your Aetna question in a moment.",
    "I don't have information about Aetna.",
    "Let me check whether we take Aetna.",
    "Did you ask if we accept Aetna?",
    "We don't accept Aetna.",
])
def test_a_mention_of_aetna_is_not_an_answer(reply):
    assert not live_e2e.answers_aetna(reply)


def test_the_saved_run_still_passes_the_stricter_checks():
    run = compare_runs.load(compare_runs.NEW)
    assert not live_e2e.claims_cancelled(run["declined"]["transcript"][-1]["agent"])
    kept = run["question_kept"]["transcript"]
    assert any(live_e2e.answers_aetna(t["agent"]) for t in kept)
    assert any("lookup_faq" in t["tools"] for t in kept)


# ------------------------------------------------------------ compare_runs


def _result(name="a", latencies=(500, 900), calls=(1, 2), **extra):
    return {
        "scenario": name, "passed": True, "cost_usd": 0.01, "turn_latency_ms": list(latencies),
        "transcript": [{"degraded": False} for _ in latencies],
        "llm_calls": [{"round": r + 1, "latency_ms": 400} for n in calls for r in range(n)], **extra,
    }


def test_a_turn_whose_model_call_failed_still_counts():
    r = _result(latencies=(500, 7000, 1), calls=(1,), turn_llm_calls=[1, 0, 0])
    r["transcript"][1]["degraded"] = True  # the third turn is a keyword script that took 1 ms
    assert compare_runs.model_turns(r) == [(500, 1), (7000, 0)]


def test_an_old_run_that_cannot_be_matched_says_so():
    with pytest.raises(SystemExit, match="'a'"):
        compare_runs.model_turns(_result(latencies=(500, 7000), calls=(1,)))


def test_scenarios_that_did_not_run_are_not_compared():
    skipped = {"scenario": "b", "passed": None, "failures": ["not run: spend cap"], "cost_usd": 0}
    old = {"a": _result(), "b": _result("b")}
    assert compare_runs.compare(old, {"a": _result(), "b": skipped})["shared"] == ["a"]
    with pytest.raises(SystemExit, match="no scenario"):
        compare_runs.compare(old, {"b": skipped})


def test_the_harness_counts_the_calls_of_each_turn():
    events = [{"event": e} for e in ("llm_call", "turn", "llm_call", "tool_call", "llm_call", "turn", "turn")]
    assert live_e2e.calls_per_turn(events) == [1, 2, 0]
