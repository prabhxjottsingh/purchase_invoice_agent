import csv
import shutil

from purchase_invoice_agent.intake import fingerprint, ingest_structured


def test_ingest_dataset(store, data_dir):
    out = ingest_structured(store, data_dir / "invoices")
    by_status = {}
    for o in out:
        by_status.setdefault(o.status, []).append(o.invoice_id)
    assert len(out) == 33
    assert by_status["duplicate"] == ["INV-0017"]          # same supplier + bill_no as INV-0001
    assert store.get_invoice("INV-0017")["duplicate_of"] == "INV-0001"
    assert store.get_invoice("INV-0017")["state"] == "DUPLICATE"
    assert len(store.list_invoices("RECEIVED")) == 32
    assert store.verify_chain() == (True, None)


def test_reingest_is_a_noop(store, data_dir):
    ingest_structured(store, data_dir / "invoices")
    before = len(store.list_invoices())
    out = ingest_structured(store, data_dir / "invoices" / "invoices.xlsx")
    assert {o.status for o in out} == {"already_ingested"}
    assert len(store.list_invoices()) == before


def test_fingerprint_ignores_bill_no_formatting():
    a = fingerprint("29AADCN5521K1Z7", "Nimbus", "NCS/2026/1021")
    assert a == fingerprint("29AADCN5521K1Z7", "Nimbus Cloud", "ncs-2026-1021")
    assert a != fingerprint("29AADCN5521K1Z7", "Nimbus", "NCS/2026/1022")


def test_schema_failures_are_rejected_not_dropped(store, data_dir, tmp_path):
    feed = tmp_path / "feed"
    feed.mkdir()
    shutil.copy(data_dir / "invoices" / "invoice_lines.csv", feed)
    with (data_dir / "invoices" / "invoices.csv").open(encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    rows = [r for r in rows if r["invoice_id"] in ("INV-0001", "INV-0006")]
    rows[1]["currency"] = "rupees"         # G1: not an ISO currency
    rows[1]["grand_total"] = "-5"          # G1: negative total
    with (feed / "invoices.csv").open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=rows[0].keys())
        w.writeheader()
        w.writerows(rows)
    out = {o.invoice_id: o for o in ingest_structured(store, feed)}
    assert out["INV-0001"].status == "new"
    assert out["INV-0006"].status == "rejected_input"
    rec = store.get_invoice("INV-0006")
    assert rec["state"] == "REJECTED_INPUT" and "currency" in rec["state_reason"] and "grand_total" in rec["state_reason"]
    assert rec["data"]["currency"] == "rupees"   # raw row kept for the audit trail
