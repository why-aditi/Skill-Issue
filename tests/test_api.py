"""API tests against a throwaway Postgres db `skill_issue_test` (migrated with Alembic). Skips if Postgres
is unreachable."""

import json
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import psycopg
import pytest
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session

import api.main
from alembic import command
from api import db
from api.schemas import (
    SSE_PAYLOADS,
    BenchSummary,
    CaseDetail,
    CaseSummary,
    CaseTrace,
    Health,
    PatternOut,
    RunStatus,
)

ROOT = Path(__file__).resolve().parent.parent
TEST_DB = "skill_issue_test"
TOKEN = {"X-Demo-Token": "test-token"}
T0 = datetime(2026, 1, 1, tzinfo=UTC)


def at(h: float) -> datetime:
    return T0 + timedelta(hours=h)


def seed(s: Session) -> None:
    s.add_all([db.User(user_id="u_a", home_country="IN"), db.User(user_id="u_b", home_country="IN")])
    s.flush()
    for i, (h, user, truth) in enumerate(
        [
            (1, "u_a", {"campaign_id": "cs_01", "is_attack": True}),
            (2, "u_a", {"campaign_id": "cs_01", "is_attack": True}),
            (3, "u_a", {"campaign_id": "cs_01", "is_attack": True, "is_takeover_point": True}),
            (25, "u_b", {}),
            (26, "u_b", {}),
        ],
        start=1,
    ):
        s.add(
            db.EventRow(
                event_id=f"ev_{i}",
                ts=at(h),
                day=int(h // 24) + 1,
                type="login",
                user_id=user,
                payload={"success": True},
                truth=truth,
            )
        )
    s.add(db.Run(run_id="r_fix", mode="meko", seed=1, started_at=at(0), ended_at=at(30)))
    s.flush()
    s.add_all(
        [
            db.ScoreRow(
                event_id="ev_1",
                agent="login_sentinel",
                run_id="r_fix",
                base_score=0.6,
                pattern_boost=0.1,
                final_score=0.7,
                features={"reasons": ["new ASN"]},
                matched_pattern_ids=["p_1"],
            ),
            db.ScoreRow(
                event_id="ev_2",
                agent="device",
                run_id="r_fix",
                base_score=0.5,
                final_score=0.5,
                features={"new_device": True},
                matched_pattern_ids=[],
            ),
            db.ScoreRow(  # same reasons as ev_1's: one evidence bullet, not two
                event_id="ev_2",
                agent="login_sentinel",
                run_id="r_fix",
                base_score=0.6,
                final_score=0.6,
                features={"reasons": ["new ASN"]},
                matched_pattern_ids=[],
            ),
            db.ScoreRow(  # after c_1's decision (at(2)): not evidence for it
                event_id="ev_3",
                agent="transaction",
                run_id="r_fix",
                base_score=0.9,
                final_score=0.9,
                features={"reasons": ["new payee"]},
                matched_pattern_ids=[],
            ),
            db.ScoreRow(
                event_id="ev_4",
                agent="login_sentinel",
                run_id="r_fix",
                base_score=0.2,
                final_score=0.2,
                features={},
                matched_pattern_ids=[],
            ),
            db.Case(
                case_id="c_1",
                run_id="r_fix",
                user_id="u_a",
                opened_at=at(2),
                trigger_event_id="ev_2",
                risk_at_open=0.7,
                status="decided",
            ),
            db.Case(
                case_id="c_2",
                run_id="r_fix",
                user_id="u_b",
                opened_at=at(26),
                trigger_event_id="ev_5",
                risk_at_open=0.61,
                status="open",
            ),
            db.Pattern(
                pattern_id="p_1", status="draft", source_case_ids=["c_0"], features={"text": "asn 64512"}
            ),
            db.Pattern(pattern_id="p_2", status="promoted", source_case_ids=[], features={}),
            db.Pattern(pattern_id="p_3", status="draft", source_case_ids=[], features={}),
            db.Metric(run_id="r_fix", name="caught_before_takeover", value=1.0, day=None),
            db.Metric(run_id="r_fix", name="lead_time", value=1.0, day=1),
            db.SelfLearning(
                run_id="r_fix",
                day=1,
                query="q",
                gap_kind="playbook",
                score_before=0.3,
                score_after=0.8,
                verdict="improved",
            ),
        ]
    )
    s.flush()
    s.add(
        db.Decision(
            decision_id="d_1",
            case_id="c_1",
            run_id="r_fix",
            action="STEP_UP",
            confidence=0.8,
            decided_at=at(2),
            tokens_in=900,
            tokens_out=100,
            latency_ms=1200,
        )
    )
    s.commit()


@pytest.fixture(scope="module")
def client() -> Iterator[TestClient]:
    base = make_url(db.DATABASE_URL)
    admin = base.set(drivername="postgresql", database="postgres").render_as_string(hide_password=False)
    try:
        with psycopg.connect(admin, autocommit=True, connect_timeout=3) as conn:
            conn.execute(f"DROP DATABASE IF EXISTS {TEST_DB} WITH (FORCE)")
            conn.execute(f"CREATE DATABASE {TEST_DB}")
    except psycopg.OperationalError as e:
        pytest.skip(f"Postgres unreachable: {e}")
    url = base.set(database=TEST_DB).render_as_string(hide_password=False)
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("DATABASE_URL", url)
        mp.setenv("DEMO_TOKEN", TOKEN["X-Demo-Token"])
        for k in ("MEKO_LIBRARIAN_API_KEY", "MEKO_FIELD_API_KEY", "GROQ_API_KEY"):
            mp.delenv(k, raising=False)
        mp.setattr(api.main, "REPLAY_MAX_SLEEP", 0.0)
        command.upgrade(Config(str(ROOT / "alembic.ini")), "head")
        engine = create_engine(url)
        db.SessionLocal.configure(bind=engine)
        try:
            with db.SessionLocal() as s:
                seed(s)
            with TestClient(api.main.app) as c:
                yield c
        finally:
            db.SessionLocal.configure(bind=db.engine)
            engine.dispose()


def sse(c: TestClient, url: str) -> list[tuple[str, dict]]:
    out: list[tuple[str, dict]] = []
    with c.stream("GET", url) as r:
        assert r.status_code == 200 and r.headers["content-type"].startswith("text/event-stream")
        name = None
        for line in r.iter_lines():
            if line.startswith("event: "):
                name = line[7:]
            elif line.startswith("data: "):
                out.append((name, json.loads(line[6:])))
    return out


WRITES = [
    "/runs",
    "/runs/r_fix/pause",
    "/runs/r_fix/resume",
    "/runs/r_fix/stop",
    "/cases/c_1/confirm",
    "/cases/c_1/dismiss",
    "/cases/c_1/resume",
    "/patterns/p_1/approve",
    "/patterns/p_1/reject",
]


@pytest.mark.parametrize("path", WRITES)
def test_writes_need_token(client: TestClient, path: str) -> None:
    assert client.post(path, json={}).status_code == 401
    assert client.post(path, json={}, headers={"X-Demo-Token": "nope"}).status_code == 403


def test_health(client: TestClient) -> None:
    h = Health.model_validate(client.get("/health").json())
    assert h.ok and h.postgres and h.meko == "unconfigured" and h.llm["groq"] == "unconfigured"


def test_cases_list(client: TestClient) -> None:
    rows = [CaseSummary.model_validate(r) for r in client.get("/cases", params={"run_id": "r_fix"}).json()]
    assert [(r.case_id, r.day, r.action, r.matched_pattern_ids) for r in rows] == [
        ("c_1", 1, "STEP_UP", ["p_1"]),
        ("c_2", 2, None, []),
    ]
    assert [r["case_id"] for r in client.get("/cases", params={"status": "open"}).json()] == ["c_2"]


def test_case_detail(client: TestClient) -> None:
    d = CaseDetail.model_validate(client.get("/cases/c_1").json())
    assert [e.event_id for e in d.events] == ["ev_1", "ev_2"]
    assert all(e.truth is None for e in d.events) and d.takeover_lead_events is None
    assert [s.event_id for s in d.signals] == ["ev_1", "ev_2", "ev_2"]  # none after the decision
    assert [p.pattern_id for p in d.matched_patterns] == ["p_1"] and d.matched_patterns[0].used_by_agents == 1
    assert d.decision and d.decision.action == "STEP_UP" and d.profile and d.profile.home_country == "IN"
    r = CaseDetail.model_validate(client.get("/cases/c_1", params={"reveal": 1}).json())
    assert r.events[0].truth.campaign_id == "cs_01" and r.takeover_lead_events == 1
    assert client.get("/cases/nope").status_code == 404


def test_trace_and_artifact(client: TestClient) -> None:
    t = CaseTrace.model_validate(client.get("/cases/c_1/trace").json())
    assert t.verdict_sentence.startswith("STEP_UP") and len(t.evidence) == 2
    assert t.evidence[0].source_kind == "fingerprint" and t.cost["tokens"] == 1000
    # time order, no post-decision signal (ev_3), no repeat of ev_1's reasons
    assert [b.text.split()[0] + " " + b.text.split()[2] for b in t.evidence] == [
        "login_sentinel ev_1", "device ev_2"]
    assert "3 risk signal(s)" in t.verdict_sentence
    open_trace = CaseTrace.model_validate(client.get("/cases/c_2/trace").json())
    assert "no decision" in open_trace.verdict_sentence
    a = client.get("/cases/c_1/artifact")
    assert a.status_code == 200 and a.json()["case"]["case_id"] == "c_1"


def test_verdicts_and_resume(client: TestClient) -> None:
    assert client.post("/cases/c_2/confirm", headers=TOKEN).json()["status"] == "confirmed"
    assert client.post("/cases/c_2/dismiss", headers=TOKEN).json()["status"] == "dismissed"
    assert client.post("/cases/c_2/resume", headers=TOKEN).status_code == 501


def test_patterns(client: TestClient) -> None:
    drafts = [
        PatternOut.model_validate(p) for p in client.get("/patterns", params={"status": "draft"}).json()
    ]
    assert [p.pattern_id for p in drafts] == ["p_1", "p_3"]
    ok = PatternOut.model_validate(client.post("/patterns/p_1/approve", headers=TOKEN).json())
    assert ok.status == "approved" and ok.approved_at is not None
    assert client.post("/patterns/p_1/approve", headers=TOKEN).status_code == 409
    assert client.post("/patterns/p_3/reject", headers=TOKEN).json()["status"] == "rejected"


def test_metrics_selflearning_bench(
    client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    m = client.get("/metrics", params={"run_id": "r_fix"}).json()
    assert m == [
        {"day": None, "name": "caught_before_takeover", "value": 1.0},
        {"day": 1, "name": "lead_time", "value": 1.0},
    ]
    assert client.get("/selflearning", params={"day": 1}).json()[0]["verdict"] == "improved"
    assert client.get("/selflearning", params={"day": 2}).json() == []
    monkeypatch.setattr(api.main, "RESULTS", tmp_path)
    assert BenchSummary.model_validate(client.get("/bench/summary").json()).rows == []
    (tmp_path / "summary.csv").write_text(
        "metric,baseline_mean,baseline_std,meko_mean,meko_std,n_baseline,n_meko\nlead_time_mean,1.0,,2.5,0.5,1,2\n"
    )
    (tmp_path / "lead_time_by_day.csv").write_text("day,baseline,meko\n3,1.0,4.0\n")
    b = BenchSummary.model_validate(client.get("/bench/summary").json())
    assert b.rows[0].meko_mean == 2.5 and b.rows[0].baseline_std is None
    assert b.lead_time_by_day == [{"day": 3, "baseline": 1.0, "meko": 4.0}] and "bench.export" in b.reproduce
    assert b.returning_stopped == {} and b.returning_total == 5  # 5 returning campaigns in campaigns.yaml
    (tmp_path / "runs").mkdir()
    runs = [("meko_seed01", True, 3), ("meko_seed02", True, 4), ("meko_seed03", False, 5),
            ("baseline_seed01", True, 0)]
    for name, valid, stopped in runs:
        rec = {"valid": valid, "returning_stopped": stopped}
        (tmp_path / "runs" / f"{name}.json").write_text(json.dumps(rec))
    b = BenchSummary.model_validate(client.get("/bench/summary").json())
    assert b.returning_stopped == {"baseline": [0], "meko": [3, 4]}  # per valid seed, in seed order
    assert b.benign_check is None
    check = {"mean": 27.8, "baseline_mean": 23.8, "passed": False}
    (tmp_path / "benign_check.json").write_text(json.dumps(check))
    b = BenchSummary.model_validate(client.get("/bench/summary").json())
    assert b.benign_check == check


def test_run_stream_order(client: TestClient) -> None:
    r = client.post("/runs", json={"mode": "baseline", "seed": 7, "speed": 500}, headers=TOKEN)
    assert r.status_code == 201
    run = RunStatus.model_validate(r.json())
    msgs = sse(client, f"/runs/{run.run_id}/stream")
    # the agents pipeline interleaves event_scored etc.; check the replayer's own frames in order
    replayer = [(n, d) for n, d in msgs if n in {"event", "day_end", "run_end"}]
    assert [(n, d.get("event_id") or d.get("day")) for n, d in replayer] == [
        ("event", "ev_1"),
        ("event", "ev_2"),
        ("event", "ev_3"),
        ("day_end", 1),
        ("event", "ev_4"),
        ("event", "ev_5"),
        ("day_end", 2),
        ("run_end", None),
    ]
    assert all("truth" not in d for _, d in replayer)
    for n, d in msgs:
        SSE_PAYLOADS[n].model_validate(d)  # stream frames match the typed SSE contract
    revealed = sse(client, f"/runs/{run.run_id}/stream?reveal=1")
    revealed_events = [d for n, d in revealed if n == "event"]
    assert revealed_events[2]["truth"]["is_takeover_point"] is True
    st = RunStatus.model_validate(client.get(f"/runs/{run.run_id}").json())
    assert st.state == "finished" and st.progress == 1.0 and st.counters.events == 5 and st.mode == "baseline"
    assert client.get("/runs/r_fix").json()["state"] == "finished"  # Postgres-only run
    assert client.post("/runs/r_fix/pause", headers=TOKEN).status_code == 404  # not live here


def test_one_run_at_a_time(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(api.main, "REPLAY_MAX_SLEEP", 0.2)
    run_id = client.post("/runs", json={"speed": 1}, headers=TOKEN).json()["run_id"]
    assert client.post("/runs", json={}, headers=TOKEN).status_code == 409
    assert client.post(f"/runs/{run_id}/pause", headers=TOKEN).json()["state"] == "paused"
    assert client.post(f"/runs/{run_id}/resume", headers=TOKEN).json()["state"] == "running"
    assert client.post(f"/runs/{run_id}/stop", headers=TOKEN).json()["state"] == "stopped"
    assert sse(client, f"/runs/{run_id}/stream")[-1][1]["state"] == "stopped"
