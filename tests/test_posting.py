"""Posting guardrails (W2, W5) and the retry path R1-R4 from the HLD."""

from decimal import Decimal

import pytest

from purchase_invoice_agent.intake import ingest_structured
from purchase_invoice_agent.posting import NotPostable
from purchase_invoice_agent.state import State, transition

CODING = {"lines": [{"line_no": 1, "ledger_id": "IT-CLOUD", "cost_center": "ENG", "treatment": "expense"}]}


@pytest.fixture
def approved(store, data_dir):
    """INV-0001 taken through the lifecycle to APPROVED by hand (the agents arrive in later steps)."""
    ingest_structured(store, data_dir / "invoices")
    iid = "INV-0001"
    store.set_supplier(iid, "SUP-001")
    for s in (State.PRECHECKED, State.AGENT_RUNNING):
        transition(store, iid, s, "test", s.value)
    dec = store.add_decision(iid, "agent", "propose", CODING)
    transition(store, iid, State.READY_FOR_APPROVAL, "test", "proposal valid")
    store.add_approval(iid, dec["id"], dec["decision_hash"], "ravi", "finance_approver")
    transition(store, iid, State.APPROVED, "ravi", "approved")
    return iid


def test_post_creates_one_balanced_purchase_invoice(posting, erp, store, approved):
    res = posting.post(approved)
    assert res.status == "posted" and res.pi_number == "PINV-2026-01041"
    assert store.get_invoice(approved)["state"] == "POSTED"
    doc = erp.get_by_key(store.get_posting(approved)["idempotency_key"])
    gl = {(g.account, g.cost_center, g.debit, g.credit) for g in doc.gl_entries}
    assert gl == {("IT-CLOUD", "ENG", Decimal("84000.00"), Decimal("0.00")),
                  ("INPUT-GST", None, Decimal("15120.00"), Decimal("0.00")),
                  ("CREDITORS", None, Decimal("0.00"), Decimal("99120.00"))}
    assert store.verify_chain() == (True, None)


def test_reposting_a_posted_invoice_is_a_noop(posting, erp, store, approved):
    posting.post(approved)
    n, calls = erp.count(), erp.submit_calls
    res = posting.post(approved)
    assert res.status == "already_posted" and erp.count() == n and erp.submit_calls == calls
    assert store.events(approved)[-1]["type"] == "post_noop"


def test_retry_after_timeout_reconciles_without_second_submit(posting, erp, store, approved):
    """R1-R4: the ERP saved the invoice but the call timed out. The retry must find it, not submit again."""
    erp.inject_fault("timeout_after_commit")
    first = posting.post(approved)
    assert first.status == "failed" and store.get_invoice(approved)["state"] == "POST_FAILED"
    n, calls = erp.count(), erp.submit_calls

    second = posting.post(approved)
    assert second.status == "reconciled" and erp.count() == n and erp.submit_calls == calls
    assert store.get_invoice(approved)["state"] == "POSTED"
    states = [(e["payload"]["from"], e["payload"]["to"]) for e in store.events(approved) if e["type"] == "state_changed"][-4:]
    assert states == [("APPROVED", "POSTING"), ("POSTING", "POST_FAILED"), ("POST_FAILED", "POSTING"), ("POSTING", "POSTED")]
    assert store.get_posting(approved)["attempts"] == 2


def test_retry_after_timeout_before_commit_submits_once(posting, erp, approved):
    erp.inject_fault("timeout_before_commit")
    assert posting.post(approved).status == "failed"
    before = erp.count()
    assert posting.post(approved).status == "posted"
    assert erp.count() == before + 1


def test_interrupted_posting_state_is_recoverable(posting, erp, store, approved):
    """A crash after R1 leaves the invoice in POSTING; running post again finishes the job."""
    transition(store, approved, State.POSTING, "test", "simulated crash after R1")
    assert posting.post(approved).status == "posted"


def test_cannot_post_without_approval(posting, store, data_dir):
    ingest_structured(store, data_dir / "invoices")
    with pytest.raises(NotPostable, match="only APPROVED"):
        posting.post("INV-0001")


def test_new_decision_after_approval_blocks_posting(posting, store, approved):
    """W2: approval is bound to one decision; a later edit invalidates it."""
    store.add_decision(approved, "priya", "edit", {"lines": [{"line_no": 1, "ledger_id": "GEN-EXP", "cost_center": "ENG"}]})
    with pytest.raises(NotPostable, match="W2"):
        posting.post(approved)


def test_changed_invoice_content_blocks_posting(posting, store, approved):
    """W2: approval also binds the amounts it was given for."""
    store.conn.execute("UPDATE invoices SET content_sha256 = 'tampered' WHERE id = ?", (approved,))
    with pytest.raises(NotPostable, match="W2"):
        posting.post(approved)


def test_erp_validation_error_fails_safely(posting, erp, store, approved):
    erp.inject_fault("validation_error")
    res = posting.post(approved)
    assert res.status == "failed" and "simulated validation" in res.error
    assert store.get_invoice(approved)["state"] == "POST_FAILED"
    assert posting.post(approved).status == "posted"
