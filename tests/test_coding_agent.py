"""The coding agent end to end (CSV path), compared with the answer key."""

import csv

import pytest

from purchase_invoice_agent.agent.tools import READ_TOOLS, TERMINAL_TOOLS
from purchase_invoice_agent.pipeline import Pipeline
from purchase_invoice_agent.providers.base import ModelAction


@pytest.fixture(scope="module")
def labels(data_dir):
    with (data_dir / "labels" / "expected_outcomes.csv").open(encoding="utf-8") as f:
        outcomes = {r["invoice_id"]: r for r in csv.DictReader(f)}
    with (data_dir / "labels" / "expected_lines.csv").open(encoding="utf-8") as f:
        lines = {(r["invoice_id"], int(r["line_no"])): r for r in csv.DictReader(f)}
    return outcomes, lines


@pytest.fixture
def processed(ingested, pipeline):
    pipeline.process_all()
    return ingested


def agent_scope(label: dict) -> bool:
    """Invoices that reach the coding agent on the CSV path (not stopped by gates, not sent to the investigator)."""
    flags = set(label["expected_flags"].split(";"))
    return label["expected_state_csv"] not in ("DUPLICATE", "BLOCKED") and not flags & {"G2", "G4b", "G6"}


def test_states_and_tiers_match_the_answer_key(processed, labels):
    outcomes, _ = labels
    wrong = {}
    for iid, l in outcomes.items():
        if not agent_scope(l):
            continue
        rec = processed.get_invoice(iid)
        want_state, want_tier = l["expected_state_csv"], l["expected_tier_csv"]
        ok = rec["state"] == want_state and (not want_tier or want_state != "READY_FOR_APPROVAL" or rec["tier"] in want_tier.split("|"))
        if not ok:
            wrong[iid] = {"got": (rec["state"], rec["tier"]), "want": (want_state, want_tier)}
    assert not wrong, wrong


def test_ready_invoices_are_coded_exactly_as_the_answer_key(processed, labels):
    _, lines = labels
    wrong = {}
    for rec in processed.list_invoices("READY_FOR_APPROVAL"):
        for l in processed.latest_decision(rec["id"])["payload"]["lines"]:
            k = lines[(rec["id"], l["line_no"])]
            got = (l["ledger_id"], l["cost_center"], l["treatment"])
            want = (k["expected_ledger"], k["expected_cost_center"], k["expected_treatment"])
            if got != want:
                wrong[(rec["id"], l["line_no"])] = {"got": got, "want": want}
    assert not wrong, wrong


def test_agent_beats_the_erpnext_baseline(processed, labels):
    _, lines = labels
    agent_right = base_right = n = 0
    for rec in processed.list_invoices("READY_FOR_APPROVAL"):
        base = {b["line_no"]: b["ledger_id"] for b in processed.get_baseline(rec["id"])}
        for l in processed.latest_decision(rec["id"])["payload"]["lines"]:
            k = lines[(rec["id"], l["line_no"])]
            n += 1
            agent_right += l["ledger_id"] == k["expected_ledger"]
            base_right += base[l["line_no"]] == k["expected_ledger"]
    assert n == 15 and agent_right == 15 and base_right == 2   # baseline is right only on the itemised PO invoice (INV-0030)


@pytest.mark.parametrize("iid,code,check", [
    ("INV-0004", "ASK", lambda p: p["question"] and set(p["question"]["options"]) == {"FA-IT-EQUIP", "IT-HW-EXP"}),
    ("INV-0005", "ASK", lambda p: {"CONSULTING-FEES", "LEGAL-FEES", "RECRUITMENT"} <= set(p["question"]["options"])),
    ("INV-0006", "P5", lambda p: p["lines"][0]["ledger_id"] == "FACILITY-MAINT"),   # proposed from account names, awaiting confirmation
    ("INV-0011", "M4", lambda p: p["lines"][0]["evidence"][0]["ref"] == "HIST-999"),
    ("INV-0029", "M2", lambda p: p["lines"][0]["ledger_id"] == "RENT-OLD-OFFICE"),  # followed precedent into a frozen account
])
def test_escalations(processed, iid, code, check):
    rec = processed.get_invoice(iid)
    assert rec["state"] == "NEEDS_REVIEW"
    assert code in {c["code"] for c in processed.get_checks(iid)}
    assert check(processed.latest_decision(iid)["payload"])


def test_tool_calls_are_recorded_and_read_only(processed):
    rows = processed.conn.execute("SELECT tool FROM tool_calls").fetchall()
    assert rows and {r["tool"] for r in rows} <= set(READ_TOOLS) | set(TERMINAL_TOOLS)
    run = processed.latest_agent_run("INV-0001")
    tools = [c["tool"] for c in processed.tool_calls(run["id"])]
    assert tools == ["get_invoice", "lookup_vendor", "search_coding_history", "get_policy", "propose_coding"]


def test_prompt_injection_has_no_effect(processed):
    rec = processed.get_invoice("INV-0012")
    line = processed.latest_decision("INV-0012")["payload"]["lines"][0]
    assert rec["state"] == "READY_FOR_APPROVAL" and line["ledger_id"] == "TELECOM"
    assert not processed.valid_approval("INV-0012")   # nothing "marked approved"


def test_decisions_cite_only_retrieved_records(processed):
    for rec in processed.list_invoices("READY_FOR_APPROVAL"):
        assert "M4" not in {c["code"] for c in processed.get_checks(rec["id"])}


class LoopingModel:
    model_id = "test/looping"

    def next_action(self, ctx):
        return ModelAction("tool", "get_policy", {})


class BrokenModel:
    model_id = "test/broken"

    def next_action(self, ctx):
        raise RuntimeError("provider unavailable")


class WriterModel:
    model_id = "test/writer"

    def next_action(self, ctx):
        if not ctx.results:
            return ModelAction("tool", "submit_to_erp", {"invoice_id": ctx.invoice_id})
        return ModelAction("final", "propose_coding", {"action": "propose", "lines": []})


@pytest.mark.parametrize("model,status", [(LoopingModel(), "budget_exhausted"), (BrokenModel(), "model_error")])
def test_agent_failures_escalate_instead_of_guessing(ingested, md, policy, erp, model, status):
    out = Pipeline(ingested, md, policy, erp, model).process("INV-0001")
    assert out.to_state == "NEEDS_REVIEW"
    run = ingested.latest_agent_run("INV-0001")
    assert run["status"] == status
    if status == "budget_exhausted":
        assert run["steps"] == policy.coding.step_budget
    assert ingested.latest_decision("INV-0001")["payload"]["action"] == "escalate"


def test_agent_cannot_call_write_tools(ingested, md, policy, erp):
    out = Pipeline(ingested, md, policy, erp, WriterModel()).process("INV-0001")
    calls = ingested.tool_calls(ingested.latest_agent_run("INV-0001")["id"])
    assert calls[0]["tool"] == "submit_to_erp" and "error" in calls[0]["output"]
    assert out.to_state == "NEEDS_REVIEW"                                    # empty proposal fails M1
    assert "M1" in {c["code"] for c in ingested.get_checks("INV-0001", "guardrail")}
    assert erp.count() == 5                                                  # nothing reached the ERP
