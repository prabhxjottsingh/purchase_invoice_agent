import pytest

from purchase_invoice_agent.state import TERMINAL, TRANSITIONS, IllegalTransition, State, transition


def _insert(store, iid="INV-T1", state=State.RECEIVED):
    store.insert_invoice({"id": iid, "source_kind": "csv", "source_sha256": "x", "fingerprint": f"fp-{iid}", "data_json": "{}",
                          "content_sha256": "c", "state": state.value})


def test_happy_path_is_allowed_and_logged(store):
    _insert(store)
    path = [State.PRECHECKED, State.AGENT_RUNNING, State.READY_FOR_APPROVAL, State.APPROVED, State.POSTING, State.POSTED]
    for s in path:
        transition(store, "INV-T1", s, "tester", f"to {s.value}")
    assert store.get_invoice("INV-T1")["state"] == "POSTED"
    moves = [(e["payload"]["from"], e["payload"]["to"]) for e in store.events("INV-T1") if e["type"] == "state_changed"]
    assert moves[0] == ("RECEIVED", "PRECHECKED") and moves[-1] == ("POSTING", "POSTED") and len(moves) == len(path)


@pytest.mark.parametrize("frm,to", [
    (State.RECEIVED, State.POSTED),           # can't skip approval
    (State.READY_FOR_APPROVAL, State.POSTING),
    (State.NEEDS_REVIEW, State.APPROVED),     # review must go back through validation first
    (State.POSTED, State.POSTING),            # never re-post
    (State.DUPLICATE, State.PRECHECKED),
])
def test_illegal_moves_are_refused(store, frm, to):
    _insert(store, state=frm)
    with pytest.raises(IllegalTransition):
        transition(store, "INV-T1", to, "tester", "nope")
    assert store.get_invoice("INV-T1")["state"] == frm.value
    assert not [e for e in store.events("INV-T1") if e["type"] == "state_changed"]


def test_terminal_states_and_reachability():
    assert TERMINAL == {State.POSTED, State.REJECTED, State.REJECTED_INPUT, State.DUPLICATE}
    # every state is reachable from RECEIVED
    seen, frontier = {State.RECEIVED}, [State.RECEIVED]
    while frontier:
        for n in TRANSITIONS[frontier.pop()]:
            if n not in seen:
                seen.add(n)
                frontier.append(n)
    assert seen == set(State)
    # only the posting path reaches POSTED
    assert [s for s, nxt in TRANSITIONS.items() if State.POSTED in nxt] == [State.POSTING]
    assert [s for s, nxt in TRANSITIONS.items() if State.POSTING in nxt] == [State.APPROVED, State.POST_FAILED]
