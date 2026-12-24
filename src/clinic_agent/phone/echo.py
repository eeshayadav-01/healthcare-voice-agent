"""Are these words the caller's, or the agent's own voice coming back?

A speakerphone can send the agent's speech back into the call, where it is
recognized like anything else. The words alone don't tell the two apart, because
callers repeat details they have just heard ("Tuesday, January 12?"). Timing helps:
echo arrives as the words are played, while someone repeating them has to hear them
first and then say them. So words count as echo only if they match something the
agent finished saying a moment ago.

A mistake either way is safe. Echo taken for the caller cancels a read-back, and it
is read again. A caller taken for echo isn't heard yet, which confirms nothing.
"""

from __future__ import annotations

import re
from typing import Literal

ECHO_WORDS = 3  # fewer can be chance: "right" is in "Is that right?"
ECHO_LAG_S = 1.5  # from playing a word to having it recognized
EARLY_S = 0.3  # the estimate of what is being played can be this far behind


def _words(text: str) -> list[str]:
    return re.findall(r"[\w']+", text.lower().replace("\u2019", "'"))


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
    n = len(said)
    for i in range(len(speech) - n + 1):
        if speech[i:i + n] == said and -EARLY_S <= played_s - ends[i + n - 1] <= ECHO_LAG_S:
            return "echo" if n >= ECHO_WORDS else "unsure"
    return "caller"
