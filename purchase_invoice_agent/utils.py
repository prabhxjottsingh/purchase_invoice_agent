"""Small shared helpers: canonical JSON, hashing, money and identifier normalization."""

from __future__ import annotations

import hashlib
import json
import re
from datetime import date, datetime
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from pydantic import BaseModel

CENT = Decimal("0.01")


def q2(value: Decimal | int | str) -> Decimal:
    """Round to 2 decimal places, half up (accounting rounding)."""
    return Decimal(str(value)).quantize(CENT, rounding=ROUND_HALF_UP)


def inr(value) -> str:
    """Indian digit grouping: 192000 -> '₹1,92,000', 11355.93 -> '₹11,355.93'."""
    v = q2(value)
    whole, frac = f"{abs(v):.2f}".split(".")
    if len(whole) > 3:
        head, tail, groups = whole[:-3], whole[-3:], []
        while len(head) > 2:
            groups.insert(0, head[-2:])
            head = head[:-2]
        whole = ",".join(([head] if head else []) + groups + [tail])
    return f"{'-' if v < 0 else ''}₹{whole}" + ("" if frac == "00" else f".{frac}")


def _json_default(obj: Any) -> Any:
    if isinstance(obj, Decimal):
        return format(obj, "f")
    if isinstance(obj, (date, datetime)):
        return obj.isoformat()
    if isinstance(obj, (set, frozenset)):
        return sorted(obj)
    if isinstance(obj, BaseModel):
        return obj.model_dump(mode="json")
    raise TypeError(f"not JSON serializable: {type(obj).__name__}")


def canonical_json(obj: Any) -> str:
    """Stable JSON (sorted keys, no whitespace) used for hashing and storage."""
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=_json_default)


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def norm_bill_no(bill_no: str) -> str:
    """'NCS/2026/1021', 'NCS-2026-1021' and 'ncs 2026 1021' all normalize to 'NCS20261021'."""
    return re.sub(r"[\s\-/]", "", bill_no or "").upper()


def idempotency_key(company: str, supplier_id: str, bill_no: str) -> str:
    """One key per (company, supplier, invoice number): the ERP accepts each key once (HLD posting idempotency)."""
    return sha256_text(f"{company}|{supplier_id}|{norm_bill_no(bill_no)}")[:32]


_LEGAL_SUFFIXES =re.compile(r"\b(private limited|pvt\.? ltd\.?|limited|ltd\.?|llp|inc\.?|gmbh)\b", re.IGNORECASE)


def norm_name(name: str) -> str:
    """Case-fold, drop legal suffixes and punctuation: 'Nimbus Cloud Services Pvt. Ltd.' -> 'nimbus cloud services'."""
    s = _LEGAL_SUFFIXES.sub(" ", (name or "").lower())
    s = re.sub(r"[^a-z0-9]+", " ", s)
    return " ".join(s.split())
