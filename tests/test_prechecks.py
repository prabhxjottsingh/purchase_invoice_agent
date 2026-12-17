"""Pre-checks over the whole dataset, compared with the answer key in data/labels/."""

import csv
from datetime import date

import pytest

from purchase_invoice_agent.intake import ingest_structured
from purchase_invoice_agent.pipeline import Pipeline

DETERMINISTIC = {"G2", "G3", "G4", "G4b", "G5", "G6", "G7", "X1", "X2", "X3", "X5", "P1", "P2", "P3", "P5"}


@pytest.fixture(scope="module")
def labels(data_dir):
    with (data_dir / "labels" / "expected_outcomes.csv").open(encoding="utf-8") as f:
        return {r["invoice_id"]: r for r in csv.DictReader(f)}


@pytest.fixture
def processed(store, md, policy, erp, data_dir):
    ingest_structured(store, data_dir / "invoices")
    pipe = Pipeline(store, md, policy, erp)
    return {o.invoice_id: o for o in pipe.process_all()}, pipe


def expected_precheck_route(label: dict) -> str:
    """Where the CSV-path invoice should stand after pre-checks (before any agent runs)."""
    final = label["expected_state_csv"]
    flags = set(label["expected_flags"].split(";"))
    if final in ("DUPLICATE", "BLOCKED"):
        return final
    if flags & {"G2", "G4b"}:
        return "NEEDS_REVIEW"
    if "G6" in flags:
        return "INVESTIGATING"
    return "PRECHECKED"


def precheck_route(store, iid: str) -> str:
    """The state the pre-checks sent the invoice to (from the audit trail; process may have moved it further since)."""
    for e in store.events(iid):
        if e["type"] == "state_changed" and e["payload"]["from"] == "RECEIVED":
            return e["payload"]["to"]
    return store.get_invoice(iid)["state"]


def test_every_invoice_routes_as_the_answer_key_says(processed, store, labels):
    wrong = {iid: (precheck_route(store, iid), expected_precheck_route(l))
             for iid, l in labels.items() if precheck_route(store, iid) != expected_precheck_route(l)}
    assert not wrong, wrong


def test_findings_match_the_answer_key(processed, store, labels):
    mismatches = {}
    for iid, l in labels.items():
        if l["expected_state_csv"] == "DUPLICATE" and "E6" in l["expected_flags"]:
            continue  # stopped at intake, never pre-checked
        got = {c["code"] for c in store.get_checks(iid, "precheck")} & DETERMINISTIC
        want = set(l["expected_flags"].split(";")) & DETERMINISTIC
        if got != want:
            mismatches[iid] = {"got": sorted(got), "want": sorted(want)}
    assert not mismatches, mismatches


def test_supplier_resolution(processed, store):
    assert store.get_invoice("INV-0025")["supplier_id"] == "SUP-016"   # no GSTIN, resolved by name
    assert store.get_invoice("INV-0028")["supplier_id"] is None        # unknown supplier


def test_duplicate_against_erp_uses_normalized_bill_no(processed, store):
    rec = store.get_invoice("INV-0008")
    assert rec["state"] == "DUPLICATE" and "PINV-2026-00981" in rec["state_reason"]


def test_reprocessing_is_a_noop(processed, store):
    outcomes, pipe = processed
    before = {r["id"]: r["state"] for r in store.list_invoices()}
    again = pipe.process("INV-0001")
    assert again.from_state == again.to_state == "READY_FOR_APPROVAL"
    assert {r["id"]: r["state"] for r in store.list_invoices()} == before


def test_blocked_invoice_is_released_when_the_hold_ends(store, md, policy, erp, data_dir):
    ingest_structured(store, data_dir / "invoices")
    Pipeline(store, md, policy, erp).process("INV-0009")
    assert store.get_invoice("INV-0009")["state"] == "BLOCKED"
    later = policy.model_copy(update={"as_of_date": date(2027, 2, 1)})   # Voltline's hold ends 2027-01-31
    out = Pipeline(store, md, later, erp).process("INV-0009")
    assert out.from_state == "BLOCKED"
    moves = [(e["payload"]["from"], e["payload"]["to"]) for e in store.events("INV-0009") if e["type"] == "state_changed"]
    assert ("BLOCKED", "PRECHECKED") in moves                      # released, then coded by the agent
    assert out.to_state == "READY_FOR_APPROVAL"                    # UPS repair -> REPAIRS-ELEC, like HIST-150


def test_still_blocked_stays_blocked_without_a_transition(store, md, policy, erp, data_dir):
    ingest_structured(store, data_dir / "invoices")
    pipe = Pipeline(store, md, policy, erp)
    pipe.process("INV-0009")
    n = len([e for e in store.events("INV-0009") if e["type"] == "state_changed"])
    out = pipe.process("INV-0009")
    assert out.to_state == "BLOCKED"
    assert len([e for e in store.events("INV-0009") if e["type"] == "state_changed"]) == n
    assert store.events("INV-0009")[-1]["type"] == "still_blocked"


def test_audit_chain_intact_after_processing(processed, store):
    assert store.verify_chain() == (True, None)
