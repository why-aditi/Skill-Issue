"""Benchmark metrics from ground truth (spec §11). Pure functions on plain data + a thin DB loader.

Definitions used (documented here so the README methodology note can cite them):
- A campaign's takeover point = its earliest event with truth.is_takeover_point.
- A campaign is caught when a STEP_UP/BLOCK decision on one of its victims (users it touched) is
  made at/after the campaign's first event and strictly before the takeover point.
- Lead time = number of the campaign's events with decision_ts < ts <= takeover_ts (so caught => >= 1);
  a missed campaign scores 0. Campaigns with no takeover point count as caught if any such decision exists.
- False-positive rate = benign accounts with a STEP_UP/BLOCK / benign accounts with any case.

CLI: python -m bench.score --run-id X
"""

from __future__ import annotations

import argparse
import math
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from statistics import mean
from typing import Any

import yaml

from data.schema import Event

CAMPAIGNS_YAML = Path(__file__).resolve().parent.parent / "data" / "campaigns.yaml"
ESCALATE = {"STEP_UP", "BLOCK"}


@dataclass(frozen=True)
class Dec:
    user_id: str
    action: str
    decided_at: datetime
    latency_ms: int = 0
    block_reason: str | None = None  # decisions.block_reason (BLOCK only; None on rows from before 0002)
    pattern_ids: tuple[str, ...] = ()  # decisions.matched_pattern_ids: promoted High-band fingerprints


@dataclass(frozen=True)
class CampaignResult:
    campaign_id: str
    day: int  # day of the takeover point (or first event if none)
    caught: bool
    lead_time: int


MetricRow = tuple[str, float, int | None]  # name, value, day


def returning_campaigns(path: Path = CAMPAIGNS_YAML) -> set[str]:
    """Campaign ids with `returns_of` in data/campaigns.yaml (list, or {campaigns: [...]})."""
    if not path.exists():
        return set()
    doc: Any = yaml.safe_load(path.read_text()) or []
    items = doc.get("campaigns", []) if isinstance(doc, dict) else doc
    return {
        str(c.get("id") or c.get("campaign_id")) for c in items if isinstance(c, dict) and c.get("returns_of")
    }


def campaign_results(events: list[Event], decisions: list[Dec]) -> list[CampaignResult]:
    by_campaign: dict[str, list[Event]] = defaultdict(list)
    for e in events:
        if e.truth.campaign_id and e.truth.is_attack:
            by_campaign[e.truth.campaign_id].append(e)
    escalations = sorted((d for d in decisions if d.action in ESCALATE), key=lambda d: d.decided_at)
    out = []
    for cid, evs in sorted(by_campaign.items()):
        evs.sort(key=lambda e: (e.ts, e.event_id))
        victims = {e.user_id for e in evs}
        takeover = next((e for e in evs if e.truth.is_takeover_point), None)
        first = next((d for d in escalations if d.user_id in victims and d.decided_at >= evs[0].ts), None)
        if takeover is None:
            out.append(CampaignResult(cid, evs[0].day, first is not None, 0))
            continue
        caught = first is not None and first.decided_at < takeover.ts
        lead = sum(1 for e in evs if first and first.decided_at < e.ts <= takeover.ts) if caught else 0
        out.append(CampaignResult(cid, takeover.day, caught, lead))
    return out


def false_positive_rate(events: list[Event], decisions: list[Dec], case_users: set[str]) -> float:
    attacked = {e.user_id for e in events if e.truth.is_attack}
    benign_cased = case_users - attacked
    if not benign_cased:
        return 0.0
    flagged = {d.user_id for d in decisions if d.action in ESCALATE} & benign_cased
    return len(flagged) / len(benign_cased)


def percentile(values: list[int], p: float) -> float:
    """Nearest-rank percentile; 0.0 for no values."""
    if not values:
        return 0.0
    s = sorted(values)
    return float(s[max(0, math.ceil(p / 100 * len(s)) - 1)])


def band(q: float | None) -> str:
    if q is None:
        return "none"
    return "high" if q >= 0.75 else "medium" if q >= 0.50 else "low"  # spec §7 match bands


def compute_metrics(
    events: list[Event],
    decisions: list[Dec],
    case_users: set[str],
    llm_calls: list[tuple[int, int]],  # (tokens_in, tokens_out)
    meko_calls: list[tuple[str, float | None]],  # (tool, match_quality)
    returning: set[str] | None = None,
) -> list[MetricRow]:
    results = campaign_results(events, decisions)
    ret = returning if returning is not None else returning_campaigns()
    ret_results = [r for r in results if r.campaign_id.endswith("r") or r.campaign_id in ret]
    total_tokens = sum(i + o for i, o in llm_calls)
    rows: list[MetricRow] = [
        ("campaigns", float(len(results)), None),
        ("caught_before_takeover", sum(r.caught for r in results) / len(results) if results else 0.0, None),
        ("lead_time_mean", mean(r.lead_time for r in results) if results else 0.0, None),
        ("returning_lead_time_mean", mean(r.lead_time for r in ret_results) if ret_results else 0.0, None),
        ("false_positive_rate", false_positive_rate(events, decisions, case_users), None),
        ("total_tokens", float(total_tokens), None),
        ("tokens_per_decision", total_tokens / len(decisions) if decisions else 0.0, None),
        ("llm_calls_per_100_events", 100 * len(llm_calls) / len(events) if events else 0.0, None),
        ("latency_p50_ms", percentile([d.latency_ms for d in decisions], 50), None),
        ("latency_p95_ms", percentile([d.latency_ms for d in decisions], 95), None),
    ]
    bands: dict[str, int] = defaultdict(int)
    for tool, q in meko_calls:
        if "search" in tool:
            bands[band(q)] += 1
    rows += [(f"meko_searches_{b}", float(bands[b]), None) for b in ("high", "medium", "low", "none")]
    by_day: dict[int, list[int]] = defaultdict(list)
    for r in results:
        by_day[r.day].append(r.lead_time)
    rows += [("lead_time", float(mean(v)), d) for d, v in sorted(by_day.items())]
    return rows


# ---- thin DB layer --------------------------------------------------------
def score_run(run_id: str) -> list[MetricRow]:
    """Load a run from Postgres, compute metrics, replace its rows in `metrics`."""
    from sqlalchemy import delete, select

    from api.db import Case, Decision, EventRow, LlmCall, MekoCall, Metric, Run, SessionLocal
    from sim.replayer import row_to_event

    with SessionLocal() as s:
        if s.get(Run, run_id) is None:
            raise SystemExit(f"run {run_id} not found in runs")
        events = [row_to_event(r) for r in s.scalars(select(EventRow))]
        decs = [
            Dec(u, a, t, lat)
            for u, a, t, lat in s.execute(
                select(Case.user_id, Decision.action, Decision.decided_at, Decision.latency_ms)
                .join(Case, Case.case_id == Decision.case_id)
                .where(Decision.run_id == run_id)
            )
        ]
        case_users = set(s.scalars(select(Case.user_id).where(Case.run_id == run_id)))
        llm = [
            (i, o)
            for i, o in s.execute(
                select(LlmCall.tokens_in, LlmCall.tokens_out).where(LlmCall.run_id == run_id)
            )
        ]
        meko = [
            (t, q)
            for t, q in s.execute(
                select(MekoCall.tool, MekoCall.match_quality).where(MekoCall.run_id == run_id)
            )
        ]
        rows = compute_metrics(events, decs, case_users, llm, meko)
        s.execute(delete(Metric).where(Metric.run_id == run_id))
        s.add_all(Metric(run_id=run_id, name=n, value=v, day=d) for n, v, d in rows)
        s.commit()
    return rows


def main() -> None:
    ap = argparse.ArgumentParser(description="Compute §11 metrics for a run and write them to `metrics`.")
    ap.add_argument("--run-id", required=True)
    for name, value, day in score_run(ap.parse_args().run_id):
        print(f"{name}{'' if day is None else f'[day {day}]'}\t{value:.4g}")


if __name__ == "__main__":
    main()
