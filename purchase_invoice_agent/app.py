"""Wires settings, policy, master data, the store, the model and the ERP together."""

from __future__ import annotations

import json
from dataclasses import dataclass
from functools import cached_property

from .config import Policy, Settings, load_policy
from .erp import MockERP
from .masterdata import MasterData
from .pipeline import Pipeline
from .posting import PostingService
from .providers.stub import StubCodingModel
from .review import ReviewService
from .store import Store


@dataclass
class App:
    settings: Settings

    @cached_property
    def policy(self) -> Policy:
        return load_policy(self.settings.data_dir)

    @cached_property
    def md(self) -> MasterData:
        return MasterData.load(self.settings.data_dir)

    @cached_property
    def store(self) -> Store:
        return Store(self.settings.db_path)

    @cached_property
    def erp(self) -> MockERP:
        return MockERP(self.settings.erp_db_path, self.md, self.policy.as_of_date)

    @cached_property
    def agent_fixtures(self) -> dict:
        p = self.settings.data_dir / "agent_fixtures.json"
        return json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}

    @cached_property
    def coding_model(self) -> StubCodingModel:
        c = self.policy.coding
        return StubCodingModel(self.agent_fixtures.get("coding", {}), c.similarity_min, c.ambiguous_share_max)

    @cached_property
    def pipeline(self) -> Pipeline:
        return Pipeline(self.store, self.md, self.policy, self.erp, self.coding_model)

    @cached_property
    def review(self) -> ReviewService:
        return ReviewService(self.store, self.md, self.policy)

    @cached_property
    def posting(self) -> PostingService:
        return PostingService(self.store, self.erp, self.md, self.policy)

    def close(self) -> None:
        for name in ("store", "erp"):
            if name in self.__dict__:
                self.__dict__[name].close()
