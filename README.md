# Purchase Invoice Agent

An AI accounting agent that takes a vendor invoice (PDF or a structured CSV/Excel row) and gets it **as close as safely possible to a posted Purchase Invoice**, using **ERPNext** as the reference accounting workflow.

- **Multi-LLM extraction with a trust score:** a primary model and independent verifier models read each invoice blind. Field-by-field agreement, plus model-independent cross-checks (arithmetic, supplier master, tax rates, PO), gives every invoice an **Invoice Trust %** and a review tier (GREEN / AMBER / RED / BLOCKED). The tier tells finance how much review it needs and which fields to look at.
- **AI coding decision:** GL account + cost center from free-text descriptions, grounded in past human-approved coding decisions.
- **AI mismatch investigation:** when an invoice doesn't match its PO or goods receipt, an agent works out *why* (partial delivery, agreed price change, freight line, unit of measure, already billed) and proposes one action, or asks the buyer / warehouse one specific question. Code checks that its explanation adds up to the variance before anyone sees it.
- **Guardrails:** models can only propose. Deterministic code validates amounts and ledger IDs, a human approves every posting to the (mock) ERP, everything is logged, and reprocessing never double-posts.

> Status: **the agent runs end to end on the structured (CSV/Excel) feed**: intake → pre-checks and three-way match → coding agent with read-only tools → guardrails → trust score → human review and approval → idempotent posting to the mock ERP, with a hash-chained audit trail. The model is a deterministic stub (no LLM needed). PDF extraction consensus and the mismatch investigator are designed and their data is ready; they're the next steps. Full design: [docs/HLD.md](docs/HLD.md) · dataset: [data/README.md](data/README.md).

**▶ See it run: [docs/DEMO.md](docs/DEMO.md)**: terminal captures of the whole flow, from 33 invoices to posted Purchase Invoices.

## Getting started

```powershell
python -m venv .venv
.\.venv\Scripts\pip install -r requirements.txt
.\.venv\Scripts\pia init --reset        # create the databases, seed the mock ERP
.\.venv\Scripts\pia ingest              # load data/invoices (CSV); also accepts the .xlsx
.\.venv\Scripts\pia process             # pre-checks, three-way match, coding agent, guardrails, trust score
.\.venv\Scripts\pia queue               # invoices, their state and findings
.\.venv\Scripts\pia show INV-0019       # one invoice in detail
.\.venv\Scripts\pia audit INV-0017      # replay its audit trail and verify the hash chain
.\.venv\Scripts\pia states              # the lifecycle

# handled well: annual SaaS plan, coded to Prepaid from precedent, GREEN
.\.venv\Scripts\pia show INV-0002
.\.venv\Scripts\pia approve INV-0002 --user ravi
.\.venv\Scripts\pia post INV-0002

# escalated: laptops above the capex threshold, the agent asks finance
.\.venv\Scripts\pia show INV-0004
.\.venv\Scripts\pia answer INV-0004 --ledger FA-IT-EQUIP --user priya --reason "new-joiner laptops"
.\.venv\Scripts\pia approve INV-0004 --user ravi
.\.venv\Scripts\pia post INV-0004 --simulate timeout_after_commit   # ERP saves, then times out
.\.venv\Scripts\pia post INV-0004                                   # retry: finds it, no second posting
.\.venv\Scripts\pia erp
.\.venv\Scripts\python -m pytest        # tests
```

Runtime state lives in `var/` (git-ignored): `pia.db` is the system of record, `mock_erp.db` the mock ERPNext. Set `PIA_HOME` to use another folder.

## Repository context

```
AI Accountant/
├─ erpnext/                  # upstream frappe/erpnext (reference only, not modified)
└─ purchase_invoice_agent/   # this app
```

The app runs standalone against a **Mock ERP** that mirrors ERPNext's Purchase Invoice contract (`docstatus` 0 → 1, `bill_no`, GL Entry: Dr expense / Cr Creditors). A real `ERPNextAdapter` can replace it later without touching the agent or guardrails.

## High-level design (one page)

> Source: [docs/diagrams/hld.mmd](docs/diagrams/hld.mmd) · rendered image: [PNG](docs/diagrams/hld.png) / [SVG](docs/diagrams/hld.svg) (fallback if Mermaid doesn't render)

```mermaid
%%{init: {"flowchart": {"wrappingWidth": 330, "nodeSpacing": 40, "rankSpacing": 45}}}%%
flowchart TB
  classDef mock fill:#f5f5f5,stroke:#666,stroke-width:1.5px,stroke-dasharray:6 4,color:#222
  classDef ai fill:#e6f4ea,stroke:#2e7d32,stroke-width:2px,color:#1b5e20
  classDef det fill:#e8f0fe,stroke:#1a73e8,stroke-width:1.5px,color:#0d47a1
  classDef human fill:#fff3e0,stroke:#ef6c00,stroke-width:2px,color:#e65100
  classDef store fill:#f3e5f5,stroke:#7b1fa2,stroke-width:1.5px,color:#4a148c


  SRC[/"① Invoice source [MOCK]<br/>synthetic PDFs · invoices.csv"/]:::mock

  subgraph Z1["AGENT AUTONOMOUS ZONE · reads and proposes · no write access"]
    EXT["② Extraction ensemble<br/>primary + verifier LLMs [MOCK stubs]"]:::ai
  end

  CON["③ Consensus + cross-checks<br/>field agreement · arithmetic · supplier master"]:::det
  PRE["④ Pre-checks + three-way match<br/>vendor hold · duplicate bill_no · period · PO / receipt"]:::det

  subgraph Z2["AGENT AUTONOMOUS ZONE · reads and proposes · no write access"]
    direction LR
    MI["④b Mismatch investigator [MOCK stub]<br/>propose_resolution · ask_party"]:::ai
    CA["⑤ Coding agent [MOCK stub]<br/>propose_coding · ask_finance"]:::ai
    TOOLS["Read-only tools"]:::ai
  end

  MD[("Master & context data [MOCK CSV]<br/>suppliers · CoA · POs · receipts ·<br/>price agreements · coding history · policy")]:::mock

  GR["⑥ Guardrails + reconciliation check<br/>ledger · cost center · policy · citations · amounts"]:::det
  TS["⑦ Trust scorer<br/>Extraction × Coding × Investigation → % → tier"]:::det
  RT{"⑧ Router /<br/>state machine"}:::det
  RQ["⑨ Finance review (CLI)<br/>approve · edit · answer · reject<br/>every posting needs approval"]:::human
  PS["⑩ Posting service<br/>only caller of submit · key K"]:::det

  subgraph ERP["Mock ERPNext [MOCK]"]
    direction LR
    PI[("Purchase Invoice<br/>+ GL Entries")]:::mock
    IDK[("Idempotency keys<br/>unique K")]:::mock
  end

  subgraph SOR["SYSTEM OF RECORD (SQLite)"]
    direction TB
    DEC[("Decisions + investigations<br/>versioned · decision_hash ·<br/>evidence · tool calls · trust %")]:::store
    APR[("Approvals + edits<br/>bound to decision_hash")]:::store
    INV[("Invoices + state")]:::store
    EVT[("Audit events · append-only, hash-chained<br/>every component writes here")]:::store
  end

  %% main path: 0-11
  SRC --> EXT
  EXT -->|"blind readings"| CON
  CON --> PRE
  PRE -->|"match fails"| MI
  PRE -->|"match ok"| CA
  MI -->|"resolution"| GR
  CA -->|"proposal"| GR
  GR --> TS
  TS --> RT
  RT -->|"draft PI, docstatus 0, tier"| RQ
  RQ -->|"approve"| PS
  PS -->|"submit(PI, K)"| PI

  %% tools: 12-13
  MI <-.-> TOOLS
  CA <-.-> TOOLS
  %% 14
  TOOLS -.->|"reads"| MD

  %% ambiguous: 15-18
  CA ==>|"A1 ask_finance"| GR
  GR ==>|"A2 NEEDS_REVIEW + question"| RT
  RT ==>|"A2 question"| RQ
  RQ ==>|"A3 answer → re-validate · decision v2 · A4 approve"| GR

  %% retry: 19-22
  PS -->|"R1 state POSTING first"| INV
  PI -.->|"R2 timeout"| PS
  PS -->|"R3 retry: look up K"| IDK
  IDK -->|"R4 found → same PI no. → POSTED"| PS

  %% storage: 23-24
  GR -.->|"decision v1, v2"| DEC
  RQ -.->|"approval"| APR

  linkStyle 15,16,17,18 stroke:#ef6c00,stroke-width:3px,color:#e65100
  linkStyle 19,20,21,22 stroke:#c62828,stroke-width:2.5px,color:#b71c1c

  style Z1 fill:#f1f8f2,stroke:#2e7d32,stroke-width:2px,stroke-dasharray:3 3,color:#1b5e20
  style Z2 fill:#f1f8f2,stroke:#2e7d32,stroke-width:2px,stroke-dasharray:3 3,color:#1b5e20
  style ERP fill:#fafafa,stroke:#666,stroke-dasharray:6 4,color:#222
  style SOR fill:#faf5fc,stroke:#7b1fa2,color:#4a148c
```

| Legend | Meaning |
|---|---|
| 🟩 Green box, dotted green zone | **AI, runs on its own.** Reads data and proposes. Has no write access to anything |
| 🟦 Blue box | **Deterministic code.** Decides what a proposal becomes |
| 🟧 Orange box | **Human** (finance reviewer, CLI) |
| 🟪 Purple cylinder | **Stored record** in the system of record |
| Dashed grey border, `[MOCK]` | **Mocked component** |
| Black arrows ①–⑩ | Main path, intake to posting |
| Orange thick arrows A1–A4 | **Ambiguous invoice** path |
| Red arrows R1–R4 | **Posting retry** path |

### What the agent can do on its own (green zone)

| On its own | Never, by design |
|---|---|
| Read the invoice with several models and compare the readings | Write to any store, draft or ERP (no write tools) |
| Look up suppliers, chart of accounts, POs, receipts, price agreements, coding history, policy | Change an amount: amounts come only from the verified reading |
| Investigate a PO / receipt mismatch and propose a resolution | Approve, submit or post |
| Propose an account, cost center and treatment, with evidence | Contact a supplier, change a PO, create a vendor or account |
| Decide to look up more context, or stop and ask one specific question | Cite a record it didn't actually retrieve |

Every proposal goes through the blue guardrails (ledger and cost-center validity, policy, citation check, reconciliation of mismatch explanations) before it can become a draft, and a human approves every posting.

### Where decisions and approvals are stored

| Record | Store | What makes it trustworthy |
|---|---|---|
| Agent decisions (coding, mismatch resolutions) with evidence, tool calls and trust % | **Decisions + investigations** | Versioned (v1 agent, v2 after a human edit) with a `decision_hash` |
| Human approvals and edits | **Approvals + edits** | Each approval is bound to one `decision_hash`. Any later edit invalidates it |
| Invoice state (`NEEDS_REVIEW`, `APPROVED`, `POSTING`, `POSTED` …) | **Invoices + state** | Only the router and posting service change it |
| Every step: source file hash, each model's reading, tool calls, checks, edits, approval, posting | **Audit events** | Append-only and hash-chained, so `pia audit <id>` can replay what happened and tampering shows up |
| Posted documents and idempotency keys | **Mock ERPNext** `[MOCK]` | Unique key K per invoice |

### Ambiguous invoice (orange, A1–A4)

Example: *INV-0004, Ferro Computers, 4 × ProBook 14 laptops, ₹1,92,000.* Past invoices from Ferro were coded both as IT expense and as fixed assets, and the amount is above the capex threshold.

1. **A1:** the coding agent doesn't guess. It calls `ask_finance`: *"Capitalize to Fixed Assets – IT Equipment, or expense to IT Hardware?"*, with the past invoices it found as evidence.
2. **A2:** guardrails record decision v1 (escalate). The router puts the invoice in `NEEDS_REVIEW` and the question appears in the review queue.
3. **A3:** the reviewer answers. The answer is re-validated by the same guardrails (humans can't bypass ledger rules either), stored as decision v2 with a diff, and re-scored.
4. **A4:** the reviewer approves decision v2. The approval is stored against v2's hash, then the invoice follows the main path to posting. The answer is added to coding history for next time.

The same orange route handles the other ambiguous cases: models disagreeing on a critical field (the reviewer picks the right value), and a mismatch the investigator can't fully explain (one question to the buyer or warehouse).

### Posting retry (red, R1–R4)

1. **R1:** before calling the ERP, the posting service sets the state to `POSTING` with idempotency key K = hash(company, supplier, invoice number).
2. **R2:** the ERP call times out. The Purchase Invoice may or may not have been created.
3. **R3:** on retry (`pia post <id>` again, or reprocessing the same invoice), the service **first looks up K** in the ERP instead of submitting.
4. **R4:** K is found, so it records the existing PI number and moves to `POSTED`. There is no second submit. Running `process` or `post` on a `POSTED` invoice is a logged no-op.

### Mocked components

| Mocked | Stands in for |
|---|---|
| Invoice source: synthetic PDFs + `invoices.csv` | Email / upload inbox. The CSV is also the ground truth for testing |
| LLM stubs (extraction primary + verifiers, mismatch investigator, coding agent) | Hosted or local models. Scripted, repeatable responses |
| Master & context data CSVs | ERPNext Supplier, Account, Cost Center, Purchase Order, Purchase Receipt, Blanket Order, past invoices |
| Mock ERPNext | ERPNext Purchase Invoice draft / submit and GL Entries (a real adapter can replace it) |

### Invoice Trust Score

| Tier | Invoice Trust | Reviewer effort |
|---|---|---|
| 🟢 GREEN | ≥ 95% | One-screen summary, approve (~30 s) |
| 🟡 AMBER | 80–95% | Check only the flagged fields, each model's value side by side (~2 min) |
| 🔴 RED | < 80% | Full review against the document (~5–10 min) |
| ⛔ BLOCKED | gate failed / open question | Resolve first |

- **Extraction Trust** = weighted field agreement across models, capped by cross-checks. Models agreeing on a total that doesn't match the line items still scores low.
- **Coding Trust** = precedent agreement, baseline agreement, model confidence and citation check. Capped when a policy (capex, prepaid, approval limit) needs a human decision.
- **Investigation Trust** = 1.0 when the invoice matches its PO and receipt. Lower when a mismatch had to be explained (0.9 if fully reconciled), so any mismatched invoice is at most AMBER and the reviewer always sees the explanation.
- **Invoice Trust** = Extraction × Coding × Investigation. Treated as a heuristic until it's calibrated against reviewer outcomes. Every posting still needs human approval.

The full component diagram, state machine, sequence flows and data model are in [docs/HLD.md](docs/HLD.md).

## Walkthroughs (for the follow-up)

**Handled well: INV-0002, Pixelboard annual plan (₹2,16,000 + GST).**
ERPNext's baseline would book it to *General Expenses* (no item, so the company default). The agent searches Pixelboard's history, finds HIST-031 (last year's annual plan, coded to Prepaid) and HIST-032 (extra seats, also Prepaid), and proposes `PREPAID-EXP`, treatment *prepaid*, cost center ENG, confidence 0.95. The guardrails confirm the account is postable and fits the treatment, that both citations came from tool results, and that the prepaid rule (P2) is satisfied by a same-supplier precedent. Invoice Trust is 99%, GREEN: about 30 seconds of review. After approval, it posts as Dr Prepaid ₹2,16,000, Dr Input GST ₹38,880, Cr Creditors ₹2,54,880.

**Escalated: INV-0004, Ferro laptops (4 × ₹48,000).**
The pre-checks flag P1: HSN 8471 (computers) and a ₹1,92,000 line, above the ₹50,000 capitalization threshold. The precedent conflicts: HIST-019 capitalized laptops, HIST-021 expensed one. The agent doesn't guess. It asks: *"Capitalize to FA-IT-EQUIP or expense to IT-HW-EXP?"* and cites both records. Finance answers FA-IT-EQUIP. That's re-validated as decision v2 (treatment *fixed_asset*), approved by a different person (the clerk who answered isn't an approver), and posted as Dr IT Equipment.

**Why GL coding for AI, and what the baseline missed.** Free-text vendor lines don't map to ERPNext Items, so the baseline falls back to the company default. On the 15 lines the agent coded on its own, the baseline was right on 2 (the itemised PO invoice); the agent was right on all 15. Everything it couldn't settle (capex, a vague SOW, a new supplier, a frozen-account precedent) went to a person with a specific question, not a guess.

**What would justify more autonomy:** see HLD §12. In short: a calibrated trust score, a GREEN-tier post-review edit rate at or below 1% over 200+ invoices, and per-(supplier, account) agreement of 99% or more before any auto-submit.

**Honest limits of this prototype:** the "model" is a deterministic stub that runs the real tool loop and decides from tool results; it shows the guardrails and the flow, not LLM judgement. Trust thresholds are uncalibrated heuristics. The extraction ensemble (PDF path) and the mismatch investigator are designed and have fixtures, but aren't wired in yet.

## Documents

| Doc | Contents |
|---|---|
| [docs/DEMO.md](docs/DEMO.md) | Terminal captures of a full run: processing, a handled-well and an escalated invoice, posting retry, guardrails, audit trail |
| [data/README.md](data/README.md) | Synthetic dataset: files, schemas, the 33-scenario matrix with expected outcomes, how to regenerate and validate |
| [docs/HLD.md](docs/HLD.md) | Design principles, ERPNext mapping (with source references), workflow map, components, extraction ensemble and trust score, coding agent, mismatch investigator, guardrails, state machine, sequence flows, data model, autonomy ladder and eval metrics, test scenarios, CLI, next steps |

## Roadmap

1. ~~Synthetic data~~ ✅ done: 33 invoices, PDFs, Excel, 96 extraction fixtures, masters, context, labels. See [data/README.md](data/README.md)
2. ~~Store, audit log, state machine, Mock ERP with idempotency~~ ✅ done (step 1 of the build)
3. Extraction ensemble, consensus engine, cross-checks
4. ~~Pre-checks and baseline coder~~ ✅ done (step 2 of the build)
5. ~~Coding agent (tool loop + stub provider) and guardrail engine~~ ✅ done (step 3)
6. Three-way match ✅ (step 2), mismatch investigator and reconciliation check
7. Trust scorer (CSV path ✅) and review / approve / answer / edit / reject / post CLI ✅ (step 3); PDF-path extraction trust comes with step 3 above
8. Scenario tests and `pia eval` (error capture, calibration, coding vs. baseline, mismatch causes)
9. ~~Walkthroughs and the payments / bank reconciliation / TDS note~~ ✅ (above, and HLD §15)
