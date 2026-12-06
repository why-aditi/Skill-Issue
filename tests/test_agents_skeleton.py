"""Phase 1 agents skeleton: contracts, config, Case Analyst graph, pipeline signature."""

import inspect
import json
from datetime import UTC, datetime, timedelta

import pytest
from pydantic import ValidationError

from agents import librarian
from agents.aggregator import account_risk, should_open_case
from agents.case_analyst import build_case_analyst
from agents.config import load_config
from agents.contracts import (
    Case,
    CaseDecision,
    FingerprintDraft,
    Infrastructure,
    PatternHit,
    Score,
    ScoredEvent,
    Signal,
)
from agents.pipeline import pipeline
from agents.scorers import finish
from api import hooks
from data.schema import Event
from sim.bus import EventBus

T0 = datetime(2026, 1, 1, tzinfo=UTC)
CFG = load_config()
CASE = Case(
    case_id="c_001", run_id="r1", user_id="u_4821", opened_at=T0, trigger_event_id="ev_1", risk_at_open=0.7
)
GOOD = {
    "action": "BLOCK",
    "confidence": 0.9,
    "why_plain": "Known attacker.",
    "evidence_ids": ["s1"],
    "steps_considered": ["fingerprint match"],
    "what_would_change_my_mind": "Customer confirms.",
}


def sig(final: float, hours: float, uid: str = "u_4821") -> Signal:
    s = Score(base=final, boost=0.0, final=final)
    se = ScoredEvent(
        run_id="r1",
        event_id=f"ev_{hours}",
        user_id=uid,
        agent="login_sentinel",
        ts=T0 + timedelta(hours=hours),
        day=1,
        score=s,
    )
    return Signal(scored=se, summary="x")


# ---- config ---------------------------------------------------------------
def test_config_values_from_spec() -> None:
    t = CFG.thresholds
    assert (t.signal_write, t.case_open, t.account_window_hours, t.pattern_check_min_base) == (
        0.4,
        0.6,
        24,
        0.2,
    )
    assert CFG.login_sentinel.weights == {
        "new_asn": 0.25,
        "new_country": 0.20,
        "new_ua_family": 0.15,
        "attack_ip": 0.20,
        "failed_attempts": 0.20,
        "unusual_hour": 0.10,
        "rtt_country_mismatch": 0.10,
    }
    assert CFG.device.weights == {"never_seen": 0.30, "emulator_headless_ua": 0.35, "shared_device": 0.35}
    assert sum(CFG.transaction.weights.values()) == pytest.approx(1.40)
    assert CFG.support_channel.weights["urgency_language"] == 0.15
    assert CFG.case_analyst.gather_hours == 48 and CFG.case_analyst.json_retries == 1
    assert CFG.librarian.promote_min_cases == 2 and CFG.librarian.auto_approve_delay_sim_hours == 2


# ---- contracts ------------------------------------------------------------
def test_case_decision_contract_strict() -> None:
    d = CaseDecision.model_validate_json(json.dumps(GOOD))
    assert CaseDecision.model_validate_json(d.model_dump_json()) == d
    for bad in (
        {**GOOD, "action": "DENY"},
        {**GOOD, "confidence": 1.5},
        {**GOOD, "extra": 1},
        {k: v for k, v in GOOD.items() if k != "why_plain"},
    ):
        with pytest.raises(ValidationError):
            CaseDecision.model_validate(bad)


def test_signal_and_fingerprint_memory_text_round_trip() -> None:
    s = sig(0.72, 1)
    assert Signal.model_validate_json(s.model_dump_json()) == s
    assert s.memory_text().startswith("RISK SIGNAL | user=u_4821 | agent=login_sentinel | day=1 | score=0.72")
    assert f"| event={s.scored.event_id} | at=" in s.memory_text().splitlines()[0]
    fp = FingerprintDraft(
        pattern_id="fp_cs02",
        type="credential_stuffing",
        confirmed_cases=3,
        first_seen_day=1,
        infrastructure=Infrastructure(asn=64512, ip_prefix="185.22.14.0/24"),
        behaviour="b",
        response="r",
        evidence_case_ids=["c_011", "c_014"],
    )
    assert FingerprintDraft.model_validate_json(fp.model_dump_json()) == fp
    assert fp.memory_text().splitlines()[0] == (
        "ATTACKER FINGERPRINT fp_cs02 | type=credential_stuffing | confirmed_cases=3 | first_seen=day1"
    )
    assert librarian.can_promote(fp, CFG)
    one = fp.model_copy(update={"evidence_case_ids": ["c_011"]})
    assert not librarian.can_promote(one, CFG)
    assert librarian.can_promote(one.model_copy(update={"attack_ip_flag": True}), CFG)


def test_boost_and_account_risk_formulas() -> None:
    hit = PatternHit(pattern_id="fp1", match_quality=0.8, band="high")
    s = finish(0.5, {}, [], [hit], CFG)
    assert s.boost == pytest.approx(0.35 * 0.8) and s.final == pytest.approx(0.78)
    assert finish(0.9, {}, [], [hit], CFG).final == 1.0
    assert finish(0.5, {}, [], [hit.model_copy(update={"match_quality": 0.6})], CFG).boost == pytest.approx(
        0.09
    )
    assert finish(0.5, {}, [], [hit.model_copy(update={"match_quality": 0.4})], CFG).boost == 0.0
    r = account_risk(
        "u_4821",
        [sig(0.5, 1), sig(0.4, 10), sig(0.9, -30), sig(0.9, 5, "u_x")],
        T0 + timedelta(hours=12),
        CFG,
    )
    assert r.risk == pytest.approx(1 - 0.5 * 0.6) and should_open_case(r, CFG)


# ---- Case Analyst graph ---------------------------------------------------
async def test_graph_falls_back_to_step_up_on_stub() -> None:
    out = await build_case_analyst(CFG).ainvoke({"case": CASE, "run_id": "r1"})
    rec = out["record"]
    assert rec.decision.action == "STEP_UP" and rec.llm_error
    assert out["completed_steps"] == ["gather", "retrieve", "decide", "decide", "fallback", "record"]


async def test_graph_happy_path_with_valid_json() -> None:
    out = await build_case_analyst(CFG).ainvoke({"case": CASE, "run_id": "r1", "llm_raw": json.dumps(GOOD)})
    assert out["record"].decision.action == "BLOCK" and not out["record"].llm_error
    assert out["completed_steps"] == ["gather", "retrieve", "decide", "record"]


# ---- pipeline -------------------------------------------------------------
async def test_pipeline_matches_hook_signature_and_runs() -> None:
    assert list(inspect.signature(pipeline).parameters)[:3] == list(
        inspect.signature(hooks.pipeline).parameters
    )
    bus = EventBus()
    on_event = pipeline("r1", "meko", bus, cfg=CFG)
    assert on_event is not None
    await on_event(Event(event_id="ev_1", ts=T0, day=1, type="login", user_id="u_1"))
    await on_event.aclose()
    # no profile, no device_fp: only the Login Sentinel scores it (Device needs a new fingerprint)
    assert [(n, d["agent"]) for n, d in bus.history] == [("event_scored", "login_sentinel")]
