"""Has the caller finished? Decides whether to hold a turn the recogniser has ended.

Flux ends turns early on purpose (eot_threshold 0.5, 1.5 s of silence), which a
lone "no" needs. The cost, measured on synthetic speech: a phone number or a
spelled name said slowly comes back as several turns, and "yes ... but not
Tuesday" comes back as "yes" first. Ordinary sentences are cut too, at a comma
(13 of 48). So a turn is held for a moment and joined with whatever the caller
says next: longest for an answer that is plainly incomplete, a little longer for
a yes that would commit a change, only briefly for an answer that is complete
(a question, a full birth date, a goodbye), and not at
all for a plain no or a complete phone number.

It lives on the server, not in the page, because a phone transport would need
the same rules.
"""

from __future__ import annotations

import re

from clinic_agent.agent.guardrails import is_affirmation, is_farewell, name_words, spelled_letters

DETAIL_HOLD_S = 3.0  # covers a pause of about 2 s between groups of digits or letters
# Flux sometimes transcribes a lone "no" or a single letter without ever saying
# that a turn started or ended (seen with synthetic and recorded speech).
UNMARKED_NO_S = 1.0
GRACE_S = 0.9  # the rest of a sentence cut at a comma showed up within 0.76 s
COMPLETE_HOLD_S = 0.4  # nothing more is expected; evals/turn_wait.py compares it with GRACE_S
YES_HOLD_S = 1.2  # covers "yes ... but" with a pause of just under a second

_ONES = {w: 1 for w in "zero oh o one two three four five six seven eight nine".split()}
_TEENS = {w: 2 for w in "ten eleven twelve thirteen fourteen fifteen sixteen seventeen eighteen nineteen".split()}
_TENS = {w: 2 for w in "twenty thirty forty fifty sixty seventy eighty ninety".split()}
_SCALES = {"hundred": 2, "thousand": 3}
_NUMBERS = {**_ONES, **_TEENS, **_TENS, **_SCALES}
_MONTH = re.compile(
    r"\b(?:january|february|march|april|may|june|july|august|september|october|november|december)\b"
)
_DANGLING = {"and", "but", "or", "um", "uh", "because", "my", "the", "is", "it's"}
_KINDS = (None, "book", "cancel", "reschedule", "register", "verify")


_PLAIN_NO = re.compile(r"(?:no|nope|nah)(?: (?:no|thanks|thank you))*")


def is_plain_no(text: str) -> bool:
    return bool(_PLAIN_NO.fullmatch(" ".join(re.findall(r"[\w']+", text.lower()))))


def _asked_for(reply: str) -> str | None:
    """What the reply's question wants: "spelling", "phone", "birth" or None."""
    questions = re.findall(r"[^.!?]*\?", reply)
    asked = (" ".join(questions) or reply).lower()
    if re.search(r"\bspell|\bletter", asked):
        return "spelling"
    if re.search(r"\bphone\b|\bnumber\b", asked):
        return "phone"
    if re.search(r"\bbirth|\bborn\b", asked):
        return "birth"
    return None


def _trailing_digits(tokens: list[str]) -> str:
    """The number the text ends with: digits where known, "x" where only their count is."""
    run: list[str] = []
    for token in reversed(tokens):
        if not (token.isdigit() or token in _NUMBERS):
            break
        run.insert(0, token)
    if all(t in ("o", "oh") for t in run):
        return ""  # a letter, or an exclamation
    digits = ""
    for i, token in enumerate(run):
        if token.isdigit():
            digits += token
        elif i and token in _ONES and run[i - 1] in _TENS:
            continue  # "forty two" is two digits
        else:
            digits += "1" if token == "one" else "x" * _NUMBERS[token]
    return digits


def _ends_in_letters(tokens: list[str]) -> bool:
    run = 0
    for token in reversed(tokens):
        if len(token) != 1 or token.isdigit():
            break
        run += 1
    if run == 2 and tokens[-2:] in (["a", "m"], ["p", "m"]):
        return False
    return run >= 2


def _phone_unfinished(digits: str) -> bool:
    return 0 < len(digits) < (11 if digits.startswith("1") else 10)


def _birth_date_unfinished(text: str, tokens: list[str], digits: str) -> bool:
    if _MONTH.search(text):
        return len(digits) < 4  # no year yet
    if not any(t.isdigit() or t in _NUMBERS for t in tokens):
        return len(tokens) <= 4  # the name, when both were asked for
    return len(digits) < 5 and not re.search(r"\d{4}$", text.rstrip(" ."))


def _birth_date_complete(tokens: list[str], asked: str) -> bool:
    """Ends in a year that can't go on: "1985" or "eighty five", but not "nineteen eighty" or "19"."""
    if len(tokens) < 3 or not (re.fullmatch(r"(?:19|20)\d\d", tokens[-1]) or (tokens[-1] in _ONES and tokens[-2] in _TENS)):
        return False
    # The date alone, when the name was asked for too: the name may follow.
    return not re.search(r"\bname\b", asked.lower()) or sum(t.isalpha() and t not in _NUMBERS for t in tokens) >= 3


def hold_seconds(text: str, asked: str, *, confirming: bool) -> float:
    """How long to wait for more before passing `text` on (0: not at all).

    `asked` is the agent's last reply. `confirming` is whether a read-back is
    waiting for the caller's yes.
    """
    lowered = text.lower().replace("\u2019", "'")
    tokens = re.findall(r"\d+|[a-z']+", lowered)
    if not tokens:
        return 0
    if is_farewell(text):
        return COMPLETE_HOLD_S  # whatever the agent had asked for, this isn't the start of it
    wanted = None if confirming else _asked_for(asked)
    if text.rstrip().endswith("?") and (not wanted or len(tokens) > 4):  # Flux can put one after "b k"
        return GRACE_S if confirming else COMPLETE_HOLD_S
    yes = any(is_affirmation(text, kind) for kind in _KINDS)
    if (yes and confirming) or (wanted == "spelling" and (yes or is_plain_no(text))):
        return YES_HOLD_S
    if yes or is_plain_no(text):
        return GRACE_S if yes else 0  # not less for a yes: "Yes. What are your hours?" comes in two pieces

    digits = _trailing_digits(tokens)
    if wanted == "spelling":
        run = (spelled_letters(text) or [""])[-1]
        if len(run) >= 3 and run in name_words(f"{asked} {text}"):
            return GRACE_S  # they have just spelled the name they said
        # Also "Noah." before the letters start; a longer sentence is about something else.
        unfinished = bool(spelled_letters(text)) or len(tokens[-1]) == 1 or len(tokens) <= 3
    elif wanted == "phone":
        unfinished = _phone_unfinished(digits)
    elif wanted == "birth":
        unfinished = _birth_date_unfinished(lowered, tokens, digits)
        if not unfinished and _birth_date_complete(tokens, asked):
            return COMPLETE_HOLD_S
    else:
        unfinished = len(digits) >= 3 and _phone_unfinished(digits) and not _MONTH.search(lowered)
    if unfinished or tokens[-1] in _DANGLING or _ends_in_letters(tokens):
        return DETAIL_HOLD_S
    return 0 if wanted == "phone" and digits else GRACE_S


def unmarked_seconds(text: str, asked: str, *, confirming: bool) -> float | None:
    """How long words that Flux never called a turn must stand unchanged to count as one.

    None: they don't count. Only a plain no, and letters or digits the agent
    asked for, do. A yes never does: it can commit a change.
    """
    if is_plain_no(text):
        return UNMARKED_NO_S
    tokens = re.findall(r"\d+|[a-z']+", text.lower())
    wanted = None if confirming else _asked_for(asked)
    if wanted == "spelling" and tokens and len(tokens[-1]) == 1:
        return DETAIL_HOLD_S
    if wanted == "phone" and _trailing_digits(tokens):
        return DETAIL_HOLD_S
    return None
