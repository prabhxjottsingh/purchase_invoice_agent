"""`pia` command line."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Optional

import typer
from rich.console import Console
from rich.table import Table

from .app import App
from .config import Settings
from .erp.mock_erp import FAULTS
from .intake import ingest_structured
from .posting import NotPostable
from .review import ReviewError

app = typer.Typer(add_completion=False, no_args_is_help=True, help="Purchase Invoice Agent: vendor invoice to a posted Purchase Invoice.")
console = Console()
_ctx: dict = {}


@app.callback()
def main(
    data_dir: Optional[Path] = typer.Option(None, "--data", help="Dataset folder (default: ./data or $PIA_DATA_DIR)"),
    home: Optional[Path] = typer.Option(None, "--home", help="Runtime folder for the databases (default: ./var or $PIA_HOME)"),
):
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")  # Windows consoles default to cp1252, which can't print ₹
    _ctx["app"] = App(Settings.from_env(data_dir, home))


def _app() -> App:
    return _ctx["app"]


def clip(text: str, limit: int) -> str:
    """Shorten at a word boundary and mark it with an ellipsis, instead of cutting mid-word."""
    text = " ".join((text or "").split())
    if len(text) <= limit:
        return text
    cut = text[: limit - 1].rsplit(" ", 1)[0].rstrip(" ,;:(-")
    return cut + "…"


# --------------------------------------------------------------------------- setup


@app.command()
def init(reset: bool = typer.Option(False, "--reset", help="Delete the system-of-record and mock ERP databases first")):
    """Create the databases (and seed the mock ERP with already-posted invoices)."""
    a = _app()
    if reset:
        for p in (a.settings.db_path, a.settings.erp_db_path):
            for suffix in ("", "-wal", "-shm", "-journal"):
                Path(str(p) + suffix).unlink(missing_ok=True)
    a.store.append_event("system_initialized", {"reset": reset})
    console.print(f"System of record: [bold]{a.settings.db_path}[/]")
    console.print(f"Mock ERPNext [MOCK]: [bold]{a.settings.erp_db_path}[/] ({a.erp.count()} posted invoices)")
    a.close()


@app.command()
def ingest(source: Optional[Path] = typer.Argument(None, help="Folder with invoices.csv + invoice_lines.csv, or an .xlsx file")):
    """Ingest the structured invoice feed. Safe to re-run."""
    a = _app()
    src = source or a.settings.data_dir / "invoices"
    outcomes = ingest_structured(a.store, src)
    counts: dict[str, int] = {}
    for o in outcomes:
        counts[o.status] = counts.get(o.status, 0) + 1
        if o.status in ("duplicate", "rejected_input"):
            console.print(f"  {o.invoice_id}: [yellow]{o.status}[/] {o.detail}")
    console.print("Ingested from", src, "->", ", ".join(f"{k}: {v}" for k, v in sorted(counts.items())))
    a.close()


@app.command()
def process(
    invoice_ids: Optional[list[str]] = typer.Argument(None, help="Invoice ids (default: every invoice that can move)"),
    user: str = typer.Option("system", "--user"),
):
    """Run everything the system can do on its own: pre-checks, three-way match, coding agent, guardrails, trust."""
    a = _app()
    outcomes = [a.pipeline.process(i, user) for i in invoice_ids] if invoice_ids else a.pipeline.process_all(user)
    t = Table(title=f"Processed {len(outcomes)}")
    for col in ("Invoice", "From", "To", "Findings", "Reason"):
        t.add_column(col, overflow="fold")
    for o in outcomes:
        t.add_row(o.invoice_id, o.from_state, o.to_state, " ".join(o.codes), clip(o.note, 110))
    console.print(t)
    totals: dict[str, int] = {}
    for o in outcomes:
        totals[o.to_state] = totals.get(o.to_state, 0) + 1
    console.print(", ".join(f"{k}: {v}" for k, v in sorted(totals.items())))
    a.close()


# --------------------------------------------------------------------------- reading


@app.command()
def queue(state: Optional[str] = typer.Option(None, "--state", help="Filter by state, e.g. NEEDS_REVIEW")):
    """List invoices and their state."""
    a = _app()
    rows = a.store.list_invoices(state.upper() if state else None)
    t = Table(title=f"Invoices ({len(rows)})")
    for col in ("Invoice", "Supplier", "Total", "State", "Tier", "Findings", "Reason"):
        t.add_column(col, overflow="fold")
    colour = {"GREEN": "green", "AMBER": "yellow", "RED": "red"}
    for r in rows:
        codes = " ".join(sorted({c["code"] for c in a.store.get_checks(r["id"])}))
        tier = f"[{colour[r['tier']]}]{r['tier']}[/]" if r["tier"] in colour else ""
        t.add_row(r["id"], r["supplier_name"] or "", r["grand_total"] or "", r["state"], tier, codes, clip(r["state_reason"], 70))
    console.print(t)
    a.close()


@app.command()
def show(invoice_id: str):
    """Show one invoice: header, lines, state, decision, approval and posting."""
    a = _app()
    r = a.store.get_invoice(invoice_id)
    if r is None:
        console.print(f"[red]{invoice_id} not found[/]")
        raise typer.Exit(1)
    d = r["data"]
    console.print(f"[bold]{invoice_id}[/]  {r['state']}  ({r['state_reason']})")
    console.print(f"{d.get('supplier_name')}  GSTIN {d.get('supplier_tax_id') or '-'}  supplier_id {r['supplier_id'] or '(unresolved)'}")
    console.print(f"Bill {d.get('bill_no')} dated {d.get('bill_date')}  PO {d.get('po_no') or '-'}  {d.get('currency')} {d.get('grand_total')}")
    t = Table()
    for col in ("#", "Description", "HSN/SAC", "Qty", "Rate", "Amount", "GST"):
        t.add_column(col, overflow="fold")
    for l in d.get("lines", []):
        t.add_row(str(l["line_no"]), l["description"], l.get("hsn_sac") or "", l["qty"], l["rate"], l["amount"], f"{l['tax_rate']}%")
    console.print(t)
    checks = a.store.get_checks(invoice_id, "precheck")   # guardrail findings are shown with the decision below
    if checks:
        ct = Table(title="Pre-check findings")
        for col in ("Code", "Severity", "Line", "Message"):
            ct.add_column(col, overflow="fold")
        colour = {"duplicate": "magenta", "block": "red", "review": "yellow", "investigate": "yellow", "trust": "cyan", "policy": "blue"}
        for c in checks:
            ct.add_row(c["code"], f"[{colour.get(c['severity'], 'white')}]{c['severity']}[/]", str(c["line_no"] or ""), c["message"])
        console.print(ct)
    base = a.store.get_baseline(invoice_id)
    if base:
        console.print("ERPNext baseline coding: " + "; ".join(f"L{b['line_no']} {b['ledger_id']} ({b['source']})" for b in base))
    dec = a.store.latest_decision(invoice_id)
    if dec:
        pl = dec["payload"]
        console.print(f"\n[bold]Decision v{dec['version']}[/] by {dec['author']} ({dec['action']})  hash {dec['decision_hash'][:12]}…")
        dt = Table()
        for col in ("Line", "Account", "Cost center", "Treatment", "Conf.", "Evidence / reasoning"):
            dt.add_column(col, overflow="fold")
        for l in pl["lines"]:
            ev = "; ".join(f"{e['ref']}: {e['why']}" for e in l.get("evidence", [])[:3])
            acct = l.get("ledger_id") or f"[yellow]? {' / '.join(l.get('options', []))}[/]"
            dt.add_row(str(l["line_no"]), acct, l.get("cost_center") or "", l.get("treatment", ""), f"{l.get('confidence', 0):.2f}",
                       clip(l.get("reasoning", "") + (" | " + ev if ev else ""), 240))
        console.print(dt)
        if pl.get("question"):
            console.print(f"[yellow]Question for finance:[/] {pl['question']['text']}")
            console.print(f"  options: {', '.join(pl['question']['options'])}   ->  pia answer {invoice_id} --ledger <ACCOUNT> --user <you>")
    guards = a.store.get_checks(invoice_id, "guardrail")
    if guards:
        console.print("Guardrails: " + "; ".join(f"[yellow]{g['code']}[/] {g['message']}" for g in guards))
    tr = a.store.latest_trust(invoice_id)
    if tr:
        caps = ", ".join(f"{c['code']}→{c['cap']:.0%}" for c in tr["caps"]) or "none"
        console.print(f"[bold]Invoice Trust {tr['invoice_trust']:.0%} ({tr['tier']})[/]  = extraction {tr['extraction_trust']:.0%} × coding "
                      f"{tr['coding_trust']:.0%} × investigation {tr['investigation_trust']:.0%}   caps: {caps}   "
                      f"est. review {tr['est_review_minutes']} min")
    run = a.store.latest_agent_run(invoice_id)
    if run:
        calls = a.store.tool_calls(run["id"])
        console.print(f"Agent run #{run['id']} ({run['model_id']}, {run['status']}): "
                      + " → ".join(f"{c['tool']}({', '.join(f'{k}={v}' for k, v in c['args'].items() if k != 'text')})" for c in calls))
    appr = a.store.valid_approval(invoice_id)
    console.print(f"Approval: {appr['user']} ({appr['role']})" if appr else "Approval: none valid")
    p = a.store.get_posting(invoice_id)
    if p:
        console.print(f"Posting: {p['status']} {p['pi_number'] or ''} attempts={p['attempts']} {p['last_error'] or ''}")
    a.close()


@app.command()
def audit(invoice_id: Optional[str] = typer.Argument(None), verify: bool = typer.Option(True, help="Verify the hash chain")):
    """Replay the audit trail for one invoice (or everything)."""
    a = _app()
    events = a.store.events(invoice_id)
    t = Table(title=f"Audit trail {invoice_id or '(all)'}")
    for col in ("#", "At", "Invoice", "Event", "Actor", "Details"):
        t.add_column(col, overflow="fold")
    for e in events:
        p = e["payload"]
        if e["type"] == "state_changed":
            detail = f"{p['from']} → {p['to']}: {p.get('reason', '')}"
        elif e["type"] == "prechecks_run":
            m = p.get("three_way_match")
            detail = (f"supplier={p['supplier_id']}, route={p['route']}, findings={' '.join(sorted({f['code'] for f in p['findings']})) or '-'}"
                      + (f", PO {m['po_no']} variance={m['total_variance']}" if m else ""))
        else:
            detail = ", ".join(f"{k}={v}" for k, v in p.items())
        t.add_row(str(e["seq"]), e["at"], e["invoice_id"] or "", e["type"], e["actor"], clip(detail, 160))
    console.print(t)
    if verify:
        ok, bad = a.store.verify_chain()
        console.print("[green]Hash chain intact.[/]" if ok else f"[red]Hash chain broken at event #{bad}[/]")
        if not ok:
            raise typer.Exit(2)
    a.close()


# --------------------------------------------------------------------------- human review


def _review(fn, *args, **kwargs):
    a = _app()
    try:
        return fn(a, *args, **kwargs)
    except ReviewError as e:
        console.print(f"[red]Refused:[/] {e}")
        raise typer.Exit(1)
    finally:
        a.close()


@app.command()
def approve(invoice_id: str, user: str = typer.Option(..., "--user", help="Approver (needs finance_approver; senior_approver above the limit)")):
    """Approve a READY_FOR_APPROVAL invoice. The approval is bound to the current decision version."""
    res = _review(lambda a: a.review.approve(invoice_id, user))
    console.print(f"[green]approved[/] {invoice_id} by {user} ({res['role']}), decision v{res['decision_version']}. Next: pia post {invoice_id}")


@app.command()
def answer(
    invoice_id: str,
    ledger: str = typer.Option(..., "--ledger", help="Account chosen for the line(s) the agent asked about"),
    user: str = typer.Option(..., "--user"),
    cc: Optional[str] = typer.Option(None, "--cc", help="Cost center (default: keep the proposed one)"),
    treatment: Optional[str] = typer.Option(None, "--treatment", help="expense | prepaid | fixed_asset (default: from the account)"),
    line: Optional[list[int]] = typer.Option(None, "--line", help="Only these lines (default: the lines in the question)"),
    reason: str = typer.Option("", "--reason"),
):
    """Answer the agent's question. Re-validated by the guardrails, stored as a new decision version."""
    res = _review(lambda a: a.review.answer(invoice_id, user, ledger, cc, treatment, line, reason))
    console.print(f"decision v{res['decision_version']} -> {res['state']} ({res['tier']})" + (f"  findings: {' '.join(res['findings'])}" if res["findings"] else ""))


@app.command()
def edit(
    invoice_id: str,
    line: int = typer.Option(..., "--line"),
    reason: str = typer.Option(..., "--reason", help="Required (W4)"),
    user: str = typer.Option(..., "--user"),
    ledger: Optional[str] = typer.Option(None, "--ledger"),
    cc: Optional[str] = typer.Option(None, "--cc"),
    treatment: Optional[str] = typer.Option(None, "--treatment"),
):
    """Change one line's coding. Invalidates any approval; re-validated by the guardrails."""
    res = _review(lambda a: a.review.edit(invoice_id, user, line, reason, ledger, cc, treatment))
    console.print(f"decision v{res['decision_version']} -> {res['state']} ({res['tier']})" + (f"  findings: {' '.join(res['findings'])}" if res["findings"] else ""))


@app.command()
def reject(invoice_id: str, reason: str = typer.Option(..., "--reason"), user: str = typer.Option(..., "--user")):
    """Reject an invoice (terminal)."""
    _review(lambda a: a.review.reject(invoice_id, user, reason))
    console.print(f"[yellow]rejected[/] {invoice_id}")


# --------------------------------------------------------------------------- posting


@app.command()
def post(
    invoice_id: str,
    user: str = typer.Option("system", "--user"),
    simulate: Optional[str] = typer.Option(None, "--simulate", help=f"Inject a mock ERP fault for this call: {', '.join(FAULTS)}"),
):
    """Post an APPROVED invoice to the (mock) ERP. Idempotent: retries never create a second posting."""
    a = _app()
    if simulate:
        a.erp.inject_fault(simulate)
    try:
        res = a.posting.post(invoice_id, actor=user)
    except NotPostable as e:
        console.print(f"[red]Not posted:[/] {e}")
        raise typer.Exit(1)
    finally:
        a.close()
    colour = {"posted": "green", "reconciled": "green", "already_posted": "cyan", "failed": "red"}[res.status]
    console.print(f"[{colour}]{res.status}[/] {res.pi_number or ''} {res.error or ''}")


@app.command("erp")
def erp_list():
    """List documents in the mock ERP [MOCK]."""
    a = _app()
    t = Table(title="Mock ERPNext: Purchase Invoices")
    for col in ("Name", "Supplier", "Bill no.", "Grand total", "docstatus", "GL lines"):
        t.add_column(col)
    for d in a.erp.list_documents():
        t.add_row(d.name, d.supplier, d.bill_no, format(d.grand_total, "f"), str(d.docstatus), str(len(d.gl_entries)))
    console.print(t)
    a.close()


@app.command()
def states():
    """Print the lifecycle: which state can move to which."""
    from .state import TRANSITIONS

    for s, nxt in TRANSITIONS.items():
        console.print(f"{s.value:<19} → {', '.join(sorted(n.value for n in nxt)) or '(terminal)'}")


if __name__ == "__main__":
    app()
