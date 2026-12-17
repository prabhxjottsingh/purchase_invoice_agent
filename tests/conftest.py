from __future__ import annotations

import itertools
from pathlib import Path

import pytest

from purchase_invoice_agent.config import load_policy
from purchase_invoice_agent.erp import MockERP
from purchase_invoice_agent.masterdata import MasterData
from purchase_invoice_agent.posting import PostingService
from purchase_invoice_agent.store import Store

DATA = Path(__file__).resolve().parents[1] / "data"


@pytest.fixture(scope="session")
def data_dir() -> Path:
    return DATA


@pytest.fixture(scope="session")
def policy(data_dir):
    return load_policy(data_dir)


@pytest.fixture(scope="session")
def md(data_dir):
    return MasterData.load(data_dir)


@pytest.fixture
def clock():
    """Deterministic, strictly increasing timestamps."""
    counter = itertools.count()

    def tick() -> str:
        n = next(counter)
        return f"2026-12-17T{10 + n // 3600:02d}:{n // 60 % 60:02d}:{n % 60:02d}+00:00"

    return tick


@pytest.fixture
def store(tmp_path, clock):
    s = Store(tmp_path / "pia.db", clock=clock)
    yield s
    s.close()


@pytest.fixture
def erp(tmp_path, md, policy):
    e = MockERP(tmp_path / "mock_erp.db", md, policy.as_of_date)
    yield e
    e.close()


@pytest.fixture
def posting(store, erp, md, policy):
    return PostingService(store, erp, md, policy)
