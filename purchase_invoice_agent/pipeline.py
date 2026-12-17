"""`process`: moves an invoice as far as it can go on its own. Later steps extend this (agents, trust)."""

from __future__ import annotations

from dataclasses import dataclass

from .baseline import baseline_coding
from .config import Policy
from .erp import ERP
from .masterdata import MasterData
from .models import Invoice
from .prechecks import PrecheckResult, run_prechecks
from .state import State, transition
from .store import Store


@dataclass(frozen=True)
class ProcessOutcome:
    invoice_id: str
    from_state: str
    to_state: str
    codes: tuple[str, ...] = ()
    note: str = ""


class Pipeline:
    def __init__(self, store: Store, md: MasterData, policy: Policy, erp: ERP):
        self.store, self.md, self.policy, self.erp = store, md, policy, erp

    def process(self, invoice_id: str, actor: str = "system") -> ProcessOutcome:
        rec = self.store.get_invoice(invoice_id)
        if rec is None:
            raise KeyError(invoice_id)
        state = State(rec["state"])
        if state in (State.RECEIVED, State.BLOCKED):
            return self._precheck(invoice_id, rec, state, actor)
        self.store.append_event("process_noop", {"state": state.value}, actor=actor, invoice_id=invoice_id)
        return ProcessOutcome(invoice_id, state.value, state.value, note="nothing to do in this state yet")

    def process_all(self, actor: str = "system") -> list[ProcessOutcome]:
        return [self.process(r["id"], actor) for r in self.store.list_invoices() if r["state"] in (State.RECEIVED.value, State.BLOCKED.value)]

    # ------------------------------------------------------------------
    def _precheck(self, invoice_id: str, rec: dict, state: State, actor: str) -> ProcessOutcome:
        inv = Invoice.model_validate(rec["data"])
        res: PrecheckResult = run_prechecks(inv, invoice_id, self.store, self.md, self.policy, self.erp)
        route = res.route
        with self.store.tx():
            self.store.set_supplier(invoice_id, res.supplier.supplier_id if res.supplier else None)
            self.store.replace_checks(invoice_id, [f.to_dict() for f in res.findings])
            if res.supplier:
                self.store.save_baseline(invoice_id, baseline_coding(inv, res.supplier.supplier_id, self.md))
            self.store.append_event("prechecks_run", {
                "supplier_id": res.supplier.supplier_id if res.supplier else None,
                "findings": [f.to_dict() for f in res.findings],
                "three_way_match": res.match.to_dict() if res.match else None,
                "route": route.value,
            }, actor=actor, invoice_id=invoice_id)
            if state == State.BLOCKED and route == State.BLOCKED:
                self.store.append_event("still_blocked", {"reason": res.reason()}, actor=actor, invoice_id=invoice_id)
                return ProcessOutcome(invoice_id, state.value, state.value, tuple(res.codes), res.reason())
            transition(self.store, invoice_id, route, actor, res.reason(), codes=res.codes)
        return ProcessOutcome(invoice_id, state.value, route.value, tuple(res.codes), res.reason())
