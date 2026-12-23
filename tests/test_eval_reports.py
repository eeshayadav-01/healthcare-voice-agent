"""The published evaluation numbers must follow from the committed result files."""

import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "evals"))

import compare_runs  # noqa: E402
import voice_latency  # noqa: E402

EVALS_README = (ROOT / "evals" / "README.md").read_text()


def test_the_voice_file_holds_numbers_only():
    turns = json.loads(voice_latency.VOICE.read_text())["turns"]
    for turn in turns:
        assert set(turn) == {"call", *voice_latency.FIELDS}
        assert all(type(v) is int for v in turn.values())


def test_extract_keeps_no_session_ids_and_skips_turns_without_a_voice_delay():
    timing = {"event": "client_timing", "session_id": "sess_a", "recognition": "final",
              "endpointing_ms": 1, "request_ms": 2, "speech_start_ms": 3, "response_gap_ms": 6}
    lines = [timing, {**timing, "response_gap_ms": None}, {**timing, "session_id": "sess_b"}, {"event": "turn"}]
    log = "INFO: connection open\n" + "\n".join(f"2026-12-22 16:08:35,515 {json.dumps(x)}" for x in lines)
    row = {"endpointing_ms": 1, "request_ms": 2, "speech_start_ms": 3, "response_gap_ms": 6}
    assert voice_latency.extract(log) == [{"call": 1, **row}, {"call": 2, **row}]


def test_the_published_voice_delay_matches_the_file():
    s = voice_latency.summary(json.loads(voice_latency.VOICE.read_text())["turns"])
    published = f"median {s['median_ms'] / 1000:.1f} s over {s['turns']} spoken turns in {s['calls']} calls"
    for doc in ("README.md", "ENGINEERING_NOTES.md", "evals/README.md"):
        assert published in " ".join((ROOT / doc).read_text().split()), doc
    assert f"{s['min_ms'] / 1000:.1f} to {s['max_ms'] / 1000:.1f} s" in EVALS_README


def test_the_published_comparison_matches_the_results():
    c = compare_runs.compare(compare_runs.load(compare_runs.OLD), compare_runs.load(compare_runs.NEW))
    old, new = c["old"], c["new"]
    assert len(c["shared"]) == 15
    for row in (
        f"| Passed | {old['passed']}/15 | {new['passed']}/15 |",
        f"| Turns that called the model | {old['turns']} | {new['turns']} |",
        f"| Median turn | {old['turn_median_ms']:,} ms | {new['turn_median_ms']:,} ms |",
        f"| p90 turn | {old['turn_p90_ms']:,} ms | {new['turn_p90_ms']:,} ms |",
        f"| Turns needing one model call | {old['one_call_turns']} of {old['turns']} | {new['one_call_turns']} of {new['turns']} |",
        f"| Model calls per turn | {old['calls_per_turn']} | {new['calls_per_turn']} |",
        f"| Median model call | {old['call_median_ms']:,} ms | {new['call_median_ms']:,} ms |",
        f"| Cost | ${old['cost_usd']:.2f} | ${new['cost_usd']:.2f} |",
    ):
        assert row in EVALS_README, row
    assert f"less in {len(c['less_waiting'])} of the 15" in " ".join(EVALS_README.split())
    assert c["more_waiting"] == ["catherine_lee"]


def test_the_published_calls_per_turn_count_every_turn_that_called_the_model():
    s = compare_runs.stats(list(compare_runs.load(compare_runs.NEW).values()))
    assert f"| LLM calls per caller turn | {s['calls_per_turn']} ({s['calls']} calls, {s['turns']} turns) |" in EVALS_README
    assert f"{s['calls_per_turn']} LLM calls per turn" in (ROOT / "ENGINEERING_NOTES.md").read_text()


def test_every_run_in_the_table_has_its_real_score():
    # Only published runs: a new local run must not break the suite.
    rows = re.findall(r"^\| `([\w-]+)` \|.*?\| (\d+/\d+) \|", EVALS_README, re.M)
    assert len(rows) == 9
    for name, score in rows:
        [folder] = (ROOT / "evals" / "results").glob(f"*-*-{name}")
        results = json.loads((folder / "results.json").read_text())
        assert score == f"{sum(bool(r['passed']) for r in results)}/{len(results)}", name
