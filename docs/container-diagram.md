# ReturnGuard: containers

The platform as deployed by `make demo` (Docker Compose): who uses it, what runs, what holds state, and which
parts may write to outside systems. This replaces the container picture in the Solution Architecture document.

**Agents only propose; the outbox relay alone can move money.**

```mermaid
flowchart TB
    cust(["Customer / storefront"])
    rev(["Returns specialist"])
    ops(["Ops / AI engineer"])
    ai(["Claude Code or another assistant<br/>(read-only)"])

    subgraph plat["ReturnGuard platform: one Docker Compose stack"]
        direction TB
        api["<b>Intake API</b> (FastAPI)<br/>claims, status, WMS webhooks<br/>review and policy routes<br/>schema + HMAC checks"]
        ui["<b>Review UI</b> (Streamlit)<br/>review queue, one case per screen<br/>Ask the policy, accepted and rejected claims<br/>customer messages, operations, kill switch"]
        mcp["<b>MCP server</b> (run on demand)<br/>read-only tools<br/>search_policy, ask_policy, review_queue, ..."]
        redis[("<b>Redis</b><br/>job queue (arq)<br/>policy cache, rate limits<br/>kill-switch mirror")]
        workers["<b>Agent workers</b> x2 (LangGraph)<br/>18-node case graph, validator, confidence gate<br/>read-only keys, checkpoints"]
        sched["<b>Scheduler</b><br/>park timeouts, transit limit<br/>customer reply timeout<br/>precedent indexing"]
        pg[("<b>Postgres + pgvector</b><br/>cases, evidence, decisions, reviews<br/>outbox, append-only audit, order locks<br/>policy versions, checkpoints<br/>case_profile and policy_section vectors")]
        relay["<b>Outbox relay</b><br/>only holder of the write keys<br/>re-checks balance, kill switch, disputes<br/>idempotency keys, saga"]
        policy[/"<b>Policy</b><br/>policy_v1 to v4.1.yaml (rules)<br/>docs/policy.md (assistant)"/]
    end

    subgraph extsys["External systems (mocked in v1 by the mocks container)"]
        direction LR
        store["Store platform<br/>read: workers<br/>close, credit, notify: relay"]
        pay["Payments<br/>read: workers<br/>refund: relay"]
        wms["Warehouse (WMS)<br/>read and webhooks<br/>disposition: relay"]
        risk["Risk service<br/>score and reasons<br/>if down: human review"]
    end

    subgraph svc["Outside services"]
        direction LR
        llm["LLM providers<br/>OpenAI primary, Anthropic backup<br/>PII-masked prompts<br/>embeddings: OpenAI"]
        obs["LangSmith<br/>PII-masked traces, optional"]
    end

    cust -->|POST /claims| api
    wms -.->|receipt, carrier scan, lost| api
    rev --> ui
    ops --> ui
    ai --> mcp
    ui -->|reviewer key| api
    mcp -->|reviewer key, GET and ask only| api
    api -->|enqueue| redis
    redis --> workers
    api <--> pg
    ui -->|decisions, replies| api
    workers -->|state + outbox rows,<br/>one transaction| pg
    sched --> pg
    sched --> redis
    policy -->|rules, pinned per case| workers
    policy -->|chunked and embedded| pg
    pg -->|validated outbox rows only| relay
    workers -->|read-only| store & pay & wms & risk
    relay ==>|writes| store & pay & wms
    workers <-->|typed clients:<br/>retry, timeout, breaker| llm
    api <-->|policy answers, embeddings| llm
    workers -.->|traces| obs

    classDef actor fill:#fff,stroke:#8a96a3,color:#1d2b3a
    classDef code fill:#e3f0ff,stroke:#2f6fb5,color:#0b2a6f
    classDef data fill:#e6f6ef,stroke:#2e9d6a,color:#16603f
    classDef write fill:#fff0d9,stroke:#d98a00,color:#6b4300,stroke-width:3px
    classDef ext fill:#f3f4f6,stroke:#9aa5b1,color:#33414f
    class cust,rev,ops,ai actor
    class api,ui,mcp,workers,sched code
    class redis,pg,policy data
    class relay write
    class store,pay,wms,risk,llm,obs ext
```

**Reading it**
- **Read and write are split.** Workers, the API and the UI never write to the store, payments or warehouse. Only the relay holds `EXTERNAL_WRITE_KEY` (the thick arrow). Everything else reaches those systems read-only.
- **Postgres is the single system of record.** The decision and its outbox rows commit together, so a refund is never lost or sent twice. Redis holds only what can be rebuilt (the queue, the policy cache, rate limits, a mirror of the kill switch).
- **Two reasons to use pgvector:** similar past cases for reviewers (`case_profile`) and the policy assistant (`policy_section`). Neither feeds a decision.
- **Scheduler:** wakes parked cases that time out (14 days, or the 30-day transit limit after the carrier's scan), expires unanswered customer questions (7 days), and embeds new case profiles.
- **The MCP server is read-only.** It can search the policy and read cases, but cannot approve, edit, reject or change the kill switch.
- **Production:** the same images run on a managed container platform. The mocks are replaced by the real APIs, Postgres and Redis become managed services, and the Review UI sits behind company sign-in.
