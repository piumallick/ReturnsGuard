"""Read-only MCP server: lets Claude (or any MCP client) look at ReturnGuard without being able to change it.

    python -m returnguard.mcp_server          # stdio; registered for Claude Code in .mcp.json

Trust boundary, by design:
- It talks only to the ReturnGuard API over HTTP, with the reviewer and ops keys. It never holds the
  database URL, the model keys or the payment write key.
- Every request goes through ReadOnlyApi, which allows GET on a fixed list of paths and one POST
  (ask_about_case, advisory: logged and billed, never acted on). There is no tool to approve, edit or
  reject a case, or to flip the kill switch: decisions stay with a named person in the review UI.
- Results are PII-masked, and the raw claim (untrusted customer text) is never returned.
"""

from __future__ import annotations

import json
import logging
import os
import re
import sys
from pathlib import Path

import httpx
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations

from returnguard.guardrails.pii import mask_obj
from returnguard.policy.loader import load_policy, policy_versions

ROOT = Path(__file__).resolve().parents[2]
EVALS = ROOT / "evals"
ENV_NAMES = ("API_BASE_URL", "REVIEWER_API_KEY", "OPS_API_KEY")
CASE_ID = re.compile(r"^[A-Za-z0-9_]{1,64}$")
RUN_NAME = re.compile(r"^[A-Za-z0-9_-]{1,40}$")
# Keys that may hold the raw claim or customer note: untrusted text that no model should read.
RAW_KEYS = {"claim", "note", "raw_note", "customer_note"}

READ_ONLY = ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False)


def load_env(names=ENV_NAMES, env_file: Path = ROOT / ".env") -> dict[str, str]:
    """Only the variables this server needs: from the environment, else from .env. Nothing else is read,
    so the model keys and the database URL in .env never enter this process."""
    out = {n: os.environ[n] for n in names if os.environ.get(n)}
    if env_file.exists():
        for line in env_file.read_text(encoding="utf-8").splitlines():
            k, sep, v = line.strip().partition("=")
            if sep and k in names and k not in out:
                out[k] = v.strip().strip('"').strip("'")
    return out


class ReadOnlyApi:
    """HTTP client that can only make the requests this server is meant to make."""

    GETS = tuple(re.compile(p) for p in (
        r"^/healthz$", r"^/review/queue$", r"^/review/cases/[A-Za-z0-9_]+$",
        r"^/review/cases/[A-Za-z0-9_]+/similar$", r"^/review/cases/[A-Za-z0-9_]+/policy-preview$",
        r"^/review/cases/[A-Za-z0-9_]+/review-patterns$",
        r"^/review/accepted$", r"^/review/messages$", r"^/admin/kill-switch$", r"^/metrics/summary$",
        r"^/policy/search$"))
    POSTS = (re.compile(r"^/review/cases/[A-Za-z0-9_]+/ask$"), re.compile(r"^/policy/ask$"))
    OPS_PATHS = ("/admin/", "/metrics/")

    def __init__(self, base_url: str, reviewer_key: str, ops_key: str, transport: httpx.AsyncBaseTransport | None = None):
        self.base_url = base_url.rstrip("/")
        self.keys = {"reviewer": reviewer_key, "ops": ops_key}
        self.transport = transport

    def _allowed(self, method: str, path: str) -> bool:
        rules = {"GET": self.GETS, "POST": self.POSTS}.get(method, ())
        return any(r.match(path) for r in rules)

    async def request(self, method: str, path: str, params: dict | None = None, body: dict | None = None):
        if not self._allowed(method, path):
            raise PermissionError(f"{method} {path} is not allowed: this server is read-only")
        key = self.keys["ops" if path.startswith(self.OPS_PATHS) else "reviewer"]
        try:
            async with httpx.AsyncClient(base_url=self.base_url, timeout=60, transport=self.transport) as c:
                r = await c.request(method, path, params=params, json=body, headers={"X-API-Key": key})
        except httpx.HTTPError as exc:
            raise ToolError(f"The ReturnGuard API is not reachable at {self.base_url} ({type(exc).__name__}). "
                            "Start it with scripts/run_local.sh start.") from exc
        if r.status_code == 404:
            raise ToolError("Case not found.")
        if r.status_code >= 400:
            detail = r.json().get("detail") if r.headers.get("content-type", "").startswith("application/json") else ""
            raise ToolError(f"The API refused the request ({r.status_code}): {detail or r.text[:200]}")
        return r.json()

    async def get(self, path: str, **params):
        return await self.request("GET", path, params=params or None)


def clean(obj):
    """Drop raw claim text anywhere in the result, then mask PII in what is left."""
    def strip(o):
        if isinstance(o, dict):
            return {k: strip(v) for k, v in o.items() if k not in RAW_KEYS}
        if isinstance(o, list):
            return [strip(v) for v in o]
        return o
    return mask_obj(strip(obj))


def _case_id(case_id: str) -> str:
    case_id = case_id.strip()
    if not CASE_ID.match(case_id):
        raise ToolError("A case ID looks like RC00197, or pol6__RC00197 for an eval copy.")
    return case_id


def _clamp(n: int, lo: int, hi: int) -> int:
    return max(lo, min(int(n), hi))


# ---------------------------------------------------------------- eval results (local files, no API)

def eval_runs() -> list[str]:
    return sorted(p.name.removeprefix("scorecard_live_").removesuffix(".records.jsonl")
                  for p in EVALS.glob("scorecard_live_*.records.jsonl"))


def eval_summary(run: str) -> dict:
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    from evals.metrics import compute, gate

    path = EVALS / f"scorecard_live_{run}.records.jsonl"
    if not RUN_NAME.match(run) or not path.exists():
        raise ToolError(f"No eval run named {run!r}. Runs: {', '.join(eval_runs()) or 'none'}.")
    records = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    m = compute(records)
    blockers = gate(m)
    return {"run": run, "cases": len(records), "release_gate": "PASS" if not blockers else "FAIL",
            "blockers": blockers, "metrics": m}


# ---------------------------------------------------------------- the server

def build_server(api: ReadOnlyApi | None = None) -> MCPServer:
    if api is None:
        env = load_env()
        api = ReadOnlyApi(env.get("API_BASE_URL", "http://localhost:8000"),
                          env.get("REVIEWER_API_KEY", "dev-reviewer-key"), env.get("OPS_API_KEY", "dev-ops-key"))
    mcp = MCPServer(
        "returnguard-readonly",
        instructions=(
            "Read-only access to ReturnGuard, an AI agent for retail return exceptions. Use these tools to look "
            "at the review queue, explain cases and decisions, compare policy versions and read eval results. "
            "Nothing here can approve, edit or reject a case, move money or change settings: those happen only "
            "in the review UI, by a named person. Case IDs look like RC00197; eval copies are prefixed, e.g. "
            "pol6__RC00197. Customer details are masked."),
    )

    @mcp.tool(annotations=READ_ONLY)
    async def review_queue(limit: int = 20) -> list[dict]:
        """Cases waiting for a person, oldest first: tier, why it needs a person, the AI's proposed refund,
        confidence and when the 24-hour review deadline falls. Eval copies are excluded."""
        return clean(await api.get("/review/queue", limit=_clamp(limit, 1, 200)))

    @mcp.tool(annotations=READ_ONLY)
    async def get_case(case_id: str, audit_events: int = 40) -> dict:
        """One case in full: status, tier, the masked case file (AI proposal, policy limits, risk, confidence
        and its parts, escalation reasons, summary), the evidence gathered and the latest audit events."""
        data = clean(await api.get(f"/review/cases/{_case_id(case_id)}"))
        audit = data.get("audit") or []
        n = _clamp(audit_events, 0, 500)
        data["audit"] = audit[-n:] if n else []
        data["audit_events_total"] = len(audit)
        return data

    @mcp.tool(annotations=READ_ONLY)
    async def similar_cases(case_id: str, k: int = 5) -> list[dict]:
        """Resolved past cases most like this one, with how they were decided. Reference only."""
        return clean(await api.get(f"/review/cases/{_case_id(case_id)}/similar", k=_clamp(k, 1, 20)))

    @mcp.tool(annotations=READ_ONLY)
    async def review_patterns(case_id: str) -> dict:
        """How reviewers handled cases like this one (reviewer-correction memory): how often they changed the
        AI's proposal on the same claim and items, and on the same claim reason, how (denied instead, lower
        amount, ...), with recent examples. Rows from eval runs are marked source=eval_seed."""
        return clean(await api.get(f"/review/cases/{_case_id(case_id)}/review-patterns"))

    @mcp.tool(annotations=READ_ONLY)
    async def policy_preview(case_id: str) -> dict:
        """What this case's items would get under every policy version (v1, v2, ...): return window, restocking
        fee, maximum refund and, from v2, the fixed partial-refund amount. A dry run on stored evidence."""
        return clean(await api.get(f"/review/cases/{_case_id(case_id)}/policy-preview"))

    @mcp.tool(annotations=READ_ONLY)
    async def policy_rules(version: str = "") -> dict:
        """The return policy as configured: windows, fees, tier limits, confidence bar, partial-refund rate.
        Leave version empty for the active one; also lists every version available."""
        versions = policy_versions()
        if version and version not in versions:
            raise ToolError(f"No policy {version!r}. Versions: {', '.join(versions)}.")
        rules = load_policy(version or None)
        return {"active_version": load_policy()["policy_version"], "versions": versions, "rules": rules}

    @mcp.tool(annotations=READ_ONLY)
    async def recent_outcomes(kind: str = "accepted", limit: int = 20) -> list[dict]:
        """Recent results, newest first. kind="accepted": claims that were refunded (fully or partly), with
        who decided and why. kind="messages": every customer message queued or sent, refunds and denials."""
        if kind not in ("accepted", "messages"):
            raise ToolError('kind must be "accepted" or "messages".')
        return clean(await api.get(f"/review/{kind}", limit=_clamp(limit, 1, 500)))

    @mcp.tool(annotations=READ_ONLY)
    async def ops_summary() -> dict:
        """Live operating numbers: cases, auto-resolved, waiting for review, parked, decided by a person,
        average cost, p95 time to auto-resolve, and whether the kill switch is on. Eval copies excluded."""
        summary = await api.get("/metrics/summary")
        kill = await api.get("/admin/kill-switch")
        return clean({"kill_switch_on": kill.get("on"), **(summary if isinstance(summary, dict) else
                                                            {"summary": summary})})

    @mcp.tool(annotations=READ_ONLY)
    async def eval_results(run: str = "") -> dict:
        """Live eval scorecards on the 400-case golden set. Leave run empty to list runs (e.g. gate5, pol6);
        give a run for its release gate and metrics: auto-resolve, accuracy, unsafe auto-refunds, escalation
        recall, latency, cost, abuse leakage, and the IDs of wrong and unsafe cases."""
        if not run:
            return {"runs": eval_runs()}
        return eval_summary(run.strip())

    @mcp.tool(annotations=READ_ONLY)
    async def search_policy(question: str, k: int = 5, version: str = "") -> dict:
        """The sections of the policy document (rules R-01..R-09, tiers, the gate, customer-message rules
        CM-01..CM-08, ...) that best match a question, verbatim, with their IDs. No model answer and no cost:
        read the sections and answer from them. version: e.g. "v2" (default: the active policy)."""
        q = question.strip()
        if not 3 <= len(q) <= 500:
            raise ToolError("Questions must be 3 to 500 characters.")
        if version and not re.fullmatch(r"v\d+", version):
            raise ToolError('version looks like "v3".')
        return clean(await api.get("/policy/search", q=q, k=_clamp(k, 1, 10), **({"version": version} if version else {})))

    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False,
                                          openWorldHint=True))
    async def ask_policy(question: str, version: str = "") -> dict:
        """ReturnGuard's policy assistant answers a policy question from the policy document only, citing
        the sections it used; "not covered" when the document doesn't say. Advisory: logged and billed
        (well under $0.001). Prefer search_policy when you can read the sections yourself."""
        q = question.strip()
        if not 3 <= len(q) <= 500:
            raise ToolError("Questions must be 3 to 500 characters.")
        if version and not re.fullmatch(r"v\d+", version):
            raise ToolError('version looks like "v3".')
        res = await api.request("POST", "/policy/ask", body={"reviewer_id": "mcp:claude", "question": q,
                                                              **({"policy_version": version} if version else {})})
        return clean({k: res.get(k) for k in ("question", "policy_version", "covered", "answer", "citations",
                                              "passages")})

    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False,
                                          openWorldHint=True))
    async def ask_about_case(case_id: str, question: str) -> dict:
        """Ask ReturnGuard's own AI a question about a case waiting for review ("why a partial refund?").
        Advisory only: it changes nothing about the case, but the question and answer are written to the
        case's audit log and the model call is billed (about $0.0006). Up to 20 questions per case."""
        q = question.strip()
        if not 3 <= len(q) <= 500:
            raise ToolError("Questions must be 3 to 500 characters.")
        res = await api.request("POST", f"/review/cases/{_case_id(case_id)}/ask",
                                body={"reviewer_id": "mcp:claude", "question": q})
        return clean({k: res.get(k) for k in ("question", "answer", "facts_used", "model")})

    return mcp


def main() -> None:
    logging.getLogger("httpx").setLevel(logging.WARNING)  # no per-request lines on stderr
    build_server().run("stdio")


if __name__ == "__main__":
    main()
