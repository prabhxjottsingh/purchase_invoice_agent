"""The agent loop: ask the model what to do, run read-only tools, stop at a terminal answer or the step budget (M6)."""

from __future__ import annotations

from dataclasses import dataclass

from ..config import Policy
from ..masterdata import MasterData
from ..providers.base import AgentContext, ModelProvider, ToolResult
from ..store import Store
from .tools import TERMINAL_TOOLS, CodingTools, ToolError


@dataclass(frozen=True)
class AgentOutcome:
    status: str               # completed | budget_exhausted | model_error | invalid_output
    payload: dict | None
    run_id: int
    steps: int
    error: str | None = None


def run_coding_agent(invoice_id: str, store: Store, md: MasterData, policy: Policy, model: ModelProvider) -> AgentOutcome:
    rec = store.get_invoice(invoice_id)
    ctx = AgentContext(invoice_id=invoice_id, supplier_id=rec["supplier_id"])
    tools = CodingTools(store, md, policy)
    run_id = store.start_agent_run(invoice_id, "coding", model.model_id)
    budget = policy.coding.step_budget
    steps = 0

    def finish(status: str, payload: dict | None = None, error: str | None = None) -> AgentOutcome:
        store.finish_agent_run(run_id, status, steps)
        return AgentOutcome(status, payload, run_id, steps, error)

    while True:
        try:
            action = model.next_action(ctx)
        except Exception as e:  # a model failure is an escalation, never a crash
            return finish("model_error", error=f"{type(e).__name__}: {e}")

        if action.kind == "final":
            if action.tool not in TERMINAL_TOOLS:
                return finish("invalid_output", error=f"model ended with unknown tool {action.tool}")
            payload = dict(action.args, model_id=model.model_id, agent_run_id=run_id)
            store.add_tool_call(run_id, steps + 1, action.tool, {}, payload)
            return finish("completed", payload)

        if steps >= budget:
            return finish("budget_exhausted", error=f"more than {budget} tool calls")
        steps += 1
        try:
            out, err = tools.call(action.tool, action.args), None
        except (ToolError, TypeError) as e:
            out, err = None, str(e)
        store.add_tool_call(run_id, steps, action.tool, action.args, out if err is None else {"error": err})
        ctx.results.append(ToolResult(action.tool, action.args, out, err))
