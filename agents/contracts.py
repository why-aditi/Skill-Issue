"""Pydantic contracts for everything that flows between agents (spec §7 common contract, §6 memory
formats). Agent outputs are frozen so a node cannot mutate another node's result."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field

Action = Literal["ALLOW", "STEP_UP", "BLOCK"]  # same literal as api.schemas.Action
# Signal-agent subset of api.schemas.AgentName (names must match it exactly).
SignalAgent = Literal["login_sentinel", "device", "transaction", "support_channel"]
MatchBand = Literal["high", "mid", "low"]  # §7: High >= 0.75, Mid 0.50-0.75, else no boost
CaseStatus = Literal["open", "decided", "confirmed", "dismissed"]  # §5 cases.status
Unit = Annotated[float, Field(ge=0.0, le=1.0)]


class _Frozen(BaseModel):
    model_config = ConfigDict(frozen=True)


class PatternHit(_Frozen):
    """One promoted fingerprint returned by the pre-score context_search on si-patterns."""

    pattern_id: str
    meko_memory_id: str | None = None
    match_quality: Unit
    band: MatchBand


class Score(_Frozen):
    """§7: score(event, profile, pattern_hits) -> Score(base, boost, final, features, reasons[])."""

    base: Unit
    boost: Unit
    final: Unit  # min(1, base + boost)
    features: dict[str, Any] = Field(default_factory=dict)
    reasons: list[str] = Field(default_factory=list)  # short human strings, reused by explain view
    matched_pattern_ids: list[str] = Field(default_factory=list)  # §5 scores.matched_pattern_ids


class ScoredEvent(_Frozen):
    """A signal agent's output for one event; mirrors a §5 `scores` row."""

    run_id: str
    event_id: str
    user_id: str
    agent: SignalAgent
    ts: datetime
    day: int
    score: Score


class Signal(_Frozen):
    """A ScoredEvent with final >= signal threshold, written to si-signals (§6 signal memory)."""

    scored: ScoredEvent
    summary: str
    meko_memory_id: str | None = None

    def memory_text(self) -> str:
        """§6 signal memory text format (structured for hybrid search)."""
        s = self.scored
        feats = ", ".join(f"{k}={v}" for k, v in s.score.features.items())
        return (
            f"RISK SIGNAL | user={s.user_id} | agent={s.agent} | day={s.day} | score={s.score.final:.2f}"
            f" | event={s.event_id} | at={s.ts:%H:%M}\n"  # two logins with the same features stay distinct
            f"features: {feats}\n"
            f"summary: {self.summary}"
        )


class AccountRisk(_Frozen):
    """§7.5: risk = 1 - prod(1 - final_i) over the account's signals in the rolling 24 h window."""

    user_id: str
    as_of: datetime
    risk: Unit
    signal_event_ids: list[str] = Field(default_factory=list)


class Case(_Frozen):
    """§5 `cases` row; opened when AccountRisk.risk >= case-open threshold."""

    case_id: str
    run_id: str
    user_id: str
    opened_at: datetime
    trigger_event_id: str
    risk_at_open: Unit
    status: CaseStatus = "open"


class CaseDecision(BaseModel):
    """§7.5 Case Analyst prompt contract RETURN JSON, validated strictly (unknown keys rejected)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    action: Action
    confidence: Unit
    why_plain: str  # "<= 3 sentences a non-engineer understands" (not enforced by schema)
    evidence_ids: list[str]
    steps_considered: list[str]
    what_would_change_my_mind: str


class DecisionRecord(_Frozen):
    """What `record` persists: the decision plus §5 `decisions` columns and the llm_error flag."""

    case_id: str
    run_id: str
    decision: CaseDecision
    # BLOCK only: which case_analyst.block_reason rule allowed it (None for ALLOW / STEP_UP).
    block_reason: str | None = None
    # Promoted fingerprints the analyst saw at the High band, whatever the action.
    matched_pattern_ids: list[str] = Field(default_factory=list)
    llm_error: bool = False  # True -> decision is the STEP_UP fallback (§7.5 guardrail)
    decided_at: datetime
    meko_conversation_id: str | None = None
    meko_artifact_hash: str | None = None  # set for non-ALLOW
    tokens_in: int = 0
    tokens_out: int = 0
    latency_ms: int = 0


class Infrastructure(_Frozen):
    asn: int | None = None
    ip_prefix: str | None = None  # e.g. "185.22.14.0/24"
    ua_family: str | None = None
    device_fp: str | None = None


class FingerprintDraft(_Frozen):
    """§6 attacker fingerprint memory (si-patterns), drafted by the Librarian then promoted."""

    pattern_id: str  # "fp_cs02"
    type: str  # campaign type, e.g. "credential_stuffing"
    confirmed_cases: int = Field(ge=0)
    first_seen_day: int = Field(ge=1, le=5)
    infrastructure: Infrastructure
    behaviour: str
    response: str
    evidence_case_ids: list[str] = Field(default_factory=list)
    # Distinct victims behind those cases, for the §7.6 guardrail: one account can open a case a day,
    # so a two-day attack on one victim gave 2 cases. Empty on drafts written before this field.
    evidence_user_ids: list[str] = Field(default_factory=list)
    attack_ip_flag: bool = False  # for the §7.6 promotion guardrail

    def memory_text(self) -> str:
        i = self.infrastructure
        infra = ", ".join(f"{k}={v}" for k, v in i.model_dump(exclude_none=True).items())
        return (
            f"ATTACKER FINGERPRINT {self.pattern_id} | type={self.type} | "
            f"confirmed_cases={self.confirmed_cases} | first_seen=day{self.first_seen_day}\n"
            f"infrastructure: {infra}\n"
            f"behaviour: {self.behaviour}\n"
            f"response: {self.response}\n"
            f"evidence: cases {', '.join(self.evidence_case_ids)}"
        )
