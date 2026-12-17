"""Posting service: the only code that calls erp.submit_purchase_invoice() (HLD W5 and posting retry R1-R4).

1. Refuse unless the invoice is APPROVED (or a retry of POST_FAILED / an interrupted POSTING),
   and a valid approval matches the current decision and invoice content (W2).
2. R1: record state POSTING with the idempotency key *before* calling the ERP.
3. R3: always look the key up in the ERP first, so a retry after a timeout reconciles instead of re-submitting.
4. Submit; on timeout or error -> POST_FAILED (R2), safe to retry. On success -> POSTED.
Posting an invoice that is already POSTED is a logged no-op.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from .config import Policy
from .erp import ERP, ERPDocument, ERPError, ERPTimeout, PIItem, PITax, PurchaseInvoiceDraft
from .masterdata import MasterData
from .models import Invoice
from .state import State, transition
from .store import Store
from .utils import idempotency_key, q2


class NotPostable(Exception):
    pass


@dataclass(frozen=True)
class PostResult:
    invoice_id: str
    status: str               # posted | reconciled | already_posted | failed
    pi_number: str | None = None
    error: str | None = None


def build_draft(inv: Invoice, supplier_id: str, decision: dict, md: MasterData, policy: Policy) -> PurchaseInvoiceDraft:
    """Amounts come from the invoice record; only accounts / cost centers come from the decision (M5)."""
    coding = {int(l["line_no"]): l for l in decision["payload"]["lines"]}
    missing = [l.line_no for l in inv.lines if l.line_no not in coding]
    if missing:
        raise NotPostable(f"decision has no coding for line(s) {missing}")
    items = [PIItem(item_code=None, description=l.description, qty=l.qty, uom=l.uom, rate=l.rate, amount=l.amount,
                    expense_account=coding[l.line_no]["ledger_id"], cost_center=coding[l.line_no]["cost_center"],
                    po_no=inv.po_no if l.po_line_no else None, po_line_no=l.po_line_no) for l in inv.lines]
    rates = {l.tax_rate for l in inv.lines}
    taxes = [PITax(account_head=md.company.input_tax_account, rate=Decimal(rates.pop()) if len(rates) == 1 else Decimal(0),
                   tax_amount=q2(inv.tax_total))] if inv.tax_total else []
    return PurchaseInvoiceDraft(
        supplier=supplier_id, bill_no=inv.bill_no, bill_date=inv.bill_date, posting_date=inv.posting_date or policy.as_of_date,
        due_date=inv.due_date, currency=inv.currency, items=items, taxes=taxes, net_total=q2(inv.subtotal),
        total_taxes_and_charges=q2(inv.tax_total), grand_total=q2(inv.grand_total), remarks=f"invoice {inv.invoice_id}")


class PostingService:
    def __init__(self, store: Store, erp: ERP, md: MasterData, policy: Policy):
        self.store, self.erp, self.md, self.policy = store, erp, md, policy

    def post(self, invoice_id: str, actor: str = "system") -> PostResult:
        rec = self.store.get_invoice(invoice_id)
        if rec is None:
            raise KeyError(invoice_id)
        state = State(rec["state"])

        if state == State.POSTED:
            posting = self.store.get_posting(invoice_id)
            self.store.append_event("post_noop", {"reason": "already posted", "pi_number": posting and posting["pi_number"]},
                                    actor=actor, invoice_id=invoice_id)
            return PostResult(invoice_id, "already_posted", posting and posting["pi_number"])
        if state not in (State.APPROVED, State.POST_FAILED, State.POSTING):
            raise NotPostable(f"{invoice_id} is {state.value}; only APPROVED invoices can be posted")

        approval = self.store.valid_approval(invoice_id)
        if approval is None:
            raise NotPostable(f"{invoice_id} has no approval matching its current decision and content (W2)")
        if not rec["supplier_id"]:
            raise NotPostable(f"{invoice_id} has no resolved supplier")

        inv = Invoice.model_validate(rec["data"])
        decision = self.store.latest_decision(invoice_id)
        key = idempotency_key(self.md.company.name, rec["supplier_id"], inv.bill_no)

        # R1: record intent before the external call
        if state != State.POSTING:
            transition(self.store, invoice_id, State.POSTING, actor, "posting started", idempotency_key=key,
                       approval_id=approval["id"], decision_hash=approval["decision_hash"])
        self.store.upsert_posting(invoice_id, key, "posting", attempt=True)

        # R3: reconcile first
        existing = self.erp.get_by_key(key)
        if existing is not None:
            return self._done(invoice_id, key, existing, actor, reconciled=True)

        draft = build_draft(inv, rec["supplier_id"], decision, self.md, self.policy)
        try:
            doc = self.erp.submit_purchase_invoice(draft, key)
        except ERPTimeout as e:
            return self._failed(invoice_id, key, f"timeout: {e}", actor)
        except ERPError as e:
            return self._failed(invoice_id, key, f"error: {e}", actor)
        return self._done(invoice_id, key, doc, actor, reconciled=False)

    def _done(self, invoice_id: str, key: str, doc: ERPDocument, actor: str, reconciled: bool) -> PostResult:
        gl = [g.model_dump(mode="json") for g in doc.gl_entries]
        with self.store.tx():
            self.store.upsert_posting(invoice_id, key, "posted", pi_number=doc.name, gl=gl)
            transition(self.store, invoice_id, State.POSTED, actor,
                       "found existing ERP document for this key (no second submit)" if reconciled else "submitted to ERP",
                       pi_number=doc.name, idempotency_key=key, reconciled=reconciled)
            self._learn(invoice_id)
        return PostResult(invoice_id, "reconciled" if reconciled else "posted", doc.name)

    def _learn(self, invoice_id: str) -> None:
        """Learning loop: approved, posted coding becomes precedent for the next invoice (human-confirmed labels only)."""
        rec = self.store.get_invoice(invoice_id)
        dec = self.store.latest_decision(invoice_id)
        approval = self.store.valid_approval(invoice_id)
        if not (rec and dec and approval and rec["supplier_id"]):
            return
        inv = rec["data"]
        coding = {l["line_no"]: l for l in dec["payload"]["lines"]}
        rows = [{"hist_id": f"LRN-{invoice_id}-{l['line_no']}", "supplier_id": rec["supplier_id"], "bill_date": inv["bill_date"],
                 "description": l["description"], "amount": l["amount"], "ledger_id": coding[l["line_no"]]["ledger_id"],
                 "cost_center": coding[l["line_no"]]["cost_center"], "treatment": coding[l["line_no"]]["treatment"],
                 "approved_by": approval["user"], "source_invoice": invoice_id} for l in inv["lines"]]
        self.store.add_learned(rows)
        self.store.append_event("coding_learned", {"rows": [r["hist_id"] for r in rows], "approved_by": approval["user"]},
                                actor="system", invoice_id=invoice_id)

    def _failed(self, invoice_id: str, key: str, error: str, actor: str) -> PostResult:
        with self.store.tx():
            self.store.upsert_posting(invoice_id, key, "failed", error=error)
            transition(self.store, invoice_id, State.POST_FAILED, actor, "ERP call failed; safe to retry", error=error, idempotency_key=key)
        return PostResult(invoice_id, "failed", error=error)
