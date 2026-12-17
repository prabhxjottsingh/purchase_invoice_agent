"""The ERPNext baseline: what `get_default_expense_account` would pick (item -> item group -> company default).

Used as evidence for the coding agent, as a disagreement signal, and to measure what the agent adds.
"""

from __future__ import annotations

from .masterdata import MasterData
from .models import Invoice


def baseline_coding(inv: Invoice, supplier_id: str | None, md: MasterData) -> list[dict]:
    out = []
    for l in inv.lines:
        po_line = md.po_lines.get((inv.po_no, l.po_line_no)) if inv.po_no and l.po_line_no else None
        if po_line and po_line.supplier_id != supplier_id:
            po_line = None
        item_code = po_line.item_code if po_line else None
        ledger = md.default_expense_account(item_code)
        if item_code and md.items[item_code].expense_account:
            source = "item"
        elif item_code and ledger != md.company.default_expense_account:
            source = "item_group"
        else:
            source = "company_default"
        out.append({"line_no": l.line_no, "item_code": item_code, "ledger_id": ledger,
                    "cost_center": po_line.cost_center if po_line else None, "source": source})
    return out
