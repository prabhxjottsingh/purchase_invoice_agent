"""Deterministic pre-checks (HLD §8): gates G1-G7, cross-checks X1-X5, and the policy flags P1-P3, P5.

Each finding has a severity that decides the route:
  duplicate   -> DUPLICATE       (G4)
  block       -> BLOCKED         (G3, G5, G7)
  review      -> NEEDS_REVIEW    (G2, G4b, X4)
  investigate -> INVESTIGATING   (G6: three-way match failed)
  trust       -> no route change; caps Extraction Trust in the trust score (X1-X5)
  policy      -> no route change; the coding agent and trust scorer use it (P1-P3, P5)
Priority when several apply: duplicate > block > review > investigate.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import timedelta

from .config import Policy
from .erp import ERP
from .masterdata import MasterData
from .matching import MatchResult, three_way_match
from .models import Invoice, Supplier
from .state import State
from .store import Store
from .utils import inr, norm_bill_no, q2

ROUTE_PRIORITY = [("duplicate", State.DUPLICATE), ("block", State.BLOCKED), ("review", State.NEEDS_REVIEW),
                  ("investigate", State.INVESTIGATING)]


@dataclass
class Finding:
    code: str
    severity: str
    message: str
    line_no: int | None = None
    details: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {"code": self.code, "severity": self.severity, "message": self.message, "line_no": self.line_no, "details": self.details}


@dataclass
class PrecheckResult:
    supplier: Supplier | None
    findings: list[Finding]
    match: MatchResult | None

    @property
    def route(self) -> State:
        severities = {f.severity for f in self.findings}
        for sev, state in ROUTE_PRIORITY:
            if sev in severities:
                return state
        return State.PRECHECKED

    @property
    def codes(self) -> list[str]:
        return sorted({f.code for f in self.findings})

    def reason(self) -> str:
        route_sev = next((sev for sev, st in ROUTE_PRIORITY if st == self.route), None)
        msgs = [f"{f.code}: {f.message}" for f in self.findings if f.severity == route_sev]
        return "; ".join(msgs) if msgs else "all pre-checks passed"


def months_inclusive(start, end) -> int:
    return (end.year - start.year) * 12 + end.month - start.month + 1


def run_prechecks(inv: Invoice, invoice_id: str, store: Store, md: MasterData, policy: Policy, erp: ERP) -> PrecheckResult:
    F: list[Finding] = []
    as_of = policy.as_of_date

    # G2 / X1 arithmetic (structured feed: gate; the PDF path re-checks extracted values as X1)
    bad_lines = [l.line_no for l in inv.lines if q2(l.qty * l.rate) != q2(l.amount)]
    if bad_lines or inv.computed_subtotal != q2(inv.subtotal) or inv.computed_tax_total != q2(inv.tax_total) \
            or q2(inv.subtotal + inv.tax_total) != q2(inv.grand_total):
        msg = (f"lines {inv.computed_subtotal} + tax {inv.computed_tax_total} = {q2(inv.computed_subtotal + inv.computed_tax_total)}, "
               f"invoice says {inv.grand_total}")
        details = {"computed_total": str(q2(inv.computed_subtotal + inv.computed_tax_total)), "printed_total": str(inv.grand_total),
                   "bad_lines": bad_lines}
        F.append(Finding("G2", "review", f"totals don't add up ({msg})", details=details))
        F.append(Finding("X1", "trust", "arithmetic cross-check failed", details=details))

    # X5 date sanity
    if inv.bill_date > as_of:
        F.append(Finding("X5", "trust", f"bill date {inv.bill_date} is in the future"))
    elif inv.bill_date < as_of - timedelta(days=365):
        F.append(Finding("X5", "trust", f"bill date {inv.bill_date} is more than 12 months old"))

    # G5 posting period
    posting_date = inv.posting_date or as_of
    if policy.is_period_closed(posting_date):
        F.append(Finding("G5", "block", f"posting date {posting_date} is in a closed accounting period", details={"posting_date": str(posting_date)}))

    # G3 supplier resolution and status
    sup = md.find_supplier(inv.supplier_tax_id, inv.supplier_name)
    if sup is None:
        F.append(Finding("G3", "block", f"supplier '{inv.supplier_name}' (GSTIN {inv.supplier_tax_id or '-'}) is not in the supplier master"))
        return PrecheckResult(None, F, None)
    if sup.disabled:
        F.append(Finding("G3", "block", f"supplier {sup.supplier_id} is disabled"))
    if sup.blocks_invoices(as_of):
        F.append(Finding("G3", "block", f"supplier {sup.supplier_id} is on hold for invoices until {sup.release_date}",
                         details={"hold_type": sup.hold_type, "release_date": str(sup.release_date)}))
    if sup.default_currency != inv.currency:
        F.append(Finding("G3", "block", f"invoice currency {inv.currency} differs from supplier currency {sup.default_currency}"))

    # X2 bank details, X3 tax rates
    if inv.bank_account and inv.bank_account != sup.bank_account:
        F.append(Finding("X2", "trust", "bank account on the invoice differs from the supplier master (verify with the supplier)",
                         details={"invoice": inv.bank_account, "master": sup.bank_account}))
    allowed = md.allowed_tax_rates(sup.supplier_id)
    for l in inv.lines:
        if l.tax_rate not in allowed:
            F.append(Finding("X3", "trust", f"GST {l.tax_rate}% not allowed by template {sup.tax_template} ({sorted(allowed)})", line_no=l.line_no))

    # G4 hard duplicate (already in the ERP, or another live invoice here), G4b soft duplicate
    erp_dups = erp.find_by_supplier_bill(sup.supplier_id, inv.bill_no)
    local_dups = store.find_by_supplier_bill(sup.supplier_id, norm_bill_no(inv.bill_no), exclude=invoice_id)
    if erp_dups:
        F.append(Finding("G4", "duplicate", f"invoice {inv.bill_no} is already posted as {erp_dups[0].name}", details={"pinv": erp_dups[0].name}))
    elif local_dups:
        F.append(Finding("G4", "duplicate", f"same supplier and invoice number as {local_dups[0]['id']}", details={"invoice": local_dups[0]["id"]}))
    else:
        window = timedelta(days=policy.duplicates.soft_window_days)
        for d in erp.find_by_supplier(sup.supplier_id):
            if q2(d.grand_total) == q2(inv.grand_total) and abs(d.bill_date - inv.bill_date) <= window:
                F.append(Finding("G4b", "review", f"possible duplicate of {d.name} ({d.bill_no}, same total {d.grand_total}, "
                                                  f"{abs((d.bill_date - inv.bill_date).days)} days apart)", details={"pinv": d.name}))

    # G7 PO required, X4 PO reference, G6 three-way match
    match = None
    if not inv.po_no:
        if policy.buying.po_required and not sup.allow_invoice_without_po:
            F.append(Finding("G7", "block", f"a purchase order is required for {sup.supplier_id} and the invoice has none"))
    else:
        match = three_way_match(inv, sup.supplier_id, md, policy, erp)
        if not match.found:
            F.append(Finding("X4", "review", f"PO {inv.po_no} not found for supplier {sup.supplier_id}"))
        elif not match.ok:
            F.append(Finding("G6", "investigate", f"three-way match failed: {match.summary()}",
                             details={"total_variance": str(match.total_variance)}))

    # policy flags for the coding stage
    chapters = {f"{c:02d}" for c in policy.coding.capex_hsn_chapters}
    for l in inv.lines:
        if not l.is_service and (l.hsn_sac or "")[:2] in chapters and l.amount >= policy.coding.capitalization_threshold:
            F.append(Finding("P1", "policy", f"line {l.line_no}: capital-goods HSN {l.hsn_sac} at {inr(l.amount)} is above the "
                                             f"capitalization threshold {inr(policy.coding.capitalization_threshold)}", line_no=l.line_no))
        if l.service_start and l.service_end and l.service_start >= inv.bill_date \
                and months_inclusive(l.service_start, l.service_end) >= policy.coding.deferred_expense_min_months:
            F.append(Finding("P2", "policy", f"line {l.line_no}: {months_inclusive(l.service_start, l.service_end)}-month service period "
                                             f"billed upfront (prepaid / deferred expense)", line_no=l.line_no,
                             details={"service_start": str(l.service_start), "service_end": str(l.service_end)}))
    if inv.grand_total > policy.approval.approval_limit:
        F.append(Finding("P3", "policy", f"grand total {inr(inv.grand_total)} is above the approval limit {inr(policy.approval.approval_limit)}: "
                                         f"needs {policy.approval.senior_approver_role}"))
    if not md.history_for(sup.supplier_id) and not any(r["supplier_id"] == sup.supplier_id for r in store.learned_history()):
        F.append(Finding("P5", "policy", f"no coding history for {sup.supplier_id}: first invoice from this supplier"))

    return PrecheckResult(sup, F, match)
