"""End-to-end bench harness (spec §13 e2e layer; Build Phases Phase 2 go/no-go gate).

Replays the whole event stream in-process at instant speed through `api.hooks.pipeline`, then
reads that run's decisions / cases / llm_calls back from Postgres and scores them with bench/score.py.

Definitions on top of bench/score.py (docs/methodology.md, "Acceptance thresholds"):
- Decoy campaigns (truth.campaign_id set, is_attack false) count toward the 15 and are "caught"
  when none of their users got STEP_UP/BLOCK (they are benign look-alikes).
- Benign account = a user with no attack event. "Benign blocks" = such users with a BLOCK;
  "benign escalated" = such users with STEP_UP or BLOCK.
- A returning campaign is "stopped by memory" when all of these hold:
  1. its original was not blocked (no BLOCK on the original's victims during the original), or every
     BLOCK on the original was memory's doing within it: the fingerprint reason, on a fingerprint
     learned in this run from another victim of the same original (a fraud ring);
  2. the return got a BLOCK on one of its victims before its takeover point;
  3. that BLOCK's recorded policy reason is the promoted High-band fingerprint (not money movement);
  4. one of that BLOCK's matched fingerprints was learned in this run from a case on the original's
     victims (patterns.source_case_ids -> cases of this run);
  5. in the baseline (no-Meko) run, the same return was not blocked (nor, under 1's second branch,
     the original).
- "Caught earlier" (fewer of its own events before the first escalation than its original) is still
  reported for information; it cannot be beaten when the original is caught at its first event.

CLI: python -m bench.run_e2e --gate --with-baseline        # baseline run, then Meko run, gate
     python -m bench.run_e2e --gate --baseline-run-id B     # Meko run, compared with stored run B
     python -m bench.run_e2e --gate --run-id R --baseline-run-id B   # score stored runs, no replay
     python -m bench.run_e2e                                # §13 thresholds (same baseline options)
Scoring a stored run reads the current `events` table, so it must hold the data that run replayed.
Exit 0 pass, 1 fail, 2 pipeline not wired yet (api.hooks.pipeline returned None).
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field, replace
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

# Must equal agents.case_analyst.FINGERPRINT_REASON (checked in tests; not imported to keep bench light).
FINGERPRINT_REASON = "promoted fingerprint at High band"
_RANK = {"ALLOW": 0, "STEP_UP": 1, "BLOCK": 2}


class PipelineMissing(RuntimeError):
    """api.hooks.pipeline is still the no-op (returns None): nothing to evaluate."""


@dataclass(frozen=True)
class ReturnResult:
    """One returning campaign scored against its original (see "stopped by memory" above)."""

    return_id: str
    original_id: str
    original_action: str | None  # strongest action on the original's victims during the original
    return_action: str | None  # strongest action on the return's victims before its takeover
    return_reason: str | None  # block_reason of the return's best BLOCK; None if not recorded / no BLOCK
    fingerprint_ids: tuple[str, ...] = ()  # that BLOCK's fingerprints learned from the original
    baseline_action: str | None = None  # return_action in the baseline run
    has_baseline: bool = False
    # Every BLOCK on the original was memory's doing within the original itself: the fingerprint reason,
    # on a fingerprint learned in this run from ANOTHER victim of the same original (a fraud ring).
    original_blocked_by_memory: bool = False
    baseline_original_action: str | None = None  # original_action in the baseline run

    def failed_rules(self) -> list[str]:
        """Why this return does not count as stopped by memory (empty: it counts)."""
        out = []
        if self.original_action == "BLOCK" and not self.original_blocked_by_memory:
            out.append("original already blocked, and not by a fingerprint learned from its own victims")
        if self.original_blocked_by_memory and self.has_baseline and self.baseline_original_action == "BLOCK":
            out.append("baseline blocked the original too")
        if self.return_action != "BLOCK":
            out.append(f"return got {self.return_action or 'nothing'} before takeover, not BLOCK")
        elif self.return_reason is None:
            out.append("BLOCK reason not recorded (decision row from before migration 0002)")
        elif self.return_reason != FINGERPRINT_REASON:
            out.append(f"BLOCK was for {self.return_reason!r}, not the fingerprint")
        elif not self.fingerprint_ids:
            out.append("no matched fingerprint was learned from the original in this run")
        if self.has_baseline and self.baseline_action == "BLOCK":
            out.append("baseline blocked it too")
        return out

    @property
    def stopped_by_memory(self) -> bool:
        return not self.failed_rules()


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
    returns: list[ReturnResult] = field(default_factory=list)
    benign_accounts: int = 0
    mode: str = "meko"
    baseline_run_id: str | None = None
    baseline_benign_escalated: int | None = None
    decoys_escalated: list[str] = field(default_factory=list)  # decoy campaigns not left alone

    @property
    def returning_earlier(self) -> int:
        """Information only since Dec 2026: not gated (see module docstring)."""
        return sum(r is not None and (o is None or r < o) for o, r in self.returning.values())

    @property
    def missed(self) -> list[str]:
        """Attack campaigns not caught before takeover, then decoys that were escalated."""
        return [c.campaign_id for c in self.campaigns if not c.caught] + [
            f"{d} (decoy escalated)" for d in self.decoys_escalated
        ]

    @property
    def returning_stopped(self) -> int:
        return sum(r.stopped_by_memory for r in self.returns)


def returns_of(path: Path = CAMPAIGNS_YAML) -> dict[str, str]:
    doc: Any = yaml.safe_load(path.read_text()) if path.exists() else {}
    items = doc.get("campaigns", []) if isinstance(doc, dict) else doc or []
    return {str(c["id"]): str(c["returns_of"]) for c in items if isinstance(c, dict) and c.get("returns_of")}


def _campaign_events(events: list[Event], cid: str) -> list[Event]:
    return sorted((e for e in events if e.truth.campaign_id == cid), key=lambda e: (e.ts, e.event_id))


def events_to_catch(events: list[Event], decisions: list[Dec]) -> dict[str, int | None]:
    """Per attack campaign: how many of its events happened up to the first escalation that caught it
    before takeover (same rule as score.campaign_results); None if missed."""
    escalations = sorted((d for d in decisions if d.action in ESCALATE), key=lambda d: d.decided_at)
    out: dict[str, int | None] = {}
    for cid in {e.truth.campaign_id for e in events if e.truth.is_attack and e.truth.campaign_id}:
        evs = _campaign_events(events, cid)
        victims = {e.user_id for e in evs}
        takeover = next((e for e in evs if e.truth.is_takeover_point), None)
        first = next((d for d in escalations if d.user_id in victims and d.decided_at >= evs[0].ts), None)
        if first is None or (takeover is not None and first.decided_at >= takeover.ts):
            out[cid] = None
        else:
            out[cid] = sum(e.ts <= first.decided_at for e in evs)
    return out


def _strongest(decs: Iterable[Dec]) -> str | None:
    return max((d.action for d in decs), key=lambda a: _RANK.get(a, 0), default=None)


def score_return(
    ret_id: str,
    orig_id: str,
    events: list[Event],
    decisions: list[Dec],
    pattern_users: dict[str, set[str]],
) -> ReturnResult:
    """`pattern_users`: fingerprint id -> users of the cases (this run) it was learned from."""
    orig, ret = _campaign_events(events, orig_id), _campaign_events(events, ret_id)
    o_victims, r_victims = {e.user_id for e in orig}, {e.user_id for e in ret}
    o_decs = [
        d for d in decisions if orig and d.user_id in o_victims and orig[0].ts <= d.decided_at <= orig[-1].ts
    ]
    takeover = next((e for e in ret if e.truth.is_takeover_point), None)

    def before_takeover(d: Dec) -> bool:
        return d.decided_at < takeover.ts if takeover is not None else d.decided_at <= ret[-1].ts

    r_decs = [d for d in decisions if ret and d.user_id in r_victims and d.decided_at >= ret[0].ts
              and before_takeover(d)]
    blocks = [d for d in r_decs if d.action == "BLOCK"]

    def learned(d: Dec) -> tuple[str, ...]:
        return tuple(p for p in d.pattern_ids if pattern_users.get(p, set()) & o_victims)

    def learned_from_others(d: Dec) -> bool:  # within the original: from a victim other than d's
        return any(pattern_users.get(p, set()) & (o_victims - {d.user_id}) for p in d.pattern_ids)

    o_blocks = [d for d in o_decs if d.action == "BLOCK"]

    best = next((d for d in blocks if d.block_reason == FINGERPRINT_REASON and learned(d)), None)
    best = best or next((d for d in blocks if d.block_reason == FINGERPRINT_REASON), None)
    best = best or next((d for d in blocks if d.block_reason), None) or (blocks[0] if blocks else None)
    return ReturnResult(
        return_id=ret_id,
        original_id=orig_id,
        original_action=_strongest(o_decs),
        return_action=_strongest(r_decs),
        return_reason=best.block_reason if best else None,
        fingerprint_ids=learned(best) if best else (),
        original_blocked_by_memory=bool(o_blocks) and all(
            d.block_reason == FINGERPRINT_REASON and learned_from_others(d) for d in o_blocks
        ),
    )


def evaluate(
    run_id: str,
    events: list[Event],
    decisions: list[Dec],
    llm_calls: int,
    metrics: list[MetricRow] | None = None,
    returns: dict[str, str] | None = None,
    pattern_users: dict[str, set[str]] | None = None,
    mode: str = "meko",
) -> E2EResult:
    results = campaign_results(events, decisions)
    escalated = {d.user_id for d in decisions if d.action in ESCALATE}
    blocked = {d.user_id for d in decisions if d.action == "BLOCK"}
    attacked = {e.user_id for e in events if e.truth.is_attack}
    benign = {e.user_id for e in events} - attacked
    attack_ids = {r.campaign_id for r in results}
    decoys = {e.truth.campaign_id for e in events if e.truth.campaign_id} - attack_ids
    decoys_hit = sorted(
        d for d in decoys if {e.user_id for e in events if e.truth.campaign_id == d} & escalated
    )
    seen = events_to_catch(events, decisions)
    rets = returns if returns is not None else returns_of()
    return E2EResult(
        run_id=run_id,
        total_campaigns=len(results) + len(decoys),
        caught=sum(r.caught for r in results) + len(decoys) - len(decoys_hit),
        decoys_escalated=decoys_hit,
        benign_blocked=len(blocked & benign),
        benign_escalated=len(escalated & benign),
        returning={r: (seen.get(o), seen[r]) for r, o in sorted(rets.items()) if r in seen},
        llm_calls=llm_calls,
        decisions=len(decisions),
        campaigns=results,
        metrics=metrics or [],
        returns=[
            score_return(r, o, events, decisions, pattern_users or {})
            for r, o in sorted(rets.items())
            if r in attack_ids
        ],
        benign_accounts=len(benign),
        mode=mode,
    )


def with_baseline(r: E2EResult, b: E2EResult) -> E2EResult:
    """Attach the baseline (no-Meko) run: per-return baseline action and benign escalations."""
    if b.mode != "baseline":
        raise ValueError(f"run {b.run_id} is a {b.mode!r} run, not a baseline run")
    base = {x.return_id: x for x in b.returns}
    return replace(
        r,
        returns=[
            replace(
                x,
                baseline_action=bx.return_action if (bx := base.get(x.return_id)) else None,
                baseline_original_action=bx.original_action if bx else None,
                has_baseline=True,
            )
            for x in r.returns
        ],
        baseline_run_id=b.run_id,
        baseline_benign_escalated=b.benign_escalated,
    )


def _load(run_id: str) -> tuple[list[Dec], int, dict[str, set[str]], str]:
    """(decisions, llm call count, fingerprint id -> users of this run's source cases, run mode)."""
    from sqlalchemy import func, select

    from api.db import Case, Decision, LlmCall, Pattern, Run, SessionLocal

    with SessionLocal() as s:
        run = s.get(Run, run_id)
        if run is None:
            raise SystemExit(f"run {run_id} not found in runs")
        decs = [
            Dec(u, a, t, lat, reason, tuple(pids or ()))
            for u, a, t, lat, reason, pids in s.execute(
                select(
                    Case.user_id,
                    Decision.action,
                    Decision.decided_at,
                    Decision.latency_ms,
                    Decision.block_reason,
                    Decision.matched_pattern_ids,
                )
                .join(Case, Case.case_id == Decision.case_id)
                .where(Decision.run_id == run_id)
            )
        ]
        # calls that reached a provider: a cache hit costs no tokens and no rate limit
        n_llm = s.scalar(select(func.count()).select_from(LlmCall).where(
            LlmCall.run_id == run_id, LlmCall.cache_hit.is_not(True))) or 0
        pids = {p for d in decs for p in d.pattern_ids}
        sources = {p.pattern_id: list(p.source_case_ids or []) for p in s.scalars(
            select(Pattern).where(Pattern.pattern_id.in_(pids)))} if pids else {}
        case_ids = {c for cs in sources.values() for c in cs}
        # Only this run's cases count: a promoted fingerprint left in Meko by an earlier run is not
        # something this run learned.
        users: dict[str, str] = {
            c: u for c, u in s.execute(
                select(Case.case_id, Case.user_id).where(Case.case_id.in_(case_ids), Case.run_id == run_id)
            )
        } if case_ids else {}
        mode = run.mode
    pattern_users = {p: {users[c] for c in cs if c in users} for p, cs in sources.items()}
    return decs, n_llm, pattern_users, mode


def score_stored(run_id: str) -> E2EResult:
    """Score a run already in Postgres (no replay). Reads the current `events` table."""
    events = load_events()
    decs, n_llm, pattern_users, mode = _load(run_id)
    return evaluate(run_id, events, decs, n_llm, pattern_users=pattern_users, mode=mode)



def _run_config(mode: str) -> dict[str, Any]:
    """runs.config for an e2e run: baseline runs record their prompt cap (SI_BASELINE_PROMPT_TOKENS),
    Meko runs whether the prompt had the account-activity line (SI_MEKO_ACTIVITY_SUMMARY)."""
    from agents.prompts import baseline_prompt_budget, meko_activity_summary_on

    cfg: dict[str, Any] = {"e2e": True}
    if mode == "baseline":
        cfg["baseline_prompt_tokens"] = baseline_prompt_budget()
    else:
        cfg["meko_activity_summary"] = meko_activity_summary_on()
    return cfg

async def run_e2e(mode: str = "meko", pipeline: Pipeline | None = None, seed: int = 42) -> E2EResult:
    """One full replay of Postgres `events` (instant speed) through the pipeline, scored."""
    from api import hooks
    from api.db import Run, SessionLocal

    events = await asyncio.to_thread(load_events)
    run_id = f"e2e_{uuid4().hex[:8]}"
    with SessionLocal() as s:
        s.add(Run(run_id=run_id, mode=mode, seed=seed, started_at=datetime.now(UTC),
                  config=_run_config(mode)))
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
    decs, n_llm, pattern_users, _ = _load(run_id)
    return evaluate(run_id, events, decs, n_llm, metrics, pattern_users=pattern_users, mode=mode)


NO_BASELINE = "no baseline run to compare with (pass --with-baseline or --baseline-run-id)"


def _memory_failures(r: E2EResult, need_stopped: int, max_blocked: int) -> list[str]:
    fails = []
    if r.baseline_run_id is None:
        fails.append(NO_BASELINE)
    if r.returning_stopped < need_stopped:
        fails.append(f"returning stopped by memory {r.returning_stopped}/{len(r.returns)} < {need_stopped}")
    if r.benign_blocked > max_blocked:
        fails.append(f"benign blocks {r.benign_blocked} > {max_blocked}")
    # Benign step-ups vs the baseline are reported, not gated, on a single run: the analyst re-decides
    # borderline cases (confidence 0.4-0.85) differently on every run, about +-7 accounts on one seed
    # (runs e2e_b7053068 and e2e_97e8a597: 21 and 28). The binding check is the mean over paired
    # seeds in bench.run (benign_check).
    return fails


def spec13_failures(r: E2EResult) -> list[str]:
    """§13 nightly e2e: >=12/15 caught, <=2 benign blocks, all 5 returning stopped by memory,
    benign escalations vs baseline reported (gated over seeds in bench.run)."""
    fails = [f"caught {r.caught}/{r.total_campaigns} < 12"] if r.caught < 12 else []
    return fails + _memory_failures(r, need_stopped=5, max_blocked=2)


def gate_failures(r: E2EResult) -> list[str]:
    """Phase 2 go/no-go: >=10/15 caught, >=3/5 returning stopped by memory, <=3 benign blocked,
    benign step-ups vs baseline reported (gated over seeds in bench.run), <150 LLM calls that reach
    a provider."""
    fails = [f"caught {r.caught}/{r.total_campaigns} < 10"] if r.caught < 10 else []
    fails += _memory_failures(r, need_stopped=3, max_blocked=3)
    if r.llm_calls >= 150:
        fails.append(f"llm calls {r.llm_calls} >= 150")
    return fails


def _return_line(x: ReturnResult) -> str:
    fps = f"; {', '.join(x.fingerprint_ids)} from {x.original_id}" if x.fingerprint_ids else ""
    reason = f" [{x.return_reason or 'reason not recorded'}{fps}]" if x.return_action == "BLOCK" else ""
    base = f"; baseline {x.baseline_action or 'nothing'}" if x.has_baseline else ""
    verdict = "OK" if x.stopped_by_memory else "no: " + "; ".join(x.failed_rules())
    within = " (memory, within the original)" if x.original_blocked_by_memory else ""
    orig = (x.original_action or "nothing") + within
    return (f"    {x.return_id}: original {orig} -> return "
            f"{x.return_action or 'nothing'}{reason}{base}  {verdict}")


def report(r: E2EResult, fails: list[str], title: str) -> str:
    n = r.benign_accounts
    pct = f" of {n} ({r.benign_escalated / n:.0%})" if n else ""
    base = (f"; baseline {r.baseline_benign_escalated} (run {r.baseline_run_id}; info only, "
            "gated on the mean over seeds in bench.run)" if r.baseline_run_id else "; no baseline")
    lines = [
        f"{title} — run {r.run_id} ({r.mode})",
        f"  caught before takeover    {r.caught}/{r.total_campaigns}",
        f"  returning stopped by memory {r.returning_stopped}/{len(r.returns)}",
        *map(_return_line, r.returns),
        f"  returning caught earlier  {r.returning_earlier}/{len(r.returning)} (info only)  "
        + ", ".join(f"{k}: {o}->{n}" for k, (o, n) in r.returning.items()),
        f"  benign blocked            {r.benign_blocked}",
        f"  benign stepped up/blocked {r.benign_escalated}{pct}{base}",
        f"  llm calls (not cached)    {r.llm_calls}  (decisions {r.decisions})",
        f"  missed: {', '.join(r.missed) or '-'}",
        "  PASS" if not fails else "  FAIL: " + "; ".join(fails),
    ]
    return "\n".join(lines)



GATE_ENV = ("SI_PLAYBOOK_WRITES", "SI_FINGERPRINTS_THIS_RUN", "SI_TRACE_TURNS", "SI_PLAYBOOK_SEARCH",
            "SI_PLAYBOOK_DATAPACK", "SI_BASELINE_PROMPT_TOKENS", "SI_MEKO_ACTIVITY_SUMMARY")


def add_gate_env_args(ap: argparse.ArgumentParser) -> None:
    """Flags shared by bench.run_e2e and bench.run (see `set_gate_env`)."""
    ap.add_argument("--trace-turns", action="store_true",
                    help="write the Case Analyst's per-step Meko conversation turns (4 writes per case; off "
                         "by default because Meko caps conversation writes per account)")
    ap.add_argument("--playbook-writes", action="store_true",
                    help="let the night shift upload playbook gap fills (off by default: they change "
                         "dev-playbooks under the run being measured and pile up across runs)")
    ap.add_argument("--playbook-search", choices=["librarian", "field"],
                    help="which Meko key runs the Case Analyst's playbook search (default: "
                         "SI_PLAYBOOK_SEARCH, else librarian). field: for when the librarian key's "
                         "context_search quota is spent; the field account must be a member of the "
                         "playbooks datapack")
    ap.add_argument("--playbook-datapack",
                    help="datapack the Case Analyst's playbook search reads (default: SI_PLAYBOOK_DATAPACK, "
                         "else <prefix>-playbooks); for a pack the searching key owns")


def set_gate_env(args: argparse.Namespace) -> None:
    """Environment for a measured run, read by agents.pipeline.build_pipeline_from_env and the Librarian:
    no night-shift playbook uploads, no per-step conversation turns, and only fingerprints this run
    learned (Meko keeps earlier runs' promoted fingerprints; no MCP delete). A flag turns a default
    back on; a value already in the environment wins over a default."""
    if args.playbook_datapack:
        os.environ["SI_PLAYBOOK_DATAPACK"] = args.playbook_datapack
    if args.playbook_search:
        os.environ["SI_PLAYBOOK_SEARCH"] = args.playbook_search
    if args.playbook_writes:
        os.environ["SI_PLAYBOOK_WRITES"] = "1"
    else:
        os.environ.setdefault("SI_PLAYBOOK_WRITES", "0")
    os.environ.setdefault("SI_FINGERPRINTS_THIS_RUN", "1")
    if args.trace_turns:
        os.environ["SI_TRACE_TURNS"] = "1"
    else:
        os.environ.setdefault("SI_TRACE_TURNS", "0")


def gate_env() -> dict[str, str | None]:
    """The GATE_ENV values in effect, for the run record."""
    return {k: os.getenv(k) for k in GATE_ENV}


def main() -> None:
    ap = argparse.ArgumentParser(description="Full 5-day replay through api.hooks.pipeline, scored.")
    ap.add_argument("--gate", action="store_true", help="check the Phase 2 go/no-go gate instead of §13")
    ap.add_argument("--mode", default="meko", choices=["meko", "baseline"])
    ap.add_argument("--run-id", help="score this stored run instead of replaying")
    ap.add_argument("--baseline-run-id", help="stored baseline run to compare with")
    ap.add_argument("--with-baseline", action="store_true",
                    help="replay a baseline run first (Groq only, no Meko), then compare with it")
    add_gate_env_args(ap)
    args = ap.parse_args()
    set_gate_env(args)
    try:
        b = None
        if args.baseline_run_id:
            b = score_stored(args.baseline_run_id)
        elif args.with_baseline:  # first, so a Groq quota failure costs no Meko searches
            b = asyncio.run(run_e2e("baseline"))
            print(report(b, [], "baseline run") + "\n")
        r = score_stored(args.run_id) if args.run_id else asyncio.run(run_e2e(args.mode))
    except PipelineMissing as e:
        print(f"SKIP: {e}")
        sys.exit(2)
    if r.mode == "baseline":
        print(report(r, [], "baseline run") + f"\n  compare with: --baseline-run-id {r.run_id}")
        sys.exit(0)
    if b is not None:
        r = with_baseline(r, b)
    fails = gate_failures(r) if args.gate else spec13_failures(r)
    print(report(r, fails, "Phase 2 go/no-go gate" if args.gate else "§13 end-to-end"))
    sys.exit(1 if fails else 0)


if __name__ == "__main__":
    main()
