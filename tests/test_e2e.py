"""End-to-end bench (spec §13, nightly) + a fast harness wiring test with a fake pipeline.

Both run against a throwaway Postgres db `skill_issue_e2e` (migrated with Alembic), skipping if Postgres
is unreachable. The full run skips itself while api.hooks.pipeline is still the no-op (returns None)."""

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import psycopg
import pytest
from alembic.config import Config
from sqlalchemy import create_engine
from sqlalchemy.engine import Engine, make_url

import data.load
from alembic import command
from api import db
from bench.run_e2e import PipelineMissing, gate_failures, report, run_e2e, spec13_failures
from data.schema import Event
from sim.bus import EventBus
from sim.replayer import OnEvent

ROOT = Path(__file__).resolve().parent.parent
TEST_DB = "skill_issue_e2e"
T0 = datetime(2026, 1, 1, tzinfo=UTC)


@pytest.fixture
def test_db() -> Iterator[Engine]:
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
        command.upgrade(Config(str(ROOT / "alembic.ini")), "head")
        engine = create_engine(url, connect_args={"options": "-c timezone=utc"})
        mp.setattr(data.load, "engine", engine)
        db.SessionLocal.configure(bind=engine)
        try:
            yield engine
        finally:
            db.SessionLocal.configure(bind=db.engine)
            engine.dispose()


# ---- fast: harness + scoring wiring with a deterministic fake pipeline ------
def fixture_events() -> list[dict]:
    rows = [  # (hour, user, campaign, is_attack, takeover, is_attack_ip)
        (1, "u_a", "cs_01", True, False, False),
        (2, "u_a", "cs_01", True, False, True),  # caught here: 2 events in
        (3, "u_a", "cs_01", True, True, False),
        (5, "u_f", "cs_02", True, False, False),  # never on an attack IP -> missed
        (6, "u_f", "cs_02", True, True, False),
        (7, "u_c", None, False, False, True),  # benign on a flagged IP -> false step-up
        (8, "u_e", "dc_01", False, False, False),  # decoy left alone -> counts as caught
        (9, "u_d", None, False, False, False),
        (25, "u_b", "cs_01r", True, False, True),  # returning: caught on its 1st event
        (26, "u_b", "cs_01r", True, True, False),
    ]
    return [
        {
            "event_id": f"ev_{i:03d}",
            "ts": T0 + timedelta(hours=h),
            "day": h // 24 + 1,
            "type": "login",
            "user_id": u,
            "payload": {"success": True, "is_attack_ip": ip},
            "truth": {"campaign_id": c, "is_attack": a, "is_takeover_point": t},
        }
        for i, (h, u, c, a, t, ip) in enumerate(rows, start=1)
    ]


def fake_pipeline(run_id: str, mode: str, bus: EventBus) -> OnEvent:
    async def on_event(ev: Event) -> None:
        if not ev.payload.get("is_attack_ip"):
            return
        with db.SessionLocal() as s:
            s.add(
                db.Case(
                    case_id=f"c_{ev.event_id}",
                    run_id=run_id,
                    user_id=ev.user_id,
                    opened_at=ev.ts,
                    trigger_event_id=ev.event_id,
                    risk_at_open=0.9,
                )
            )
            s.add(
                db.LlmCall(
                    call_id=f"l_{ev.event_id}",
                    run_id=run_id,
                    agent="analyst",
                    provider="fake",
                    model="fake",
                    prompt_hash="x",
                )
            )
            s.flush()
            s.add(
                db.Decision(
                    decision_id=f"d_{ev.event_id}",
                    case_id=f"c_{ev.event_id}",
                    run_id=run_id,
                    action="STEP_UP",
                    confidence=0.9,
                    decided_at=ev.ts,
                )
            )
            s.commit()
        bus.publish("decision", {"user_id": ev.user_id, "action": "STEP_UP"})

    return on_event


async def test_harness_with_fake_pipeline(test_db: Engine) -> None:
    evs = fixture_events()
    with db.SessionLocal() as s:
        s.add_all(db.User(user_id=u) for u in sorted({e["user_id"] for e in evs}))
        s.flush()
        s.add_all(db.EventRow(**e) for e in evs)
        s.commit()

    r = await run_e2e(pipeline=fake_pipeline)

    assert (r.caught, r.total_campaigns) == (3, 4)
    assert {c.campaign_id: c.caught for c in r.campaigns} == {"cs_01": True, "cs_01r": True, "cs_02": False}
    assert (r.benign_escalated, r.benign_blocked) == (1, 0)
    assert r.returning == {"cs_01r": (2, 1)} and r.returning_earlier == 1
    assert (r.decisions, r.llm_calls) == (3, 3)
    overall = {n: v for n, v, d in r.metrics if d is None}
    assert overall["caught_before_takeover"] == pytest.approx(2 / 3)
    assert "caught 3/4 < 10" in gate_failures(r) and "caught 3/4 < 12" in spec13_failures(r)

    with pytest.raises(PipelineMissing):
        await run_e2e(pipeline=lambda run_id, mode, bus: None)
    with db.SessionLocal() as s:
        assert s.query(db.Run).count() == 1  # the no-op run row was cleaned up


# ---- nightly: full 5-day run through the real pipeline (spec §13) -----------
@pytest.mark.e2e
async def test_full_run_meets_spec13(test_db: Engine) -> None:
    if not (ROOT / "data/out/events.jsonl").exists():
        pytest.skip("data/out/events.jsonl missing: run `uv run python -m data.synthesize`")
    data.load.load(ROOT / "data/out")
    try:
        r = await run_e2e()
    except PipelineMissing as e:
        pytest.skip(f"agents pipeline not wired yet: {e}")
    fails = spec13_failures(r)
    assert not fails, report(r, fails, "§13 end-to-end")
