"""Model provider interface. The agent loop only knows this, so a hosted LLM can replace the stub."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Protocol


@dataclass(frozen=True)
class ModelAction:
    """Either a tool call (kind='tool') or a terminal answer (kind='final', tool in propose_coding / ask_finance)."""

    kind: str
    tool: str
    args: dict


@dataclass(frozen=True)
class ToolResult:
    tool: str
    args: dict
    output: Any
    error: str | None = None


@dataclass
class AgentContext:
    invoice_id: str
    supplier_id: str | None
    results: list[ToolResult] = field(default_factory=list)

    def outputs(self, tool: str) -> list[ToolResult]:
        return [r for r in self.results if r.tool == tool and r.error is None]

    def first(self, tool: str):
        r = self.outputs(tool)
        return r[0].output if r else None


class ModelProvider(Protocol):
    model_id: str

    def next_action(self, ctx: AgentContext) -> ModelAction: ...
