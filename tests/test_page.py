"""The live demo page: its numbers, links and promises are checked against the repository."""

import json
import re
import statistics
from pathlib import Path

import pytest

from clinic_agent.backend.seed import PATIENTS

ROOT = Path(__file__).resolve().parent.parent
STATIC = ROOT / "src/clinic_agent/web/static"
PAGE = (STATIC / "index.html").read_text(encoding="utf-8")
APP = (STATIC / "app.js").read_text(encoding="utf-8")


def metric(name):
    return re.search(rf'<div><b data-metric="{name}">(.*?)</b>(.*?)</div>', PAGE, re.S).groups()


def test_the_text_evaluation_numbers_come_from_the_saved_run():
    run = json.loads((ROOT / "evals/results/20261222-211118/results.json").read_text())
    rerun = json.loads((ROOT / "evals/results/20261222-212315-double-yes/results.json").read_text())
    value, about = metric("passed")
    assert value == f"{sum(r['passed'] for r in run)} of {len(run)}"
    assert [r["scenario"] for r in run if not r["passed"]] == ["duplicate_yes"] == [r["scenario"] for r in rerun if r["passed"]]
    assert "traced to the evaluation harness" in about
    value, about = metric("cost")
    assert value == f"${sum(r['cost_usd'] for r in run) / len(run):.3f}" and "speech not included" in about
    # As evals/live_e2e.py counts them: turns that ended in an emergency script are left out.
    turns = [ms for r in run for t, ms in zip(r["transcript"], r["turn_latency_ms"], strict=True) if not t.get("emergency") and ms > 0]
    value, about = metric("text")
    assert value == f"{statistics.median(turns) / 1000:.1f} s" and f"{len(turns)} turns" in about and "text evaluation" in about


def test_the_voice_number_is_the_published_measurement():
    value, about = metric("voice")
    published = " ".join((ROOT / "evals/README.md").read_text(encoding="utf-8").split())
    assert f"median {value} over 16 spoken turns in 3 calls" in published and "16 turns in 3 calls" in about


def test_the_telephone_number_is_measured_and_kept_apart_from_the_browser():
    calls = json.loads((ROOT / "evals/manual/2026-12-23-phone-calls.json").read_text())["calls"]
    gaps = [ms for c in calls for ms in c["response_gap_ms"]]
    value, about = metric("phone")
    assert value == f"{statistics.median(gaps) / 1000:.1f} s"
    assert f"{len(gaps)} replies in {len(calls)} calls" in about and "at the server. Not comparable with browser voice" in about
    assert "browser voice" in metric("voice")[1]


def test_the_patient_suggested_to_telephone_callers_exists():
    assert "This is Maria Garcia, born July 22, 1990. Please cancel my appointment." in PAGE
    assert ("Maria", "Garcia", "1990-07-22") in {tuple(p[:3]) for p in PATIENTS}


def test_the_number_of_offline_tests_is_the_readmes():
    assert f"| Deterministic tests | {metric('tests')[0]}," in (ROOT / "README.md").read_text(encoding="utf-8")


def test_the_made_up_callers_exist():
    listed = re.findall(r"<tr><td>(\w+ \w+)</td><td>(\w+) (\d+), (\d{4})</td></tr>", PAGE)
    months = "January February March April May June July August September October November December".split()
    known = {(f"{first} {last}", dob) for first, last, dob, _ in PATIENTS}
    assert len(listed) == 6
    for name, month, day, year in listed:
        assert (name, f"{year}-{months.index(month) + 1:02d}-{int(day):02d}") in known


def test_every_element_the_script_uses_is_on_the_page():
    ids = re.findall(r'\bid="([^"]+)"', PAGE)
    assert len(ids) == len(set(ids))
    assert set(re.findall(r'\$\("([^"]+)"\)', APP)) <= set(ids)


def test_the_page_loads_nothing_from_other_sites():
    css = (STATIC / "style.css").read_text()
    for name in re.findall(r'url\("([^"]+)"\)', css):
        assert (STATIC / name).is_file()
    assert "http" not in css and not re.search(r'<(?:script|link|img)[^>]+(?:src|href)="http', PAGE)


def test_every_way_out_of_a_call_tells_the_server():
    end = APP[APP.index("function endCall("):APP.index("// ---------------------------------------------------------------- wiring")]
    assert "sendBeacon(`/api/sessions/${session}/end`)" in end and "api(`/api/sessions/${session}/end`, {})" in end
    # Nothing else may drop the session: that would leave a call open on the server.
    assert APP.count("ui.session = null") == 1 and "ui.session = null" in end


@pytest.mark.parametrize("file", ["index.html", "app.js", "report.js", "timeline.js"])
def test_sample_figures_from_the_mockups_are_not_published(file):
    text = (STATIC / file).read_text(encoding="utf-8")
    for sample in ("$0.021", "0:43", "1.9 s", "3,860", "$0.03<"):
        assert sample not in text
