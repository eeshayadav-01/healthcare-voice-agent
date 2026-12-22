"""Speech layer (CP9): reply text -> the segments a voice transport speaks.

The transcript keeps the written reply ("Dr. Patel", "N-O-A-H"); only what is
spoken changes. Each segment is one utterance, and the gap between utterances
is a natural pause, so where the text is split matters as much as the words:

  * "Dr." becomes "Doctor" (cut off at the period, Chrome read it as "Drive");
  * text is split only at real sentence ends, not after an abbreviation or
    inside a number;
  * a name spelled with hyphens is read as separate letters, with a break
    after each name.

It lives on the server, not in the page, because a phone transport would need
the same rules.
"""

from __future__ import annotations

import re

_TITLE = re.compile(r"\bDr(s?)\b\.?(?=\s+[A-Z])")
# Single letters joined by hyphens, as in the registration read-back.
# "X-ray" and "T-shirt" don't match: the part after the hyphen is a word.
_SPELLED = re.compile(r"(?<![\w-])([^\W\d_](?:-[^\W\d_])+)(?![\w-])(,?)")
# The same letters with dots between them ("N... O... A... H"), as the model sometimes writes them.
_DOTTED = re.compile(r"(?<![\w'-])[^\W\d_](?:\s*(?:\.{2,}|\u2026)\s*[^\W\d_](?![\w'-]))+")
_SENTENCE_END = re.compile(r"(?<=[.!?])\s+")
_ABBREVIATION = re.compile(r"(?:\b(?:Mr|Mrs|Ms|St|Jr|Sr)|\b[ap]\.m)\.$", re.I)


def _letters(m: re.Match[str]) -> str:
    run, comma = m.groups()
    # A comma after a spelled name becomes a full stop, and so a break.
    return run.replace("-", ", ") + ("." if comma else "")


def speech_segments(text: str) -> list[str]:
    """The utterances to speak, in order."""
    text = _TITLE.sub(r"Doctor\1", text)
    text = _DOTTED.sub(lambda m: re.sub(r"[\s.\u2026]+", "-", m.group()), text)
    text = _SPELLED.sub(_letters, text)
    segments: list[str] = []
    for piece in _SENTENCE_END.split(text.strip()):
        if segments and _ABBREVIATION.search(segments[-1]):
            segments[-1] += f" {piece}"
        elif piece:
            segments.append(piece)
    return segments
