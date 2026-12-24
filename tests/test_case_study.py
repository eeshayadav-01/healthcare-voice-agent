"""The case study: one text for GitHub and the site, whose numbers come from the results."""

import json
import re
import sys
from pathlib import Path
from statistics import median

import pytest

from clinic_agent import turns
from clinic_agent.agent import engine
from clinic_agent.config import PROJECT_ROOT, REPORT_PATH
from clinic_agent.tools import executor
from clinic_agent.web import pages

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "evals"))
import turn_wait  # noqa: E402

TEXT = (PROJECT_ROOT / pages.CASE_STUDY).read_text(encoding="utf-8")
FLAT = " ".join(TEXT.split())
R = json.loads(REPORT_PATH.read_text(encoding="utf-8"))
NOTES = " ".join((PROJECT_ROOT / "ENGINEERING_NOTES.md").read_text(encoding="utf-8").split())
SECTIONS = [
    "Problem and motivation", "Scope and requirements", "System architecture", "Design decisions and alternatives",
    "Voice pipeline and turn-taking", "LLM orchestration and tool calling", "Safety and identity verification", "Reliability and failure recovery",
    "Evaluation strategy", "Failure analysis", "Debugging methodology", "Latency and cost optimization", "Measured results", "Lessons learned",
    "Limitations and roadmap",
]


def s(ms: float) -> str:
    return f"{ms / 1000:.1f} s"


def phone_claims() -> list[str]:
    """The five live phone calls, from the measurements saved from the server's log."""
    calls = json.loads((PROJECT_ROOT / "evals/manual/2026-12-23-phone-calls.json").read_text(encoding="utf-8"))["calls"]
    gaps = [gap for call in calls for gap in call["response_gap_ms"]]
    assert len(calls) == 5 and sum(gap > 4000 for gap in gaps) == 7 and "Seven took more than 4 s" in FLAT
    assert calls[0]["read_backs"].count("register") == 3 and "right on the third read-back" in FLAT
    assert not calls[2]["tools"]  # nothing was booked in the emergency call
    assert calls[3]["tools"][-1] == ["reschedule_appointment", True]  # proposed, never confirmed
    rows = [f"| {s(median(call['response_gap_ms']))} | ${call['estimated_usd']:.2f} |" for call in calls]
    return [*rows, f"The 911 message started after {s(calls[2]['response_gap_ms'][0])}",
            f"Across the {len(gaps)} replies, the median delay was {s(median(gaps))} and the longest was {s(max(gaps))}", "Seven took more than 4 s",
            f"| median {s(median(gaps))}, range {min(gaps) / 1000:.1f} to {s(max(gaps))} | {len(gaps)} replies in {len(calls)} calls, one caller"]


def claims() -> list[str]:
    """Every sentence part that holds a measurement, built from the result files and the code."""
    t, v, c, ch = R["text"], R["voice"], R["comparison"], R["changes"]
    part, m, p, old, new = v["median_parts_ms"], ch["medical"], ch["planning_notes"], c["old"], c["new"]
    clips = {x["what"]: x["result"].rsplit(" ", 1)[0].replace(" cut", "") for x in R["from_notes"]}
    wait = turn_wait.results(json.loads(turn_wait.SAVED.read_text(encoding="utf-8")))["without a pause"]
    before, after = clips["A lone yes or no, after silence"], clips["The same, with faint noise added"]
    return [
        f"{t['passed']} of {t['scenarios']} live text calls passed", f"the median delay was {s(v['median_ms'])} over {v['turns']} turns",
        f"holds a turn for {turns.GRACE_S:g} s by default, {turns.COMPLETE_HOLD_S:g} s after a complete answer such as a question or a full birth date, {turns.YES_HOLD_S:g} s after a yes to a read-back, and {turns.DETAIL_HOLD_S:g} s during an incomplete",
        f"Flux lost {before} lone yes or no clips", f"it lost {after}, so", f"{clips['Names spelled slowly']} synthetic clips were cut short",
        f"limit a turn to {engine.MAX_TOOL_ROUNDS} rounds of tool calls and {engine.TURN_DEADLINE_S:g} seconds",
        f"in {t['scenarios']} scenarios", f"answered properly in {m['before_proper']} of {m['before_calls']} calls", f"{m['after_proper']} of {m['after_calls']} calls answered properly",
        f"{m['retest_proper']} of {m['retest_calls']} answered properly",
        f"On the {c['scenarios']} scenarios that both runs share, {new['one_call_turns']} of {new['turns']} turns", f"compared with {old['one_call_turns']} of {old['turns']} on December 14",
        f"decreased from {s(old['turn_median_ms'])} to {s(new['turn_median_ms'])}", f"in {p['before']} of {p['calls']} trials", f"reduced this to {p['after']} of {p['calls']}",
        f"one outage turn from {s(ch['outage']['before_ms'])} to {s(ch['outage']['after_ms'])}", f"from ${ch['cache']['before_usd']:.2f} to ${ch['cache']['after_usd']:.2f}",
        f"Of the {s(v['median_ms'])} median browser voice delay, about {s(part['endpointing_ms'])} is end-of-turn detection, {s(part['request_ms'])} is reply generation, and {s(part['speech_start_ms'])} is the time to first audio",
        f"| {t['passed']} of {t['scenarios']} | {t['scenarios']} scripted calls", f"median {s(t['median_ms'])}, 90th percentile {s(t['p90_ms'])} | {t['turns']} turns",
        f"${t['cost_per_call_usd']:.3f} on average | {t['scenarios']} calls",
        f"median {s(v['median_ms'])}, range {v['min_ms'] / 1000:.1f} to {s(v['max_ms'])} | {v['turns']} turns in {v['calls']} calls, one speaker",
        f"a median delay of {s(v['median_ms'])}", f"remains {t['passed']} of {t['scenarios']}", "one run passed 19 of 19 while",  # checked below
        f"reduced that wait to {turns.COMPLETE_HOLD_S:g} s", f"shortened {wait['shortened']} of {wait['timed']} turns",
        f"average wait from {wait['mean_old_s']:.2f} s to {wait['mean_new_s']:.2f} s",
        "the 5 second limit", *phone_claims(),
    ]


def test_every_measurement_is_the_measured_one():
    rest = FLAT
    for claim in claims():
        assert claim in FLAT, claim
        rest = rest.replace(claim, "")
    # Nothing that looks like a measurement is left over, so a new number needs a source here.
    assert not re.findall(r"\$\d[\d.]*|\b\d+(?:\.\d+)? (?:s|ms|seconds?|%)(?!\w)|\b\d+ of \d+", rest)


def test_the_other_facts():
    run = json.loads((PROJECT_ROOT / "evals/results/20261222-172040-cp10-a/results.json").read_text())
    assert [r["passed"] for r in run] == [True] * 19
    session = (PROJECT_ROOT / "evals/manual/2026-12-14-browser-session.md").read_text(encoding="utf-8")
    assert "| 10 / 124 (" in session and "I made 10 calls with 124 turns" in FLAT
    assert len(re.findall(r"^\*\*\d\. ", session, re.M)) == 8 and "[eight issues]" in FLAT
    assert executor.MAX_VERIFY_ATTEMPTS == 2 and "Two failed attempts lock verification" in FLAT
    assert R["text"]["failed"] == ["duplicate_yes"] and "The failed scenario was `duplicate_yes`" in FLAT
    assert f"{R['offline_tests']:,} offline tests cover" in FLAT
    parts = R["voice"]["median_parts_ms"]
    assert "approximately half of the browser voice delay" in FLAT and 0.45 < parts["request_ms"] / R["voice"]["median_ms"] < 0.55
    assert 'lost 11 of 48 lone "yes"/"no" clips' in NOTES
    results = (PROJECT_ROOT / "evals/results/20261222-211118/summary.md").read_text(encoding="utf-8")
    quote = re.search(r"^> (.+)$", TEXT, re.M).group(1)
    assert quote in " ".join(results.split())  # the example read-back was really said


def test_the_sections_and_the_form_of_each_bug():
    assert re.findall(r"^## \d+\. (.+)$", TEXT, re.M) == SECTIONS
    assert [int(n) for n in re.findall(r"^## (\d+)\.", TEXT, re.M)] == list(range(1, 16))
    bugs = re.split(r"^### ", TEXT.split("## 10. ")[1].split("## 11. ")[0], flags=re.M)[1:]
    assert len(bugs) == 8
    for bug in bugs:
        name = bug.splitlines()[0]
        labels = re.findall(r"^- \*\*(.+?):\*\*", bug, re.M)
        assert [x for x in labels if x != "Detection gap"] == ["Symptom", "Root cause", "Resolution", "Trade-off", "Validation"], name
        assert "/commit/" in bug, name


def test_the_tests_and_commits_it_names_exist():
    for names, file in re.findall(r"\[((?:`test_\w+`(?: and )?)+)\]\(\.\./(tests/\w+\.py)\)", TEXT):
        source = (PROJECT_ROOT / file).read_text(encoding="utf-8")
        for name in re.findall(r"`(\w+)`", names):
            assert re.search(rf"def {name}\(", source), name
    assert len(re.findall(r"`test_\w+`", TEXT)) == 9
    # Checked against git by hand; the tests must also run from a copy without history.
    assert set(re.findall(r"/commit/(\w+)", TEXT)) == {"5c2cd33", "76ef8ba", "cb6c1ae", "94842df", "c3f8eb1", "5be12bf", "21bfe3d"}


def test_the_site_shows_the_same_text():
    html = pages.case_study()
    words = re.sub(r"&quot;", '"', re.sub(r"&amp;", "&", " ".join(re.sub(r"<[^>]+>", " ", html).split())))
    for name in SECTIONS:
        assert name in words
    assert html.count("<h2") == 16 and html.count("<table>") == len(re.findall(r"^\|(?:---\|)+$", TEXT, re.M))
    assert "](" not in words and "**" not in words
    assert 'href="/architecture">Architecture page' in html and 'href="/evaluations">Evaluations page' in html


@pytest.mark.parametrize("link, target", [
    ("adr/README.md", f"{pages.GITHUB}/blob/main/docs/adr/README.md"),
    ("../tests/test_engine.py", f"{pages.GITHUB}/blob/main/tests/test_engine.py"),
    ("../evals/manual/x.md#issues-found", f"{pages.GITHUB}/blob/main/evals/manual/x.md#issues-found"),
    ("../src/clinic_agent/web/pages/evaluations.html", "/evaluations"),
    ("#8-reliability", "#8-reliability"), ("https://example.com", "https://example.com"),
])
def test_links_work_on_the_site(link, target):
    assert pages.site_link(link) == target
