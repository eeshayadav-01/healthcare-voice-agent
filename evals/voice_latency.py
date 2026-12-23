"""Recompute the voice delay from the committed timings (no API calls, no cost).

    uv run python evals/voice_latency.py                       # print the numbers
    uv run python evals/voice_latency.py --extract server.log  # timings of a log, as JSON

`evals/voice/*.json` holds numbers only, taken from the server's `client_timing`
log lines: no caller words, no session ids. The server log itself stays local.
"""

from __future__ import annotations

import argparse
import json
import statistics
from pathlib import Path

VOICE = Path(__file__).parent / "voice" / "2026-12-22-deepgram.json"
FIELDS = ("endpointing_ms", "request_ms", "speech_start_ms", "response_gap_ms")


def extract(log: str) -> list[dict]:
    """One row per spoken turn that got a spoken reply; calls are numbered in log order."""
    calls: dict[str, int] = {}
    rows = []
    for line in log.splitlines():
        if '"client_timing"' not in line:
            continue
        event = json.loads(line[line.index("{"):])
        if any(event.get(k) is None for k in FIELDS):
            continue  # typed, or no audio played: no voice delay to measure
        call = calls.setdefault(event["session_id"], len(calls) + 1)
        rows.append({"call": call, **{k: int(event[k]) for k in FIELDS}})
    return rows


def summary(turns: list[dict]) -> dict:
    delays = [t["response_gap_ms"] for t in turns]
    return {
        "calls": len({t["call"] for t in turns}),
        "turns": len(turns),
        "median_ms": statistics.median(delays),
        "min_ms": min(delays),
        "max_ms": max(delays),
        "median_parts_ms": {k: statistics.median(t[k] for t in turns) for k in FIELDS[:3]},
    }


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--extract", type=Path, metavar="LOG", help="print the timings found in a server log and stop")
    args = ap.parse_args()
    if args.extract:
        print(json.dumps(extract(args.extract.read_text()), indent=1))
        return
    data = json.loads(VOICE.read_text())
    s = summary(data["turns"])
    parts = s["median_parts_ms"]
    print(f"{data['date']}, code {data['commit']}: {s['turns']} spoken turns in {s['calls']} live calls")
    print(f"voice delay (end of speech to first sound): median {s['median_ms'] / 1000:.1f} s, "
          f"range {s['min_ms'] / 1000:.1f}-{s['max_ms'] / 1000:.1f} s")
    print(f"median of each part: hearing {parts['endpointing_ms']:.0f} ms, reply {parts['request_ms']:.0f} ms, "
          f"voice {parts['speech_start_ms']:.0f} ms (medians don't add up exactly)")


if __name__ == "__main__":
    main()
