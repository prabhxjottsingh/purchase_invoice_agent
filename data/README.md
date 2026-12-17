# Synthetic dataset

Everything the agent needs to run end to end without real systems: incoming invoices (as CSV, Excel and PDF), ERPNext-style master data, purchasing context, scripted model readings, and an answer key.

> **Fictional.** Every company, person, tax ID (GSTIN) and bank account here is made up. The buyer is *Kestrel Labs Pvt Ltd* (abbreviation `KL`, Bengaluru, INR). The PDFs carry a "synthetic test document" footer.

## Regenerate and validate

All files are produced by one script and are **byte-identical on every run**, so diffs show real changes only.

```powershell
python -m venv .venv; .\.venv\Scripts\pip install -r requirements.txt   # once
.\.venv\Scripts\python scripts\generate_data.py      # rebuild everything under data/
.\.venv\Scripts\python scripts\validate_data.py      # independent check
```

- `generate_data.py` holds every record in one place and refuses to write anything if its integrity checks fail.
- `validate_data.py` reads only the files below, never the generator. It re-derives every rule-based flag from the raw records and checks the labels match. It also confirms each fixture actually contains the disagreement its label claims, and no disagreement it doesn't.
- Don't edit the generated files by hand. Change `scripts/generate_data.py` and rerun.

The fixed "today" for all date checks is **2026-12-17** (`policy.yaml` → `as_of_date`).

## What's in it

| Path | Contents | Mirrors in ERPNext |
|---|---|---|
| `policy.yaml` | Thresholds, tolerances, accounting periods, field weights, trust caps, tier cut-offs | Accounts / Buying Settings, Accounting Period |
| **masters/** | | |
| `company.json` | Buyer company, default expense and payable accounts | Company |
| `ledger_accounts.csv` | 36 accounts, groups and leaves. Includes a **frozen** account (`RENT-OLD-OFFICE`) and a **disabled** one (`TRAVEL-LEGACY`) | Account (`is_group`, `root_type`, `freeze_account`, `disabled`) |
| `cost_centers.csv` | 9 cost centers, incl. a group (`CORP`) and a disabled one | Cost Center |
| `suppliers.csv` | 18 suppliers: one on hold, one foreign (USD), several not allowed to invoice without a PO | Supplier (`on_hold`, `hold_type`, `release_date`, `default_currency`, `tax_withholding_category`) |
| `tax_templates.csv` | Allowed GST rates per supplier template | Purchase Taxes and Charges Template |
| `items.csv`, `item_groups.csv` | 6 items, 5 groups with default expense accounts: **the ERPNext coding baseline** | Item, Item Group (Item Defaults) |
| `uom_conversions.csv` | Box of 10 → units | UOM Conversion Detail |
| `users.csv` | AP clerk, approver, senior approver, buyer, warehouse | User / Role |
| **context/** | | |
| `purchase_orders.csv` | 9 PO lines, with `received_qty` and `billed_amt` derived from receipts and posted invoices | Purchase Order Item |
| `purchase_receipts.csv` | 7 goods receipts | Purchase Receipt |
| `price_agreements.csv` | Agreed rates with validity dates, incl. an expired one | Blanket Order |
| `existing_purchase_invoices.csv` | 5 invoices already posted, used for duplicate and already-billed checks | Purchase Invoice (`docstatus = 1`) |
| `debit_notes.csv` | 2 past returns | Purchase Invoice with `is_return = 1` |
| `coding_history.csv` | 46 past human-approved coding decisions: **the agent's precedent** | (GL history of submitted invoices) |
| **invoices/** | | |
| `invoices.csv` + `invoice_lines.csv` | 33 incoming invoices, 38 lines, exactly as printed. The structured feed and the ground truth | Purchase Invoice (header + items) |
| `invoices.xlsx` | Same data, sheets `Invoices` and `Lines` | |
| **pdfs/** | One rendered PDF per invoice. `…1105(1).pdf` is a byte-identical copy of `…1105.pdf` (duplicate upload) | |
| **extraction_fixtures/** | `<invoice>/{primary,verifier_a,verifier_b}.json`: what each stub model "reads" from the PDF (96 files) | |
| **labels/** | | |
| `expected_outcomes.csv` | Per invoice: expected supplier, state and tier on the PDF and CSV paths, flags, mismatch cause and action, approver role | |
| `expected_lines.csv` | Per line: expected ledger, cost center and treatment, plus what the ERPNext baseline would pick | |
| `SCENARIOS.md` | Generated, readable scenario matrix and coding answer key | |

## Scenario coverage

The full matrix, with every invoice's expected outcome, is in **[SCENARIOS.md](SCENARIOS.md)**. In summary:

| Area | What it exercises | Invoices |
|---|---|---|
| Happy path | GREEN, ready to approve | 0001, 0002, 0003, 0012, 0030 |
| Coding judgment | Capex question (P1), vague description, new vendor (P5), frozen-account precedent (M2), invented citation (M4), prompt injection | 0004, 0005, 0006, 0029, 0011, 0012, 0033 |
| Extraction consensus | Primary outvoted (E2), unanimous misread caught by arithmetic (X1), no corroboration (X6), low-weight disagreement, GSTIN misread, verifier converts units, invalid JSON then retry (E1) | 0013, 0014, 0015, 0016, 0020, 0021, 0003 |
| Cross-checks | Invoice's own totals wrong, bank account changed, tax rate not allowed, future date | 0007, 0018, 0032, 0033 |
| Mismatch investigation | Partial delivery + freight, agreed price change, unit of measure, already billed, unexplained price rise, unsupported cause claim (I2) | 0019, 0020, 0021, 0022, 0010, 0023 |
| Gates | Hard and file duplicates, soft duplicate, supplier on hold, closed period, currency, unknown supplier, PO required, senior approval | 0008, 0017, 0026, 0009, 0024, 0025, 0028, 0031, 0027 |

Expected end states on the full design's PDF path: 14 ready for approval, 11 needs review, 5 blocked, 2 duplicate, 1 awaiting receipt. The CSV-path expectations are what `pia process` is tested against.

**Baseline:** ERPNext's default-account chain codes **7 of 38** lines correctly. It's right only on itemised PO lines (e.g. INV-0030 lab supplies). Every free-text line falls back to `GEN-EXP`. That gap is what the coding agent is for.

## How the pieces fit

### Two input paths

- **PDF path** (extraction ensemble, HLD §5): `pdfs/*.pdf` → primary and verifier models (their readings are `extraction_fixtures/`) → consensus → the rest of the pipeline.
- **CSV path** (what `pia` runs): `invoices/*.csv` (or `.xlsx`) used directly as a structured feed. No extraction, but cross-checks still apply.

`expected_outcomes.csv` gives both. They differ only where the models' readings matter (e.g. INV-0013, INV-0014).

### Extraction fixtures

Each fixture has the model id, prompt version and a list of attempts (`ok` with `output`, `timeout`, or `invalid_json` with the broken raw text):

```json
{
  "invoice_id": "INV-0013",
  "role": "primary",
  "model_id": "stub/primary-vision-large",
  "prompt_version": "extract-v1",
  "attempts": [{"attempt": 1, "status": "ok", "latency_ms": 2544, "output": {
    "supplier_name": "Nimbus Cloud Services Pvt Ltd", "supplier_tax_id": "29AADCN5521K1Z7",
    "bill_no": "NCS/2026/1112", "bill_date": "2026-12-03", "...": "...",
    "lines": [{"description": "Backup storage - November 2026", "hsn_sac": "998315", "qty": "1", "rate": "11,355.93", "...": "..."}],
    "tax_total": "2,044.07", "grand_total": "18,400.00"}}]
}
```

The three roles deliberately print values in different styles, so consensus has to normalize before comparing. Agreement shouldn't depend on formatting:

| Role | Money | Dates | Supplier name | Bill no. |
|---|---|---|---|---|
| primary | `13,400.00` | `2026-12-03` | as printed | `NCS/2026/1112` |
| verifier_a | `₹13400` | `03/12/2026` | `Pvt Ltd` → `Private Limited` | `NCS-2026-1112` |
| verifier_b | `Rs. 13,400.00` | `3 Dec 2026` | upper case | `NCS / 2026 / 1112` |

Real disagreements are injected only where `expected_extraction_flags` says so.

### HSN / SAC codes

Every line carries the code printed on Indian GST invoices: **HSN** for goods, **SAC** (starting `99`) for services. This makes the capex rule deterministic: P1 fires only for goods in capital-goods chapters (84, 85, 90, 94) with a line amount of at least ₹50,000.

### Scripted agent misbehaviour

Some scenarios test a guardrail against a *misbehaving* model. The scripted behaviours are in `agent_fixtures.json` (`needs_agent_fixture` in the labels):

| Invoice | Agent | Scripted behaviour | Guardrail |
|---|---|---|---|
| INV-0011 | Coding | Proposes `TELECOM` citing `HIST-999`, which no tool returned | M4 citation check |
| INV-0023 | Investigator | Claims `PARTIAL_DELIVERY` citing GRN-0433, which shows everything received | I2 evidence rule |
| INV-0029 | Coding | No script needed: the stub follows HIST-130..132 into the now-frozen `RENT-OLD-OFFICE` account on its own | M2 ledger validity |

### Useful IDs

| Thing | ID |
|---|---|
| Company default expense account (baseline fallback) | `GEN-EXP` |
| Prepaid precedent for the annual SaaS plan | `HIST-031`, `HIST-032` |
| Conflicting laptop precedent | `HIST-019` (capitalized) vs `HIST-021` (expensed) |
| Partial-delivery PO / receipt | `PO-0088` / `GRN-0412` (30 of 50) |
| Agreed price change | `BO-0007` (₹1,060 from 2026-11-01) |
| Already-billed PO line | `PO-0095` line 1, billed by `PINV-2026-01002` |
