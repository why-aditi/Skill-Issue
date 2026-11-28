"""Plug points for Aditi's agents/ + meko/ code. The API keeps its fallbacks in api/main.py for when a
hook returns None. Imports are lazy so the API starts without the agent stack loaded."""

from __future__ import annotations

import asyncio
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
    case_analyst, librarian); use the same names in scores.agent rows (ScoreOut validates them)."""
    from agents.pipeline import build_pipeline_from_env

    return build_pipeline_from_env(run_id, mode, bus)


def meko_trace(case_id: str, meko_conversation_id: str | None) -> CaseTrace | None:
    """Build the plain-English trace from the Meko conversation. None -> Postgres-only fallback."""
    from agents import trace

    return trace.meko_trace(case_id, meko_conversation_id)


def case_artifact(case_id: str, meko_artifact_hash: str | None) -> dict[str, Any] | None:
    """Fetch the case file via Meko artifact_get. None -> JSON case file built from Postgres."""
    from agents import trace

    return trace.case_artifact(case_id, meko_artifact_hash)


def on_verdict(case_id: str, verdict: Literal["confirmed", "dismissed"]) -> None:
    """Analyst verdict from the UI; confirmed takeovers feed the Pattern Librarian (draft fingerprint)."""
    from agents import librarian

    librarian.on_verdict(case_id, verdict)


def resume_case(case_id: str) -> dict[str, Any] | None:
    """Resume a killed Case Analyst workflow from its Meko trace. None -> 501."""
    from agents import case_analyst

    return case_analyst.resume_case(case_id)


def promote_pattern(pattern_id: str, meko_memory_id: str | None) -> None:
    """On approve: memory_promote the fingerprint so field agents see it (then set status=promoted)."""
    from agents import librarian

    librarian.promote_pattern(pattern_id, meko_memory_id)


def reject_pattern(pattern_id: str, meko_memory_id: str | None) -> None:
    """On reject: delete/archive the draft fingerprint memory in Meko."""
    from agents import librarian

    librarian.reject_pattern(pattern_id, meko_memory_id)


def meko_status() -> Literal["ok", "down", "unconfigured"]:
    """Ping Meko with the configured identities. Only called when Meko keys are set."""
    from meko.client import MekoClient

    async def ping_both() -> bool:
        clients = [MekoClient.from_env("librarian"), MekoClient.from_env("field")]
        return all(await asyncio.gather(*(c.ping() for c in clients)))

    try:
        return "ok" if asyncio.run(ping_both()) else "down"
    except Exception:  # ponytail: any failure to reach Meko reads as down; details are in the logs
        return "down"


def quota() -> dict[str, int | None]:
    """Remaining Meko retrievals / conversation writes per identity (from the meko/ quota meter)."""
    from meko.quota import get_meter

    return get_meter().snapshot()
