"""Bridge between agents/ and the API: agents publish their own contract models (agents/contracts.py);
this bus wrapper persists the matching Postgres rows (§5) and republishes the SSE shapes the web reads
(api.schemas.SSE_PAYLOADS). agents/ stays free of api/ and DB code."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from api.db import Case, Decision, ScoreRow, SessionLocal
from api.schemas import CaseSummary, DecisionEvent, ScoreOut, SignalWritten
from sim.bus import EventBus

# agents/contracts.SignalAgent -> api.schemas.AgentName
AGENT_NAMES = {"support": "support_channel"}


def _agent(name: str) -> str:
    return AGENT_NAMES.get(name, name)


class PersistingBus:
    """Looks like EventBus to agents/pipeline.py (only `publish` is used)."""

    def __init__(self, bus: EventBus, run_id: str) -> None:
        self.bus = bus
        self.run_id = run_id
        self.case_users: dict[str, str] = {}  # case_id -> user_id, for decision payloads
        self.n_decisions = 0

    def publish(self, name: str, data: dict[str, Any]) -> None:
        handler = getattr(self, f"_{name}", None)
        self.bus.publish(name, handler(data) if handler else data)

    def _event_scored(self, d: dict[str, Any]) -> dict[str, Any]:
        s = d["score"]
        out = ScoreOut(
            event_id=d["event_id"],
            agent=_agent(d["agent"]),  # validated by ScoreOut
            base_score=s["base"],
            pattern_boost=s["boost"],
            final_score=s["final"],
            features={**s.get("features", {}), "reasons": s.get("reasons", [])},
            matched_pattern_ids=s.get("matched_pattern_ids", []),
        )
        with SessionLocal.begin() as db:
            db.add(ScoreRow(run_id=self.run_id, **out.model_dump(exclude={"agent"}), agent=out.agent))
        return out.model_dump(mode="json")

    def _signal_written(self, d: dict[str, Any]) -> dict[str, Any]:
        sc = d["scored"]
        return SignalWritten(
            event_id=sc["event_id"],
            user_id=sc["user_id"],
            agent=_agent(sc["agent"]),
            final_score=sc["score"]["final"],
            meko_memory_id=d.get("meko_memory_id"),
        ).model_dump(mode="json")

    def _case_opened(self, d: dict[str, Any]) -> dict[str, Any]:
        opened = datetime.fromisoformat(d["opened_at"])
        with SessionLocal.begin() as db:
            db.add(
                Case(
                    case_id=d["case_id"],
                    run_id=self.run_id,
                    user_id=d["user_id"],
                    opened_at=opened,
                    trigger_event_id=d["trigger_event_id"],
                    risk_at_open=d["risk_at_open"],
                    status="open",
                )
            )
        self.case_users[d["case_id"]] = d["user_id"]
        day = 1 + (opened - datetime(2026, 1, 1, tzinfo=opened.tzinfo)).days  # Day 1 = 2026-01-01
        return CaseSummary(
            case_id=d["case_id"],
            run_id=self.run_id,
            user_id=d["user_id"],
            opened_at=opened,
            day=day,
            risk_at_open=d["risk_at_open"],
            status="open",
            action=None,
        ).model_dump(mode="json")

    def _decision(self, d: dict[str, Any]) -> dict[str, Any]:
        self.n_decisions += 1
        dec = d["decision"]
        row = Decision(
            decision_id=f"d_{d['case_id']}_{self.n_decisions}",
            case_id=d["case_id"],
            run_id=self.run_id,
            action=dec["action"],
            confidence=dec["confidence"],
            decided_at=datetime.fromisoformat(d["decided_at"]),
            meko_conversation_id=d.get("meko_conversation_id"),
            meko_artifact_hash=d.get("meko_artifact_hash"),
            tokens_in=d.get("tokens_in", 0),
            tokens_out=d.get("tokens_out", 0),
            latency_ms=d.get("latency_ms", 0),
        )
        with SessionLocal.begin() as db:
            db.add(row)
            case = db.get(Case, d["case_id"])
            if case is not None:
                case.status = "decided"
        return DecisionEvent(
            decision_id=row.decision_id,
            action=row.action,
            confidence=row.confidence,
            decided_at=row.decided_at,
            meko_conversation_id=row.meko_conversation_id,
            meko_artifact_hash=row.meko_artifact_hash,
            tokens_in=row.tokens_in,
            tokens_out=row.tokens_out,
            latency_ms=row.latency_ms,
            case_id=d["case_id"],
            user_id=self.case_users.get(d["case_id"], ""),
        ).model_dump(mode="json")
