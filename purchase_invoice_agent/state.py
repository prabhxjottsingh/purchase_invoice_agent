"""Invoice lifecycle state machine (HLD §9). The only way an invoice changes state."""

from __future__ import annotations

from enum import Enum

from .store import Store


class State(str, Enum):
    RECEIVED = "RECEIVED"
    EXTRACTING = "EXTRACTING"
    PRECHECKED = "PRECHECKED"
    INVESTIGATING = "INVESTIGATING"
    AWAITING_RECEIPT = "AWAITING_RECEIPT"
    AGENT_RUNNING = "AGENT_RUNNING"
    READY_FOR_APPROVAL = "READY_FOR_APPROVAL"   # ERPNext: Purchase Invoice draft, docstatus 0
    NEEDS_REVIEW = "NEEDS_REVIEW"
    BLOCKED = "BLOCKED"
    APPROVED = "APPROVED"
    POSTING = "POSTING"
    POSTED = "POSTED"                           # ERPNext: submitted, docstatus 1, GL entries created
    POST_FAILED = "POST_FAILED"
    REJECTED = "REJECTED"
    REJECTED_INPUT = "REJECTED_INPUT"
    DUPLICATE = "DUPLICATE"


S = State
TRANSITIONS: dict[State, frozenset[State]] = {
    S.RECEIVED: frozenset({S.EXTRACTING, S.PRECHECKED, S.INVESTIGATING, S.NEEDS_REVIEW, S.BLOCKED, S.DUPLICATE, S.REJECTED_INPUT}),
    S.EXTRACTING: frozenset({S.PRECHECKED, S.INVESTIGATING, S.NEEDS_REVIEW, S.BLOCKED, S.DUPLICATE}),
    S.INVESTIGATING: frozenset({S.PRECHECKED, S.AWAITING_RECEIPT, S.NEEDS_REVIEW}),
    S.AWAITING_RECEIPT: frozenset({S.INVESTIGATING, S.NEEDS_REVIEW, S.REJECTED}),
    S.PRECHECKED: frozenset({S.AGENT_RUNNING}),
    S.AGENT_RUNNING: frozenset({S.READY_FOR_APPROVAL, S.NEEDS_REVIEW}),
    S.NEEDS_REVIEW: frozenset({S.PRECHECKED, S.READY_FOR_APPROVAL, S.REJECTED}),
    S.BLOCKED: frozenset({S.PRECHECKED, S.INVESTIGATING, S.NEEDS_REVIEW, S.REJECTED}),   # gate cleared: other checks route it
    S.READY_FOR_APPROVAL: frozenset({S.APPROVED, S.NEEDS_REVIEW, S.REJECTED}),
    S.APPROVED: frozenset({S.POSTING, S.NEEDS_REVIEW}),          # an edit after approval sends it back
    S.POSTING: frozenset({S.POSTED, S.POST_FAILED}),
    S.POST_FAILED: frozenset({S.POSTING}),
    S.POSTED: frozenset(),
    S.REJECTED: frozenset(),
    S.REJECTED_INPUT: frozenset(),
    S.DUPLICATE: frozenset(),
}
TERMINAL = frozenset(s for s, nxt in TRANSITIONS.items() if not nxt)


class IllegalTransition(Exception):
    pass


def transition(store: Store, invoice_id: str, to: State, actor: str, reason: str, **details) -> None:
    """Move an invoice to `to` and log it, atomically. Raises IllegalTransition for moves the lifecycle doesn't allow."""
    with store.tx():
        inv = store.get_invoice(invoice_id)
        if inv is None:
            raise KeyError(invoice_id)
        current = State(inv["state"])
        if to not in TRANSITIONS[current]:
            raise IllegalTransition(f"{invoice_id}: {current.value} -> {to.value} is not allowed")
        store._set_state(invoice_id, to.value, reason)
        store.append_event("state_changed", {"from": current.value, "to": to.value, "reason": reason, **details},
                           actor=actor, invoice_id=invoice_id)
