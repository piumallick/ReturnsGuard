-- ReturnGuard operational schema (Postgres). Mirrors the BRD ERD (A15) plus
-- lock leases, webhook dedupe, settings (kill switch) and LangGraph checkpoint
-- tables (those are created by the checkpointer's setup() at first start).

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
        -- received | processing | parked | awaiting_review | executing | resolved | closed | failed
    tier                  smallint,
    composite_confidence  numeric(4,3),
    cost_usd              numeric(10,5) NOT NULL DEFAULT 0,
    claim                 jsonb NOT NULL,          -- raw claim as submitted (untrusted)
    escalation_reason     text,
    case_file             jsonb,                   -- reviewer view: summary, proposal, reasons, policy facts
    created_at            timestamptz NOT NULL DEFAULT now(),
    updated_at            timestamptz NOT NULL DEFAULT now(),
    parked_at             timestamptz,
    resolved_at           timestamptz
);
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

CREATE TABLE IF NOT EXISTS decision (
    decision_id     text PRIMARY KEY,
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
    action       text NOT NULL,        -- approve | edit | reject
    edits        jsonb,
    reviewed_at  timestamptz NOT NULL DEFAULT now()
);

-- Transactional outbox: written in the same transaction as the decision.
-- Only the relay (holder of the write keys) moves rows out of 'pending'.
CREATE TABLE IF NOT EXISTS outbox (
    idempotency_key  text PRIMARY KEY,
    case_id          text NOT NULL REFERENCES return_case(case_id),
    decision_id      text NOT NULL REFERENCES decision(decision_id),
    step_no          smallint NOT NULL,     -- 1 disposition, 2 close return, 3 refund/credit (irreversible, last)
    effect_type      text NOT NULL,         -- set_disposition | close_return | refund | store_credit | reopen_return | reset_disposition
    payload          jsonb NOT NULL,
    status           text NOT NULL DEFAULT 'pending',  -- pending | in_flight | done | failed | compensated | cancelled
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
    case_id  text,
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
CREATE TABLE IF NOT EXISTS order_lock (
    order_id     text PRIMARY KEY,
    case_id      text NOT NULL,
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

-- Least-privilege roles (used in production; the local demo connects as owner).
DO $$
BEGIN
  IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'rg_app') THEN
    CREATE ROLE rg_app LOGIN PASSWORD 'change-me';
  END IF;
END $$;
GRANT SELECT, INSERT, UPDATE ON ALL TABLES IN SCHEMA public TO rg_app;
REVOKE UPDATE, DELETE ON audit_log FROM rg_app;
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
