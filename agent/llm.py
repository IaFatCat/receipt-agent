"""LLM clients. Internal message format = OpenAI chat format (works for OpenAI, Ollama /v1, vLLM)."""
from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from typing import Any, Protocol

from pydantic import BaseModel, Field

from .config import Settings


class ToolCall(BaseModel):
    id: str
    name: str
    arguments: str  # raw JSON string as produced by the model (may be invalid!)


class Usage(BaseModel):
    input_tokens: int = 0
    cached_input_tokens: int = 0
    output_tokens: int = 0


class LLMResponse(BaseModel):
    content: str | None = None
    tool_calls: list[ToolCall] = Field(default_factory=list)
    usage: Usage = Field(default_factory=Usage)
    model: str = ""


class LLMError(RuntimeError):
    pass


class LLM(Protocol):
    model: str

    async def chat(
        self, messages: list[dict[str, Any]], tools: list[dict[str, Any]] | None, tool_choice: str | None = None
    ) -> LLMResponse: ...


def cost_usd(usage: Usage, s: Settings) -> float:
    uncached = max(usage.input_tokens - usage.cached_input_tokens, 0)
    return (
        uncached * s.price_input_per_mtok
        + usage.cached_input_tokens * s.price_cached_input_per_mtok
        + usage.output_tokens * s.price_output_per_mtok
    ) / 1_000_000


class OpenAICompatLLM:
    """OpenAI SDK client. Static prefix (system prompt + tool schemas) goes first so that
    provider-side prompt caching (OpenAI: automatic for prefixes >= 1024 tokens) kicks in."""

    def __init__(self, s: Settings):
        try:
            from openai import APIConnectionError, APIStatusError, AsyncOpenAI, RateLimitError
        except ImportError as e:  # pragma: no cover
            raise LLMError("pip install openai") from e
        self._errors = (APIConnectionError, RateLimitError, APIStatusError)
        self._client = AsyncOpenAI(api_key=s.llm_api_key or "ollama", base_url=s.llm_base_url, max_retries=0)
        self.model = s.llm_model
        self.temperature = s.temperature

    async def chat(self, messages, tools, tool_choice=None):
        kwargs: dict[str, Any] = dict(model=self.model, messages=messages, temperature=self.temperature)
        if tools:
            kwargs["tools"] = tools
            if tool_choice:
                kwargs["tool_choice"] = tool_choice
            else:
                kwargs["parallel_tool_calls"] = False  # simpler accounting & confirmation flow
        delay = 1.0
        for attempt in range(4):  # LLM retries on 429/5xx/connection — separate from tool retries
            try:
                r = await self._client.chat.completions.create(**kwargs)
                break
            except self._errors as e:
                status = getattr(e, "status_code", None)
                if status is not None and status < 500 and status != 429:
                    raise LLMError(str(e)) from e
                if attempt == 3:
                    raise LLMError(f"LLM unavailable after retries: {e}") from e
                await asyncio.sleep(delay)
                delay *= 2
        msg = r.choices[0].message
        u = r.usage
        cached = 0
        if u is not None and getattr(u, "prompt_tokens_details", None) is not None:
            cached = getattr(u.prompt_tokens_details, "cached_tokens", 0) or 0
        return LLMResponse(
            content=msg.content,
            tool_calls=[
                ToolCall(id=tc.id, name=tc.function.name, arguments=tc.function.arguments or "{}")
                for tc in (msg.tool_calls or [])
            ],
            usage=Usage(
                input_tokens=u.prompt_tokens if u else 0,
                cached_input_tokens=cached,
                output_tokens=u.completion_tokens if u else 0,
            ),
            model=r.model,
        )


class ScriptedLLM:
    """Deterministic LLM for unit tests. `script` is a list of responses or a callable
    (messages, tools) -> LLMResponse. Token usage is estimated from message length."""

    model = "scripted"

    def __init__(self, script: list[LLMResponse] | Callable[[list, list | None], LLMResponse]):
        self.script = script
        self.calls: list[dict[str, Any]] = []

    async def chat(self, messages, tools, tool_choice=None):
        self.calls.append({"messages": [dict(m) for m in messages], "tools": tools, "tool_choice": tool_choice})
        if callable(self.script):
            resp = self.script(messages, tools)
        else:
            if not self.script:
                raise LLMError("script exhausted")
            resp = self.script.pop(0)
        if resp.usage.input_tokens == 0:
            text = json.dumps(messages, ensure_ascii=False)
            resp = resp.model_copy(update={"usage": Usage(input_tokens=len(text) // 4, output_tokens=50)})
        return resp


def tool_call(name: str, args: dict | str, id_: str | None = None) -> ToolCall:
    raw = args if isinstance(args, str) else json.dumps(args, ensure_ascii=False)
    return ToolCall(id=id_ or f"call_{name}_{abs(hash(raw)) % 10_000}", name=name, arguments=raw)


def make_llm(s: Settings) -> LLM:
    return OpenAICompatLLM(s)
