"""Compare two live runs on the scenarios they share (no API calls, no cost).

    uv run python evals/compare_runs.py [OLD_RUN] [NEW_RUN]

A run's summary.md can't be compared directly with another's: the scenario
lists differ, and it leaves out turns that ended in an emergency script, even
when the model was the one to report the emergency. Here every turn that called
the model counts, in both runs.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

RESULTS = Path(__file__).parent / "results"
OLD, NEW = "20261214-142206-final-d", "20261222-172040-cp10-a"


def load(run: str) -> dict[str, dict]:
    return {r["scenario"]: r for r in json.loads((RESULTS / run / "results.json").read_text())}


def pct(values: list[int], q: float) -> int:
    """Same nearest-rank rule as live_e2e.py, so the numbers match its summaries."""
    s = sorted(values)
    return s[min(len(s) - 1, round(q * (len(s) - 1)))]


def model_turns(result: dict) -> list[tuple[int, int]]:
    """(latency in ms, completed model calls) of each turn that called the model.

    A failed call isn't logged, so a turn where the model failed has 0 calls; it
    still counts, because the caller waited for it. Older runs, up to cp10-a, don't
    record the calls per turn, so they are worked out from the call log.
    """
    if "turn_llm_calls" in result:
        rows = zip(result["turn_latency_ms"], result["turn_llm_calls"], result["transcript"], strict=True)
        return [(ms, n) for ms, n, t in rows if n or t["degraded"]]
    calls: list[int] = []
    for c in result["llm_calls"]:
        if c["round"] == 1:
            calls.append(0)
        calls[-1] += 1
    waits = [ms for ms in result["turn_latency_ms"] if ms > 0]
    if len(waits) != len(calls):
        raise SystemExit(f"{result['scenario']!r}: can't tell which turns called the model (a failed call?)")
    return list(zip(waits, calls))


def stats(results: list[dict]) -> dict:
    turns = [t for r in results for t in model_turns(r)]
    ms = [t[0] for t in turns]
    call_ms = [c["latency_ms"] for r in results for c in r["llm_calls"]]
    return {
        "passed": sum(bool(r["passed"]) for r in results),
        "turns": len(turns),
        "turn_median_ms": pct(ms, 0.5),
        "turn_p90_ms": pct(ms, 0.9),
        "one_call_turns": sum(n == 1 for _, n in turns),
        "calls": len(call_ms),
        "calls_per_turn": round(len(call_ms) / len(turns), 2),
        "call_median_ms": pct(call_ms, 0.5),
        "cost_usd": round(sum(r["cost_usd"] for r in results), 2),
    }


def compare(old: dict[str, dict], new: dict[str, dict]) -> dict:
    ran = [{s for s, r in run.items() if r["passed"] is not None} for run in (old, new)]
    shared = [s for s in old if s in ran[0] & ran[1]]
    if not shared:
        raise SystemExit("The runs have no scenario in common that ran in both.")
    waits = {s: (sum(old[s]["turn_latency_ms"]), sum(new[s]["turn_latency_ms"])) for s in shared}
    return {
        "shared": shared,
        "old": stats([old[s] for s in shared]),
        "new": stats([new[s] for s in shared]),
        "waits_ms": waits,
        "less_waiting": [s for s, (a, b) in waits.items() if b < a],
        "more_waiting": [s for s, (a, b) in waits.items() if b > a],
    }


def main() -> None:
    old_run, new_run = (sys.argv[1:] + [OLD, NEW][len(sys.argv) - 1:])[:2]
    c = compare(load(old_run), load(new_run))
    print(f"{len(c['shared'])} shared scenarios, one run each\n")
    print(f"{'':<18}{old_run:>26}{new_run:>26}")
    for key in c["old"]:
        print(f"{key:<18}{c['old'][key]:>26}{c['new'][key]:>26}")
    print("\nCaller's total wait per scenario (ms):")
    for s, (a, b) in c["waits_ms"].items():
        print(f"  {s:<18}{a:>7} -> {b:>6}")
    print(f"\nless waiting in {len(c['less_waiting'])}, more in {len(c['more_waiting'])} ({', '.join(c['more_waiting'])})")


if __name__ == "__main__":
    main()
