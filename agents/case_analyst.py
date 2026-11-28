"""Case Analyst (LLM, decides) - spec §7.5. LangGraph: gather -> retrieve -> decide -> record.

decide is validated against the strict JSON contract (`CaseDecision`); on failure it retries
`case_analyst.json_retries` (1) times, then `fallback` forces STEP_UP and flags llm_error
(never silently ALLOW). Every node appends to `completed_steps` so a resumed case (§7 replay and
resume) can skip finished steps.

STUB node bodies (Phase 1): no SQL, Meko or LLM calls yet. `decide` only validates `llm_raw`
(the text the LLM call will put there in Phase 2).
"""

from __future__ import annotations

import operator
from typing import Annotated, Any, Literal, TypedDict

from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph
from pydantic import ValidationError

from agents.config import AgentsConfig
from agents.contracts import Case, CaseDecision, DecisionRecord, PatternHit, Signal
from agents.ports import LLMPort, MekoPort, ProfileStore
from data.schema import Event, UserProfile

Step = Literal["gather", "retrieve", "decide", "fallback", "record"]


class CaseState(TypedDict, total=False):
    case: Case  # required input
    run_id: str  # required input
    profile: UserProfile | None
    events: list[Event]  # last 48 h (gather)
    signals: list[Signal]  # context_search si-signals (retrieve)
    pattern_matches: list[PatternHit]  # context_search si-patterns (retrieve)
    playbook_excerpts: list[dict[str, str]]  # top 3 {id, text} from si-playbooks (retrieve)
    llm_raw: str | None  # raw LLM text for the current attempt
    attempts: int
    decision: CaseDecision | None
    llm_error: bool
    record: DecisionRecord | None
    completed_steps: Annotated[list[Step], operator.add]


def fallback_decision() -> CaseDecision:
    """§7.5 guardrail: second validation failure -> STEP_UP."""
    return CaseDecision(
        action="STEP_UP",
        confidence=0.0,
        why_plain="The automated analyst could not produce a valid decision, so the account is "
        "asked to verify itself as a precaution.",
        evidence_ids=[],
        steps_considered=["llm_error: decision JSON failed validation twice"],
        what_would_change_my_mind="A valid analyst decision on retry.",
    )


def parse_decision(raw: str | None) -> CaseDecision | None:
    if raw is None:
        return None
    try:
        return CaseDecision.model_validate_json(raw)
    except ValidationError:
        return None


def build_case_analyst(
    cfg: AgentsConfig,
    *,
    meko: MekoPort | None = None,
    llm: LLMPort | None = None,
    store: ProfileStore | None = None,
) -> CompiledStateGraph[Any, Any, Any, Any]:
    """Compile the Case Analyst graph. Deps are optional until Phase 2 nodes use them."""

    async def gather(state: CaseState) -> dict[str, Any]:
        """STUB: store.get_user_profile + store.recent_events(user, gather_hours)."""
        return {"profile": None, "events": [], "completed_steps": ["gather"]}

    async def retrieve(state: CaseState) -> dict[str, Any]:
        """STUB: context_search si-signals, then si-patterns + si-playbooks (top-3-feature query)."""
        return {
            "signals": [],
            "pattern_matches": [],
            "playbook_excerpts": [],
            "completed_steps": ["retrieve"],
        }

    async def decide(state: CaseState) -> dict[str, Any]:
        """STUB: one llm.complete(purpose="case_analyst", json_mode=True); validate strictly."""
        return {
            "decision": parse_decision(state.get("llm_raw")),
            "attempts": state.get("attempts", 0) + 1,
            "completed_steps": ["decide"],
        }

    def route(state: CaseState) -> Literal["record", "decide", "fallback"]:
        if state.get("decision") is not None:
            return "record"
        if state.get("attempts", 0) <= cfg.case_analyst.json_retries:
            return "decide"
        return "fallback"

    async def fallback(state: CaseState) -> dict[str, Any]:
        return {"decision": fallback_decision(), "llm_error": True, "completed_steps": ["fallback"]}

    async def record(state: CaseState) -> dict[str, Any]:
        """STUB: conversation turn (reasoning + plan), artifact_put for non-ALLOW, decisions row."""
        case, decision = state["case"], state.get("decision")
        assert decision is not None  # route/fallback guarantee a decision before record
        rec = DecisionRecord(
            case_id=case.case_id,
            run_id=state["run_id"],
            decision=decision,
            llm_error=state.get("llm_error", False),
            decided_at=case.opened_at,  # simulated time; Phase 2: time of the last gathered event
        )
        return {"record": rec, "completed_steps": ["record"]}

    g = StateGraph(CaseState)
    g.add_node("gather", gather)
    g.add_node("retrieve", retrieve)
    g.add_node("decide", decide)
    g.add_node("fallback", fallback)
    g.add_node("record", record)
    g.add_edge(START, "gather")
    g.add_edge("gather", "retrieve")
    g.add_edge("retrieve", "decide")
    g.add_conditional_edges("decide", route, {"record": "record", "decide": "decide", "fallback": "fallback"})
    g.add_edge("fallback", "record")
    g.add_edge("record", END)
    return g.compile()
