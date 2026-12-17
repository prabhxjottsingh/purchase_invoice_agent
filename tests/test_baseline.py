"""The ERPNext baseline coder reproduces the answer key's baseline column exactly."""

import csv

from purchase_invoice_agent.baseline import baseline_coding
from purchase_invoice_agent.invoices import load_invoices


def test_baseline_matches_answer_key(data_dir, md):
    invoices, _ = load_invoices(data_dir / "invoices")
    with (data_dir / "labels" / "expected_lines.csv").open(encoding="utf-8") as f:
        key = {(r["invoice_id"], int(r["line_no"])): r for r in csv.DictReader(f)}
    right = 0
    for inv in invoices:
        sup = md.find_supplier(inv.supplier_tax_id, inv.supplier_name)
        for b in baseline_coding(inv, sup.supplier_id if sup else None, md):
            k = key[(inv.invoice_id, b["line_no"])]
            assert b["ledger_id"] == k["baseline_ledger"], (inv.invoice_id, b)
            right += b["ledger_id"] == k["expected_ledger"]
    assert right == 7   # of 38 lines: only itemised PO lines


def test_baseline_sources(data_dir, md):
    invoices, _ = load_invoices(data_dir / "invoices")
    inv = {i.invoice_id: i for i in invoices}
    assert [b["source"] for b in baseline_coding(inv["INV-0021"], "SUP-010", md)] == ["item"]          # PKG-CARTON item default
    assert [b["source"] for b in baseline_coding(inv["INV-0030"], "SUP-014", md)] == ["item_group"] * 2
    assert [b["source"] for b in baseline_coding(inv["INV-0001"], "SUP-001", md)] == ["company_default"]
    assert baseline_coding(inv["INV-0019"], "SUP-007", md)[0]["cost_center"] == "ADMIN"                # from the PO line
