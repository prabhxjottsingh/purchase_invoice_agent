"""Guardrails on deliberately bad proposals: the model proposes, code disposes."""

import pytest

from purchase_invoice_agent.guardrails import validate_coding
from purchase_invoice_agent.models import Invoice
from purchase_invoice_agent.state import State

SEARCH_CALL = [{"tool": "search_coding_history", "args": {}, "output": [{"hist_id": "HIST-005"}]}]


@pytest.fixture
def ctx(ingested, pipeline, md, policy):
    pipeline._precheck("INV-0001", State.RECEIVED, "test")   # pre-checks only, no agent
    rec = ingested.get_invoice("INV-0001")

    def check(line: dict, action="propose", tool_calls=SEARCH_CALL, author="agent"):
        base = {"line_no": 1, "ledger_id": "IT-CLOUD", "cost_center": "ENG", "treatment": "expense", "confidence": 0.9,
                "evidence": [{"type": "history", "ref": "HIST-005", "why": "same service"}], "reasoning": ""}
        payload = {"action": action, "lines": [base | line] if line is not None else []}
        return validate_coding(Invoice.model_validate(rec["data"]), "SUP-001", payload, author=author, tool_calls=tool_calls,
                               precheck=ingested.get_checks("INV-0001", "precheck"), baseline=ingested.get_baseline("INV-0001"),
                               store=ingested, md=md, policy=policy)
    return check


def codes(res):
    return {f.code for f in res.findings}


def test_good_proposal_passes(ctx):
    res = ctx({})
    assert res.route == State.READY_FOR_APPROVAL and not res.findings and res.coding_trust > 0.95


@pytest.mark.parametrize("line,code", [
    ({"ledger_id": "EXPENSES"}, "M2"),                                   # group account
    ({"ledger_id": "RENT-OLD-OFFICE"}, "M2"),                            # frozen
    ({"ledger_id": "TRAVEL-LEGACY"}, "M2"),                              # disabled
    ({"ledger_id": "NO-SUCH"}, "M2"),                                    # doesn't exist
    ({"ledger_id": "CREDITORS"}, "M2"),                                  # payable, not an expense
    ({"ledger_id": "FA-IT-EQUIP", "treatment": "expense"}, "M2"),        # asset account, expense treatment
    ({"ledger_id": "IT-CLOUD", "treatment": "fixed_asset"}, "M2"),       # expense account, asset treatment
    ({"cost_center": "CORP"}, "M3"),                                     # group cost center
    ({"cost_center": "OLD-PROJ"}, "M3"),                                 # disabled
    ({"cost_center": None}, "M3"),
    ({"evidence": [{"type": "history", "ref": "HIST-777", "why": "made up"}]}, "M4"),
])
def test_bad_proposals_go_to_review(ctx, line, code):
    res = ctx(line)
    assert code in codes(res) and res.route == State.NEEDS_REVIEW
    assert res.coding_trust <= 0.3


def test_schema_violations(ctx):
    assert "M1" in codes(ctx({"secret_field": 1}))          # extra field
    assert "M1" in codes(ctx({"confidence": 7}))            # out of range
    assert "M1" in codes(ctx(None))                         # line missing


def test_uncited_history_is_caught_even_if_the_record_exists(ctx):
    """HIST-001 exists in the data, but no tool returned it in this run, so the agent can't have seen it."""
    res = ctx({"evidence": [{"type": "history", "ref": "HIST-001", "why": "real but not retrieved"}]})
    assert "M4" in codes(res)


def test_people_are_held_to_ledger_rules_too(ctx):
    res = ctx({"ledger_id": "RENT-OLD-OFFICE", "evidence": []}, action="edit", tool_calls=[], author="priya")
    assert "M2" in codes(res) and res.route == State.NEEDS_REVIEW


def test_human_decision_needs_no_citations(ctx):
    res = ctx({"evidence": []}, action="edit", tool_calls=[], author="priya")
    assert res.route == State.READY_FOR_APPROVAL and res.coding_trust == 1.0
