"""Paths and the policy file (data/policy.yaml)."""

from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from pathlib import Path

import yaml
from pydantic import BaseModel

REPO_ROOT = Path(__file__).resolve().parents[1]


@dataclass(frozen=True)
class Settings:
    data_dir: Path
    home: Path  # runtime state: SQLite system of record + mock ERP database

    @property
    def db_path(self) -> Path:
        return self.home / "pia.db"

    @property
    def erp_db_path(self) -> Path:
        return self.home / "mock_erp.db"

    @classmethod
    def from_env(cls, data_dir: Path | None = None, home: Path | None = None) -> "Settings":
        return cls(
            data_dir=Path(data_dir or os.environ.get("PIA_DATA_DIR") or REPO_ROOT / "data"),
            home=Path(home or os.environ.get("PIA_HOME") or REPO_ROOT / "var"),
        )


# --------------------------------------------------------------------------- policy


class AccountingPeriod(BaseModel):
    name: str
    start: date
    end: date
    closed: bool


class Buying(BaseModel):
    po_required: bool
    pr_required: bool


class Matching(BaseModel):
    price_tolerance_pct: Decimal
    qty_tolerance_pct: Decimal
    over_billing_allowance_pct: Decimal
    amount_tolerance: Decimal
    freight_limit: Decimal
    price_increase_buyer_confirm_pct: Decimal
    stale_hold_days: int


class Duplicates(BaseModel):
    soft_window_days: int


class Coding(BaseModel):
    capitalization_threshold: Decimal
    capex_hsn_chapters: list[int]
    capex_asset_accounts: dict[int, str]
    default_cost_center: str
    similarity_min: float
    ambiguous_share_max: float
    deferred_expense_min_months: int
    step_budget: int
    history_top_k: int


class Approval(BaseModel):
    approval_limit: Decimal
    approver_role: str
    senior_approver_role: str


class Extraction(BaseModel):
    prompt_version: str
    roles: list[str]
    verifier_b_on_demand: bool
    high_value_threshold: Decimal
    field_weights: dict[str, int]
    description_similarity_min: float
    supplier_name_similarity_min: float


class Trust(BaseModel):
    cross_check_caps: dict[str, float]
    coding_policy_cap: float
    investigation: dict[str, float]
    tiers: dict[str, float]
    est_review_minutes: dict[str, float]


class Policy(BaseModel):
    company: str
    currency: str
    as_of_date: date
    date_format_hint: str
    fiscal_year: dict
    accounting_periods: list[AccountingPeriod]
    buying: Buying
    matching: Matching
    duplicates: Duplicates
    coding: Coding
    approval: Approval
    extraction: Extraction
    trust: Trust

    def is_period_closed(self, d: date) -> bool:
        return any(p.closed and p.start <= d <= p.end for p in self.accounting_periods)


def load_policy(data_dir: Path) -> Policy:
    with (data_dir / "policy.yaml").open(encoding="utf-8") as f:
        return Policy.model_validate(yaml.safe_load(f))
