"""Domain models. Field names follow ERPNext doctypes where one exists."""

from __future__ import annotations

from datetime import date
from decimal import Decimal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from .utils import q2


class _Model(BaseModel):
    model_config = ConfigDict(frozen=True, extra="ignore")


def _split(v):
    if isinstance(v, str):
        return [p.strip() for p in v.split(";") if p.strip()]
    return v


# --------------------------------------------------------------------------- masters


class Company(_Model):
    name: str
    abbr: str
    tax_id: str
    currency: str
    address: str
    default_expense_account: str
    default_payable_account: str
    input_tax_account: str


class Account(_Model):
    """ERPNext Account."""

    ledger_id: str
    account_name: str
    parent_ledger_id: str | None = None
    is_group: bool
    root_type: str
    account_type: str | None = None
    freeze_account: bool
    disabled: bool

    @property
    def postable(self) -> bool:
        """Leaf, not frozen, not disabled: what GL Entry validation allows."""
        return not self.is_group and not self.freeze_account and not self.disabled


class CostCenter(_Model):
    cost_center_id: str
    cost_center_name: str
    parent_cost_center_id: str | None = None
    is_group: bool
    disabled: bool

    @property
    def postable(self) -> bool:
        return not self.is_group and not self.disabled


class TaxTemplate(_Model):
    tax_template: str
    allowed_rates: frozenset[int]
    description: str = ""

    @field_validator("allowed_rates", mode="before")
    @classmethod
    def _rates(cls, v):
        return frozenset(int(x) for x in _split(v))


class Supplier(_Model):
    """ERPNext Supplier."""

    supplier_id: str
    supplier_name: str
    tax_id: str | None = None
    category: str
    default_currency: str
    tax_template: str
    payable_account: str
    bank_account: str
    ifsc: str | None = None
    allow_invoice_without_po: bool
    disabled: bool
    on_hold: bool
    hold_type: str | None = None
    release_date: date | None = None
    tax_withholding_category: str | None = None
    city: str | None = None

    def blocks_invoices(self, as_of: date) -> bool:
        """Mirrors ERPNext Supplier.is_blocked_for('Invoices')."""
        if not self.on_hold or self.hold_type not in ("All", "Invoices"):
            return False
        return self.release_date is None or self.release_date > as_of


class ItemGroup(_Model):
    item_group: str
    default_expense_account: str | None = None


class Item(_Model):
    item_code: str
    item_name: str
    item_group: str
    stock_uom: str
    is_stock_item: bool
    expense_account: str | None = None


class UomConversion(_Model):
    item_code: str
    from_uom: str
    to_uom: str
    factor: Decimal


class User(_Model):
    user: str
    full_name: str
    roles: frozenset[str]

    @field_validator("roles", mode="before")
    @classmethod
    def _roles(cls, v):
        return frozenset(_split(v))


# --------------------------------------------------------------------------- purchasing context


class POLine(_Model):
    po_no: str
    supplier_id: str
    po_date: date
    line_no: int
    item_code: str | None = None
    description: str
    qty: Decimal
    uom: str
    rate: Decimal
    amount: Decimal
    cost_center: str
    received_qty: Decimal
    billed_amt: Decimal


class Receipt(_Model):
    receipt_no: str
    po_no: str
    po_line_no: int
    receipt_date: date
    accepted_qty: Decimal
    rejected_qty: Decimal
    uom: str


class PriceAgreement(_Model):
    agreement_no: str
    supplier_id: str
    item_code: str
    rate: Decimal
    valid_from: date
    valid_to: date

    def valid_on(self, d: date) -> bool:
        return self.valid_from <= d <= self.valid_to


class ExistingInvoice(_Model):
    """A Purchase Invoice already submitted in the ERP (docstatus 1)."""

    pinv_no: str
    supplier_id: str
    bill_no: str
    bill_date: date
    posting_date: date
    po_no: str | None = None
    po_line_no: int | None = None
    description: str
    net_amount: Decimal
    tax_rate: int
    tax_amount: Decimal
    grand_total: Decimal
    ledger_id: str
    cost_center: str
    docstatus: int = 1


class DebitNote(_Model):
    debit_note_no: str
    supplier_id: str
    return_against: str
    date: date
    reason: str
    net_amount: Decimal
    tax_rate: int
    grand_total: Decimal


class HistoryRecord(_Model):
    """A past human-approved coding decision (the agent's precedent)."""

    hist_id: str
    supplier_id: str
    bill_date: date
    description: str
    amount: Decimal
    ledger_id: str
    cost_center: str
    treatment: str
    approved_by: str


# --------------------------------------------------------------------------- incoming invoices


class InvoiceLine(_Model):
    line_no: int = Field(ge=1)
    po_line_no: int | None = None
    description: str = Field(min_length=1)
    hsn_sac: str | None = None
    qty: Decimal = Field(gt=0)
    uom: str
    rate: Decimal = Field(ge=0)
    amount: Decimal = Field(ge=0)
    tax_rate: int = Field(ge=0, le=28)
    tax_amount: Decimal = Field(ge=0)
    service_start: date | None = None
    service_end: date | None = None

    @property
    def is_service(self) -> bool:
        return bool(self.hsn_sac) and self.hsn_sac.startswith("99")


class Invoice(_Model):
    """An incoming vendor invoice exactly as printed (G1 schema check happens here)."""

    invoice_id: str
    source_file: str | None = None
    received_at: str | None = None
    supplier_name: str = Field(min_length=1)
    supplier_tax_id: str | None = None
    bill_no: str = Field(min_length=1)
    bill_date: date
    due_date: date | None = None
    posting_date: date | None = None
    currency: str = Field(pattern=r"^[A-Z]{3}$")
    po_no: str | None = None
    bank_account: str | None = None
    ifsc: str | None = None
    subtotal: Decimal = Field(ge=0)
    tax_total: Decimal = Field(ge=0)
    grand_total: Decimal = Field(gt=0)
    lines: list[InvoiceLine] = Field(min_length=1)

    @model_validator(mode="after")
    def _line_numbers(self):
        nos = [l.line_no for l in self.lines]
        if nos != list(range(1, len(nos) + 1)):
            raise ValueError(f"line numbers must be 1..n, got {nos}")
        return self

    @property
    def computed_subtotal(self) -> Decimal:
        return q2(sum((l.amount for l in self.lines), Decimal("0")))

    @property
    def computed_tax_total(self) -> Decimal:
        return q2(sum((l.tax_amount for l in self.lines), Decimal("0")))
