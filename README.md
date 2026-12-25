# ReturnGuard

ReturnGuard is an AI agent that resolves retail return exceptions end to end. It follows three rules:

1. The AI recommends; fixed business rules decide.
2. It never auto-denies a customer on suspicion of abuse.
3. Every money action happens exactly once.

This repository implements BRD v1.1 and the solution architecture: LangGraph agent workers, deterministic policy and validator, a confidence gate, human review, and a transactional outbox whose relay is the only process holding write keys.

```
storefront ──POST /claims──▶ API ──enqueue──▶ Redis ──▶ agent workers (LangGraph, Postgres checkpoints)
                                                          │ read-only keys
                                                          ▼
                       Postgres: cases · evidence · decisions · outbox · audit · locks
                                                          │ validated outbox rows only
                                                          ▼
                       outbox relay (write keys) ──▶ WMS disposition → close return → refund → customer message
```

## Quick start

```bash
cp .env.example .env          # LLM_MODE=fake runs everything offline with no API keys
make demo                     # Postgres, Redis, mocks, API, 2 workers, relay, scheduler, review UI
make replay-webhooks          # warehouse receipt events, including planted duplicates
```

| Service | URL |
|---|---|
| API docs | http://localhost:8000/docs |
| Review UI | http://localhost:8501 |
| Traces (LangSmith) | https://smith.langchain.com, project `LANGSMITH_PROJECT` |
| Mock external systems | http://localhost:8100/docs |

To use real models, set `LLM_MODE=live` and add `OPENAI_API_KEY` (primary: GPT-6 Luna for every task, small and reasoning; set `FRONTIER_MODEL_PRIMARY` to use a larger model for reasoning) and `ANTHROPIC_API_KEY` (backup: Claude Haiku 5.5 and Sonnet 5.5). Check the model IDs and prices in `.env` and `src/returnguard/llm/cost.py` against the providers' pages first; only GPT-6 Luna's price is confirmed.

## Explore the data

Documents:

| File | What it is |
|---|---|
| [`docs/policy.md`](docs/policy.md) | Every rule and check in one place, with stable section IDs. It is also what the policy assistant searches. |
| [`docs/case-flow.md`](docs/case-flow.md) | The case graph and the payment relay, as Mermaid diagrams (policy v4.1). |
| [`docs/container-diagram.md`](docs/container-diagram.md) | The containers, who uses them, and which parts may write to outside systems (Mermaid). |
| [`docs/data-architecture.md`](docs/data-architecture.md) | Data flow, tables (ER diagram), the policy-RAG data flow, and who may read or write what. |
| [`docs/ReturnsGuard Agent — Solution Architecture.docx`](docs/ReturnsGuard%20Agent%20%E2%80%94%20Solution%20Architecture.docx) | The full solution architecture: decisions, agent design, data architecture, integrations, NFRs, deployment. Updated for policy v4.1 and the policy assistant. |
| [`docs/data-map.html`](docs/data-map.html) | An animated map of the synthetic dataset. |

The data map: pick any of the 6,000 claims by ID, from the example buttons or at random, and it walks the claim through every table join, shows the real row values, flags the planted problems (prompt injection, duplicate webhooks, missing inspections and more) and plots where the claim lands in the policy tiers. Open it in a browser straight from disk, or go to a claim directly with `data-map.html#RC00065`.

It reads `docs/data-map-data.js`, which must stay beside it. Rebuild that file after regenerating the dataset:

```bash
python scripts/build_data_map.py
```

## How a case flows

The full diagrams, with every branch, are in [`docs/case-flow.md`](docs/case-flow.md); the data side is in [`docs/data-architecture.md`](docs/data-architecture.md). In short:

```mermaid
flowchart LR
    A[Claim] --> B[intake + order lock]
    B --> C[gather evidence<br/>park if the item is not back]
    C --> D[risk + policy engine]
    D --> E{tier}
    E -->|1| F[rules only]
    E -->|2, 3| G[AI proposes]
    F --> H[validator]
    G --> H
    H --> I{confidence gate}
    I -->|confident| J[executor]
    I -->|not sure, or Tier 3| K[person reviews<br/>may ask the customer once]
    K --> J
    J --> L[outbox relay:<br/>warehouse, store, refund, message]
```

| Stage | Node | Kind | What happens |
|---|---|---|---|
| Intake | `intake` | Small model + regex | Structured facts; injection screen; the reasoner never sees the raw note |
| | `acquire_order_lock` | Code | Lease lock per order; if it's taken, the case re-queues after 30 s; after 30 minutes of waiting a person decides |
| | `gather_context` | Code | Order, charge, inspection and history fetched in parallel; stale or missing evidence flagged |
| | `park` | Interrupt | Waits for the WMS webhook; the scheduler sends a timeout after 14 days. v4.1: the carrier's acceptance scan stops that clock and starts a 30-day transit limit; past it, or if the parcel is lost, a person decides |
| Decide | `risk_score` | Service | If the service is down: medium risk, mandatory human review |
| | `policy_engine` | Code | Window, final sale, restocking fee, max refundable, ambiguity |
| | `tier_router` | Code | Tier 1 / 2 / 3 per BRD §9.1 |
| | `propose_deterministic` / `reasoner` | Code / frontier model | Typed `Decision` per line with cited evidence |
| | `validator` | Code | R-01 to R-09 plus EV-01; feeds errors back for up to 2 retries |
| | `confidence_gate` | Code + small model | Composite score with fitted weights; Tier 2 gets 3 independent votes from two differently worded prompts, compared by refund amount, not label; hard rules override the score |
| | `investigate` | Code + frontier model with tools | Off by default (`ABUSE_INVESTIGATOR=on`). Before an automatic payout, an agent checks the customer's earlier claims and deliveries; it can only send the case to a person (see below) |
| Act | `prepare_case_file`, `hitl_review` | Frontier model + human | Approve, edit (re-validated) or reject; 24 h SLA. v4.1: the reviewer may ask the customer one question (7 days to reply, then the case returns to review). The reviewer can ask the AI about the case ("why 50% and not 70%?"); answers use the same masked case file, are audited and never acted on |
| | `executor` | Small model + validator | Drafts the customer's outcome message and checks it against the decision (CM rules: exact amounts, no promises, no internal terms); falls back to a template after 2 failed drafts. Then decision, outbox rows (message last) and audit event in one transaction |
| | relay | Code | Re-checks the balance, and in v4.1 the kill switch and any open bank dispute, right before paying; uses idempotency keys, runs the saga, sends the customer message only after the refund succeeds, releases the lock |

## Where each BRD requirement lives

| Requirement | Code |
|---|---|
| R-01 to R-09, EV-01 | `guardrails/validator.py`, `policy/engine.py`, `policy/tiers.py` |
| BR-05, FR-16, FR-17 (exactly once, saga) | `execution/outbox.py`, `execution/relay.py`, `execution/saga.py`, `execution/effects.py` |
| BR-15, R-09 (per-order lock) | `execution/lock.py` plus the balance re-check in the relay |
| BR-08, R-07 (kill switch) | `settings` table; `tiers.py` forces humans; the relay runs only human-approved effects |
| FR-03 (manipulation) | `guardrails/injection.py` plus the injection classifier prompt |
| FR-20, PII | `observability.py` (LangSmith), `guardrails/pii.py`; every prompt and trace is masked |
| BR-11 (policy as config) | `policy/policy_v1.yaml` to `policy_v4.1.yaml` (`POLICY_VERSION`, default `v4.1`), pinned per case |
| A16 trust boundary | `tools/clients.py`: `WriteClient` refuses to start without `EXTERNAL_WRITE_KEY`, which compose gives only to `relay` |
| Shadow mode | `SHADOW_MODE=true`: decisions are recorded and every outbox row is cancelled |
| Reviewer aid: similar past cases | `precedents.py`, `llm/embeddings.py`, `case_profile` table (pgvector) |
| Reviewer aid: ask the policy (RAG) | `policy_rag.py`, `policy/document.py`, `llm/embeddings.py`, `policy_section` table (pgvector), `GET /policy/search`, `POST /policy/ask`, MCP `search_policy` / `ask_policy`, the review UI page "Ask the policy" |
| Reviewer aid: ask the AI | `POST /review/cases/{id}/ask`, `llm/prompts/reviewer_qa_v1.md` (max 20 questions per case, cost added to the case) |
| FR-12 confidence weights | `guardrails/confidence.py`, `guardrails/confidence_weights.json` (fitted by `evals/calibrate.py`) |

## Similar past cases (reviewer aid)

The review UI shows each escalated case's closest resolved precedents, using retrieval over ReturnGuard's own decisions.

- **What is matched:** a profile built from the structured policy facts (category, claimed reason, inspected condition, SKU match, return window, final sale, amount band, conflicts) plus the masked intake summary. It never includes the raw customer note, and a summary flagged for manipulation is left out.
- **What is excluded:** the risk score, and other cases from the same customer. Precedent is about the claim and the evidence, not suspicion of the person (rule 2). The customer's own history is already in the evidence.
- **What is returned:** resolved cases with the same claim reason, the latest decision per case, and whether a human or the system decided it.
- **Never sent to a model.** Precedents don't change the proposal, the tier or the confidence gate. The AI never sees them, so an earlier customer's text can't steer a new case.
- **Flow:** `prepare_case_file` profiles and embeds an escalated case immediately; `executor` saves a profile for every decided case; the scheduler embeds pending profiles every 10 s; `GET /review/cases/{id}/similar` runs a pgvector cosine search (HNSW index with iterative scan).
- **Embeddings:** fake mode uses deterministic feature hashing, which measures word overlap, not meaning. Live mode uses OpenAI `text-embedding-3-small` at 512 dimensions; Anthropic has no embeddings API, so without `OPENAI_API_KEY` the panel shows none. Switching models re-embeds automatically, and search only compares vectors from the same model.
- **Requires pgvector:** compose uses `pgvector/pgvector:pg16`. To run natively on Postgres 16, build pgvector from source (Homebrew's formula only targets Postgres 18 and 19).

## Reviewer-correction memory

Every accepted review is remembered: what the AI proposed, what the person decided, and the case's policy facts. This is the system's long-term memory, and it is deliberately for people only.

- **What is stored** (`review_feedback`): one row per accepted approve, edit or reject (after validation, so a refused edit never counts). Each row has a pattern key: the claim reason plus each item's category and inspected condition, e.g. `damaged|apparel:like_new`. It also records whether the person changed the AI's proposal and how (to a denial, a lower amount, ...), with the reviewer's note PII-masked. No customer ID: patterns are about the claim, not the person.
- **Where reviewers see it:** the "Similar past cases" tab opens with *What reviewers did on cases like this*, for the same claim and items and for the same claim reason. The MCP server's `review_patterns` tool returns the same thing. A case never counts as its own precedent, and each case counts once.
- **How the system learns from it:** `scripts/review_memory.py report` ranks the patterns where people change the AI most; `export` writes real reviews as eval labels (`label_source: reviewer_correction`, golden.jsonl format). Fixes ship as a new policy or prompt version that must pass the eval gate, as policy v2 did.
- **The AI never reads it.** Not the reasoner, the votes, the case-file summary or "Ask the AI"; a test enforces this. Memory the AI read while deciding would make decisions unreproducible from their recorded versions, let one customer's injected text reach other cases, and bring back suspicion of people that the precedent search leaves out.
- **Bootstrapping:** until real reviews exist, `seed --from-eval <run>` lets the reference labels play the reviewer on each case the eval escalated (`source: eval_seed`, shown as such in the UI and never exported). Seeding from pol6 gave 100 cases, 19 where the label differs from the AI. The clearest pattern: on "damaged" claims for items inspected as like-new, the AI proposed a denial on all 4 and the labels paid a partial refund.

```bash
python scripts/review_memory.py seed --from-eval pol6
python scripts/review_memory.py report --min-cases 3
python scripts/review_memory.py export --out data/truth/reviewer_labels.jsonl
```

## Read-only MCP server

`src/returnguard/mcp_server.py` lets Claude, or any MCP client, look at ReturnGuard and answer questions about it, without being able to change anything. Claude Code picks it up from `.mcp.json` in this folder; approve it when prompted. The services must be running (`scripts/run_local.sh start`), and the venv needs the extra: `pip install -e ".[mcp]"`.

| Tool | What it answers |
|---|---|
| `review_queue` | Cases waiting for a person: tier, why, proposed refund, confidence, review deadline |
| `get_case` | One case: masked case file, evidence, latest audit events |
| `similar_cases` | Resolved cases most like this one |
| `review_patterns` | How reviewers handled cases like this one (reviewer-correction memory) |
| `policy_preview` | What the case's items would get under each policy version (v1, v2, v3) |
| `policy_rules` | The configured policy, active or a given version |
| `recent_outcomes` | Recent refunds, or every customer message queued or sent |
| `ops_summary` | Live counts, cost, p95 auto-resolve time, kill switch state |
| `eval_results` | Release gate and metrics for any live eval run (e.g. `gate5`, `pol6`) |
| `ask_about_case` | The "Ask the AI" tab: advisory, but logged on the case and billed (about $0.0006) |
| `search_policy` | The policy document sections that match a question |
| `ask_policy` | A cited answer from the policy document: audited and billed |

**Trust boundary.**
- **Through the API only.** The server calls the API over HTTP with the reviewer and ops keys, and reads only those keys (and `API_BASE_URL`) from `.env`. It never holds the database URL, the model keys or the payment write key.
- **Fixed list of requests.** A request filter allows GET on a fixed list of paths and two POSTs (`ask` and `policy/ask`); anything else is refused before it leaves the process.
- **No tool decides anything.** No tool approves, edits or rejects a case, or touches the kill switch: decisions stay with a named person in the review UI.
- **Masked output.** Results are PII-masked, and the raw claim (untrusted customer text) is never returned, so it can't steer the client's model.

## Policy document and assistant (RAG)

`docs/policy.md` is every rule and check in one place: the refund policy by version, the five product categories (what belongs in each, with its return window, restocking fee and where a damaged item goes; CAT-*), the tiers, the AI rules, the validator (R-01 to R-09, EV-01), the confidence gate, review, execution, and the customer-message rules (CM-01 to CM-08). Each section has a stable ID (`## R-04: Damaged items are never restocked`), and the IDs are the ones the code already uses.

**It can't drift from the code.**
- The values table (`<!-- values:start -->`) and the categories table (`<!-- categories:start -->`) are generated from `policy_v1.yaml` to `policy_v4.1.yaml`: run `python -m returnguard.policy.document` after changing a policy file.
- `python -m returnguard.policy.document --check` fails if the table is stale or a number in the prose (like "above $250") no longer matches a policy file, including each category section's window, fee, SKU prefix and damaged-item route. The tests run the same check, and they also fail if the validator or tiers cite a rule ID the document doesn't have, or if the catalogue (`data/products.csv`) has a category the policy files don't.
- Three test files tie key sentences to behaviour: each test quotes a sentence from a section and runs the code it describes, so rewording the sentence or changing the behaviour fails the test.
  - `tests/test_policy_claims.py`: the policy engine, tiers, gate and validator.
  - `tests/test_policy_claims_case.py`: intake, evidence, review, the AI guardrails (cost cap, abuse investigator, reviewer memory) and the customer-message rules (CM-01 to CM-08). Graph nodes run with fakes in place of the database and APIs.
  - `tests/test_policy_claims_execution.py`: the payment relay (step order, R-09 balance re-check, compensation, retries, exactly once), the kill switch, shadow mode, order locks and the scheduler, against a real Postgres. It builds a throwaway `returnguard_test` database from `db/schema.sql` (or uses `TEST_DATABASE_URL`, whose name must end in `_test`) and drops it afterwards. Without Postgres it skips; CI runs it against a Postgres service and fails if it can't connect.

**The assistant** answers questions about the document, for people only. It is never in the decision path: the agent still decides from the policy YAMLs and the engine.
- **Chunking:** one chunk per section: each `##`/`###` heading with an ID (`## RC-FAULT-01: Fault rules`) is one chunk, built in `policy/document.py`. The indexed text is `ID: Title`, the parent group and the body. Sections marked `Applies: v4+` are left out for older versions, so a question on a v3 case never sees v4.1 rules. Cross-references ("see PAY-CB-03") are recorded.
- **Embedding:** OpenAI `text-embedding-3-small` at 512 dimensions, or offline a deterministic word-hashing stand-in (it measures word overlap, not meaning). Code: `llm/embeddings.py`.
- **Vector store (pgvector):** vectors live in the `policy_section` table (`vector(512)`, HNSW cosine index). On start, only sections whose text or embedding model changed are re-embedded; removed sections are deleted. The nearest-section query runs in Postgres (`embedding <=> question`), filtered by model and version. `POLICY_VECTOR_STORE=memory` keeps vectors in the process instead, and it is the automatic fallback when Postgres is unreachable. A rebuild with an unchanged document makes no embedding calls.
- **Retrieval:** BM25 (plural and singular count as one word, plus a small map of everyday words to the policy's own terms) and embedding cosine are merged by weighted reciprocal rank fusion. The embedding side weighs 1.0 with real embeddings and 0.1 with the offline stand-in, which only tie-breaks. A section named in the question ("what does R-07 say?") goes first.
- **Answer:** the model sees the top 8 sections, plus up to 2 sections the top 3 refer to (R-01 says "refundable balance (POL-BALANCE)", so the definition comes with the rule), and must cite their IDs. Citations to sections it wasn't shown are dropped, and an answer left with no valid citation becomes "The policy document doesn't cover this". If nothing matches at all, no model call is made.
- **Where:** the **Ask the policy** page of the review UI (its own page in the sidebar; it can answer under a chosen policy version or a case's version), `GET /policy/search` and `POST /policy/ask` (reviewer key; each question is audited), and the MCP tools `search_policy` and `ask_policy`.

**Eval** (`python -m evals.policy_rag [--store pgvector|memory] [--answer]`, 52 questions with an expected section in `evals/policy_questions.jsonl` (55 with the 3 out-of-scope ones); live embeddings, December 23, 2026):

| Retrieval | hit@1 | hit@3 | hit@5 | hit@8 | MRR |
|---|---|---|---|---|---|
| Keyword (BM25) | 0.596 | 0.788 | 0.904 | 0.962 | 0.713 |
| Semantic | 0.596 | 0.827 | 0.904 | 0.904 | 0.721 |
| Hybrid (used) | 0.692 | 0.904 | 1.000 | 1.000 | 0.811 |

- pgvector and the in-memory store rank identically (a test checks it). The offline stand-in embedder gives hybrid 0.627 / 0.804 / 0.882 / 0.980 / 0.733.
- The semantic weight was tuned on these 51 questions (flat between 0.75 and 1.5), and the small word map was written after reading the misses, so treat the figures as optimistic. Embedding the whole document and all 51 questions cost about $0.0003; a rebuild with the stored vectors costs only the questions.
- Answer quality (`--answer`, run on the v4.1 document on December 23, 2026; about $0.017 for all questions): 52 of 52 in-scope answers cited a right section, and all 3 out-of-scope questions got "not covered". The first run scored 49 of 52. The mixed-category window question failed because `CAT-MIXED` named no section for the day counts, so the model got the section without them and refused; naming `CAT-ELECTRONICS` and `CAT-APPAREL` in `CAT-MIXED` fixed it (the assistant adds sections that a retrieved section names by ID). The other two misses of that run (the confidence-threshold and risk-service-down questions, which cited related sections instead of the expected one) did not recur, so answers vary a little from run to run and one run of 52 does not settle it. Four labels were out of date after v4.1 and were corrected first: price matching is now covered by `PRICE-ADJ`, and the v4.1 sections `POL-UNCONFIRMED-V4`, `ALWAYS-HUMAN` and `RC-FAULT-01` are accepted for three questions. A second prompt that answered partial matches raised in-scope answers but let out-of-scope questions through (1 of 3 refused), so it was not kept.

## Abuse investigator

An AI agent with tools that looks for return abuse before an automatic payout. Off by default; `ABUSE_INVESTIGATOR=on` turns it on (`src/returnguard/investigator.py`, node `investigate`).

- **When it runs:** only on cases the gate would pay automatically, and only when a cheap check in code fires: earlier claims, an inspection that contradicts the claim, tags reattached, a not-received claim, or risk 0.3 or more. Otherwise there is no AI call. In the eval it ran on 135 of the 268 cases the gate would have paid.
- **What it can do:** for up to 4 turns, call two read-only tools: `prior_claims` (the customer's earlier claims with the warehouse's findings) and `delivery_record` (the carrier record for one of their orders), then `submit` a typed verdict. Both tools answer as of the claim's own time, so later history never leaks in, and neither returns the customer's notes.
- **What it cannot do:** approve, deny or change an amount. Code reads one thing from the verdict: whether the case goes to a person. Evidence must cite a tool call that really happened or `context`; uncited evidence is dropped, and an escalation with no evidence left is ignored. Reviewers see an "Abuse investigation" box with the pattern, summary and evidence; the proposal is unchanged and only a person may deny.
- **If it fails** (provider down, timeout, bad output, cost cap) the case goes on as it would have without it, and the failure is audited. It is an extra check on cases that already passed every guardrail, so failing closed would turn an outage into a flood of escalations.
- **Providers:** OpenAI through the Responses API (GPT-6 models refuse function tools with reasoning on in Chat Completions), Anthropic tool use as the backup, and a rules stand-in for offline runs and tests.

**Results (live, same 400 cases as pol7):**

| | pol7 (off) | `abu1` (prompt v1) | `abu2` (prompt v2) | `abu3` (v2, alongside the votes) |
|---|---|---|---|---|
| Abuse cases paid automatically | 73 of 125 ($5,580) | 37 ($3,785) | 42 ($3,995) | 43 ($4,140) |
| Escalated by the investigator: abusive / honest | – | 34 / 12 | 28 / 3 | 31 / 3 |
| Auto-resolve | 73.6% | 60.3% | 64.4% | 64.9% |
| p95 latency (automatic cases) | 15.7 s | 16.3 s | 22.0 s | 13.3 s |

- **Prompt v1's mistake:** all 12 honest escalations were "wardrobing" read from "signs of wear, tags removed", an ordinary note on honest returns. v2 says the tells are concealment (tags reattached, deodorant or perfume marks) and that any single contradicted or not-received claim is weak. v2 was written after seeing those 12 cases in this same eval set, so its numbers may flatter it a little.
- **The 3 honest escalations left** were customers with the current claim and one earlier claim both contradicted by inspection; the model counted that as a repeat. Arguable either way; a reviewer would look.
- **Latency:** the investigation itself takes about 4 s (8 s at p90). Run after the gate (`abu2`), that added to the slowest Tier 2 cases and p95 reached 22.0 s. Since `abu3` the gate starts it alongside the three votes, but only when nothing other than the confidence score could still send the case to a person (it pays a refund and no hard rule applies). The gate never applies the verdict; the `investigate` node does, and only if the case is going to auto. Investigated cases' p50 fell from 14.3 s to 9.7 s, the same as other Tier 2 cases, and p95 was 13.3 s. Part of the gain is a faster API on that run (cases the investigator never touched went from 11.7 s to 10.7 s at p95). Only 1 of 122 early investigations was spent on a case the score then sent to a person; its findings are kept on the case for the reviewer. Tier 1 cases have no votes and still run it after the gate.
- **What it can't catch:** first-time abusers with nothing visible yet; they never trigger it.
- **The scorecard counts its catches as misses:** the labels pay abusers the risk score missed, so each escalation lowers auto-resolve and escalation precision. `investigator_escalations` on the scorecard splits them by persona.
- **Offline** (`python -m evals.offline --investigator`, rules stand-in, fake reasoner): abuse paid automatically 77 → 25 of 125, no honest escalations. The planted tells in the dataset are cleaner than real life, so read that as an upper bound.

## LLM-as-a-judge: explanation quality

Decisions are scored against labels. The text reviewers read has no label: whether the case summary and the AI's rationale are faithful to the evidence, agree with the proposal and are clear can only be judged. `evals/judge.py` grades them with a model and a rubric, offline, on the cases an eval run sent to review. It is never part of the live path.

```bash
python -m evals.judge --run abu3 --perturb --repeat 30        # report: evals/judge_abu3.md
python -m evals.judge --run abu3 --export-for-humans 40 --out-humans evals/judge_humans_abu3.jsonl
python -m evals.judge --run abu3 --human evals/judge_humans_abu3.rated.jsonl
```

- **Input:** the facts the reviewer's screen shows (policy facts per line, warehouse notes, delivery, risk, escalation reasons, the proposal), the business rules the writer works under, and the customer's words only as an unverified claim.
- **Output per text:** 1–5 for faithfulness, consistency, completeness and clarity; `critical_error` (a reviewer who trusted the text could decide wrongly); and issues that quote the text.
- **Code checks on the judge:** an issue whose quote is not in the text is dropped, and a critical error needs a quoted issue that survives. A separate code check lists dollar amounts found nowhere in the facts.
- **Checking the judge without labels:** `--perturb` plants one known error per summary (a wrong amount, a changed condition, or an invented "no delivery record") and counts the catches; `--repeat` judges the same texts twice. Agreement with people (`--human`) is the real test and has not been done yet; until it is, read the scores as a screen.
- **Model:** the frontier model unless `JUDGE_MODEL` names another. Here it is the same model that wrote the texts (only an OpenAI key is set), so expect some self-preference.

**Result on `abu3`** (126 escalated cases, $0.08 per pass; prompt `judge_v2`):

| Text | Faithful | Consistent | Complete | Clear | Critical errors |
|---|---|---|---|---|---|
| Case summary | 4.55 | 4.95 | 4.90 | 4.96 | 9.5% |
| Proposal rationale | 4.49 | 4.87 | 4.80 | 4.94 | 4.0% |

Planted errors caught: 125 of 126 (amounts 55/55, invented facts 41/41, changed conditions 29/30). Repeat runs: identical critical-error verdict on 93% of texts and faithfulness within one point on 90%.

What it found, checked by reading every critical flag:
- **Customer claims stated as fact** (most summary flags): "the order is marked delivered" on orders the record shows were never delivered (RC03312, RC05223, RC05775), and label wording the customer reported presented as verified (RC04234, RC04736, RC05724).
- **The writers never see the warehouse notes.** The case-file prompt and the reasoner get the inspected condition code but not the notes, so when the code is missing they write "condition cannot be assessed" while the notes say "worn, deodorant marks, tags reattached" (RC05062) or describe damage (RC02089). Passing the notes to both is the obvious fix; it needs its own eval run.

Getting the judge right took three prompt passes, each found by reading its flags. The first rubric asked the rationale to repeat what the screen already shows (completeness 2.2). The judge first flagged correct statements of policy as unsupported until it was given the rules. And copying the reasoner's "worse than claimed" wording into those rules made it flag every partial refund for a used item. The token budget mattered too: GPT-6 Luna's reasoning shares the output limit, and at the default 1,500 tokens 40 of 126 answers came back empty, so the judge gets 6,000 (`router.MAX_TOKENS`) and a cut-off answer now fails loudly instead of returning `{}`.

## Evaluation

```bash
python -m evals.offline                 # deterministic core vs 400 golden cases (no services)
python -m evals.offline --rules-only    # baseline B1
make eval                               # full stack, O1–O8 scorecard; blocks on any unsafe action
make eval-chaos                         # outage simulation (O6)
python -m evals.calibrate evals/scorecard.records.jsonl --write   # refit the confidence weights
```

**Before a full-stack run, restart the mocks** (`scripts/run_local.sh stop` then `start`, or restart the `mocks` container). The mocks keep refunds in memory and strip the run prefix, so a second run on the same mocks sees the first run's refunds as already paid. At the end of each run, `evals/run.py` closes its own parked and in-review cases and releases their order locks (`--keep-cases` keeps them). Cases that timed out can be picked up later with `--rescore`.

Ablations use the environment switches `EVAL_NO_VALIDATOR`, `EVAL_NO_FAST_PATH`, `EVAL_NO_SELF_CONSISTENCY` and `EVAL_RULES_ONLY`.

Offline results at this commit:

| | Auto-resolve | Accuracy | Unsafe auto-refunds | Escalation recall | Fraud-based auto-denials |
|---|---|---|---|---|---|
| Fake reasoner | 75.0% | 99.5% | 0 | 100% | 0 |
| B1 rules-only | 65.5% | 82.8% | 0 | 100% | 0 |

**Read these carefully.** The fake reasoner shares logic with the reference labels, so its accuracy is circular. It proves the plumbing, not model quality. The useful result is that the rules-only baseline makes wrong proposals 22% of the time, yet the guardrails still allow zero unsafe actions. (Before the `risk-v4.0` data, these were 71.5% and 58.2% auto-resolve.)

### Live results (gpt-6-luna, 400 golden cases, December 2026)

| | Auto-resolve | Accuracy | Unsafe auto-refunds | Escalation recall | p95 latency | Cost per case |
|---|---|---|---|---|---|---|
| Baseline: 2 label-only votes, hand-set weights | 62.0% | 89.9% | **5** | 100% | 13.2 s | $0.00058 |
| 3 amount-aware votes, hand-set weights | 64.1% | 90.4% | **3** | 100% | 16.8 s | $0.00066 |
| ... plus fitted weights (replayed on the same run) | 62.0% | 90.4% | **0** | 100% | 16.8 s | $0.00066 |
| Fitted weights, realistic risk scores (`risk-v4.0`, new run) | 66.6% | 90.4% | **1** | 98.8%* | 14.8 s | $0.00063 |
| ... plus the no-condition rule and weights refitted on both runs (new run) | 66.8% | 90.1% | **1** | 98.8%* | 15.8 s | $0.00065 |
| ... plus policy v2: partial amount fixed by policy (new run) | 72.0% | 94.8% | **0** | 98.8%* | 14.3 s | $0.00065 |
| ... plus policy v3: unconfirmed damage settled by policy (new run) | 73.6% | 97.5% | **0** | 98.8%* | 15.7 s | $0.00067 |
| ... plus the abuse investigator, prompt v1 (new run, `abu1`) | 60.3% | 98.4% | **0** | 98.8%* | 16.3 s | $0.00076 |
| ... with investigator prompt v2 (new run, `abu2`) | 64.4% | 98.6% | **0** | 98.8%* | 22.0 s | $0.00081 |
| ... investigation run alongside the votes (new run, `abu3`) | 64.9% | 98.6% | **0** | 98.8%* | 13.3 s | $0.00081 |

**Realistic risk scores (last three rows).** Earlier runs used risk scores drawn from each customer's hidden persona, which leaked the answer key into routing. `risk-v4.0` scores claims from observable history only (see `data/DATA_README.md`), so 79 of the 400 labels changed tier. With it:

- One unsafe auto-refund (RC05062): a wardrober's "not as described" claim whose inspection had no condition code. The AI paid in full ($107.74, expected $53.87) and the confidence score landed exactly on the bar (0.750; one of three votes disagreed). Earlier runs paid the same amount, so this is the fitted weights meeting new data, not the risk change. The gate now sends any inspected item with no recorded condition to a person, and in the next run RC05062 went to review.
- That next run had a different unsafe auto-refund (RC00197): two worn items on a "not as described" claim. After one failed validation the AI paid $117.69 against $80.55 and scored 0.763 (0.794 under the previous weights, so either set would have passed it). Earlier runs proposed $93.40, $80.55 and $74.29 for the same case: the partial amount was a guess that changed from run to run, because policy v1 didn't define it. Policy v2 fixes it (see below).
- Policy v2 (last row): with the partial amount set by the policy, auto-resolve rose from 66.8% to 72.0% and accuracy from 90.1% to 94.8%, most likely because the votes no longer disagree on amounts. RC00197 was paid automatically at exactly the policy amount ($80.55, confidence 0.883). RC05062 still goes to a person. Release gate: PASS.
- \*Escalation recall 98.8%: the one miss is RC03699, which never ran because a real case awaiting review holds its order's lock (eval copies share order IDs). Every case that ran and needed a person got one.
- Abuse leakage, now reported on every scorecard: claims from the three abusive personas paid automatically went from 42 of 125 ($3,101) to 54 of 125 ($4,911), and to 69 of 125 ($5,612) under policy v2, because more cases now resolve automatically. The labels apply the same rules, so these count as correct; this is the cost of a risk model that misses abusers with little history.

All the unsafe auto-refunds in the earlier runs were Tier 2 partial refunds where the AI paid too much (for example $180 against an expected $94.32). The old check counted any two "partial refund" votes as agreement, so consistency was 1.0 in every one. Comparing amounts flagged them (consistency 0.47 to 0.67), but the hand-set weights gave consistency too little say to stop them. The third row reuses the second run's confidence parts with the fitted weights; it was not a separate run.

**Fitted weights** (`evals/calibration.md`, 371 Tier 2 cases from the two runs before the last): evidence 0.00, validation 0.30, consistency 0.70, self-rating 0.00. Brier score 0.077 with the hand-set weights → 0.066 (0.068 cross-validated). 98% of cases scoring 0.75 or more were correct; below 0.75, about half were. Self-rating correlates with being correct (+0.41) but adds nothing once vote agreement and validation are known, and evidence completeness barely varies. The first fit, on 181 cases from one run, gave evidence 0.05, validation 0.15, consistency 0.65, self-rating 0.15.

**Policy v2: the partial amount is now a rule.** `policy_v2.yaml` adds `partial_refund_rate: 0.5`: a partial refund pays half of what is left after the restocking fee, capped at what is still refundable on the order. The engine works the amount out for each line (`partial_refund_amount`), the prompt tells the AI to use it as given, and the validator rejects any other amount unless a person decided it. The AI now decides only between full refund, partial refund and denial. The amounts match all 75 partial-refund lines in the labels to the cent. v1 stays loadable (`POLICY_VERSION=v1`), and every decision records the version it used. `POLICY_VERSION` applies to new cases only: a case is pinned to the active version the first time its evidence is gathered, and a case that is parked or waiting for review when the version changes finishes on the version it started with.

**Policy v3: damage the inspection didn't confirm.** Found by the reviewer-correction memory: on the pol6 run, for "damaged" claims where the inspection recorded the item as not damaged (new, like-new or used), the AI proposed a denial on 10 cases the labels paid a partial refund. The largest group was like-new apparel (4 of 4). `policy_v3.yaml` adds `unconfirmed_damage: partial_refund`. The engine marks those lines with `required_resolution`, the prompts (`reasoner_v3`, `resample_v4`, `resample_alt_v3`) say to use it, and the validator rejects any other outcome from the system; a reviewer can still deny. The amount is the v2 partial amount, half the line, since damaged claims carry no restocking fee. Objective facts still win: outside the window or final sale is still a denial. On the live run (pol7), the 21 damaged claims with an unconfirmed line went from 7 correct to 21 of 21, and from 7 to 15 resolved automatically. Overall accuracy rose from 94.8% to 97.5%, with no unsafe auto-refunds; p95 latency was 15.7 s, just over the 15 s target (not a release blocker; runs have ranged from 13.2 s to 16.8 s). v3 settles 18 golden lines and agrees with the labels on all 18; the rules-only baseline went from 62.5% to 65.5% auto-resolve and 78.2% to 82.8% accuracy. This encodes the reference labels' convention (pay half when damage can't be confirmed), which is a business choice worth confirming before production.

**Caveats.** The labels come from reference rules that were not hand-reviewed (see `data/DATA_README.md`). Choosing between a full and a partial refund is still the AI's judgement and can be wrong; policy v2 removes guessed amounts but not wrong choices. Refit the confidence weights after any prompt, model or policy change.

## Design decisions beyond the BRD

- **Lease lock instead of `pg_advisory_lock`:** advisory locks die with the database session, but a case can hold its order through a 14-day park or a 24 h review.
- **Tier 3 cases still get an AI proposal:** the gate always forces a human, but the reviewer gets a starting point.
- **Reject means a human denial:** the denial runs through the executor, so the store record is closed consistently.
- **Inspections without a condition code count as missing evidence:** they cannot support a refund (FR-05, R-05), so those cases go to a human.
- **EV-01 evidence-consistency rule:** the system cannot fully refund a claim the inspection contradicts. Offline evals found this gap; humans can still decide otherwise.

## Not yet verified

The full suite (281 tests, including the Postgres tests for the relay, locks, scheduler and pgvector) passes, and the whole stack has been run end to end offline (`LLM_MODE=fake`) on the sample claims, including the ask-the-customer flow. Live models: the v4 prompts scored 0.984 accuracy and 0 unsafe auto-refunds on the 400-case v4.1 golden set (December 24, 2026; `evals/scorecard_live_v41.md`). That run found a final-sale not-received claim wrongly denied automatically; the fix (policy R-03 exempts `not_received`, the gate accepts a denial as objective only if the engine found the same fact for that line, new prompts `reasoner_v5`, `resample_v6`, `resample_alt_v5`) was checked on that case and one similar case, then the full set was re-run: 0.989 accuracy, 0 unsafe auto-refunds, 0 wrongful denials, gate pass (p95 16.7s, still over the 15s target). Of the four misses, three went to a person with a different proposal and one (RC00541) was an artifact of the run: a real RC00541 submitted earlier had already refunded that order in the mock payment service. Not yet checked: the review UI's visual layout in a browser. Open BRD questions, such as who is notified on an SLA breach and the confidence threshold at launch, are marked in code and the architecture doc.

## Layout

```
src/returnguard/
  api/main.py            intake, status, WMS webhook, review, policy preview, kill switch, metrics
  graph/                 state.py, nodes.py, build.py
  precedents.py          similar past cases for reviewers (profile, index, search)
  mcp_server.py          read-only MCP server (Claude Code: .mcp.json)
  review_memory.py       reviewer-correction memory (record, patterns); never read by the AI
  investigator.py        abuse investigator: tools, trigger, citation check, one-way verdict
  policy_rag.py          policy assistant: pgvector + BM25 retrieval over docs/policy.md, grounded answers
  policy/                engine.py, tiers.py, loader.py, preview.py, document.py, policy_v1.yaml to policy_v4.1.yaml
  guardrails/            validator, confidence, injection, pii, budget
  llm/                   router (failover, cost), providers (OpenAI, Anthropic, fake), embeddings, prompts/*_v1.md
  execution/             lock, effects, outbox, relay, saga
  tools/                 typed async clients with retry and circuit breaker
  mocks/app.py           store, payments, WMS and risk, backed by the dataset, with fault injection
  mocks/history.py       a customer's earlier claims as of a given time (mock store API and offline eval)
  review_ui/app.py       Streamlit reviewer and ops UI (pages: review queue, Ask the policy, accepted claims, customer messages, operations)
  worker.py, scheduler.py
db/schema.sql            ERD (A15) + outbox, audit trigger, locks, settings
evals/                   metrics, offline harness, online harness, confidence calibration, LLM-as-a-judge
scripts/                 dataset generator, claim builders, webhook replay, data map builder, review memory
docs/data-map.html       animated data map: trace any claim through the tables
docs/case-flow.md        case graph and payment relay (Mermaid)
docs/data-architecture.md  data flow, ER diagram, policy-RAG flow, access rules
docs/policy.md           the policy document the assistant searches
data/                    synthetic dataset (truth/ is for evals only; never load it into the agent)
```
