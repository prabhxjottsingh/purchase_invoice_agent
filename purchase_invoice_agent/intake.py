"""Intake: bring invoices into the system of record, snapshot them, and stop exact duplicates early."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from .invoices import load_invoices
from .models import Invoice
from .state import State, transition
from .store import Store
from .utils import canonical_json, norm_bill_no, norm_name, sha256_text


def supplier_key(tax_id: str | None, name: str) -> str:
    return (tax_id or "").strip().upper() or norm_name(name)


def fingerprint(supplier_tax_id: str | None, supplier_name: str, bill_no: str) -> str:
    """Same supplier + same normalized invoice number = same invoice (HLD idempotency, intake layer)."""
    return sha256_text(f"{supplier_key(supplier_tax_id, supplier_name)}|{norm_bill_no(bill_no)}")


def invoice_content(inv: Invoice) -> dict:
    return inv.model_dump(mode="json")


@dataclass(frozen=True)
class IngestOutcome:
    invoice_id: str
    status: str          # new | duplicate | rejected_input | already_ingested
    detail: str = ""


def ingest_structured(store: Store, source: Path, actor: str = "intake") -> list[IngestOutcome]:
    """Ingest the structured feed (CSV folder or .xlsx). Re-running is safe: known invoice ids are no-ops."""
    source = Path(source)
    kind = "xlsx" if source.suffix.lower() == ".xlsx" else "csv"
    invoices, rejected = load_invoices(source)
    out: list[IngestOutcome] = []

    for inv in invoices:
        if store.get_invoice(inv.invoice_id):
            store.append_event("reingest_noop", {"source": str(source)}, actor=actor, invoice_id=inv.invoice_id)
            out.append(IngestOutcome(inv.invoice_id, "already_ingested"))
            continue
        content = invoice_content(inv)
        content_sha = sha256_text(canonical_json(content))
        fp = fingerprint(inv.supplier_tax_id, inv.supplier_name, inv.bill_no)
        with store.tx():
            dup = store.find_by_fingerprint(fp)
            store.insert_invoice({
                "id": inv.invoice_id, "source_kind": kind, "source_file": inv.source_file, "source_sha256": content_sha,
                "fingerprint": fp, "duplicate_of": dup["id"] if dup else None, "supplier_name": inv.supplier_name,
                "supplier_tax_id": inv.supplier_tax_id, "bill_no": inv.bill_no, "bill_date": inv.bill_date.isoformat(),
                "currency": inv.currency, "po_no": inv.po_no, "grand_total": format(inv.grand_total, "f"),
                "data_json": canonical_json(content), "content_sha256": content_sha, "state": State.RECEIVED.value,
                "state_reason": "ingested",
            })
            store.append_event("ingested", {"source_kind": kind, "source_file": inv.source_file, "content_sha256": content_sha,
                                            "fingerprint": fp}, actor=actor, invoice_id=inv.invoice_id)
            if dup:
                transition(store, inv.invoice_id, State.DUPLICATE, actor,
                           f"G4: same supplier and invoice number as {dup['id']}", duplicate_of=dup["id"])
        out.append(IngestOutcome(inv.invoice_id, "duplicate" if dup else "new", f"duplicate of {dup['id']}" if dup else ""))

    for bad in rejected:
        iid = bad.invoice_id if bad.invoice_id != "?" else f"REJ-{sha256_text(canonical_json(bad.raw))[:8]}"
        if store.get_invoice(iid):
            out.append(IngestOutcome(iid, "already_ingested"))
            continue
        raw_sha = sha256_text(canonical_json(bad.raw))
        with store.tx():
            store.insert_invoice({
                "id": iid, "source_kind": kind, "source_file": bad.raw.get("source_file"), "source_sha256": raw_sha,
                "fingerprint": f"invalid:{raw_sha}", "supplier_name": bad.raw.get("supplier_name"), "bill_no": bad.raw.get("bill_no"),
                "data_json": canonical_json(bad.raw), "content_sha256": raw_sha, "state": State.RECEIVED.value, "state_reason": "ingested",
            })
            store.append_event("ingested", {"source_kind": kind, "content_sha256": raw_sha}, actor=actor, invoice_id=iid)
            transition(store, iid, State.REJECTED_INPUT, actor, f"G1 schema: {bad.error}")
        out.append(IngestOutcome(iid, "rejected_input", bad.error))
    return out
