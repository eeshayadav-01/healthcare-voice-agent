"""Are these words the caller's, or the agent's own voice coming back?

A speakerphone can send the agent's speech back into the call, where it is
recognized like anything else. The words alone don't tell the two apart, because
callers repeat details they have just heard ("Tuesday, January 12?"). Timing helps:
echo arrives as the words are played, while someone repeating them has to hear them
first and then say them. So words count as echo only if they match something the
agent finished saying a moment ago.

Recognition writes things its own way ("January twelfth", "Dr."), so numbers and a few
short forms are compared in one spelling, and one word in five may differ. A number, a
day or a month may not: that is how a caller corrects a detail.

This is a guess, so no change may depend on it. The read-backs' questions contain no
words that would be a yes (call_session.py), so echo that is missed can't confirm one.
"""

from __future__ import annotations

import re
from collections.abc import Iterator, Sequence
from typing import Literal

ECHO_WORDS = 3  # fewer can be chance: "right" is in "Is that right?"
ECHO_LAG_S = 1.5  # from playing a word to having it recognized
EARLY_S = 0.3  # the estimate of what is being played can be this far behind
SAME_IN = 5  # one word in this many may be recognized differently

_ONES = "zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen sixteen seventeen " \
        "eighteen nineteen".split()
_ORDINALS = "zeroth first second third fourth fifth sixth seventh eighth ninth tenth eleventh twelfth thirteenth " \
            "fourteenth fifteenth sixteenth seventeenth eighteenth nineteenth".split()
_TENS = {w: n for n, w in enumerate("twenty thirty forty fifty sixty seventy eighty ninety".split(), 2)}
_NUMBERS = {w: str(n) for words in (_ONES, _ORDINALS) for n, w in enumerate(words)} | {"oh": "0"}
_SHORT = {"dr": ["doctor"], "i'll": ["i", "will"], "i've": ["i", "have"], "i'm": ["i", "am"], "that's": ["that", "is"]}
_DATES = set(
    "monday tuesday wednesday thursday friday saturday sunday january february march april may june july august "
    "september october november december".split()
)


def _words(text: str) -> list[str]:
    text = re.sub(r"\b([ap])\.\s?m\b\.?", r"\1m", text.lower().replace("\u2019", "'"))
    return re.findall(r"[\w']+", text)


def _tokens(words: Sequence[str]) -> list[tuple[str, int]]:
    """The words in one spelling, numbers digit by digit, each with the position of the word it came from."""
    out: list[tuple[str, int]] = []
    for at, word in enumerate(words):
        if digits := re.fullmatch(r"(\d+)(?:st|nd|rd|th)?", word):
            parts = list(digits[1])
        elif word in _TENS or word.replace("tieth", "ty") in _TENS:
            more = words[at + 1] if at + 1 < len(words) else ""
            followed = more != "ten" and len(_NUMBERS.get(more, "")) == 1 and more != "oh"
            parts = [str(_TENS[word.replace("tieth", "ty")]), *([] if followed else ["0"])]
        else:
            parts = list(_NUMBERS[word]) if word in _NUMBERS else _SHORT.get(word, [word])
        out += [(part, at) for part in parts]
    return out


def _close_enough(said: Sequence[str], spoken: Sequence[str]) -> bool:
    if said[-1] != spoken[-1]:  # what a caller adds comes last
        return False
    different = [pair for pair in zip(said, spoken) if pair[0] != pair[1]]
    return len(different) <= len(said) // SAME_IN and not any(w.isdigit() or w in _DATES for pair in different for w in pair)


def _matches(heard: Sequence[str], speech: Sequence[str]) -> Iterator[int]:
    """Where in `speech` the words end that `heard` matches."""
    said, spoken = [t for t, _ in _tokens(heard)], _tokens(speech)
    for i in range(len(spoken) - len(said) + 1):
        if _close_enough(said, [t for t, _ in spoken[i:i + len(said)]]):
            yield spoken[i + len(said) - 1][1]


def whose(heard: str, spoken: str, played_s: float, total_s: float) -> Literal["caller", "echo", "unsure"]:
    """`spoken` lasts `total_s` seconds, of which `played_s` have been played."""
    said, speech = _words(heard), _words(spoken)
    if not said:
        return "unsure"
    length = sum(len(w) + 1 for w in speech) or 1
    position = 0
    ends = []  # when each word has been said, if all letters take the same time
    for word in speech:
        position += len(word) + 1
        ends.append(position / length * total_s)
    if any(-EARLY_S <= played_s - ends[end] <= ECHO_LAG_S for end in _matches(said, speech)):
        return "echo" if len(said) >= ECHO_WORDS else "unsure"
    return "caller"


def came_back(
    heard: str, segments: Sequence[str], played_s: float, total_s: float, *, known: bool, any_length: bool,
) -> bool:
    """For words recognized once the reply was over: are they only the end of it?

    One or two words are an answer as often as echo ("afternoon"), so they count only if they are
    the whole last sentence, or with `any_length`: after a read-back, or if this call has echo.
    `known` says that an earlier part of the same words was echo.
    """
    said, speech = _words(heard), _words(" ".join(segments))
    if not said:
        return known
    if known:
        return any(True for _ in _matches(said, speech))
    verdict = whose(heard, " ".join(segments), played_s, total_s)
    if verdict != "unsure":
        return verdict == "echo"
    last = [t for t, _ in _tokens(_words(segments[-1]))]
    at_the_end = len(speech) - 1 in _matches(said, speech)
    return at_the_end and (any_length or [t for t, _ in _tokens(said)] == last)
