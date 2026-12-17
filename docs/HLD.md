# Purchase Invoice Agent — High-Level Design (Prototype)

> Scope: a CLI prototype that takes a vendor invoice (PDF or a structured CSV/Excel row) and gets it as close as safely possible to a **submitted ERPNext-style Purchase Invoice**.
>
> AI is used for three decisions:
> 1. **Extraction with multi-LLM consensus.** Several models read the invoice independently. Agreement between them, plus deterministic cross-checks, gives every invoice an **Invoice Trust Score (%)**, which tells finance how much review it needs.
> 2. **GL account + cost-center coding** from free-text descriptions, grounded in past coding decisions. This is the decision implemented in depth.
> 3. **Mismatch investigation.** When the invoice doesn't match its PO or goods receipt, an agent works out *why* (partial delivery, contract price change, freight line, unit-of-measure, overbilling) and proposes what to do, before a person is asked. Built as a second agent path with a few scenarios.
>
> Everything external (ERP, models, invoice source) is mocked.
>
> **Implemented in this repository:** the full structured-feed pipeline (intake, pre-checks, three-way match, coding agent, guardrails, trust score, human review, idempotent posting, audit trail). §5 (extraction ensemble) and §7 (mismatch investigator) are specified designs; the dataset includes their inputs and fixtures.
>
> **Relationship to ERPNext:** ERPNext (`../../erpnext`, upstream `frappe/erpnext`, `develop`) is the **reference** for the accounting workflow, field names and validations. It is not modified. This app runs standalone against a **Mock ERP** that copies the ERPNext Purchase Invoice contract (`docstatus`, `bill_no`, GL Entry shape). That keeps the prototype runnable without a Frappe bench, and an `ERPNextAdapter` (REST: `POST /api/resource/Purchase Invoice`, then submit) can replace the mock behind the same `ERP` interface with no change to the agent or guardrails.

---

## 1. Design principles

1. **The model proposes, code disposes.** LLMs only produce *proposals* (extracted fields, coding). Deterministic code decides whether a proposal can move forward.
2. **Don't trust one model's reading of money.** Amounts, invoice numbers and supplier identity are accepted automatically only when independent models agree **and** deterministic cross-checks (arithmetic, supplier master, PO) pass.
3. **Consensus is evidence, not proof.** Models can agree on the same wrong value. Arithmetic and master-data checks are independent of the models and can cap the trust score, whatever the agreement.
4. **Trust drives review effort; it doesn't skip review.** The trust score decides *how much* a human needs to look at. Every posting is approved by a human; §12 sets out the evidence that would justify more autonomy.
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
| **Purchase Order / Purchase Receipt** (PO item `received_qty`, `billed_amt`) | `purchase_orders.csv`, `purchase_receipts.csv`. Three-way match (ordered vs. received vs. billed) and a cross-check of extracted amounts |
| **Buying Settings**: `po_required`, `pr_required`. **Over-billing allowance** (Accounts Settings, overridable per Item) | Same rules in `policy.yaml`. In ERPNext these only **block or warn** ("over limit by …"). They never explain the difference. That gap is what the mismatch investigator fills |
| **Blanket Order** (agreed rates over a period) | `price_agreements.csv`, the evidence that a price change was agreed |
| **Debit Note** (Purchase Invoice with `is_return = 1`, `return_against`) | `debit_notes.csv` (past credit/debit notes per supplier). The investigator can *propose* one, never create it |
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
| PO / receipt required before invoicing | `purchase_invoice.py` → `po_required()`, `pr_required()`. Settings in `erpnext/buying/doctype/buying_settings/` |
| Over-billing / over-receipt allowance (block with "over limit") | `erpnext/controllers/status_updater.py` → `check_overflow_with_allowance()`, `limits_crossed_error()` |
| Agreed rates | `erpnext/manufacturing/doctype/blanket_order/` |

**What the coding baseline misses (and why AI here):** ERPNext codes reliably when an invoice line maps to a configured Item. Real vendor invoices often don't: *"Pixelboard Organization plan – annual, 12 seats"*, *"Ferro ProBook 14 laptop with USB-C dock"*, *"Q3 retainer per SOW-17"*. These either hit the default expense account or need an accountant to look up how the vendor was coded last time. The agent removes that lookup-and-judge step and keeps a human on the final call.

**What the matching baseline misses:** when an invoice doesn't match its PO or receipt, ERPNext stops with "over limit by X". The AP clerk then pulls up the PO, the receipt and the contract, emails the buyer or the warehouse, and waits. Most of these turn out to have a mundane cause (goods still in transit, an agreed price increase, freight billed separately). The investigator does that legwork and hands the reviewer an explanation plus one proposed action, or one specific question for the right person.

---

## 3. Workflow map: AI vs. deterministic vs. human

| # | Step | AI | Deterministic | Human acts when… |
|---|---|---|---|---|
| 1 | Intake | – | Accept PDF or CSV/XLSX row. Store the file + SHA-256. Same file hash already seen → duplicate, stop (no model cost) | File unreadable |
| 2 | **Extraction** ⭐ | **Primary LLM + 2 verifier LLMs each extract the invoice independently (blind)** | Schema-constrained output, normalization (money, dates, `bill_no`), line alignment | – |
| 3 | **Consensus & cross-checks** | – | Field-by-field agreement, weighted by how critical the field is. Arithmetic, supplier-master, tax-rate, PO cross-checks. Produces **Extraction Trust** | Conflict on a critical field (total, supplier, `bill_no`) |
| 4 | Vendor resolution | – | Exact match on tax ID / vendor code; check `disabled` / `on_hold` | Unknown or on-hold vendor |
| 5 | Duplicate check | – | Hard: same `(supplier, bill_no)`. Soft: same supplier + amount within ±7 days | Soft duplicate |
| 6 | Three-way match | – | Compare invoice vs. PO vs. receipt: price, qty, amount within tolerance (e.g. 2% / over-billing allowance) | – |
| 6a | **Mismatch investigation** ⭐ (only when 6 fails) | **Agent retrieves PO, receipts, agreed rates, past invoices and debit notes, classifies the cause and proposes an action, or asks the buyer / warehouse one specific question** | Explanation must reconcile the variance numerically. Proposed action from a fixed list | Always confirms the action. Gets a specific question instead of a raw variance |
| 7 | Baseline coding | – | ERPNext rule: item → item group → brand → company default | – |
| 8 | **GL + cost-center coding** ⭐ | **Agent reads the description, retrieves vendor history, similar past lines, CoA and PO, then proposes account + cost center with evidence, or asks a question** | – | Low confidence, conflicting precedent, policy trigger |
| 9 | Policy & validation | – | Ledger, cost center, capex threshold, deferred expense, approval limits, citation check | Any hard failure |
| 10 | **Trust scoring** | – | Combine Extraction × Coding × Investigation Trust → **Invoice Trust %** → review tier + estimated review minutes | – |
| 11 | Draft PI | – | Build the draft PI from validated fields and coding (`docstatus 0`) | – |
| 12 | Review & approve | Wording of the question for finance | Review screen tailored to the tier (only flagged fields for AMBER). SoD check, approval bound to decision version | **Always**: approve, edit or reject. Effort depends on tier |
| 13 | Submit / post | – | Idempotent submit to the mock ERP → GL Entries | Posting failure after retries |
| 14 | Learn & calibrate | – | Approved coding → coding history. Reviewer edits → trust-score calibration data | – |

---

## 4. Component architecture

> **One-page summary:** the submission's one-page HLD (autonomous zone, where decisions and approvals are stored, the ambiguous-invoice and posting-retry paths, mocked parts) is in the [README](../README.md#high-level-design-one-page), with its source in [diagrams/hld.mmd](diagrams/hld.mmd) and a rendered [PNG](diagrams/hld.png). The diagram below is the detailed component view.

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
    GRN[(Purchase Receipts)]
    PA[(Price Agreements)]
    DN[(Past invoices &<br/>debit notes)]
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
    XC["4. Cross-checks<br/>arithmetic · supplier master ·<br/>tax rates · PO reference"]
    PRE["5. Pre-checks + three-way match<br/>vendor hold · duplicate bill_no ·<br/>period · PO / receipt match"]

    subgraph MI["6. Mismatch Investigator  (autonomous zone)"]
      direction TB
      MLLM["LLM [STUB]"]
      MTOOLS["Read-only tools<br/>compute_variance · receipts ·<br/>price agreements · debit notes"]
      MOUT["propose_resolution · ask_party"]
      MLLM <--> MTOOLS
      MLLM --> MOUT
    end

    BASE["7. Baseline Coder<br/>(ERPNext default-account chain)"]

    subgraph AG["8. Coding Agent  (autonomous zone)"]
      direction TB
      LLM["LLM Planner [STUB]"]
      TOOLS["Read-only tools"]
      OUT["propose_coding · ask_finance"]
      LLM <--> TOOLS
      LLM --> OUT
    end

    VAL["9. Guardrail Engine<br/>(deterministic)<br/>incl. reconciliation check"]
    TS["10. Trust Scorer<br/>Extraction × Coding × Investigation → %<br/>tier + review minutes"]
    RT{"11. Router /<br/>State Machine"}
    DRAFT["12. Draft Builder<br/>PI docstatus=0"]
    REV["13. Review Queue (CLI)<br/>sorted by tier ·<br/>approve · edit · answer · reject"]
    POST["14. Posting Service<br/>idempotency key"]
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
    INVS[(investigations)]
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
  XC --> PRE
  PRE -- match ok / no PO --> BASE --> AG
  PRE -- match fails --> MI
  MOUT --> VAL
  VAL -- "reconciled: accept" --> BASE
  VAL -- "hold / question / unreconciled" --> RT
  XC -.reads.-> MD
  TOOLS -.reads.-> MD
  MTOOLS -.reads.-> MD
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
  VAL -.-> INVS
  RT -.-> INV
  REV -.-> APR
  ING & EX & CON & XC & MI & AG & VAL & TS & RT & REV & POST -.log.-> EVT
```

### Component responsibilities

| Component | Responsibility | Can write to |
|---|---|---|
| **Intake & Snapshot** | Store the file and its hash. Same hash already seen → link to the existing invoice. Compute the intake fingerprint for CSV rows | `invoices`, `events` |
| **Extraction Ensemble** | Run the primary and verifier models on the same document, blind and schema-constrained. Results cached by `(file_sha256, model_id, prompt_version)` | `extraction_runs` |
| **Consensus Engine** | Normalize values, align line items, score agreement per field, pick the working value, flag conflicts | `field_consensus` |
| **Cross-checks** | Model-independent checks on the extracted data (§5.4). Apply caps to Extraction Trust | `events` |
| **Pre-checks** | Deterministic business gates and three-way match (§8 G3–G6) | `events` |
| **Mismatch Investigator** | Tool-using loop, only when the match fails. Classifies the cause of the variance and proposes one action from a fixed list, or asks the buyer / warehouse / finance one question (§7) | **Nothing directly.** It emits a resolution object only |
| **Baseline Coder** | ERPNext-style default-account resolution. Used as evidence, as a disagreement signal, and for eval | `events` |
| **Coding Agent** | Tool-using loop with a step budget. Returns a structured proposal or a question | **Nothing directly.** It emits a proposal object only |
| **Guardrail Engine** | Validates coding proposals against masters and policy. Runs the reconciliation check on investigator resolutions | `decisions`, `investigations`, `events` |
| **Trust Scorer** | Computes Extraction, Coding and Investigation Trust, Invoice Trust %, tier and estimated review minutes | `trust_scores` |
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
| X4 | **PO reference**: extracted PO number exists and belongs to this supplier. (Amount differences are *not* an extraction error. They go to the three-way match and the mismatch investigator, §7) | 70% |
| X5 | **Date sanity**: `bill_date` not in the future and not older than 12 months | 70% |
| X6 | **Corroboration**: only the primary returned a result (verifiers failed) | 60% |

**Extraction Trust:** `E = min(A, all caps triggered)`.

For a **structured CSV row** there is no extraction step: `E = 1.0` if the schema check passes, but X1–X5 still apply. (A structured feed can still contain wrong numbers.)

### 5.5 Coding Trust

From the coding agent and its evidence (§6.3):

`C = 0.4 × precedent_agreement + 0.2 × baseline_agrees + 0.2 × model_confidence + 0.2 × citation_ok`

When the baseline only fell back to the company default account (no Item, so no real opinion), its weight moves to precedent: `C = 0.6 × precedent_agreement + 0.2 × model_confidence + 0.2 × citation_ok`. Otherwise every free-text line, which is exactly where the agent adds value, would be penalised for disagreeing with a fallback. `C` is the minimum over the invoice's lines; a human-authored decision (edit / answer) has `C = 1.0`.

- `precedent_agreement`: share of the top-k similar human-approved history rows that use the proposed account.
- Policy triggers P1 (capex), P4 (agent vs. baseline with no precedent) and P5 (new vendor) cap `C` at 50%, because a human has to decide anyway. P2 (prepaid) caps it too, unless a human-approved precedent for the same supplier already applied the same treatment (e.g. HIST-031 for an annual plan). P3 (approval limit) only changes who must approve; it doesn't cap `C`.
- Possible extension: a second model independently proposes the coding (the same consensus idea), and agreement replaces `baseline_agrees` in the weighting.

### 5.6 Invoice Trust Score and review tiers

**Invoice Trust = E × C × M**, shown as a percentage. `M` is Investigation Trust (§7.6): 1.0 when the invoice matches its PO and receipt, lower when a mismatch had to be explained. The reading, the coding and any mismatch explanation all have to be right for the draft to be right. Hard gate failures (duplicate, vendor on hold, closed period, invalid ledger) put the invoice in **BLOCKED**, whatever the score.

| Tier | Invoice Trust | What the reviewer does | Target effort |
|---|---|---|---|
| 🟢 **GREEN** | ≥ 95% | One-screen summary, approve | ~30 s |
| 🟡 **AMBER** | 80–95% | Check only the flagged fields: each model's value side by side, with page reference | ~2 min |
| 🔴 **RED** | < 80% | Full review against the document | ~5–10 min |
| ⛔ **BLOCKED** | gate failed / open question | Resolve the gate or answer the question first | – |

Example `pia show INV-0013` output:

```
Invoice Trust: 72%  (RED)      est. review: 6 min
  Extraction Trust: 78%   — 2 flagged fields
    grand_total   CONFLICT          primary ₹18,400.00 | verifier A ₹13,400.00 | verifier B ₹13,400.00
    tax_total     UNANIMOUS         ₹2,044.07
    X1 arithmetic PASS with verifier value ₹13,400.00, FAIL with primary value
  Coding Trust:     92%
    IT-CLOUD / ENG — 5 of 5 similar past invoices (e.g. HIST-006), baseline disagrees (GEN-EXP)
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
  "invoice_id": "INV-0002",
  "decision_version": 1,
  "action": "propose | escalate",
  "lines": [{
    "line_no": 1,
    "ledger_id": "PREPAID-EXP",
    "cost_center": "ENG",
    "treatment": "prepaid",
    "confidence": 0.86,
    "evidence": [
      {"type": "history", "ref": "HIST-031", "why": "Same vendor, 'annual plan', coded Prepaid last year"},
      {"type": "master",  "ref": "SUP-002", "why": "Supplier category = Software / SaaS"}
    ],
    "reasoning": "12-month subscription billed upfront → prepaid, amortized"
  }],
  "baseline": {"ledger_id": "GEN-EXP", "agrees": false},
  "escalation": null | {
    "question": "₹1,92,000 Ferro laptop invoice is above the ₹50,000 capitalization threshold. Capitalize to Fixed Assets – IT Equipment, or expense to IT Hardware (Consumable)?",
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

## 7. Mismatch investigation agent (second agent path)

### 7.1 When it runs

Only when the deterministic three-way match (G6) fails for an invoice that references a PO:

| Trigger | Deterministic test |
|---|---|
| Price variance | Invoice rate differs from PO rate by more than the tolerance |
| Quantity variance | Invoiced qty > received qty on purchase receipts |
| Over-billing | `billed_amt` so far + this invoice > PO amount × (1 + over-billing allowance) |
| Unmatched lines | Invoice has lines that don't exist on the PO |

It runs **before** coding, because its outcome can change what gets coded (e.g. a freight line that has to go to *Freight Inward*). Invoices without a PO skip it. If the policy says a PO is required (`po_required`), they are blocked instead.

### 7.2 Tools

| Tool | Type | Purpose |
|---|---|---|
| `compute_variance(invoice_id)` | read (deterministic) | Line-by-line breakdown of the difference: qty, price, extra lines, tax, rounding. **The model never does the arithmetic itself** |
| `get_purchase_order(po_no)` | read | PO lines, rates, ordered qty, `received_qty`, `billed_amt` |
| `get_purchase_receipts(po_no)` | read | Receipts with dates, accepted / rejected qty, UoM |
| `get_price_agreements(supplier, item)` | read | Agreed rates (Blanket Order) and their validity dates |
| `get_supplier_invoices(supplier, po_no)` | read | Earlier invoices against this PO |
| `get_debit_notes(supplier)` | read | Past returns and credit/debit notes |
| `get_uom_conversion(item)` | read | Unit-of-measure conversion factors |
| `propose_resolution(...)` | **terminal** | Causes + evidence + one action from the fixed list |
| `ask_party(role, question, options)` | **terminal** | One specific question to `buyer`, `warehouse` or `finance` |

Same limits as the coding agent: no write tools, step budget of 8, tool results passed as data.

### 7.3 Cause taxonomy and allowed actions

Each cause has an **evidence rule that code checks**. The model can only claim a cause if the rule holds for the records it cites.

| Cause | Evidence rule (checked in code) | Proposed action |
|---|---|---|
| `PARTIAL_DELIVERY` | Received qty on cited receipts < invoiced qty. Difference × rate = this part of the variance | `HOLD_FOR_RECEIPT` (re-checked automatically when a receipt is added) |
| `AGREED_PRICE_CHANGE` | Cited price agreement exists, is valid on `bill_date`, and its rate = invoice rate | `ACCEPT` (and suggest updating the PO rate) |
| `FREIGHT_OR_CHARGES` | Extra invoice line of a charge type (freight, packing, insurance) within the freight policy limit | `ACCEPT_WITH_EXTRA_LINE` (the charge line goes on to coding) |
| `UOM_MISMATCH` | Invoice qty × conversion factor = PO / received qty | `ACCEPT` (quantities normalized) |
| `ALREADY_BILLED` | Cited earlier invoice covers the same PO lines | `REJECT` or `REQUEST_CREDIT_NOTE` |
| `TAX_OR_ROUNDING` | Variance ≤ rounding threshold, only on tax / round-off | `ACCEPT` |
| `UNEXPLAINED` | None of the above reconciles the difference | `ASK_BUYER` / `ASK_WAREHOUSE` / `REQUEST_CREDIT_NOTE` |

An invoice can have several causes (e.g. partial delivery *and* a freight line). The action list is fixed. The model can't invent new actions, and every action is still confirmed by a human.

### 7.4 Structured resolution

```json
{
  "invoice_id": "INV-0019",
  "po_no": "PO-0088",
  "variance": {"total": 18500.00, "computed_by": "compute_variance"},
  "causes": [
    {"cause": "PARTIAL_DELIVERY", "amount": 16000.00,
     "evidence": [{"type": "receipt", "ref": "GRN-0412", "why": "30 of 50 chairs received on 12 Dec"}]},
    {"cause": "FREIGHT_OR_CHARGES", "amount": 2500.00,
     "evidence": [{"type": "invoice_line", "ref": "INV-0019/L2", "why": "'Delivery charges', not on PO, under ₹5,000 freight limit"}]}
  ],
  "explained_amount": 18500.00,
  "unexplained_amount": 0.00,
  "action": "HOLD_FOR_RECEIPT",
  "note_for_reviewer": "20 chairs (₹16,000) are billed but not yet received. Freight ₹2,500 is within policy and will be coded to Freight Inward.",
  "question": null,
  "confidence": 0.9,
  "tool_calls": ["compute_variance", "get_purchase_order", "get_purchase_receipts", "propose_resolution"]
}
```

### 7.5 Reconciliation check (the key guardrail)

Code recomputes every claimed cause amount from the cited records:

- **Evidence rule:** each cause must pass its rule in 7.3, using only records returned by tools in this run.
- **Reconciles:** `Σ recomputed cause amounts = total variance` (±0.01). Any remainder becomes an `UNEXPLAINED` part.
- **Action fits the causes:** e.g. `ACCEPT` isn't allowed while any part is `UNEXPLAINED`, `ALREADY_BILLED` or `PARTIAL_DELIVERY`.

If any of these fails, the investigation goes to `NEEDS_REVIEW` with whatever *was* verified, so the reviewer still starts ahead of the raw variance.

### 7.6 Investigation Trust and the overall score

| Situation | Investigation Trust `M` |
|---|---|
| No mismatch (investigator didn't run) | 1.0 |
| Fully reconciled, all evidence rules pass | 0.9 |
| Partly reconciled | 0.7 × explained share |
| Unexplained / failed reconciliation | 0.3 |

**Invoice Trust = E × C × M.** An invoice with any PO mismatch is therefore **at most AMBER**, so the reviewer always sees the explanation, even when it's fully reconciled.

### 7.7 What the reviewer gets, compared with the baseline

| ERPNext baseline | Investigator |
|---|---|
| Raw variance: "billed qty 50 > received 30, line L2 ₹2,500 not on PO" (in ERPNext, a block or warning with no explanation) | "20 of 50 chairs (₹16,000) billed but not received yet, per GRN-0412. ₹2,500 delivery charge is within freight policy. **Proposed:** hold until the remaining receipt is recorded." |
| Clerk emails the buyer: "Why is this invoice higher?" | When it can't reconcile: question to the **buyer**: "INV-0010: invoice rate ₹270 vs PO ₹250 for STAT-A4 (A4 paper, 200 reams). No price agreement on file. Was a price increase agreed?" options `[yes – update PO, no – request credit note]` |

---

## 8. Guardrails & validations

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
| G6 | **Three-way match** (if PO referenced): price, qty vs. received qty, and billed amount vs. PO within tolerance / over-billing allowance | `INVESTIGATING` (mismatch investigator, §7) |
| G7 | **PO required** (`po_required` policy) and no PO on the invoice | `BLOCKED` |

### On the mismatch investigator's output

| ID | Guardrail | On failure |
|---|---|---|
| I1 | **Strict schema**: causes and action from the fixed enums | One retry, then `NEEDS_REVIEW` |
| I2 | **Evidence rule per cause** (§7.3), checked in code against cited records | That cause is dropped and its amount becomes `UNEXPLAINED` |
| I3 | **Citation check**: every cited receipt, agreement, invoice or debit note was returned by a tool in this run | `NEEDS_REVIEW` |
| I4 | **Reconciliation**: recomputed cause amounts sum to the variance (±0.01) | Remainder → `UNEXPLAINED`, `NEEDS_REVIEW` |
| I5 | **Action fits the causes**: no `ACCEPT` while any part is unexplained, already billed or not yet received | `NEEDS_REVIEW` |
| I6 | **No side effects**: `REQUEST_CREDIT_NOTE` and `ask_party` only create a *draft* message or question for a human to send. The investigator never contacts a supplier or changes a PO | – (structural) |
| I7 | **Price acceptance limit**: accepting a price increase above X% of the PO rate needs the `buyer` role to confirm, even with a valid agreement | Question routed to buyer |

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
| P1 | Goods line (HSN code, not a 99xx SAC service code) in a capital-goods chapter (84, 85, 90, 94) with line amount ≥ **capitalization threshold** | Force `ask_finance` (capex vs. opex) |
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

## 9. Invoice lifecycle (state machine)

```mermaid
stateDiagram-v2
  [*] --> RECEIVED: ingest
  RECEIVED --> DUPLICATE: E6 same file hash / G4 hard duplicate
  RECEIVED --> REJECTED_INPUT: G1 schema fail (structured row)
  RECEIVED --> EXTRACTING: PDF
  RECEIVED --> PRECHECKED: structured row passes G1–G6
  RECEIVED --> NEEDS_REVIEW: structured row, G2 / G4b soft fail
  RECEIVED --> BLOCKED: structured row, G3 / G5 / G7
  RECEIVED --> INVESTIGATING: structured row, G6 match fails

  EXTRACTING --> NEEDS_REVIEW: E2 critical conflict (supplier / total)
  EXTRACTING --> PRECHECKED: consensus + cross-checks done, G3–G6 pass
  EXTRACTING --> INVESTIGATING: G6 three-way match fails
  EXTRACTING --> BLOCKED: G3 vendor hold / G5 closed period / G7 PO required
  EXTRACTING --> DUPLICATE: G4 once the extracted bill_no is known

  INVESTIGATING --> PRECHECKED: reconciled, action ACCEPT / ACCEPT_WITH_EXTRA_LINE
  INVESTIGATING --> AWAITING_RECEIPT: reconciled, action HOLD_FOR_RECEIPT
  INVESTIGATING --> NEEDS_REVIEW: ask_party / credit note / reject / unreconciled
  AWAITING_RECEIPT --> INVESTIGATING: receipt recorded → re-match
  AWAITING_RECEIPT --> NEEDS_REVIEW: hold older than N days
  AWAITING_RECEIPT --> REJECTED: goods never arrive / human rejects

  PRECHECKED --> AGENT_RUNNING: process
  AGENT_RUNNING --> READY_FOR_APPROVAL: proposal valid → trust scored (GREEN / AMBER / RED)
  AGENT_RUNNING --> NEEDS_REVIEW: ask_finance / validator fail / budget hit

  NEEDS_REVIEW --> PRECHECKED: human resolves extraction conflict or mismatch → re-checks
  NEEDS_REVIEW --> READY_FOR_APPROVAL: human answers or edits → re-validated + re-scored
  NEEDS_REVIEW --> REJECTED: human rejects
  BLOCKED --> PRECHECKED: gate cleared (vendor released / period reopened)
  BLOCKED --> INVESTIGATING: gate cleared, PO mismatch remains
  BLOCKED --> NEEDS_REVIEW: gate cleared, review check remains
  BLOCKED --> REJECTED

  READY_FOR_APPROVAL --> NEEDS_REVIEW: human edits (approval reset)
  READY_FOR_APPROVAL --> APPROVED: human approves (bound to decision hash)
  APPROVED --> NEEDS_REVIEW: edit after approval (approval invalidated)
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

In ERPNext terms, `READY_FOR_APPROVAL` corresponds to a PI with `docstatus = 0` (Draft), and `POSTED` to `docstatus = 1` (Submitted, GL entries created). The trust tier is an attribute of `READY_FOR_APPROVAL`, not a separate state. `AWAITING_RECEIPT` plays the role of ERPNext's invoice hold (`on_hold` on the Purchase Invoice): nothing is drafted for approval until the goods are recorded, and the investigation re-runs automatically when they are.

---

## 10. Key flows

### 10.1 Extraction consensus: primary model outvoted

*INV-0013: Nimbus Cloud backup-storage invoice, total printed as ₹13,400.00. The primary model reads ₹18,400.00.*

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

### 10.2 Happy path: invoice the agent handles well

*INV-0002: "Pixelboard — Organization plan, annual, 12 seats, Jan–Dec 2027"* (all three models agree, known vendor, precedent exists)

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
  AG->>T: lookup_vendor(SUP-002 Pixelboard)
  AG->>T: search_coding_history(SUP-002, "annual plan")
  T-->>AG: HIST-031 → PREPAID-EXP (approved 2026)
  AG->>T: get_policy()
  AG->>V: propose_coding(PREPAID-EXP, ENG, conf .88, evidence)
  V->>V: M1–M7 pass, P2 prepaid confirmed by precedent
  V->>TS: decision v1
  TS->>DB: Invoice Trust 96% → GREEN, est. 30 s
  TS-->>FIN: READY_FOR_APPROVAL (draft PI, docstatus 0)
  FIN->>DB: approve INV-0002 (decision_hash v1)
  DB->>ERP: submit(PI, idempotency_key)
  ERP-->>DB: PI-2027-00042, GL: Dr Prepaid / Cr Creditors → POSTED
```

### 10.3 Ambiguous path: invoice the agent escalates

*INV-0004: "Ferro Computers — ProBook 14 laptop + dock, qty 4, ₹1,92,000"* (extraction is clean, but vendor history shows both IT-HW-EXP and FA-IT-EQUIP, and the amount is above the capex threshold)

```mermaid
sequenceDiagram
  autonumber
  actor FIN as Finance (CLI)
  participant AG as Coding Agent
  participant T as Tools
  participant V as Guardrail Engine
  participant TS as Trust Scorer
  participant DB as Store

  AG->>T: search_coding_history(SUP-003 Ferro, "laptop")
  T-->>AG: HIST-012 IT-HW-EXP (mouse, ₹2k), HIST-019 FA-IT-EQUIP (laptops, ₹2.1L)
  AG->>T: get_policy() → capex threshold ₹50,000
  AG->>V: ask_finance("Capitalize to FA-IT-EQUIP or expense?", options, policy:capex_threshold)
  V->>DB: decision v1 (escalate) + evidence
  V-->>FIN: NEEDS_REVIEW — specific question shown (Extraction Trust 98%, Coding Trust capped 50%)
  FIN->>V: answer FA-IT-EQUIP, CC=ENG
  V->>V: re-validate (M2, M3, P1 satisfied by human)
  V->>TS: decision v2 (human edit, diff stored) → re-score
  Note over FIN,DB: → READY_FOR_APPROVAL → approve → post (as in 10.2)
  DB->>DB: append to coding history as a human-confirmed label
```

### 10.4 Posting retry / reprocessing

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
  Note over PS: operator runs `pia post INV-0002` again
  PS->>ERP: get_by_key(K)
  ERP-->>PS: exists → PI-2027-00042
  PS->>DB: POSTED (reconciled, no second submit)
  Note over PS,ERP: `process` / `post` on POSTED → no-op, logged. Extraction is served from cache.
```

### 10.5 Mismatch investigated: partial delivery + freight

*INV-0019: office chairs, PO-0088 for 50 × ₹800. The invoice bills all 50 plus ₹2,500 delivery. Only 30 have been received.*

```mermaid
sequenceDiagram
  autonumber
  participant PRE as Three-way match
  participant MI as Mismatch Investigator [LLM stub]
  participant T as Tools (read-only)
  participant V as Guardrail Engine
  actor FIN as Finance (CLI)
  participant WH as Warehouse (mock receipt)

  PRE->>PRE: G6 fails: billed qty 50 > received 30, extra line L2
  PRE->>MI: investigate(INV-0019, PO-0088)
  MI->>T: compute_variance(INV-0019)
  T-->>MI: qty variance ₹16,000 (L1), unmatched line ₹2,500 (L2)
  MI->>T: get_purchase_receipts(PO-0088)
  T-->>MI: GRN-0412: 30 received on 12 Dec
  MI->>T: get_policy() → freight limit ₹5,000
  MI->>V: propose_resolution(PARTIAL_DELIVERY ₹16,000 + FREIGHT ₹2,500, HOLD_FOR_RECEIPT)
  V->>V: I2 evidence rules pass, I4 16,000 + 2,500 = 18,500 ✓, I5 action fits
  V-->>FIN: AWAITING_RECEIPT — "20 chairs billed but not received (GRN-0412). Freight within policy."
  WH->>PRE: pia receipt add PO-0088 FURN-CHAIR 20
  PRE->>PRE: G6 re-run: received 50 = billed 50, only freight line left
  PRE->>MI: re-investigate
  MI->>V: propose_resolution(FREIGHT ₹2,500, ACCEPT_WITH_EXTRA_LINE)
  V->>V: reconciled, M = 0.9 → at most AMBER
  Note over V,FIN: → coding (chairs → Furniture, freight → Freight Inward) → trust score → approval
```

---

## 11. Data model (system of record)

```mermaid
erDiagram
  INVOICE ||--o{ INVOICE_LINE : has
  INVOICE ||--o| SOURCE_DOCUMENT : from
  SOURCE_DOCUMENT ||--o{ EXTRACTION_RUN : read_by
  INVOICE ||--o{ FIELD_CONSENSUS : fields
  INVOICE ||--o{ AGENT_RUN : processed_by
  AGENT_RUN ||--o{ TOOL_CALL : made
  AGENT_RUN ||--o| INVESTIGATION : produced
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
  INVESTIGATION {
    string id PK
    string po_no
    json variance_breakdown
    json causes
    float explained_amount
    float unexplained_amount
    string action
    json question
    bool reconciled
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
    float investigation_trust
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

`EVENT` is append-only and hash-chained (`prev_hash`), so tampering shows up. `pia audit <id>` replays it as a readable timeline: source file → each model's extraction → consensus and cross-checks → three-way match and investigation → tool calls → decision → trust score → edits → approval → posting.

---

## 12. Autonomy boundary

| The system can do on its own | Needs a human | Never allowed |
|---|---|---|
| Extract fields with several models and score agreement | Resolve critical-field conflicts | Submit / post without approval |
| Read masters, PO, history, policy | Approve every posting (prototype) | Create or edit vendors or accounts |
| Propose account, cost center, treatment | Answer escalations (capex, prepaid, new vendor) | Coding agent changing any amount |
| Decide to fetch more context or call a tie-break verifier | Override a policy flag or edit an amount (with reason) | Approve its own proposal |
| Escalate with a specific question | Approve above the approval limit (senior) | Cite records it didn't retrieve |
| Investigate a PO / receipt mismatch and propose a resolution | Confirm the resolution. Buyer confirms price increases above the limit | Contact a supplier, send a credit-note request, change a PO |
| Put an invoice on hold until goods are received, and re-check when they are | Release a hold that has gone stale | Accept a mismatch it couldn't reconcile |

### Autonomy ladder (what evidence earns more)

| Level | Autonomy | Evidence required |
|---|---|---|
| L0 (prototype) | Propose only, human approves everything, effort guided by trust tier | – |
| L1 | Bulk-approve GREEN invoices | Trust score calibrated. GREEN post-review edit rate ≤ 1% over 200+ invoices. Error capture rate ≥ 95% (wrong primary values flagged by disagreement or cross-checks) |
| L2 | Auto-submit GREEN invoices for a specific **(vendor, account)** pair under the approval limit | ≥ 99% no-edit approval over the last 30 for that pair, zero policy overrides, recurring amount within ±10% |
| L3 | Auto-submit GREEN by category | Sustained L2 metrics + monthly sample audit with no material errors. Instant rollback to L1 on any miscode or calibration drift |

For the mismatch investigator the ladder is per cause: e.g. auto-accepting `UOM_MISMATCH` and `TAX_OR_ROUNDING`, or auto-holding `PARTIAL_DELIVERY`, only after ≥ 98% of reviewers accepted that cause's resolution unchanged over 100+ cases. `AGREED_PRICE_CHANGE` and `UNEXPLAINED` always keep a human.

### Evaluation metrics (`pia eval`)

| Metric | What it tells us |
|---|---|
| Field accuracy per model and for the consensus value | Is the ensemble better than the primary alone? |
| **Error capture rate**: share of wrong primary values that were flagged | The key safety number for the trust score |
| False-alarm rate: flagged fields that were actually right | Wasted reviewer time |
| Calibration table: score bucket vs. actual no-edit rate | Does 95% mean 95%? |
| Coding accuracy: agent vs. ERPNext baseline | What the baseline missed |
| Mismatch cause accuracy and reconciliation rate | Is the investigator's explanation right, and does it account for the whole variance? |
| Mismatches resolved with no extra question vs. baseline (every mismatch needs a person to chase it) | Back-and-forth removed |
| Estimated vs. manual review minutes | Human effort saved |

---

## 13. Mocked components

| Component | Mock |
|---|---|
| Invoice source | `data/invoices/invoices.csv` + `invoice_lines.csv` (33 invoices, also as `invoices.xlsx`) are both the structured feed **and the ground truth**. The generator renders each one to a PDF in `data/pdfs/` |
| Extraction models | `ModelProvider` interface with three roles (primary, verifier A, verifier B). `StubProvider` returns scripted per-model outputs from `data/extraction_fixtures/<invoice>/<role>.json` (96 fixtures), including deliberate misreads and timeouts, so tests are deterministic. A hosted-model provider plugs into the same interface |
| Coding model and investigator model | Same `ModelProvider` interface, scripted tool-call sequences |
| Master data | CSVs: suppliers, chart of accounts, cost centers, POs, purchase receipts, price agreements, debit notes, coding history. `policy.yaml` for thresholds, tolerances, over-billing allowance, freight limit, field weights, tier cut-offs |
| Goods arriving | `pia receipt add` writes a mock purchase receipt and re-triggers matching for invoices in `AWAITING_RECEIPT` |
| ERPNext | `MockERP` (SQLite tables `purchase_invoice`, `gl_entry`, unique `idempotency_key`; can simulate timeouts) |
| Users / roles | CLI `--user` flag + a `users.csv` with roles |

Because the PDFs are generated from the CSV, every extraction can be scored against ground truth. That's what makes the error capture rate and calibration measurable in the prototype.

### Synthetic scenarios

The dataset is built: **33 invoices (38 lines)** covering every guardrail, generated by [`scripts/generate_data.py`](../scripts/generate_data.py) and checked by [`scripts/validate_data.py`](../scripts/validate_data.py). The scenario matrix, file schemas and expected outcomes are in [`data/README.md`](../data/README.md), which is the source of truth (this section used to list them).

| Area | Invoices |
|---|---|
| Happy path (GREEN) | INV-0001, 0002 (prepaid by precedent), 0003 (multi-category), 0012 (prompt injection ignored), 0030 (clean 3-way match) |
| Coding judgment | 0004 capex question, 0005 vague SOW, 0006 / 0033 new vendor, 0029 frozen-account precedent, 0011 invented citation |
| Extraction consensus | 0013 primary outvoted, 0014 unanimous misread caught by arithmetic, 0015 no corroboration, 0016 low-weight disagreement, 0020 GSTIN misread, 0021 verifier converts units, 0003 invalid JSON then retry |
| Cross-checks | 0007 document totals wrong, 0018 bank account changed, 0032 tax rate not allowed, 0033 future date |
| Mismatch investigation | 0019 partial delivery + freight, 0020 agreed price change, 0021 unit of measure, 0022 already billed, 0010 unexplained price rise, 0023 unsupported cause claim |
| Gates | 0008 / 0017 duplicates, 0026 soft duplicate, 0009 vendor on hold, 0024 closed period, 0025 currency, 0028 unknown vendor, 0031 PO required, 0027 senior approval |

---

## 14. CLI surface

```
python scripts/generate_data.py   # (re)build data/: masters, invoices, PDFs, fixtures, labels
python scripts/validate_data.py   # independent integrity + label check
pia init [--reset]                # create the system of record, seed the mock ERP
pia ingest [folder | file.xlsx]   # structured feed; safe to re-run
pia process [<id> ...]            # pre-checks, three-way match, coding agent, guardrails, trust score
pia queue [--state NEEDS_REVIEW]  # state, tier, findings
pia show <id>                     # findings, baseline, decision + evidence, trust breakdown, tool calls, approval, posting
pia answer <id> --ledger FA-IT-EQUIP [--cc ENG] --user priya --reason "..."
pia edit <id> --line 1 [--ledger X] [--cc Y] --reason "..." --user priya
pia approve <id> --user ravi
pia reject <id> --reason "..." --user ravi
pia post <id> [--simulate timeout_after_commit]   # idempotent; fault injection for the retry path
pia audit [<id>]                  # replayable timeline + hash-chain verification
pia erp                           # documents in the mock ERP
pia states                        # the lifecycle
```

Commands that belong to the extraction-ensemble and investigator designs (§5, §7):

```
pia ingest data/pdfs/             # PDF path: extraction ensemble + consensus
pia resolve <id> --field grand_total --value 13400.00 --reason "..." --user priya
pia receipt add <po> <item> <qty> # mock goods receipt; re-matches invoices in AWAITING_RECEIPT
pia approve --tier GREEN --user ravi   # bulk approve, once the trust score is calibrated (L1)
pia eval                          # extraction accuracy, error capture, calibration, coding vs. baseline, mismatch causes
```

---

## 15. What's next: payments, bank reconciliation, withholding tax (brief)

- **TDS section** (Indian withholding tax): ERPNext sets `tax_withholding_category` once per supplier, with an `apply_tds` flag on the invoice. A supplier who provides different services (e.g. contractor work under 194C and professional fees under 194J) gets the wrong rate. An agent could propose the section per line from the description and past invoices, with the same evidence and reconciliation pattern. It's a compliance decision with penalties for mistakes, so it would always need a human to confirm.

- **Payments:** once PIs are posted, automate a **payment run proposal**: due-date and early-payment-discount optimization, grouped by supplier, with a hold check. It's deterministic first. AI would only help flag anomalies (bank-detail change just before payment = fraud signal, which the X2 cross-check already starts to catch). A human always releases payments.
- **Bank reconciliation:** best next target for AI. Matching bank lines to Payment Entries/PIs is high-volume and fuzzy (partial payments, combined remittances, truncated narrations). Exact amount + reference matches are deterministic. The AI suggests matches for the rest and explains them, and a human confirms. The same trust-tier idea applies: high-confidence matches get one-click confirmation. This is ERPNext's *Bank Reconciliation Tool* with an assist layer.

---

## 16. Repository layout

```
AI Accountant/
├─ erpnext/                         # upstream reference (frappe/erpnext), untouched
└─ purchase_invoice_agent/          # this app
   ├─ README.md                     # overview, one-page HLD, walkthroughs
   ├─ docs/
   │  ├─ HLD.md                     # this document
   │  ├─ DEMO.md                    # terminal captures of a full run
   │  ├─ diagrams/                  # one-page HLD (Mermaid source, PNG, SVG)
   │  └─ demo/                      # captured SVG screens
   ├─ data/                         # masters/, context/, invoices/, pdfs/, extraction_fixtures/, labels/,
   │                                # policy.yaml, agent_fixtures.json, SCENARIOS.md
   ├─ scripts/                      # generate_data.py, validate_data.py, demo.ps1, capture_demo.py
   ├─ purchase_invoice_agent/       # Python package (CLI entry point: `pia`)
   │  ├─ cli.py  app.py  config.py
   │  ├─ models.py  masterdata.py  invoices.py  intake.py
   │  ├─ prechecks.py  matching.py  baseline.py      # gates, three-way match, ERPNext baseline
   │  ├─ agent/ (loop.py, tools.py, schemas.py)      # coding agent: tool loop + read-only tools
   │  ├─ providers/ (base.py, stub.py)               # model interface + deterministic stub
   │  ├─ coding.py  guardrails.py  trust.py  text.py
   │  ├─ review.py  posting.py  state.py  store.py   # human review, idempotent posting, lifecycle, system of record
   │  └─ erp/ (base.py, mock_erp.py)                 # ERP contract + mock ERPNext
   └─ tests/                        # 106 tests: answer-key comparisons, guardrails, review flow, posting retry,
                                    # audit chain, state machine, design sync
```
