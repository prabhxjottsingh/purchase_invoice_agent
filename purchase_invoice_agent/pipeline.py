"""`process`: moves an invoice as far as the system can take it on its own.

RECEIVED / BLOCKED -> pre-checks -> PRECHECKED -> coding agent + guardrails -> READY_FOR_APPROVAL | NEEDS_REVIEW
Extension points from the HLD: the PDF extraction ensemble runs before pre-checks (RECEIVED -> EXTRACTING),
and the mismatch investigator handles invoices in INVESTIGATING (docs/HLD.md §5, §7).
"""

from __future__ import annotations

from dataclasses import dataclass

from .baseline import baseline_coding
from .coding import run_coding_stage
from .config import Policy
from .erp import ERP
from .masterdata import MasterData
from .models import Invoice
from .prechecks import PrecheckResult, run_prechecks
from .providers.base import ModelProvider
from .providers.stub import StubCodingModel
from .state import State, transition
from .store import Store

MOVABLE = (State.RECEIVED, State.BLOCKED, State.PRECHECKED)


@dataclass(frozen=True)
class ProcessOutcome:
    invoice_id: str
    from_state: str
    to_state: str
    codes: tuple[str, ...] = ()
    note: str = ""


class Pipeline:
    def __init__(self, store: Store, md: MasterData, policy: Policy, erp: ERP, model: ModelProvider | None = None):
        self.store, self.md, self.policy, self.erp = store, md, policy, erp
        self.model = model or StubCodingModel(similarity_min=policy.coding.similarity_min,
                                              ambiguous_share_max=policy.coding.ambiguous_share_max)

    def process(self, invoice_id: str, actor: str = "system") -> ProcessOutcome:
        rec = self.store.get_invoice(invoice_id)
        if rec is None:
            raise KeyError(invoice_id)
        start = State(rec["state"])
        if start not in MOVABLE:
            self.store.append_event("process_noop", {"state": start.value}, actor=actor, invoice_id=invoice_id)
            return ProcessOutcome(invoice_id, start.value, start.value, note="nothing the system can do on its own in this state")

        state, note, codes = start, "", ()
        if state in (State.RECEIVED, State.BLOCKED):
            state, note, codes = self._precheck(invoice_id, state, actor)
        if state == State.PRECHECKED:
            state, note = run_coding_stage(self.store, self.md, self.policy, self.model, invoice_id, actor)
            codes = tuple(sorted({c["code"] for c in self.store.get_checks(invoice_id)}))
        return ProcessOutcome(invoice_id, start.value, state.value, codes, note)

    def process_all(self, actor: str = "system") -> list[ProcessOutcome]:
        ids = [r["id"] for r in self.store.list_invoices() if State(r["state"]) in MOVABLE]
        return [self.process(i, actor) for i in ids]

    # ------------------------------------------------------------------
    def _precheck(self, invoice_id: str, state: State, actor: str) -> tuple[State, str, tuple[str, ...]]:
        rec = self.store.get_invoice(invoice_id)
        inv = Invoice.model_validate(rec["data"])
        res: PrecheckResult = run_prechecks(inv, invoice_id, self.store, self.md, self.policy, self.erp)
        route = res.route
        with self.store.tx():
            self.store.set_supplier(invoice_id, res.supplier.supplier_id if res.supplier else None)
            self.store.replace_checks(invoice_id, [f.to_dict() for f in res.findings], stage="precheck")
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
                return state, res.reason(), tuple(res.codes)
            transition(self.store, invoice_id, route, actor, res.reason(), codes=res.codes)
        return route, res.reason(), tuple(res.codes)
