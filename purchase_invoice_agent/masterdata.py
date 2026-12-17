"""Loads the master and purchasing-context CSVs into typed, indexed lookups (read-only)."""

from __future__ import annotations

import csv
import json
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import TypeVar

from pydantic import BaseModel

from .models import (
    Account,
    Company,
    CostCenter,
    DebitNote,
    ExistingInvoice,
    HistoryRecord,
    Item,
    ItemGroup,
    POLine,
    PriceAgreement,
    Receipt,
    Supplier,
    TaxTemplate,
    UomConversion,
    User,
)
from .utils import norm_bill_no, norm_name

M = TypeVar("M", bound=BaseModel)


def read_csv(path: Path) -> list[dict]:
    """CSV rows with empty strings turned into None (so optional fields parse cleanly)."""
    with path.open(encoding="utf-8", newline="") as f:
        return [{k: (v if v != "" else None) for k, v in row.items()} for row in csv.DictReader(f)]


def load_models(path: Path, model: type[M]) -> list[M]:
    return [model.model_validate(r) for r in read_csv(path)]


@dataclass
class MasterData:
    company: Company
    accounts: dict[str, Account]
    cost_centers: dict[str, CostCenter]
    tax_templates: dict[str, TaxTemplate]
    suppliers: dict[str, Supplier]
    item_groups: dict[str, ItemGroup]
    items: dict[str, Item]
    uom_conversions: list[UomConversion]
    users: dict[str, User]
    po_lines: dict[tuple[str, int], POLine]
    receipts: list[Receipt]
    price_agreements: list[PriceAgreement]
    existing_invoices: list[ExistingInvoice]
    debit_notes: list[DebitNote]
    history: list[HistoryRecord]
    _by_tax_id: dict[str, Supplier] = field(default_factory=dict, repr=False)
    _by_name: dict[str, Supplier] = field(default_factory=dict, repr=False)

    @classmethod
    def load(cls, data_dir: Path) -> "MasterData":
        m, c = data_dir / "masters", data_dir / "context"
        md = cls(
            company=Company.model_validate(json.loads((m / "company.json").read_text(encoding="utf-8"))),
            accounts={a.ledger_id: a for a in load_models(m / "ledger_accounts.csv", Account)},
            cost_centers={x.cost_center_id: x for x in load_models(m / "cost_centers.csv", CostCenter)},
            tax_templates={t.tax_template: t for t in load_models(m / "tax_templates.csv", TaxTemplate)},
            suppliers={s.supplier_id: s for s in load_models(m / "suppliers.csv", Supplier)},
            item_groups={g.item_group: g for g in load_models(m / "item_groups.csv", ItemGroup)},
            items={i.item_code: i for i in load_models(m / "items.csv", Item)},
            uom_conversions=load_models(m / "uom_conversions.csv", UomConversion),
            users={u.user: u for u in load_models(m / "users.csv", User)},
            po_lines={(p.po_no, p.line_no): p for p in load_models(c / "purchase_orders.csv", POLine)},
            receipts=load_models(c / "purchase_receipts.csv", Receipt),
            price_agreements=load_models(c / "price_agreements.csv", PriceAgreement),
            existing_invoices=load_models(c / "existing_purchase_invoices.csv", ExistingInvoice),
            debit_notes=load_models(c / "debit_notes.csv", DebitNote),
            history=load_models(c / "coding_history.csv", HistoryRecord),
        )
        md._by_tax_id = {s.tax_id: s for s in md.suppliers.values() if s.tax_id}
        md._by_name = {norm_name(s.supplier_name): s for s in md.suppliers.values()}
        return md

    # ---- suppliers
    def find_supplier(self, tax_id: str | None, name: str | None) -> Supplier | None:
        """Resolve a printed supplier: tax ID first (exact), then normalized name (exact)."""
        if tax_id and tax_id in self._by_tax_id:
            return self._by_tax_id[tax_id]
        if name:
            return self._by_name.get(norm_name(name))
        return None

    def allowed_tax_rates(self, supplier_id: str) -> frozenset[int]:
        return self.tax_templates[self.suppliers[supplier_id].tax_template].allowed_rates

    # ---- accounts / cost centers
    def is_postable_account(self, ledger_id: str) -> bool:
        a = self.accounts.get(ledger_id)
        return bool(a and a.postable)

    def is_postable_cost_center(self, cc: str) -> bool:
        x = self.cost_centers.get(cc)
        return bool(x and x.postable)

    # ---- items (ERPNext default expense account chain = the baseline)
    def default_expense_account(self, item_code: str | None) -> str:
        if item_code and item_code in self.items:
            item = self.items[item_code]
            if item.expense_account:
                return item.expense_account
            group = self.item_groups.get(item.item_group)
            if group and group.default_expense_account:
                return group.default_expense_account
        return self.company.default_expense_account

    def uom_factor(self, item_code: str | None, from_uom: str, to_uom: str) -> Decimal | None:
        if from_uom == to_uom:
            return Decimal(1)
        for u in self.uom_conversions:
            if u.item_code == item_code and u.from_uom == from_uom and u.to_uom == to_uom:
                return u.factor
        return None

    # ---- purchasing
    def po(self, po_no: str) -> list[POLine]:
        return sorted((p for (n, _), p in self.po_lines.items() if n == po_no), key=lambda p: p.line_no)

    def received_qty(self, po_no: str, line_no: int) -> Decimal:
        return sum((r.accepted_qty for r in self.receipts if r.po_no == po_no and r.po_line_no == line_no), Decimal(0))

    def receipts_for(self, po_no: str) -> list[Receipt]:
        return [r for r in self.receipts if r.po_no == po_no]

    def agreements_for(self, supplier_id: str, item_code: str | None = None, on: date | None = None) -> list[PriceAgreement]:
        return [a for a in self.price_agreements
                if a.supplier_id == supplier_id and (item_code is None or a.item_code == item_code) and (on is None or a.valid_on(on))]

    def existing_for(self, supplier_id: str) -> list[ExistingInvoice]:
        return [e for e in self.existing_invoices if e.supplier_id == supplier_id]

    def existing_by_bill(self, supplier_id: str, bill_no: str) -> ExistingInvoice | None:
        nb = norm_bill_no(bill_no)
        return next((e for e in self.existing_for(supplier_id) if norm_bill_no(e.bill_no) == nb), None)

    def history_for(self, supplier_id: str) -> list[HistoryRecord]:
        return [h for h in self.history if h.supplier_id == supplier_id]

    def history_by_id(self) -> dict[str, HistoryRecord]:
        return {h.hist_id: h for h in self.history}

    def users_with_role(self) -> dict[str, set[str]]:
        out: dict[str, set[str]] = defaultdict(set)
        for u in self.users.values():
            for r in u.roles:
                out[r].add(u.user)
        return dict(out)
