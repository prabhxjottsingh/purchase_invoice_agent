import sqlite3

import pytest


def test_events_form_a_verifiable_chain(store):
    for i in range(5):
        store.append_event("test", {"i": i}, actor="tester", invoice_id="X")
    ok, bad = store.verify_chain()
    assert ok and bad is None
    evs = store.events("X")
    assert [e["payload"]["i"] for e in evs] == [0, 1, 2, 3, 4]
    assert all(evs[k]["prev_hash"] == evs[k - 1]["hash"] for k in range(1, 5))


def test_events_are_append_only(store):
    store.append_event("test", {"i": 1})
    with pytest.raises(sqlite3.DatabaseError, match="append-only"):
        store.conn.execute("UPDATE events SET actor = 'mallory'")
    with pytest.raises(sqlite3.DatabaseError, match="append-only"):
        store.conn.execute("DELETE FROM events")


def test_tampering_is_detected_even_if_triggers_are_bypassed(store):
    for i in range(3):
        store.append_event("test", {"amount": 100 + i})
    store.conn.execute("DROP TRIGGER events_no_update")
    store.conn.execute("""UPDATE events SET payload_json = '{"amount":999}' WHERE seq = 2""")
    ok, bad = store.verify_chain()
    assert not ok and bad == 2


def test_failed_transaction_leaves_no_trace(store):
    with pytest.raises(RuntimeError):
        with store.tx():
            store.append_event("will_roll_back", {})
            raise RuntimeError("boom")
    assert store.events() == []
