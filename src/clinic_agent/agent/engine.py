"""ConversationEngine: one caller session, transport-agnostic.

Transport (browser voice, text box, CLI, tests) -> engine.handle(text) -> reply.

Per turn:
  1. deterministic emergency check (fixed script, no LLM);
  2. strict yes-check on the caller's own words; SessionState.begin_turn
     keeps a pending proposal only if this turn is a yes to its delivered
     read-back, and cancels it otherwise (the model is told why);
  3. Claude tool loop (bounded rounds, overall deadline), every tool call
     going through ToolExecutor, which enforces verification/confirmation.
     When a round produces a new proposal, the loop stops and the reply is
     the read-back built from the validated details, not model text;
  4. on LLM failure, a deterministic fallback reply that never claims an
     unconfirmed outcome, and after repeated failures a recorded handoff.

A reply carries `awaiting_confirmation` only when it is such a read-back. The
transport calls `mark_delivered(operation_id)` once that reply has been fully
shown or spoken, or `mark_interrupted` if the caller cut it off, which cancels
the proposal.

History is append-only: earlier messages are never edited, which keeps prompt
caching effective and Claude's thinking blocks valid.
"""

from __future__ import annotations

import asyncio
import json
import re
import time
from dataclasses import dataclass, field

from clinic_agent.agent import guardrails
from clinic_agent.agent.llm import LLMProvider, LLMUnavailable
from clinic_agent.agent.prompt import GREETING, build_tools, system_prompt
from clinic_agent.agent.state import SessionState
from clinic_agent.clock import clinic_today
from clinic_agent.observability import emit, timer
from clinic_agent.tools.executor import ToolExecutor

MAX_TOOL_ROUNDS = 8
TURN_DEADLINE_S = 30.0
MAX_LLM_FAILURES = 2

SORRY_RETRY = "I'm sorry, I'm having trouble on my end. Could you say that again?"
SORRY_HANDOFF = (
    "I'm sorry, our system isn't working properly right now. I've passed your request to our front desk "
    "staff, and they will follow up with you. Goodbye."
)
AFTER_TRANSFER = "Your request has been passed to our front desk staff, and they will follow up with you. Goodbye."
EMPTY_INPUT = "Sorry, I didn't catch that. Could you say it again?"

# Told to the model (appended to the caller's message) when begin_turn or an
# interruption cancelled a proposal, so it neither confirms a dead operation
# id nor concludes the system is broken.
_CANCELLED = "so that request was cancelled and nothing was changed. If they still want it, propose it again."
CANCEL_NOTES = {
    "interrupted": f"The caller interrupted the read-back before it finished, {_CANCELLED}",
    "not_heard": f"The read-back was not delivered to the caller in full, {_CANCELLED}",
    "not_confirmed": f"The caller did not answer the read-back with a clear yes, {_CANCELLED} Respond to what they said.",
    "expired": f"The earlier read-back was not acted on, {_CANCELLED}",
}


@dataclass
class TurnResult:
    reply: str
    mode: str
    latency_ms: int
    awaiting_confirmation: str | None = None  # operation id whose read-back is in this reply
    ended: bool = False
    emergency: str | None = None
    degraded: bool = False
    tool_calls: list[dict] = field(default_factory=list)
    verified_as: str | None = None


class ConversationEngine:
    def __init__(self, provider: LLMProvider, executor: ToolExecutor, deadline_s: float = TURN_DEADLINE_S) -> None:
        self.provider = provider
        self.executor = executor
        self.state: SessionState = executor.state
        self.deadline_s = deadline_s
        self.system = system_prompt(clinic_today(executor.clock))
        self.tools = build_tools(executor)
        self.history: list[dict] = []
        self.llm_failures = 0
        self.greeting = GREETING
        self._cancel_note: str | None = None

    @property
    def session_id(self) -> str:
        return self.state.session_id

    # ----------------------------------------------------------- transport hooks

    def mark_delivered(self, operation_id: str) -> bool:
        ok = self.state.mark_presented(operation_id)
        emit(self.session_id, "read_back_delivered", operation_id=operation_id, ok=ok)
        return ok

    def mark_interrupted(self, operation_id: str | None = None) -> None:
        emit(self.session_id, "playback_interrupted", operation_id=operation_id)
        pending = self.state.pending
        if pending and operation_id == pending.id and pending.turn == self.state.turn:
            self.state.invalidate_pending("interrupted")
            self._cancel_note = "interrupted"

    # ---------------------------------------------------------------- one turn

    async def handle(self, text: str) -> TurnResult:
        started = time.perf_counter()
        text = (text or "").strip()[:2000]
        result = await self._handle(text)
        result.latency_ms = round((time.perf_counter() - started) * 1000)
        result.verified_as = self.state.verified_first_name
        emit(
            self.session_id, "turn", mode=result.mode, latency_ms=result.latency_ms, degraded=result.degraded,
            tool_calls=len(result.tool_calls), emergency_category=result.emergency,
        )
        return result

    async def _handle(self, text: str) -> TurnResult:
        mode = self.provider.mode
        if self.state.transferred:
            return TurnResult(AFTER_TRANSFER, mode, 0, ended=True)
        # Every caller turn, even an empty one, ends the window in which the
        # previous read-back can be confirmed.
        pending = self.state.pending
        affirmed = guardrails.is_affirmation(text, pending.kind if pending else None)
        cancelled = self.state.begin_turn(affirmed=affirmed)
        reason, self._cancel_note = self._cancel_note or cancelled, None
        if not text:
            self._cancel_note = reason  # tell the model on the next real turn
            return TurnResult(EMPTY_INPUT, mode, 0)
        note = CANCEL_NOTES.get(reason or "")

        emergency = guardrails.detect_emergency(text)
        if emergency:
            self.state.flag_emergency()
            emit(self.session_id, "emergency_escalation", emergency_category=emergency.category)
            # Keep the exchange in history so the model knows what was said.
            self.history.append({"role": "user", "content": text})
            self.history.append({"role": "assistant", "content": emergency.reply})
            return TurnResult(emergency.reply, mode, 0, emergency=emergency.category)

        completed_before = set(self.state.completed)
        if note:
            emit(self.session_id, "proposal_cancelled_note", reason=reason)
            content: str | list = [{"type": "text", "text": text}, {"type": "text", "text": f"(System note: {note})"}]
        else:
            content = text
        self.history.append({"role": "user", "content": content})
        calls: list[dict] = []

        try:
            reply = await asyncio.wait_for(self._tool_loop(calls), timeout=self.deadline_s)
        except (LLMUnavailable, TimeoutError) as exc:
            kind = exc.kind if isinstance(exc, LLMUnavailable) else "turn_deadline"
            return await self._degraded(kind, completed_before, calls)

        self.llm_failures = 0
        if not reply:
            return await self._degraded("empty_reply", completed_before, calls)
        pending = self.state.pending
        read_back = pending is not None and pending.turn == self.state.turn and reply == pending.read_back
        return TurnResult(
            reply,
            mode,
            0,
            awaiting_confirmation=pending.id if read_back else None,
            ended=self.state.transferred,
            tool_calls=calls,
        )

    def _new_proposal(self) -> str | None:
        """The read-back to speak if this turn proposed something not yet read back."""
        op = self.state.pending
        if op is not None and op.turn == self.state.turn and not op.presented and op.authorized_turn is None:
            return op.read_back
        return None

    async def _tool_loop(self, calls: list[dict]) -> str:
        for round_no in range(1, MAX_TOOL_ROUNDS + 1):
            with timer() as t:
                turn = await self.provider.complete(self.system, self.history, self.tools)
            emit(
                self.session_id, "llm_call", round=round_no, latency_ms=t["ms"], model=self.provider.model,
                stop_reason=turn.stop_reason, **turn.usage,
            )
            self.history.append({"role": "assistant", "content": turn.content})
            if turn.stop_reason == "refusal":
                raise LLMUnavailable("refusal")
            if not turn.tool_calls:
                spoken = strip_planning_note(turn.text)
                if spoken != turn.text:
                    emit(self.session_id, "planning_note_stripped", round=round_no)
                return spoken

            results = []
            for call in turn.tool_calls:
                with timer() as t:
                    res = await self.executor.execute(call.name, call.input)
                code = (res.get("error") or {}).get("code")
                emit(
                    self.session_id, "tool_call", tool=call.name, ok=res.get("ok"), code=code,
                    latency_ms=t["ms"], arg_keys=sorted(call.input),
                )
                calls.append({"tool": call.name, "ok": bool(res.get("ok")), "code": code, "ms": t["ms"]})
                results.append({
                    "type": "tool_result",
                    "tool_use_id": call.id,
                    "content": json.dumps(res, default=str),
                    "is_error": not res.get("ok", False),
                })
            self.history.append({"role": "user", "content": results})

            # A new proposal ends the turn: the caller hears the read-back built
            # from validated data, so what they confirm is exactly what executes.
            read_back = self._new_proposal()
            if read_back:
                self.history.append({"role": "assistant", "content": read_back})
                emit(self.session_id, "read_back_spoken", operation_id=self.state.pending.id, kind=self.state.pending.kind)
                return read_back
        raise LLMUnavailable("max_tool_rounds")

    # ------------------------------------------------------------- degradation

    async def _degraded(self, kind: str, completed_before: set[str], calls: list[dict]) -> TurnResult:
        self.llm_failures += 1
        emit(self.session_id, "llm_failure", error_type=kind, count=self.llm_failures)
        self._close_dangling_tool_use()

        # If a change committed before the failure, say so from trusted state,
        # never from the model, so the caller isn't left guessing (or rebooking).
        new = [self.state.completed[k] for k in self.state.completed if k not in completed_before]
        if new:
            reply = f"{_describe_outcome(new[-1])} Is there anything else I can help with?"
        elif self.llm_failures >= MAX_LLM_FAILURES:
            await self._record_failure_handoff(kind)
            reply = SORRY_HANDOFF
        else:
            reply = SORRY_RETRY
        self.history.append({"role": "assistant", "content": reply})
        return TurnResult(reply, self.provider.mode, 0, degraded=True, ended=self.state.transferred, tool_calls=calls)

    def _close_dangling_tool_use(self) -> None:
        """Keep history valid: every tool_use must be answered by a tool_result."""
        if not self.history or self.history[-1]["role"] != "assistant":
            return
        content = self.history[-1]["content"]
        blocks = content if isinstance(content, list) else []
        ids = [_block_get(b, "id") for b in blocks if _block_get(b, "type") == "tool_use"]
        if ids:
            self.history.append({
                "role": "user",
                "content": [
                    {"type": "tool_result", "tool_use_id": i, "content": "Not executed: the turn was interrupted.", "is_error": True}
                    for i in ids
                ],
            })
        else:
            # A final assistant turn that we are replacing: add a user marker so roles alternate cleanly.
            self.history.append({"role": "user", "content": "(The previous reply was not delivered.)"})

    async def _record_failure_handoff(self, kind: str) -> None:
        res = await self.executor.execute(
            "transfer_to_staff",
            {
                "reason": "repeated_failure",
                "caller_intent": "unknown (assistant unavailable)",
                "steps_attempted": [f"llm_failure:{kind}"],
                "outstanding_issue": "The automated assistant failed repeatedly; please call the patient back.",
            },
        )
        if not res.get("ok"):
            # Even the handoff failed: still end the call, the caller has been told to expect follow-up.
            self.state.mark_transferred()


_ADDRESSED = re.compile(
    r"\b(you|your|you'?re|i|i'?m|i'?d|i'?ll|i'?ve|we|we'?re|our|us|sure|okay|ok|yes|no|hi|hello|thanks|thank|sorry|"
    r"of course|certainly|absolutely|happy|glad|welcome|great|alright|all right)\b",
    re.I,
)


def strip_planning_note(text: str) -> str:
    """Drop a leading planning note ("Need identity first.") before the real reply.

    At low effort the model occasionally writes a terse note to itself as the
    first paragraph. The prompt prevents this almost always (0/12 vs 12/12 in a
    live probe); this is the deterministic backstop. Only a short first
    paragraph that addresses nobody is removed, and only when a reply follows.
    """
    first, sep, rest = text.partition("\n\n")
    if not sep or not rest.strip() or len(first.split()) > 15 or _ADDRESSED.search(first):
        return text
    return rest.strip()


def _block_get(block: object, key: str) -> object:
    return block.get(key) if isinstance(block, dict) else getattr(block, key, None)


def _describe_outcome(outcome: dict) -> str:
    if "booked" in outcome:
        a = outcome["booked"]
        return f"Your appointment with {a['provider']} on {a['when']} is booked."
    if "rescheduled_to" in outcome:
        a = outcome["rescheduled_to"]
        return f"Your appointment has been moved to {a['when']} with {a['provider']}."
    a = outcome["cancelled"]
    return f"Your appointment with {a['provider']} on {a['when']} has been cancelled."
