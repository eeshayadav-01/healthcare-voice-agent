"""LLM providers behind one small interface.

* AnthropicProvider: the live Claude Messages API (mode "live").
* ScriptedProvider: replays canned turns; used by the deterministic tests.
* OfflineMockProvider: a tiny rule-based stand-in so the UI and voice loop can
  be exercised without an API key (mode "mock"). It is labelled as mock in
  every reply and the UI, and is not presented as LLM behaviour.

Each provider returns an LLMTurn. `content` is appended to the conversation
history verbatim: for Claude that includes thinking blocks, which must be
passed back unchanged.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol

import anthropic


MAX_OUTPUT_TOKENS = 8000  # per model call, thinking included


@dataclass
class ToolCall:
    id: str
    name: str
    input: dict


@dataclass
class LLMTurn:
    content: Any  # what to append to history as the assistant message
    text: str
    tool_calls: list[ToolCall]
    stop_reason: str
    usage: dict = field(default_factory=dict)


class LLMUnavailable(Exception):
    """Timeout, network failure, rate limit or server error from the LLM."""

    def __init__(self, kind: str, message: str = "") -> None:
        super().__init__(message or kind)
        self.kind = kind


class LLMProvider(Protocol):
    mode: str  # "live" | "mock" | "scripted"
    model: str

    async def complete(self, system: str, messages: list, tools: list[dict]) -> LLMTurn: ...


# ----------------------------------------------------------------- live


class AnthropicProvider:
    mode = "live"

    def __init__(
        self,
        model: str = "claude-opus-5-5",
        effort: str = "low",
        timeout_s: float = 20.0,
        fallbacks: bool = True,
        client: anthropic.AsyncAnthropic | None = None,
    ) -> None:
        self.model = model
        self.effort = effort
        self.fallbacks = fallbacks
        # One SDK retry for transient failures; the engine owns the overall deadline.
        self.client = client or anthropic.AsyncAnthropic(timeout=timeout_s, max_retries=1)

    async def complete(self, system: str, messages: list, tools: list[dict]) -> LLMTurn:
        kwargs = dict(
            model=self.model,
            max_tokens=MAX_OUTPUT_TOKENS,
            # Breakpoint 1: tools + system prompt, identical for every caller, so a
            # new conversation reads them from cache instead of writing them again.
            system=[{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}],
            messages=messages,
            tools=tools,
            # Voice is latency-sensitive and the task is narrow: low effort.
            # Thinking stays adaptive (Opus 5.5 cannot disable it).
            output_config={"effort": self.effort},
            # Breakpoint 2 (automatic): the end of this conversation so far.
            cache_control={"type": "ephemeral"},
        )
        try:
            if self.fallbacks:
                # If a safety classifier declines, the API retries on a fallback model in the same call.
                resp = await self.client.beta.messages.create(
                    betas=["server-side-fallback-2026-07-01"], fallbacks="default", **kwargs
                )
            else:
                resp = await self.client.messages.create(**kwargs)
        except anthropic.APITimeoutError as exc:
            raise LLMUnavailable("timeout") from exc
        except anthropic.RateLimitError as exc:
            raise LLMUnavailable("rate_limited") from exc
        except anthropic.AuthenticationError as exc:
            raise LLMUnavailable("auth") from exc
        except anthropic.APIStatusError as exc:
            raise LLMUnavailable(f"http_{exc.status_code}") from exc
        except anthropic.APIConnectionError as exc:
            raise LLMUnavailable("connection") from exc
        except anthropic.AnthropicError as exc:  # e.g. a sign-in profile that can't be read or refreshed
            raise LLMUnavailable("auth") from exc
        except TypeError as exc:  # what the SDK raises when it finds no credentials at all
            if "authentication method" not in str(exc):
                raise
            raise LLMUnavailable("auth") from exc

        text = " ".join(b.text for b in resp.content if b.type == "text").strip()
        calls = [ToolCall(b.id, b.name, dict(b.input or {})) for b in resp.content if b.type == "tool_use"]
        u = resp.usage
        usage = {
            "input_tokens": u.input_tokens,
            "output_tokens": u.output_tokens,
            "cache_read_tokens": getattr(u, "cache_read_input_tokens", None) or 0,
            "cache_write_tokens": getattr(u, "cache_creation_input_tokens", None) or 0,
        }
        # A served-by-fallback turn bills at the fallback model's rates: record which model answered.
        if getattr(resp, "model", None) and resp.model != self.model:
            usage["served_by"] = resp.model
        # Tokens above are only the answering model's. A model that declined first may be billed too.
        attempts = [i.type for i in getattr(u, "iterations", None) or []]
        if "fallback_message" in attempts:
            usage["declined_attempts"] = attempts.count("message")
        return LLMTurn(resp.content, text, calls, resp.stop_reason or "end_turn", usage)


# ---------------------------------------------------------------- tests


class ScriptedProvider:
    """Returns pre-written turns in order. Each script item is either a string
    (final text), a list of (tool_name, input) pairs, an Exception to raise, or a
    zero-argument callable returning one of those."""

    mode = "scripted"
    model = "scripted"

    def __init__(self, script: Sequence[object]) -> None:
        self.script = list(script)
        self.calls: list[list] = []  # snapshot of messages seen per call
        self._n = 0

    async def complete(self, system: str, messages: list, tools: list[dict]) -> LLMTurn:
        self.calls.append(list(messages))
        if not self.script:
            raise AssertionError("ScriptedProvider ran out of turns")
        item = self.script.pop(0)
        if callable(item):  # lets a test refer to ids created at runtime
            item = item()
        if isinstance(item, BaseException):
            raise item
        if isinstance(item, str):
            return LLMTurn([{"type": "text", "text": item}], item, [], "end_turn")
        calls = []
        content = []
        for name, args in item:
            self._n += 1
            call = ToolCall(f"toolu_{self._n:04d}", name, args)
            calls.append(call)
            content.append({"type": "tool_use", "id": call.id, "name": name, "input": args})
        return LLMTurn(content, "", calls, "tool_use")


# -------------------------------------------------------- offline mock


MOCK_PREFIX = "[Offline mock, no LLM] "


class OfflineMockProvider:
    """Keyword router for exercising the UI without an API key.

    Handles clinic FAQs and the doctor list through the real tools; anything
    else gets an explicit "needs the live model" reply. Emergencies never reach
    it (the deterministic guardrail answers first).
    """

    mode = "mock"
    model = "offline-mock"

    def __init__(self) -> None:
        self._n = 0

    async def complete(self, system: str, messages: list, tools: list[dict]) -> LLMTurn:
        last = messages[-1]
        content = last["content"]
        if isinstance(content, list) and content and content[0].get("type") == "tool_result":
            return self._summarise(content[0]["content"])
        text = content if isinstance(content, str) else ""
        t = text.lower()
        if re.search(r"\b(doctor|doctors|provider|physician)s?\b", t) and not re.search(r"\b(book|appointment)", t):
            return self._call("list_providers", {})
        if re.search(r"\b(hour|open|close|address|where|park|insurance|aetna|cigna|medicare|medicaid|blue (cross|shield)|accept|cancel(lation)? policy|late|telehealth|video|refill|prescription|result|language|spanish)", t):
            return self._call("lookup_faq", {"question": text})
        reply = (
            MOCK_PREFIX + "I can answer clinic questions like hours, parking or insurance in offline mode. "
            "Booking, rescheduling and cancelling need the live Claude model, which needs an API key."
        )
        return LLMTurn([{"type": "text", "text": reply}], reply, [], "end_turn")

    def _call(self, name: str, args: dict) -> LLMTurn:
        self._n += 1
        call = ToolCall(f"mock_{self._n:04d}", name, args)
        return LLMTurn([{"type": "tool_use", "id": call.id, "name": name, "input": args}], "", [call], "tool_use")

    def _summarise(self, raw: str) -> LLMTurn:
        import json

        data = json.loads(raw)
        if data.get("providers"):
            names = ", ".join(p["name"] for p in data["providers"])
            reply = f"Our doctors are {names}, all in family medicine."
        elif data.get("answers"):
            reply = data["answers"][0]["answer"]
        else:
            reply = "I don't have that information. I can pass your question to our front desk staff."
        reply = MOCK_PREFIX + reply
        return LLMTurn([{"type": "text", "text": reply}], reply, [], "end_turn")
