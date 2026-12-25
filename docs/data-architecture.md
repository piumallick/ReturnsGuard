# ReturnGuard: data architecture

Where data comes from, where it is stored, who may read or write it, and what never crosses a boundary.
Every diagram is Mermaid. Tables are in `db/schema.sql`.

## 1. Data flow

```mermaid
flowchart LR
    subgraph ext["Outside systems (mocked in dev)"]
        store[Store API<br/>orders, returns]
        pay[Payments API<br/>charges, refunds, disputes]
        wms[Warehouse WMS<br/>inspections, receipts]
        risk[Risk service]
        carrier[Carrier scans]
    end
    subgraph intk["Intake"]
        api[FastAPI<br/>POST /claims, webhooks, review, policy]
        q[(Redis queue<br/>arq)]
    end
    subgraph core["Agent workers (read-only keys)"]
        graph[LangGraph case graph]
        ckpt[(Postgres<br/>LangGraph checkpoints)]
    end
    subgraph pg["Postgres + pgvector"]
        cases[(return_case<br/>return_line<br/>evidence)]
        dec[(decision<br/>human_review)]
        ob[(outbox)]
        aud[(audit_log<br/>append-only)]
        lock[(order_lock<br/>webhook_seen<br/>settings)]
        mem[(review_feedback)]
        prof[(case_profile<br/>vector 512)]
        psec[(policy_section<br/>vector 512)]
    end
    subgraph out["Execution (write keys)"]
        relay[Outbox relay + scheduler]
    end
    subgraph people["People"]
        ui[Review UI<br/>Streamlit]
        mcp[MCP server<br/>read-only]
    end
    files[/"Policy files<br/>policy_v1 to v4.1.yaml"/]
    doc[/"docs/policy.md"/]
    llm[[LLM providers<br/>OpenAI, Anthropic<br/>embeddings: OpenAI]]

    store -->|claim| api
    wms -->|webhooks, deduped| api
    carrier -->|acceptance, lost| api
    api --> q --> graph
    graph <--> ckpt
    graph -->|read| store & pay & wms & risk
    graph --> cases
    graph --> dec
    graph --> ob
    graph --> aud
    graph <-->|lease| lock
    files -->|rules, pinned per case| graph
    graph <-->|masked prompts| llm
    ob --> relay
    relay -->|disposition, close, refund, message| wms & store & pay
    relay --> aud
    cases --> ui
    dec <--> ui
    ui -->|accepted review| mem
    ui -->|questions| api
    graph -->|profile| prof
    prof -->|similar cases| ui
    doc -->|chunk + embed| psec
    psec -->|nearest sections| api
    api -->|cited answer| ui
    api --> mcp
```

## 2. Tables

```mermaid
erDiagram
    policy_version ||--o{ decision : "rules used"
    return_case ||--|{ return_line : has
    return_case ||--o{ evidence : "facts gathered"
    return_case ||--o{ decision : "AI proposal, then reviewer edit"
    return_case ||--o{ human_review : "approve, edit, reject, ask"
    decision ||--|{ outbox : "steps to execute"
    return_case ||--o{ outbox : "owns"
    return_case ||--o| case_profile : "searchable summary"
    return_case }o..o{ audit_log : "by case_id, no FK"
    human_review ||..o| review_feedback : "accepted reviews"
    order_lock }o..|| return_case : "held by one case"

    return_case {
        text case_id PK
        text status "received to resolved"
        smallint tier "1 rules, 2 AI+gate, 3 person"
        numeric composite_confidence
        numeric cost_usd
        jsonb claim "raw, untrusted"
        jsonb case_file "masked reviewer view"
        timestamptz carrier_accepted_at
        text info_question "v4.1 ask the customer"
        text info_reply "masked"
    }
    return_line {
        text return_line_id PK
        text line_id
        text reason_code
        text condition_code
    }
    evidence {
        text source "order, charge, inspection, history, risk"
        jsonb payload
        bool stale
        bool missing
    }
    decision {
        text decision_id PK "hash, re-commit is a no-op"
        text resolution
        numeric refund_amount
        jsonb lines
        text policy_version FK
        text prompt_version
        text model_version
        text decided_by "system or human"
    }
    human_review {
        text review_id PK
        text reviewer_id
        text action "approve, edit, reject, request_info"
    }
    outbox {
        text idempotency_key PK
        smallint step_no "1 to 4, 11+ undo"
        text effect_type
        text status "pending to done"
        int attempts
    }
    review_feedback {
        text pattern_key "claim reason + category:condition"
        bool changed
        text change_kind
    }
    case_profile {
        text profile_text
        vector embedding "512"
        text embed_model
    }
    policy_section {
        text section_id PK
        numeric min_version
        text text_hash
        vector embedding "512"
        text embed_model
    }
    audit_log {
        bigserial seq PK
        text event
        jsonb detail "append-only trigger"
    }
    order_lock {
        text order_id PK
        timestamptz expires_at "lease"
    }
```

Also in Postgres: `webhook_seen` (duplicate webhook dedupe), `settings` (the kill switch), and the LangGraph
checkpoint tables created by the checkpointer. `policy_section` is the only table without a link to a case: it is
rebuilt from `docs/policy.md`.

## 3. Policy RAG data flow

```mermaid
flowchart LR
    md[/"docs/policy.md"/] -->|document.sections():<br/>one chunk per ID'd heading| chunks["~125 sections<br/>ID, title, text, min_version,<br/>cross-references"]
    chunks -->|search_text, hash| sync{"_sync_pgvector"}
    sync -->|unchanged: keep vector<br/>changed or new: embed| emb[[Embedder<br/>OpenAI 512-d, or offline hash]]
    emb --> tbl[(policy_section<br/>vector 512 + HNSW cosine)]
    chunks -->|BM25 in memory| idx[PolicyIndex]

    qn([Reviewer question]) -->|embed| qv[question vector]
    qv -->|nearest by cosine<br/>version filter| tbl
    tbl -->|cosine per section| fuse
    qn -->|BM25 + synonyms| idx -->|keyword score| fuse{"weighted<br/>reciprocal-rank fusion"}
    fuse -->|top 8 + up to 2 referenced| llm[[LLM: answer only from these]]
    llm --> chk{"citations<br/>all among shown sections?"}
    chk -->|yes| ans([Answer + cited sections])
    chk -->|no| nc([Not covered])
```

## 4. What may read or write what

| Data | Written by | Read by | Never |
|---|---|---|---|
| `return_case.claim` (raw customer note) | API at intake | Intake only | Shown to a model other than the intake screen, or to reviewers unmasked |
| `case_file`, `evidence` | Agent workers | Review UI, API | |
| `decision`, `outbox` | Executor (one transaction) | Relay, UI | Updated in place: a new decision is a new row |
| External systems (refund, WMS, store) | **Relay only** (holds `EXTERNAL_WRITE_KEY`) | | Written by workers, the API or the UI |
| `audit_log` | Everything | Ops, reviewers | Updated or deleted (a trigger refuses) |
| `review_feedback`, `case_profile`, `policy_section` | Review UI, executor, scheduler, API | Reviewers, MCP | Read by the decision-making AI |
| `truth/` datasets (labels, personas) | Dataset generator | Eval harness | Loaded by the agent's tools or prompts |
| Customer PII | | | Sent to a model or LLM trace unmasked (`guardrails/pii.py`) |

**Versioning:** each case is pinned to the policy version it started under (`policy_version` on the decision, with
prompt and model versions), so a past decision can always be reproduced and a policy change never rewrites history.
