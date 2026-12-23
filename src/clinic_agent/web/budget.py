"""The public demo's daily spending cap, for Claude and Deepgram together.

The most a request can cost is counted before it is sent and corrected to what it
did cost afterwards, so requests running at the same time can't pass the cap
together. The total is on disk: a restart doesn't clear it, and a crash leaves it
too high rather than too low. Amounts are estimates at list prices (pricing.py),
so the provider's own spending limit is still worth setting.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
from datetime import UTC
from pathlib import Path

from clinic_agent import pricing
from clinic_agent.agent.llm import MAX_OUTPUT_TOKENS, LLMProvider, LLMTurn, LLMUnavailable
from clinic_agent.clock import Clock

CALL_ROOM_USD = 0.40  # a new call needs this much left, so the calls in progress can finish
WAIT_FOR_ROOM_S = 5.0  # for other requests to give back what they didn't use
CHARS_PER_TOKEN = 3  # low on purpose: English is nearer 4, so the estimate is too high


class Hold:
    """Money set aside for one request."""

    def __init__(self, budget: DailyBudget, day: str, usd: float) -> None:
        self._budget, self._day, self.usd, self._open = budget, day, usd, True

    def settle(self, usd: float) -> None:
        """Replace the estimate with the actual cost. Only the first call counts."""
        if self._open:
            self._open = False
            self._budget._settle(self._day, self.usd, usd)


class DailyBudget:
    """One total per UTC day. Used from the event loop only."""

    def __init__(self, path: Path, cap_usd: float, clock: Clock) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self.cap_usd, self._clock = cap_usd, clock
        self._held: dict[str, float] = {}
        self._db = sqlite3.connect(path, isolation_level=None, timeout=5.0, check_same_thread=False)
        self._db.execute("CREATE TABLE IF NOT EXISTS spend (day TEXT PRIMARY KEY, usd REAL NOT NULL)")

    def _today(self) -> str:
        return self._clock.now().astimezone(UTC).date().isoformat()

    def _total(self, day: str) -> float:
        row = self._db.execute("SELECT usd FROM spend WHERE day = ?", (day,)).fetchone()
        return row[0] if row else 0.0

    def _add(self, day: str, usd: float) -> None:
        self._db.execute(
            "INSERT INTO spend VALUES (?, max(0, ?)) ON CONFLICT (day) DO UPDATE SET usd = max(0, usd + ?)", (day, usd, usd))

    def _settle(self, day: str, held: float, usd: float) -> None:
        self._held[day] = self._held.get(day, 0.0) - held
        self._add(day, usd - held)

    def spent(self) -> float:
        """Today's total without the money set aside for requests still running."""
        day = self._today()
        return max(0.0, self._total(day) - self._held.get(day, 0.0))

    def has_room(self, usd: float) -> bool:
        return self.spent() + usd <= self.cap_usd

    def hold(self, usd: float, past_cap: bool = False) -> Hold | None:
        """Set `usd` aside, or None if the cap might be passed. `past_cap` is for emergency messages only."""
        day = self._today()
        if not past_cap and self._total(day) + usd > self.cap_usd:
            return None
        self._add(day, usd)
        self._held[day] = self._held.get(day, 0.0) + usd
        return Hold(self, day, usd)


def _dearest(kind: str) -> float:
    return max(price[kind] for price in pricing.CLAUDE.values()) / 1e6


def input_usd(system: str, messages: list, tools: list[dict]) -> float:
    """At most what the input of one model call costs, whichever model answers."""
    chars = len(system) + len(json.dumps(tools, default=str)) + sum(len(str(m)) for m in messages)
    return chars / CHARS_PER_TOKEN * _dearest("cache_write")


MAX_OUTPUT_USD = MAX_OUTPUT_TOKENS * _dearest("output")
TURN_ROOM_USD = MAX_OUTPUT_USD + 0.08  # one model call with a long history


class BudgetedProvider:
    """A model provider that asks the budget before every call."""

    def __init__(self, provider: LLMProvider, budget: DailyBudget) -> None:
        self.provider, self.budget = provider, budget
        self.mode, self.model = provider.mode, provider.model

    async def complete(self, system: str, messages: list, tools: list[dict]) -> LLMTurn:
        if self.mode != "live":
            return await self.provider.complete(system, messages, tools)
        prompt = input_usd(system, messages, tools)
        hold = await self._hold(prompt + MAX_OUTPUT_USD)
        try:
            turn = await self.provider.complete(system, messages, tools)
        except LLMUnavailable as exc:
            # A request that timed out may still be billed (twice, with the SDK's retry), and
            # nobody says how much: the whole hold stays. It covers two attempts, because
            # neither has the time to write that many tokens. Other failures aren't billed.
            hold.settle(hold.usd if exc.kind == "timeout" else 0.0)
            raise
        except BaseException:  # cut off by the turn deadline: may be billed too
            hold.settle(hold.usd)
            raise
        cost = pricing.claude_usd(turn.usage.get("served_by") or self.model, turn.usage)
        # A model that declined before another one answered has read the input as well.
        hold.settle(hold.usd if cost is None else cost + prompt * (turn.usage.get("declined_attempts") or 0))
        return turn

    async def _hold(self, usd: float) -> Hold:
        try:
            async with asyncio.timeout(WAIT_FOR_ROOM_S):
                while (hold := self.budget.hold(usd)) is None:
                    if not self.budget.has_room(usd):  # not even when the others are done
                        raise LLMUnavailable("daily_cap")
                    await asyncio.sleep(0.1)
                return hold
        except TimeoutError:
            raise LLMUnavailable("daily_cap") from None
