"""Guardrail engine for coding decisions (HLD §8: M1-M5 and the policy rules P1, P2, P4, P5).

Deterministic. Validates any coding decision, whether the agent proposed it or a person
edited it, and computes Coding Trust. The model only proposes; this decides whether the
proposal can become a draft.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from pydantic import ValidationError

from .agent.schemas import CodingDecision
from .agent.tools import all_history, precedent_share
from .config import Policy
from .masterdata import MasterData
from .models import Invoice
from .prechecks import Finding
from .state import State
from .store import Store

HUMAN_ACTIONS = ("edit", "answer")


@dataclass
class GuardrailResult:
    findings: list[Finding]
    decision: CodingDecision | None
    coding_trust: float
    line_signals: dict[int, dict] = field(default_factory=dict)

    @property
    def route(self) -> State:
        return State.NEEDS_REVIEW if any(f.severity == "review" for f in self.findings) else State.READY_FOR_APPROVAL

    def reason(self) -> str:
        msgs = [f"{f.code}: {f.message}" for f in self.findings if f.severity == "review"]
        return "; ".join(msgs) if msgs else "proposal passed all guardrails"


def _allowed_refs(tool_calls: list[dict]) -> set[str]:
    """Everything a tool actually returned during this run: the only things the agent may cite (M4)."""
    refs = {"capitalization_threshold", "approval_limit", "deferred_expense"}
    for c in tool_calls:
        out, tool = c["output"], c["tool"]
        if tool == "search_coding_history" and isinstance(out, list):
            refs |= {r["hist_id"] for r in out}
        elif tool == "lookup_vendor" and isinstance(out, dict):
            refs.add(out.get("supplier_id", ""))
            refs |= {h["hist_id"] for h in out.get("recent_history", [])}
        elif tool == "list_accounts" and isinstance(out, list):
            refs |= {a["ledger_id"] for a in out}
        elif tool == "get_purchase_order" and isinstance(out, dict):
            refs.add(out.get("po_no", ""))
        elif tool == "get_invoice" and isinstance(out, dict):
            refs |= {b["ledger_id"] for b in out.get("baseline", [])}
    return refs


def validate_coding(inv: Invoice, supplier_id: str | None, payload: dict, *, author: str, tool_calls: list[dict],
                    precheck: list[dict], baseline: list[dict], store: Store, md: MasterData, policy: Policy) -> GuardrailResult:
    F: list[Finding] = []
    human = payload.get("action") in HUMAN_ACTIONS

    # M1 strict schema + every invoice line coded exactly once
    try:
        dec = CodingDecision.model_validate(payload)
    except ValidationError as e:
        F.append(Finding("M1", "review", f"decision doesn't match the schema: {e.errors()[0]['msg']}"))
        return GuardrailResult(F, None, 0.0)
    line_nos = [l.line_no for l in dec.lines]
    if sorted(line_nos) != [l.line_no for l in inv.lines]:
        F.append(Finding("M1", "review", f"decision covers lines {sorted(line_nos)}, invoice has {[l.line_no for l in inv.lines]}"))
        return GuardrailResult(F, dec, 0.0)

    codes = {c["code"] for c in precheck}
    p1_lines = {c["line_no"] for c in precheck if c["code"] == "P1"}
    p2_lines = {c["line_no"] for c in precheck if c["code"] == "P2"}
    base = {b["line_no"]: b for b in baseline}
    allowed = _allowed_refs(tool_calls)
    inv_lines = {l.line_no: l for l in inv.lines}
    signals: dict[int, dict] = {}
    caps: list[float] = []

    if dec.action == "escalate":
        F.append(Finding("ASK", "review", f"agent asked finance: {dec.question.text if dec.question else '(no question text)'}",
                         details={"options": dec.question.options if dec.question else []}))

    for lc in dec.lines:
        n = lc.line_no
        if lc.ledger_id is None:
            if dec.action != "escalate":
                F.append(Finding("M1", "review", f"line {n} has no account", line_no=n))
            signals[n] = {"coding_trust": 0.0, "asked": True}
            continue

        # M2 ledger validity and treatment consistency
        acct = md.accounts.get(lc.ledger_id)
        if acct is None:
            F.append(Finding("M2", "review", f"line {n}: account {lc.ledger_id} doesn't exist", line_no=n))
        elif not acct.postable:
            why = "a group account" if acct.is_group else "frozen" if acct.freeze_account else "disabled"
            F.append(Finding("M2", "review", f"line {n}: account {lc.ledger_id} is {why}; it can't be posted to", line_no=n))
        elif acct.root_type not in ("Expense", "Asset") or acct.account_type in ("Tax", "Payable"):
            F.append(Finding("M2", "review", f"line {n}: {lc.ledger_id} ({acct.root_type}) isn't an expense or asset account", line_no=n))
        else:
            expected = "fixed_asset" if acct.account_type == "Fixed Asset" else "prepaid" if acct.root_type == "Asset" else "expense"
            if lc.treatment != expected:
                F.append(Finding("M2", "review", f"line {n}: treatment '{lc.treatment}' doesn't fit {lc.ledger_id} (expects '{expected}')", line_no=n))

        # M3 cost center
        if not lc.cost_center or not md.is_postable_cost_center(lc.cost_center):
            F.append(Finding("M3", "review", f"line {n}: cost center {lc.cost_center or '(none)'} is missing, a group, or disabled", line_no=n))

        if human:
            signals[n] = {"coding_trust": 1.0, "author": author}
            continue

        # M4 citations: only records a tool returned in this run
        bad = [e.ref for e in lc.evidence if e.ref not in allowed]
        if bad:
            F.append(Finding("M4", "review", f"line {n}: cites {', '.join(bad)}, which no tool returned in this run", line_no=n))

        il = inv_lines[n]
        prec, support = precedent_share(md, store, policy, supplier_id, il.description, lc.ledger_id)
        b = base.get(n)
        real_baseline = bool(b) and b["source"] != "company_default"
        agrees = bool(b) and b["ledger_id"] == lc.ledger_id
        cit_ok = 0.0 if bad else 1.0
        if real_baseline:
            c = 0.4 * prec + 0.2 * agrees + 0.2 * lc.confidence + 0.2 * cit_ok
        else:  # the baseline only fell back to the company default: it carries no opinion, so its weight goes to precedent
            c = 0.6 * prec + 0.2 * lc.confidence + 0.2 * cit_ok
        signals[n] = {"precedent_share": prec, "supporting_history": support[:5], "baseline": b["ledger_id"] if b else None,
                      "baseline_source": b["source"] if b else None, "baseline_agrees": agrees, "model_confidence": lc.confidence,
                      "citations_ok": not bad, "coding_trust": round(c, 3)}

        # policy rules the agent can't settle on its own
        if n in p1_lines:
            F.append(Finding("P1", "review", f"line {n}: capital-goods line above the threshold needs a finance decision (capex vs. expense)", line_no=n))
            caps.append(policy.trust.coding_policy_cap)
        if n in p2_lines:
            hist = {h.hist_id: h for h in all_history(md, store)}
            prepaid_precedent = any(hist[h].treatment == "prepaid" and hist[h].supplier_id == supplier_id for h in support if h in hist)
            if lc.treatment == "prepaid" and prepaid_precedent:
                signals[n]["p2"] = "prepaid treatment confirmed by precedent"
            else:
                F.append(Finding("P2", "review", f"line {n}: service period billed upfront; prepaid treatment needs confirmation", line_no=n))
                caps.append(policy.trust.coding_policy_cap)
        if real_baseline and not agrees and prec == 0:
            F.append(Finding("P4", "review", f"line {n}: agent ({lc.ledger_id}) and ERPNext baseline ({b['ledger_id']}) disagree, no precedent", line_no=n))
            caps.append(policy.trust.coding_policy_cap)

    if not human and "P5" in codes:
        F.append(Finding("P5", "review", "first invoice from this supplier: the proposed coding needs a person to confirm it"))
        caps.append(policy.trust.coding_policy_cap)
    if any(f.code in ("M1", "M2", "M3", "M4") for f in F):
        caps.append(0.3)

    trust = min((s["coding_trust"] for s in signals.values()), default=0.0)
    if caps:
        trust = min(trust, min(caps))
    return GuardrailResult(F, dec, round(trust, 3), signals)
