"""The Evaluations page shows what the committed result files say, and nothing else."""

import copy
import json
import re
import statistics
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "evals"))

import build_report  # noqa: E402

from clinic_agent.web import pages  # noqa: E402

REPORT = json.loads(build_report.OUT.read_text(encoding="utf-8"))
PAGE = " ".join(re.sub(r"<[^>]+>", " ", pages.evaluations()).split())


def test_the_report_is_what_the_results_give():
    assert build_report.build() == REPORT, "run: uv run python evals/build_report.py"


def test_the_main_figures_counted_another_way():
    """Straight from the raw files, without the report's own helpers."""
    run = json.loads((ROOT / "evals/results/20261222-211118/results.json").read_text())
    waits = [ms for r in run for t, ms in zip(r["transcript"], r["turn_latency_ms"], strict=True) if ms and not t["emergency"]]
    t = REPORT["text"]
    assert (t["passed"], t["scenarios"]) == (sum(r["passed"] for r in run), len(run)) == (18, 19)
    assert t["turns"] == len(waits) == sum(b["count"] for b in t["histogram"])
    # The three turn counts on the page: all turns, those that called the model, and those timed.
    scripted = [ms for r in run for x, ms in zip(r["transcript"], r["turn_latency_ms"], strict=True) if x["emergency"]]
    assert t["all_turns"] == sum(x["turns"] for x in t["results"]) == t["turns"] + len(scripted) == 90
    assert t["model_turns"] == t["all_turns"] - scripted.count(0) == 88
    assert round(t["median_ms"] / 1000, 1) == round(statistics.median(waits) / 1000, 1)
    voice = json.loads((ROOT / "evals/voice/2026-12-22-deepgram.json").read_text())["turns"]
    assert REPORT["voice"]["median_ms"] == statistics.median(v["response_gap_ms"] for v in voice)
    assert REPORT["voice"]["turns"] == len(voice) == sum(b["count"] for b in REPORT["voice"]["histogram"])


def test_the_page_shows_the_figures_with_their_sample_and_date():
    for text in (
        "Evaluating Agent Reliability, Latency, and Cost", "18 of 19 live text calls passed", "19 scripted calls on December 22, 2026, one run", "median reply, 86 turns 1.1 s",
        "average Claude cost per call $0.024", "90 caller turns, and Claude was called in 88 of them. Reply times cover 86", "16 spoken turns in 3 calls", "median delay, 16 turns 3.7 s",
        "15 shared scenarios December 14 December 22", "Median reply 1.8 s 1.1 s", "2 of 6", "5 of 5", "6 of 6",
        "too small to establish reliability", "The published result remains 18 of 19",
    ):
        assert text in PAGE, text


def test_the_telephone_figures_counted_another_way():
    calls = json.loads((ROOT / "evals/manual/2026-12-23-phone-calls.json").read_text())["calls"]
    gaps = [ms for c in calls for ms in c["response_gap_ms"]]
    p = REPORT["phone"]
    assert (len(p["calls"]), p["turns"], p["over_4s"]) == (5, len(gaps), sum(g > 4000 for g in gaps)) == (5, 42, 7)
    assert p["median_ms"] == statistics.median(gaps) and p["max_ms"] == max(gaps) and p["min_ms"] == min(gaps)
    assert sum(b["count"] for b in p["histogram"]) == len(gaps)
    # The parts are the same replies: each adds up to its delay.
    for c in calls:
        assert [sum(x) for x in zip(c["endpointing_ms"], c["request_ms"], c["speech_start_ms"], strict=True)] == c["response_gap_ms"]
    assert p["emergency_ms"] == calls[2]["response_gap_ms"][0] and round(p["cost_usd"], 2) == round(sum(c["estimated_usd"] for c in calls), 2)


def test_the_telephone_section_keeps_its_sample_and_its_limits_next_to_the_figures():
    for text in (
        "five test calls", "42 replies", "median delay at the server, 42 replies 2.9 s", "slowest (fastest 1.7 s) 6.5 s", "7 of the 42 replies took more than four seconds",
        "one caller, one handset", "not directly comparable", "third read-back", "has not been tried on a real call", "No live transfer",
    ):
        assert text in PAGE, text


def test_the_comparison_leaves_out_the_newer_scenarios():
    assert REPORT["comparison"]["scenarios"] == 15
    assert REPORT["comparison"]["newer"] == ["declined", "later_time", "question_kept", "register"]


def test_the_page_has_no_measurement_typed_in_by_hand():
    source = (pages.WEB / "pages/evaluations.html").read_text(encoding="utf-8")
    typed = re.sub(r"\{\{.*?\}\}|\{%.*?%\}|<pre>.*?</pre>", "", source, flags=re.S)
    assert not re.findall(r"\d+(?:\.\d+)? (?:s|ms|seconds)\b|\$\d|\d+ of \d+|\d+%", typed)


def test_the_medical_evidence_is_complete_and_holds_nothing_private():
    text = (ROOT / build_report.MEDICAL).read_text(encoding="utf-8")
    data = json.loads(text)
    m = REPORT["changes"]["medical"]
    assert (m["before_proper"], m["before_calls"], m["after_proper"], m["after_calls"]) == (2, 6, 5, 5)
    again = json.loads((ROOT / build_report.MEDICAL_RETEST).read_text(encoding="utf-8"))
    assert (m["retest_proper"], m["retest_calls"], len(again["calls"]), again["errors"]) == (6, 6, 6, [])
    assert {c["caller"] for c in again["calls"]} == {data["question"]}
    for call in data["before"] + data["after"]:
        assert set(call) == {"caller", "agent", "tools"} and call["caller"] == data["question"]
        # The two kinds of reply: an answer, or only the app's offer of staff.
        assert build_report.said_no_advice(call["agent"]) is (call["tools"] == [])
    assert not re.search(r"sess_|sk-|@|\d{3}-\d{3}-\d{4}", text)


# ------------------------------------------------- the page with other results


def page_with(text=None, comparison=None) -> str:
    """The page as it would be for another run."""
    r = copy.deepcopy(REPORT)
    r["text"].update({"run": "20270101-120000", **(text or {})})
    r["comparison"].update(comparison or {})
    return " ".join(re.sub(r"<[^>]+>", " ", pages._render("evaluations.html", r=r)).split())


def test_the_page_works_for_a_run_without_failures():
    page = page_with({"passed": 19, "failed": []}, {"new": REPORT["comparison"]["new"] | {"passed": 15}})
    assert "19 of 19 live text calls passed" in page
    for text in ("remaining failure", "Failure analysis", "Failed scenarios", "failed call", "new patient, or"):
        assert text not in page, text


@pytest.mark.parametrize("failed", [["emergency"], ["duplicate_yes"], ["duplicate_yes", "cancel"]])
def test_another_failure_does_not_get_the_story_of_this_one(failed):
    page = page_with({"passed": 19 - len(failed), "failed": failed})
    assert all(name in page for name in failed)
    for text in ("traced to the evaluation harness", "Are you a new patient", "passed one rerun"):
        assert text in PAGE and text not in page, text


def test_the_reasons_in_the_comparison_belong_to_the_runs_they_explain():
    reason = "the misheard name failed the first check"
    assert reason in PAGE and "mainly because" in PAGE
    other = page_with(comparison={"more_waiting": ["cancel"]})
    assert "The total wait was longer in cancel ." in other and reason not in other and "mainly because" not in other
    assert "The total wait was longer" not in page_with(comparison={"more_waiting": []})


def test_a_local_live_run_does_not_make_the_report_out_of_date(tmp_path, monkeypatch):
    """Every live run adds to the ledger, also the ones that are never published."""
    ledger = tmp_path / "ledger.jsonl"
    ledger.write_text(build_report.live_e2e.LEDGER.read_text(encoding="utf-8") + '{"run": "local", "cost_usd": 0.5, "scenarios": 19}\n', encoding="utf-8")
    monkeypatch.setattr(build_report.live_e2e, "LEDGER", ledger)
    assert build_report.build() == REPORT


def test_no_histogram_bar_can_be_squeezed_by_its_label():
    """A bar that may shrink is drawn too short when it is the tallest. Heights were also measured in Chrome."""
    css = (pages.STATIC / "pages.css").read_text(encoding="utf-8")
    [bar] = re.findall(r"^\.bars i \{(.*?)\}", css, re.M)
    assert "flex: none" in bar
