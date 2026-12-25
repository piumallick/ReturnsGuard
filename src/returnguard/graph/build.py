"""Wire the nodes into the case graph (A7) and compile it with the Postgres checkpointer."""

from __future__ import annotations

from langgraph.graph import END, START, StateGraph

from returnguard.graph import nodes as n
from returnguard.graph.state import ReturnCaseState


def after_lock(state) -> str:
    if state.get("fatal"):
        return "prepare_case_file"      # waited too long for the order lock: a person decides
    return "gather_context" if state.get("lock_acquired") else END


def after_gather(state) -> str:
    if state.get("fatal"):
        return "prepare_case_file"
    return "park" if state.get("pending_lines") else "risk_score"


def after_park(state) -> str:
    if state.get("park_result") == "timeout":
        return "close_not_received"
    if state.get("park_result") in ("transit_limit", "lost"):
        return "risk_score"          # a person decides; skip the wait, the evidence is already gathered
    return "gather_context"


def after_policy(state) -> str:
    return "prepare_case_file" if state.get("fatal") else "tier_router"


def after_tier(state) -> str:
    if state["tier"] == 1:
        return "propose_deterministic"
    if state.get("llm_unavailable") or state.get("budget_exceeded"):
        return "prepare_case_file"
    return "reasoner"   # Tier 2 decides; Tier 3 still gets a proposal for the reviewer, the gate forces a human


def after_reasoner(state) -> str:
    return "validator" if state.get("decision") else "prepare_case_file"


def after_validator(state) -> str:
    if not state.get("validation_errors") and not state.get("validation_failed"):
        return "confidence_gate"
    if state.get("validation_failed"):
        return "prepare_case_file"
    return "reasoner"   # retry with the errors (max 2)


def after_gate(state) -> str:
    return "investigate" if state.get("route") == "auto" else "prepare_case_file"


def after_investigate(state) -> str:
    return "executor" if state.get("route") == "auto" else "prepare_case_file"


def after_review(state) -> str:
    if state.get("awaiting_info"):
        return "await_customer"
    return "hitl_review" if state.get("review_errors") else "executor"


def build_graph(checkpointer=None):
    g = StateGraph(ReturnCaseState)
    for name in ("intake", "acquire_order_lock", "gather_context", "park", "close_not_received", "risk_score",
                 "policy_engine", "tier_router", "propose_deterministic", "reasoner", "validator",
                 "confidence_gate", "investigate", "prepare_case_file", "hitl_review", "await_customer", "executor",
                 "finalize"):
        g.add_node(name, getattr(n, name))

    g.add_edge(START, "intake")
    g.add_edge("intake", "acquire_order_lock")
    g.add_conditional_edges("acquire_order_lock", after_lock, ["gather_context", "prepare_case_file", END])
    g.add_conditional_edges("gather_context", after_gather, ["prepare_case_file", "park", "risk_score"])
    g.add_conditional_edges("park", after_park, ["close_not_received", "gather_context", "risk_score"])
    g.add_edge("close_not_received", "executor")
    g.add_edge("risk_score", "policy_engine")
    g.add_conditional_edges("policy_engine", after_policy, ["prepare_case_file", "tier_router"])
    g.add_conditional_edges("tier_router", after_tier, ["propose_deterministic", "reasoner", "prepare_case_file"])
    g.add_edge("propose_deterministic", "validator")
    g.add_conditional_edges("reasoner", after_reasoner, ["validator", "prepare_case_file"])
    g.add_conditional_edges("validator", after_validator, ["confidence_gate", "prepare_case_file", "reasoner"])
    g.add_conditional_edges("confidence_gate", after_gate, ["investigate", "prepare_case_file"])
    g.add_conditional_edges("investigate", after_investigate, ["executor", "prepare_case_file"])
    g.add_edge("prepare_case_file", "hitl_review")
    g.add_conditional_edges("hitl_review", after_review, ["hitl_review", "await_customer", "executor"])
    g.add_edge("await_customer", "hitl_review")
    g.add_edge("executor", "finalize")
    g.add_edge("finalize", END)
    return g.compile(checkpointer=checkpointer)
