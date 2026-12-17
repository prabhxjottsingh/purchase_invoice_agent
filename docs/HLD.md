# Purchase Invoice Agent — High-Level Design (Prototype)

> Scope: a CLI prototype that takes a vendor invoice (PDF or a structured CSV/Excel row) and gets it as close as safely possible to a **submitted ERPNext-style Purchase Invoice**.
>
> AI is used for two decisions:
> 1. **Extraction with multi-LLM consensus.** Several models read the invoice independently. Agreement between them, plus deterministic cross-checks, gives every invoice an **Invoice Trust Score (%)**, which tells finance how much review it needs.
> 2. **GL account + cost-center coding** from free-text descriptions, grounded in past coding decisions (the decision the assignment asks us to implement in depth).
>
> Everything external (ERP, models, invoice source) is mocked.
>
> **Relationship to ERPNext:** ERPNext (`../../erpnext`, upstream `frappe/erpnext`, `develop`) is the **reference** for the accounting workflow, field names and validations. It is not modified. This app runs standalone against a **Mock ERP** that copies the ERPNext Purchase Invoice contract (`docstatus`, `bill_no`, GL Entry shape). That keeps the prototype runnable without a Frappe bench, and a later `ERPNextAdapter` (REST: `POST /api/resource/Purchase Invoice`, then submit) can replace the mock with no change to the agent or guardrails.

---

## 1. Design principles

1. **The model proposes, code disposes.** LLMs only produce *proposals* (extracted fields, coding). Deterministic code decides whether a proposal can move forward.
2. **Don't trust one model's reading of money.** Amounts, invoice numbers and supplier identity are accepted automatically only when independent models agree **and** deterministic cross-checks (arithmetic, supplier master, PO) pass.
3. **Consensus is evidence, not proof.** Models can agree on the same wrong value. Arithmetic and master-data checks are independent of the models and can cap the trust score, whatever the agreement.
4. **Trust drives review effort, never skips review (yet).** The trust score decides *how much* a human needs to look at. In the prototype every posting is still approved by a human.
5. **The coding agent never touches money.** It picks accounts. Amounts come only from the verified extraction or the structured source.
6. **Mirror ERPNext's document lifecycle.** The system can only create **Draft** Purchase Invoices (`docstatus = 0`, no GL impact). Only a human approval can trigger **Submit** (`docstatus = 1`), which is what creates GL Entries.
7. **Escalate with a question, not a shrug.** Every escalation says *what* is uncertain and *which answer* would resolve it.
8. **Everything is replayable and idempotent.** Source file, every model's output, consensus, tool calls, decisions, edits and approvals go to an append-only log. Re-processing never re-posts, and never re-pays for extraction of the same file.

---

## 2. ERPNext as the baseline

| ERPNext concept | How the prototype uses it |
|---|---|
| **Supplier** (`disabled`, `on_hold` + `hold_type` ∈ All / Invoices / Payments + `release_date`, `tax_id`, default currency, payable account) | `vendors.csv`, used for vendor resolution, hold checks and as an **independent cross-check of extracted supplier identity** |
| **Chart of Accounts** (`Account`: `is_group`, `root_type`, `account_type`, `freeze_account` = Yes/No, `disabled`) | `ledger_accounts.csv`, used for ledger validation (leaf only, allowed root types, not frozen) |
| **Cost Center** (tree, leaf-only posting) | `cost_centers.csv` |
| **Purchase Order / Purchase Receipt** | `purchase_orders.csv`, for PO match within tolerance and as a cross-check of extracted amounts |
| **Purchase Invoice** (`bill_no` = supplier invoice no., `bill_date`, `docstatus` 0/1/2) | Draft created by the system, submitted after approval |
| **"Check Supplier Invoice Number Uniqueness"** (Accounts Settings). ERPNext checks `(supplier, bill_no)` among non-cancelled PIs **within the same fiscal year** | Duplicate guard on `(supplier, normalized bill_no)`. The prototype is **stricter**: unique across all years, with no opt-out setting |
| **Purchase Taxes and Charges Template** | Allowed tax rates, used to sanity-check extracted tax |
| **Expense account resolution**: Item → Item Group → Brand → company default expense account | **The deterministic coding baseline.** For free-text, non-item invoices it falls back to the company default, which is exactly where manual recoding happens today |
| **Fixed Asset items / Deferred Expense** (`is_fixed_asset`, `enable_deferred_expense`, service start and end dates) | Policy rules: capex threshold and prepaid detection force a human decision |
| **Accounting Period / Fiscal Year (closed)** | Posting-date validation |
| **GL Entry** (Dr expense, Cr Creditors) | Produced by the mock ERP on submit |

ERPNext itself has no invoice-reading step. A person types the Purchase Invoice in. Extraction plus the trust score replaces that typing, and tells the reviewer which fields are worth checking.

### ERPNext source references (checked against `develop` @ `5dbd446`)

| Behaviour mirrored | ERPNext source |
|---|---|
| Supplier invoice uniqueness (per fiscal year, opt-in) | `erpnext/accounts/doctype/purchase_invoice/purchase_invoice.py` → `validate_supplier_invoice()` |
| Supplier hold scope (`hold_type`, `release_date`) | `erpnext/controllers/accounts_controller.py` → `get_supplier_hold_scope()`, `Supplier.is_blocked_for()` |
| Frozen / disabled party check | `erpnext/accounts/party.py` → `validate_party_frozen_disabled()` |
| No posting to group accounts or group cost centers | `erpnext/accounts/doctype/gl_entry/gl_entry.py` (`is_group` checks) |
| Frozen account check | `erpnext/accounts/doctype/gl_entry/gl_entry.py` → `validate_frozen_account()` |
| Closed accounting period | `erpnext/accounts/doctype/accounting_period/accounting_period.py` → `validate_accounting_period_on_doc_save()` |
| Default expense account chain (the baseline) | `erpnext/stock/get_item_details.py` → `get_default_expense_account()` |
| GL entries created on submit | `purchase_invoice.py` → `on_submit()` → `make_gl_entries()` |
| Fixed asset / deferred expense flags on lines | `erpnext/accounts/doctype/purchase_invoice_item/purchase_invoice_item.py` (`is_fixed_asset`, `enable_deferred_expense`) |

**What the coding baseline misses (and why AI here):** ERPNext codes reliably when an invoice line maps to a configured Item. Real vendor invoices often don't: *"Annual Figma Org plan 12 seats"*, *"Dell Latitude 5440 + docking"*, *"Q3 retainer per SOW-17"*. These either hit the default expense account or need an accountant to look up how the vendor was coded last time. The agent removes that lookup-and-judge step and keeps a human on the final call.

---

## 3. Workflow map: AI vs. deterministic vs. human

| # | Step | AI | Deterministic | Human acts when… |
|---|---|---|---|---|
| 1 | Intake | – | Accept PDF or CSV/XLSX row. Store the file + SHA-256. Same file hash already seen → duplicate, stop (no model cost) | File unreadable |
| 2 | **Extraction** ⭐ | **Primary LLM + 2 verifier LLMs each extract the invoice independently (blind)** | Schema-constrained output, normalization (money, dates, `bill_no`), line alignment | – |
| 3 | **Consensus & cross-checks** | – | Field-by-field agreement, weighted by how critical the field is. Arithmetic, supplier-master, tax-rate, PO cross-checks. Produces **Extraction Trust** | Conflict on a critical field (total, supplier, `bill_no`) |
| 4 | Vendor resolution | – | Exact match on tax ID / vendor code; check `disabled` / `on_hold` | Unknown or on-hold vendor |
| 5 | Duplicate check | – | Hard: same `(supplier, bill_no)`. Soft: same supplier + amount within ±7 days | Soft duplicate |
| 6 | PO match | (later: explain the variance) | Match PO, check price and qty within tolerance (e.g. 2%) | Variance beyond tolerance |
| 7 | Baseline coding | – | ERPNext rule: item → item group → brand → company default | – |
| 8 | **GL + cost-center coding** ⭐ | **Agent reads the description, retrieves vendor history, similar past lines, CoA and PO, then proposes account + cost center with evidence, or asks a question** | – | Low confidence, conflicting precedent, policy trigger |
| 9 | Policy & validation | – | Ledger, cost center, capex threshold, deferred expense, approval limits, citation check | Any hard failure |
| 10 | **Trust scoring** | – | Combine Extraction Trust × Coding Trust → **Invoice Trust %** → review tier + estimated review minutes | – |
| 11 | Draft PI | – | Build the draft PI from validated fields and coding (`docstatus 0`) | – |
| 12 | Review & approve | Wording of the question for finance | Review screen tailored to the tier (only flagged fields for AMBER). SoD check, approval bound to decision version | **Always**: approve, edit or reject. Effort depends on tier |
| 13 | Submit / post | – | Idempotent submit to the mock ERP → GL Entries | Posting failure after retries |
| 14 | Learn & calibrate | – | Approved coding → coding history. Reviewer edits → trust-score calibration data | – |

---

## 4. Component architecture

```mermaid
flowchart LR
  subgraph SRC["Invoice Source  [MOCK]"]
    PDF[/"invoice PDFs"/]
    CSV[/"invoices.csv / .xlsx<br/>(structured feed + ground truth)"/]
  end

  subgraph MD["Master & Context Data  [MOCK, read-only]"]
    VEN[(Suppliers)]
    COA[(Chart of Accounts)]
    CC[(Cost Centers)]
    PO[(Purchase Orders)]
    HIST[(Coding History)]
    POL[(Policy Config<br/>thresholds, weights, tiers)]
  end

  subgraph CORE["Purchase Invoice Agent (CLI)"]
    direction TB
    ING["1. Intake & Snapshot<br/>file hash dedupe"]

    subgraph EX["2. Extraction Ensemble"]
      direction LR
      P1["Primary LLM<br/>[STUB]"]
      V1["Verifier A<br/>(other provider) [STUB]"]
      V2["Verifier B<br/>(on demand) [STUB]"]
    end

    CON["3. Consensus Engine<br/>normalize · align lines ·<br/>field agreement"]
    XC["4. Cross-checks<br/>arithmetic · supplier master ·<br/>tax rates · PO amounts"]
    PRE["5. Pre-checks<br/>vendor hold · duplicate bill_no ·<br/>period"]
    BASE["6. Baseline Coder<br/>(ERPNext default-account chain)"]

    subgraph AG["7. Coding Agent  (autonomous zone)"]
      direction TB
      LLM["LLM Planner [STUB]"]
      TOOLS["Read-only tools"]
      OUT["propose_coding · ask_finance"]
      LLM <--> TOOLS
      LLM --> OUT
    end

    VAL["8. Guardrail Engine<br/>(deterministic)"]
    TS["9. Trust Scorer<br/>Extraction × Coding → %<br/>tier + review minutes"]
    RT{"10. Router /<br/>State Machine"}
    DRAFT["11. Draft Builder<br/>PI docstatus=0"]
    REV["12. Review Queue (CLI)<br/>sorted by tier ·<br/>approve · edit · answer · reject"]
    POST["13. Posting Service<br/>idempotency key"]
  end

  subgraph ERP["Mock ERPNext  [MOCK]"]
    PI[(Purchase Invoice)]
    GLE[(GL Entries)]
    IDK[(Idempotency Keys)]
  end

  subgraph STORE["System of Record (SQLite)"]
    INV[(invoices + state)]
    EXR[(extraction runs +<br/>field consensus)]
    DEC[(decisions — versioned)]
    TSC[(trust scores)]
    APR[(reviews / edits / approvals)]
    EVT[(events — append-only audit)]
  end

  PDF --> ING
  CSV --> ING
  ING --> EX
  ING -- structured row --> XC
  P1 & V1 & V2 --> CON --> XC
  XC -- critical conflict --> RT
  XC --> PRE --> BASE --> AG
  XC -.reads.-> MD
  TOOLS -.reads.-> MD
  OUT --> VAL --> TS --> RT
  RT -- GREEN / AMBER / RED --> DRAFT --> REV
  RT -- BLOCKED / question --> REV
  REV -- edit / answer --> VAL
  REV -- approve --> POST
  POST --> PI --> GLE
  POST <--> IDK
  REV -- approved coding --> HIST
  REV -- edits = calibration labels --> TSC

  CON -.-> EXR
  TS -.-> TSC
  VAL -.-> DEC
  RT -.-> INV
  REV -.-> APR
  ING & EX & CON & XC & AG & VAL & TS & RT & REV & POST -.log.-> EVT
```

### Component responsibilities

| Component | Responsibility | Can write to |
|---|---|---|
| **Intake & Snapshot** | Store the file and its hash. Same hash already seen → link to the existing invoice. Compute the intake fingerprint for CSV rows | `invoices`, `events` |
| **Extraction Ensemble** | Run the primary and verifier models on the same document, blind and schema-constrained. Results cached by `(file_sha256, model_id, prompt_version)` | `extraction_runs` |
| **Consensus Engine** | Normalize values, align line items, score agreement per field, pick the working value, flag conflicts | `field_consensus` |
| **Cross-checks** | Model-independent checks on the extracted data (§5.4). Apply caps to Extraction Trust | `events` |
| **Pre-checks** | Deterministic business gates (§7 G3–G6) | `events` |
| **Baseline Coder** | ERPNext-style default-account resolution. Used as evidence, as a disagreement signal, and for eval | `events` |
| **Coding Agent** | Tool-using loop with a step budget. Returns a structured proposal or a question | **Nothing directly.** It emits a proposal object only |
| **Guardrail Engine** | Validates the proposal against masters and policy | `decisions`, `events` |
| **Trust Scorer** | Computes Extraction Trust, Coding Trust, Invoice Trust %, tier and estimated review minutes | `trust_scores` |
| **Router / State Machine** | The only component that changes invoice state | `invoices`, `events` |
| **Draft Builder** | Builds a PI draft from validated fields and decision | `decisions` |
| **Review Queue** | Human actions, sorted by tier. Shows each model's value side by side for flagged fields. Edits are re-validated and re-scored | `reviews`, `approvals`, `events` |
| **Posting Service** | The only caller of `erp.submit()`. Idempotent | Mock ERP, `events` |
| **Mock ERP** | Stores PI + GL entries. Unique idempotency key. Returns the existing doc on a duplicate | Its own tables |

---

## 5. Extraction ensemble & Invoice Trust Score

### 5.1 Why

Reading an invoice is the most error-prone step for money values. One LLM gives no signal about *which* of its outputs are wrong, so a reviewer has to re-check everything. Independent readings that agree are much less likely to be wrong together. Where they disagree, the reviewer knows exactly which field to look at. That turns "review the whole invoice" into "check 1–2 flagged fields", and lets us estimate review effort per invoice and per batch.

### 5.2 Ensemble design

| Role | What | Why |
|---|---|---|
| **Primary** | Strongest vision-capable model. Its values are used by default | Best single-model accuracy |
| **Verifier A** | Model from a **different provider / family**. Always runs | Different training data → less correlated errors |
| **Verifier B** | A third model, or a non-LLM OCR + layout parser. Runs **on demand**: when A disagrees with the primary on a critical field, or the invoice total is above the high-value threshold | Tie-breaker. An OCR parser is fully independent of LLM failure modes |

Rules:

- **Blind:** verifiers never see the primary's output, so they can't anchor on it.
- **Same contract:** identical JSON schema, temperature 0, pinned prompt version, no tools (text inside the PDF can't trigger actions).
- **Cached:** results keyed by `(file_sha256, model_id, prompt_version)`. Re-processing an invoice reuses them, so there's no extra cost and the result is reproducible.
- **Degraded mode:** if a verifier fails or times out, the run continues with fewer models, but Extraction Trust is capped (see 5.4) because nothing corroborates the reading.

### 5.3 Field-level consensus

**Normalize before comparing:**

| Field type | Normalization | Match rule |
|---|---|---|
| Money | Decimal, 2 dp, currency stripped | Exact |
| Dates | ISO `YYYY-MM-DD` | Exact |
| `bill_no`, tax ID | Upper-case, strip spaces / `-` / `/` | Exact |
| Supplier name | Case-fold, strip legal suffixes (Pvt Ltd, Inc) | Fuzzy ≥ 0.9, but tax ID wins if present |
| Descriptions | Case-fold, whitespace | Token similarity ≥ 0.85 |

**Line alignment:** models may return lines in a different order, or split/merge them. Lines are paired across models by amount and description similarity before comparing. A different line count is a structural conflict on the `lines` field.

**Field criticality weights** (configurable in `policy.yaml`):

| Weight | Fields |
|---|---|
| **Critical (5)** | supplier tax ID / name, `bill_no`, `bill_date`, currency, `grand_total`, `tax_total` |
| **High (3)** | line amounts, qty, rate, PO number, due date, line count |
| **Low (1)** | line descriptions, addresses, payment terms text |

**Per-field agreement state:**

| State | Meaning | Score `s_f` | Working value | Flagged? |
|---|---|---|---|---|
| `UNANIMOUS` | All models agree | 1.0 | that value | No |
| `MAJORITY` | Primary + at least half the verifiers agree | 0.7 | primary | Yes if critical |
| `PRIMARY_OUTVOTED` | Verifiers agree with each other, not with the primary | 0.3 | majority value (low-weight fields only) | **Yes** |
| `CONFLICT` | No majority | 0.0 | primary | **Yes** |
| `MISSING` | No model found it | 0.0 if required | – | Yes if required |

Critical fields are **never auto-resolved** unless unanimous. The reviewer sees each model's value and picks one, which is fast.

**Raw agreement:** `A = Σ(w_f × s_f) / Σ(w_f)` over all compared fields.

### 5.4 Cross-checks (independent of the models)

These catch the case where all models agree on the same wrong value:

| ID | Cross-check | If it fails, cap Extraction Trust at |
|---|---|---|
| X1 | **Arithmetic**: `qty × rate = amount` for each line, `Σ lines + tax = grand_total` (±0.01) | 40% |
| X2 | **Supplier master**: extracted tax ID / name resolves to exactly one supplier. If bank details are on the invoice, they match the master | 60% |
| X3 | **Tax sanity**: tax rate matches an allowed rate in the supplier's tax template | 60% |
| X4 | **PO amounts** (if PO referenced): line rates / total within tolerance | 70% |
| X5 | **Date sanity**: `bill_date` not in the future and not older than 12 months | 70% |
| X6 | **Corroboration**: only the primary returned a result (verifiers failed) | 60% |

**Extraction Trust:** `E = min(A, all caps triggered)`.

For a **structured CSV row** there is no extraction step: `E = 1.0` if the schema check passes, but X1–X5 still apply. (A structured feed can still contain wrong numbers.)

### 5.5 Coding Trust

From the coding agent and its evidence (§6.3):

`C = 0.4 × precedent_agreement + 0.2 × baseline_agrees + 0.2 × model_confidence + 0.2 × citation_ok`

- `precedent_agreement`: share of the top-k similar human-approved history rows that use the proposed account.
- Any policy trigger (capex, prepaid, approval limit, new vendor) caps `C` at 50%, because a human has to decide anyway.
- Optional later: a second model independently proposes the coding (the same consensus idea), and agreement replaces `baseline_agrees` in the weighting.

### 5.6 Invoice Trust Score and review tiers

**Invoice Trust = E × C**, shown as a percentage. Both the reading and the coding have to be right for the draft to be right. Hard gate failures (duplicate, vendor on hold, closed period, invalid ledger) put the invoice in **BLOCKED**, whatever the score.

| Tier | Invoice Trust | What the reviewer does | Target effort |
|---|---|---|---|
| 🟢 **GREEN** | ≥ 95% | One-screen summary, approve | ~30 s |
| 🟡 **AMBER** | 80–95% | Check only the flagged fields: each model's value side by side, with page reference | ~2 min |
| 🔴 **RED** | < 80% | Full review against the document | ~5–10 min |
| ⛔ **BLOCKED** | gate failed / open question | Resolve the gate or answer the question first | – |

Example `pia show INV-0014` output:

```
Invoice Trust: 72%  (RED)      est. review: 6 min
  Extraction Trust: 78%   — 2 flagged fields
    grand_total   CONFLICT          primary ₹18,400.00 | verifier A ₹13,400.00 | verifier B ₹13,400.00
    tax_total     UNANIMOUS         ₹2,044.07
    X1 arithmetic PASS with verifier value ₹13,400.00, FAIL with primary value
  Coding Trust:     92%
    IT-SW-SUBS / ENG — 4 of 5 similar past invoices, baseline disagrees (GEN-EXP)
```

Batch view (`pia queue`): *"38 invoices: 24 GREEN, 9 AMBER, 3 RED, 2 BLOCKED. Estimated review time 52 min (manual baseline: ~3 h 10 min)."*

### 5.7 Calibration (making the % mean something)

At first the score is a **weighted heuristic**, not a probability, and the docs and CLI label it as "trust score". Once enough invoices have been reviewed:

- **Label:** for every reviewed invoice, record whether it was approved **with no field edits**.
- **Fit:** map raw score → observed no-edit rate (isotonic regression), per document type if needed.
- **Set tier cut-offs from data:** e.g. GREEN is the score range where the post-review edit rate is ≤ 1%.
- **Check:** `pia eval` prints a reliability table (score bucket vs. actual accuracy). If a bucket drifts, the thresholds tighten automatically until re-calibrated.

### 5.8 Trade-offs and risks

| Risk | Mitigation |
|---|---|
| **Correlated errors**: all models misread the same smudged digit | Cross-checks X1–X5. Diverse providers. Optional non-LLM OCR verifier |
| **Cost and latency**: 2–3 model calls per invoice | Verifier B only on demand. Results cached by file hash. Cheaper models as verifiers |
| **Data sent to several providers** | Provider list in config; DPA / data-residency review before enabling a provider; option to run a verifier locally |
| **Score taken as a guarantee** | Labelled as a trust score until calibrated. Human approval still required for every posting |

---

## 6. Coding agent design (the AI decision implemented in depth)

### 6.1 Tools

| Tool | Type | Purpose |
|---|---|---|
| `get_invoice(id)` | read | Verified invoice fields + lines (working values from consensus) |
| `lookup_vendor(vendor_id)` | read | Supplier master, default account, category |
| `search_coding_history(vendor_id?, text, k)` | read | Past human-approved codings, ranked by vendor match + text similarity |
| `list_accounts(filter)` | read | Leaf, enabled, non-frozen accounts (with account type) |
| `get_purchase_order(po_no)` | read | PO lines, if referenced |
| `get_policy()` | read | Capex threshold, deferred-expense rule, approval limits |
| `propose_coding(...)` | **terminal** | Submit the structured decision |
| `ask_finance(question, options, blocking_reason)` | **terminal** | Escalate with a specific question |

The agent has **no** tools to create vendors or accounts, change amounts, create drafts or post. Step budget: max 8 tool calls. Running out → automatic escalation.

### 6.2 Structured decision (per invoice line)

```json
{
  "invoice_id": "INV-0007",
  "decision_version": 1,
  "action": "propose | escalate",
  "lines": [{
    "line_no": 1,
    "ledger_id": "IT-SW-SUBS",
    "cost_center": "ENG",
    "treatment": "expense | prepaid | fixed_asset",
    "confidence": 0.86,
    "evidence": [
      {"type": "history", "ref": "HIST-031", "why": "Same vendor, 'annual plan', coded Prepaid last year"},
      {"type": "master",  "ref": "VEN-FIGMA", "why": "Vendor category = SaaS"}
    ],
    "reasoning": "12-month subscription billed upfront → prepaid, amortized"
  }],
  "baseline": {"ledger_id": "GEN-EXP", "agrees": false},
  "escalation": null | {
    "question": "₹1,92,000 Dell laptop invoice is above the ₹50,000 capitalization threshold. Capitalize to Fixed Assets – IT Equipment, or expense to IT Hardware (Consumable)?",
    "options": ["FA-IT-EQUIP", "IT-HW-EXP"],
    "blocking_reason": "policy:capex_threshold"
  },
  "tool_calls": ["get_invoice", "lookup_vendor", "search_coding_history", "get_policy", "propose_coding"]
}
```

### 6.3 Coding confidence signals

| Signal | Source |
|---|---|
| Model confidence | LLM output |
| Precedent agreement: share of top-k similar history rows with the same account | Retrieval |
| Baseline agreement | Baseline Coder |
| All evidence refs actually returned by tools in this run | Citation check |
| No policy triggers | Guardrail Engine |

These feed Coding Trust (§5.5). The coding agent's own routing: a proposal that passes the guardrails goes to the Trust Scorer. A question (`ask_finance`) or a guardrail failure → `NEEDS_REVIEW`.

---

## 7. Guardrails & validations

### Extraction (on the ensemble output)

| ID | Guardrail | On failure |
|---|---|---|
| E1 | **Strict schema** for every model's output | Retry once, then drop that model (degraded mode, X6 cap) |
| E2 | **Critical-field conflict** on supplier identity or `grand_total` | `NEEDS_REVIEW` (extraction conflict) **before** coding, because vendor, duplicate and PO checks depend on these |
| E3 | Critical-field conflict on other fields (`bill_date`, `tax_total`, `bill_no`) | Continue. Field flagged, tier ≤ AMBER |
| E4 | **Cross-checks X1–X6** | Cap Extraction Trust (§5.4) |
| E5 | **No tools for extraction models**, document passed as data | – (structural: injected text in a PDF can't trigger actions) |
| E6 | **File-hash duplicate** at intake | `DUPLICATE` before any model call |

### Business pre-checks (deterministic gates)

| ID | Guardrail | On failure |
|---|---|---|
| G1 | **Schema**: required fields, types, positive amounts, valid ISO dates, known currency | `REJECTED_INPUT` |
| G2 | **Arithmetic** (same as X1, enforced as a gate for structured rows) | `NEEDS_REVIEW` (reason: totals mismatch) |
| G3 | **Vendor**: exists, not `disabled`, not blocked by `on_hold` / `hold_type`, currency matches supplier | `BLOCKED` |
| G4 | **Hard duplicate**: `(supplier, normalized bill_no)` already exists | `DUPLICATE` (no processing) |
| G4b | **Soft duplicate**: same supplier + same total within ±7 days | `NEEDS_REVIEW` |
| G5 | **Posting period**: posting date in an open fiscal year / accounting period | `BLOCKED` |
| G6 | **PO match** (if PO referenced): price and qty within tolerance | `NEEDS_REVIEW` with variance detail |

### On the coding model's output

| ID | Guardrail | On failure |
|---|---|---|
| M1 | **Strict schema**: output parses into the decision model, enums valid | One retry, then `NEEDS_REVIEW` |
| M2 | **Ledger validity**: `ledger_id` exists, `is_group = 0`, not `disabled`, not `freeze_account`, `root_type ∈ {Expense, Asset}` | `NEEDS_REVIEW` |
| M3 | **Cost-center validity**: exists, leaf, enabled | `NEEDS_REVIEW` |
| M4 | **Citation check**: every evidence `ref` must have appeared in a tool result during this run (no invented precedent) | `NEEDS_REVIEW` |
| M5 | **No money from the coding model**: any amount in the proposal is ignored. The draft copies amounts from the verified extraction | – (structural) |
| M6 | **Step budget**: more than 8 tool calls or a timeout | Auto-escalate |
| M7 | **Prompt-injection isolation**: description text is passed as quoted data, and the model has no write tools | – (structural) |

### Policy (accounting judgment that always needs a human)

| ID | Rule | Effect |
|---|---|---|
| P1 | Line amount ≥ **capitalization threshold** and the account is not an asset account (or the description looks like equipment) | Force `ask_finance` (capex vs. opex) |
| P2 | Service period > 1 month billed upfront | Suggest `prepaid` / deferred expense, human confirms |
| P3 | Grand total > **approval limit** | Requires the `senior_approver` role |
| P4 | Agent and baseline disagree **and** no precedent | `NEEDS_REVIEW` |
| P5 | First invoice from a vendor (no history) | `NEEDS_REVIEW` |

### Write-path guardrails

| ID | Guardrail |
|---|---|
| W1 | Models can only *propose*. Draft creation happens in the Draft Builder after validation passes |
| W2 | **Submit requires an approval record** whose `decision_hash` equals the current decision (fields + coding). Any edit after approval invalidates it |
| W3 | **Segregation of duties**: the approver must be a human with the `finance_approver` role. Whoever edited a decision cannot approve the same version |
| W4 | Human edits are re-run through cross-checks, M2/M3 and P1–P3, then re-scored. Editing an amount requires a reason. Overriding a policy flag requires a reason |
| W5 | Only the Posting Service calls `erp.submit()`, and only from state `APPROVED` |
| W6 | A low trust score never blocks approval by itself, but RED invoices can't be bulk-approved |

### Idempotency (no double posting, no double extraction)

| Layer | Mechanism |
|---|---|
| Intake | Same file hash → existing invoice. For CSV rows: `fingerprint = sha256(supplier_id + normalized bill_no)`, unique |
| Extraction | Cached by `(file_sha256, model_id, prompt_version)`. Re-processing reuses results |
| Processing | `process` on an invoice already in `APPROVED` / `POSTED` / `DUPLICATE` is a no-op. On `READY_FOR_APPROVAL` it creates a new *decision version* and never touches the ERP |
| Posting | `idempotency_key = sha256(company + supplier_id + bill_no)`. The mock ERP keeps a unique index. A repeat submit returns the **existing** PI number |
| Crash safety | State goes to `POSTING` *before* the ERP call. On retry the service first asks the ERP "do you have this key?" and reconciles instead of re-submitting |

---

## 8. Invoice lifecycle (state machine)

```mermaid
stateDiagram-v2
  [*] --> RECEIVED: ingest
  RECEIVED --> DUPLICATE: E6 same file hash / G4 hard duplicate
  RECEIVED --> REJECTED_INPUT: G1 schema fail (structured row)
  RECEIVED --> EXTRACTING: PDF
  RECEIVED --> PRECHECKED: structured row passes G1–G6

  EXTRACTING --> NEEDS_REVIEW: E2 critical conflict (supplier / total)
  EXTRACTING --> PRECHECKED: consensus + cross-checks done, G3–G6 pass
  EXTRACTING --> BLOCKED: G3 vendor hold / G5 closed period

  PRECHECKED --> AGENT_RUNNING: process
  AGENT_RUNNING --> READY_FOR_APPROVAL: proposal valid → trust scored (GREEN / AMBER / RED)
  AGENT_RUNNING --> NEEDS_REVIEW: ask_finance / validator fail / budget hit

  NEEDS_REVIEW --> PRECHECKED: human resolves extraction conflict → re-checks
  NEEDS_REVIEW --> READY_FOR_APPROVAL: human answers or edits → re-validated + re-scored
  NEEDS_REVIEW --> REJECTED: human rejects
  BLOCKED --> PRECHECKED: gate cleared (vendor released / period reopened)
  BLOCKED --> REJECTED

  READY_FOR_APPROVAL --> NEEDS_REVIEW: human edits (approval reset)
  READY_FOR_APPROVAL --> APPROVED: human approves (bound to decision hash)
  READY_FOR_APPROVAL --> REJECTED

  APPROVED --> POSTING: post
  POSTING --> POSTED: ERP ack (PI no.)
  POSTING --> POST_FAILED: ERP error / timeout
  POST_FAILED --> POSTING: retry (same idempotency key)
  POSTED --> POSTED: re-process / re-post = no-op

  POSTED --> [*]
  REJECTED --> [*]
  DUPLICATE --> [*]
  REJECTED_INPUT --> [*]
```

In ERPNext terms, `READY_FOR_APPROVAL` corresponds to a PI with `docstatus = 0` (Draft), and `POSTED` to `docstatus = 1` (Submitted, GL entries created). The trust tier is an attribute of `READY_FOR_APPROVAL`, not a separate state.

---

## 9. Key flows

### 9.1 Extraction consensus: primary model outvoted

*Scanned AWS invoice, total printed as ₹13,400.00. The primary model reads ₹18,400.00.*

```mermaid
sequenceDiagram
  autonumber
  participant ING as Intake
  participant P as Primary LLM [stub]
  participant A as Verifier A [stub]
  participant B as Verifier B [stub]
  participant C as Consensus Engine
  participant X as Cross-checks
  participant TS as Trust Scorer
  actor FIN as Finance (CLI)

  ING->>ING: sha256(file) not seen before
  par blind extraction
    ING->>P: extract(file)
    ING->>A: extract(file)
  end
  P-->>C: grand_total 18,400.00
  A-->>C: grand_total 13,400.00
  C->>C: critical field disagrees → call Verifier B
  ING->>B: extract(file)
  B-->>C: grand_total 13,400.00
  C->>C: PRIMARY_OUTVOTED on grand_total (critical → not auto-resolved)
  C->>X: X1 arithmetic: Σ lines + tax = 13,400.00 ✓ (fails with 18,400.00)
  X->>TS: Extraction Trust capped, 1 flagged field
  TS-->>FIN: NEEDS_REVIEW (E2) — "grand_total: 18,400 vs 13,400 (2 of 3 + arithmetic)"
  FIN->>C: pick 13,400.00 (reason: matches lines)
  C->>X: re-run cross-checks → pass
  Note over FIN,X: continues to pre-checks → coding → trust score
```

### 9.2 Happy path: invoice the agent handles well

*"Figma — Annual Organization plan, 12 seats, Jan–Dec 2027"* (all three models agree, known vendor, precedent exists)

```mermaid
sequenceDiagram
  autonumber
  actor FIN as Finance (CLI)
  participant EX as Extraction + Consensus
  participant AG as Coding Agent [LLM stub]
  participant T as Tools (read-only)
  participant V as Guardrail Engine
  participant TS as Trust Scorer
  participant DB as Audit / Decision Store
  participant ERP as Mock ERPNext

  EX->>DB: all critical fields UNANIMOUS, X1–X5 pass → Extraction Trust 99%
  EX->>AG: run(invoice, baseline = GEN-EXP)
  AG->>T: lookup_vendor(FIGMA)
  AG->>T: search_coding_history(FIGMA, "annual plan")
  T-->>AG: HIST-031 → PREPAID-EXP (approved 2026)
  AG->>T: get_policy()
  AG->>V: propose_coding(PREPAID-EXP, ENG, conf .88, evidence)
  V->>V: M1–M7 pass, P2 prepaid confirmed by precedent
  V->>TS: decision v1
  TS->>DB: Invoice Trust 96% → GREEN, est. 30 s
  TS-->>FIN: READY_FOR_APPROVAL (draft PI, docstatus 0)
  FIN->>DB: approve INV-0007 (decision_hash v1)
  DB->>ERP: submit(PI, idempotency_key)
  ERP-->>DB: PI-2027-00042, GL: Dr Prepaid / Cr Creditors → POSTED
```

### 9.3 Ambiguous path: invoice the agent escalates

*"Dell — Latitude 5440 + dock, qty 4, ₹1,92,000"* (extraction is clean, but vendor history shows both IT-HW-EXP and FA-IT-EQUIP, and the amount is above the capex threshold)

```mermaid
sequenceDiagram
  autonumber
  actor FIN as Finance (CLI)
  participant AG as Coding Agent
  participant T as Tools
  participant V as Guardrail Engine
  participant TS as Trust Scorer
  participant DB as Store

  AG->>T: search_coding_history(DELL, "laptop")
  T-->>AG: HIST-012 IT-HW-EXP (mouse, ₹2k), HIST-019 FA-IT-EQUIP (laptops, ₹2.1L)
  AG->>T: get_policy() → capex threshold ₹50,000
  AG->>V: ask_finance("Capitalize to FA-IT-EQUIP or expense?", options, policy:capex_threshold)
  V->>DB: decision v1 (escalate) + evidence
  V-->>FIN: NEEDS_REVIEW — specific question shown (Extraction Trust 98%, Coding Trust capped 50%)
  FIN->>V: answer FA-IT-EQUIP, CC=ENG
  V->>V: re-validate (M2, M3, P1 satisfied by human)
  V->>TS: decision v2 (human edit, diff stored) → re-score
  Note over FIN,DB: → READY_FOR_APPROVAL → approve → post (as in 9.2)
  DB->>DB: append to coding history as a human-confirmed label
```

### 9.4 Posting retry / reprocessing

```mermaid
sequenceDiagram
  autonumber
  participant PS as Posting Service
  participant DB as Store
  participant ERP as Mock ERPNext

  PS->>DB: state APPROVED → POSTING (key K)
  PS->>ERP: submit(PI, K)
  ERP--xPS: timeout (PI was actually created)
  PS->>DB: POST_FAILED
  Note over PS: operator runs `pia post INV-0007` again
  PS->>ERP: get_by_key(K)
  ERP-->>PS: exists → PI-2027-00042
  PS->>DB: POSTED (reconciled, no second submit)
  Note over PS,ERP: `process` / `post` on POSTED → no-op, logged. Extraction is served from cache.
```

---

## 10. Data model (system of record)

```mermaid
erDiagram
  INVOICE ||--o{ INVOICE_LINE : has
  INVOICE ||--o| SOURCE_DOCUMENT : from
  SOURCE_DOCUMENT ||--o{ EXTRACTION_RUN : read_by
  INVOICE ||--o{ FIELD_CONSENSUS : fields
  INVOICE ||--o{ AGENT_RUN : processed_by
  AGENT_RUN ||--o{ TOOL_CALL : made
  INVOICE ||--o{ DECISION : versions
  DECISION ||--o| TRUST_SCORE : scored_as
  DECISION ||--o{ REVIEW_ACTION : reviewed_by
  DECISION ||--o| APPROVAL : approved_as
  INVOICE ||--o| ERP_POSTING : posted_as
  INVOICE ||--o{ EVENT : audit

  INVOICE {
    string id PK
    string fingerprint UK
    string supplier_id
    string bill_no
    string state
  }
  SOURCE_DOCUMENT {
    string sha256 UK
    string path
    string kind
  }
  EXTRACTION_RUN {
    string id PK
    string role
    string model_id
    string prompt_version
    json raw_output
    int latency_ms
    float cost
  }
  FIELD_CONSENSUS {
    string field_path
    json values_by_model
    string agreement_state
    string working_value
    int weight
    bool flagged
  }
  DECISION {
    string id PK
    int version
    string action
    json lines
    json escalation
    string decision_hash
    string author
  }
  TRUST_SCORE {
    float extraction_trust
    float coding_trust
    float invoice_trust
    string tier
    json caps_applied
    float est_review_minutes
    string calibration_version
  }
  TOOL_CALL {
    string id PK
    string tool
    json input
    json output
    int seq
  }
  REVIEW_ACTION {
    string id PK
    string user
    string type
    json diff
    string reason
  }
  APPROVAL {
    string id PK
    string user
    string role
    string decision_hash
    datetime at
  }
  ERP_POSTING {
    string idempotency_key UK
    string pi_number
    json gl_entries
    datetime at
  }
  EVENT {
    int seq PK
    string invoice_id
    string type
    json payload
    string prev_hash
  }
```

`EVENT` is append-only and hash-chained (`prev_hash`), so tampering shows up. `pia audit <id>` replays it as a readable timeline: source file → each model's extraction → consensus and cross-checks → tool calls → decision → trust score → edits → approval → posting.

---

## 11. Autonomy boundary

| The system can do on its own | Needs a human | Never allowed |
|---|---|---|
| Extract fields with several models and score agreement | Resolve critical-field conflicts | Submit / post without approval |
| Read masters, PO, history, policy | Approve every posting (prototype) | Create or edit vendors or accounts |
| Propose account, cost center, treatment | Answer escalations (capex, prepaid, new vendor) | Coding agent changing any amount |
| Decide to fetch more context or call a tie-break verifier | Override a policy flag or edit an amount (with reason) | Approve its own proposal |
| Escalate with a specific question | Approve above the approval limit (senior) | Cite records it didn't retrieve |

### Autonomy ladder (what evidence earns more)

| Level | Autonomy | Evidence required |
|---|---|---|
| L0 (prototype) | Propose only, human approves everything, effort guided by trust tier | – |
| L1 | Bulk-approve GREEN invoices | Trust score calibrated. GREEN post-review edit rate ≤ 1% over 200+ invoices. Error capture rate ≥ 95% (wrong primary values flagged by disagreement or cross-checks) |
| L2 | Auto-submit GREEN invoices for a specific **(vendor, account)** pair under the approval limit | ≥ 99% no-edit approval over the last 30 for that pair, zero policy overrides, recurring amount within ±10% |
| L3 | Auto-submit GREEN by category | Sustained L2 metrics + monthly sample audit with no material errors. Instant rollback to L1 on any miscode or calibration drift |

### Evaluation metrics (`pia eval`)

| Metric | What it tells us |
|---|---|
| Field accuracy per model and for the consensus value | Is the ensemble better than the primary alone? |
| **Error capture rate**: share of wrong primary values that were flagged | The key safety number for the trust score |
| False-alarm rate: flagged fields that were actually right | Wasted reviewer time |
| Calibration table: score bucket vs. actual no-edit rate | Does 95% mean 95%? |
| Coding accuracy: agent vs. ERPNext baseline | What the baseline missed |
| Estimated vs. manual review minutes | Human effort saved |

---

## 12. Mocked components

| Component | Mock |
|---|---|
| Invoice source | `data/invoices.csv` (≈18 crafted scenarios) is both the structured feed **and the ground truth**. `pia gen-pdfs` renders each row to a PDF in `data/pdfs/` |
| Extraction models | `ModelProvider` interface with three roles (primary, verifier A, verifier B). `StubProvider` returns scripted per-model outputs from `data/extraction_fixtures/<invoice>/<role>.json`, including deliberate misreads and timeouts, so tests are deterministic. A `LiveProvider` comes later |
| Coding model | Same `ModelProvider` interface, scripted tool-call sequences |
| Master data | CSVs: suppliers, chart of accounts, cost centers, POs, coding history. `policy.yaml` for thresholds, field weights, tier cut-offs |
| ERPNext | `MockERP` (SQLite tables `purchase_invoice`, `gl_entry`, unique `idempotency_key`; can simulate timeouts) |
| Users / roles | CLI `--user` flag + a `users.csv` with roles |

Because the PDFs are generated from the CSV, every extraction can be scored against ground truth. That's what makes the error capture rate and calibration measurable in the prototype.

### Synthetic scenarios to include

| # | Scenario | Expected route |
|---|---|---|
| 1 | Recurring AWS bill, strong precedent, all models agree | GREEN → POSTED |
| 2 | Figma annual plan (prepaid) | GREEN (prepaid) |
| 3 | Amazon: office chairs (multi-category vendor) | GREEN/AMBER, baseline wrong |
| 4 | Dell laptops above the capex threshold | NEEDS_REVIEW (capex question) |
| 5 | Vague "Q3 services per SOW" from a consultant | NEEDS_REVIEW (specific question) |
| 6 | New vendor, no history | NEEDS_REVIEW (P5) |
| 7 | Totals don't add up on the invoice itself | RED (X1 cap) |
| 8 | Same `bill_no` resubmitted | DUPLICATE |
| 9 | Vendor on hold | BLOCKED (G3) |
| 10 | PO price variance of 8% | NEEDS_REVIEW (G6) |
| 11 | Coding stub cites a non-existent history ID | NEEDS_REVIEW (M4) |
| 12 | Description with a prompt-injection string | Coded normally / no effect |
| 13 | Primary misreads total, both verifiers agree with each other | NEEDS_REVIEW (E2), reviewer picks the value |
| 14 | **All models agree on a wrong tax amount** | RED: X1 arithmetic cap (consensus ≠ correctness) |
| 15 | Verifier A times out, only the primary answers | AMBER/RED (X6 corroboration cap) |
| 16 | Models disagree only on a line description | AMBER, one low-weight flag |
| 17 | Same PDF uploaded twice | DUPLICATE (file hash), no model calls |
| 18 | Bank account on the invoice differs from the supplier master | RED (X2) |

---

## 13. CLI surface (for the implementation phase)

```
pia gen-pdfs                    # render synthetic PDFs from data/invoices.csv
pia ingest data/pdfs/ | data/invoices.csv
pia process <id> | --all
pia queue [--tier RED] [--state NEEDS_REVIEW]   # sorted by tier, with est. review time
pia show <id>                   # trust breakdown, flagged fields per model, decision, evidence, tool calls
pia resolve <id> --field grand_total --value 13400.00 --reason "..." --user priya
pia answer <id> --option FA-IT-EQUIP --cc ENG --user priya
pia edit <id> --line 1 --ledger X --reason "..." --user priya
pia approve <id> --user ravi
pia approve --tier GREEN --user ravi            # bulk approve (L1, disabled until calibrated)
pia reject <id> --reason "..." --user ravi
pia post <id>                   # idempotent
pia audit <id>                  # full replayable timeline
pia eval                        # extraction accuracy, error capture, calibration, coding vs baseline
```

---

## 14. What's next: payments & bank reconciliation (brief)

- **Payments:** once PIs are posted, automate a **payment run proposal**: due-date and early-payment-discount optimization, grouped by supplier, with a hold check. It's deterministic first. AI would only help flag anomalies (bank-detail change just before payment = fraud signal, which the X2 cross-check already starts to catch). A human always releases payments.
- **Bank reconciliation:** best next target for AI. Matching bank lines to Payment Entries/PIs is high-volume and fuzzy (partial payments, combined remittances, truncated narrations). Exact amount + reference matches are deterministic. The AI suggests matches for the rest and explains them, and a human confirms. The same trust-tier idea applies: high-confidence matches get one-click confirmation. This is ERPNext's *Bank Reconciliation Tool* with an assist layer.

---

## 15. Proposed repo layout (later)

```
AI Accountant/
├─ erpnext/                     # upstream reference (frappe/erpnext), untouched
└─ purchase_invoice_agent/      # this app
   ├─ README.md                 # overview, HLD diagram, walkthroughs
   ├─ docs/HLD.md               # this document
   ├─ data/                     # synthetic CSVs, pdfs/, extraction_fixtures/, policy.yaml
   ├─ purchase_invoice_agent/   # Python package (CLI entry point: `pia`)
   │  ├─ cli.py
   │  ├─ intake.py  prechecks.py  baseline.py
   │  ├─ extraction/ (ensemble.py, consensus.py, crosschecks.py, normalize.py)
   │  ├─ trust.py               # extraction trust, coding trust, tiers, calibration
   │  ├─ agent/ (loop.py, tools.py, schemas.py)
   │  ├─ providers/ (base.py, stub.py, live.py)
   │  ├─ guardrails.py  router.py  drafts.py  review.py
   │  ├─ posting.py  erp/{mock_erp.py, erpnext_adapter.py (later)}
   │  └─ store.py  audit.py
   └─ tests/                    # scenario tests with stub providers, idempotency, consensus, calibration
```
