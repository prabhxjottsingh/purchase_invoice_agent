"""Mock ERPNext [MOCK]: stores submitted Purchase Invoices and their GL Entries in its own SQLite file.

Behaves like ERPNext where it matters for this prototype:
- validates on submit (supplier on hold, group / frozen / disabled accounts, group cost centers, balanced GL);
- creates GL Entries on submit: Dr expense per item, Dr input tax, Cr the supplier's payable account;
- accepts each idempotency key once and returns the existing document on a repeat;
- can be told to fail on cue (timeout before or after commit) so posting retries can be tested.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import date
from decimal import Decimal
from pathlib import Path

from ..masterdata import MasterData
from ..utils import canonical_json, idempotency_key, norm_bill_no, q2
from .base import ERPDocument, ERPTimeout, ERPValidationError, GLEntry, PurchaseInvoiceDraft

SCHEMA = """
CREATE TABLE IF NOT EXISTS purchase_invoice (
    name            TEXT PRIMARY KEY,
    idempotency_key TEXT UNIQUE,
    supplier        TEXT NOT NULL,
    bill_no         TEXT NOT NULL,
    bill_no_norm    TEXT NOT NULL,
    bill_date       TEXT NOT NULL,
    posting_date    TEXT NOT NULL,
    currency        TEXT NOT NULL,
    grand_total     TEXT NOT NULL,
    docstatus       INTEGER NOT NULL,
    payload_json    TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS gl_entry (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    voucher_no  TEXT NOT NULL REFERENCES purchase_invoice(name),
    account     TEXT NOT NULL,
    cost_center TEXT,
    debit       TEXT NOT NULL,
    credit      TEXT NOT NULL,
    party       TEXT,
    posting_date TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS naming_series (prefix TEXT PRIMARY KEY, current INTEGER NOT NULL);
"""

FAULTS = ("timeout_before_commit", "timeout_after_commit", "validation_error")


class MockERP:
    def __init__(self, path: Path | str, md: MasterData, as_of: date):
        self.md = md
        self.as_of = as_of
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(self.path)
        self.conn.row_factory = sqlite3.Row
        if self.path != ":memory:":
            self.conn.execute("PRAGMA journal_mode = WAL")
            self.conn.execute("PRAGMA synchronous = NORMAL")
        self.conn.executescript(SCHEMA)
        self._faults: list[str] = []
        self.submit_calls = 0
        if self.conn.execute("SELECT COUNT(*) FROM purchase_invoice").fetchone()[0] == 0:
            self._seed_existing()

    def close(self) -> None:
        self.conn.close()

    # ------------------------------------------------------------------ fault injection (tests / demos)
    def inject_fault(self, mode: str, times: int = 1) -> None:
        if mode not in FAULTS:
            raise ValueError(f"unknown fault {mode}; choose from {FAULTS}")
        self._faults.extend([mode] * times)

    def _next_fault(self) -> str | None:
        return self._faults.pop(0) if self._faults else None

    # ------------------------------------------------------------------ reads
    def _doc(self, row: sqlite3.Row) -> ERPDocument:
        gl = [GLEntry(account=g["account"], cost_center=g["cost_center"], debit=Decimal(g["debit"]), credit=Decimal(g["credit"]), party=g["party"])
              for g in self.conn.execute("SELECT * FROM gl_entry WHERE voucher_no = ? ORDER BY id", (row["name"],))]
        return ERPDocument(name=row["name"], docstatus=row["docstatus"], supplier=row["supplier"], bill_no=row["bill_no"],
                           bill_date=date.fromisoformat(row["bill_date"]), grand_total=Decimal(row["grand_total"]), idempotency_key=row["idempotency_key"], gl_entries=gl)

    def get_by_key(self, idempotency_key: str) -> ERPDocument | None:
        r = self.conn.execute("SELECT * FROM purchase_invoice WHERE idempotency_key = ?", (idempotency_key,)).fetchone()
        return self._doc(r) if r else None

    def find_by_supplier_bill(self, supplier: str, bill_no: str) -> list[ERPDocument]:
        rows = self.conn.execute("SELECT * FROM purchase_invoice WHERE supplier = ? AND bill_no_norm = ? AND docstatus < 2",
                                 (supplier, norm_bill_no(bill_no))).fetchall()
        return [self._doc(r) for r in rows]

    def find_by_supplier(self, supplier: str) -> list[ERPDocument]:
        rows = self.conn.execute("SELECT * FROM purchase_invoice WHERE supplier = ? AND docstatus < 2 ORDER BY name", (supplier,)).fetchall()
        return [self._doc(r) for r in rows]

    def billed_amount(self, po_no: str, po_line_no: int) -> Decimal:
        """ERPNext's billed_amt on a PO line: net amount of submitted invoice items against it."""
        total = Decimal(0)
        for (payload,) in self.conn.execute("SELECT payload_json FROM purchase_invoice WHERE docstatus = 1"):
            for it in json.loads(payload).get("items", []):
                if it.get("po_no") == po_no and it.get("po_line_no") == po_line_no:
                    total += Decimal(str(it["amount"]))
        return total

    def list_documents(self) -> list[ERPDocument]:
        return [self._doc(r) for r in self.conn.execute("SELECT * FROM purchase_invoice ORDER BY name")]

    def count(self) -> int:
        return self.conn.execute("SELECT COUNT(*) FROM purchase_invoice").fetchone()[0]

    # ------------------------------------------------------------------ submit
    def submit_purchase_invoice(self, draft: PurchaseInvoiceDraft, idempotency_key: str) -> ERPDocument:
        self.submit_calls += 1
        fault = self._next_fault()
        if fault == "timeout_before_commit":
            raise ERPTimeout("mock ERP: timed out before saving")
        if fault == "validation_error":
            raise ERPValidationError("mock ERP: simulated validation error")

        existing = self.get_by_key(idempotency_key)
        if existing:  # the ERP itself is idempotent too
            if fault == "timeout_after_commit":
                raise ERPTimeout("mock ERP: timed out (document already exists)")
            return existing

        gl = self._validate_and_build_gl(draft)
        with self.conn:
            name = self._next_name(draft.posting_date)
            self.conn.execute(
                "INSERT INTO purchase_invoice(name, idempotency_key, supplier, bill_no, bill_no_norm, bill_date, posting_date, currency, "
                "grand_total, docstatus, payload_json) VALUES (?,?,?,?,?,?,?,?,?,1,?)",
                (name, idempotency_key, draft.supplier, draft.bill_no, norm_bill_no(draft.bill_no), draft.bill_date.isoformat(),
                 draft.posting_date.isoformat(), draft.currency, format(draft.grand_total, "f"), canonical_json(draft)))
            self._insert_gl(name, gl, draft.posting_date)
        if fault == "timeout_after_commit":
            raise ERPTimeout("mock ERP: timed out after saving")
        return self.get_by_key(idempotency_key)  # type: ignore[return-value]

    # ------------------------------------------------------------------ internals
    def _validate_and_build_gl(self, d: PurchaseInvoiceDraft) -> list[GLEntry]:
        sup = self.md.suppliers.get(d.supplier)
        if sup is None:
            raise ERPValidationError(f"Supplier {d.supplier} not found")
        if sup.disabled:
            raise ERPValidationError(f"Supplier {d.supplier} is disabled")
        if sup.blocks_invoices(self.as_of):
            raise ERPValidationError(f"Supplier {d.supplier} is blocked for invoices until {sup.release_date}")
        if not d.items:
            raise ERPValidationError("Purchase Invoice has no items")

        gl: list[GLEntry] = []
        for it in d.items:
            acct = self.md.accounts.get(it.expense_account)
            if acct is None:
                raise ERPValidationError(f"Account {it.expense_account} not found")
            if acct.is_group:
                raise ERPValidationError(f"Account {it.expense_account} is a group account; cannot post to it")
            if acct.freeze_account:
                raise ERPValidationError(f"Account {it.expense_account} is frozen")
            if acct.disabled:
                raise ERPValidationError(f"Account {it.expense_account} is disabled")
            if not self.md.is_postable_cost_center(it.cost_center):
                raise ERPValidationError(f"Cost Center {it.cost_center} is a group or disabled")
            if q2(it.qty * it.rate) != q2(it.amount):
                raise ERPValidationError(f"Item amount {it.amount} != qty x rate")
            gl.append(GLEntry(account=it.expense_account, cost_center=it.cost_center, debit=q2(it.amount), credit=Decimal("0.00")))
        for t in d.taxes:
            if t.tax_amount:
                gl.append(GLEntry(account=t.account_head, debit=q2(t.tax_amount), credit=Decimal("0.00")))
        net = q2(sum((i.amount for i in d.items), Decimal(0)))
        tax = q2(sum((t.tax_amount for t in d.taxes), Decimal(0)))
        if net != q2(d.net_total) or tax != q2(d.total_taxes_and_charges) or q2(net + tax) != q2(d.grand_total):
            raise ERPValidationError(f"Totals don't add up: {net} + {tax} != {d.grand_total}")
        gl.append(GLEntry(account=sup.payable_account, debit=Decimal("0.00"), credit=q2(d.grand_total), party=d.supplier))
        if sum((g.debit for g in gl), Decimal(0)) != sum((g.credit for g in gl), Decimal(0)):
            raise ERPValidationError("Debit and credit not equal")
        return gl

    def _insert_gl(self, voucher: str, gl: list[GLEntry], posting_date: date) -> None:
        self.conn.executemany(
            "INSERT INTO gl_entry(voucher_no, account, cost_center, debit, credit, party, posting_date) VALUES (?,?,?,?,?,?,?)",
            [(voucher, g.account, g.cost_center, format(g.debit, "f"), format(g.credit, "f"), g.party, posting_date.isoformat()) for g in gl])

    def _next_name(self, posting_date: date) -> str:
        prefix = f"PINV-{posting_date.year}-"
        r = self.conn.execute("SELECT current FROM naming_series WHERE prefix = ?", (prefix,)).fetchone()
        n = (r["current"] if r else 0) + 1
        self.conn.execute("INSERT INTO naming_series(prefix, current) VALUES (?, ?) ON CONFLICT(prefix) DO UPDATE SET current = excluded.current",
                          (prefix, n))
        return f"{prefix}{n:05d}"

    def _seed_existing(self) -> None:
        """Load the invoices that were already posted before this prototype ran (data/context/existing_purchase_invoices.csv)."""
        company = self.md.company.name
        with self.conn:
            for e in self.md.existing_invoices:
                sup = self.md.suppliers[e.supplier_id]
                key = idempotency_key(company, e.supplier_id, e.bill_no)
                payload = {"seeded": True, "items": [{"description": e.description, "po_no": e.po_no, "po_line_no": e.po_line_no,
                                                      "amount": format(e.net_amount, "f"), "expense_account": e.ledger_id}]}
                self.conn.execute(
                    "INSERT INTO purchase_invoice(name, idempotency_key, supplier, bill_no, bill_no_norm, bill_date, posting_date, currency, "
                    "grand_total, docstatus, payload_json) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                    (e.pinv_no, key, e.supplier_id, e.bill_no, norm_bill_no(e.bill_no), e.bill_date.isoformat(), e.posting_date.isoformat(),
                     sup.default_currency, format(e.grand_total, "f"), e.docstatus, json.dumps(payload)))
                gl = [GLEntry(account=e.ledger_id, cost_center=e.cost_center, debit=e.net_amount, credit=Decimal("0.00"))]
                if e.tax_amount:
                    gl.append(GLEntry(account=self.md.company.input_tax_account, debit=e.tax_amount, credit=Decimal("0.00")))
                gl.append(GLEntry(account=sup.payable_account, debit=Decimal("0.00"), credit=e.grand_total, party=e.supplier_id))
                self._insert_gl(e.pinv_no, gl, e.posting_date)
            # continue numbering after the highest seeded number per year
            for (name,) in self.conn.execute("SELECT name FROM purchase_invoice"):
                prefix, num = name.rsplit("-", 1)[0] + "-", int(name.rsplit("-", 1)[1])
                self.conn.execute("INSERT INTO naming_series(prefix, current) VALUES (?, ?) "
                                  "ON CONFLICT(prefix) DO UPDATE SET current = MAX(current, excluded.current)", (prefix, num))
