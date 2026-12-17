"""Coding stage: run the agent (or apply a person's decision), validate it, score it, route it."""

from __future__ import annotations

from .agent.loop import run_coding_agent
from .config import Policy
from .guardrails import GuardrailResult, validate_coding
from .masterdata import MasterData
from .models import Invoice
from .providers.base import ModelProvider
from .state import State, transition
from .store import Store
from .trust import extraction_trust_from_crosschecks, invoice_trust


def score_and_store(store: Store, policy: Policy, invoice_id: str, decision_id: int, gr: GuardrailResult) -> dict:
    precheck = store.get_checks(invoice_id, "precheck")
    e, caps = extraction_trust_from_crosschecks(precheck, policy)
    t = invoice_trust(e, gr.coding_trust, 1.0, caps, policy)
    store.add_trust(invoice_id, decision_id, t)
    return t


def validate_for(store: Store, md: MasterData, policy: Policy, invoice_id: str, payload: dict, author: str,
                 tool_calls: list[dict]) -> GuardrailResult:
    rec = store.get_invoice(invoice_id)
    return validate_coding(Invoice.model_validate(rec["data"]), rec["supplier_id"], payload, author=author, tool_calls=tool_calls,
                           precheck=store.get_checks(invoice_id, "precheck"), baseline=store.get_baseline(invoice_id),
                           store=store, md=md, policy=policy)


def run_coding_stage(store: Store, md: MasterData, policy: Policy, model: ModelProvider, invoice_id: str, actor: str) -> tuple[State, str]:
    """PRECHECKED -> AGENT_RUNNING -> READY_FOR_APPROVAL | NEEDS_REVIEW."""
    transition(store, invoice_id, State.AGENT_RUNNING, actor, "coding agent started", model_id=model.model_id)
    out = run_coding_agent(invoice_id, store, md, policy, model)
    rec = store.get_invoice(invoice_id)
    if out.status == "completed":
        payload = out.payload
    else:  # the agent couldn't finish: escalate with a plain request, never guess
        n_lines = [l["line_no"] for l in rec["data"]["lines"]]
        payload = {"action": "escalate", "model_id": model.model_id, "agent_run_id": out.run_id,
                   "lines": [{"line_no": n, "ledger_id": None, "cost_center": None, "treatment": "expense", "confidence": 0.0,
                              "evidence": [], "reasoning": "", "options": []} for n in n_lines],
                   "question": {"text": f"The coding agent stopped ({out.status}: {out.error}). Please code this invoice.",
                                "options": [], "lines": n_lines, "blocking_reason": out.status}}

    gr = validate_for(store, md, policy, invoice_id, payload, "agent", store.tool_calls(out.run_id))
    with store.tx():
        dec = store.add_decision(invoice_id, "agent", payload.get("action", "propose"), payload)
        store.replace_checks(invoice_id, [f.to_dict() for f in gr.findings], stage="guardrail")
        store.append_event("guardrails_run", {"decision_id": dec["id"], "findings": [f.to_dict() for f in gr.findings],
                                              "line_signals": gr.line_signals, "coding_trust": gr.coding_trust},
                           actor="system", invoice_id=invoice_id)
        t = score_and_store(store, policy, invoice_id, dec["id"], gr)
        route = gr.route
        reason = (f"proposal valid; Invoice Trust {t['invoice_trust']:.0%} ({t['tier']})" if route == State.READY_FOR_APPROVAL
                  else gr.reason())
        transition(store, invoice_id, route, actor, reason, tier=t["tier"], invoice_trust=t["invoice_trust"])
    return route, reason
