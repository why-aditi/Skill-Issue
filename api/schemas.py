"""API response contract (spec §9). Backend implements these; web/ mirrors them in web/lib/types.ts.
All times are simulated event time (ISO strings) plus `day`; never wall-clock in the UI."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal, get_args

from pydantic import BaseModel, Field

from data.schema import Event, Truth, UserProfile

Action = Literal["ALLOW", "STEP_UP", "BLOCK"]
CaseStatus = Literal["open", "decided", "confirmed", "dismissed"]
PatternStatus = Literal["draft", "approved", "rejected", "promoted"]
RunMode = Literal["meko", "baseline"]
RunState = Literal["running", "paused", "stopped", "finished"]
AgentName = Literal["login_sentinel", "device", "transaction", "support_channel", "case_analyst", "librarian"]


# ---- runs -----------------------------------------------------------------
class RunCreate(BaseModel):
    mode: RunMode = "meko"
    seed: int = 42
    speed: float = Field(default=100.0, ge=1, le=500)  # 1x..500x simulated time
    demo: bool = False  # frozen seed, cached LLM only, fixed speed


class RunCounters(BaseModel):
    events: int = 0
    signals: int = 0
    cases: int = 0
    decisions: int = 0
    llm_calls: int = 0
    meko_calls: int = 0


class RunStatus(BaseModel):
    run_id: str
    mode: RunMode
    seed: int
    state: RunState
    day: int  # current simulated day 1..5
    sim_time: datetime | None
    progress: float  # 0..1 of events replayed
    counters: RunCounters


# SSE: GET /runs/{id}/stream -> `event: <name>\ndata: <json>\n\n`
SseName = Literal[
    "event",  # raw replayed event (truth included only if ?reveal=1)
    "event_scored",
    "signal_written",
    "case_opened",
    "decision",
    "pattern_drafted",
    "pattern_promoted",
    "selflearn_result",
    "day_end",
    "run_end",
]


# ---- cases ----------------------------------------------------------------
class DecisionOut(BaseModel):
    decision_id: str
    action: Action
    confidence: float
    decided_at: datetime
    meko_conversation_id: str | None
    meko_artifact_hash: str | None
    tokens_in: int
    tokens_out: int
    latency_ms: int


class CaseSummary(BaseModel):
    case_id: str
    run_id: str
    user_id: str
    opened_at: datetime
    day: int
    risk_at_open: float
    status: CaseStatus
    action: Action | None  # latest decision, if any
    matched_pattern_ids: list[str] = []  # union over this user's scores in this run


class ScoreOut(BaseModel):
    event_id: str
    agent: AgentName
    base_score: float
    pattern_boost: float
    final_score: float
    features: dict[str, Any]
    matched_pattern_ids: list[str]


class CaseDetail(CaseSummary):
    profile: UserProfile | None
    events: list[EventOut]  # account's events in the 48h before decision; truth only if ?reveal=1
    signals: list[ScoreOut]  # scores >= 0.4 for this account in this run
    matched_patterns: list[PatternOut]
    decision: DecisionOut | None
    takeover_lead_events: int | None  # "caught N steps before takeover" (reveal/bench only)


class EvidenceBullet(BaseModel):
    text: str
    source_kind: Literal["event", "signal", "fingerprint", "playbook"]
    source_id: str


class CaseTrace(BaseModel):
    """Plain-English 2-minute explain view (spec §10)."""

    verdict_sentence: str
    evidence: list[EvidenceBullet]  # exactly 3 when available
    steps_considered: list[str]
    what_would_change_my_mind: str
    cost: dict[str, float]  # tokens, meko_searches, latency_ms
    technical: dict[str, Any]  # raw memory text, Meko ids, prompt hash
    llm_error: bool = False


# ---- patterns -------------------------------------------------------------
class PatternOut(BaseModel):
    pattern_id: str
    meko_memory_id: str | None
    status: PatternStatus
    source_case_ids: list[str]
    features: dict[str, Any]  # includes "text" (fingerprint memory text) when known
    approved_by: str | None
    approved_at: datetime | None
    used_by_agents: int = 0  # promoted list: "agents that used this" count


# ---- metrics / bench / selflearning ---------------------------------------
class DayMetric(BaseModel):
    day: int | None
    name: str
    value: float


class BenchRow(BaseModel):
    metric: str
    baseline_mean: float | None
    baseline_std: float | None
    meko_mean: float | None
    meko_std: float | None
    n_baseline: int
    n_meko: int


class BenchSummary(BaseModel):
    rows: list[BenchRow]
    lead_time_by_day: list[dict[str, float | int | None]]  # {day, baseline, meko}
    reproduce: str  # exact command
    # Headline: returning attackers stopped by memory, per valid seed, from bench/results/runs/*.json
    returning_stopped: dict[str, list[int]] = {}
    returning_total: int = 0  # returning campaigns in data/campaigns.yaml
    benign_check: dict[str, Any] | None = None  # bench/results/benign_check.json, as written by bench.run


class SelfLearnOut(BaseModel):
    day: int
    query: str
    gap_kind: str
    score_before: float
    score_after: float | None
    verdict: str | None


class Health(BaseModel):
    ok: bool
    postgres: bool
    meko: Literal["ok", "down", "unconfigured"]
    llm: dict[str, Literal["ok", "down", "unconfigured"]]
    quota: dict[str, int | None]  # remaining retrievals / conversation writes per identity
    demo_mode: bool


# ---- SSE payloads (data of each `event: <name>` frame) ---------------------
class EventOut(Event):
    """Replayed event as the API serves it: truth is null/absent unless ?reveal=1."""

    truth: Truth | None = None  # type: ignore[assignment]


class SignalWritten(BaseModel):
    event_id: str
    user_id: str
    agent: AgentName
    final_score: float
    meko_memory_id: str | None = None


class DecisionEvent(DecisionOut):
    case_id: str
    user_id: str


class DayEnd(BaseModel):
    day: int


class RunEnd(BaseModel):
    state: RunState
    events: int  # events replayed
    error: bool = False  # pipeline raised mid-run


SSE_PAYLOADS: dict[str, type[BaseModel]] = {
    "event": EventOut,
    "event_scored": ScoreOut,
    "signal_written": SignalWritten,
    "case_opened": CaseSummary,
    "decision": DecisionEvent,
    "pattern_drafted": PatternOut,
    "pattern_promoted": PatternOut,
    "selflearn_result": SelfLearnOut,
    "day_end": DayEnd,
    "run_end": RunEnd,
}
assert set(SSE_PAYLOADS) == set(get_args(SseName))

CaseDetail.model_rebuild()
