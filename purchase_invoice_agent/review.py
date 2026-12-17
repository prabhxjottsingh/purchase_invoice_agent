"""Human review: approve, edit, answer, reject (HLD W2-W4, P3).

- Every human change creates a new decision version and is re-validated by the same guardrails
  (people can't post to a frozen account either). Editing needs a reason.
- An approval is bound to one decision version and the invoice content; any later edit invalidates it.
- Segregation of duties: you can't approve a decision version you authored.
- Above the approval limit (P3) only a senior approver can approve.
"""

from __future__ import annotations

import copy

from .coding import score_and_store, validate_for
from .config import Policy
from .masterdata import MasterData
from .state import State, transition
from .store import Store

FINANCE_ROLES = {"ap_clerk", "finance_approver", "senior_approver"}


class ReviewError(Exception):
    pass


class ReviewService:
    def __init__(self, store: Store, md: MasterData, policy: Policy):
        self.store, self.md, self.policy = store, md, policy

    # ---------------------------------------------------------------- helpers
    def _user(self, user: str, roles: set[str]):
        u = self.md.users.get(user)
        if u is None:
            raise ReviewError(f"unknown user {user}")
        if not (u.roles & roles):
            raise ReviewError(f"{user} needs one of the roles {sorted(roles)} (has {sorted(u.roles)})")
        return u

    def _state(self, invoice_id: str) -> State:
        rec = self.store.get_invoice(invoice_id)
        if rec is None:
            raise ReviewError(f"no invoice {invoice_id}")
        return State(rec["state"])

    def _treatment_for(self, ledger_id: str) -> str:
        a = self.md.accounts.get(ledger_id)
        if a and a.account_type == "Fixed Asset":
            return "fixed_asset"
        if a and a.root_type == "Asset":
            return "prepaid"
        return "expense"

    # ---------------------------------------------------------------- approve / reject
    def approve(self, invoice_id: str, user: str) -> dict:
        state = self._state(invoice_id)
        if state != State.READY_FOR_APPROVAL:
            raise ReviewError(f"{invoice_id} is {state.value}; only READY_FOR_APPROVAL can be approved")
        p3 = any(c["code"] == "P3" for c in self.store.get_checks(invoice_id, "precheck"))
        role = self.policy.approval.senior_approver_role if p3 else self.policy.approval.approver_role
        u = self._user(user, {role})
        dec = self.store.latest_decision(invoice_id)
        if dec is None or any(l.get("ledger_id") is None for l in dec["payload"]["lines"]):
            raise ReviewError(f"{invoice_id} has lines without an account")
        if dec["author"] == user:
            raise ReviewError(f"segregation of duties: {user} authored decision v{dec['version']} and can't approve it")
        with self.store.tx():
            approval_id = self.store.add_approval(invoice_id, dec["id"], dec["decision_hash"], u.user, role)
            transition(self.store, invoice_id, State.APPROVED, user, f"approved by {user} ({role})",
                       approval_id=approval_id, decision_version=dec["version"])
        return {"approval_id": approval_id, "role": role, "decision_version": dec["version"]}

    def reject(self, invoice_id: str, user: str, reason: str) -> None:
        if not reason:
            raise ReviewError("a reason is required to reject")
        self._user(user, {"finance_approver", "senior_approver"})
        state = self._state(invoice_id)
        if state not in (State.NEEDS_REVIEW, State.READY_FOR_APPROVAL, State.BLOCKED, State.AWAITING_RECEIPT):
            raise ReviewError(f"{invoice_id} is {state.value}; it can't be rejected from here")
        with self.store.tx():
            self.store.add_review_action(invoice_id, None, user, "reject", None, reason)
            transition(self.store, invoice_id, State.REJECTED, user, f"rejected by {user}: {reason}")

    # ---------------------------------------------------------------- edit / answer
    def edit(self, invoice_id: str, user: str, line_no: int, reason: str, ledger_id: str | None = None,
             cost_center: str | None = None, treatment: str | None = None) -> dict:
        if not reason:
            raise ReviewError("a reason is required for an edit (W4)")
        change = {k: v for k, v in {"ledger_id": ledger_id, "cost_center": cost_center, "treatment": treatment}.items() if v}
        if not change:
            raise ReviewError("nothing to change: give --ledger, --cc or --treatment")
        return self._human_decision(invoice_id, user, "edit", {line_no: change}, reason)

    def answer(self, invoice_id: str, user: str, ledger_id: str, cost_center: str | None = None, treatment: str | None = None,
               lines: list[int] | None = None, reason: str = "") -> dict:
        dec = self.store.latest_decision(invoice_id)
        if dec is None:
            raise ReviewError(f"{invoice_id} has no decision to answer")
        q = dec["payload"].get("question") or {}
        target = lines or q.get("lines") or [l["line_no"] for l in dec["payload"]["lines"] if l.get("ledger_id") is None]
        if not target:
            raise ReviewError(f"{invoice_id} has no open question; use edit instead")
        change = {"ledger_id": ledger_id} | ({"cost_center": cost_center} if cost_center else {}) | ({"treatment": treatment} if treatment else {})
        return self._human_decision(invoice_id, user, "answer", {n: dict(change) for n in target},
                                    reason or f"answer to: {q.get('text', 'agent question')}")

    def _human_decision(self, invoice_id: str, user: str, action: str, changes: dict[int, dict], reason: str) -> dict:
        self._user(user, FINANCE_ROLES)
        state = self._state(invoice_id)
        if state not in (State.NEEDS_REVIEW, State.READY_FOR_APPROVAL, State.APPROVED):
            raise ReviewError(f"{invoice_id} is {state.value}; coding can only be changed in review, ready or approved states")
        prev = self.store.latest_decision(invoice_id)
        rec = self.store.get_invoice(invoice_id)
        if prev:
            lines = copy.deepcopy(prev["payload"]["lines"])
        else:
            lines = [{"line_no": l["line_no"], "ledger_id": None, "cost_center": None, "treatment": "expense", "confidence": 0.0,
                      "evidence": [], "reasoning": "", "options": []} for l in rec["data"]["lines"]]
        by_no = {l["line_no"]: l for l in lines}
        diff = {}
        for n, ch in changes.items():
            if n not in by_no:
                raise ReviewError(f"{invoice_id} has no line {n}")
            before = {k: by_no[n].get(k) for k in ("ledger_id", "cost_center", "treatment")}
            line = by_no[n]
            line.update(ch)
            if "ledger_id" in ch and "treatment" not in ch:
                line["treatment"] = self._treatment_for(ch["ledger_id"])
            if not line.get("cost_center"):
                line["cost_center"] = self.policy.coding.default_cost_center
            line.update({"confidence": 1.0, "options": [], "reasoning": reason,
                         "evidence": [{"type": "master", "ref": line["ledger_id"] or "", "why": f"set by {user}: {reason}"}]})
            diff[str(n)] = {"before": before, "after": {k: line.get(k) for k in ("ledger_id", "cost_center", "treatment")}}
        payload = {"action": action, "lines": lines, "question": None, "model_id": None, "agent_run_id": None}
        gr = validate_for(self.store, self.md, self.policy, invoice_id, payload, user, [])

        with self.store.tx():
            if state == State.APPROVED:
                transition(self.store, invoice_id, State.NEEDS_REVIEW, user, f"{action} by {user} after approval: approval no longer valid")
                state = State.NEEDS_REVIEW
            dec = self.store.add_decision(invoice_id, user, action, payload)
            self.store.add_review_action(invoice_id, dec["id"], user, action, diff, reason)
            self.store.replace_checks(invoice_id, [f.to_dict() for f in gr.findings], stage="guardrail")
            t = score_and_store(self.store, self.policy, invoice_id, dec["id"], gr)
            if gr.route == State.READY_FOR_APPROVAL and state == State.NEEDS_REVIEW:
                transition(self.store, invoice_id, State.READY_FOR_APPROVAL, user,
                           f"re-validated after {action} by {user}; Invoice Trust {t['invoice_trust']:.0%} ({t['tier']})")
                state = State.READY_FOR_APPROVAL
            elif gr.route == State.NEEDS_REVIEW and state == State.READY_FOR_APPROVAL:
                transition(self.store, invoice_id, State.NEEDS_REVIEW, user, gr.reason())
                state = State.NEEDS_REVIEW
        return {"decision_version": dec["version"], "state": state.value, "findings": [f.code for f in gr.findings], "tier": t["tier"]}
