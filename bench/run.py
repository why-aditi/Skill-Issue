"""Benchmark runner (spec §11, Build Phases Phase 5): N seeds x one condition, scored, resumable.

    uv run python -m bench.run --mode baseline --seeds 1..5 --max-runs 1      # a baseline day
    uv run python -m bench.run --mode meko --seeds 1..5 --max-runs 2          # a Meko day: 2 seeds
    uv run python -m bench.run --mode meko --ablation no-promotion --seeds 1,2,3
    uv run python -m bench.run --aggregate-only                               # rewrite CSVs only

Per seed: rebuild data/out for that seed (data.synthesize.build) and reload Postgres (data.load —
NOTE it truncates events CASCADE, so earlier runs' cases/decisions/scores are wiped; their `metrics`
rows and the per-run files here survive), clear the LLM cache, replay in-process through
bench.run_e2e.run_e2e (instant speed), score with bench.score, then write
bench/results/runs/<condition>_seed<NN>.json (+ .decisions.jsonl for bench/judge.py).

Validity (§11 "Groq 70B only"): the router is built with allow_fallback=False and wrapped in
GuardedLLM. A run is INVALID if any LLM answer came from anything other than
the default tier's first-choice Groq model or fell back, if any llm_calls row of the run did, or if a
call could not be answered (LLMUnavailableError / quota). The guard stops the replay at that first
unanswered call (`RunAborted`): the run is invalid already, and every further case would spend Meko
searches and the rest of the day's Groq tokens. Invalid runs are kept on disk (valid=false), excluded
from the aggregates, and rerun next time; a quota failure also stops the loop so the rest of the seeds
wait for tomorrow's limits.
Meko records from before the account-activity line (no `meko_activity_summary: true`, i.e. the first
Meko seed 1 run) are superseded the same way: kept, left out of the aggregates, rerun (`counts`).

Environment: the same defaults as bench.run_e2e (`set_gate_env`): SI_PLAYBOOK_WRITES=0,
SI_FINGERPRINTS_THIS_RUN=1, SI_TRACE_TURNS=0, plus --playbook-search / --playbook-datapack. Values
already in the environment win; each record keeps the values it ran with under "env".
Failed Meko retrievals (`RetrievalFailures`) are counted on the record (`meko_retrieval_errors`, with case
ids and error types in `meko_retrieval_failures`); they don't make a run invalid.

Cache: §11 says "cache cleared between conditions so token counts are real"; this clears it before
EVERY run (stricter) and uses its own directory llm/.cache/bench so the demo cache is never touched.

Aggregates (valid runs only), same shapes as bench/export.py:
  summary.csv, lead_time_by_day.csv, runs.csv   (baseline vs meko)
  summary_no_promotion.csv                      (baseline vs the ablation; its meko_* columns are
                                                 the meko_no_promotion condition)
Extra metric on top of bench/score.py: decision_agreement (see `decision_agreement`).

Benign check (`benign_check`, benign_check.json): on the seeds both conditions completed, the mean of
benign accounts stepped up or blocked with Meko must be no more than the baseline's mean. Single runs
swing by about +-7 from the model alone (the analyst re-decides borderline cases on every run; runs 5
and 7 gave 21 and 28 on one seed), so one run against one baseline run would fail on chance.
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import json
import logging
import re
import sys
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from statistics import mean, stdev
from typing import Any

from agents.prompts import meko_activity_summary_on
from bench.export import MODES, RESULTS, RunMetric, aggregate
from bench.run_e2e import Pipeline, add_gate_env_args, gate_env, run_e2e, set_gate_env
from bench.score import ESCALATE, Dec
from data.schema import Event
from llm import TIERS, CacheMissError, LLMError, LLMResult, LLMUnavailableError
from llm.router import DEFAULT_CACHE_DIR, LLMRouter

ROOT = Path(__file__).resolve().parent.parent
DATA_OUT = ROOT / "data" / "out"
BENCH_CACHE_DIR = DEFAULT_CACHE_DIR / "bench"
GROQ_70B: tuple[str, str] = TIERS["default"][0]  # the default tier's first choice (Groq)
# Agents that call another tier on purpose: the Librarian drafts with the large tier (Qwen first, a
# different family from the gpt-oss decider). Their answers must come from that tier's first choice.
EXPECT_BY_AGENT: dict[str, tuple[str, str]] = {"librarian": TIERS["large"][0]}


def expected_model(agent: str, default: tuple[str, str]) -> tuple[str, str]:
    return EXPECT_BY_AGENT.get(agent, default)
ABLATION = "meko_no_promotion"
CONDITIONS: dict[str, str] = {"meko": "meko", "baseline": "baseline", ABLATION: "meko"}  # -> pipeline mode
NEVER = 10**9  # promotion thresholds no draft can reach (ablation)


# ---- seeds ------------------------------------------------------------------
def parse_seeds(spec: str) -> list[int]:
    """'1..10', '1,2,5', '1..3,7' -> sorted unique ints."""
    out: set[int] = set()
    for part in filter(None, (p.strip() for p in spec.split(","))):
        if m := re.fullmatch(r"(\d+)\.\.(\d+)", part):
            lo, hi = int(m[1]), int(m[2])
            if lo > hi:
                raise ValueError(f"bad seed range {part!r}")
            out.update(range(lo, hi + 1))
        elif part.isdigit():
            out.add(int(part))
        else:
            raise ValueError(f"bad seed spec {part!r} (use 1..10 or 1,2,3)")
    return sorted(out)


# ---- LLM guard ----------------------------------------------------------------
class RunAborted(Exception):  # noqa: N818 - reads as what happened to the run
    """The guard stopped the replay: an LLM call could not be answered (e.g. Groq's tokens-per-day
    limit), so the run is invalid whatever happens next and every further case would only spend Meko
    searches and LLM calls. Not an LLMError, so the Case Analyst's STEP_UP fallback doesn't catch it;
    the guard raises it again on every later call, so a broad `except` in the night shift or the
    Librarian only delays the stop to the next call."""

    def __init__(self, run_id: str | None, reason: str) -> None:
        super().__init__(reason)
        self.run_id, self.reason = run_id, reason


@dataclass
class GuardedLLM:
    """Delegates to an LLMRouter-like `inner`; records what validity and demo mode need.

    `expect` = the only (provider, model) allowed (None: anything), except for agents in
    EXPECT_BY_AGENT, which must use their own tier's first choice. Case Analyst answers (parsed JSON
    with `why_plain`) are kept with their prompt for the explanation judge."""

    inner: Any
    expect: tuple[str, str] | None = GROQ_70B
    live_calls: int = 0
    cache_hits: int = 0
    violations: list[str] = field(default_factory=list)  # wrong provider/model or fell back
    unavailable: list[str] = field(default_factory=list)  # no answer (quota, outage, cache miss)
    other_errors: list[str] = field(default_factory=list)  # e.g. LLMOutputError (still Groq 70B)
    decisions: list[dict[str, Any]] = field(default_factory=list)
    abort: bool = False  # stop the replay at the first unanswered call (`RunAborted`); on in run_seed
    aborted: RunAborted | None = None

    async def complete(self, messages: list[dict[str, str]], **kw: Any) -> LLMResult:
        purpose = kw.get("purpose", "?")
        if self.aborted is not None:
            self.aborted.run_id = self.aborted.run_id or kw.get("run_id")
            raise self.aborted
        try:
            r: LLMResult = await self.inner.complete(messages, **kw)
        except (LLMUnavailableError, CacheMissError) as e:
            self.unavailable.append(f"{purpose}: {type(e).__name__}: {e}")
            if self.abort:
                self.aborted = RunAborted(kw.get("run_id"), self.unavailable[-1])
                raise self.aborted from e
            raise
        except LLMError as e:
            self.other_errors.append(f"{purpose}: {type(e).__name__}: {e}")
            raise
        if r.cached:
            self.cache_hits += 1
        else:
            self.live_calls += 1
        want = None if self.expect is None else expected_model(purpose, self.expect)
        if r.fell_back or (want is not None and (r.provider, r.model) != want):
            self.violations.append(f"{purpose}: answered by {r.provider}/{r.model} (fell_back={r.fell_back})")
        if r.parsed and "why_plain" in r.parsed:
            self.decisions.append(
                {
                    "purpose": purpose,
                    "run_id": kw.get("run_id"),
                    "conversation_id": kw.get("conversation_id"),
                    "messages": messages,
                    "decision": r.parsed,
                }
            )
        return r

    @property
    def invalid_reasons(self) -> list[str]:
        return self.violations + self.unavailable


# ---- pipeline wiring --------------------------------------------------------
def condition_config(condition: str, cfg: Any = None) -> Any:
    """AgentsConfig for a condition; the no-promotion ablation sets thresholds no draft reaches
    (relies on the Librarian gating memory_promote on librarian.can_promote)."""
    from agents.config import get_config

    cfg = cfg or get_config()
    if condition != ABLATION:
        return cfg
    lib = cfg.librarian.model_copy(
        update={"promote_min_cases": NEVER, "promote_min_cases_with_attack_ip": NEVER}
    )
    return cfg.model_copy(update={"librarian": lib})


def agents_pipeline() -> Callable[..., Any]:
    """agents.pipeline.build_pipeline_from_env, imported lazily (tests replace this seam). It wires the
    Postgres store/rows and Librarian repo so run_e2e has rows to score, and keeps our injected LLM."""
    from agents.pipeline import build_pipeline_from_env

    return build_pipeline_from_env


def make_pipeline(condition: str, llm: Any, *, cfg: Any = None, meko: Any = None) -> Pipeline:
    """`Pipeline` for run_e2e that injects our guarded LLM, the condition's config and (Meko
    conditions only) a field-identity MekoClient tagged with the run_id. Baseline gets meko=None
    (§11: no Meko instance)."""
    mode = CONDITIONS[condition]
    cfg = condition_config(condition, cfg)

    def factory(run_id: str, _run_mode: str, bus: Any) -> Any:
        client = meko
        if mode == "meko" and client is None:
            from meko.client import MekoClient

            client = MekoClient.from_env("field")
        if client is not None and hasattr(client, "run_id"):
            client.run_id = run_id
        # no per-step conversation turns: they only serve replay/resume, and Meko caps conversation writes
        return agents_pipeline()(run_id, mode, bus, cfg=cfg, meko=client, llm=llm, benchmark=True,
                                 trace_turns=False)

    return factory


# ---- data + DB --------------------------------------------------------------
def prepare_data(seed: int, out_dir: Path = DATA_OUT) -> dict[str, int]:
    """Rebuild events for `seed` (needs data/out/{profiles,replay_logins}.jsonl from data.sample_rba)
    and reload Postgres."""
    from data import load, synthesize

    if not (out_dir / "profiles.jsonl").exists():
        raise SystemExit(f"{out_dir}/profiles.jsonl missing: run `uv run python -m data.sample_rba` first")
    synthesize.build(out_dir, seed)
    return load.load(out_dir)


def decision_agreement(events: list[Event], decisions: list[Dec]) -> float:
    """Share of decisions that agree with ground truth: escalate (STEP_UP/BLOCK) iff the account had
    an attack event at or before the decision time. 0.0 for no decisions."""
    attacks: dict[str, datetime] = {}
    for e in events:
        if e.truth.is_attack and (e.user_id not in attacks or e.ts < attacks[e.user_id]):
            attacks[e.user_id] = e.ts
    if not decisions:
        return 0.0
    ok = sum(
        (d.action in ESCALATE) == (d.user_id in attacks and attacks[d.user_id] <= d.decided_at)
        for d in decisions
    )
    return ok / len(decisions)


def finalize_db(
    run_id: str, reasons: list[str], expect: tuple[str, str] = GROQ_70B
) -> tuple[list[str], float]:
    """Check the run's llm_calls rows, add the decision_agreement metric, stamp validity on runs.config.
    Returns (all invalid reasons, decision_agreement)."""
    from sqlalchemy import func, select

    from api.db import LlmCall, Metric, Run, SessionLocal
    from bench.run_e2e import _load
    from sim.replayer import load_events

    decs, *_ = _load(run_id)
    agreement = decision_agreement(load_events(), decs)
    with SessionLocal() as s:
        rows = s.execute(
            select(LlmCall.agent, LlmCall.provider, LlmCall.model, func.count())
            .where(LlmCall.run_id == run_id)
            .group_by(LlmCall.agent, LlmCall.provider, LlmCall.model)
        ).all()
        reasons = reasons + [
            f"llm_calls: {n} {a} row(s) from {p}/{m}"
            for a, p, m, n in rows
            if (p, m) != expected_model(a, expect)
        ]
        s.add(Metric(run_id=run_id, name="decision_agreement", value=agreement, day=None))
        run = s.get_one(Run, run_id)
        run.config = {**(run.config or {}), "bench": True, "valid": not reasons, "invalid_reasons": reasons}
        s.commit()
    return reasons, agreement


# ---- one run ----------------------------------------------------------------
def run_path(results_dir: Path, condition: str, seed: int) -> Path:
    return results_dir / "runs" / f"{condition}_seed{seed:02d}.json"


def load_record(path: Path) -> dict[str, Any] | None:
    try:
        rec: dict[str, Any] = json.loads(path.read_text())
        return rec
    except (OSError, ValueError):
        return None


def counts(rec: dict[str, Any] | None) -> bool:
    """A record that counts toward the results: valid, and for a Meko-mode condition, run with the
    account-activity line (`agents.prompts.activity_summary`, added after Meko seed 1). Earlier Meko
    records, which don't carry `meko_activity_summary`, are superseded: kept on disk, rerun, left out
    of the aggregates."""
    if not rec or not rec.get("valid"):
        return False
    return rec.get("condition") == "baseline" or rec.get("meko_activity_summary") is True


def is_done(results_dir: Path, condition: str, seed: int) -> bool:
    return counts(load_record(run_path(results_dir, condition, seed)))


class RetrievalFailures(logging.Handler):
    """Collects the Case Analyst's failed Meko retrievals (context_search / memory_get_all timeouts and
    errors) during one run, from the `retrieval_failure` field of its "retrieval failed" warning. The
    case still gets a decision (the analyst decides without the missing context, flagged in the prompt),
    so a failure doesn't make a run invalid; the seed record counts them so they can be reported."""

    def __init__(self) -> None:
        super().__init__(logging.WARNING)
        self.failures: list[dict[str, str]] = []
        self._saved: tuple[bool, int] = (False, logging.NOTSET)

    def emit(self, record: logging.LogRecord) -> None:
        f = getattr(record, "retrieval_failure", None)
        if isinstance(f, dict):
            self.failures.append({k: str(v) for k, v in f.items()})

    def __enter__(self) -> RetrievalFailures:
        # A logging config applied in-process (alembic's fileConfig disables existing loggers) would
        # otherwise make the count read 0, so the logger is kept on for the run and restored after.
        lg = logging.getLogger("agents.case_analyst")
        self._saved = (lg.disabled, lg.level)
        lg.disabled = False
        if lg.getEffectiveLevel() > logging.WARNING:
            lg.setLevel(logging.WARNING)
        lg.addHandler(self)
        return self

    def __exit__(self, *_: object) -> None:
        lg = logging.getLogger("agents.case_analyst")
        lg.removeHandler(self)
        lg.disabled, level = self._saved
        lg.setLevel(level)


async def run_seed(condition: str, seed: int, router: Any, results_dir: Path = RESULTS) -> dict[str, Any]:
    """One full scored run for (condition, seed); writes and returns its record. A run the guard stops
    (`RunAborted`) is recorded as invalid with `aborted` set and no scores."""
    await asyncio.to_thread(prepare_data, seed)
    router.clear_cache()
    guard = GuardedLLM(router, abort=True)
    rec: dict[str, Any]
    retrieval = RetrievalFailures()
    try:
        with retrieval:
            r = await run_e2e(condition, make_pipeline(condition, guard), seed)
    except RunAborted as e:
        run_id = e.run_id
        reasons = guard.invalid_reasons
        if run_id is not None:
            reasons, _ = await asyncio.to_thread(finalize_db, run_id, reasons)
        print(f"{condition} seed {seed}: stopped at the first unanswered LLM call ({e.reason[:200]})")
        rec = {"run_id": run_id, "condition": condition, "seed": seed, "valid": False,
               "invalid_reasons": reasons, "aborted": e.reason}
    else:
        run_id = r.run_id
        reasons, agreement = await asyncio.to_thread(finalize_db, run_id, guard.invalid_reasons)
        rec = {
            "run_id": run_id,
            "condition": condition,
            "seed": seed,
            "valid": not reasons,
            "invalid_reasons": reasons,
            "caught": r.caught,
            "total_campaigns": r.total_campaigns,
            "returning_earlier": r.returning_earlier,
            "returning_stopped": r.returning_stopped,
            "benign_blocked": r.benign_blocked,
            "benign_escalated": r.benign_escalated,
            "metrics": [*map(list, r.metrics), ["decision_agreement", agreement, None]],
        }
    rec.update(
        quota_exhausted=bool(guard.unavailable),
        llm_live_calls=guard.live_calls,
        llm_cache_hits=guard.cache_hits,
        llm_other_errors=guard.other_errors,
        env=gate_env(),
        meko_retrieval_errors=len(retrieval.failures),
        meko_retrieval_failures=retrieval.failures,
    )
    if condition != "baseline":
        rec["meko_activity_summary"] = meko_activity_summary_on()
    path = run_path(results_dir, condition, seed)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(rec, indent=1, default=str))
    with path.with_suffix(".decisions.jsonl").open("w") as f:
        for d in guard.decisions:
            f.write(json.dumps({"condition": condition, "seed": seed, **d, "run_id": run_id}) + "\n")
    return rec


Runner = Callable[[str, int, Any, Path], Awaitable[dict[str, Any]]]


async def run_condition(
    condition: str,
    seeds: list[int],
    router: Any,
    *,
    max_runs: int | None = None,
    results_dir: Path = RESULTS,
    runner: Runner = run_seed,
) -> list[dict[str, Any]]:
    """Run every seed not already completed (valid record on disk), at most `max_runs` of them.
    Stops early when a run hit the provider quota."""
    done: list[dict[str, Any]] = []
    for seed in seeds:
        if is_done(results_dir, condition, seed):
            print(f"skip {condition} seed {seed}: already complete")
            continue
        if max_runs is not None and len(done) >= max_runs:
            print(f"--max-runs {max_runs} reached; rerun the same command to continue")
            break
        rec = await runner(condition, seed, router, results_dir)
        done.append(rec)
        status = "valid" if rec["valid"] else "INVALID: " + "; ".join(rec["invalid_reasons"])[:300]
        print(f"{condition} seed {seed} run {rec['run_id']}: {status}")
        if rec.get("quota_exhausted"):
            print("LLM unavailable (quota?): stopping; rerun later to resume")
            break
    return done


# ---- aggregates -------------------------------------------------------------
def _write(path: Path, rows: list[dict[str, object]], fields: list[str]) -> None:
    with path.open("w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fields)
        w.writeheader()
        w.writerows(rows)


def valid_rows(results_dir: Path) -> dict[str, list[RunMetric]]:
    """Condition -> RunMetric rows of its valid runs."""
    out: dict[str, list[RunMetric]] = {c: [] for c in CONDITIONS}
    for path in sorted((results_dir / "runs").glob("*_seed*.json")):
        rec = load_record(path)
        if rec is None or not counts(rec) or rec.get("condition") not in out:
            continue
        for name, value, day in rec["metrics"]:
            out[rec["condition"]].append(
                (rec["run_id"], rec["condition"], rec["seed"], name, day, float(value))
            )
    return out


def benign_check(results_dir: Path = RESULTS, condition: str = "meko") -> dict[str, Any]:
    """Mean benign accounts stepped up or blocked, `condition` vs baseline, over the seeds with a valid
    run of both (paired, so a seed's data is compared with itself). Passes when the condition's mean is
    no more than the baseline's; fails with no paired seed."""
    runs: dict[str, dict[int, int]] = {condition: {}, "baseline": {}}
    for path in sorted((results_dir / "runs").glob("*_seed*.json")):
        rec = load_record(path)
        if rec and counts(rec) and rec.get("condition") in runs and "benign_escalated" in rec:
            runs[rec["condition"]][int(rec["seed"])] = int(rec["benign_escalated"])
    seeds = sorted(runs[condition].keys() & runs["baseline"].keys())
    ours = [runs[condition][s] for s in seeds]
    base = [runs["baseline"][s] for s in seeds]
    diffs = [a - b for a, b in zip(ours, base, strict=True)]
    return {
        "condition": condition,
        "seeds": seeds,
        "unpaired": sorted(runs[condition].keys() ^ runs["baseline"].keys()),
        "per_seed": {s: {condition: a, "baseline": b} for s, a, b in zip(seeds, ours, base, strict=True)},
        "mean": mean(ours) if ours else None,
        "baseline_mean": mean(base) if base else None,
        "diff_mean": mean(diffs) if diffs else None,
        "diff_std": stdev(diffs) if len(diffs) > 1 else None,
        "passed": bool(seeds) and mean(ours) <= mean(base),
    }


def benign_line(chk: dict[str, Any]) -> str:
    if not chk["seeds"]:
        return f"benign check ({chk['condition']}): FAIL, no seed has valid runs of both conditions"
    sd = f" (sd {chk['diff_std']:.1f})" if chk["diff_std"] is not None else ""
    return (f"benign check ({chk['condition']}): mean stepped up/blocked {chk['mean']:.1f} vs baseline "
            f"{chk['baseline_mean']:.1f} over {len(chk['seeds'])} paired seeds, difference "
            f"{chk['diff_mean']:+.1f}{sd}: {'PASS' if chk['passed'] else 'FAIL'}")


def write_aggregates(results_dir: Path = RESULTS) -> dict[str, int]:
    """summary.csv / lead_time_by_day.csv / runs.csv from valid runs (bench/export.py shapes), plus
    summary_no_promotion.csv when ablation runs exist. Returns valid run counts per condition."""
    rows = valid_rows(results_dir)
    results_dir.mkdir(parents=True, exist_ok=True)
    fields = ["metric"] + [f"{m}_{k}" for m in MODES for k in ("mean", "std")] + [f"n_{m}" for m in MODES]
    main_rows = rows["baseline"] + rows["meko"]
    summary, by_day = aggregate(main_rows)
    _write(results_dir / "summary.csv", summary, fields)
    _write(results_dir / "lead_time_by_day.csv", by_day, ["day", *MODES])
    keys = ["run_id", "mode", "seed", "name", "day", "value"]
    _write(results_dir / "runs.csv", [dict(zip(keys, r, strict=True)) for r in main_rows], keys)
    if rows[ABLATION]:
        relabeled = [(r, "meko", s, n, d, v) for r, _, s, n, d, v in rows[ABLATION]]
        abl_summary, _ = aggregate(rows["baseline"] + relabeled)
        _write(results_dir / "summary_no_promotion.csv", abl_summary, fields)
    (results_dir / "benign_check.json").write_text(json.dumps(benign_check(results_dir), indent=1))
    return {c: len({r[0] for r in v}) for c, v in rows.items()}


# ---- CLI --------------------------------------------------------------------
def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(description="§11 benchmark: N seeds of one condition, resumable.")
    ap.add_argument("--mode", choices=["meko", "baseline"], default="meko")
    ap.add_argument("--ablation", choices=["no-promotion"], help="Meko retrieval without promotion")
    ap.add_argument("--seeds", default="1..5", help="1..5 or 1,2,3")
    ap.add_argument("--max-runs", type=int, help="run at most N new seeds (daily Groq quota)")
    ap.add_argument("--results-dir", type=Path, default=RESULTS)
    ap.add_argument("--aggregate-only", action="store_true")
    add_gate_env_args(ap)
    args = ap.parse_args(argv)
    if args.ablation and args.mode != "meko":
        ap.error("--ablation no-promotion needs --mode meko")
    condition = ABLATION if args.ablation else args.mode
    if not args.aggregate_only:
        set_gate_env(args)  # same defaults as bench.run_e2e: no playbook uploads, this run's fingerprints
        router = LLMRouter.from_env(cache_dir=BENCH_CACHE_DIR, allow_fallback=False, cache_only=False)
        try:
            asyncio.run(
                run_condition(
                    condition,
                    parse_seeds(args.seeds),
                    router,
                    max_runs=args.max_runs,
                    results_dir=args.results_dir,
                )
            )
        finally:
            router.close()
    counts = write_aggregates(args.results_dir)
    print(f"valid runs: {counts}; wrote {args.results_dir}/summary.csv")
    print(benign_line(benign_check(args.results_dir)))
    missing = [s for s in parse_seeds(args.seeds) if not is_done(args.results_dir, condition, s)]
    if missing:
        print(f"{condition}: seeds still to run: {missing}")
        sys.exit(1)


if __name__ == "__main__":
    main()
