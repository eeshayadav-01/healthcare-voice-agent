"""The Evaluations page shows what the committed result files say, and nothing else."""

import json
import re
import statistics
import sys
from pathlib import Path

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
    assert round(t["median_ms"] / 1000, 1) == round(statistics.median(waits) / 1000, 1)
    voice = json.loads((ROOT / "evals/voice/2026-12-22-deepgram.json").read_text())["turns"]
    assert REPORT["voice"]["median_ms"] == statistics.median(v["response_gap_ms"] for v in voice)
    assert REPORT["voice"]["turns"] == len(voice) == sum(b["count"] for b in REPORT["voice"]["histogram"])


def test_the_page_shows_the_figures_with_their_sample_and_date():
    for text in (
        "18 of 19 live test calls passed", "19 scripted calls on December 22, 2026, one run", "median reply, 86 turns 1.1 s",
        "average Claude cost per call $0.024", "16 spoken turns in 3 calls", "median delay, 16 turns 3.7 s",
        "15 shared scenarios December 14 December 22", "Median reply 1.8 s 1.1 s", "2 of 6", "5 of 5",
        "They don't show that the agent is reliable",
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
    for call in data["before"] + data["after"]:
        assert set(call) == {"caller", "agent", "tools"} and call["caller"] == data["question"]
        # The two kinds of reply: an answer, or only the app's offer of staff.
        assert build_report.said_no_advice(call["agent"]) is (call["tools"] == [])
    assert not re.search(r"sess_|sk-|@|\d{3}-\d{3}-\d{4}", text)
