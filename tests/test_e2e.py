"""End-to-end bench (spec §13, nightly) + a fast harness wiring test with a fake pipeline.

Both run against a throwaway Postgres db `skill_issue_e2e` (migrated with Alembic), skipping if Postgres
is unreachable. The full run skips itself while api.hooks.pipeline is still the no-op (returns None)."""

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import psycopg
import pytest
from alembic.config import Config
from sqlalchemy import create_engine
from sqlalchemy.engine import Engine, make_url

import data.load
from agents.case_analyst import MONEY_REASON as MONEY
from alembic import command
from api import db
from bench.run_e2e import (
    FINGERPRINT_REASON,
    NO_BASELINE,
    E2EResult,
    PipelineMissing,
    ReturnResult,
    evaluate,
    gate_failures,
    report,
    run_e2e,
    score_stored,
    spec13_failures,
    with_baseline,
)
from bench.score import Dec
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
        base = await run_e2e("baseline")  # the control: returns and benign step-ups without Meko
        r = with_baseline(await run_e2e(), base)
    except PipelineMissing as e:
        pytest.skip(f"agents pipeline not wired yet: {e}")
    fails = spec13_failures(r)
    assert not fails, report(r, fails, "§13 end-to-end")


# ---- "stopped by memory" scoring (pure, no DB) -------------------------------
FP = FINGERPRINT_REASON


def _ev(i: int, hour: int, user: str, campaign: str | None, takeover: bool = False) -> Event:
    return Event.model_validate({
        "event_id": f"ev_{i:03d}", "ts": T0 + timedelta(hours=hour), "day": hour // 24 + 1, "type": "login",
        "user_id": user, "payload": {},
        "truth": {"campaign_id": campaign, "is_attack": campaign is not None, "is_takeover_point": takeover},
    })


# original cs_01 on u_a (hours 1-3), return cs_01r on u_b (hours 25-27), benign u_c and u_d
EVENTS = [
    _ev(1, 1, "u_a", "cs_01"), _ev(2, 2, "u_a", "cs_01"), _ev(3, 3, "u_a", "cs_01", takeover=True),
    _ev(4, 5, "u_c", None), _ev(5, 6, "u_d", None),
    _ev(6, 25, "u_b", "cs_01r"), _ev(7, 26, "u_b", "cs_01r"), _ev(8, 27, "u_b", "cs_01r", takeover=True),
]
RETURNS = {"cs_01r": "cs_01"}
LEARNED = {"fp_cs01": {"u_a"}}  # fingerprint learned from this run's case on the original's victim


def _d(user: str, action: str, hour: int, reason: str | None = None, *pids: str) -> Dec:
    return Dec(user, action, T0 + timedelta(hours=hour), 0, reason, pids)


def _score(decs: list[Dec], learned: dict[str, set[str]] = LEARNED, mode: str = "meko") -> E2EResult:
    return evaluate(f"r_{mode}", EVENTS, decs, 10, returns=RETURNS, pattern_users=learned, mode=mode)


def _only(r: E2EResult) -> ReturnResult:
    (x,) = r.returns
    return x


def test_step_up_then_fingerprint_block_counts() -> None:
    r = _score([_d("u_a", "STEP_UP", 1), _d("u_b", "BLOCK", 25, FP, "fp_cs01")])
    x = _only(r)
    assert (x.original_action, x.return_action, x.fingerprint_ids) == ("STEP_UP", "BLOCK", ("fp_cs01",))
    assert x.stopped_by_memory and r.returning_stopped == 1
    assert r.returning == {"cs_01r": (1, 1)} and r.returning_earlier == 0  # still reported, not gated


@pytest.mark.parametrize(
    ("decs", "learned", "why"),
    [
        ([_d("u_a", "BLOCK", 2, FP), _d("u_b", "BLOCK", 25, FP, "fp_cs01")], LEARNED, "already blocked"),
        ([_d("u_a", "STEP_UP", 1), _d("u_b", "STEP_UP", 25, None, "fp_cs01")], LEARNED, "got STEP_UP"),
        # a BLOCK at the takeover point is too late
        ([_d("u_a", "STEP_UP", 1), _d("u_b", "BLOCK", 27, FP, "fp_cs01")], LEARNED, "got nothing"),
        ([_d("u_a", "STEP_UP", 1), _d("u_b", "BLOCK", 25, MONEY, "fp_cs01")], LEARNED, "not the fp"),
        ([_d("u_a", "STEP_UP", 1), _d("u_b", "BLOCK", 25)], LEARNED, "reason not recorded"),
        ([_d("u_a", "STEP_UP", 1), _d("u_b", "BLOCK", 25, FP, "fp_x")], {"fp_x": {"u_c"}}, "not learned"),
        ([_d("u_a", "STEP_UP", 1), _d("u_b", "BLOCK", 25, FP, "fp_cs01")], {}, "not learned"),  # other run
    ],
)
def test_return_does_not_count(decs: list[Dec], learned: dict[str, set[str]], why: str) -> None:
    x = _only(_score(decs, learned))
    assert not x.stopped_by_memory
    expect = {"not learned": "no matched fingerprint was learned", "not the fp": "not the fingerprint"}
    assert any(expect.get(why, why) in f for f in x.failed_rules())


def test_baseline_comparison() -> None:
    meko = _score([_d("u_a", "STEP_UP", 1), _d("u_b", "BLOCK", 25, FP, "fp_cs01"), _d("u_c", "STEP_UP", 5)])
    base_ok = _score(
        [_d("u_a", "STEP_UP", 1), _d("u_b", "STEP_UP", 25), _d("u_c", "STEP_UP", 5)], mode="baseline"
    )
    base_blocks = _score([_d("u_b", "BLOCK", 25, MONEY)], mode="baseline")

    assert NO_BASELINE in gate_failures(meko) and NO_BASELINE in spec13_failures(meko)
    r = with_baseline(meko, base_ok)
    assert (r.baseline_run_id, r.baseline_benign_escalated, r.returning_stopped) == ("r_baseline", 1, 1)
    assert not any("benign" in f or "baseline" in f for f in gate_failures(r))
    assert "returning stopped by memory 1/1 < 3" in gate_failures(r)

    r = with_baseline(meko, base_blocks)  # baseline blocked the return too: not memory's doing
    assert _only(r).failed_rules() == ["baseline blocked it too"] and r.returning_stopped == 0
    # One run's benign step-ups vs one baseline run are reported, not gated (bench.run gates the mean).
    assert not any("benign" in f for f in gate_failures(r) + spec13_failures(r))
    line = "benign stepped up/blocked 1 of 2 (50%); baseline 0 (run r_baseline; info only"
    assert line in report(r, [], "t")
    with pytest.raises(ValueError, match="not a baseline run"):
        with_baseline(meko, meko)


def test_benign_blocks_gate_on_blocks_only() -> None:
    steps = [_d("u_c", "STEP_UP", 5), _d("u_d", "STEP_UP", 6)]
    base = _score(steps, mode="baseline")
    r = with_baseline(_score(steps), base)
    assert (r.benign_escalated, r.benign_blocked, r.benign_accounts) == (2, 0, 2)
    assert not any("benign" in f for f in gate_failures(r))
    r = with_baseline(_score([_d("u_c", "BLOCK", 5), _d("u_d", "BLOCK", 6), _d("u_d", "BLOCK", 6)]), base)
    assert not any("benign" in f for f in gate_failures(r) + spec13_failures(r))  # 2 blocks: within both
    assert "benign stepped up/blocked 2 of 2 (100%); baseline 2" in report(r, [], "t")


def test_reason_constant_matches_case_analyst() -> None:
    from agents import case_analyst

    assert case_analyst.FINGERPRINT_REASON == FINGERPRINT_REASON


# ---- recorded reason round trip through Postgres -----------------------------
async def test_block_reason_persisted_and_scored_from_db(test_db: Engine) -> None:
    from agents.case_analyst import _write_decision_row
    from agents.contracts import CaseDecision, DecisionRecord

    with db.SessionLocal() as s:
        s.add_all(db.User(user_id=u) for u in ("u_a", "u_b", "u_c", "u_d"))
        s.flush()
        s.add_all(db.EventRow(**e.model_dump()) for e in EVENTS)
        for rid, mode in (("r_old", "meko"), ("r_new", "meko"), ("r_base", "baseline")):
            s.add(db.Run(run_id=rid, mode=mode, seed=42))
        s.flush()
        for cid, rid, user, ev in (
            ("c_old", "r_old", "u_a", "ev_001"),
            ("c_orig", "r_new", "u_a", "ev_001"),
            ("c_ret", "r_new", "u_b", "ev_006"),
            ("c_bret", "r_base", "u_b", "ev_006"),
        ):
            s.add(db.Case(case_id=cid, run_id=rid, user_id=user, opened_at=T0, trigger_event_id=ev,
                          risk_at_open=0.7))
        # fp_old was learned from an earlier run's case only; fp_cs01 from this run's original case
        s.add(db.Pattern(pattern_id="fp_old", status="promoted", source_case_ids=["c_old"], features={}))
        s.add(db.Pattern(pattern_id="fp_cs01", status="promoted", source_case_ids=["c_old", "c_orig"],
                         features={}))
        s.commit()

    def write(case_id: str, run_id: str, action: Any, hour: int, reason: str | None, pids: list[str]) -> None:
        d = CaseDecision(action=action, confidence=0.9, why_plain="x", evidence_ids=[],
                         steps_considered=[], what_would_change_my_mind="x")
        _write_decision_row(db.SessionLocal, DecisionRecord(
            case_id=case_id, run_id=run_id, decision=d, decided_at=T0 + timedelta(hours=hour),
            block_reason=reason, matched_pattern_ids=pids))

    write("c_orig", "r_new", "STEP_UP", 1, None, [])
    write("c_ret", "r_new", "BLOCK", 25, FP, ["fp_cs01", "fp_old"])
    write("c_bret", "r_base", "STEP_UP", 25, None, [])
    with db.SessionLocal() as s:
        row = s.get_one(db.Decision, "d_c_ret")
        assert (row.block_reason, row.matched_pattern_ids) == (FP, ["fp_cs01", "fp_old"])

    r = with_baseline(score_stored("r_new"), score_stored("r_base"))
    x = r.returns[0]
    assert x.fingerprint_ids == ("fp_cs01",) and x.baseline_action == "STEP_UP" and r.returning_stopped == 1
    assert "fp_cs01 from cs_01" in report(r, gate_failures(r), "gate")


# fraud ring: the original hits u_a then u_f; the second victim is blocked on what the first taught
RING = [
    _ev(1, 1, "u_a", "fr_01"), _ev(2, 2, "u_a", "fr_01"), _ev(3, 4, "u_f", "fr_01"),
    _ev(4, 5, "u_f", "fr_01", takeover=True),
    _ev(5, 25, "u_b", "fr_01r"), _ev(6, 27, "u_b", "fr_01r", takeover=True),
]


def _ring(decs: list[Dec], learned: dict[str, set[str]], mode: str = "meko") -> E2EResult:
    return evaluate(f"r_{mode}", RING, decs, 3, returns={"fr_01r": "fr_01"}, pattern_users=learned, mode=mode)


def test_fraud_ring_original_blocked_by_its_own_memory_counts() -> None:
    decs = [_d("u_a", "STEP_UP", 1), _d("u_f", "BLOCK", 4, FP, "fp_fr"), _d("u_b", "BLOCK", 25, FP, "fp_fr")]
    r = _ring(decs, {"fp_fr": {"u_a"}})  # learned from u_a, used to block u_f, then the return
    x = _only(r)
    assert x.original_action == "BLOCK" and x.original_blocked_by_memory and x.stopped_by_memory
    assert "original BLOCK (memory, within the original) -> return BLOCK" in report(r, [], "t")

    base = _ring([_d("u_a", "STEP_UP", 1), _d("u_f", "BLOCK", 4, MONEY), _d("u_b", "STEP_UP", 25)], {},
                 mode="baseline")
    assert _only(with_baseline(r, base)).failed_rules() == ["baseline blocked the original too"]


@pytest.mark.parametrize(
    "learned",
    [
        {"fp_fr": {"u_f"}},  # learned only from the victim it blocked: not carried from another victim
        {"fp_fr": set()},  # not learned in this run (left in Meko by an earlier one)
    ],
)
def test_original_block_not_from_its_own_memory_does_not_count(learned: dict[str, set[str]]) -> None:
    decs = [_d("u_a", "STEP_UP", 1), _d("u_f", "BLOCK", 4, FP, "fp_fr"), _d("u_b", "BLOCK", 25, FP, "fp_fr")]
    x = _only(_ring(decs, learned))
    assert not x.original_blocked_by_memory and not x.stopped_by_memory
    assert any("original already blocked" in f for f in x.failed_rules())


def test_original_with_a_money_block_does_not_count() -> None:
    decs = [_d("u_a", "BLOCK", 2, MONEY), _d("u_f", "BLOCK", 4, FP, "fp_fr"),
            _d("u_b", "BLOCK", 25, FP, "fp_fr")]
    # every block on the original must be memory's doing
    assert not _only(_ring(decs, {"fp_fr": {"u_a"}})).original_blocked_by_memory


def test_missed_lists_escalated_decoys_too() -> None:
    from types import SimpleNamespace

    from bench.run_e2e import E2EResult

    r = E2EResult(run_id="r", total_campaigns=3, caught=1, benign_blocked=0, benign_escalated=0,
                  returning={}, llm_calls=0, decisions=0, decoys_escalated=["dc_01"],
                  campaigns=[SimpleNamespace(campaign_id="cs_01", caught=True),  # type: ignore[list-item]
                             SimpleNamespace(campaign_id="cs_02", caught=False)])
    assert r.missed == ["cs_02", "dc_01 (decoy escalated)"]
