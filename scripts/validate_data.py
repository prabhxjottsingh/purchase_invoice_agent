"""Independently validate the generated dataset.

Reads only the CSV/JSON files under data/ (never the generator's internals),
recomputes every deterministic flag from the raw records, and compares the
result with data/labels/expected_outcomes.csv. Also checks referential
integrity and the extraction fixtures.

    python scripts/validate_data.py
"""

from __future__ import annotations

import csv
import hashlib
import json
import re
import sys
from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

DATA = Path(__file__).resolve().parents[1] / "data"
AS_OF = date(2026, 12, 17)
CAPEX = Decimal("50000")
FREIGHT_LIMIT = Decimal("5000")
PRICE_TOL = Decimal("2")
CLOSED = [(date(2025, 4, 1), date(2026, 3, 31)), (date(2026, 4, 1), date(2026, 9, 30))]
SOFT_DUP_DAYS = 7

DETERMINISTIC_FLAGS = {"G2", "G3", "G4", "G4b", "G5", "G6", "G7", "X1", "X2", "X3", "X5", "E6", "P1", "P2", "P3", "P5"}
CAPEX_HSN_CHAPTERS = {"84", "85", "90", "94"}


def rows(rel: str) -> list[dict]:
    with (DATA / rel).open(encoding="utf-8") as f:
        return list(csv.DictReader(f))


def norm_bill(b: str) -> str:
    return re.sub(r"[\s\-/]", "", b).upper()


def d(s: str) -> date:
    return date.fromisoformat(s)


def main() -> int:
    problems: list[str] = []
    accounts = {r["ledger_id"]: r for r in rows("masters/ledger_accounts.csv")}
    ccs = {r["cost_center_id"]: r for r in rows("masters/cost_centers.csv")}
    sups = {r["supplier_id"]: r for r in rows("masters/suppliers.csv")}
    sup_by_tax = {r["tax_id"]: r for r in sups.values() if r["tax_id"]}
    sup_by_name = {r["supplier_name"]: r for r in sups.values()}
    templates = {r["tax_template"]: {int(x) for x in r["allowed_rates"].split(";")} for r in rows("masters/tax_templates.csv")}
    items = {r["item_code"]: r for r in rows("masters/items.csv")}
    uom = {(r["item_code"], r["from_uom"]): int(r["factor"]) for r in rows("masters/uom_conversions.csv")}
    pos = {(r["po_no"], r["line_no"]): r for r in rows("context/purchase_orders.csv")}
    receipts = defaultdict(int)
    for r in rows("context/purchase_receipts.csv"):
        receipts[(r["po_no"], r["po_line_no"])] += int(r["accepted_qty"])
    agreements = rows("context/price_agreements.csv")
    existing = rows("context/existing_purchase_invoices.csv")
    history = rows("context/coding_history.csv")
    hist_sups = {h["supplier_id"] for h in history}
    invoices = rows("invoices/invoices.csv")
    lines = defaultdict(list)
    for r in rows("invoices/invoice_lines.csv"):
        lines[r["invoice_id"]].append(r)
    labels = {r["invoice_id"]: r for r in rows("labels/expected_outcomes.csv")}
    exp_lines = {(r["invoice_id"], r["line_no"]): r for r in rows("labels/expected_lines.csv")}

    # ---- referential integrity -------------------------------------------------
    for h in history:
        if h["ledger_id"] not in accounts or h["cost_center"] not in ccs or h["supplier_id"] not in sups:
            problems.append(f"history {h['hist_id']} bad reference")
    for k, r in exp_lines.items():
        a = accounts.get(r["expected_ledger"])
        if not a or a["is_group"] == "1" or a["freeze_account"] == "Yes" or a["disabled"] == "1":
            problems.append(f"{k} expected ledger not postable")
        if r["expected_cost_center"] not in ccs or ccs[r["expected_cost_center"]]["is_group"] == "1":
            problems.append(f"{k} expected cost center not postable")
    if set(labels) != {i["invoice_id"] for i in invoices}:
        problems.append("labels and invoices cover different invoice ids")

    # ---- recompute deterministic flags -----------------------------------------
    file_hashes: dict[str, str] = {}
    seen_fp: dict[tuple, str] = {}
    for inv in invoices:
        iid = inv["invoice_id"]
        ls = lines[iid]
        flags: set[str] = set()

        # E6: identical source file
        h = hashlib.sha256((DATA / inv["source_file"]).read_bytes()).hexdigest()
        if h in file_hashes:
            flags.add("E6")
        file_hashes.setdefault(h, iid)

        # X1 / G2 arithmetic
        sub = Decimal("0")
        tax = Decimal("0")
        for l in ls:
            amt, q, rate = Decimal(l["amount"]), Decimal(l["qty"]), Decimal(l["rate"])
            if (q * rate).quantize(Decimal("0.01")) != amt:
                flags.update({"X1", "G2"})
            sub += amt
            tax += Decimal(l["tax_amount"])
        if sub != Decimal(inv["subtotal"]) or tax != Decimal(inv["tax_total"]) or sub + tax != Decimal(inv["grand_total"]):
            flags.update({"X1", "G2"})

        # supplier resolution (tax id first, then exact name)
        s = sup_by_tax.get(inv["supplier_tax_id"]) or sup_by_name.get(inv["supplier_name"])
        if s is None:
            flags.add("G3")
        else:
            if s["on_hold"] == "1" and s["hold_type"] in ("All", "Invoices") and (not s["release_date"] or d(s["release_date"]) > AS_OF):
                flags.add("G3")
            if s["disabled"] == "1" or s["default_currency"] != inv["currency"]:
                flags.add("G3")
            if s["bank_account"] != inv["bank_account"]:
                flags.add("X2")
            if any(int(l["tax_rate"]) not in templates[s["tax_template"]] for l in ls):
                flags.add("X3")
            if not inv["po_no"] and s["allow_invoice_without_po"] == "0":
                flags.add("G7")
            if s["supplier_id"] not in hist_sups:
                flags.add("P5")
            sid = s["supplier_id"]
            nb = norm_bill(inv["bill_no"])
            # G4 hard duplicate: against posted invoices or earlier rows in this batch
            if any(e["supplier_id"] == sid and norm_bill(e["bill_no"]) == nb for e in existing) or (sid, nb) in seen_fp:
                flags.add("G4")
            seen_fp.setdefault((sid, nb), iid)
            # G4b soft duplicate
            for e in existing:
                if e["supplier_id"] == sid and norm_bill(e["bill_no"]) != nb and Decimal(e["grand_total"]) == Decimal(inv["grand_total"]) \
                        and abs((d(e["bill_date"]) - d(inv["bill_date"])).days) <= SOFT_DUP_DAYS:
                    flags.add("G4b")

        # G5 closed period, X5 date sanity
        posting = d(inv["posting_date"] or inv["bill_date"])
        if any(a <= posting <= b for a, b in CLOSED):
            flags.add("G5")
        if d(inv["bill_date"]) > AS_OF or d(inv["bill_date"]) < AS_OF - timedelta(days=365):
            flags.add("X5")

        # P1 capex threshold, P3 approval limit
        if any(not l["hsn_sac"].startswith("99") and l["hsn_sac"][:2] in CAPEX_HSN_CHAPTERS and Decimal(l["amount"]) >= CAPEX for l in ls):
            flags.add("P1")
        for l in ls:  # P2: service period of 2+ months billed upfront
            if l["service_start"] and l["service_end"]:
                a, b = d(l["service_start"]), d(l["service_end"])
                if (b.year - a.year) * 12 + b.month - a.month + 1 >= 2 and a >= d(inv["bill_date"]):
                    flags.add("P2")
        if Decimal(inv["grand_total"]) > Decimal("500000"):
            flags.add("P3")

        # G6 three-way match
        if inv["po_no"]:
            for l in ls:
                if not l["po_line_no"]:
                    flags.add("G6")  # line not on PO
                    continue
                p = pos[(inv["po_no"], l["po_line_no"])]
                factor = uom.get((p["item_code"], l["uom"]), 1) if l["uom"] != p["uom"] else 1
                qty = Decimal(l["qty"]) * factor
                rate = Decimal(l["rate"]) / factor
                if l["uom"] != p["uom"]:
                    flags.add("G6")  # raw mismatch, explained later by UOM_MISMATCH
                if abs(rate - Decimal(p["rate"])) / Decimal(p["rate"]) * 100 > PRICE_TOL:
                    flags.add("G6")
                if p["item_code"] and items[p["item_code"]]["is_stock_item"] == "1" and qty > receipts[(inv["po_no"], l["po_line_no"])]:
                    flags.add("G6")
                if Decimal(p["billed_amt"]) + Decimal(l["amount"]) > Decimal(p["amount"]):
                    flags.add("G6")

        expected = {f for f in labels[iid]["expected_flags"].split(";") if f} & DETERMINISTIC_FLAGS
        got = flags & DETERMINISTIC_FLAGS
        # P5 on a duplicate/blocked invoice is irrelevant; compare only flags the label claims or the route depends on
        missing = expected - got
        extra = {f for f in got - expected if not (f == "P5" and labels[iid]["expected_state_pdf"] in ("BLOCKED", "DUPLICATE"))}
        if missing or extra:
            problems.append(f"{iid}: flags recomputed {sorted(got)} vs label {sorted(expected)} (missing {sorted(missing)}, extra {sorted(extra)})")

    # ---- extraction fixtures ---------------------------------------------------
    def money(v: str) -> Decimal:
        return Decimal(re.sub(r"[^\d.\-]", "", v.replace("Rs.", ""))).quantize(Decimal("0.01"))

    def norm(path: str, v: str) -> str:
        if path in ("grand_total", "tax_total", "subtotal") or path.endswith(("rate", "amount")) and "tax_rate" not in path:
            return str(money(v))
        if path.endswith("description"):
            return " ".join(v.lower().split())
        return re.sub(r"[\s\-/]", "", v).upper()

    def get(out: dict, path: str) -> str:
        if path.startswith("lines["):
            i = int(path[6:path.index("]")])
            return out["lines"][i][path[path.index("]") + 2:]]
        return out[path]

    for inv in invoices:
        iid = inv["invoice_id"]
        claims = [f for f in labels[iid]["expected_extraction_flags"].split(";") if f]
        if not (DATA / "extraction_fixtures" / iid).exists():
            continue
        fx = {r: json.loads((DATA / "extraction_fixtures" / iid / f"{r}.json").read_text(encoding="utf-8")) for r in ("primary", "verifier_a", "verifier_b")}
        outs = {r: next((a["output"] for a in f["attempts"] if a["status"] == "ok"), None) for r, f in fx.items()}
        for c in claims:
            if c == "E1":
                ok = any(a["status"] == "invalid_json" for f in fx.values() for a in f["attempts"]) and all(outs.values())
            elif c == "X6":
                ok = outs["primary"] is not None and outs["verifier_a"] is None and outs["verifier_b"] is None
            elif c == "E2":
                p, a, b = (money(outs[r]["grand_total"]) for r in ("primary", "verifier_a", "verifier_b"))
                ok = p != a and a == b and a == Decimal(inv["grand_total"])
            elif c == "X1":
                vals = {r: (sum(money(l["amount"]) for l in o["lines"]), money(o["tax_total"]), money(o["grand_total"])) for r, o in outs.items()}
                ok = len(set(vals.values())) == 1 and all(s_ + t != g for s_, t, g in vals.values())
            else:  # a field path: verifier A must disagree with the primary after normalization
                ok = norm(c, get(outs["primary"], c)) != norm(c, get(outs["verifier_a"], c))
            if not ok:
                problems.append(f"{iid}: extraction flag {c} not supported by the fixtures")
        # fields not claimed should agree after normalization (no accidental noise on critical fields)
        for path in ("supplier_tax_id", "bill_no", "currency", "grand_total"):
            if path in claims or "E2" in claims and path == "grand_total":
                continue
            vals = {norm(path, get(o, path)) for o in outs.values() if o}
            if len(vals) > 1:
                problems.append(f"{iid}: unclaimed disagreement on {path}: {vals}")

    n_fix = 0
    for inv in invoices:
        fdir = DATA / "extraction_fixtures" / inv["invoice_id"]
        if not fdir.exists():
            if "E6" not in labels[inv["invoice_id"]]["expected_flags"]:
                problems.append(f"{inv['invoice_id']}: no extraction fixtures")
            continue
        for role in ("primary", "verifier_a", "verifier_b"):
            fx = json.loads((fdir / f"{role}.json").read_text(encoding="utf-8"))
            n_fix += 1
            ok = [a for a in fx["attempts"] if a["status"] == "ok"]
            if ok and len(ok[0]["output"]["lines"]) != len(lines[inv["invoice_id"]]):
                problems.append(f"{inv['invoice_id']}/{role}: line count differs from the invoice")

    print(f"Checked {len(invoices)} invoices, {sum(len(v) for v in lines.values())} lines, {len(history)} history rows, {n_fix} fixtures")
    if problems:
        print(f"{len(problems)} problem(s):")
        for p in problems:
            print("  -", p)
        return 1
    print("OK: references valid, deterministic flags match the labels, fixtures consistent")
    return 0


if __name__ == "__main__":
    sys.exit(main())
