"""Deterministic checks on the caller's own words, run before the LLM.

Two decisions are too important to leave to the model:

* Emergencies. A keyword pre-check answers immediately with a fixed script
  (no LLM latency, no chance of the model "helping" with symptoms). It errs
  towards escalating, but a false positive is not cheap: it also stops
  scheduling for the rest of the call. So the few words that are common in
  routine requests ("stroke", "poison", "emergency") only count outside
  clearly historical, benign or administrative phrases (CP7). The model
  reports anything this list misses with `report_emergency`, which locks
  scheduling the same way.
* Requests for a person. `is_handoff_request` lets a handoff be recorded
  without first asking the caller (CP7); without it the caller is asked.
* Explicit confirmation. `is_affirmation` decides whether this utterance
  authorises the pending proposal whose read-back the caller just heard. It
  is computed from the transcript, never from LLM arguments, and only an
  utterance that is nothing but a yes counts.
* Spelling (CP8). `spelled_letters` finds the names the caller spelled
  letter by letter, so registration can require the caller's own spelling
  rather than the model's word for it. `offered_spelling` finds the spelling
  a plain yes would confirm, when the agent read one out (CP9).
"""

from __future__ import annotations

import re
import unicodedata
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
    r"\bchest pain", r"\bchest (is )?(tight|pressure|hurts)", r"\bheart attack",
    r"\b(can'?t|cannot|can not|struggling to|hard to|trouble) breath", r"\bnot breathing\b", r"\bshort(ness)? of breath",
    r"\bunconscious\b", r"\bpassed out\b", r"\bunresponsive\b", r"\bfaint(ed|ing)\b",
    r"\bseizure", r"\boverdos", r"\bbleeding (heavily|a lot|badly|won'?t stop)", r"\bsevere bleeding",
    r"\b(face|arm) (is )?(drooping|numb)", r"\bslurred speech", r"\banaphyla", r"\bthroat (is )?(closing|swelling)",
    r"\bsevere allergic",
    # Matched only after _ROUTINE phrases are removed (manual test issue 4).
    r"\bstrokes?\b", r"\bpoison",
    # "Emergency" counts only when the caller says this is one.
    r"\b(it'?s|it is|this is|that'?s|that is|there'?s|there is|there'?s been|we have|we'?ve got|i have|i'?m having|having) "
    r"an? (real |medical |serious )?emergency\b(?! (contact|room|department|line|number|appointments?|visits?|slots?))",
    r"\bmedical emergency\b", r"^\W*emergency\W*$",
]
# Phrases in which those words are routine, removed before matching. Only
# clearly past events count as history: "had a stroke this morning" or "last
# week" still escalates. A current emergency in the same sentence ("after my
# stroke last year ... I think I'm having another stroke") still matches.
_PAST = (
    r"(last (year|month|spring|summer|fall|autumn|winter)|in (19|20)\d\d|"
    r"(\d+|a|an|one|two|three|four|five|six|several|a few|a couple of) (years?|months?) ago|years ago|a while (ago|back)|"
    r"as a (child|kid))"
)
# A stroke dated like this is happening now, whatever comes before it.
_NOW = (
    r"(?! (just now|right now|now|today|tonight|this (morning|afternoon|evening)|yesterday|last night|"
    r"(\d+|a|an|one|two|three|four|five|a few|a couple of|half an) (minutes?|hours?) ago))"
)
_ROUTINE = [
    rf"\b(after|since|following) (my|his|her|their|a|the) (previous |last |old |earlier |past |first )?strokes?\b{_NOW}",
    # "Suffering from a stroke" is current, so "from a stroke" alone is not history.
    rf"\bfrom (my|his|her|their) (previous |last |old |earlier |past |first )?strokes?\b{_NOW}",
    rf"\bfrom (a|the) (previous|last|old|earlier|past|first) strokes?\b{_NOW}",
    rf"\bfrom (a|the) strokes? {_PAST}",
    rf"\brecover(y|ing|ed)? from (a|the) strokes?\b{_NOW}",
    r"\b(history of|previous|prior|old|past|earlier) (a )?strokes?\b",
    rf"\b(had|has had|have had|suffered) (a |two |several )?(minor |mini |small |mild |little )?strokes? {_PAST}",
    rf"\b(my|his|her|their) strokes? {_PAST}",
    r"\bstroke (survivor|rehab|rehabilitation|recovery|follow[- ]?up)\b",
    r"\bpoison (ivy|oak|sumac)\b", r"\bfood poisoning\b",
    r"\b(not|isn'?t|is not|wasn'?t|was not|nothing like|no) (an? |really an? )?(real |medical )?emergency\b",
    r"\bdon'?t think (it'?s|this is|that'?s) an? (real |medical )?emergency\b",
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
    t = text.lower().replace("\u2019", "'")
    if any(re.search(p, t) for p in _CRISIS):
        return Emergency("crisis", CRISIS_REPLY)
    for p in _ROUTINE:
        t = re.sub(p, " ", t)
    if any(re.search(p, t.strip()) for p in _MEDICAL):
        return Emergency("medical", MEDICAL_REPLY)
    return None


def emergency_reply(category: str) -> str:
    return CRISIS_REPLY if category == "crisis" else MEDICAL_REPLY


# ------------------------------------------------------ requests for a person

# Asking for a person is consent to a handoff. A miss only costs the caller
# one consent question; a false match only matters if the model also decides
# to hand off in that turn or the next.
_PERSON = (
    r"(?:a |an |the |some |your |one of your )?(?:real |live |actual |human )?"
    r"(?:person|human(?: being)?|someone|somebody|anyone|anybody|staff(?: member)?|receptionist|"
    r"front desk|front office|operator|representative|rep|agent|manager|nurse)\b"
)
_HANDOFF = [
    rf"\b(?:talk|speak|chat) (?:to|with) {_PERSON}",
    r"\b(?:transfer|connect|put) me\b",
    rf"\b(?:get|reach|give)(?: me)? {_PERSON}",
    r"\bhave (?:someone|somebody|a person|staff|the front desk|a nurse|the office) (?:call|ring|contact|get back to) me\b",
    r"\b(?:want|need|like) (?:to (?:talk|speak) (?:to|with) )?(?:a |an )?(?:real|live|actual) (?:person|human)\b",
    r"^(?:a |an |the )?(?:real |live )?(?:person|human|operator|representative|agent|receptionist|front desk|staff)"
    r"(?: please)?$",
]


def is_handoff_request(text: str) -> bool:
    """True when the caller's own words ask for a person (not a question about one)."""
    t = re.sub(r"[^\w\s']+", " ", text.lower().replace("\u2019", "'"))
    t = re.sub(r"\s+", " ", t).strip()
    if t.startswith(("is this", "are you", "am i talking", "am i speaking")):
        return False
    return any(re.search(p, t) for p in _HANDOFF)


# ------------------------------------------- claims that staff were told

# "I've passed that on", "I'll send you to our front desk", "they'll follow up with you". Offers don't
# count: a question, or a sentence with "can", "could", "would" or "if".
_TEAM = r"(?:front desk|front office|staff|team|someone|somebody|a person|a representative|receptionist|a nurse)"
_SENDING = r"(?:pass|send|forward|transfer|connect|refer|hand|put|direct)"
_SENT = r"(?:pass(?:ed|ing)|sen(?:t|ding)|forward(?:ed|ing)|transferr(?:ed|ing)|connect(?:ed|ing)|referr(?:ed|ing)|hand(?:ed|ing)|direct(?:ed|ing))"
_CLAIM = re.compile(
    rf"\b(?:i'll|i will|i'm going to|i am going to|let me|we'll|we will)\s+(?:\w+\s+)?{_SENDING}\b.*\b{_TEAM}\b"
    rf"|\b(?:i've|i have|i'm|i am|we've|we have|has been|have been|is being)\s+(?:\w+\s+)?{_SENT}\b.*\b{_TEAM}\b"
    rf"|^i {_SENT}\b.*\b{_TEAM}\b"
    rf"|\b(?:{_TEAM}|they)(?: member| members)?(?:'ll| will)\s+(?:\w+\s+)?(?:follow up|call you|contact you|reach out|get back to you|be in touch)\b"
)
_NOT_A_CLAIM = re.compile(r"\?|\b(?:can|could|would|if|not|cannot|unable|nothing|no one|nobody|once|after|before)\b|n't\b")


def claims_handoff(text: str) -> bool:
    """True when a reply says that staff were told, or are about to be."""
    t = text.lower().replace("\u2019", "'")
    return any(_CLAIM.search(s) and not _NOT_A_CLAIM.search(s) for s in re.split(r"(?<=[.!?])\s+|;\s*|,?\s+but\s+", t))


# ---------------------------------------------------------------- goodbyes

_GOODBYE = re.compile(
    r"\b(?:good ?bye|bye|take care(?! of)|have (?:a|an) (?:\w+ )?(?:good|great|nice|lovely|wonderful) "
    r"(?:day|afternoon|evening|night|weekend|holiday|one|rest of))\b"
)


def is_goodbye(reply: str) -> bool:
    """True when the agent's reply ends by saying goodbye and asks nothing.

    A miss costs some silence before the call ends. A false match still leaves
    the caller a moment to go on (phone/call.py).
    """
    sentences = [s for s in re.split(r"(?<=[.!?])\s+", reply.lower().strip()) if s]
    return bool(sentences) and "?" not in reply and bool(_GOODBYE.search(sentences[-1]))


_LEAVING = re.compile(r"\b(?:good ?bye|bye|take care|you too|see you|have a (?:good|great|nice) (?:day|night|evening|weekend|one))\b")
# Everything else a caller may say with it. Any other word could be a request, so then it isn't only a goodbye.
_WITH_IT = set(
    "no nope that's that is all it everything for now thanks thank you so very much ok okay alright great perfect "
    "good goodbye bye see too then later soon take care have a nice day night evening weekend one and the your help".split()
)


def is_farewell(text: str) -> bool:
    """True when the caller says goodbye and nothing else, so the call may end without another question."""
    words = re.findall(r"[\w']+", text.lower().replace("\u2019", "'"))
    return bool(_LEAVING.search(" ".join(words))) and all(w in _WITH_IT for w in words)


# Deliberately narrow: missing a topic costs the caller one short question,
# while seeing one that isn't there ends the call without context for staff.
_TOPIC = re.compile(
    r"\b(?:about|regarding|concerning|because)\s+(?!(?:it|this|that|something|stuff|things?|you|me)\b(?:\s*$|[.?!,]))\w+"
)


def handoff_topic_given(text: str) -> bool:
    """True when a request for a person also says what it is about."""
    return bool(_TOPIC.search(text.lower()))


# ----------------------------------------------------------------- doctors

_NAMED_DOCTOR = re.compile(r"\b(?:dr|doctor)\b\.?\s+([a-z]+)(?:'s)?(?:\s+([a-z]+))?")


def named_doctors(text: str) -> set[str]:
    """The one or two words after each "Dr." or "Doctor" the caller said.

    May include other words ("Dr. Patel next"): compare with real doctors' names.
    """
    t = text.lower().replace("\u2019", "'")
    return {w for m in _NAMED_DOCTOR.finditer(t) for w in m.groups() if w}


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
# answers only an identity read-back. "Change it" is not a yes to a reschedule:
# it can as well mean "change what you just said".
_ACTION_VERBS = {"book": "book", "cancel": "cancel", "reschedule": "move|reschedule", "register": "create|register"}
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


# --------------------------------------------------------------- spelling


def _letters_only(text: str) -> str:
    """Lowercase ASCII letters and separators: accents dropped, apostrophes removed ("O'Brien" -> "obrien")."""
    t = unicodedata.normalize("NFKD", text.lower()).encode("ascii", "ignore").decode()
    return t.replace("'", "")


def name_words(name: str) -> list[str]:
    """The letters of each word of a name: "De La Cruz" -> ["de", "la", "cruz"]."""
    return re.findall(r"[a-z]+", _letters_only(name))


# Words that carry on from a spelled name, so its last letter was not the word "I" or "a".
_AFTER_SPELLING = {".", "and", "then", "is", "that", "thats", "my", "the", "first", "last", "next", "for", "as", "like"}


def spelled_letters(text: str) -> list[str]:
    """Runs of letters the caller spelled out one by one, in order.

    "E-L-I-S-A", "e l i s a" and "E. L. I. S. A." give "elisa", and "e double l e n"
    gives "ellen". Consecutive spelled names with no word between them form one
    run ("e-l-i-s-a-b-r-a-n-d-v-o-l-d", as in live call 7). A single letter on its own ("I",
    "a") is not a run. When a word follows a run ending in "i" or "a", that letter may
    have been the word "I" or "a" ("B-E-C-K-E-R. I was born..."), so the run without it is
    given too; the read-back still spells out whichever name is registered. Forms such as "B as in boy" are not understood.
    """
    tokens = re.findall(r"[a-z]+", _letters_only(text.replace("\u2019", "'")))
    expanded: list[str] = []
    i = 0
    while i < len(tokens):
        if tokens[i] == "double" and i + 1 < len(tokens) and len(tokens[i + 1]) == 1:
            expanded += [tokens[i + 1]] * 2
            i += 2
            continue
        expanded.append(tokens[i])
        i += 1
    runs, current = [], ""
    for token in [*expanded, "."]:
        if len(token) == 1 and token != ".":
            current += token
            continue
        if len(current) >= 2:
            runs.append(current)
            if token not in _AFTER_SPELLING and current[-1] in "ia" and len(current) > 2:
                runs.append(current[:-1])
        current = ""
    return runs


_SENTENCE = re.compile(r"[^.!?]+[.!?]*")
_IS_THAT_RIGHT = re.compile(r"^(?:and )?(?:is|was) (?:that|this|it) (?:right|correct)$")
# A yes to these is not a yes to one spelling: a request, a choice, a contrast.
_NOT_ONE_SPELLING = re.compile(r"\b(?:could|can|would|will|please|like|or|not|no|without|instead|rather)\b")


def offered_spelling(reply: str) -> list[str]:
    """The letter runs that a plain yes to this agent reply would confirm (CP9).

    Only a reply whose single question, at its end, is about one spelling counts:
    "Is that N-O-A-H?" or "That's N-O-A-H. Is that right?".
    """
    text = re.sub(r"(?:\.{2,}|\u2026)", " ", reply).strip()  # "N... O... A... H"
    if text.count("?") != 1 or not text.endswith("?"):
        return []
    sentences = [s.strip() for s in _SENTENCE.findall(text) if s.strip()]
    asked = sentences[-1]
    if len(sentences) > 1 and _IS_THAT_RIGHT.match(asked.rstrip("?").strip().lower()):
        asked = sentences[-2]
    return [] if _NOT_ONE_SPELLING.search(asked.lower()) else spelled_letters(asked)


# Letters whose names share a sound with "A" or "E": "A, H" is easily heard as "H", and "B, E" as "B".
_SOUNDS_LIKE = {"a": "ahjk", "e": "bcdegptvz"}


def name_with_lost_letter(letters: str, said: set[str]) -> str | None:
    """The name the caller said that these letters spell, less one A or E lost next to a letter that sounds like it.

    "noh" is "noah" when the caller said "Noah" (live phone test call 1). "jon" is not
    "john": H doesn't sound like O or N, so it is taken as a spelling of its own.
    """
    for name in sorted(said):
        for i, letter in enumerate(name):
            beside = name[max(i - 1, 0):i] + name[i + 1:i + 2]
            if name[:i] + name[i + 1:] == letters and any(b in _SOUNDS_LIKE.get(letter, "") for b in beside):
                return name
    return None


def spelled_words(words: list[str], runs: list[str]) -> set[int]:
    """Which of a name's words (indexes) the caller spelled.

    A run counts only when it is exactly one or more consecutive words of the
    name: "elisabrandvold" covers "elisa" and "brandvold", but "joanna" does not
    cover "ann".
    """
    covered: set[int] = set()
    for i in range(len(words)):
        for j in range(i + 1, len(words) + 1):
            if "".join(words[i:j]) in runs:
                covered.update(range(i, j))
    return covered
