"""Does a shorter wait after complete answers save time, and does it cut callers off?

    uv run python evals/turn_wait.py --record   # live Deepgram, synthetic voices, about $0.10 and a minute
    uv run python evals/turn_wait.py            # recompute from the saved recording (no cost)

Synthetic callers are played to Flux once, in the phone network's format. What Flux
returned is saved with its times, and both rules are then applied to that same recording:
the old one waited GRACE_S wherever the new one waits COMPLETE_HOLD_S. This measures the
wait for the end of a turn only: no Claude, no telephone network and no real callers.
A "|" in a line is a pause of PAUSE_S by the caller, to find out what gets cut.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import re
import statistics
from datetime import date
from pathlib import Path

from clinic_agent import turns
from clinic_agent.config import load_settings
from clinic_agent.deepgram import Deepgram, VoiceUnavailable
from clinic_agent.phone.audio import Upsampler

SAVED = Path(__file__).parent / "voice" / "turn-wait.json"
VOICES = ("thalia", "arcas", "orion", "luna")
PAUSE_S, LEAD_S, TAIL_S, CHUNK = 0.7, 0.5, 4.5, 640  # chunks of 80 ms
AT_ONCE = 14

HELP, NAME = "How can I help you today?", "Could I have your full name and date of birth, please?"
BIRTH, REASON = "And what's your date of birth?", "What's the reason for the visit?"
KNOWN, SLOTS = "Have you been to the clinic before?", "We have Tuesday at 9 AM or Thursday at 2 PM. Which works for you?"
MORE, READ = "You're all set. Is there anything else I can help with?", "Cancel your visit on Wednesday. Should I put this through?"
# (what the agent asked, whether a read-back waits for a yes, what the caller says)
LINES = [
    (HELP, False, "Hi, I'd like to book an appointment with Doctor Patel."), (HELP, False, "What time do you open?"),
    (HELP, False, "I need to cancel my appointment."), (HELP, False, "Do you take Aetna?"),
    (NAME, False, "Maria Garcia, July twenty second, nineteen ninety."), (NAME, False, "This is James Wilson, born November second, nineteen seventy two."),
    (BIRTH, False, "March fourteenth, nineteen eighty five."), (BIRTH, False, "August fifth, nineteen seventy nine."),
    (REASON, False, "It's a follow up visit."), (KNOWN, False, "Yes."), (KNOWN, False, "Yes, I have."),
    (SLOTS, False, "Tuesday at nine works."), (SLOTS, False, "Do you have anything later in the day?"),
    (MORE, False, "No, that's all. Thank you, goodbye."), (MORE, False, "Yes. What are your hours?"), (READ, True, "Yes, please."),
    (HELP, False, "What time do you open? | And are you open on Saturday?"), (HELP, False, "Can I move my appointment? | It's on Wednesday."),
    (KNOWN, False, "Yes. | But it was a few years ago."), (BIRTH, False, "March fourteenth, nineteen eighty five. | And my phone number changed."),
    (READ, True, "Yes. | But not on Wednesday."), (HELP, False, "I'd like to book a visit | with Doctor Patel."),
]


async def _clip(voice: Deepgram, text: str) -> bytes:
    return b"".join([chunk async for chunk in voice.speak(text)])


async def _record(key: str, name: str, asked: str, confirming: bool, line: str, gate: asyncio.Semaphore) -> dict:
    voice = Deepgram(key, voice={"model": f"aura-2-{name}-en", "encoding": "mulaw", "sample_rate": 8000, "container": "none", "mip_opt_out": "true"})
    async with gate:
        # Silence in mu-law is 0xFF; one step of noise, because Flux loses words after pure silence.
        def quiet(seconds: float) -> bytes:
            return bytes(0xFF if i % 3 else 0x7E for i in range(int(seconds * 8000)))

        parts = [await _clip(voice, part.strip()) for part in line.split("|")]
        speech = quiet(PAUSE_S).join(parts)
        audio, up, events = quiet(LEAD_S) + speech + quiet(TAIL_S), Upsampler(), []
        async with voice.listen() as flux:
            loop = asyncio.get_running_loop()
            start = loop.time()

            async def hear() -> None:
                while True:
                    e = await flux.recv()
                    if e.get("type") == "TurnInfo":
                        events.append({"at": round(loop.time() - start, 3), "event": e.get("event"), "text": (e.get("transcript") or "").strip()})

            hearing = asyncio.create_task(hear())
            for i in range(0, len(audio), CHUNK):
                await flux.send(up.convert(audio[i:i + CHUNK]))
                await asyncio.sleep(max(0.0, start + (i + CHUNK) / 8000 - loop.time()))
            hearing.cancel()
            await asyncio.gather(hearing, return_exceptions=True)
    return {"voice": name, "asked": asked, "confirming": confirming, "line": line, "speech_end": round(LEAD_S + len(speech) / 8000, 3), "events": events}


def old_hold(text: str, asked: str, *, confirming: bool) -> float:
    hold = turns.hold_seconds(text, asked, confirming=confirming)
    return turns.GRACE_S if hold == turns.COMPLETE_HOLD_S else hold


def passed_on(clip: dict, rule) -> tuple[float, str] | None:
    """When the turn reaches the agent and with which words, following Listener._hear."""
    held, hold, deadline, last = "", 0.0, None, ""
    for e in clip["events"]:
        if deadline is not None and e["at"] >= deadline:
            return deadline, held
        if not e["text"]:
            if e["event"] == "EndOfTurn" and deadline is None and held:
                deadline = e["at"] + hold
            continue
        text = f"{held} {e['text']}".strip()
        changed, last = text != last, text
        if e["event"] == "EndOfTurn":
            held, hold = text, rule(text, clip["asked"], confirming=clip["confirming"])
            deadline = e["at"] + hold
        elif e["event"] == "StartOfTurn":
            deadline = None
        elif deadline is not None and changed:
            deadline = e["at"] + hold
    return (deadline, held) if deadline is not None else None


def words(text: str) -> list[str]:
    return re.findall(r"[a-z0-9']+", text.lower())


def results(data: dict) -> dict:
    out = {}
    for kind, paused in (("without a pause", False), ("with a pause", True)):
        clips = [c for c in data["clips"] if ("|" in c["line"]) is paused]
        rows = []
        for c in clips:
            whole = words(" ".join(e["text"] for e in c["events"] if e["event"] == "EndOfTurn"))
            pair = [passed_on(c, rule) for rule in (old_hold, turns.hold_seconds)]
            if all(pair) and whole:
                rows.append({"line": c["line"], "voice": c["voice"], "wait": [at - c["speech_end"] for at, _ in pair], "cut": [words(t) != whole for _, t in pair]})
        both = [r for r in rows if not any(r["cut"])]
        out[kind] = {
            "clips": len(clips), "compared": len(rows), "cut_old": sum(r["cut"][0] for r in rows), "cut_new": sum(r["cut"][1] for r in rows),
            "newly_cut": [f"{r['line']} ({r['voice']})" for r in rows if r["cut"][1] and not r["cut"][0]],
            "timed": len(both), "shortened": sum(r["wait"][0] - r["wait"][1] > 0.05 for r in both),
            "median_old_s": round(statistics.median(r["wait"][0] for r in both), 2), "median_new_s": round(statistics.median(r["wait"][1] for r in both), 2),
            "mean_old_s": round(statistics.mean(r["wait"][0] for r in both), 2), "mean_new_s": round(statistics.mean(r["wait"][1] for r in both), 2),
        }
    return out


async def record() -> dict:
    gate, key = asyncio.Semaphore(AT_ONCE), load_settings().deepgram_api_key

    async def attempt(voice: str, line: tuple) -> dict:
        try:
            return await _record(key, voice, *line, gate)
        except VoiceUnavailable:  # too many at once
            await asyncio.sleep(3)
            return await _record(key, voice, *line, gate)

    got = await asyncio.gather(*(attempt(v, line) for line in LINES for v in VOICES), return_exceptions=True)
    return {"date": date.today().isoformat(), "failed": [repr(g) for g in got if isinstance(g, BaseException)], "clips": [g for g in got if isinstance(g, dict)]}


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--record", action="store_true")
    if ap.parse_args().record:
        SAVED.write_text(json.dumps(asyncio.run(record()), ensure_ascii=False) + "\n", encoding="utf-8")
    saved = json.loads(SAVED.read_text(encoding="utf-8"))
    print(saved["date"], "failed:", saved["failed"])
    print(json.dumps(results(saved), indent=1))
