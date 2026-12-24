-- ReturnGuard operational schema (Postgres). Mirrors the BRD ERD (A15) plus
-- lock leases, webhook dedupe, settings (kill switch), the similar-cases index
-- (case_profile, pgvector) and LangGraph checkpoint tables (checkpoints,
-- checkpoint_writes, checkpoint_blobs, checkpoint_migrations: created by the
-- checkpointer's setup() at first start, not here).
-- Eval runs write here too, with case IDs prefixed '<run>__'; the API hides them.

CREATE TABLE IF NOT EXISTS policy_version (
    policy_version  text PRIMARY KEY,
    rules           jsonb NOT NULL,
    effective_from  timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS return_case (
    case_id               text PRIMARY KEY,
    order_id              text NOT NULL,
    customer_id           text NOT NULL,
    status                text NOT NULL DEFAULT 'received',
        -- received        accepted by POST /claims, queued for a worker (also set again when another
        --                 case holds the order lock and this one is requeued)
        -- processing      the graph is running
        -- parked          waiting for the warehouse "item received" webhook (times out after 14 days)
        -- awaiting_customer a reviewer asked the customer for more information (v4.1: once, 7 days to reply)
        -- awaiting_review waiting for a person (also where a compensated execution failure lands)
        -- executing       decision committed; the relay is working through its outbox rows
        -- resolved        every outbox step finished; order lock released
        -- closed          administratively closed without a decision (evals/run.py cleanup)
        -- failed          reserved terminal state; nothing sets it today
    tier                  smallint,                -- 1 rules only | 2 AI if confident | 3 always a person
    composite_confidence  numeric(4,3),            -- calibrated score; weights in guardrails/confidence_weights.json
    cost_usd              numeric(10,5) NOT NULL DEFAULT 0,  -- all AI spend, including reviewer questions
    claim                 jsonb NOT NULL,          -- raw claim as submitted (untrusted; never shown to a model)
    escalation_reason     text,                    -- '; '-joined machine reasons a person must decide
    case_file             jsonb,                   -- reviewer view: masked summary, proposal, policy facts, risk,
                                                   -- confidence + parts, escalation reasons, intake facts
    created_at            timestamptz NOT NULL DEFAULT now(),
    updated_at            timestamptz NOT NULL DEFAULT now(),
    parked_at             timestamptz,
    resolved_at           timestamptz
);
-- Policy v4.1 (TRANSIT-LIMIT, REV-ACTIONS): the carrier's acceptance scan stops the 14-day clock and starts the 30-day
-- transit limit; a reviewer may ask the customer for more information once, and the customer has 7 days to reply.
ALTER TABLE return_case ADD COLUMN IF NOT EXISTS carrier_accepted_at timestamptz;
ALTER TABLE return_case ADD COLUMN IF NOT EXISTS info_requested_at   timestamptz;
ALTER TABLE return_case ADD COLUMN IF NOT EXISTS info_question       text;
ALTER TABLE return_case ADD COLUMN IF NOT EXISTS info_reply          text;
CREATE INDEX IF NOT EXISTS return_case_status_idx ON return_case (status);
CREATE INDEX IF NOT EXISTS return_case_order_idx ON return_case (order_id);

CREATE TABLE IF NOT EXISTS return_line (
    return_line_id  text PRIMARY KEY,
    case_id         text NOT NULL REFERENCES return_case(case_id),
    line_id         text NOT NULL,
    qty             int NOT NULL,
    reason_code     text,
    condition_code  text
);

CREATE TABLE IF NOT EXISTS evidence (
    evidence_id  text PRIMARY KEY,
    case_id      text NOT NULL REFERENCES return_case(case_id),
    source       text NOT NULL,      -- order | charge | inspection | history | policy | risk
    payload      jsonb,
    stale        boolean NOT NULL DEFAULT false,
    missing      boolean NOT NULL DEFAULT false,
    fetched_at   timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS evidence_case_idx ON evidence (case_id);

-- A case can have several decisions (an AI proposal, then a reviewer's edit); the newest one counts.
CREATE TABLE IF NOT EXISTS decision (
    decision_id     text PRIMARY KEY,    -- hash of case, decider and decision: re-committing is a no-op
    case_id         text NOT NULL REFERENCES return_case(case_id),
    resolution      text NOT NULL,
    refund_amount   numeric(12,2) NOT NULL,
    lines           jsonb NOT NULL,      -- per-line resolution, amount, disposition, evidence ids
    rationale       text,
    denial_reason_code text,
    policy_version  text REFERENCES policy_version(policy_version),
    prompt_version  text,
    model_version   text,
    decided_by      text NOT NULL,       -- system:tier1 | system:tier2 | human:<reviewer_id>
    created_at      timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS decision_case_idx ON decision (case_id);

CREATE TABLE IF NOT EXISTS human_review (
    review_id    text PRIMARY KEY,
    case_id      text NOT NULL REFERENCES return_case(case_id),
    reviewer_id  text NOT NULL,
    action       text NOT NULL,        -- approve | edit | reject | request_info
    edits        jsonb,
    reviewed_at  timestamptz NOT NULL DEFAULT now()
);

-- Reviewer-correction memory: what a person did with the AI's proposal, once the review was accepted.
-- One row per accepted review (approve, edit or reject), plus rows seeded from eval runs (source
-- 'eval_seed', where the reference label plays the reviewer). Read by reviewers ("on cases like this,
-- reviewers changed the AI 3 of 5 times") and exported as eval labels; NEVER read by the AI, so the
-- live system only learns through a versioned policy or prompt release.
-- pattern_key = claim reason plus the sorted category:condition of each line, e.g.
-- "not_as_described|electronics:used|footwear:new". No customer ID: patterns are about the claim.
-- No FK on case_id, like audit_log: seeds reference eval copies that cleanup may close.
CREATE TABLE IF NOT EXISTS review_feedback (
    feedback_id     text PRIMARY KEY,      -- the human_review ID, or eval:<run>:<case_id> for seeds
    case_id         text NOT NULL,
    source          text NOT NULL,         -- review | post_execution_review | eval_seed
    reviewer_id     text NOT NULL,
    action          text NOT NULL,         -- approve | edit | reject | request_info
    changed         boolean NOT NULL,      -- the person's decision differs from the AI's proposal
    change_kind     text NOT NULL,         -- none | to_deny | from_deny | resolution | amount_down | amount_up | no_proposal
    claim_reason    text NOT NULL,
    pattern_key     text NOT NULL,
    facts           jsonb NOT NULL,        -- tier, amount band, per line: category, condition, window, final sale
    ai_proposal     jsonb,                 -- {resolution, total_refund, lines}; null if the AI made none
    human_decision  jsonb NOT NULL,        -- same shape
    note            text,                  -- the reviewer's note, PII-masked
    policy_version  text,
    prompt_version  text,
    model_version   text,
    created_at      timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS review_feedback_pattern_idx ON review_feedback (pattern_key);
CREATE INDEX IF NOT EXISTS review_feedback_reason_idx ON review_feedback (claim_reason);

-- Transactional outbox: written in the same transaction as the decision.
-- Only the relay (holder of the write keys) moves rows out of 'pending'. A row runs only when every
-- earlier step of the same decision is finished; with the kill switch on, only human-approved
-- decisions and compensations run. Rows stuck 'in_flight' for 2 minutes are reaped back to 'pending'.
CREATE TABLE IF NOT EXISTS outbox (
    idempotency_key  text PRIMARY KEY,      -- sent to the external API, so a retried call is applied once
    case_id          text NOT NULL REFERENCES return_case(case_id),
    decision_id      text NOT NULL REFERENCES decision(decision_id),
    step_no          smallint NOT NULL,
        -- 1 set_disposition (warehouse)   2 close_return (store)
        -- 3 refund or store_credit (payments; irreversible, so the last system change)
        -- 4 notify_customer (outcome message; only after the money step; a failure here does not
        --   undo the refund or block resolution)
        -- 11+ compensations added by the saga after a permanent failure, undoing finished steps
        --   in reverse (reset_disposition, reopen_return); a completed refund is never auto-reversed
    effect_type      text NOT NULL,
        -- set_disposition | close_return | refund | store_credit | notify_customer
        -- | reset_disposition | reopen_return
    payload          jsonb NOT NULL,
    status           text NOT NULL DEFAULT 'pending',
        -- pending | in_flight | done | failed (permanent error, or out of retries)
        -- | compensated (an undo step that ran) | cancelled (skipped after a failure, or shadow mode)
    attempts         int NOT NULL DEFAULT 0,
    last_error       text,
    next_attempt_at  timestamptz NOT NULL DEFAULT now(),
    created_at       timestamptz NOT NULL DEFAULT now(),
    updated_at       timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS outbox_pending_idx ON outbox (status, next_attempt_at);

-- Append-only audit log. The application role gets INSERT/SELECT only (see grants below).
CREATE TABLE IF NOT EXISTS audit_log (
    seq      bigserial PRIMARY KEY,
    case_id  text,             -- no FK, so system-wide events can be logged too
    event    text NOT NULL,
    detail   jsonb,
    at       timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS audit_case_idx ON audit_log (case_id);

CREATE OR REPLACE FUNCTION audit_log_immutable() RETURNS trigger AS $$
BEGIN
  RAISE EXCEPTION 'audit_log is append-only';
END;
$$ LANGUAGE plpgsql;
DROP TRIGGER IF EXISTS audit_log_no_update ON audit_log;
CREATE TRIGGER audit_log_no_update BEFORE UPDATE OR DELETE ON audit_log
  FOR EACH ROW EXECUTE FUNCTION audit_log_immutable();

-- Per-order lease lock (R-09). A lease, not a session advisory lock, because a
-- case can hold the order across a 14-day park or a 24 h human review.
-- Taken with one INSERT ... ON CONFLICT that succeeds only if the lease expired or is already ours;
-- released by the relay when the case resolves. Lease length: LOCK_LEASE_DAYS (16 = park timeout + margin).
CREATE TABLE IF NOT EXISTS order_lock (
    order_id     text PRIMARY KEY,
    case_id      text NOT NULL,         -- no FK: the lock is taken before later rows exist; expiry cleans up
    acquired_at  timestamptz NOT NULL DEFAULT now(),
    expires_at   timestamptz NOT NULL
);

-- Inbound webhook dedupe (duplicate WMS events).
CREATE TABLE IF NOT EXISTS webhook_seen (
    event_id     text PRIMARY KEY,
    received_at  timestamptz NOT NULL DEFAULT now()
);

-- Runtime settings, including the kill switch (R-07).
CREATE TABLE IF NOT EXISTS settings (
    key    text PRIMARY KEY,
    value  jsonb NOT NULL,
    updated_at timestamptz NOT NULL DEFAULT now()
);
INSERT INTO settings (key, value) VALUES ('kill_switch', 'false'::jsonb) ON CONFLICT DO NOTHING;

-- Similar past cases for reviewers (precedents.py). One searchable profile per case:
-- structured policy facts plus the masked intake summary, never the raw customer note.
-- Shown to humans only; never sent to a model. Needs the pgvector extension.
CREATE EXTENSION IF NOT EXISTS vector;
CREATE TABLE IF NOT EXISTS case_profile (
    case_id       text PRIMARY KEY REFERENCES return_case(case_id),
    customer_id   text NOT NULL,           -- search excludes the same customer
    claim_reason  text NOT NULL,           -- search matches the same claim reason
    profile       jsonb NOT NULL,
    profile_text  text NOT NULL,           -- what gets embedded
    embedding     vector(512),             -- NULL until the scheduler indexes it
    embed_model   text,                    -- search compares only vectors from the same model
    updated_at    timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS case_profile_embedding_idx ON case_profile USING hnsw (embedding vector_cosine_ops);
CREATE INDEX IF NOT EXISTS case_profile_pending_idx ON case_profile (updated_at) WHERE embedding IS NULL;

-- Policy assistant (policy_rag.py): one row per section of docs/policy.md, with its embedding.
-- Rebuilt from the document: a row is re-embedded only when its text or the embedding model changes.
CREATE TABLE IF NOT EXISTS policy_section (
    section_id   text PRIMARY KEY,
    title        text NOT NULL,
    min_version  numeric NOT NULL,          -- "Applies: v4+" -> 4; search hides sections newer than the case
    text_hash    text NOT NULL,             -- hash of the embedded text
    embedding    vector(512) NOT NULL,
    embed_model  text NOT NULL,             -- search compares only vectors from the same model
    updated_at   timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS policy_section_embedding_idx ON policy_section USING hnsw (embedding vector_cosine_ops);

-- Least-privilege roles (used in production; the local demo connects as owner).
DO $$
BEGIN
  IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'rg_app') THEN
    CREATE ROLE rg_app LOGIN PASSWORD 'change-me';  -- placeholder: set a real secret before any deployment
  END IF;
END $$;
GRANT SELECT, INSERT, UPDATE ON ALL TABLES IN SCHEMA public TO rg_app;
REVOKE UPDATE, DELETE ON audit_log FROM rg_app;
GRANT DELETE ON policy_section TO rg_app;   -- sections removed from the document
GRANT USAGE ON ALL SEQUENCES IN SCHEMA public TO rg_app;

-- Reporting view for the ops dashboard and evals.
CREATE OR REPLACE VIEW case_summary AS
SELECT c.case_id, c.order_id, c.status, c.tier, c.composite_confidence, c.cost_usd,
       c.escalation_reason, c.created_at, c.resolved_at,
       d.resolution, d.refund_amount, d.decided_by, d.denial_reason_code,
       EXTRACT(EPOCH FROM (c.resolved_at - c.created_at)) AS seconds_to_resolve
FROM return_case c
LEFT JOIN LATERAL (
  SELECT * FROM decision d WHERE d.case_id = c.case_id ORDER BY created_at DESC LIMIT 1
) d ON true;
