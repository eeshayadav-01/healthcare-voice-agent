"""Deterministic FAQ lookup over the clinic knowledge file.

With about ten entries, keyword scoring is enough and fully inspectable:
there are no embeddings and no vector DB, and a "why did it match?" question
can always be answered by looking at the keywords. Answers come verbatim from
the YAML, so the agent can only repeat documented facts.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

import yaml

from clinic_agent.clinic_calendar import holiday_list, holiday_policy

# Facts the knowledge file takes from the clinic calendar instead of repeating them.
PLACEHOLDERS = {"{holiday_list}": holiday_list, "{holiday_policy}": holiday_policy}


def _fill(answer: str) -> str:
    for placeholder, value in PLACEHOLDERS.items():
        answer = answer.replace(placeholder, value())
    return answer


def _stem(word: str) -> str:
    for suffix in ("ing", "ed", "es", "s"):
        if len(word) > 4 and word.endswith(suffix):
            return word[: -len(suffix)]
    return word


def _tokens(text: str) -> set[str]:
    return {_stem(t) for t in re.findall(r"[a-z]+", text.lower())}


@dataclass(frozen=True)
class FaqEntry:
    id: str
    question: str
    answer: str
    keywords: tuple[str, ...]


class FaqKnowledgeBase:
    def __init__(self, entries: list[FaqEntry]) -> None:
        self.entries = entries

    @classmethod
    def load(cls, path: Path) -> FaqKnowledgeBase:
        raw = yaml.safe_load(path.read_text())
        return cls(
            [
                FaqEntry(e["id"], e["question"], _fill(" ".join(e["answer"].split())), tuple(e["keywords"]))
                for e in raw["entries"]
            ]
        )

    def search(self, question: str, max_results: int = 2) -> list[FaqEntry]:
        text = " ".join(re.findall(r"[a-z]+", question.lower()))
        words = _tokens(question)
        scored: list[tuple[int, int, FaqEntry]] = []
        for order, entry in enumerate(self.entries):
            score = 0
            for kw in entry.keywords:
                if " " in kw or "-" in kw:
                    score += kw.replace("-", " ") in text
                else:
                    score += _stem(kw.lower()) in words
            if score:
                scored.append((score, order, entry))
        scored.sort(key=lambda s: (-s[0], s[1]))
        return [entry for _, _, entry in scored[:max_results]]
