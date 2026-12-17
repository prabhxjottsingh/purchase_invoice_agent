"""Human review and the full path: process -> answer/edit -> approve -> post. Plus the learning loop."""

from decimal import Decimal

import pytest

from purchase_invoice_agent.posting import NotPostable
from purchase_invoice_agent.review import ReviewError


@pytest.fixture
def processed(ingested, pipeline):
    pipeline.process_all()
    return ingested


def gl(erp, store, iid):
    doc = erp.get_by_key(store.get_posting(iid)["idempotency_key"])
    return {(g.account, g.debit, g.credit) for g in doc.gl_entries}


def test_handled_well_invoice_end_to_end(processed, review, posting, erp):
    """INV-0002: annual SaaS plan, coded to Prepaid from precedent, approved, posted."""
    assert processed.get_invoice("INV-0002")["tier"] == "GREEN"
    review.approve("INV-0002", "ravi")
    res = posting.post("INV-0002")
    assert res.status == "posted"
    assert gl(erp, processed, "INV-0002") == {("PREPAID-EXP", Decimal("216000.00"), Decimal("0.00")),
                                              ("INPUT-GST", Decimal("38880.00"), Decimal("0.00")),
                                              ("CREDITORS", Decimal("0.00"), Decimal("254880.00"))}
    assert processed.verify_chain() == (True, None)


def test_escalated_invoice_end_to_end(processed, review, posting, erp):
    """INV-0004: laptops above the capex threshold. The agent asks; finance answers; it's capitalized."""
    assert processed.get_invoice("INV-0004")["state"] == "NEEDS_REVIEW"
    res = review.answer("INV-0004", "priya", "FA-IT-EQUIP", reason="new-joiner laptops, capitalize")
    assert res["state"] == "READY_FOR_APPROVAL"
    line = processed.latest_decision("INV-0004")["payload"]["lines"][0]
    assert (line["ledger_id"], line["treatment"], line["cost_center"]) == ("FA-IT-EQUIP", "fixed_asset", "ENG")
    review.approve("INV-0004", "ravi")
    assert posting.post("INV-0004").status == "posted"
    assert ("FA-IT-EQUIP", Decimal("192000.00"), Decimal("0.00")) in gl(erp, processed, "INV-0004")
    versions = [(d["version"], d["author"], d["action"]) for d in
                [dict(r) for r in processed.conn.execute("SELECT version, author, action FROM decisions WHERE invoice_id='INV-0004' ORDER BY version")]]
    assert versions == [(1, "agent", "escalate"), (2, "priya", "answer")]


def test_frozen_account_precedent_is_fixed_by_an_edit(processed, review, posting):
    review.edit("INV-0029", "priya", 1, "old office closed; settle to current rent account", ledger_id="RENT")
    assert processed.get_invoice("INV-0029")["state"] == "READY_FOR_APPROVAL"
    review.approve("INV-0029", "ravi")
    assert posting.post("INV-0029").status == "posted"


def test_people_cant_post_to_a_frozen_account_either(processed, review):
    res = review.answer("INV-0005", "priya", "RENT-OLD-OFFICE", reason="wrong on purpose")
    assert res["state"] == "NEEDS_REVIEW" and "M2" in res["findings"]


def test_approval_limit_needs_a_senior_approver(processed, review):
    with pytest.raises(ReviewError, match="senior_approver"):
        review.approve("INV-0027", "ravi")
    assert review.approve("INV-0027", "meera")["role"] == "senior_approver"


def test_segregation_of_duties(processed, review):
    review.edit("INV-0001", "meera", 1, "move to finance cost center", cost_center="FIN")
    with pytest.raises(ReviewError, match="segregation of duties"):
        review.approve("INV-0001", "meera")
    review.approve("INV-0001", "ravi")


@pytest.mark.parametrize("user,msg", [("priya", "roles"), ("nobody", "unknown user"), ("arjun", "roles")])
def test_only_approvers_can_approve(processed, review, user, msg):
    with pytest.raises(ReviewError, match=msg):
        review.approve("INV-0001", user)


def test_cannot_approve_an_open_question(processed, review):
    with pytest.raises(ReviewError, match="READY_FOR_APPROVAL"):
        review.approve("INV-0004", "ravi")


def test_edit_after_approval_invalidates_it(processed, review, posting):
    review.approve("INV-0001", "ravi")
    review.edit("INV-0001", "priya", 1, "belongs to operations", cost_center="OPS")
    rec = processed.get_invoice("INV-0001")
    assert rec["state"] == "READY_FOR_APPROVAL" and processed.valid_approval("INV-0001") is None
    with pytest.raises(NotPostable):
        posting.post("INV-0001")
    review.approve("INV-0001", "ravi")
    assert posting.post("INV-0001").status == "posted"


def test_edit_needs_a_reason(processed, review):
    with pytest.raises(ReviewError, match="reason"):
        review.edit("INV-0001", "priya", 1, "", cost_center="OPS")


def test_reject(processed, review):
    with pytest.raises(ReviewError, match="reason"):
        review.reject("INV-0026", "ravi", "")
    review.reject("INV-0026", "ravi", "same courier period already billed on CC-7781")
    assert processed.get_invoice("INV-0026")["state"] == "REJECTED"


def test_learning_loop_turns_an_approval_into_precedent(store, data_dir, pipeline, review, posting):
    """Greenleaf has no history. Once finance confirms and posts INV-0006, its next invoice gets that precedent."""
    from purchase_invoice_agent.intake import ingest_structured
    ingest_structured(store, data_dir / "invoices")
    pipeline.process("INV-0006")
    assert "P5" in {c["code"] for c in store.get_checks("INV-0006")}
    review.edit("INV-0006", "priya", 1, "confirmed: housekeeping contract", ledger_id="FACILITY-MAINT")
    review.approve("INV-0006", "ravi")
    posting.post("INV-0006")
    assert [r["hist_id"] for r in store.learned_history()] == ["LRN-INV-0006-1"]

    pipeline.process("INV-0033")
    assert "P5" not in {c["code"] for c in store.get_checks("INV-0033")}     # no longer a first-time supplier
    line = store.latest_decision("INV-0033")["payload"]["lines"][0]
    assert line["ledger_id"] == "FACILITY-MAINT" and line["evidence"][0]["ref"] == "LRN-INV-0006-1"
    assert store.get_invoice("INV-0033")["state"] == "READY_FOR_APPROVAL"     # still RED: the future bill date caps trust (X5)
    assert store.get_invoice("INV-0033")["tier"] == "RED"
