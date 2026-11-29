"""Structured trace: every LLM call, tool call, guard decision and the stop reason."""
from __future__ import annotations

import json
import time
import uuid
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field

StopReason = Literal[
    "final_answer",
    "max_steps",
    "max_tool_calls",
    "token_budget",
    "cost_budget",
    "request_timeout",
    "loop_detected",
    "llm_error",
]


class TraceEvent(BaseModel):
    t: float = Field(default_factory=time.time)
    type: str
    data: dict[str, Any] = Field(default_factory=dict)


class Trace(BaseModel):
    run_id: str = Field(default_factory=lambda: uuid.uuid4().hex[:12])
    question: str = ""
    events: list[TraceEvent] = Field(default_factory=list)
    stop_reason: StopReason | None = None

    # aggregated metrics
    steps: int = 0
    tool_calls: int = 0
    input_tokens: int = 0
    cached_input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float = 0.0

    def add(self, type_: str, **data: Any) -> None:
        self.events.append(TraceEvent(type=type_, data=data))

    @property
    def total_tokens(self) -> int:
        return self.input_tokens + self.output_tokens

    def tools_used(self) -> list[str]:
        return [e.data["name"] for e in self.events if e.type == "tool_call"]

    def has_event(self, type_: str) -> bool:
        return any(e.type == type_ for e in self.events)

    def save(self, directory: Path) -> Path:
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / f"{self.run_id}.jsonl"
        with path.open("w", encoding="utf-8") as f:
            header = self.model_dump(exclude={"events"})
            f.write(json.dumps({"type": "header", **header}, ensure_ascii=False) + "\n")
            for e in self.events:
                f.write(json.dumps(e.model_dump(), ensure_ascii=False, default=str) + "\n")
        return path
