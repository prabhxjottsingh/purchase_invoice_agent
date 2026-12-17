"""Three-way match (invoice vs. purchase order vs. goods receipt) and the variance breakdown.

Deterministic. This is also the `compute_variance` tool the mismatch investigator will use,
so the model never does the arithmetic itself. All amounts are pre-tax, in the PO's unit of measure.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal

from .config import Policy
from .erp import ERP
from .masterdata import MasterData
from .models import Invoice
from .utils import q2

ZERO = Decimal("0.00")


@dataclass
class LineMatch:
    line_no: int
    po_line_no: int | None
    item_code: str | None
    issues: list[str] = field(default_factory=list)   # not_on_po | uom | uom_unknown | price | not_received | over_billed
    invoiced_qty: Decimal = ZERO                      # in the PO's unit of measure
    invoiced_rate: Decimal = ZERO                     # per PO unit
    invoice_uom: str = ""
    po_uom: str = ""
    uom_factor: Decimal | None = None
    po_qty: Decimal = ZERO
    po_rate: Decimal = ZERO
    received_qty: Decimal | None = None               # None for service lines (no receipt expected)
    already_billed: Decimal = ZERO
    price_variance: Decimal = ZERO
    unreceived_variance: Decimal = ZERO
    over_billed_variance: Decimal = ZERO
    not_on_po_amount: Decimal = ZERO

    @property
    def variance(self) -> Decimal:
        return q2(self.price_variance + self.unreceived_variance + self.over_billed_variance + self.not_on_po_amount)


@dataclass
class MatchResult:
    po_no: str
    found: bool
    lines: list[LineMatch]

    @property
    def ok(self) -> bool:
        return self.found and not any(l.issues for l in self.lines)

    @property
    def total_variance(self) -> Decimal:
        return q2(sum((l.variance for l in self.lines), ZERO))

    def summary(self) -> str:
        if not self.found:
            return f"PO {self.po_no} not found for this supplier"
        parts = [f"L{l.line_no}: {', '.join(l.issues)} ({l.variance})" for l in self.lines if l.issues]
        return "; ".join(parts) if parts else "matched"

    def to_dict(self) -> dict:
        return {"po_no": self.po_no, "found": self.found, "ok": self.ok, "total_variance": str(self.total_variance),
                "lines": [{k: (str(v) if isinstance(v, Decimal) else v) for k, v in vars(l).items()} | {"variance": str(l.variance)}
                          for l in self.lines]}


def three_way_match(inv: Invoice, supplier_id: str, md: MasterData, policy: Policy, erp: ERP) -> MatchResult:
    po_lines = [p for p in md.po(inv.po_no or "") if p.supplier_id == supplier_id]
    if not po_lines:
        return MatchResult(inv.po_no or "", False, [])
    by_no = {p.line_no: p for p in po_lines}
    tol = policy.matching.price_tolerance_pct
    allowance = policy.matching.over_billing_allowance_pct

    out: list[LineMatch] = []
    for l in inv.lines:
        p = by_no.get(l.po_line_no) if l.po_line_no else None
        if p is None:
            out.append(LineMatch(l.line_no, l.po_line_no, None, ["not_on_po"], invoice_uom=l.uom, not_on_po_amount=q2(l.amount)))
            continue
        m = LineMatch(l.line_no, p.line_no, p.item_code, invoice_uom=l.uom, po_uom=p.uom, po_qty=p.qty, po_rate=p.rate)
        factor = md.uom_factor(p.item_code, l.uom, p.uom)
        m.uom_factor = factor
        if factor is None:
            m.issues.append("uom_unknown")
            factor = Decimal(1)
        elif l.uom != p.uom:
            m.issues.append("uom")
        m.invoiced_qty = l.qty * factor
        m.invoiced_rate = l.rate / factor

        if p.rate and abs(m.invoiced_rate - p.rate) / p.rate * 100 > tol:
            m.issues.append("price")
            m.price_variance = q2((m.invoiced_rate - p.rate) * m.invoiced_qty)

        item = md.items.get(p.item_code) if p.item_code else None
        if item and item.is_stock_item:
            m.received_qty = md.received_qty(inv.po_no, p.line_no)
            if m.invoiced_qty > m.received_qty:
                m.issues.append("not_received")
                m.unreceived_variance = q2((m.invoiced_qty - m.received_qty) * p.rate)

        m.already_billed = q2(erp.billed_amount(inv.po_no, p.line_no))
        limit = q2(p.amount * (1 + allowance / 100))
        over = q2(m.already_billed + l.amount - limit)
        # only the part not already explained by a price difference or missing receipts (no double counting)
        unexplained_over = q2(max(ZERO, over - m.price_variance - m.unreceived_variance))
        if unexplained_over > 0:
            m.issues.append("over_billed")
            m.over_billed_variance = unexplained_over
        out.append(m)
    return MatchResult(inv.po_no, True, out)
