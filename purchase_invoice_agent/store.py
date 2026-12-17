"""System of record (SQLite): invoices, decisions, approvals, postings and the append-only audit log.

The audit log (`events`) is hash-chained: each event's hash covers its content and the
previous event's hash, and database triggers refuse UPDATE/DELETE on it. `verify_chain()`
recomputes the chain, so any tampering shows up.
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterator

from .utils import canonical_json, norm_bill_no, sha256_text

SCHEMA_VERSION = 1
GENESIS = "0" * 64

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);

CREATE TABLE IF NOT EXISTS invoices (
    id              TEXT PRIMARY KEY,
    source_kind     TEXT NOT NULL,              -- csv | xlsx | pdf
    source_file     TEXT,
    source_sha256   TEXT NOT NULL,
    fingerprint     TEXT NOT NULL,              -- supplier identity + normalized bill_no
    duplicate_of    TEXT REFERENCES invoices(id),
    supplier_id     TEXT,                       -- set once resolved against the supplier master
    supplier_name   TEXT,
    supplier_tax_id TEXT,
    bill_no         TEXT,
    bill_date       TEXT,
    currency        TEXT,
    po_no           TEXT,
    grand_total     TEXT,
    data_json       TEXT NOT NULL,              -- the invoice as printed (or as verified after extraction)
    content_sha256  TEXT NOT NULL,
    state           TEXT NOT NULL,
    state_reason    TEXT,
    tier            TEXT,
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_invoices_fingerprint ON invoices(fingerprint) WHERE duplicate_of IS NULL;
CREATE INDEX IF NOT EXISTS ix_invoices_state ON invoices(state);

CREATE TABLE IF NOT EXISTS source_documents (
    sha256           TEXT PRIMARY KEY,
    path             TEXT,
    kind             TEXT NOT NULL,
    first_invoice_id TEXT NOT NULL,
    created_at       TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS decisions (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    invoice_id    TEXT NOT NULL REFERENCES invoices(id),
    version       INTEGER NOT NULL,
    author        TEXT NOT NULL,                -- 'agent' or a user name
    action        TEXT NOT NULL,                -- propose | escalate | edit | answer
    payload_json  TEXT NOT NULL,
    decision_hash TEXT NOT NULL,                -- binds coding + the invoice content it applies to
    created_at    TEXT NOT NULL,
    UNIQUE (invoice_id, version)
);

CREATE TABLE IF NOT EXISTS review_actions (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    invoice_id  TEXT NOT NULL REFERENCES invoices(id),
    decision_id INTEGER REFERENCES decisions(id),
    user        TEXT NOT NULL,
    type        TEXT NOT NULL,                  -- edit | answer | resolve | reject
    diff_json   TEXT,
    reason      TEXT,
    created_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS approvals (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    invoice_id    TEXT NOT NULL REFERENCES invoices(id),
    decision_id   INTEGER NOT NULL REFERENCES decisions(id),
    decision_hash TEXT NOT NULL,
    user          TEXT NOT NULL,
    role          TEXT NOT NULL,
    created_at    TEXT NOT NULL,
    revoked_at    TEXT
);

CREATE TABLE IF NOT EXISTS erp_postings (
    invoice_id      TEXT PRIMARY KEY REFERENCES invoices(id),
    idempotency_key TEXT NOT NULL UNIQUE,
    status          TEXT NOT NULL,              -- posting | posted | failed
    pi_number       TEXT,
    gl_json         TEXT,
    last_error      TEXT,
    attempts        INTEGER NOT NULL DEFAULT 0,
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS check_results (       -- latest deterministic check results per invoice (history is in events)
    invoice_id   TEXT NOT NULL REFERENCES invoices(id),
    stage        TEXT NOT NULL DEFAULT 'precheck',  -- precheck | guardrail
    code         TEXT NOT NULL,                     -- G3, G6, X2, P1, M2, ...
    severity     TEXT NOT NULL,                     -- duplicate | block | review | investigate | trust | policy
    line_no      INTEGER,
    message      TEXT NOT NULL,
    details_json TEXT NOT NULL,
    created_at   TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_checks_invoice ON check_results(invoice_id);

CREATE TABLE IF NOT EXISTS baseline_coding (     -- what ERPNext's default-account chain would pick
    invoice_id  TEXT NOT NULL REFERENCES invoices(id),
    line_no     INTEGER NOT NULL,
    ledger_id   TEXT NOT NULL,
    cost_center TEXT,
    source      TEXT NOT NULL,                     -- item | item_group | company_default
    PRIMARY KEY (invoice_id, line_no)
);

CREATE TABLE IF NOT EXISTS learned_history (     -- coding confirmed by an approver; searched alongside coding_history.csv
    hist_id        TEXT PRIMARY KEY,
    supplier_id    TEXT NOT NULL,
    bill_date      TEXT NOT NULL,
    description    TEXT NOT NULL,
    amount         TEXT NOT NULL,
    ledger_id      TEXT NOT NULL,
    cost_center    TEXT NOT NULL,
    treatment      TEXT NOT NULL,
    approved_by    TEXT NOT NULL,
    source_invoice TEXT NOT NULL,
    created_at     TEXT NOT NULL
);

-- agent runs, trust scores, extraction and investigation records ----------------
CREATE TABLE IF NOT EXISTS extraction_runs (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    invoice_id     TEXT NOT NULL REFERENCES invoices(id),
    source_sha256  TEXT NOT NULL,
    role           TEXT NOT NULL,
    model_id       TEXT NOT NULL,
    prompt_version TEXT NOT NULL,
    status         TEXT NOT NULL,
    raw_json       TEXT,
    latency_ms     INTEGER,
    created_at     TEXT NOT NULL,
    UNIQUE (source_sha256, model_id, prompt_version)   -- extraction cache key
);
CREATE TABLE IF NOT EXISTS field_consensus (
    invoice_id      TEXT NOT NULL REFERENCES invoices(id),
    field_path      TEXT NOT NULL,
    values_json     TEXT NOT NULL,
    agreement_state TEXT NOT NULL,
    working_value   TEXT,
    weight          INTEGER NOT NULL,
    flagged         INTEGER NOT NULL,
    PRIMARY KEY (invoice_id, field_path)
);
CREATE TABLE IF NOT EXISTS agent_runs (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    invoice_id  TEXT NOT NULL REFERENCES invoices(id),
    agent       TEXT NOT NULL,                  -- coding | investigator
    model_id    TEXT NOT NULL,
    status      TEXT NOT NULL,
    steps       INTEGER NOT NULL DEFAULT 0,
    started_at  TEXT NOT NULL,
    finished_at TEXT
);
CREATE TABLE IF NOT EXISTS tool_calls (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    agent_run_id INTEGER NOT NULL REFERENCES agent_runs(id),
    seq          INTEGER NOT NULL,
    tool         TEXT NOT NULL,
    input_json   TEXT NOT NULL,
    output_json  TEXT NOT NULL,
    created_at   TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS investigations (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    invoice_id         TEXT NOT NULL REFERENCES invoices(id),
    agent_run_id       INTEGER REFERENCES agent_runs(id),
    po_no              TEXT,
    variance_json      TEXT NOT NULL,
    causes_json        TEXT NOT NULL,
    explained_amount   TEXT NOT NULL,
    unexplained_amount TEXT NOT NULL,
    action             TEXT NOT NULL,
    question_json      TEXT,
    reconciled         INTEGER NOT NULL,
    created_at         TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS trust_scores (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    invoice_id          TEXT NOT NULL REFERENCES invoices(id),
    decision_id         INTEGER REFERENCES decisions(id),
    extraction_trust    REAL NOT NULL,
    coding_trust        REAL NOT NULL,
    investigation_trust REAL NOT NULL,
    invoice_trust       REAL NOT NULL,
    tier                TEXT NOT NULL,
    caps_json           TEXT,
    est_review_minutes  REAL,
    calibration_version TEXT,
    created_at          TEXT NOT NULL
);

-- audit log: append-only, hash-chained ------------------------------------------
CREATE TABLE IF NOT EXISTS events (
    seq          INTEGER PRIMARY KEY AUTOINCREMENT,
    at           TEXT NOT NULL,
    invoice_id   TEXT,
    type         TEXT NOT NULL,
    actor        TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    prev_hash    TEXT NOT NULL,
    hash         TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_events_invoice ON events(invoice_id, seq);
CREATE TRIGGER IF NOT EXISTS events_no_update BEFORE UPDATE ON events
BEGIN SELECT RAISE(ABORT, 'audit events are append-only'); END;
CREATE TRIGGER IF NOT EXISTS events_no_delete BEFORE DELETE ON events
BEGIN SELECT RAISE(ABORT, 'audit events are append-only'); END;
"""


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def event_hash(prev_hash: str, at: str, invoice_id: str | None, type_: str, actor: str, payload_json: str) -> str:
    return sha256_text(prev_hash + "|" + canonical_json({"at": at, "invoice_id": invoice_id, "type": type_,
                                                         "actor": actor, "payload": json.loads(payload_json)}))


def decision_hash(invoice_content_sha256: str, payload: dict) -> str:
    """Approval is bound to this: the coding decision *and* the exact invoice content (amounts) it applies to."""
    return sha256_text(canonical_json({"invoice_content_sha256": invoice_content_sha256, "decision": payload}))


class Store:
    def __init__(self, path: Path | str, clock: Callable[[], str] = utc_now):
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self.clock = clock
        self.conn = sqlite3.connect(self.path, isolation_level=None)  # explicit transactions only
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys = ON")
        if self.path != ":memory:":
            self.conn.execute("PRAGMA journal_mode = WAL")      # durable, and far fewer fsyncs than the default
            self.conn.execute("PRAGMA synchronous = NORMAL")
        self._depth = 0
        self.conn.executescript(SCHEMA)  # executescript commits on its own, so it runs outside tx()
        self.conn.execute("INSERT OR IGNORE INTO meta(key, value) VALUES ('schema_version', ?)", (str(SCHEMA_VERSION),))

    def close(self) -> None:
        self.conn.close()

    # ------------------------------------------------------------------ transactions
    @contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        """Nested-safe transaction: only the outermost block commits or rolls back."""
        outer = self._depth == 0
        if outer:
            self.conn.execute("BEGIN IMMEDIATE")
        self._depth += 1
        try:
            yield self.conn
        except BaseException:
            self._depth -= 1
            if outer:
                self.conn.execute("ROLLBACK")
            raise
        else:
            self._depth -= 1
            if outer:
                self.conn.execute("COMMIT")

    # ------------------------------------------------------------------ audit log
    def append_event(self, type_: str, payload: dict | None = None, actor: str = "system", invoice_id: str | None = None) -> int:
        with self.tx():
            row = self.conn.execute("SELECT hash FROM events ORDER BY seq DESC LIMIT 1").fetchone()
            prev = row["hash"] if row else GENESIS
            at = self.clock()
            pj = canonical_json(payload or {})
            h = event_hash(prev, at, invoice_id, type_, actor, pj)
            cur = self.conn.execute(
                "INSERT INTO events(at, invoice_id, type, actor, payload_json, prev_hash, hash) VALUES (?,?,?,?,?,?,?)",
                (at, invoice_id, type_, actor, pj, prev, h))
            return cur.lastrowid

    def events(self, invoice_id: str | None = None) -> list[dict]:
        if invoice_id is None:
            rows = self.conn.execute("SELECT * FROM events ORDER BY seq").fetchall()
        else:
            rows = self.conn.execute("SELECT * FROM events WHERE invoice_id = ? ORDER BY seq", (invoice_id,)).fetchall()
        return [dict(r, payload=json.loads(r["payload_json"])) for r in rows]

    def verify_chain(self) -> tuple[bool, int | None]:
        """Recompute the whole hash chain. Returns (ok, first bad seq)."""
        prev = GENESIS
        for r in self.conn.execute("SELECT * FROM events ORDER BY seq"):
            if r["prev_hash"] != prev or event_hash(prev, r["at"], r["invoice_id"], r["type"], r["actor"], r["payload_json"]) != r["hash"]:
                return False, r["seq"]
            prev = r["hash"]
        return True, None

    # ------------------------------------------------------------------ invoices
    def insert_invoice(self, rec: dict) -> None:
        now = self.clock()
        cols = ["id", "source_kind", "source_file", "source_sha256", "fingerprint", "duplicate_of", "supplier_id", "supplier_name",
                "supplier_tax_id", "bill_no", "bill_date", "currency", "po_no", "grand_total", "data_json", "content_sha256", "state", "state_reason"]
        values = [rec.get(c) for c in cols] + [now, now]
        with self.tx():
            self.conn.execute(f"INSERT INTO invoices({', '.join(cols)}, created_at, updated_at) VALUES ({', '.join('?' * (len(cols) + 2))})", values)

    def get_invoice(self, invoice_id: str) -> dict | None:
        r = self.conn.execute("SELECT * FROM invoices WHERE id = ?", (invoice_id,)).fetchone()
        return dict(r, data=json.loads(r["data_json"])) if r else None

    def find_by_fingerprint(self, fingerprint: str) -> dict | None:
        r = self.conn.execute("SELECT * FROM invoices WHERE fingerprint = ? AND duplicate_of IS NULL", (fingerprint,)).fetchone()
        return dict(r) if r else None

    def list_invoices(self, state: str | None = None) -> list[dict]:
        if state:
            rows = self.conn.execute("SELECT * FROM invoices WHERE state = ? ORDER BY id", (state,)).fetchall()
        else:
            rows = self.conn.execute("SELECT * FROM invoices ORDER BY id").fetchall()
        return [dict(r) for r in rows]

    def _set_state(self, invoice_id: str, state: str, reason: str | None) -> None:
        """Only state.transition() should call this."""
        self.conn.execute("UPDATE invoices SET state = ?, state_reason = ?, updated_at = ? WHERE id = ?",
                          (state, reason, self.clock(), invoice_id))

    def set_supplier(self, invoice_id: str, supplier_id: str | None) -> None:
        with self.tx():
            self.conn.execute("UPDATE invoices SET supplier_id = ?, updated_at = ? WHERE id = ?", (supplier_id, self.clock(), invoice_id))

    # ------------------------------------------------------------------ decisions & approvals
    def add_decision(self, invoice_id: str, author: str, action: str, payload: dict) -> dict:
        with self.tx():
            inv = self.get_invoice(invoice_id)
            if inv is None:
                raise KeyError(invoice_id)
            row = self.conn.execute("SELECT COALESCE(MAX(version), 0) AS v FROM decisions WHERE invoice_id = ?", (invoice_id,)).fetchone()
            version = row["v"] + 1
            dh = decision_hash(inv["content_sha256"], payload)
            cur = self.conn.execute(
                "INSERT INTO decisions(invoice_id, version, author, action, payload_json, decision_hash, created_at) VALUES (?,?,?,?,?,?,?)",
                (invoice_id, version, author, action, canonical_json(payload), dh, self.clock()))
            self.append_event("decision_recorded", {"decision_id": cur.lastrowid, "version": version, "action": action,
                                                    "decision_hash": dh}, actor=author, invoice_id=invoice_id)
            return {"id": cur.lastrowid, "version": version, "decision_hash": dh}

    def latest_decision(self, invoice_id: str) -> dict | None:
        r = self.conn.execute("SELECT * FROM decisions WHERE invoice_id = ? ORDER BY version DESC LIMIT 1", (invoice_id,)).fetchone()
        return dict(r, payload=json.loads(r["payload_json"])) if r else None

    def add_approval(self, invoice_id: str, decision_id: int, decision_hash_: str, user: str, role: str) -> int:
        with self.tx():
            cur = self.conn.execute(
                "INSERT INTO approvals(invoice_id, decision_id, decision_hash, user, role, created_at) VALUES (?,?,?,?,?,?)",
                (invoice_id, decision_id, decision_hash_, user, role, self.clock()))
            self.append_event("approval_recorded", {"approval_id": cur.lastrowid, "decision_id": decision_id,
                                                    "decision_hash": decision_hash_, "role": role}, actor=user, invoice_id=invoice_id)
            return cur.lastrowid

    def valid_approval(self, invoice_id: str) -> dict | None:
        """W2: an approval counts only if it matches the latest decision *and* the invoice content hasn't changed since."""
        dec = self.latest_decision(invoice_id)
        inv = self.get_invoice(invoice_id)
        if dec is None or inv is None:
            return None
        if decision_hash(inv["content_sha256"], dec["payload"]) != dec["decision_hash"]:
            return None  # invoice content changed after the decision was made
        r = self.conn.execute("SELECT * FROM approvals WHERE invoice_id = ? AND decision_id = ? AND decision_hash = ? AND revoked_at IS NULL "
                              "ORDER BY id DESC LIMIT 1", (invoice_id, dec["id"], dec["decision_hash"])).fetchone()
        return dict(r) if r else None

    # ------------------------------------------------------------------ postings
    def get_posting(self, invoice_id: str) -> dict | None:
        r = self.conn.execute("SELECT * FROM erp_postings WHERE invoice_id = ?", (invoice_id,)).fetchone()
        return dict(r) if r else None

    def upsert_posting(self, invoice_id: str, key: str, status: str, pi_number: str | None = None,
                       gl: Any = None, error: str | None = None, attempt: bool = False) -> None:
        now = self.clock()
        with self.tx():
            if self.get_posting(invoice_id) is None:
                self.conn.execute("INSERT INTO erp_postings(invoice_id, idempotency_key, status, created_at, updated_at) VALUES (?,?,?,?,?)",
                                  (invoice_id, key, status, now, now))
            self.conn.execute(
                "UPDATE erp_postings SET status = ?, pi_number = COALESCE(?, pi_number), gl_json = COALESCE(?, gl_json), last_error = ?, "
                "attempts = attempts + ?, updated_at = ? WHERE invoice_id = ?",
                (status, pi_number, canonical_json(gl) if gl is not None else None, error, 1 if attempt else 0, now, invoice_id))

    # ------------------------------------------------------------------ checks & baseline
    def replace_checks(self, invoice_id: str, checks: list[dict], stage: str = "precheck") -> None:
        now = self.clock()
        with self.tx():
            self.conn.execute("DELETE FROM check_results WHERE invoice_id = ? AND stage = ?", (invoice_id, stage))
            self.conn.executemany(
                "INSERT INTO check_results(invoice_id, stage, code, severity, line_no, message, details_json, created_at) VALUES (?,?,?,?,?,?,?,?)",
                [(invoice_id, stage, c["code"], c["severity"], c.get("line_no"), c["message"], canonical_json(c.get("details", {})), now)
                 for c in checks])

    def get_checks(self, invoice_id: str, stage: str | None = None) -> list[dict]:
        if stage:
            cur = self.conn.execute("SELECT * FROM check_results WHERE invoice_id = ? AND stage = ? ORDER BY rowid", (invoice_id, stage))
        else:
            cur = self.conn.execute("SELECT * FROM check_results WHERE invoice_id = ? ORDER BY rowid", (invoice_id,))
        return [dict(r, details=json.loads(r["details_json"])) for r in cur.fetchall()]

    def save_baseline(self, invoice_id: str, lines: list[dict]) -> None:
        with self.tx():
            self.conn.execute("DELETE FROM baseline_coding WHERE invoice_id = ?", (invoice_id,))
            self.conn.executemany("INSERT INTO baseline_coding(invoice_id, line_no, ledger_id, cost_center, source) VALUES (?,?,?,?,?)",
                                  [(invoice_id, l["line_no"], l["ledger_id"], l.get("cost_center"), l["source"]) for l in lines])

    def get_baseline(self, invoice_id: str) -> list[dict]:
        return [dict(r) for r in self.conn.execute("SELECT * FROM baseline_coding WHERE invoice_id = ? ORDER BY line_no", (invoice_id,))]

    def find_by_supplier_bill(self, supplier_id: str, bill_no_norm: str, exclude: str) -> list[dict]:
        rows = self.conn.execute("SELECT id, bill_no, state FROM invoices WHERE supplier_id = ? AND id != ? AND duplicate_of IS NULL "
                                 "AND state NOT IN ('REJECTED', 'REJECTED_INPUT', 'DUPLICATE')", (supplier_id, exclude)).fetchall()
        return [dict(r) for r in rows if norm_bill_no(r["bill_no"] or "") == bill_no_norm]

    # ------------------------------------------------------------------ agent runs & tool calls
    def start_agent_run(self, invoice_id: str, agent: str, model_id: str) -> int:
        with self.tx():
            cur = self.conn.execute("INSERT INTO agent_runs(invoice_id, agent, model_id, status, started_at) VALUES (?,?,?,?,?)",
                                    (invoice_id, agent, model_id, "running", self.clock()))
            self.append_event("agent_started", {"agent_run_id": cur.lastrowid, "agent": agent, "model_id": model_id},
                              actor=f"agent:{agent}", invoice_id=invoice_id)
            return cur.lastrowid

    def add_tool_call(self, run_id: int, seq: int, tool: str, args: dict, output) -> None:
        with self.tx():
            self.conn.execute("INSERT INTO tool_calls(agent_run_id, seq, tool, input_json, output_json, created_at) VALUES (?,?,?,?,?,?)",
                              (run_id, seq, tool, canonical_json(args), canonical_json(output), self.clock()))

    def finish_agent_run(self, run_id: int, status: str, steps: int) -> None:
        with self.tx():
            self.conn.execute("UPDATE agent_runs SET status = ?, steps = ?, finished_at = ? WHERE id = ?", (status, steps, self.clock(), run_id))
            r = self.conn.execute("SELECT invoice_id, agent FROM agent_runs WHERE id = ?", (run_id,)).fetchone()
            self.append_event("agent_finished", {"agent_run_id": run_id, "status": status, "steps": steps},
                              actor=f"agent:{r['agent']}", invoice_id=r["invoice_id"])

    def tool_calls(self, run_id: int) -> list[dict]:
        rows = self.conn.execute("SELECT * FROM tool_calls WHERE agent_run_id = ? ORDER BY seq", (run_id,)).fetchall()
        return [dict(r, args=json.loads(r["input_json"]), output=json.loads(r["output_json"])) for r in rows]

    def latest_agent_run(self, invoice_id: str, agent: str = "coding") -> dict | None:
        r = self.conn.execute("SELECT * FROM agent_runs WHERE invoice_id = ? AND agent = ? ORDER BY id DESC LIMIT 1",
                              (invoice_id, agent)).fetchone()
        return dict(r) if r else None

    # ------------------------------------------------------------------ trust
    def add_trust(self, invoice_id: str, decision_id: int | None, t: dict) -> None:
        with self.tx():
            self.conn.execute(
                "INSERT INTO trust_scores(invoice_id, decision_id, extraction_trust, coding_trust, investigation_trust, invoice_trust, tier, "
                "caps_json, est_review_minutes, calibration_version, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (invoice_id, decision_id, t["extraction_trust"], t["coding_trust"], t["investigation_trust"], t["invoice_trust"], t["tier"],
                 canonical_json(t.get("caps", [])), t.get("est_review_minutes"), t.get("calibration_version", "heuristic-v1"), self.clock()))
            self.conn.execute("UPDATE invoices SET tier = ?, updated_at = ? WHERE id = ?", (t["tier"], self.clock(), invoice_id))
            summary = {k: t[k] for k in ("extraction_trust", "coding_trust", "investigation_trust", "invoice_trust", "tier")}
            self.append_event("trust_scored", summary | {"caps": t.get("caps", [])}, actor="system", invoice_id=invoice_id)

    def latest_trust(self, invoice_id: str) -> dict | None:
        r = self.conn.execute("SELECT * FROM trust_scores WHERE invoice_id = ? ORDER BY id DESC LIMIT 1", (invoice_id,)).fetchone()
        return dict(r, caps=json.loads(r["caps_json"] or "[]")) if r else None

    # ------------------------------------------------------------------ human review
    def add_review_action(self, invoice_id: str, decision_id: int | None, user: str, type_: str, diff: dict | None,
                          reason: str | None) -> None:
        with self.tx():
            self.conn.execute(
                "INSERT INTO review_actions(invoice_id, decision_id, user, type, diff_json, reason, created_at) VALUES (?,?,?,?,?,?,?)",
                (invoice_id, decision_id, user, type_, canonical_json(diff) if diff is not None else None, reason, self.clock()))
            self.append_event("review_action", {"type": type_, "decision_id": decision_id, "diff": diff, "reason": reason},
                              actor=user, invoice_id=invoice_id)

    # ------------------------------------------------------------------ learning from approved coding
    def add_learned(self, rows: list[dict]) -> None:
        now = self.clock()
        with self.tx():
            self.conn.executemany(
                "INSERT OR IGNORE INTO learned_history(hist_id, supplier_id, bill_date, description, amount, ledger_id, cost_center, treatment, "
                "approved_by, source_invoice, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                [(r["hist_id"], r["supplier_id"], r["bill_date"], r["description"], r["amount"], r["ledger_id"], r["cost_center"],
                  r["treatment"], r["approved_by"], r["source_invoice"], now) for r in rows])

    def learned_history(self) -> list[dict]:
        return [dict(r) for r in self.conn.execute("SELECT * FROM learned_history ORDER BY hist_id")]

    # ------------------------------------------------------------------ source documents
    def register_source_document(self, sha256: str, path: str | None, kind: str, invoice_id: str) -> str | None:
        """Returns the invoice that first brought this exact document in, or None if it's new."""
        with self.tx():
            r = self.conn.execute("SELECT first_invoice_id FROM source_documents WHERE sha256 = ?", (sha256,)).fetchone()
            if r:
                return r["first_invoice_id"]
            self.conn.execute("INSERT INTO source_documents(sha256, path, kind, first_invoice_id, created_at) VALUES (?,?,?,?,?)",
                              (sha256, path, kind, invoice_id, self.clock()))
            return None
