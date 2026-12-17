# Demo: the agent in action

Terminal captures of a full run, from 33 incoming invoices to posted Purchase Invoices.
Every screen is real output of the `pia` CLI, regenerated with:

```powershell
.\.venv\Scripts\python scripts\capture_demo.py      # writes docs/demo/*.svg
```

To run the same flow live (with pauses for narration): `powershell -ExecutionPolicy Bypass -File .\scripts\demo.ps1`.
The model is a deterministic stub that drives the real tool loop, so this runs without an API key.

---

## 1. Ingest 33 invoices and let the agent work

One `process` call runs everything the system can do on its own: pre-checks, the three-way match, the coding agent, guardrails and the trust score. INV-0017 is caught as a duplicate at intake. Result: 12 ready for approval, 8 needing review (each with a reason), 6 waiting for the mismatch investigator, 5 blocked, 1 duplicate.

![Ingest and process](demo/01-ingest-and-process.svg)

## 2. The review queue

Each invoice shows its state, its trust tier and the findings behind it. GREEN means "glance and approve". RED means read carefully: INV-0018's bank account differs from the supplier master (X2), and INV-0032 has a tax rate its template doesn't allow (X3).

![Queue](demo/02-queue.svg)

## 3. Handled well: INV-0002 (annual SaaS plan)

ERPNext's baseline would book this to *General Expenses* (`GEN-EXP`, company default). The agent searches the supplier's history, finds last year's annual plan (HIST-031) and the extra seats (HIST-032), both coded to Prepaid, and proposes `PREPAID-EXP` with treatment *prepaid*. The guardrails confirm the account, the treatment, and that both citations came from tool results. Invoice Trust is 99%, GREEN. The tool calls it made are listed at the bottom.

![INV-0002 decision](demo/03-handled-well-show.svg)

## 4. Approve and post INV-0002

A finance approver approves decision v1. Posting creates PINV-2026-01041 in the mock ERP: Dr Prepaid, Dr Input GST, Cr Creditors.

![Approve and post](demo/04-handled-well-post.svg)

## 5. Escalated: INV-0004 (laptops above the capex threshold)

The pre-checks flag P1: computers (HSN 8471), ₹1,92,000, above the ₹50,000 capitalization threshold. The precedent conflicts (HIST-019 capitalized laptops, HIST-021 expensed one). The agent doesn't guess. It asks finance one specific question and cites both records.

![INV-0004 question](demo/05-escalated-show.svg)

## 6. Finance answers; separation of duties

The AP clerk answers `FA-IT-EQUIP`. That's re-validated by the same guardrails and stored as decision v2. The clerk who answered can't also approve it (wrong role). A finance approver does.

![Answer and approve](demo/06-escalated-answer.svg)

## 7. Posting retry: no second posting

The mock ERP is told to save the invoice and then time out. The first `post` fails safely. The retry looks up the idempotency key first, finds the document and records it ("reconciled"). A third `post` is a no-op. The ERP holds exactly one Purchase Invoice for this bill.

![Posting retry](demo/07-posting-retry.svg)

## 8. Guardrail: the agent follows precedent into a frozen account

INV-0029's precedent (HIST-130..132) points to `RENT-OLD-OFFICE`, frozen since the move. The agent follows it, and the ledger check (M2) stops the proposal from becoming a draft.

![Frozen account](demo/08-guardrail-frozen-account.svg)

## 9. Guardrail: the agent cites a record no tool returned

A scripted misbehaviour: the agent cites `HIST-999`. The citation check (M4) only accepts records a tool actually returned in that run, so it goes to review with trust capped.

![Fake citation](demo/09-guardrail-fake-citation.svg)

## 10. Approval limit

INV-0027 is ₹6,37,200, above the ₹5,00,000 limit. A finance approver is refused; a senior approver can approve it.

![Approval limit](demo/10-approval-limit.svg)

## 11. Audit trail

Everything that happened to INV-0004, in order: ingestion, pre-checks, the agent run, its escalation, the human answer (with a before/after diff), the approval bound to the decision hash, the failed and reconciled posting, and learning from the approved coding. The log is append-only and hash-chained, and `audit` verifies the chain.

![Audit trail](demo/11-audit-trail.svg)
