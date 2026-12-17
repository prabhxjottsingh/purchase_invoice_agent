"""Reads incoming invoices from the structured feed: invoices.csv + invoice_lines.csv, or invoices.xlsx."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path

from pydantic import ValidationError

from .masterdata import read_csv
from .models import Invoice


@dataclass(frozen=True)
class RejectedRow:
    """An invoice that failed the G1 schema check, kept with its raw data for the audit trail."""

    invoice_id: str
    raw: dict
    error: str


def _xlsx_rows(path: Path) -> tuple[list[dict], list[dict]]:
    from openpyxl import load_workbook

    wb = load_workbook(path, read_only=True, data_only=True)

    def sheet(name: str) -> list[dict]:
        rows = list(wb[name].iter_rows(values_only=True))
        header = [str(h) for h in rows[0]]
        return [{h: (None if v in (None, "") else str(v)) for h, v in zip(header, r)} for r in rows[1:]]

    try:
        return sheet("Invoices"), sheet("Lines")
    finally:
        wb.close()


def load_invoices(source: Path) -> tuple[list[Invoice], list[RejectedRow]]:
    """`source` is a folder with invoices.csv + invoice_lines.csv, or an .xlsx file with Invoices / Lines sheets."""
    source = Path(source)
    if source.is_file() and source.suffix.lower() == ".xlsx":
        heads, line_rows = _xlsx_rows(source)
    else:
        folder = source if source.is_dir() else source.parent
        heads, line_rows = read_csv(folder / "invoices.csv"), read_csv(folder / "invoice_lines.csv")

    lines_by_invoice: dict[str, list[dict]] = defaultdict(list)
    for r in line_rows:
        lines_by_invoice[r["invoice_id"]].append(r)

    ok: list[Invoice] = []
    rejected: list[RejectedRow] = []
    for h in heads:
        raw = dict(h, lines=sorted(lines_by_invoice.get(h["invoice_id"], []), key=lambda r: int(r["line_no"])))
        try:
            ok.append(Invoice.model_validate(raw))
        except ValidationError as e:
            msgs = "; ".join(f"{'.'.join(str(p) for p in err['loc'])}: {err['msg']}" for err in e.errors())
            rejected.append(RejectedRow(h.get("invoice_id") or "?", raw, msgs))
    return ok, rejected
