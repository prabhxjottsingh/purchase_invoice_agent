from datetime import date

from purchase_invoice_agent.invoices import load_invoices


def test_master_data_counts(md):
    assert len(md.accounts) == 36
    assert len(md.suppliers) == 18
    assert len(md.history) == 46
    assert len(md.po_lines) == 9
    assert len(md.existing_invoices) == 5


def test_account_postability_mirrors_erpnext(md):
    assert md.is_postable_account("GEN-EXP")
    assert not md.is_postable_account("EXPENSES")          # group
    assert not md.is_postable_account("RENT-OLD-OFFICE")   # frozen
    assert not md.is_postable_account("TRAVEL-LEGACY")     # disabled
    assert not md.is_postable_account("NOPE")
    assert md.is_postable_cost_center("ENG")
    assert not md.is_postable_cost_center("CORP")          # group
    assert not md.is_postable_cost_center("OLD-PROJ")      # disabled


def test_supplier_resolution_by_tax_id_then_name(md):
    assert md.find_supplier("29AADCN5521K1Z7", None).supplier_id == "SUP-001"
    assert md.find_supplier(None, "NIMBUS CLOUD SERVICES PRIVATE LIMITED").supplier_id == "SUP-001"
    assert md.find_supplier("29AAKFZ4410P1Z2", "Zenith Event Management") is None


def test_supplier_hold_mirrors_erpnext(md):
    volt = md.suppliers["SUP-009"]
    assert volt.blocks_invoices(date(2026, 12, 17))
    assert not volt.blocks_invoices(date(2027, 2, 1))  # after release_date


def test_baseline_default_expense_account_chain(md):
    assert md.default_expense_account("PKG-CARTON") == "PACKING-MAT"      # item default
    assert md.default_expense_account("LAB-GLOVE") == "LAB-CONSUMABLES"   # item group default
    assert md.default_expense_account(None) == "GEN-EXP"                  # company default


def test_policy(policy):
    assert policy.as_of_date == date(2026, 12, 17)
    assert policy.is_period_closed(date(2026, 9, 30))
    assert not policy.is_period_closed(date(2026, 10, 1))


def test_csv_and_xlsx_feeds_are_identical(data_dir):
    csv_inv, csv_rej = load_invoices(data_dir / "invoices")
    xl_inv, xl_rej = load_invoices(data_dir / "invoices" / "invoices.xlsx")
    assert len(csv_inv) == 33 and sum(len(i.lines) for i in csv_inv) == 38
    assert csv_inv == xl_inv
    assert csv_rej == xl_rej == []
