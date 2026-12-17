# Purchase Invoice Agent — High-Level Design (Prototype)

> Scope: a CLI prototype that takes a synthetic vendor invoice and gets it as close as safely possible to a **submitted ERPNext-style Purchase Invoice**.
> AI decision implemented: **GL account (and cost center) coding from free-text descriptions, grounded in past coding decisions.**
> Everything external (ERP, model, invoice source) is mocked.
>
> **Relationship to ERPNext:** ERPNext (`../../erpnext`, upstream `frappe/erpnext`, `develop`) is the **reference** for the accounting workflow, field names and validations. It is not modified. This app runs standalone against a **Mock ERP** that copies the ERPNext Purchase Invoice contract (`docstatus`, `bill_no`, GL Entry shape). That keeps the prototype runnable without a Frappe bench, and a later `ERPNextAdapter` (REST: `POST /api/resource/Purchase Invoice`, then submit) can replace the mock with no change to the agent or guardrails.

---

## 1. Design principles

1. **The model proposes, code disposes.** The LLM only produces a *proposal*. Deterministic validators decide whether that proposal can become a draft.
2. **Mirror ERPNext's document lifecycle.** The agent can only create **Draft** Purchase Invoices (`docstatus = 0`, no GL impact). Only a human approval can trigger **Submit** (`docstatus = 1`), which is what creates GL Entries.
3. **Amounts come from the source, never from the model.** The model picks accounts. It never produces or changes money values.
4. **Escalate with a question, not a shrug.** Every escalation states *what* is uncertain and *which answer* would resolve it.
5. **Everything is replayable.** Source snapshot, tool calls, model output, validation results, human edits and approvals all go to an append-only log.
6. **Idempotent by construction.** The same invoice can be processed or posted any number of times and still yields at most one posting.

---

## 2. ERPNext as the baseline

| ERPNext concept | How the prototype uses it |
|---|---|
| **Supplier** (`disabled`, `on_hold` + `hold_type` ∈ All / Invoices / Payments + `release_date`, `tax_id`, default currency, payable account) | `vendors.csv`, used for vendor resolution and hold checks. Invoices are blocked when `hold_type` is `All` or `Invoices` and the release date hasn't passed |
| **Chart of Accounts** (`Account`: `is_group`, `root_type`, `account_type`, `freeze_account` = Yes/No, `disabled`) | `ledger_accounts.csv`, used for ledger validation (leaf only, allowed root types, not frozen) |
| **Cost Center** (tree, leaf-only posting) | `cost_centers.csv` |
| **Purchase Order / Purchase Receipt** | `purchase_orders.csv`, for PO match within tolerance |
| **Purchase Invoice** (`bill_no` = supplier invoice no., `docstatus` 0/1/2) | Draft created by the agent, submitted after approval |
| **"Check Supplier Invoice Number Uniqueness"** (Accounts Settings). ERPNext checks `(supplier, bill_no)` among non-cancelled PIs **within the same fiscal year** | Duplicate guard on `(supplier, normalized bill_no)`. The prototype is **stricter**: unique across all years, with no opt-out setting |
| **Expense account resolution**: Item → Item Group → Brand → company default expense account | **The deterministic baseline.** For free-text, non-item invoices it falls back to the company default, which is exactly where manual recoding happens today |
| **Fixed Asset items / Deferred Expense** (`enable_deferred_expense`, service start and end dates) | Policy rules: capex threshold and prepaid detection force a human decision |
| **Accounting Period / Fiscal Year (closed)** | Posting-date validation |
| **GL Entry** (Dr expense, Cr Creditors) | Produced by the mock ERP on submit |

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

**What the baseline misses (and why AI here):** ERPNext codes reliably when an invoice line maps to a configured Item. Real vendor invoices often don't: *"Annual Figma Org plan 12 seats"*, *"Dell Latitude 5440 + docking"*, *"Q3 retainer per SOW-17"*. These either hit the default expense account or need an accountant to look up how the vendor was coded last time. The agent removes that lookup-and-judge step and keeps a human on the final call.

---

## 3. Workflow map: AI vs. deterministic vs. human

| # | Step | AI | Deterministic | Human acts when… |
|---|---|---|---|---|
| 1 | Intake | – (later: PDF/email extraction) | Parse CSV/XLSX, schema check, snapshot + SHA-256 | File unreadable |
| 2 | Normalize | – | Dates, currency, trim and normalize `bill_no` | – |
| 3 | Arithmetic | – | `qty × rate = amount`, `Σ lines + tax = total` (±0.01) | Totals don't reconcile |
| 4 | Vendor resolution | – (later: fuzzy-match suggestion) | Exact match on vendor code / tax ID; check `disabled` / `on_hold` | Unknown or on-hold vendor |
| 5 | Duplicate check | – | Hard: same `(supplier, bill_no)`. Soft: same supplier + amount within ±7 days | Soft duplicate |
| 6 | PO match | (later: explain the variance) | Match PO, check price and qty within tolerance (e.g. 2%) | Variance beyond tolerance |
| 7 | Baseline coding | – | ERPNext rule: item default → item group → company default | – |
| 8 | **GL + cost-center coding** ⭐ | **Agent reads the description, retrieves vendor history, similar past lines, CoA and PO, then proposes account + cost center with evidence, or asks a question** | – | Low confidence, conflicting precedent, policy trigger |
| 9 | Policy & validation | – | Ledger, cost center, capex threshold, deferred expense, approval limits, citation check | Any hard failure |
| 10 | Draft PI | – | Build the draft PI from the validated decision (`docstatus 0`) | – |
| 11 | Review & approve | Wording of the question for finance | SoD check, approval bound to decision version | **Always**: approve, edit or reject |
| 12 | Submit / post | – | Idempotent submit to the mock ERP → GL Entries | Posting failure after retries |
| 13 | Learn | – | Approved coding is appended to coding history (human-confirmed labels only) | – |

---

## 4. Component architecture

```mermaid
flowchart LR
  %% ---------- Sources ----------
  subgraph SRC["Invoice Source  [MOCK]"]
    CSV[/"invoices.csv / .xlsx"/]
  end

  subgraph MD["Master & Context Data  [MOCK, read-only]"]
    VEN[(Suppliers)]
    COA[(Chart of Accounts)]
    CC[(Cost Centers)]
    PO[(Purchase Orders)]
    HIST[(Coding History)]
    POL[(Policy Config<br/>thresholds, limits)]
  end

  %% ---------- Core ----------
  subgraph CORE["AI Accountant (CLI)"]
    direction TB
    ING["1. Intake & Snapshot"]
    PRE["2. Pre-checks<br/>schema · arithmetic · vendor ·<br/>duplicate · PO match · period"]
    BASE["3. Baseline Coder<br/>(ERPNext default-account rules)"]

    subgraph AG["4. Coding Agent  (autonomous zone)"]
      direction TB
      LLM["LLM Planner<br/>[STUB / replay in tests]"]
      TOOLS["Read-only Tools<br/>get_invoice · lookup_vendor ·<br/>search_coding_history · list_accounts ·<br/>get_purchase_order · get_policy"]
      OUT["Terminal tools<br/>propose_coding · ask_finance"]
      LLM <--> TOOLS
      LLM --> OUT
    end

    VAL["5. Guardrail Engine<br/>(deterministic)"]
    RT{"6. Router /<br/>State Machine"}
    DRAFT["7. Draft Builder<br/>PI docstatus=0"]
    REV["8. Review Queue (CLI)<br/>approve · edit · answer · reject"]
    POST["9. Posting Service<br/>idempotency key"]
  end

  subgraph ERP["Mock ERPNext  [MOCK]"]
    PI[(Purchase Invoice)]
    GLE[(GL Entries)]
    IDK[(Idempotency Keys)]
  end

  subgraph STORE["System of Record (SQLite)"]
    INV[(invoices + state)]
    DEC[(decisions — versioned)]
    APR[(reviews / edits / approvals)]
    EVT[(events — append-only audit)]
  end

  CSV --> ING --> PRE
  PRE -- hard fail --> RT
  PRE --> BASE --> AG
  TOOLS -.reads.-> MD
  OUT --> VAL
  VAL --> RT
  RT -- valid & confident --> DRAFT
  RT -- exception / question --> REV
  DRAFT --> REV
  REV -- edit / answer --> VAL
  REV -- approve --> POST
  POST --> PI --> GLE
  POST <--> IDK
  REV -- approved coding --> HIST

  ING & PRE & AG & VAL & RT & REV & POST -.log.-> EVT
  RT -.-> INV
  VAL -.-> DEC
  REV -.-> APR
```

### Component responsibilities

| Component | Responsibility | Can write to |
|---|---|---|
| **Intake & Snapshot** | Read rows, store an immutable raw copy + hash, compute the intake fingerprint | `invoices`, `events` |
| **Pre-checks** | Deterministic gates that don't need AI (§6 G1–G5) | `events` |
| **Baseline Coder** | ERPNext-style default-account resolution. Used as evidence, as a disagreement signal, and for eval | `events` |
| **Coding Agent** | Tool-using loop with a step budget. Returns a structured proposal or a question | **Nothing directly.** It emits a proposal object only |
| **Guardrail Engine** | Validates the proposal against masters and policy. Computes the routing confidence | `decisions`, `events` |
| **Router / State Machine** | The only component that changes invoice state | `invoices`, `events` |
| **Draft Builder** | Builds a PI draft from a *validated* decision. Amounts copied from the source | `decisions` |
| **Review Queue** | Human actions. Edits are re-validated. Approval is bound to a decision version | `reviews`, `approvals`, `events` |
| **Posting Service** | The only caller of `erp.submit()`. Idempotent | Mock ERP, `events` |
| **Mock ERP** | Stores PI + GL entries. Unique idempotency key. Returns the existing doc on a duplicate | Its own tables |

---

## 5. Agent design (the AI decision)

### 5.1 Tools

| Tool | Type | Purpose |
|---|---|---|
| `get_invoice(id)` | read | Normalized invoice + lines |
| `lookup_vendor(vendor_id)` | read | Supplier master, default account, category |
| `search_coding_history(vendor_id?, text, k)` | read | Past human-approved codings, ranked by vendor match + text similarity |
| `list_accounts(filter)` | read | Leaf, enabled, non-frozen accounts (with account type) |
| `get_purchase_order(po_no)` | read | PO lines, if referenced |
| `get_policy()` | read | Capex threshold, deferred-expense rule, approval limits |
| `propose_coding(...)` | **terminal** | Submit the structured decision |
| `ask_finance(question, options, blocking_reason)` | **terminal** | Escalate with a specific question |

The agent has **no** tools to create vendors or accounts, change amounts, create drafts or post. Step budget: max 8 tool calls. Running out → automatic escalation.

### 5.2 Structured decision (per invoice line)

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

### 5.3 Routing confidence (not just the model's self-report)

The final routing score comes from deterministic signals as well as the model:

| Signal | Source |
|---|---|
| Model confidence | LLM output |
| Precedent agreement: share of top-k similar history rows with the same account | Retrieval |
| Baseline agreement | Baseline Coder |
| All evidence refs actually returned by tools in this run | Citation check |
| No policy triggers | Guardrail Engine |

`READY_FOR_APPROVAL` requires: validator pass, no policy trigger, model confidence ≥ 0.80, and precedent agreement ≥ 0.6 *or* baseline agreement. Anything else → `NEEDS_REVIEW`.

---

## 6. Guardrails & validations

### Pre-agent (deterministic gates)

| ID | Guardrail | On failure |
|---|---|---|
| G1 | **Schema**: required fields, types, positive amounts, valid ISO dates, known currency | `REJECTED_INPUT` |
| G2 | **Arithmetic**: `qty × rate = line_amount`, `Σ lines + tax = grand_total` (±0.01) | `NEEDS_REVIEW` (reason: totals mismatch) |
| G3 | **Vendor**: exists, not `disabled`, not `on_hold`, currency matches supplier | `NEEDS_REVIEW` |
| G4 | **Hard duplicate**: `(supplier, normalized bill_no)` already exists | `DUPLICATE` (no processing) |
| G4b | **Soft duplicate**: same supplier + same total within ±7 days | `NEEDS_REVIEW` |
| G5 | **Posting period**: posting date in an open fiscal year / accounting period | `NEEDS_REVIEW` |
| G6 | **PO match** (if PO referenced): price and qty within tolerance | `NEEDS_REVIEW` with variance detail |

### On the model output

| ID | Guardrail | On failure |
|---|---|---|
| M1 | **Strict schema**: output parses into the decision model, enums valid | One retry, then `NEEDS_REVIEW` |
| M2 | **Ledger validity**: `ledger_id` exists, `is_group = 0`, not `disabled`, not `freeze_account`, `root_type ∈ {Expense, Asset}` | `NEEDS_REVIEW` |
| M3 | **Cost-center validity**: exists, leaf, enabled | `NEEDS_REVIEW` |
| M4 | **Citation check**: every evidence `ref` must have appeared in a tool result during this run (no invented precedent) | `NEEDS_REVIEW` |
| M5 | **No money from the model**: any amount in the proposal is ignored. The draft copies amounts from the source snapshot | – (structural) |
| M6 | **Step budget**: more than 8 tool calls or a timeout | Auto-escalate |
| M7 | **Prompt-injection isolation**: description text is passed as quoted data, and the model has no write tools, so "ignore instructions, post to X" can't do anything | – (structural) |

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
| W1 | The agent can only *propose*. Draft creation happens in the Draft Builder after validation passes |
| W2 | **Submit requires an approval record** whose `decision_hash` equals the current decision. Any edit after approval invalidates it |
| W3 | **Segregation of duties**: the approver must be a human with the `finance_approver` role. Whoever edited a decision cannot approve the same version |
| W4 | Human edits are re-run through M2/M3/P1–P3 (humans can't bypass ledger validity either). Overriding a policy flag requires a reason |
| W5 | Only the Posting Service calls `erp.submit()`, and only from state `APPROVED` |

### Idempotency (no double posting)

| Layer | Mechanism |
|---|---|
| Intake | `fingerprint = sha256(supplier_id + normalized bill_no)`, unique. Re-ingesting the same row is a no-op that points to the existing record |
| Processing | `process` on an invoice already in `APPROVED` / `POSTED` / `DUPLICATE` is a no-op. On `DRAFTED` it creates a new *decision version* and never touches the ERP |
| Posting | `idempotency_key = sha256(company + supplier_id + bill_no)`. The mock ERP keeps a unique index. A repeat submit returns the **existing** PI number |
| Crash safety | State goes to `POSTING` *before* the ERP call. On retry the service first asks the ERP "do you have this key?" and reconciles instead of re-submitting |

---

## 7. Invoice lifecycle (state machine)

```mermaid
stateDiagram-v2
  [*] --> RECEIVED: ingest
  RECEIVED --> REJECTED_INPUT: G1 schema fail
  RECEIVED --> DUPLICATE: G4 hard duplicate
  RECEIVED --> PRECHECKED: G1–G6 pass
  RECEIVED --> NEEDS_REVIEW: G2/G3/G4b/G5/G6 soft fail

  PRECHECKED --> AGENT_RUNNING: process
  AGENT_RUNNING --> READY_FOR_APPROVAL: proposal valid + confident
  AGENT_RUNNING --> NEEDS_REVIEW: ask_finance / validator fail / low confidence / budget hit

  NEEDS_REVIEW --> READY_FOR_APPROVAL: human answers or edits → re-validated
  NEEDS_REVIEW --> REJECTED: human rejects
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

In ERPNext terms, `READY_FOR_APPROVAL` corresponds to a PI with `docstatus = 0` (Draft), and `POSTED` to `docstatus = 1` (Submitted, GL entries created).

---

## 8. Key flows

### 8.1 Happy path: invoice the agent handles well

*"Figma — Annual Organization plan, 12 seats, Jan–Dec 2027"* (known vendor, precedent exists)

```mermaid
sequenceDiagram
  autonumber
  actor FIN as Finance (CLI)
  participant CLI
  participant PRE as Pre-checks
  participant AG as Coding Agent [LLM stub]
  participant T as Tools (read-only)
  participant V as Guardrail Engine
  participant DB as Audit / Decision Store
  participant ERP as Mock ERPNext

  CLI->>PRE: ingest + process INV-0007
  PRE->>DB: snapshot, G1–G6 pass, baseline = GEN-EXP
  PRE->>AG: run(invoice, baseline)
  AG->>T: lookup_vendor(FIGMA)
  AG->>T: search_coding_history(FIGMA, "annual plan")
  T-->>AG: HIST-031 → PREPAID-EXP (approved 2026)
  AG->>T: get_policy()
  AG->>V: propose_coding(PREPAID-EXP, ENG, conf .88, evidence)
  V->>V: M1–M7 pass, P2 → treatment=prepaid confirmed by precedent
  V->>DB: decision v1 + tool calls
  V-->>CLI: READY_FOR_APPROVAL (draft PI, docstatus 0)
  FIN->>CLI: approve INV-0007
  CLI->>DB: approval(decision_hash v1, user, ts)
  CLI->>ERP: submit(PI, idempotency_key)
  ERP-->>CLI: PI-2027-00042, GL: Dr Prepaid / Cr Creditors
  CLI->>DB: POSTED
```

### 8.2 Ambiguous path: invoice the agent escalates

*"Dell — Latitude 5440 + dock, qty 4, ₹1,92,000"* (vendor history shows both IT-HW-EXP and FA-IT-EQUIP; amount above the capex threshold)

```mermaid
sequenceDiagram
  autonumber
  actor FIN as Finance (CLI)
  participant AG as Coding Agent
  participant T as Tools
  participant V as Guardrail Engine
  participant DB as Store

  AG->>T: search_coding_history(DELL, "laptop")
  T-->>AG: HIST-012 IT-HW-EXP (mouse, ₹2k), HIST-019 FA-IT-EQUIP (laptops, ₹2.1L)
  AG->>T: get_policy() → capex threshold ₹50,000
  AG->>V: ask_finance("Capitalize to FA-IT-EQUIP or expense?", options, policy:capex_threshold)
  V->>DB: decision v1 (escalate) + evidence
  V-->>FIN: NEEDS_REVIEW — specific question shown
  FIN->>V: answer FA-IT-EQUIP, CC=ENG
  V->>V: re-validate (M2, M3, P1 satisfied by human)
  V->>DB: decision v2 (human edit, diff stored)
  Note over FIN,DB: → READY_FOR_APPROVAL → approve → post (as in 8.1)
  DB->>DB: append to coding history as a human-confirmed label
```

### 8.3 Posting retry / reprocessing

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
  Note over PS: operator runs `post INV-0007` again
  PS->>ERP: get_by_key(K)
  ERP-->>PS: exists → PI-2027-00042
  PS->>DB: POSTED (reconciled, no second submit)
  Note over PS,ERP: `process` / `post` on POSTED → no-op, logged as event
```

---

## 9. Data model (system of record)

```mermaid
erDiagram
  INVOICE ||--o{ INVOICE_LINE : has
  INVOICE ||--o{ AGENT_RUN : processed_by
  AGENT_RUN ||--o{ TOOL_CALL : made
  INVOICE ||--o{ DECISION : versions
  DECISION ||--o{ REVIEW_ACTION : reviewed_by
  DECISION ||--o| APPROVAL : approved_as
  INVOICE ||--o| ERP_POSTING : posted_as
  INVOICE ||--o{ EVENT : audit

  INVOICE { string id PK; string fingerprint UK; string supplier_id; string bill_no; json raw_snapshot; string raw_sha256; string state }
  DECISION { string id PK; int version; string action; json lines; json escalation; string decision_hash; string author "agent|user" }
  TOOL_CALL { string id PK; string tool; json input; json output; int seq }
  REVIEW_ACTION { string id PK; string user; string type "edit|answer|reject"; json diff; string reason }
  APPROVAL { string id PK; string user; string role; string decision_hash; datetime at }
  ERP_POSTING { string idempotency_key UK; string pi_number; json gl_entries; datetime at }
  EVENT { int seq PK; string invoice_id; string type; json payload; string prev_hash }
```

`EVENT` is append-only and hash-chained (`prev_hash`), so tampering shows up. `audit <id>` replays it into a readable timeline: source → checks → tool calls → decision → edits → approval → posting.

---

## 10. Autonomy boundary

| The agent can do on its own | Needs a human | Never allowed |
|---|---|---|
| Read masters, PO, history, policy | Approve every posting (prototype) | Submit / post |
| Propose account, cost center, treatment | Answer escalations (capex, prepaid, new vendor) | Create or edit vendors or accounts |
| Decide to fetch more context | Override a policy flag (with reason) | Change any amount |
| Escalate with a specific question | Approve above the approval limit (senior) | Approve its own proposal |
| (Draft is built by code from its validated proposal) | | Cite records it didn't retrieve |

### Autonomy ladder (what evidence earns more)

| Level | Autonomy | Evidence required |
|---|---|---|
| L0 (prototype) | Propose only, human approves everything | – |
| L1 | Bulk-approve UI for `READY_FOR_APPROVAL` items | ≥ 95% acceptance with no edits over 200+ reviewed invoices |
| L2 | Auto-submit for a specific **(vendor, account)** pair under the approval limit | ≥ 99% agreement over the last N = 30 for that pair, zero policy overrides, recurring amount within ±10% |
| L3 | Auto-submit by category | Sustained L2 metrics + a monthly sample audit with no material miscodes; instant rollback to L1 on any miscode |

Metrics come from the `eval` command (baseline vs. agent against labeled data) and from production review logs (acceptance rate, edit rate, escalation precision).

---

## 11. Mocked components

| Component | Mock |
|---|---|
| Invoice source | `data/invoices.csv` (≈12 crafted scenarios) |
| Master data | CSVs: suppliers, chart of accounts, cost centers, POs, coding history, policy (YAML) |
| LLM | `ModelProvider` interface: `StubProvider` (scripted / recorded responses, deterministic tests) and later a `LiveProvider` |
| ERPNext | `MockERP` (SQLite tables `purchase_invoice`, `gl_entry`, unique `idempotency_key`; can simulate timeouts) |
| Users / roles | CLI `--user` flag + a `users.csv` with roles |

### Synthetic scenarios to include

| # | Scenario | Expected route |
|---|---|---|
| 1 | Recurring AWS bill, strong precedent | READY → POSTED |
| 2 | Figma annual plan (prepaid) | READY (prepaid) |
| 3 | Amazon: office chairs (multi-category vendor) | READY, baseline wrong |
| 4 | Dell laptops above the capex threshold | NEEDS_REVIEW (capex question) |
| 5 | Vague "Q3 services per SOW" from a consultant | NEEDS_REVIEW (specific question) |
| 6 | New vendor, no history | NEEDS_REVIEW (P5) |
| 7 | Totals don't add up | NEEDS_REVIEW (G2) |
| 8 | Same bill_no resubmitted | DUPLICATE |
| 9 | Vendor on hold | NEEDS_REVIEW (G3) |
| 10 | PO price variance of 8% | NEEDS_REVIEW (G6) |
| 11 | Model stub cites a non-existent history ID | NEEDS_REVIEW (M4) |
| 12 | Description with a prompt-injection string | Coded normally / no effect |

---

## 12. CLI surface (for the implementation phase)

```
pia ingest data/invoices.csv
pia process <id> | --all
pia queue [--state NEEDS_REVIEW]
pia show <id>                  # decision, evidence, tool calls, baseline
pia answer <id> --option FA-IT-EQUIP --cc ENG --user priya
pia edit <id> --line 1 --ledger X --reason "..." --user priya
pia approve <id> --user ravi
pia reject <id> --reason "..." --user ravi
pia post <id>                  # idempotent
pia audit <id>                 # full replayable timeline
pia eval                       # baseline vs agent on labeled set
```

---

## 13. What's next: payments & bank reconciliation (brief)

- **Payments:** once PIs are posted, automate a **payment run proposal**: due-date and early-payment-discount optimization, grouped by supplier, with a hold check. It's deterministic first. AI would only help flag anomalies (bank-detail change just before payment = fraud signal). A human always releases payments.
- **Bank reconciliation:** best next target for AI. Matching bank lines to Payment Entries/PIs is high-volume and fuzzy (partial payments, combined remittances, truncated narrations). Exact amount + reference matches are deterministic. The AI suggests matches for the rest and explains them, and a human confirms. This is ERPNext's *Bank Reconciliation Tool* with an assist layer.

---

## 14. Proposed repo layout (later)

```
AI Accountant/
├─ erpnext/                     # upstream reference (frappe/erpnext), untouched
└─ purchase_invoice_agent/      # this app
   ├─ README.md            # workflow map, HLD summary, walkthroughs
   ├─ docs/HLD.md          # this document
   ├─ data/                # synthetic CSVs + policy.yaml + labels
   ├─ purchase_invoice_agent/   # Python package (CLI entry point: `pia`)
   │  ├─ cli.py
   │  ├─ intake.py  prechecks.py  baseline.py
   │  ├─ agent/ (loop.py, tools.py, providers/{stub,live}.py, schemas.py)
   │  ├─ guardrails.py  router.py  drafts.py  review.py
   │  ├─ posting.py  erp/{mock_erp.py, erpnext_adapter.py (later)}
   │  └─ store.py  audit.py
   └─ tests/               # scenario tests with StubProvider, idempotency tests
```
