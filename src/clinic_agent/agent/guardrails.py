"""Deterministic checks on the caller's own words, run before the LLM.

Two decisions are too important to leave to the model:

* Emergencies. A keyword pre-check answers immediately with a fixed script
  (no LLM latency, no chance of the model "helping" with symptoms). It errs
  towards escalating: a false positive costs one extra sentence, a false
  negative could cost far more. The LLM is also told to escalate anything this
  list misses.
* Explicit confirmation. `is_affirmation` decides whether this utterance
  authorises a pending booking change. It is computed from the transcript,
  never from LLM arguments, and anything hedged ("yes but...", "actually")
  is not a yes.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

# ------------------------------------------------------------- emergencies

_CRISIS = [
    r"\bkill(ing)? myself\b", r"\bsuicid", r"\bend (my|it all)\b.*\blife\b", r"\bend it all\b",
    r"\bwant to die\b", r"\bhurt(ing)? myself\b", r"\bself[- ]harm",
    # Common paraphrases (added after live testing; the LLM is the backstop for the rest).
    r"\bbetter off without me\b", r"\b(no|any|the) point (in )?(living|being alive|going on)\b(?! (the|a|an|with|to|at|for)\b)",
    r"\bdon'?t want to (live|be alive|be here anymore)\b",
]
_MEDICAL = [
    r"\bchest pain", r"\bchest (is )?(tight|pressure|hurts)", r"\bheart attack", r"\bstroke\b",
    r"\b(can'?t|cannot|can not|struggling to|hard to|trouble) breath", r"\bnot breathing\b", r"\bshort(ness)? of breath",
    r"\bunconscious\b", r"\bpassed out\b", r"\bunresponsive\b", r"\bfaint(ed|ing)\b",
    r"\bseizure", r"\boverdos", r"\bbleeding (heavily|a lot|badly|won'?t stop)", r"\bsevere bleeding",
    r"\b(face|arm) (is )?(drooping|numb)", r"\bslurred speech", r"\banaphyla", r"\bthroat (is )?(closing|swelling)",
    r"\bsevere allergic", r"\bpoison", r"\bemergency\b",
]


@dataclass(frozen=True)
class Emergency:
    category: str  # "crisis" or "medical"
    reply: str


CRISIS_REPLY = (
    "I'm really sorry you're going through this, and I want you to get help right now. "
    "Please call or text 988, the Suicide and Crisis Lifeline, or call 911 if you are in immediate danger. "
    "I'm an automated receptionist and can't help with this myself, but those services are available any time."
)
MEDICAL_REPLY = (
    "That sounds like it could be a medical emergency. Please hang up and call 911 right now, "
    "or go to the nearest emergency room. I'm an automated receptionist and can't give medical advice. "
    "Please call 911 now."
)


def detect_emergency(text: str) -> Emergency | None:
    t = text.lower()
    if any(re.search(p, t) for p in _CRISIS):
        return Emergency("crisis", CRISIS_REPLY)
    if any(re.search(p, t) for p in _MEDICAL):
        return Emergency("medical", MEDICAL_REPLY)
    return None


# ------------------------------------------------------------ confirmation

_YES = re.compile(
    r"^(yes|yeah|yea|yep|yup|ya|sure|correct|right|ok|okay|confirm(ed)?|affirmative|absolutely|definitely|"
    r"please do|go ahead|do it|book it|that'?s (right|correct|fine|good|perfect|it)|that works|sounds (good|great|right)|"
    r"perfect|exactly|yes please|that is (right|correct))\b"
)
# Anything that signals a change of mind, a correction or doubt cancels the yes.
_HEDGE = re.compile(
    r"\b(no|not|don'?t|wait|hold on|actually|but|instead|change|different|other|rather|wrong|cancel that|"
    r"hmm|maybe|not sure|unsure|later|or|another|else|what about|how about|earlier)\b|\?"
)


def is_affirmation(text: str) -> bool:
    t = re.sub(r"[.!,]+", " ", text.lower()).strip()
    t = re.sub(r"\s+", " ", t)
    return bool(_YES.match(t)) and not _HEDGE.search(t) and len(t.split()) <= 12
