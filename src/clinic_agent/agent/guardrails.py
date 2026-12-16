"""Deterministic checks on the caller's own words, run before the LLM.

Two decisions are too important to leave to the model:

* Emergencies. A keyword pre-check answers immediately with a fixed script
  (no LLM latency, no chance of the model "helping" with symptoms). It errs
  towards escalating: a false positive costs one extra sentence, a false
  negative could cost far more. The LLM is also told to escalate anything this
  list misses.
* Explicit confirmation. `is_affirmation` decides whether this utterance
  authorises the pending proposal whose read-back the caller just heard. It
  is computed from the transcript, never from LLM arguments, and only an
  utterance that is nothing but a yes counts.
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

# The whole utterance must be a confirmation: one or more of these phrases,
# optionally led by a filler and followed by a courtesy. A yes followed by
# anything else ("yes, the Thursday one", "sure, let me grab a pen", "yes book
# it for my daughter") is not a yes to the read-back.
_YES_PHRASE = (
    r"(?:yes|yeah|yea|yep|yup|ya|sure|correct|right|ok|okay|alright|all right|confirm|confirmed|affirmative|"
    r"absolutely|definitely|exactly|perfect|please|please do|go ahead|go for it|do it|do that|"
    r"(?:that|it) ?(?:'?s|is) (?:right|correct|fine|good|perfect|it)|it is|that is|yes it is|yes that is|"
    r"that works|that's great|sounds (?:good|great|right|perfect)|that sounds (?:good|great|right|perfect))"
)
# Naming the action ("cancel it") counts only for a read-back of that action,
# so a yes can never fit one proposal and not another. Likewise "that's me"
# answers only an identity read-back.
_ACTION_VERBS = {"book": "book", "cancel": "cancel", "reschedule": "move|reschedule|change", "register": "create|register"}
_IDENTITY_PHRASE = r"(?:that|it|this) ?(?:'?s|is) me"
_COURTESY = r"(?:\s(?:please|thanks|thank you|thank you so much|thanks so much))?"


def _yes_pattern(action: str | None) -> re.Pattern[str]:
    extra = []
    if verbs := _ACTION_VERBS.get(action or ""):
        extra.append(rf"(?:go ahead and )?(?:{verbs}) (?:it|that|them)")
    if action in ("verify", "register"):
        extra.append(_IDENTITY_PHRASE)
    phrase = rf"(?:{'|'.join([_YES_PHRASE, *extra])})"
    return re.compile(rf"^(?:(?:um|uh|oh|ah|mm|hmm)\s)?{phrase}(?:\s{phrase})*{_COURTESY}$")


def is_affirmation(text: str, action: str | None = None) -> bool:
    """True only when the whole utterance is a plain yes to a read-back of `action`.

    `action` is the pending operation's kind (book, cancel, reschedule, verify,
    register), from session state.
    """
    if "?" in text:
        return False
    t = re.sub(r"[^\w\s']+", " ", text.lower())
    t = re.sub(r"\s+", " ", t).strip()
    return bool(_yes_pattern(action).match(t))
