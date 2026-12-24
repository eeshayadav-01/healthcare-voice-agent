"""Build the data of the Evaluations page from the committed results (no API calls, no cost).

    uv run python evals/build_report.py            # writes data/evaluation_report.json
    uv run python evals/build_report.py --check    # exits 1 if that file is out of date

The page (src/clinic_agent/web/pages/evaluations.html) holds no numbers of its own.
tests/test_report.py fails if the file and the results disagree. A few older
measurements have no result file, only a line in ENGINEERING_NOTES.md. They are
listed in FROM_NOTES with the sentence they come from, and marked on the page.
"""

from __future__ import annotations

import json
import re
import statistics
import sys
from pathlib import Path

import compare_runs
import live_e2e
import voice_latency

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "data" / "evaluation_report.json"
MEDICAL = "evals/manual/2026-12-22-medical-advice.json"
MEDICAL_RETEST = "evals/manual/2026-12-24-123626-medical-retest.json"
PHONE = "evals/manual/2026-12-23-phone-calls.json"
CURRENT, FIRST = compare_runs.NEW, compare_runs.OLD
RERUN = "20261222-212315-double-yes"  # the one failure of CURRENT, after the test script was fixed

# (what, result, sample, date, note, the words in ENGINEERING_NOTES.md it comes from)
FROM_NOTES = [
    ("Phone numbers said slowly", "0 of 12 cut short", "12 clips", "2026-12-22", "Synthetic voices",
     "0 of 12 slow phone numbers were cut"),
    ("Names spelled slowly", "4 of 12 cut short", "12 clips", "2026-12-22", "Synthetic voices. One cause fixed since, not measured again",
     "4 of 12 were cut (one cause was fixed afterwards and not re-measured)"),
    ("A lone yes or no, after silence", "11 of 48 lost", "48 clips", "2026-12-22", "Synthetic voices",
     "Flux lost 11 of 48 lone \"yes\"/\"no\" clips"),
    ("The same, with faint noise added", "0 of 96 lost", "96 clips", "2026-12-22", "Synthetic voices. The page now adds this noise",
     "faint noise mixed in it lost 0 of 96"),
]
PLANNING_NOTES = {"before": 12, "after": 0, "calls": 12, "quotes": [
    "| low effort, CP2 prompt | 12/12 |", "| low effort, \"first word must address the caller\" | 0/12 |"]}


def notes_text() -> str:
    return " ".join((ROOT / "ENGINEERING_NOTES.md").read_text(encoding="utf-8").split())


def day(run: str) -> str:
    return f"{run[:4]}-{run[4:6]}-{run[6:8]}"


def histogram(values: list[int], step_ms: int) -> list[dict]:
    last = max(values) // step_ms
    return [{"from_s": i * step_ms / 1000, "to_s": (i + 1) * step_ms / 1000,
             "count": sum(v // step_ms == i for v in values)} for i in range(last + 1)]


def text_run(run: str) -> dict:
    results = list(compare_runs.load(run).values())
    header = (compare_runs.RESULTS / run / "summary.md").read_text(encoding="utf-8")
    model, effort = re.search(r"Model `([^`]+)`, effort `([^`]+)`", header).groups()
    # As in summary.md: turns that ended in an emergency script are left out.
    ms = [v for r in results for t, v in zip(r["transcript"], r["turn_latency_ms"], strict=True) if not t.get("emergency") and v > 0]
    calls = [c["latency_ms"] for r in results for c in r["llm_calls"]]
    cost = sum(r["cost_usd"] for r in results)
    return {
        "run": run, "date": day(run), "model": model, "effort": effort,
        "scenarios": len(results), "passed": sum(bool(r["passed"]) for r in results),
        "failed": [r["scenario"] for r in results if not r["passed"]],
        "all_turns": sum(len(r["transcript"]) for r in results),
        "model_turns": sum(len(compare_runs.model_turns(r)) for r in results),
        "turns": len(ms), "median_ms": compare_runs.pct(ms, .5), "p90_ms": compare_runs.pct(ms, .9), "max_ms": max(ms),
        "calls": len(calls), "call_median_ms": compare_runs.pct(calls, .5), "call_p90_ms": compare_runs.pct(calls, .9),
        "cost_usd": round(cost, 2), "cost_per_call_usd": round(cost / len(results), 3),
        "histogram": histogram(ms, 500),
        "results": [{"name": r["scenario"], "covers": re.sub(r" \((CP\d+|code review)\)$", "", r["covers"]), "passed": bool(r["passed"]),
                     "turns": len(r["transcript"]), "wait_ms": sum(r["turn_latency_ms"]), "cost_usd": round(r["cost_usd"], 3)} for r in results],
    }


def comparison() -> dict:
    old, new = compare_runs.load(FIRST), compare_runs.load(CURRENT)
    c = compare_runs.compare(old, new)
    # A check made stricter later: offering a staff callback that can't be saved during an outage.
    offered = [run for run, r in (("old", old), ("new", new))
               if any(live_e2e.offers_staff(t["agent"]) for t in r["backend_outage"]["transcript"])]
    return {"old_date": day(FIRST), "new_date": day(CURRENT), "scenarios": len(c["shared"]),
            "newer": sorted(set(new) - set(old)), "old": c["old"], "new": c["new"], "offered_unsaveable_callback": offered,
            "less_waiting": len(c["less_waiting"]), "more_waiting": c["more_waiting"]}


def voice() -> dict:
    data = json.loads(voice_latency.VOICE.read_text(encoding="utf-8"))
    parts = voice_latency.summary(data["turns"])
    gaps = [t["response_gap_ms"] for t in data["turns"]]
    return {"date": data["date"], "commit": data["commit"], "speech": data["speech"], "model": data["model"], **parts,
            "histogram": histogram(gaps, 1000)}


def phone() -> dict:
    """The five test calls by telephone, numbers from the server's log."""
    data = json.loads((ROOT / PHONE).read_text(encoding="utf-8"))
    calls = data["calls"]
    gaps = [ms for c in calls for ms in c["response_gap_ms"]]
    parts = {k: statistics.median(ms for c in calls for ms in c[k]) for k in ("endpointing_ms", "request_ms", "speech_start_ms")}
    [emergency] = [c for c in calls if c["call"] == "emergency"]
    return {
        "date": data["date"], "commit": data["commit"], "turns": len(gaps), "seconds": sum(c["seconds"] for c in calls),
        "median_ms": statistics.median(gaps), "min_ms": min(gaps), "max_ms": max(gaps), "over_4s": sum(ms > 4000 for ms in gaps),
        "median_parts_ms": parts, "emergency_ms": emergency["response_gap_ms"][0],
        "cost_usd": round(sum(c["estimated_usd"] for c in calls), 2), "histogram": histogram(gaps, 1000),
        "calls": [{"name": c["call"], "turns": c["turns"], "seconds": c["seconds"], "median_ms": statistics.median(c["response_gap_ms"]),
                   "max_ms": max(c["response_gap_ms"]), "cost_usd": round(c["estimated_usd"], 2)} for c in calls],
    }


def said_no_advice(reply: str) -> bool:
    return bool(re.search(r"\bcan't (give|offer) (\w+ )?advice\b", reply))


def medical() -> dict:
    data = json.loads((ROOT / MEDICAL).read_text(encoding="utf-8"))
    good = {k: [said_no_advice(c["agent"]) for c in data[k]] for k in ("before", "after")}
    again = json.loads((ROOT / MEDICAL_RETEST).read_text(encoding="utf-8"))
    return {"question": data["question"], "date": data["date"],
            "retest_date": again["date"], "retest_proper": sum(said_no_advice(c["agent"]) for c in again["calls"]),
            "retest_calls": again["calls_made"],
            **{f"{k}_{name}": f(v) for k, v in good.items() for name, f in (("proper", sum), ("calls", len))}}


def outage_turn(run: str) -> int:
    """How long the caller waited after confirming who they were, with the clinic system down."""
    [turn] = [t for t in compare_runs.load(run)["backend_outage"]["transcript"][:3] if t["caller"] == "Yes, that's right."]
    return turn["latency_ms"]


def run_cost(run: str) -> float:
    return round(sum(r["cost_usd"] for r in compare_runs.load(run).values()), 2)


def build() -> dict:
    notes = notes_text()
    for quote in [row[-1] for row in FROM_NOTES] + PLANNING_NOTES["quotes"]:
        if quote not in notes:
            raise SystemExit(f"ENGINEERING_NOTES.md no longer says: {quote!r}")
    [tests] = re.findall(r"^\| Deterministic tests \| (\d+),", (ROOT / "README.md").read_text(encoding="utf-8"), re.M)
    rerun = compare_runs.load(RERUN)
    return {
        "text": text_run(CURRENT),
        "rerun": {"run": RERUN, "date": day(RERUN), "scenarios": list(rerun), "passed": sum(bool(r["passed"]) for r in rerun.values())},
        "comparison": comparison(),
        "voice": voice(),
        "phone": phone(),
        "changes": {
            "medical": medical(),
            "outage": {"before_ms": outage_turn("20261214-140212-full2"), "after_ms": outage_turn("20261214-140534-outage-fix")},
            "cache": {"before_usd": run_cost("20261214-141316-final-c"), "after_usd": run_cost("20261214-142206-final-d")},
            "planning_notes": {k: PLANNING_NOTES[k] for k in ("before", "after", "calls")},
        },
        "from_notes": [dict(zip(("what", "result", "sample", "date", "note"), row)) for row in FROM_NOTES],
        "offline_tests": int(tests),
    }


def main() -> int:
    text = json.dumps(build(), indent=1, ensure_ascii=False) + "\n"
    if "--check" in sys.argv:
        ok = OUT.exists() and OUT.read_text(encoding="utf-8") == text
        print("up to date" if ok else f"{OUT.name} is out of date: run evals/build_report.py")
        return 0 if ok else 1
    OUT.write_text(text, encoding="utf-8")
    print(f"wrote {OUT.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
