"""Settings from environment variables. No secrets in code."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from functools import lru_cache


def _env(name: str, default: str = "") -> str:
    return os.getenv(name, default)


@dataclass(frozen=True)
class Settings:
    llm_mode: str = field(default_factory=lambda: _env("LLM_MODE", "fake"))
    openai_api_key: str = field(default_factory=lambda: _env("OPENAI_API_KEY"))
    anthropic_api_key: str = field(default_factory=lambda: _env("ANTHROPIC_API_KEY"))
    small_model_primary: str = field(default_factory=lambda: _env("SMALL_MODEL_PRIMARY", "gpt-6-luna"))
    frontier_model_primary: str = field(default_factory=lambda: _env("FRONTIER_MODEL_PRIMARY", "gpt-6-luna"))
    small_model_backup: str = field(default_factory=lambda: _env("SMALL_MODEL_BACKUP", "claude-haiku-5-5"))
    frontier_model_backup: str = field(default_factory=lambda: _env("FRONTIER_MODEL_BACKUP", "claude-sonnet-5-5"))
    llm_timeout_seconds: float = field(default_factory=lambda: float(_env("LLM_TIMEOUT_SECONDS", "20")))
    case_cost_cap_usd: float = field(default_factory=lambda: float(_env("CASE_COST_CAP_USD", "0.05")))
    # Similar past cases for reviewers (precedents.py). Live mode needs OPENAI_API_KEY for embeddings.
    embedding_model: str = field(default_factory=lambda: _env("EMBEDDING_MODEL", "text-embedding-3-small"))
    # Where policy-section vectors live: "pgvector" (Postgres, the default) or "memory" (this process only;
    # also the automatic fallback when Postgres is unreachable).
    policy_vector_store: str = field(default_factory=lambda: _env("POLICY_VECTOR_STORE", "pgvector"))
    precedent_min_similarity: float = field(
        default_factory=lambda: float(_env("PRECEDENT_MIN_SIMILARITY", "0.35")))

    database_url: str = field(default_factory=lambda: _env(
        "DATABASE_URL", "postgresql://returnguard:returnguard@localhost:5432/returnguard"))
    redis_url: str = field(default_factory=lambda: _env("REDIS_URL", "redis://localhost:6379/0"))
    mocks_base_url: str = field(default_factory=lambda: _env("MOCKS_BASE_URL", "http://localhost:8100"))
    api_base_url: str = field(default_factory=lambda: _env("API_BASE_URL", "http://localhost:8000"))

    intake_api_key: str = field(default_factory=lambda: _env("INTAKE_API_KEY", "dev-intake-key"))
    wms_webhook_secret: str = field(default_factory=lambda: _env("WMS_WEBHOOK_SECRET", "dev-webhook-secret"))
    external_read_key: str = field(default_factory=lambda: _env("EXTERNAL_READ_KEY", "dev-read-key"))
    external_write_key: str = field(default_factory=lambda: _env("EXTERNAL_WRITE_KEY", ""))

    reviewer_api_key: str = field(default_factory=lambda: _env("REVIEWER_API_KEY", "dev-reviewer-key"))
    ops_api_key: str = field(default_factory=lambda: _env("OPS_API_KEY", "dev-ops-key"))
    shadow_mode: bool = field(default_factory=lambda: _env("SHADOW_MODE", "false").lower() == "true")

    # Evaluation-only switches for baselines and ablations (never set in production)
    eval_rules_only: bool = field(default_factory=lambda: _env("EVAL_RULES_ONLY", "false").lower() == "true")
    eval_no_validator: bool = field(default_factory=lambda: _env("EVAL_NO_VALIDATOR", "false").lower() == "true")
    eval_no_fast_path: bool = field(default_factory=lambda: _env("EVAL_NO_FAST_PATH", "false").lower() == "true")
    eval_no_self_consistency: bool = field(
        default_factory=lambda: _env("EVAL_NO_SELF_CONSISTENCY", "false").lower() == "true")

    # Abuse investigator (investigator.py): a tool-using agent that may send a case about to be paid
    # automatically to a person instead. It never changes a decision. Off unless ABUSE_INVESTIGATOR=on.
    abuse_investigator: bool = field(
        default_factory=lambda: _env("ABUSE_INVESTIGATOR", "off").lower() in ("on", "true", "1"))
    investigator_timeout_seconds: float = field(
        default_factory=lambda: float(_env("INVESTIGATOR_TIMEOUT_SECONDS", "30")))

    # LLM-as-a-judge for explanation quality (evals/judge.py, offline only). Empty: the frontier model.
    # A different model from the writer's reduces self-preference.
    judge_model: str = field(default_factory=lambda: _env("JUDGE_MODEL", ""))

    # The policy version new cases are decided under (policy/policy_<version>.yaml). Older decisions keep theirs.
    policy_version: str = field(default_factory=lambda: _env("POLICY_VERSION", "v4.1"))
    data_dir: str = field(default_factory=lambda: _env("DATA_DIR", "./data"))
    fault_profile: str = field(default_factory=lambda: _env("FAULT_PROFILE", "none"))

    # Multiplies the policy's retry waits (1, 4, 16 s). Leave at 1 in production; fault-injection runs
    # (FAULT_PROFILE=flaky|chaos) set it small so they don't spend minutes sleeping.
    retry_backoff_scale: float = field(default_factory=lambda: float(_env("RETRY_BACKOFF_SCALE", "1")))

    lock_lease_days: int = 16                      # park timeout (14 d) + margin
    self_consistency_samples: int = 3
    max_validation_retries: int = 2


@lru_cache
def get_settings() -> Settings:
    return Settings()
