"""Plug points for Aditi's agents/ + meko/ code. Every hook is a typed no-op today; the API
works without them (fallbacks in api/main.py). Replace the body, keep the signature."""

from __future__ import annotations

from typing import Any, Literal

from api.schemas import CaseTrace
from sim.bus import EventBus
from sim.replayer import OnEvent


def pipeline(run_id: str, mode: str, bus: EventBus) -> OnEvent | None:
    """Return the per-event coroutine for this run (signal agents -> case opening -> Case Analyst).
    It is awaited for each replayed event before the next one; publish `event_scored`,
    `signal_written`, `case_opened`, `decision`, ... on `bus` and write scores/cases/decisions rows.
    Nightly Librarian work can watch the bus for `day_end`.

    Payload contract: publish `bus.publish(name, Model(...).model_dump(mode="json"))` with the model
    from `api.schemas.SSE_PAYLOADS` (the web parses these exact shapes):
      event_scored -> ScoreOut          signal_written -> SignalWritten   case_opened -> CaseSummary
      decision -> DecisionEvent         pattern_drafted / pattern_promoted -> PatternOut
      selflearn_result -> SelfLearnOut  (`event`, `day_end`, `run_end` are published by the replayer)
    `agent` fields must be an `AgentName` (login_sentinel, device, transaction, support_channel,
    case_analyst, librarian); use the same names in scores.agent rows (ScoreOut validates them).

    Wired to agents.pipeline through api.agent_bridge.PersistingBus, which writes the scores/cases/
    decisions rows and republishes agents/ contract models in the SSE shapes above."""
    from agents.pipeline import pipeline as agents_pipeline  # lazy: keeps api import light
    from api.agent_bridge import PersistingBus

    return agents_pipeline(run_id, mode, PersistingBus(bus, run_id))  # type: ignore[arg-type]


def meko_trace(case_id: str, meko_conversation_id: str | None) -> CaseTrace | None:
    """Build the plain-English trace from the Meko conversation. None -> Postgres-only fallback."""
    return None


def case_artifact(case_id: str, meko_artifact_hash: str | None) -> dict[str, Any] | None:
    """Fetch the case file via Meko artifact_get. None -> JSON case file built from Postgres."""
    return None


def on_verdict(case_id: str, verdict: Literal["confirmed", "dismissed"]) -> None:
    """Analyst verdict from the UI; confirmed takeovers feed the Pattern Librarian (draft fingerprint)."""


def resume_case(case_id: str) -> dict[str, Any] | None:
    """Resume a killed Case Analyst workflow from its Meko trace. None -> 501."""
    return None


def promote_pattern(pattern_id: str, meko_memory_id: str | None) -> None:
    """On approve: memory_promote the fingerprint so field agents see it (then set status=promoted)."""


def reject_pattern(pattern_id: str, meko_memory_id: str | None) -> None:
    """On reject: delete/archive the draft fingerprint memory in Meko."""


def meko_status() -> Literal["ok", "down", "unconfigured"]:
    """Ping Meko with the configured identities. Only called when Meko keys are set."""
    return "unconfigured"


def quota() -> dict[str, int | None]:
    """Remaining Meko retrievals / conversation writes per identity (from the meko/ quota meter)."""
    return {"librarian_retrievals": None, "field_retrievals": None, "conversation_writes": None}
