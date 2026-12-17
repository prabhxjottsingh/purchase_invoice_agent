# Purchase Invoice Agent

An AI accounting agent that takes a synthetic vendor invoice and gets it **as close as safely possible to a posted Purchase Invoice**, using **ERPNext** as the reference accounting workflow.

- **AI decision:** GL account + cost-center coding from free-text invoice descriptions, grounded in past (human-approved) coding decisions.
- **Agent can:** read master data, retrieve context, propose coding with evidence, or ask finance a specific question.
- **Agent cannot:** change amounts, create masters, approve, or post. Deterministic guardrails validate every proposal. A human approves before anything is submitted to the (mock) ERP. Reprocessing never double-posts.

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
    CSV[/"invoices.csv / .xlsx"/]
  end
  subgraph MD["Master & Context Data [MOCK, read-only]"]
    VEN[(Suppliers)]
    COA[(Chart of Accounts)]
    CC[(Cost Centers)]
    PO[(Purchase Orders)]
    HIST[(Coding History)]
    POL[(Policy)]
  end
  subgraph CORE["Purchase Invoice Agent (CLI)"]
    direction TB
    ING["Intake & Snapshot"]
    PRE["Pre-checks<br/>schema · arithmetic · vendor hold ·<br/>duplicate bill_no · PO match · period"]
    BASE["Baseline coder<br/>(ERPNext default-account chain)"]
    subgraph AG["Coding Agent — autonomous zone"]
      direction TB
      LLM["LLM [STUB in tests]"]
      TOOLS["Read-only tools"]
      OUT["propose_coding · ask_finance"]
      LLM <--> TOOLS
      LLM --> OUT
    end
    VAL["Guardrail engine (deterministic)"]
    RT{"Router / state machine"}
    DRAFT["Draft PI (docstatus 0)"]
    REV["Human review (CLI)<br/>approve · edit · answer · reject"]
    POST["Posting service (idempotent)"]
  end
  subgraph ERP["Mock ERPNext [MOCK]"]
    PI[(Purchase Invoice)]
    GLE[(GL Entries)]
    IDK[(Idempotency keys)]
  end
  subgraph STORE["System of record (SQLite)"]
    DEC[(Decisions, versioned)]
    APR[(Edits & approvals)]
    EVT[(Append-only audit events)]
  end

  CSV --> ING --> PRE --> BASE --> AG
  PRE -- hard fail --> RT
  TOOLS -.reads.-> MD
  OUT --> VAL --> RT
  RT -- valid & confident --> DRAFT --> REV
  RT -- ambiguous / exception --> REV
  REV -- edit / answer --> VAL
  REV -- approve --> POST
  POST <--> IDK
  POST --> PI --> GLE
  REV -- approved coding --> HIST
  VAL -.-> DEC
  REV -.-> APR
  CORE -.every step.-> EVT
```

- **Ambiguous invoice:** the agent calls `ask_finance` with a specific question (e.g. capex vs. opex), the invoice goes to `NEEDS_REVIEW`, the human's answer is re-validated, then it waits for approval.
- **Posting retry:** state moves to `POSTING` before the ERP call. A retry first looks up the idempotency key in the ERP and reconciles to the existing PI instead of submitting again.

## Documents

| Doc | Contents |
|---|---|
| [docs/HLD.md](docs/HLD.md) | Design principles, ERPNext mapping (with source references), workflow map, components, agent tools and decision schema, guardrails, state machine, sequence flows, data model, autonomy ladder, test scenarios, CLI, next steps |

## Roadmap

1. Synthetic data (invoices, suppliers, chart of accounts, cost centers, POs, coding history, policy)
2. Store, audit log, state machine, Mock ERP with idempotency
3. Pre-checks and baseline coder
4. Coding agent (tool loop + StubProvider) and guardrail engine
5. Review / approve / post CLI
6. Scenario tests and `pia eval` (baseline vs. agent)
7. Walkthroughs and the payments / bank reconciliation note
