from datetime import date
from decimal import Decimal

import pytest

from purchase_invoice_agent.erp import ERPTimeout, ERPValidationError, PIItem, PITax, PurchaseInvoiceDraft


def draft(supplier="SUP-001", bill_no="NCS/2026/1105", account="IT-CLOUD", cc="ENG", net="84000.00", tax="15120.00"):
    net, tax = Decimal(net), Decimal(tax)
    return PurchaseInvoiceDraft(
        supplier=supplier, bill_no=bill_no, bill_date=date(2026, 12, 1), posting_date=date(2026, 12, 17), currency="INR",
        items=[PIItem(description="Cloud hosting", qty=Decimal(1), uom="Nos", rate=net, amount=net, expense_account=account, cost_center=cc)],
        taxes=[PITax(account_head="INPUT-GST", rate=Decimal(18), tax_amount=tax)],
        net_total=net, total_taxes_and_charges=tax, grand_total=net + tax)


def test_seeded_with_already_posted_invoices(erp):
    assert erp.count() == 5
    assert [d.name for d in erp.find_by_supplier_bill("SUP-001", "NCS-2026-1021")] == ["PINV-2026-00981"]


def test_submit_creates_balanced_gl_entries(erp):
    doc = erp.submit_purchase_invoice(draft(), "k1")
    assert doc.docstatus == 1 and doc.name == "PINV-2026-01041"   # continues after the highest seeded number
    gl = {(g.account, g.debit, g.credit) for g in doc.gl_entries}
    assert gl == {("IT-CLOUD", Decimal("84000.00"), Decimal("0.00")), ("INPUT-GST", Decimal("15120.00"), Decimal("0.00")),
                  ("CREDITORS", Decimal("0.00"), Decimal("99120.00"))}


def test_same_key_returns_same_document(erp):
    a = erp.submit_purchase_invoice(draft(), "k1")
    b = erp.submit_purchase_invoice(draft(), "k1")
    assert a == b and erp.count() == 6


@pytest.mark.parametrize("kwargs,msg", [
    ({"account": "RENT-OLD-OFFICE"}, "frozen"),
    ({"account": "EXPENSES"}, "group"),
    ({"account": "TRAVEL-LEGACY"}, "disabled"),
    ({"cc": "CORP"}, "Cost Center"),
    ({"supplier": "SUP-009"}, "blocked"),
])
def test_submit_validations(erp, kwargs, msg):
    with pytest.raises(ERPValidationError, match=msg):
        erp.submit_purchase_invoice(draft(**kwargs), "k-bad")
    assert erp.count() == 5


def test_totals_must_add_up(erp):
    d = draft().model_copy(update={"grand_total": Decimal("1.00")})
    with pytest.raises(ERPValidationError, match="add up"):
        erp.submit_purchase_invoice(d, "k1")


def test_fault_injection(erp):
    erp.inject_fault("timeout_after_commit")
    with pytest.raises(ERPTimeout):
        erp.submit_purchase_invoice(draft(), "k1")
    assert erp.get_by_key("k1") is not None      # it *was* saved
    erp.inject_fault("timeout_before_commit")
    with pytest.raises(ERPTimeout):
        erp.submit_purchase_invoice(draft(bill_no="X-2"), "k2")
    assert erp.get_by_key("k2") is None          # it was not
