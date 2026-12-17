# Purchase Invoice Agent

An AI accounting agent that takes a vendor invoice (PDF or a structured CSV/Excel row) and gets it **as close as safely possible to a posted Purchase Invoice**, using **ERPNext** as the reference accounting workflow.

- **Multi-LLM extraction with a trust score:** a primary model and independent verifier models read each invoice blind. Field-by-field agreement, plus model-independent cross-checks (arithmetic, supplier master, tax rates, PO), gives every invoice an **Invoice Trust %** and a review tier (GREEN / AMBER / RED / BLOCKED). The tier tells finance how much review it needs and which fields to look at.
- **AI coding decision:** GL account + cost center from free-text descriptions, grounded in past human-approved coding decisions.
- **Guardrails:** models can only propose. Deterministic code validates amounts and ledger IDs, a human approves every posting to the (mock) ERP, everything is logged, and reprocessing never double-posts.

> Status: **design phase.** Code comes next. See the full design in [docs/HLD.md](docs/HLD.md).

## Repository context

```
AI Accountant/
├─ erpnext/                  # upstream frappe/erpnext (reference only, not modified)
└─ purchase_invoice_agent/   # this app
```

The app runs standalone against a **Mock ERP** that mirrors ERPNext's Purchase Invoice contract (`docstatus` 0 → 1, `bill_no`, GL Entry: Dr expense / Cr Creditors). A real `ERPNextAdapter` can replace it later without touching the agent or guardrails.

## High-level design

```mermaid
flowchart LR
  subgraph SRC["Invoice Source [MOCK]"]
    PDF[/"invoice PDFs"/]
    CSV[/"invoices.csv / .xlsx"/]
  end
  subgraph MD["Master & Context Data [MOCK, read-only]"]
    VEN[(Suppliers)]
    COA[(Chart of Accounts)]
    PO[(Purchase Orders)]
    HIST[(Coding History)]
    POL[(Policy)]
  end
  subgraph CORE["Purchase Invoice Agent (CLI)"]
    direction TB
    ING["Intake & Snapshot<br/>file-hash dedupe"]
    subgraph EX["Extraction Ensemble"]
      direction LR
      P1["Primary LLM [STUB]"]
      V1["Verifier A [STUB]"]
      V2["Verifier B, on demand [STUB]"]
    end
    CON["Consensus + Cross-checks<br/>field agreement · arithmetic ·<br/>supplier master · tax · PO"]
    PRE["Pre-checks<br/>vendor hold · duplicate bill_no · period"]
    subgraph AG["Coding Agent — autonomous zone"]
      direction TB
      LLM["LLM [STUB]"]
      TOOLS["Read-only tools"]
      OUT["propose_coding · ask_finance"]
      LLM <--> TOOLS
      LLM --> OUT
    end
    VAL["Guardrail engine (deterministic)"]
    TS["Trust Scorer<br/>Extraction × Coding = Invoice Trust %"]
    RT{"Router / state machine"}
    REV["Human review (CLI)<br/>sorted by tier · approve · edit · answer"]
    POST["Posting service (idempotent)"]
  end
  subgraph ERP["Mock ERPNext [MOCK]"]
    PI[(Purchase Invoice + GL Entries)]
    IDK[(Idempotency keys)]
  end
  subgraph STORE["System of record (SQLite)"]
    EXR[(Extraction runs + consensus)]
    DEC[(Decisions + trust scores)]
    APR[(Edits & approvals)]
    EVT[(Append-only audit events)]
  end

  PDF --> ING --> EX
  CSV --> ING
  P1 & V1 & V2 --> CON
  CON -- critical conflict --> RT
  CON --> PRE --> AG
  TOOLS -.reads.-> MD
  OUT --> VAL --> TS --> RT
  RT -- "GREEN / AMBER / RED draft" --> REV
  RT -- "BLOCKED / question" --> REV
  REV -- edit / answer --> VAL
  REV -- approve --> POST
  POST <--> IDK
  POST --> PI
  REV -- approved coding --> HIST
  CON -.-> EXR
  TS -.-> DEC
  REV -.-> APR
  CORE -.every step.-> EVT
```

### Invoice Trust Score

| Tier | Invoice Trust | Reviewer effort |
|---|---|---|
| 🟢 GREEN | ≥ 95% | One-screen summary, approve (~30 s) |
| 🟡 AMBER | 80–95% | Check only the flagged fields, each model's value side by side (~2 min) |
| 🔴 RED | < 80% | Full review against the document (~5–10 min) |
| ⛔ BLOCKED | gate failed / open question | Resolve first |

- **Extraction Trust** = weighted field agreement across models, capped by cross-checks. Models agreeing on a total that doesn't match the line items still scores low.
- **Coding Trust** = precedent agreement, baseline agreement, model confidence and citation check. Capped when a policy (capex, prepaid, approval limit) needs a human decision.
- **Invoice Trust** = Extraction × Coding. Treated as a heuristic until it's calibrated against reviewer outcomes. Every posting still needs human approval.

### Paths through the system

- **Primary model misreads a number:** verifiers disagree on a critical field, a tie-break verifier runs, arithmetic picks a side, and the reviewer confirms one value before coding continues.
- **Ambiguous coding:** the agent calls `ask_finance` with a specific question (e.g. capex vs. opex). The human's answer is re-validated and re-scored, then it waits for approval.
- **Posting retry:** state moves to `POSTING` before the ERP call. A retry first looks up the idempotency key in the ERP and reconciles to the existing PI instead of submitting again. Extraction is served from cache, so reprocessing costs nothing.

## Documents

| Doc | Contents |
|---|---|
| [docs/HLD.md](docs/HLD.md) | Design principles, ERPNext mapping (with source references), workflow map, components, extraction ensemble and trust score, coding agent, guardrails, state machine, sequence flows, data model, autonomy ladder and eval metrics, test scenarios, CLI, next steps |

## Roadmap

1. Synthetic data (invoices CSV as ground truth, PDFs rendered from it, per-model extraction fixtures, masters, coding history, policy)
2. Store, audit log, state machine, Mock ERP with idempotency
3. Extraction ensemble, consensus engine, cross-checks
4. Pre-checks and baseline coder
5. Coding agent (tool loop + stub provider) and guardrail engine
6. Trust scorer and tiered review / approve / post CLI
7. Scenario tests and `pia eval` (error capture, calibration, coding vs. baseline)
8. Walkthroughs and the payments / bank reconciliation note
