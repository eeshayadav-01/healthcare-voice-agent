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

Since CP7 the app, not the model, also speaks the emergency script when the
model calls `report_emergency`, and a call that ends with a recorded handoff
never ends on a question. Since CP9 the app also speaks that closing itself,
which saves a model call; the model writes it only when it looked something up
in the same turn, so the answer isn't lost, and a closing that asks a question
is replaced by the fixed one. If the
turn deadline cuts off a commit already sent, the caller is told the outcome
is unknown (it may have been written), never that nothing happened.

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
from clinic_agent.observability import emit, notify, timer
from clinic_agent.tools.executor import CHANGE_LABELS, HANDOFF_TOPIC, ToolExecutor, describe_outcome

MAX_TOOL_ROUNDS = 8
TURN_DEADLINE_S = 30.0
MAX_LLM_FAILURES = 2

SORRY_RETRY = "I'm sorry, I'm having trouble on my end. Could you say that again?"
SORRY_HANDOFF = (
    "I'm sorry, our system isn't working properly right now. I've passed your request to our front desk "
    "staff, and they will follow up with you. Goodbye."
)
SORRY_NO_HANDOFF = (
    "I'm sorry, our system isn't working properly right now, and I couldn't pass your request on. "
    "Please call us back during business hours. Goodbye."
)
AFTER_TRANSFER = "Your request has been passed to our front desk staff, and they will follow up with you. Goodbye."
# Tools whose result the caller is waiting to hear: after one of these, the
# model writes the closing of a handoff turn itself.
ANSWER_TOOLS = {"lookup_faq", "list_providers", "find_slots", "get_appointments"}
# Of those, the lookups a proposal is built from: its read-back covers them.
LOOKUPS_FOR = {
    "book": {"find_slots", "get_appointments", "list_providers"},
    "reschedule": {"find_slots", "get_appointments", "list_providers"},
    "cancel": {"get_appointments"},
}
# The model said staff were told, and they were not. It gets one chance to put that right.
CLAIM_NOTE = (
    "(System note: that reply was not spoken, because it says the caller is being passed to staff and nothing has been "
    "recorded. To offer or make a handoff, call transfer_to_staff. Otherwise reply again without saying so.)"
)
NOTHING_PASSED_ON = "I haven't passed anything to our front desk staff yet. Would you like me to do that?"
EMPTY_INPUT = "Sorry, I didn't catch that. Could you say it again?"
# Tool results for a turn cut short (review finding 8: a commit may have landed).
INTERRUPTED_UNKNOWN = (
    "Interrupted while the change was being sent: it may or may not have been made. Do not say it succeeded or "
    "that nothing changed. If the caller asks to try again, propose the same change again; the system will check first."
)
INTERRUPTED = "Interrupted before a result was received."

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


def _unspoken_note(tools: set[str]) -> str:
    return (
        f"In your last turn you also used {', '.join(sorted(tools))}, but only the read-back was spoken: anything else "
        "was not spoken. If the caller had asked about it, answer it in this reply too."
    )


class _HungUp(Exception):
    """The caller hung up during the turn: no further model call is worth paying for."""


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
        self._offered_spelling: list[str] = []  # what a yes to the last reply would confirm
        self._emergency: str | None = None  # category reported by the model in this turn
        self._unspoken: set[str] = set()  # answers looked up, then replaced by a read-back
        self._answer_owed = False  # this turn's reply should include such an answer
        self._hung_up = False
        self._model_called_at: float | None = None  # while waiting for the model
        self._after_end = AFTER_TRANSFER  # said if the caller goes on after the call ended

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
        self._offered_spelling = []  # the caller may not have heard all of it
        pending = self.state.pending
        if pending and operation_id == pending.id and pending.turn == self.state.turn:
            self.state.invalidate_pending("interrupted")
            self._cancel_note = "interrupted"

    def speech_started(self) -> None:
        self.state.retract_presented()

    def hang_up(self) -> None:
        """The caller is gone. A turn in progress finishes the step it is on (perhaps
        saving a change the caller said yes to), but calls the model no more."""
        self._hung_up = True

    # ---------------------------------------------------------------- one turn

    async def handle(self, text: str) -> TurnResult:
        started = time.perf_counter()
        text = (text or "").strip()[:2000]
        result = await self._handle(text)
        self._offered_spelling = guardrails.offered_spelling(result.reply)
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
            if emergency := guardrails.detect_emergency(text):  # answered even after the goodbye
                self.state.flag_emergency(emergency.category)
                emit(self.session_id, "emergency_escalation", emergency_category=emergency.category)
                return TurnResult(emergency.reply, mode, 0, ended=True, emergency=emergency.category)
            return TurnResult(self._after_end, mode, 0, ended=True)
        # Every caller turn, even an empty one, ends the window in which the
        # previous read-back can be confirmed.
        pending = self.state.pending
        affirmed = guardrails.is_affirmation(text, pending.kind if pending else None)
        cancelled = self.state.begin_turn(affirmed=affirmed)
        reason, self._cancel_note = self._cancel_note or cancelled, None
        if not text:
            self._cancel_note = reason  # tell the model on the next real turn
            return TurnResult(EMPTY_INPUT, mode, 0)
        unspoken, self._unspoken = self._unspoken, set()
        self._answer_owed = bool(unspoken)
        notes = [n for n in (CANCEL_NOTES.get(reason or ""), _unspoken_note(unspoken) if unspoken else None) if n]
        self.state.note_spelling(guardrails.spelled_letters(text))
        self.state.words_said.update(guardrails.name_words(text))
        for name in self._offered_spelling:
            self.state.spelling_offered.setdefault(name, self.state.turn - 1)
        if self._offered_spelling and guardrails.is_affirmation(text):
            self.state.note_spelling(self._offered_spelling)
        if guardrails.is_handoff_request(text):
            self.state.note_handoff_request(topic_given=guardrails.handoff_topic_given(text))
        self.state.note_doctors(guardrails.named_doctors(text))

        with timer() as t:
            emergency = guardrails.detect_emergency(text)
        notify(self.session_id, "safety_check", {"found": emergency is not None, "latency_ms": t["ms"]})
        if emergency:
            self.state.flag_emergency(emergency.category)
            emit(self.session_id, "emergency_escalation", emergency_category=emergency.category)
            # Keep the exchange in history so the model knows what was said.
            self.history.append({"role": "user", "content": text})
            self.history.append({"role": "assistant", "content": emergency.reply})
            return TurnResult(emergency.reply, mode, 0, emergency=emergency.category)

        completed_before = set(self.state.completed)
        if reason in CANCEL_NOTES:
            emit(self.session_id, "proposal_cancelled_note", reason=reason)
        if notes:
            content: str | list = [
                {"type": "text", "text": text}, {"type": "text", "text": f"(System note: {' '.join(notes)})"},
            ]
        else:
            content = text
        self.history.append({"role": "user", "content": content})
        calls: list[dict] = []
        self._emergency = None

        try:
            reply = await asyncio.wait_for(self._tool_loop(calls), timeout=self.deadline_s)
        except _HungUp:
            return TurnResult("", mode, 0, ended=self.state.transferred, tool_calls=calls)
        except (LLMUnavailable, TimeoutError) as exc:
            kind = exc.kind if isinstance(exc, LLMUnavailable) else "turn_deadline"
            return await self._degraded(kind, completed_before, calls)

        if self._emergency:
            self.llm_failures = 0
            emit(self.session_id, "emergency_escalation", emergency_category=self._emergency, source="model")
            return TurnResult(reply, mode, 0, emergency=self._emergency, tool_calls=calls)
        if not reply:
            return await self._degraded("empty_reply", completed_before, calls)
        self.llm_failures = 0  # only now: repeated empty replies must reach the handoff too
        reply = self._no_question_if_ending(reply, completed_before)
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
        corrected = False
        for round_no in range(1, MAX_TOOL_ROUNDS + 1):
            if self._hung_up:
                raise _HungUp
            self._model_called_at = time.perf_counter()
            with timer() as t:
                turn = await self.provider.complete(self.system, self.history, self.tools)
            self._model_called_at = None
            emit(
                self.session_id, "llm_call", round=round_no, latency_ms=t["ms"], model=self.provider.model,
                stop_reason=turn.stop_reason, **turn.usage,
            )
            if turn.content:  # the API rejects every later request if an empty message is kept
                self.history.append({"role": "assistant", "content": turn.content})
            if turn.stop_reason == "refusal":
                raise LLMUnavailable("refusal")
            if not turn.tool_calls:
                spoken = strip_planning_note(turn.text)
                if spoken != turn.text:
                    emit(self.session_id, "planning_note_stripped", round=round_no)
                if self.state.transferred or not guardrails.claims_handoff(spoken):
                    return spoken
                # A recorded handoff ends the call, so here nothing has been passed on.
                emit(self.session_id, "handoff_claim_stopped", round=round_no)
                self.history.append({"role": "user", "content": CLAIM_NOTE})
                if corrected:
                    self.history.append({"role": "assistant", "content": NOTHING_PASSED_ON})
                    return NOTHING_PASSED_ON
                corrected = True
                continue

            results = []
            for call in turn.tool_calls:
                with timer() as t:
                    res = await self.executor.execute(call.name, call.input)
                code = (res.get("error") or {}).get("code")
                emit(
                    self.session_id, "tool_call", tool=call.name, ok=res.get("ok"), code=code,
                    latency_ms=t["ms"], arg_keys=sorted(call.input),
                    detail={"args": call.input, "result": res},
                )
                calls.append({"tool": call.name, "ok": bool(res.get("ok")), "code": code, "ms": t["ms"]})
                results.append({
                    "type": "tool_result",
                    "tool_use_id": call.id,
                    "content": json.dumps(res, default=str),
                    "is_error": not res.get("ok", False),
                })
            self.history.append({"role": "user", "content": results})

            # An emergency the model recognised ends the turn with the fixed script.
            if self.state.emergency_detected and any(c.name == "report_emergency" for c in turn.tool_calls):
                self._emergency = self.state.emergency_category or "medical"
                script = guardrails.emergency_reply(self._emergency)
                self.history.append({"role": "assistant", "content": script})
                return script

            # A recorded handoff ends the call with the app's closing (CP9).
            if self.state.transferred and not self._answer_owed and not any(
                c["ok"] and c["tool"] in ANSWER_TOOLS for c in calls
            ):
                closing = " ".join([*self.state.notes_for_caller, AFTER_TRANSFER])
                self.history.append({"role": "assistant", "content": closing})
                return closing

            # So does asking what the request for a person is about: it is recorded next turn.
            if (
                self.state.handoff_topic_asked_turn == self.state.turn
                and any(c.name == "transfer_to_staff" for c in turn.tool_calls)
                and not any(c["ok"] and c["tool"] in ANSWER_TOOLS for c in calls)
            ):
                question = " ".join([*self.state.notes_for_caller, HANDOFF_TOPIC])
                self.history.append({"role": "assistant", "content": question})
                return question

            # A new proposal ends the turn: the caller hears the read-back built
            # from validated data, so what they confirm is exactly what executes.
            read_back = self._new_proposal()
            if read_back:
                used = {c["tool"] for c in calls if c["ok"]} & ANSWER_TOOLS
                self._unspoken = used - LOOKUPS_FOR.get(self.state.pending.kind, set())
                self.history.append({"role": "assistant", "content": read_back})
                emit(self.session_id, "read_back_spoken", operation_id=self.state.pending.id, kind=self.state.pending.kind)
                return read_back
        raise LLMUnavailable("max_tool_rounds")

    # ------------------------------------------------------------- degradation

    async def _degraded(self, kind: str, completed_before: set[str], calls: list[dict]) -> TurnResult:
        self.llm_failures += 1
        waited = self._model_called_at and round((time.perf_counter() - self._model_called_at) * 1000)
        self._model_called_at = None
        emit(self.session_id, "llm_failure", error_type=kind, count=self.llm_failures, detail={"latency_ms": waited})
        # A commit request was on its way when the turn was cut short: it may
        # have been written. Keep it for a checked retry, and say so.
        unknown = None
        if self.state.in_flight and self.state.pending is not None and self.state.pending.id == self.state.in_flight:
            unknown = self.state.pending.kind
            self.state.park_unresolved(outcome_unknown=True)
        self.state.in_flight = None
        self._close_dangling_tool_use(commit_unknown=unknown is not None)

        # If a change committed before the failure, say so from trusted state,
        # never from the model, so the caller isn't left guessing (or rebooking).
        new = [self.state.completed[k] for k in self.state.completed if k not in completed_before]
        if new:
            reply = f"{describe_outcome(new[-1])} Is there anything else I can help with?"
        elif unknown is not None and self.llm_failures < MAX_LLM_FAILURES:
            reply = (
                f"I'm sorry, I'm having trouble on my end, and I couldn't confirm whether your "
                f"{CHANGE_LABELS.get(unknown, 'change')} went through. If you'd like, ask me to check again in a moment."
            )
        elif self.state.transferred:  # recorded earlier in this turn: once is enough
            reply = AFTER_TRANSFER
        elif self.llm_failures >= MAX_LLM_FAILURES:
            recorded = await self._record_failure_handoff(kind)
            reply = SORRY_HANDOFF if recorded else SORRY_NO_HANDOFF
            if not recorded:
                self._after_end = SORRY_NO_HANDOFF
        else:
            reply = SORRY_RETRY
        reply = self._no_question_if_ending(reply, completed_before)
        self.history.append({"role": "assistant", "content": reply})
        return TurnResult(reply, self.provider.mode, 0, degraded=True, ended=self.state.transferred, tool_calls=calls)

    def _no_question_if_ending(self, reply: str, completed_before: set[str]) -> str:
        """A recorded handoff ends the call, so its last reply must not ask anything.

        Such a reply is replaced by the fixed closing, keeping (from trusted
        state) any change completed in this turn.
        """
        if not self.state.transferred or "?" not in reply:
            return reply
        emit(self.session_id, "closing_replaced")
        new = [self.state.completed[k] for k in self.state.completed if k not in completed_before]
        return f"{describe_outcome(new[-1])} {AFTER_TRANSFER}" if new else AFTER_TRANSFER

    def _close_dangling_tool_use(self, commit_unknown: bool = False) -> None:
        """Keep history valid: every tool_use must be answered by a tool_result.

        A dangling call may have run (the deadline can cut one off midway), so
        it is never labelled "not executed". A confirm whose commit request was
        sent is labelled as possibly made.
        """
        if not self.history or self.history[-1]["role"] != "assistant":
            return
        content = self.history[-1]["content"]
        blocks = content if isinstance(content, list) else []
        uses = [b for b in blocks if _block_get(b, "type") == "tool_use"]
        if uses:
            self.history.append({
                "role": "user",
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": _block_get(b, "id"),
                        "content": INTERRUPTED_UNKNOWN
                        if commit_unknown and _block_get(b, "name") == "confirm_operation" else INTERRUPTED,
                        "is_error": True,
                    }
                    for b in uses
                ],
            })
        else:
            # A final assistant turn that we are replacing: add a user marker so roles alternate cleanly.
            self.history.append({"role": "user", "content": "(The previous reply was not delivered.)"})

    async def _record_failure_handoff(self, kind: str) -> bool:
        # System-initiated: the assistant can't continue, so the caller can't
        # be asked first. The fixed replies ask no question. Returns whether
        # staff will see it: the caller must not be promised a follow-up otherwise.
        res = await self.executor.record_handoff(
            reason="repeated_failure",
            caller_intent="unknown (assistant unavailable)",
            outstanding_issue="The automated assistant failed repeatedly; please call the patient back.",
            extra_steps=(f"llm_failure: {kind}",),
        )
        if not res.get("ok"):
            self.state.mark_transferred()  # ends the call all the same
        return bool(res.get("ok"))


_NOTE_START = re.compile(
    r"^\W*(need|ask|check|verify|confirm|collect|get|find|search|look|call|use|offer|propose|first|next|then|now|must|"
    r"should|wait|plan|note|todo|caller|user|identity|verification)\b",
    re.I,
)
# Something the caller may be waiting to hear.
_FACT = re.compile(
    r"\d|\b(dr|doctor|noon|midnight|today|tomorrow|(mon|tues|wednes|thurs|fri|satur|sun)days?|january|february|march|"
    r"april|june|july|august|september|october|november|december)\b",
    re.I,
)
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
    paragraph that starts like a note, addresses nobody and holds no fact is
    removed, and only when a reply follows: a note spoken by mistake is odd, but
    an answer dropped by mistake is lost.
    """
    first, sep, rest = text.partition("\n\n")
    if not sep or not rest.strip() or len(first.split()) > 15:
        return text
    if not _NOTE_START.search(first) or _ADDRESSED.search(first) or _FACT.search(first):
        return text
    return rest.strip()


def _block_get(block: object, key: str) -> object:
    return block.get(key) if isinstance(block, dict) else getattr(block, key, None)
