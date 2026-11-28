"""Per-run event pipeline: signal agents -> aggregator -> case opening -> Case Analyst (spec §3).

`pipeline` matches `api.hooks.pipeline(run_id, mode, bus) -> OnEvent | None`; wiring it into
api/hooks.py is a one-line change left to the API owner.

SKELETON (Phase 1): pattern check, memory_add, Postgres rows and Meko calls are not wired; with
the stub scorers every event scores 0, so only `event_scored` is published.
"""

from __future__ import annotations

from agents.aggregator import Aggregator, should_open_case
from agents.case_analyst import build_case_analyst
from agents.config import AgentsConfig, get_config
from agents.contracts import Case, ScoredEvent, Signal
from agents.ports import LLMPort, MekoPort
from agents.scorers import Scorer, device, login_sentinel, support, transaction
from data.schema import Event
from sim.bus import EventBus
from sim.replayer import OnEvent

SCORERS: tuple[Scorer, ...] = (login_sentinel, device, transaction, support)


def pipeline(
    run_id: str,
    mode: str,
    bus: EventBus,
    *,
    cfg: AgentsConfig | None = None,
    meko: MekoPort | None = None,
    llm: LLMPort | None = None,
) -> OnEvent | None:
    """Return the per-event coroutine for this run. `mode` is "meko" or "baseline" (baseline will
    skip Meko pattern checks in Phase 2)."""
    cfg = cfg or get_config()
    agg = Aggregator(cfg)
    analyst = build_case_analyst(cfg, meko=meko, llm=llm)
    open_cases: set[str] = set()

    async def on_event(event: Event) -> None:
        for mod in SCORERS:
            if event.type not in mod.EVENT_TYPES:
                continue
            s = mod.score(event, None, [], [], cfg)  # Phase 2: profile, pattern hits, history
            scored = ScoredEvent(
                run_id=run_id,
                event_id=event.event_id,
                user_id=event.user_id,
                agent=mod.AGENT,
                ts=event.ts,
                day=event.day,
                score=s,
            )
            bus.publish("event_scored", scored.model_dump(mode="json"))
            if s.final < cfg.thresholds.signal_write:
                continue
            sig = Signal(scored=scored, summary="; ".join(s.reasons))
            bus.publish("signal_written", sig.model_dump(mode="json"))
            risk = agg.add(sig)
            if should_open_case(risk, cfg) and event.user_id not in open_cases:
                open_cases.add(event.user_id)
                case = Case(
                    case_id=f"c_{run_id}_{len(open_cases):03d}",
                    run_id=run_id,
                    user_id=event.user_id,
                    opened_at=event.ts,
                    trigger_event_id=event.event_id,
                    risk_at_open=risk.risk,
                )
                bus.publish("case_opened", case.model_dump(mode="json"))
                out = await analyst.ainvoke({"case": case, "run_id": run_id})
                bus.publish("decision", out["record"].model_dump(mode="json"))

    return on_event
