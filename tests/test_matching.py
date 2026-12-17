"""Three-way match variances (pre-tax, PO units) for each mismatch scenario in the dataset."""

from dataclasses import replace
from datetime import date
from decimal import Decimal

import pytest

from purchase_invoice_agent.invoices import load_invoices
from purchase_invoice_agent.matching import three_way_match
from purchase_invoice_agent.models import Receipt


@pytest.fixture(scope="module")
def invoices(data_dir):
    inv, _ = load_invoices(data_dir / "invoices")
    return {i.invoice_id: i for i in inv}


def match(iid, invoices, md, policy, erp):
    inv = invoices[iid]
    sup = md.find_supplier(inv.supplier_tax_id, inv.supplier_name)
    return three_way_match(inv, sup.supplier_id, md, policy, erp)


@pytest.mark.parametrize("iid,issues,variance", [
    ("INV-0010", {1: ["price"]}, "4000.00"),                                   # 200 x (270 - 250)
    ("INV-0019", {1: ["not_received"], 2: ["not_on_po"]}, "18500.00"),         # 20 x 800 unreceived + 2,500 freight
    ("INV-0020", {1: ["price"]}, "2400.00"),                                   # 40 x (1,060 - 1,000)
    ("INV-0021", {1: ["uom"]}, "0.00"),                                        # 50 boxes of 10 = 500 units at 22
    ("INV-0022", {1: ["over_billed"]}, "18000.00"),                            # PO line already billed by SWM/0412
    ("INV-0023", {1: ["price"]}, "4500.00"),                                   # 100 x (495 - 450)
    ("INV-0030", {}, "0.00"),                                                  # clean
])
def test_variances(iid, issues, variance, invoices, md, policy, erp):
    m = match(iid, invoices, md, policy, erp)
    assert m.found
    assert {l.line_no: l.issues for l in m.lines if l.issues} == issues
    assert m.total_variance == Decimal(variance)
    assert m.ok == (not issues)


def test_uom_conversion_is_applied(invoices, md, policy, erp):
    line = match("INV-0021", invoices, md, policy, erp).lines[0]
    assert (line.uom_factor, line.invoiced_qty, line.invoiced_rate) == (Decimal(10), Decimal(500), Decimal(22))


def test_receipt_arrival_clears_the_quantity_variance(invoices, md, policy, erp):
    """When the remaining 20 chairs are received, only the freight line is left to explain."""
    extra = Receipt(receipt_no="GRN-0450", po_no="PO-0088", po_line_no=1, receipt_date=date(2026, 12, 18),
                    accepted_qty=Decimal(20), rejected_qty=Decimal(0), uom="Nos")
    md2 = replace(md, receipts=md.receipts + [extra])
    m = match("INV-0019", invoices, md2, policy, erp)
    assert {l.line_no: l.issues for l in m.lines if l.issues} == {2: ["not_on_po"]}
    assert m.total_variance == Decimal("2500.00")


def test_billing_against_a_po_counts_new_postings(invoices, md, policy, erp):
    """billed_amt grows as invoices are posted against the PO line (ERPNext semantics)."""
    from purchase_invoice_agent.erp import PIItem, PITax, PurchaseInvoiceDraft
    d = PurchaseInvoiceDraft(supplier="SUP-014", bill_no="ALS-X", bill_date=date(2026, 12, 1), posting_date=date(2026, 12, 17),
                             currency="INR", items=[PIItem(description="tips", qty=Decimal(20), uom="Nos", rate=Decimal(1200),
                                                           amount=Decimal(24000), expense_account="LAB-CONSUMABLES", cost_center="LAB",
                                                           po_no="PO-0099", po_line_no=1)],
                             taxes=[PITax(account_head="INPUT-GST", rate=Decimal(12), tax_amount=Decimal(2880))],
                             net_total=Decimal(24000), total_taxes_and_charges=Decimal(2880), grand_total=Decimal(26880))
    erp.submit_purchase_invoice(d, "k-tips")
    assert erp.billed_amount("PO-0099", 1) == Decimal(24000)
    m = match("INV-0030", invoices, md, policy, erp)   # the same tips billed again
    assert m.lines[0].issues == ["over_billed"] and m.lines[0].variance == Decimal("24000.00")
