"""End-to-end bench harness (spec §13 e2e layer; Build Phases Phase 2 go/no-go gate).

Replays the whole event stream in-process at instant speed through `api.hooks.pipeline`, then
reads that run's decisions / cases / llm_calls back from Postgres and scores them with bench/score.py.

Definitions on top of bench/score.py:
- Decoy campaigns (truth.campaign_id set, is_attack false) count toward the 15 and are "caught"
  when none of their users got STEP_UP/BLOCK (they are benign look-alikes).
- Benign account = a user with no attack event. "Benign blocks" = such users with a BLOCK;
  "benign escalated" = such users with STEP_UP or BLOCK.
- A returning campaign is caught earlier when it is caught before takeover and needed strictly
  fewer of its own events before the first escalation than its original did (missed original = inf).

CLI: python -m bench.run_e2e            # §13 thresholds
     python -m bench.run_e2e --gate     # Phase 2 go/no-go gate
Exit 0 pass, 1 fail, 2 pipeline not wired yet (api.hooks.pipeline returned None).
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

import yaml

from bench.score import CAMPAIGNS_YAML, ESCALATE, CampaignResult, Dec, MetricRow, campaign_results, score_run
from data.schema import Event
from sim.bus import EventBus
from sim.replayer import OnEvent, Replayer, load_events

Pipeline = Callable[[str, str, EventBus], OnEvent | None]


class PipelineMissing(RuntimeError):
    """api.hooks.pipeline is still the no-op (returns None): nothing to evaluate."""


@dataclass
class E2EResult:
    run_id: str
    total_campaigns: int
    caught: int  # attack campaigns caught before takeover + decoys left alone
    benign_blocked: int
    benign_escalated: int
    returning: dict[str, tuple[int | None, int | None]]  # return id -> (orig events-to-catch, return's)
    llm_calls: int
    decisions: int
    campaigns: list[CampaignResult] = field(default_factory=list)
    metrics: list[MetricRow] = field(default_factory=list)

    @property
    def returning_earlier(self) -> int:
        return sum(r is not None and (o is None or r < o) for o, r in self.returning.values())


def returns_of(path: Path = CAMPAIGNS_YAML) -> dict[str, str]:
    doc: Any = yaml.safe_load(path.read_text()) if path.exists() else {}
    items = doc.get("campaigns", []) if isinstance(doc, dict) else doc or []
    return {str(c["id"]): str(c["returns_of"]) for c in items if isinstance(c, dict) and c.get("returns_of")}


def events_to_catch(events: list[Event], decisions: list[Dec]) -> dict[str, int | None]:
    """Per attack campaign: how many of its events happened up to the first escalation that caught it
    before takeover (same rule as score.campaign_results); None if missed."""
    escalations = sorted((d for d in decisions if d.action in ESCALATE), key=lambda d: d.decided_at)
    out: dict[str, int | None] = {}
    for cid in {e.truth.campaign_id for e in events if e.truth.is_attack and e.truth.campaign_id}:
        evs = sorted((e for e in events if e.truth.campaign_id == cid), key=lambda e: (e.ts, e.event_id))
        victims = {e.user_id for e in evs}
        takeover = next((e for e in evs if e.truth.is_takeover_point), None)
        first = next((d for d in escalations if d.user_id in victims and d.decided_at >= evs[0].ts), None)
        if first is None or (takeover is not None and first.decided_at >= takeover.ts):
            out[cid] = None
        else:
            out[cid] = sum(e.ts <= first.decided_at for e in evs)
    return out


def evaluate(
    run_id: str,
    events: list[Event],
    decisions: list[Dec],
    llm_calls: int,
    metrics: list[MetricRow] | None = None,
    returns: dict[str, str] | None = None,
) -> E2EResult:
    results = campaign_results(events, decisions)
    escalated = {d.user_id for d in decisions if d.action in ESCALATE}
    blocked = {d.user_id for d in decisions if d.action == "BLOCK"}
    attacked = {e.user_id for e in events if e.truth.is_attack}
    benign = {e.user_id for e in events} - attacked
    attack_ids = {r.campaign_id for r in results}
    decoys = {e.truth.campaign_id for e in events if e.truth.campaign_id} - attack_ids
    decoys_ok = sum(not ({e.user_id for e in events if e.truth.campaign_id == d} & escalated) for d in decoys)
    seen = events_to_catch(events, decisions)
    rets = returns if returns is not None else returns_of()
    return E2EResult(
        run_id=run_id,
        total_campaigns=len(results) + len(decoys),
        caught=sum(r.caught for r in results) + decoys_ok,
        benign_blocked=len(blocked & benign),
        benign_escalated=len(escalated & benign),
        returning={r: (seen.get(o), seen[r]) for r, o in sorted(rets.items()) if r in seen},
        llm_calls=llm_calls,
        decisions=len(decisions),
        campaigns=results,
        metrics=metrics or [],
    )


def _load(run_id: str) -> tuple[list[Dec], int]:
    from sqlalchemy import func, select

    from api.db import Case, Decision, LlmCall, SessionLocal

    with SessionLocal() as s:
        decs = [
            Dec(u, a, t, lat)
            for u, a, t, lat in s.execute(
                select(Case.user_id, Decision.action, Decision.decided_at, Decision.latency_ms)
                .join(Case, Case.case_id == Decision.case_id)
                .where(Decision.run_id == run_id)
            )
        ]
        n_llm = s.scalar(select(func.count()).select_from(LlmCall).where(LlmCall.run_id == run_id)) or 0
    return decs, n_llm


async def run_e2e(mode: str = "meko", pipeline: Pipeline | None = None, seed: int = 42) -> E2EResult:
    """One full replay of Postgres `events` (instant speed) through the pipeline, scored."""
    from api import hooks
    from api.db import Run, SessionLocal

    events = await asyncio.to_thread(load_events)
    run_id = f"e2e_{uuid4().hex[:8]}"
    with SessionLocal() as s:
        s.add(Run(run_id=run_id, mode=mode, seed=seed, started_at=datetime.now(UTC), config={"e2e": True}))
        s.commit()
    bus = EventBus()
    on_event = (pipeline or hooks.pipeline)(run_id, mode, bus)
    if on_event is None:
        with SessionLocal() as s:
            s.delete(s.get_one(Run, run_id))
            s.commit()
        raise PipelineMissing("api.hooks.pipeline returned None (still the no-op)")
    await Replayer(events, bus, speed=0, on_event=on_event, max_sleep=0).run()
    with SessionLocal() as s:
        s.get_one(Run, run_id).ended_at = datetime.now(UTC)
        s.commit()
    metrics = score_run(run_id)
    decs, n_llm = _load(run_id)
    return evaluate(run_id, events, decs, n_llm, metrics)


def spec13_failures(r: E2EResult) -> list[str]:
    """§13 nightly e2e: >=12/15 caught, <=2 benign blocks, all 5 returning caught earlier."""
    fails = []
    if r.caught < 12:
        fails.append(f"caught {r.caught}/{r.total_campaigns} < 12")
    if r.benign_blocked > 2:
        fails.append(f"benign blocks {r.benign_blocked} > 2")
    if r.returning_earlier < 5:
        fails.append(f"returning caught earlier {r.returning_earlier}/{len(r.returning)} < 5")
    return fails


def gate_failures(r: E2EResult) -> list[str]:
    """Phase 2 go/no-go: >=10/15 caught, >=3/5 returning earlier, <=3 benign stepped up/blocked,
    <150 LLM calls."""
    fails = []
    if r.caught < 10:
        fails.append(f"caught {r.caught}/{r.total_campaigns} < 10")
    if r.returning_earlier < 3:
        fails.append(f"returning caught earlier {r.returning_earlier}/{len(r.returning)} < 3")
    if r.benign_escalated > 3:
        fails.append(f"benign stepped up/blocked {r.benign_escalated} > 3")
    if r.llm_calls >= 150:
        fails.append(f"llm calls {r.llm_calls} >= 150")
    return fails


def report(r: E2EResult, fails: list[str], title: str) -> str:
    lines = [
        f"{title} — run {r.run_id}",
        f"  caught before takeover   {r.caught}/{r.total_campaigns}",
        f"  returning caught earlier {r.returning_earlier}/{len(r.returning)}  "
        + ", ".join(f"{k}: {o}->{n}" for k, (o, n) in r.returning.items()),
        f"  benign blocked           {r.benign_blocked}",
        f"  benign stepped up/blocked {r.benign_escalated}",
        f"  llm calls                {r.llm_calls}  (decisions {r.decisions})",
        f"  missed: {', '.join(c.campaign_id for c in r.campaigns if not c.caught) or '-'}",
        "  PASS" if not fails else "  FAIL: " + "; ".join(fails),
    ]
    return "\n".join(lines)


def main() -> None:
    ap = argparse.ArgumentParser(description="Full 5-day replay through api.hooks.pipeline, scored.")
    ap.add_argument("--gate", action="store_true", help="check the Phase 2 go/no-go gate instead of §13")
    ap.add_argument("--mode", default="meko", choices=["meko", "baseline"])
    args = ap.parse_args()
    try:
        r = asyncio.run(run_e2e(args.mode))
    except PipelineMissing as e:
        print(f"SKIP: {e}")
        sys.exit(2)
    fails = gate_failures(r) if args.gate else spec13_failures(r)
    print(report(r, fails, "Phase 2 go/no-go gate" if args.gate else "§13 end-to-end"))
    sys.exit(1 if fails else 0)


if __name__ == "__main__":
    main()
