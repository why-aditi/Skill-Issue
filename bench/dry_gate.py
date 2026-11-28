"""Detection-layer dry run of the Phase 2 go/no-go gate: no Postgres, no LLM keys, FakeMeko.

    uv run python -m data.sample_rba && uv run python -m data.synthesize   # data/out/*.jsonl
    uv run python -m bench.dry_gate                       # spec weights from agents/config.yaml
    uv run python -m bench.dry_gate --why                 # + each campaign's first scored events
    uv run python -m bench.dry_gate --scale 0.7 --set login_sentinel.attack_ip=0.05
    uv run python -m bench.dry_gate --second-agent 0.4    # experimental case-opening rule

The Case Analyst is stubbed to STEP_UP every case, so "caught" = a case opened on a campaign victim
before its takeover point; decoys only count as caught when no case opens. That stub over-escalates
decoys the real analyst may ALLOW, so also read the attacks-only line. The Librarian runs for real
(template drafts, the LLM always raises) in benchmark mode, so fingerprints get promoted.
The real gate (real Case Analyst, Postgres) is `python -m bench.run_e2e --gate`.

Findings 2026-11-28 (synthetic RBA sample, seed 42):
  spec weights        12/13 attacks, returning earlier 0/5 (originals already caught at event 0)
  x0.7 + tuned device  9/13 attacks, returning earlier 3/5
  second-agent rule    7/13 attacks, returning earlier 2/5 (SIM-swap / stuffing stay single-source)
"""

from __future__ import annotations

import argparse
import asyncio
from collections import defaultdict
from pathlib import Path
from typing import Any

import yaml

from agents import case_analyst
from agents.aggregator import Aggregator, should_open_case
from agents.config import AgentsConfig, load_config
from agents.contracts import AccountRisk, Case, CaseDecision, DecisionRecord
from agents.librarian import InMemoryLibrarianRepo
from agents.pipeline import pipeline
from agents.store import InMemoryStore
from data.schema import Event, UserProfile
from llm import FakeLLM, LLMUnavailableError
from meko import FakeMeko
from sim.bus import EventBus
from sim.replayer import Replayer

OUT = Path("data/out")
CAMPAIGNS = Path("data/campaigns.yaml")
# Login Sentinel and Device read the same login, so they count as one independent source.
SOURCE = {"login_sentinel": "access", "device": "access", "transaction": "money",
          "support_channel": "support"}


def stub_decide(cases: list[Case]) -> Any:
    async def decide(case: Case, *, run_id: str, **_: Any) -> DecisionRecord:
        cases.append(case)
        d = CaseDecision(action="STEP_UP", confidence=0.7, why_plain="Stepped up: dry run.",
                         evidence_ids=[], steps_considered=[], what_would_change_my_mind="")
        return DecisionRecord(case_id=case.case_id, run_id=run_id, decision=d, decided_at=case.opened_at)

    return decide


def no_llm(*_: Any) -> Any:
    raise LLMUnavailableError("dry run: no live LLM")


def install_second_agent_rule(min_final: float) -> None:
    """Experimental: open only at risk >= 0.6 AND (>= 2 independent sources with a signal >= min_final
    in the window, OR any pattern boost, i.e. a promoted fingerprint matched)."""

    def should_open(self: Aggregator, risk: AccountRisk) -> bool:
        if not should_open_case(risk, self.cfg) or self.has_active_case(risk.user_id, risk.as_of):
            return False
        live = self.signals.get(risk.user_id, [])
        if any(s.scored.score.boost > 0 for s in live):
            return True
        return len({SOURCE[s.scored.agent] for s in live if s.scored.score.final >= min_final}) >= 2

    Aggregator.should_open = should_open  # type: ignore[method-assign]


def apply_overrides(cfg: AgentsConfig, scale: float | None, sets: list[str]) -> None:
    if scale is not None:
        for agent in (cfg.login_sentinel, cfg.device):
            agent.weights.update({f: w * scale for f, w in agent.weights.items()})
    for item in sets:  # agent.feature=weight, applied after --scale
        key, val = item.split("=")
        agent_name, feat = key.split(".")
        getattr(cfg, agent_name).weights[feat] = float(val)


async def run(args: argparse.Namespace) -> None:
    cases: list[Case] = []
    case_analyst.decide_case = stub_decide(cases)
    if args.second_agent is not None:
        install_second_agent_rule(args.second_agent)
    cfg = load_config()
    apply_overrides(cfg, args.scale, args.set)

    profiles = [UserProfile.model_validate_json(x) for x in (OUT / "users.jsonl").open()]
    events = sorted((Event.model_validate_json(x) for x in (OUT / "events.jsonl").open()), key=lambda e: e.ts)
    lib, field = FakeMeko.pair()
    bus = EventBus()
    p = pipeline("dry", "meko", bus, cfg=cfg, meko=field, librarian_meko=lib, llm=FakeLLM(no_llm),
                 store=InMemoryStore(profiles), repo=InMemoryLibrarianRepo(), benchmark=True)
    await Replayer(events, bus, speed=0, on_event=p, max_sleep=0).run()
    await p.aclose()

    returns_of = {c["id"]: c.get("returns_of") for c in yaml.safe_load(CAMPAIGNS.read_text())["campaigns"]}
    by_c: dict[str, list[Event]] = defaultdict(list)
    for e in events:
        if e.truth.campaign_id:
            by_c[e.truth.campaign_id].append(e)
    first_case: dict[str, Any] = {}
    for c in sorted(cases, key=lambda c: c.opened_at):
        first_case.setdefault(c.user_id, c.opened_at)

    if args.why:
        scored: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for name, payload in bus.history:
            if name == "event_scored":
                scored[payload["event_id"]].append(payload)
        for cid, evs in sorted(by_c.items()):
            print(f"== {cid}")
            for e in sorted(evs, key=lambda e: e.ts)[:4]:
                for sc in scored.get(e.event_id, []):
                    feats = {k: v for k, v in sc["features"].items() if v}
                    print(f"   {e.event_id} {e.type:8} {sc['agent']:15} final={sc['final_score']:.2f} "
                          f"boost={sc['pattern_boost']:.2f} {feats}"
                          + (" TAKEOVER" if e.truth.is_takeover_point else ""))

    caught = attacks_caught = attacks = 0
    steps: dict[str, float] = {}
    print(f"{'campaign':9} {'caught':7} events-before-first-case")
    for cid, evs in sorted(by_c.items()):
        is_attack = any(e.truth.is_attack for e in evs)
        tko = min((e.ts for e in evs if e.truth.is_takeover_point), default=None)
        hit = [first_case[u] for u in {e.user_id for e in evs} if u in first_case]
        ok = (bool(hit) and (tko is None or min(hit) < tko)) if is_attack else not hit
        n = sum(1 for e in evs if not hit or e.ts < min(hit)) if is_attack else None
        steps[cid] = n if ok and n is not None else float("inf")
        caught += ok
        attacks += is_attack
        attacks_caught += ok and is_attack
        print(f"{cid:9} {ok!s:7} {n}")

    ret = [(c, o) for c, o in returns_of.items() if o]
    benign = {c.user_id for c in cases} - {e.user_id for e in events if e.truth.is_attack}
    print(f"\ncaught before takeover: {caught}/{len(by_c)}  (gate >= 10)")
    print(f"  of which real attacks: {attacks_caught}/{attacks}")
    print(f"returning caught earlier: {sum(steps[c] < steps[o] for c, o in ret)}/{len(ret)}  (gate >= 3)")
    print(f"benign accounts escalated: {len(benign)}  (gate <= 3)")
    print(f"cases opened (= Case Analyst LLM calls): {len(cases)}  (gate < 150)")


def main() -> None:
    ap = argparse.ArgumentParser(description="Detection-layer dry run of the Phase 2 gate.")
    ap.add_argument("--why", action="store_true", help="print each campaign's first scored events")
    ap.add_argument("--scale", type=float, help="multiply every login_sentinel + device weight")
    ap.add_argument("--set", action="append", default=[], metavar="AGENT.FEATURE=W", help="override a weight")
    ap.add_argument("--second-agent", type=float, metavar="MIN_FINAL", help="experimental case-opening rule")
    asyncio.run(run(ap.parse_args()))


if __name__ == "__main__":
    main()
