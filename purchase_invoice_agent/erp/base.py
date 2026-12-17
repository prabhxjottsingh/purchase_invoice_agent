"""The ERP contract, shaped like ERPNext's Purchase Invoice (items, taxes, docstatus) and GL Entry."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Protocol

from pydantic import BaseModel, ConfigDict


class ERPError(Exception):
    """Any failure talking to the ERP."""


class ERPTimeout(ERPError):
    """The call didn't return. The document may or may not have been created: always reconcile by idempotency key."""


class ERPValidationError(ERPError):
    """The ERP refused the document (like an ERPNext validation error on submit)."""


class PIItem(BaseModel):
    model_config = ConfigDict(frozen=True)
    item_code: str | None = None
    description: str
    qty: Decimal
    uom: str
    rate: Decimal
    amount: Decimal
    expense_account: str
    cost_center: str
    po_no: str | None = None
    po_line_no: int | None = None


class PITax(BaseModel):
    model_config = ConfigDict(frozen=True)
    account_head: str
    rate: Decimal
    tax_amount: Decimal


class PurchaseInvoiceDraft(BaseModel):
    """What we ask the ERP to submit. Amounts always come from the verified invoice, never from a model."""

    model_config = ConfigDict(frozen=True)
    supplier: str
    bill_no: str
    bill_date: date
    posting_date: date
    due_date: date | None = None
    currency: str
    items: list[PIItem]
    taxes: list[PITax]
    net_total: Decimal
    total_taxes_and_charges: Decimal
    grand_total: Decimal
    remarks: str = ""


class GLEntry(BaseModel):
    model_config = ConfigDict(frozen=True)
    account: str
    cost_center: str | None = None
    debit: Decimal
    credit: Decimal
    party: str | None = None


class ERPDocument(BaseModel):
    model_config = ConfigDict(frozen=True)
    name: str                 # e.g. PINV-2026-01041
    docstatus: int            # 1 = submitted
    supplier: str
    bill_no: str
    bill_date: date
    grand_total: Decimal
    idempotency_key: str | None
    gl_entries: list[GLEntry]


class ERP(Protocol):
    def get_by_key(self, idempotency_key: str) -> ERPDocument | None: ...

    def find_by_supplier_bill(self, supplier: str, bill_no: str) -> list[ERPDocument]: ...

    def find_by_supplier(self, supplier: str) -> list[ERPDocument]: ...

    def billed_amount(self, po_no: str, po_line_no: int) -> Decimal: ...

    def submit_purchase_invoice(self, draft: PurchaseInvoiceDraft, idempotency_key: str) -> ERPDocument: ...
