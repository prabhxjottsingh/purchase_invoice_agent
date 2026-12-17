from __future__ import annotations

import itertools
import json
from pathlib import Path

import pytest

from purchase_invoice_agent.config import load_policy
from purchase_invoice_agent.erp import MockERP
from purchase_invoice_agent.intake import ingest_structured
from purchase_invoice_agent.masterdata import MasterData
from purchase_invoice_agent.pipeline import Pipeline
from purchase_invoice_agent.posting import PostingService
from purchase_invoice_agent.providers.stub import StubCodingModel
from purchase_invoice_agent.review import ReviewService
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


@pytest.fixture(scope="session")
def coding_model(data_dir, policy):
    fixtures = json.loads((data_dir / "agent_fixtures.json").read_text(encoding="utf-8"))["coding"]
    return StubCodingModel(fixtures, policy.coding.similarity_min, policy.coding.ambiguous_share_max)


@pytest.fixture
def pipeline(store, md, policy, erp, coding_model):
    return Pipeline(store, md, policy, erp, coding_model)


@pytest.fixture
def review(store, md, policy):
    return ReviewService(store, md, policy)


@pytest.fixture
def ingested(store, data_dir):
    ingest_structured(store, data_dir / "invoices")
    return store
