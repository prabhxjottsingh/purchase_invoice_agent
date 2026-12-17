"""Wires settings, policy, master data, the store and the ERP together."""

from __future__ import annotations

from dataclasses import dataclass
from functools import cached_property

from .config import Policy, Settings, load_policy
from .erp import MockERP
from .masterdata import MasterData
from .pipeline import Pipeline
from .posting import PostingService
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
    def pipeline(self) -> Pipeline:
        return Pipeline(self.store, self.md, self.policy, self.erp)

    @cached_property
    def posting(self) -> PostingService:
        return PostingService(self.store, self.erp, self.md, self.policy)

    def close(self) -> None:
        for name in ("store", "erp"):
            if name in self.__dict__:
                self.__dict__[name].close()
