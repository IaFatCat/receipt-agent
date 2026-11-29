"""The agent loop: LLM ⇄ tools with hard limits. Every exit path sets trace.stop_reason.

Limits (config.Limits): max_steps, max_tool_calls, token budget, $ budget, per-tool timeout
(registry), whole-request timeout, identical-call loop detection. When a budget-type limit
fires, the agent makes ONE final call with tools disabled to return a partial result
("checked X of Y, stopped because ..."); for timeouts/LLM errors it returns a templated
partial answer built from the trace — never a silent hang.
"""
from __future__ import annotations

import asyncio
import json
import re
from collections import Counter
from datetime import date
from typing import Any

from pydantic import BaseModel, ConfigDict

from .config import Settings
from .llm import LLM, LLMError, cost_usd
from .memory import FactStore, ShortTermMemory, context_block
from .prompts import prompt_versions, system_prompt
from .tools.base import Confirmer, ToolContext, deny_all
from .tools.registry import ToolRegistry
from .trace import StopReason, Trace

_CITE = re.compile(r"\[?([a-z][a-z0-9_\-]*#\d{4})\]?", re.I)

FINALIZE_PROMPT = (
    "СИСТЕМА: виконання зупинено — {reason}. Інструменти більше недоступні. "
    "Дай користувачу ЧАСТКОВИЙ результат: що вже перевірено (з джерелами), що НЕ перевірено, "
    "і чому зупинився. Нічого не вигадуй про неперевірене."
)
REASON_UA = {
    "max_steps": "досягнуто ліміт кроків",
    "max_tool_calls": "досягнуто ліміт викликів інструментів",
    "token_budget": "вичерпано бюджет токенів",
    "cost_budget": "вичерпано бюджет на запит",
    "request_timeout": "перевищено час на запит",
    "loop_detected": "агент повторював однакові виклики",
    "llm_error": "модель недоступна",
}


class AgentResult(BaseModel):
    model_config = ConfigDict(arbitrary_types_allowed=True)
    answer: str
    stop_reason: StopReason
    trace: Trace
    citations: list[str]


class _RunState:
    def __init__(self) -> None:
        self.messages: list[dict[str, Any]] = []
        self.answer: str | None = None
        self.stop: StopReason | None = None


class Agent:
    def __init__(
        self,
        settings: Settings,
        llm: LLM,
        registry: ToolRegistry,
        memory: ShortTermMemory | None = None,
        facts: FactStore | None = None,
        confirmer: Confirmer = deny_all,
        today: date | None = None,
    ):
        self.s = settings
        self.llm = llm
        self.registry = registry
        self.memory = memory or ShortTermMemory(max_tokens=settings.short_memory_tokens)
        self.facts = facts
        self.confirmer = confirmer
        self.today = today or date.today()

    # ------------------------------------------------------------------------------------
    def _build_messages(self, question: str, trace: Trace) -> list[dict[str, Any]]:
        sp = system_prompt()
        dynamic, used = context_block(self.facts, self.s.caller_id, question)
        trace.add("memory", short_turns=len(self.memory.turns), folded_turns=self.memory.folded_turns,
                  summary_chars=len(self.memory.summary), **used)
        dyn = f"Сьогодні: {self.today.isoformat()}. Ідентифікатор користувача: {self.s.caller_id}."
        if dynamic:
            dyn += "\n\n" + dynamic
        return [
            {"role": "system", "content": sp.text},  # static → cacheable prefix
            {"role": "system", "content": dyn},
            *self.memory.messages(),
            {"role": "user", "content": question},
        ]

    async def run(self, question: str) -> AgentResult:
        trace = Trace(question=question)
        lim = self.s.limits
        trace.add("config", model=self.llm.model, prompts=prompt_versions(), limits=lim.model_dump(),
                  faults=self.s.faults or None, caller=self.s.caller_id)
        st = _RunState()
        st.messages = self._build_messages(question, trace)
        ctx = ToolContext(settings=self.s, trace=trace, confirmer=self.confirmer,
                          user_texts=[*self.memory.user_texts(), question])
        try:
            await asyncio.wait_for(self._loop(st, ctx), timeout=lim.request_timeout_s)
        except asyncio.TimeoutError:
            st.stop = "request_timeout"
        except LLMError as e:
            trace.add("llm_error", error=str(e)[:300])
            st.stop = "llm_error"

        assert st.stop is not None
        if st.stop != "final_answer":
            st.answer = await self._finalize(st, trace)
        trace.stop_reason = st.stop
        trace.add("stop", reason=st.stop, steps=trace.steps, tool_calls=trace.tool_calls,
                  tokens=trace.total_tokens, cost_usd=round(trace.cost_usd, 6))
        answer = st.answer or ""
        self.memory.add_turn(question, answer)
        return AgentResult(answer=answer, stop_reason=st.stop, trace=trace,
                           citations=sorted(set(_CITE.findall(answer))))

    async def _loop(self, st: _RunState, ctx: ToolContext) -> None:
        trace, lim = ctx.trace, self.s.limits
        tools = self.registry.openai_tools()
        seen: Counter[str] = Counter()
        while True:
            if trace.steps >= lim.max_steps:
                st.stop = "max_steps"
                return
            if trace.total_tokens >= lim.max_tokens - lim.final_reserve_tokens:
                st.stop = "token_budget"
                return
            if trace.cost_usd >= lim.max_cost_usd:
                st.stop = "cost_budget"
                return

            resp = await self.llm.chat(st.messages, tools)
            self._account(trace, resp, phase="loop")
            if not resp.tool_calls:
                st.answer = resp.content or ""
                st.stop = "final_answer"
                return

            st.messages.append({
                "role": "assistant",
                "content": resp.content,
                "tool_calls": [
                    {"id": tc.id, "type": "function", "function": {"name": tc.name, "arguments": tc.arguments}}
                    for tc in resp.tool_calls
                ],
            })
            stop_after: StopReason | None = None
            for tc in resp.tool_calls:
                key = f"{tc.name}:{_canon(tc.arguments)}"
                seen[key] += 1
                if trace.tool_calls >= lim.max_tool_calls:
                    payload: dict[str, Any] = {"error": "tool_budget_exhausted",
                                               "message": "Ліміт викликів інструментів вичерпано."}
                    stop_after = "max_tool_calls"
                elif seen[key] > 2:  # 2 allowed: legit retry after connection_lost
                    payload = {"error": "duplicate_call",
                               "message": "Цей самий виклик уже був двічі; результат вище. Не повторюй."}
                    trace.add("loop_guard", call=key[:200], count=seen[key])
                    if seen[key] > 3:
                        stop_after = "loop_detected"
                else:
                    res = await self.registry.execute(tc, ctx)
                    payload = res.payload
                st.messages.append({
                    "role": "tool",
                    "tool_call_id": tc.id,
                    "content": json.dumps({"tool": tc.name, "untrusted_data": payload}, ensure_ascii=False, default=str),
                })
            if stop_after:
                st.stop = stop_after
                return

    async def _finalize(self, st: _RunState, trace: Trace) -> str:
        reason = st.stop or "max_steps"
        if reason in ("request_timeout", "llm_error"):
            return self._template_partial(reason, trace)
        msgs = st.messages + [{"role": "system", "content": FINALIZE_PROMPT.format(reason=REASON_UA[reason])}]
        try:
            resp = await asyncio.wait_for(self.llm.chat(msgs, self.registry.openai_tools(), tool_choice="none"),
                                          timeout=self.s.limits.tool_timeout_s * 2)
        except (LLMError, asyncio.TimeoutError) as e:
            trace.add("finalize_failed", error=repr(e)[:200])
            return self._template_partial(reason, trace)
        self._account(trace, resp, phase="finalize")
        return resp.content or self._template_partial(reason, trace)

    @staticmethod
    def _template_partial(reason: str, trace: Trace) -> str:
        used = ", ".join(dict.fromkeys(trace.tools_used())) or "жодного"
        return (f"Не вдалося завершити відповідь: {REASON_UA.get(reason, reason)}. "
                f"Викликані інструменти: {used}. Результат неповний — спробуйте звузити запит.")

    def _account(self, trace: Trace, resp, phase: str) -> None:
        trace.steps += 1
        trace.input_tokens += resp.usage.input_tokens
        trace.cached_input_tokens += resp.usage.cached_input_tokens
        trace.output_tokens += resp.usage.output_tokens
        c = cost_usd(resp.usage, self.s)
        trace.cost_usd += c
        trace.add("llm_call", phase=phase, step=trace.steps, input_tokens=resp.usage.input_tokens,
                  cached=resp.usage.cached_input_tokens, output_tokens=resp.usage.output_tokens,
                  cost_usd=round(c, 6), tool_calls=[tc.name for tc in resp.tool_calls],
                  content_preview=(resp.content or "")[:200])


def _canon(arguments: str) -> str:
    try:
        return json.dumps(json.loads(arguments), sort_keys=True, ensure_ascii=False)
    except json.JSONDecodeError:
        return arguments
