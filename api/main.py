"""FastAPI app (spec §9): REST for reads/actions + one SSE stream per run. Response shapes: api/schemas.py.
Agent/Meko behaviour plugs in via api/hooks.py; everything here works from Postgres rows alone."""

from __future__ import annotations

import asyncio
import csv
import hmac
import json
import os
import subprocess
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Annotated, Any, Literal
from uuid import uuid4

from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, StreamingResponse
from sqlalchemy import any_, distinct, func, literal, select, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from api import hooks
from api.db import (
    Case,
    Decision,
    EventRow,
    LlmCall,
    MekoCall,
    Metric,
    Pattern,
    Run,
    ScoreRow,
    SelfLearning,
    SessionLocal,
    User,
)
from api.schemas import (
    BenchRow,
    BenchSummary,
    CaseDetail,
    CaseStatus,
    CaseSummary,
    CaseTrace,
    DayMetric,
    DecisionOut,
    EventOut,
    EvidenceBullet,
    Health,
    PatternOut,
    PatternStatus,
    RunCounters,
    RunCreate,
    RunStatus,
    ScoreOut,
    SelfLearnOut,
)
from bench.export import REPRODUCE, RESULTS
from bench.score import Dec, campaign_results
from data.schema import UserProfile
from sim.bus import EventBus
from sim.replayer import MAX_SLEEP_S, Replayer, load_events, row_to_event

SIGNAL_MIN = 0.4
HEARTBEAT_S = 15.0
DEMO_SPEED = 100.0
REPLAY_MAX_SLEEP = MAX_SLEEP_S  # tests set 0 for instant replay

app = FastAPI(title="Skill Issue API")
app.add_middleware(
    CORSMiddleware,
    allow_origins=[os.getenv("WEB_ORIGIN", "http://localhost:3000")],
    allow_methods=["*"],
    allow_headers=["*"],
)


def require_token(x_demo_token: Annotated[str | None, Header()] = None) -> None:
    if not x_demo_token:
        raise HTTPException(401, "missing X-Demo-Token header")
    expected = os.getenv("DEMO_TOKEN", "")
    if not expected or not hmac.compare_digest(x_demo_token, expected):
        raise HTTPException(403, "invalid demo token")


def get_db() -> Iterator[Session]:
    with SessionLocal() as s:
        yield s


DB = Annotated[Session, Depends(get_db)]
WRITE = [Depends(require_token)]


def _get[T](s: Session, model: type[T], key: str) -> T:
    row = s.get(model, key)
    if row is None:
        raise HTTPException(404, f"{model.__name__} {key} not found")
    return row


# ---- runs -----------------------------------------------------------------
@dataclass
class LiveRun:
    run_id: str
    replayer: Replayer
    bus: EventBus
    task: asyncio.Task[None] | None = field(default=None, repr=False)


RUNS: dict[str, LiveRun] = {}  # this process's runs; one active at a time
_runs_lock = asyncio.Lock()


def _active() -> LiveRun | None:
    return next((r for r in RUNS.values() if r.replayer.state in ("running", "paused")), None)


def _git_sha() -> str | None:
    try:
        cmd = ["git", "rev-parse", "--short", "HEAD"]
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=2)
        return out.stdout.strip() or None
    except OSError:
        return None


async def _drive(live: LiveRun) -> None:
    rp = live.replayer
    try:
        await rp.run()
    finally:
        if rp.state in ("running", "paused"):  # pipeline raised mid-run
            rp.state = "stopped"
            live.bus.publish("run_end", {"state": "stopped", "events": rp.index, "error": True})
        with SessionLocal() as s:
            run = s.get(Run, live.run_id)
            if run is not None:
                run.ended_at = datetime.now(UTC)
                s.commit()


def _count(s: Session, model: Any, run_id: str, *where: Any) -> int:
    return s.scalar(select(func.count()).select_from(model).where(model.run_id == run_id, *where)) or 0


def _run_status(s: Session, run_id: str) -> RunStatus:
    run = _get(s, Run, run_id)
    live = RUNS.get(run_id)
    counters = RunCounters(
        signals=_count(s, ScoreRow, run_id, ScoreRow.final_score >= SIGNAL_MIN),
        cases=_count(s, Case, run_id),
        decisions=_count(s, Decision, run_id),
        llm_calls=_count(s, LlmCall, run_id),
        meko_calls=_count(s, MekoCall, run_id),
    )
    if live is not None:
        rp = live.replayer
        counters.events = rp.index
        return RunStatus(
            run_id=run_id,
            mode=run.mode,
            seed=run.seed,
            state=rp.state,
            day=rp.day,
            sim_time=rp.sim_time,
            progress=rp.progress,
            counters=counters,
        )
    # run from another process (e.g. bench): only Postgres knows about it
    done = run.ended_at is not None
    if done:
        counters.events = s.scalar(select(func.count()).select_from(EventRow)) or 0
    return RunStatus(
        run_id=run_id,
        mode=run.mode,
        seed=run.seed,
        state="finished" if done else "stopped",
        day=s.scalar(select(func.max(EventRow.day))) or 1,
        sim_time=None,
        progress=1.0 if done else 0.0,
        counters=counters,
    )


@app.post("/runs", response_model=RunStatus, status_code=201, dependencies=WRITE)
async def create_run(body: RunCreate) -> RunStatus:
    async with _runs_lock:
        if (active := _active()) is not None:
            raise HTTPException(409, f"run {active.run_id} is active; stop it first")
        run_id = f"run_{uuid4().hex[:8]}"
        speed = DEMO_SPEED if body.demo else body.speed
        with SessionLocal() as s:
            s.add(
                Run(
                    run_id=run_id,
                    mode=body.mode,
                    seed=body.seed,
                    started_at=datetime.now(UTC),
                    config={"speed": speed, "demo": body.demo},
                    git_sha=_git_sha(),
                )
            )
            s.commit()
        events = await asyncio.to_thread(load_events)
        bus = EventBus()
        rp = Replayer(events, bus, speed, hooks.pipeline(run_id, body.mode, bus), max_sleep=REPLAY_MAX_SLEEP)
        live = RUNS[run_id] = LiveRun(run_id, rp, bus)
        live.task = asyncio.create_task(_drive(live))
    with SessionLocal() as s:
        return _run_status(s, run_id)


def _live(run_id: str) -> LiveRun:
    if (live := RUNS.get(run_id)) is None:
        raise HTTPException(404, f"run {run_id} is not live on this server")
    return live


@app.post("/runs/{run_id}/pause", response_model=RunStatus, dependencies=WRITE)
def pause_run(run_id: str, s: DB) -> RunStatus:
    _live(run_id).replayer.pause()
    return _run_status(s, run_id)


@app.post("/runs/{run_id}/resume", response_model=RunStatus, dependencies=WRITE)
def resume_run(run_id: str, s: DB) -> RunStatus:
    _live(run_id).replayer.resume()
    return _run_status(s, run_id)


@app.post("/runs/{run_id}/stop", response_model=RunStatus, dependencies=WRITE)
def stop_run(run_id: str, s: DB) -> RunStatus:
    _live(run_id).replayer.stop()
    return _run_status(s, run_id)


@app.get("/runs/{run_id}", response_model=RunStatus)
def get_run(run_id: str, s: DB) -> RunStatus:
    return _run_status(s, run_id)


@app.get("/runs/{run_id}/stream")
async def stream_run(run_id: str, reveal: bool = False) -> StreamingResponse:
    live = _live(run_id)
    q = live.bus.subscribe()  # replays history first, so late subscribers see the run in order

    async def gen() -> AsyncIterator[str]:
        try:
            while True:
                try:
                    name, data = await asyncio.wait_for(q.get(), HEARTBEAT_S)
                except TimeoutError:
                    yield ": heartbeat\n\n"
                    continue
                if not reveal:
                    data = {k: v for k, v in data.items() if k != "truth"}
                yield f"event: {name}\ndata: {json.dumps(data, default=str)}\n\n"
                if name == "run_end":
                    return
        finally:
            live.bus.unsubscribe(q)

    return StreamingResponse(
        gen(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


# ---- cases ----------------------------------------------------------------
def _latest_decision(s: Session, case_id: str) -> Decision | None:
    return s.scalars(
        select(Decision).where(Decision.case_id == case_id).order_by(Decision.decided_at.desc()).limit(1)
    ).first()


def _summary(s: Session, c: Case) -> CaseSummary:
    d = _latest_decision(s, c.case_id)
    trigger = s.get(EventRow, c.trigger_event_id)
    pids = s.scalars(
        select(ScoreRow.matched_pattern_ids)
        .join(EventRow, EventRow.event_id == ScoreRow.event_id)
        .where(ScoreRow.run_id == c.run_id, EventRow.user_id == c.user_id)
    )
    return CaseSummary(
        case_id=c.case_id,
        run_id=c.run_id,
        user_id=c.user_id,
        opened_at=c.opened_at,
        day=trigger.day if trigger else 1,
        risk_at_open=c.risk_at_open,
        status=c.status,
        action=d.action if d else None,
        matched_pattern_ids=sorted({p for ids in pids for p in ids or []}),
    )


def _signals(s: Session, c: Case, d: Decision | None) -> list[ScoreRow]:
    """The account's signals in the run, oldest first, up to the decision: later events (a payment after
    a step-up) were not evidence for it, though the Why view used to list them as if they were."""
    q = (
        select(ScoreRow)
        .join(EventRow, EventRow.event_id == ScoreRow.event_id)
        .where(ScoreRow.run_id == c.run_id, EventRow.user_id == c.user_id, ScoreRow.final_score >= SIGNAL_MIN)
        .order_by(EventRow.ts, ScoreRow.id)
    )
    if d is not None:
        q = q.where(EventRow.ts <= d.decided_at)
    return list(s.scalars(q))


def _pattern_out(s: Session, p: Pattern) -> PatternOut:
    used = s.scalar(
        select(func.count(distinct(ScoreRow.agent))).where(
            literal(p.pattern_id) == any_(ScoreRow.matched_pattern_ids)
        )
    )
    return PatternOut.model_validate(
        {
            **{k: getattr(p, k) for k in PatternOut.model_fields if k != "used_by_agents"},
            "used_by_agents": used or 0,
        }
    )


def _lead_events(s: Session, user_id: str, d: Decision | None) -> int | None:
    if d is None:
        return None
    rows = s.scalars(select(EventRow).where(EventRow.user_id == user_id))
    res = campaign_results([row_to_event(r) for r in rows], [Dec(user_id, d.action, d.decided_at)])
    return res[0].lead_time if res else None


def _detail(s: Session, case_id: str, reveal: bool) -> CaseDetail:
    c = _get(s, Case, case_id)
    d = _latest_decision(s, case_id)
    anchor = d.decided_at if d else c.opened_at
    rows = s.scalars(
        select(EventRow)
        .where(
            EventRow.user_id == c.user_id, EventRow.ts >= anchor - timedelta(hours=48), EventRow.ts <= anchor
        )
        .order_by(EventRow.ts, EventRow.event_id)
    )
    events = [
        EventOut(**e.model_dump(exclude=None if reveal else {"truth"})) for e in map(row_to_event, rows)
    ]
    signals = _signals(s, c, d)
    pids = sorted({p for sc in signals for p in sc.matched_pattern_ids or []})
    user = s.get(User, c.user_id)
    return CaseDetail(
        **_summary(s, c).model_dump(),
        profile=UserProfile.model_validate(user, from_attributes=True) if user else None,
        events=events,
        signals=[ScoreOut.model_validate(sc, from_attributes=True) for sc in signals],
        matched_patterns=[
            _pattern_out(s, p) for p in s.scalars(select(Pattern).where(Pattern.pattern_id.in_(pids)))
        ],
        decision=DecisionOut.model_validate(d, from_attributes=True) if d else None,
        takeover_lead_events=_lead_events(s, c.user_id, d) if reveal else None,
    )


@app.get("/cases", response_model=list[CaseSummary])
def list_cases(s: DB, run_id: str | None = None, status: CaseStatus | None = None) -> list[CaseSummary]:
    q = select(Case).order_by(Case.opened_at)
    if run_id:
        q = q.where(Case.run_id == run_id)
    if status:
        q = q.where(Case.status == status)
    # shortcut: N+1 per case (decision, trigger day, pattern ids); fine for ~60 cases, batch if lists grow
    return [_summary(s, c) for c in s.scalars(q)]


@app.get("/cases/{case_id}", response_model=CaseDetail)
def get_case(case_id: str, s: DB, reveal: bool = False) -> CaseDetail:
    return _detail(s, case_id, reveal)


def _reasons(features: dict[str, Any]) -> str:
    if isinstance(r := features.get("reasons"), list) and r:
        return "; ".join(map(str, r))
    shown = [f"{k}={v}" for k, v in features.items() if v not in (None, False, 0, "", [])]
    return ", ".join(shown) or "no features"


def _fallback_trace(c: Case, d: Decision | None, signals: list[ScoreRow]) -> CaseTrace:
    """Deterministic plain-English trace from Postgres rows (used until the Meko conversation hook exists)."""
    # The 3 strongest signals with distinct reasons, shown oldest first (`signals` is in time order).
    seen: set[tuple[str, str]] = set()
    picked: list[int] = []
    for i in sorted(range(len(signals)), key=lambda i: -signals[i].final_score):
        key = (signals[i].agent, _reasons(signals[i].features))
        if key not in seen and len(picked) < 3:
            seen.add(key)
            picked.append(i)
    top = [signals[i] for i in sorted(picked)]
    pattern_ids = sorted({p for sc in signals for p in sc.matched_pattern_ids or []})
    agents = ", ".join(sorted({sc.agent for sc in signals})) or "no agent"
    if d:
        verdict = (
            f"{d.action} on {c.user_id} at {d.confidence:.0%} confidence, based on "
            f"{len(signals)} risk signal(s) from {agents}."
        )
    else:
        verdict = (
            f"Case open on {c.user_id}: combined risk {c.risk_at_open:.2f} crossed the threshold; "
            "no decision yet."
        )
    return CaseTrace(
        verdict_sentence=verdict,
        evidence=[
            EvidenceBullet(
                text=f"{sc.agent} scored {sc.event_id} at {sc.final_score:.2f}: {_reasons(sc.features)}",
                source_kind="fingerprint" if sc.matched_pattern_ids else "signal",
                source_id=sc.matched_pattern_ids[0] if sc.matched_pattern_ids else sc.event_id,
            )
            for sc in top
        ],
        steps_considered=[
            f"Read {len(signals)} risk signal(s) >= {SIGNAL_MIN} for {c.user_id} in run {c.run_id}",
            f"Checked {len(pattern_ids)} matched attacker fingerprint(s)",
            f"Decided {d.action}" if d else "Waiting for the Case Analyst",
        ],
        what_would_change_my_mind=(
            "A successful step-up from a known device in the home country, or the account owner "
            "confirming the activity, would lower the risk."
        ),
        cost={
            "tokens": float((d.tokens_in + d.tokens_out) if d else 0),
            "meko_searches": 0.0,
            "latency_ms": float(d.latency_ms if d else 0),
        },
        technical={
            "source": "postgres_fallback",
            "meko_conversation_id": d.meko_conversation_id if d else None,
            "meko_artifact_hash": d.meko_artifact_hash if d else None,
            "matched_pattern_ids": pattern_ids,
            "signal_event_ids": [sc.event_id for sc in signals],
        },
    )


@app.get("/cases/{case_id}/trace", response_model=CaseTrace)
def get_trace(case_id: str, s: DB) -> CaseTrace:
    c = _get(s, Case, case_id)
    d = _latest_decision(s, case_id)
    return hooks.meko_trace(case_id, d.meko_conversation_id if d else None) or _fallback_trace(
        c, d, _signals(s, c, d)
    )


@app.get("/cases/{case_id}/artifact")
def get_artifact(case_id: str, s: DB) -> JSONResponse:
    d = _latest_decision(s, case_id)
    body = hooks.case_artifact(case_id, d.meko_artifact_hash if d else None)
    if body is None:  # Postgres-built case file until the Meko artifact wrapper exists
        detail = _detail(s, case_id, reveal=False)
        body = {
            "source": "postgres",
            "case": detail.model_dump(mode="json"),
            "trace": get_trace(case_id, s).model_dump(mode="json"),
        }
    return JSONResponse(body, headers={"Content-Disposition": f'attachment; filename="{case_id}.json"'})


def _verdict(s: Session, case_id: str, verdict: Literal["confirmed", "dismissed"]) -> CaseSummary:
    c = _get(s, Case, case_id)
    c.status = verdict
    s.commit()
    hooks.on_verdict(case_id, verdict)
    return _summary(s, c)


@app.post("/cases/{case_id}/confirm", response_model=CaseSummary, dependencies=WRITE)
def confirm_case(case_id: str, s: DB) -> CaseSummary:
    return _verdict(s, case_id, "confirmed")


@app.post("/cases/{case_id}/dismiss", response_model=CaseSummary, dependencies=WRITE)
def dismiss_case(case_id: str, s: DB) -> CaseSummary:
    return _verdict(s, case_id, "dismissed")


@app.post("/cases/{case_id}/resume", dependencies=WRITE)
def resume_case(case_id: str, s: DB) -> dict[str, Any]:
    _get(s, Case, case_id)
    if (out := hooks.resume_case(case_id)) is None:
        raise HTTPException(
            501, "workflow resume is the Case Analyst's job (agents/); wire api.hooks.resume_case"
        )
    return out


# ---- patterns -------------------------------------------------------------
@app.get("/patterns", response_model=list[PatternOut])
def list_patterns(s: DB, status: PatternStatus | None = None) -> list[PatternOut]:
    q = select(Pattern).order_by(Pattern.pattern_id)
    if status:
        q = q.where(Pattern.status == status)
    return [_pattern_out(s, p) for p in s.scalars(q)]


def _review(s: Session, pattern_id: str, approve: bool) -> PatternOut:
    p = _get(s, Pattern, pattern_id)
    if p.status != "draft":
        raise HTTPException(409, f"pattern {pattern_id} is {p.status}, not draft")
    p.status = "approved" if approve else "rejected"
    p.approved_by, p.approved_at = "analyst", datetime.now(UTC)
    s.commit()
    (hooks.promote_pattern if approve else hooks.reject_pattern)(pattern_id, p.meko_memory_id)
    s.refresh(p)  # the promote hook may have moved it to "promoted"
    return _pattern_out(s, p)


@app.post("/patterns/{pattern_id}/approve", response_model=PatternOut, dependencies=WRITE)
def approve_pattern(pattern_id: str, s: DB) -> PatternOut:
    return _review(s, pattern_id, approve=True)


@app.post("/patterns/{pattern_id}/reject", response_model=PatternOut, dependencies=WRITE)
def reject_pattern(pattern_id: str, s: DB) -> PatternOut:
    return _review(s, pattern_id, approve=False)


# ---- metrics / bench / selflearning / health ------------------------------
@app.get("/metrics", response_model=list[DayMetric])
def get_metrics(run_id: str, s: DB) -> list[DayMetric]:
    rows = s.scalars(
        select(Metric).where(Metric.run_id == run_id).order_by(Metric.day.nulls_first(), Metric.name)
    )
    return [DayMetric(day=m.day, name=m.name, value=m.value) for m in rows]


def _read_csv(path: Path) -> list[dict[str, str]]:
    if not path.exists():
        return []
    with path.open() as f:
        return list(csv.DictReader(f))


def _num(v: str | None) -> float | None:
    return float(v) if v not in (None, "") else None


def _returning_total() -> int:
    import yaml

    from data.synthesize import CAMPAIGNS_YAML

    campaigns = yaml.safe_load(CAMPAIGNS_YAML.read_text(encoding="utf-8"))["campaigns"]
    return sum(1 for c in campaigns if c.get("returns_of"))


@app.get("/bench/summary", response_model=BenchSummary)
def bench_summary() -> BenchSummary:
    rows = [
        BenchRow(
            metric=r["metric"],
            baseline_mean=_num(r["baseline_mean"]),
            baseline_std=_num(r["baseline_std"]),
            meko_mean=_num(r["meko_mean"]),
            meko_std=_num(r["meko_std"]),
            n_baseline=int(r["n_baseline"]),
            n_meko=int(r["n_meko"]),
        )
        for r in _read_csv(RESULTS / "summary.csv")
    ]
    by_day: list[dict[str, float | int | None]] = [
        {"day": int(r["day"]), "baseline": _num(r["baseline"]), "meko": _num(r["meko"])}
        for r in _read_csv(RESULTS / "lead_time_by_day.csv")
    ]
    stopped: dict[str, list[int]] = {}
    for path in sorted((RESULTS / "runs").glob("*_seed*.json")):
        rec = json.loads(path.read_text(encoding="utf-8"))
        if rec.get("valid") and rec.get("returning_stopped") is not None:
            stopped.setdefault(path.stem.split("_seed")[0], []).append(int(rec["returning_stopped"]))
    check_path = RESULTS / "benign_check.json"
    check = json.loads(check_path.read_text(encoding="utf-8")) if check_path.exists() else None
    return BenchSummary(rows=rows, lead_time_by_day=by_day, reproduce=REPRODUCE,
                        returning_stopped=stopped, returning_total=_returning_total(), benign_check=check)


@app.get("/selflearning", response_model=list[SelfLearnOut])
def get_selflearning(s: DB, day: int | None = None, run_id: str | None = None) -> list[SelfLearnOut]:
    q = select(SelfLearning).order_by(SelfLearning.day, SelfLearning.id)
    if day is not None:
        q = q.where(SelfLearning.day == day)
    if run_id:
        q = q.where(SelfLearning.run_id == run_id)
    return [SelfLearnOut.model_validate(r, from_attributes=True) for r in s.scalars(q)]


LLM_KEYS = {"groq": "GROQ_API_KEY"}


@app.get("/health", response_model=Health)
def health() -> Health:
    try:
        with SessionLocal() as s:
            s.execute(text("select 1"))
        pg = True
    except SQLAlchemyError:
        pg = False
    has_meko = bool(os.getenv("MEKO_LIBRARIAN_API_KEY") or os.getenv("MEKO_FIELD_API_KEY"))
    return Health(
        ok=pg,
        postgres=pg,
        meko=hooks.meko_status() if has_meko else "unconfigured",
        # shortcut: key presence only, no provider ping; upgrade when llm/ exposes a health check
        llm={p: "ok" if os.getenv(k) else "unconfigured" for p, k in LLM_KEYS.items()},
        quota=hooks.quota(),
        demo_mode=os.getenv("DEMO_MODE", "false").lower() in ("1", "true", "yes"),
    )
