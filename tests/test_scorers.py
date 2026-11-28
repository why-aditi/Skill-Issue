"""Signal agents (spec §7.1-7.4) on the real event shapes from data/synthesize.py."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from agents.config import load_config
from agents.contracts import PatternHit
from agents.scorers import ScoreContext, device, login_sentinel, support_channel, transaction
from data.schema import Event, UserProfile

CFG = load_config()
T0 = datetime(2026, 1, 1, 2, 0, tzinfo=UTC)
PROFILE = UserProfile(
    user_id="u_1", home_country="NO", usual_asns=[29695], usual_ua_families=["Chrome 120 / Windows 10"],
    known_devices=["fp_own"], usual_login_hours=[8, 9, 12, 18], avg_txn_amount=50.0,
)
HOME = {"asn": 29695, "country": "NO", "ua_family": "Chrome 120 / Windows 10", "device_fp": "fp_own",
        "rtt_ms": 40, "ip": "84.210.1.2"}
ATTACK = {"asn": 14061, "country": "NL", "ua_family": "HeadlessChrome 120 / Linux", "device_fp": "fp_c5a1e0",
          "rtt_ms": 190, "ip": "167.99.42.7"}


def ev(i: int, minutes: float, type_: str, infra: dict[str, Any] | None = None, **payload: Any) -> Event:
    ts = T0 + timedelta(minutes=minutes)
    return Event(event_id=f"ev_{i}", ts=ts, day=1, type=type_, user_id="u_1",  # type: ignore[arg-type]
                 payload=payload, **(infra or {}))


def test_login_sentinel_credential_stuffing_features() -> None:
    fails = [ev(i, i * 0.5, "login", ATTACK, success=False, is_attack_ip=True) for i in range(3)]
    ok = ev(9, 2, "login", ATTACK, success=True, is_attack_ip=True)
    s = login_sentinel.score(ok, PROFILE, [], fails, CFG)
    assert set(s.features) == {"new_asn", "new_country", "new_ua_family", "attack_ip", "unusual_hour",
                               "failed_attempts"}
    assert s.final == 1.0 and s.features["failed_attempts"] == 3
    assert s.features["new_asn"] == "14061 (never seen)" and len(s.reasons) == 6
    # usual login from home at a usual hour is quiet
    ok = ev(1, 6 * 60, "login", HOME, success=True, is_attack_ip=False)
    assert login_sentinel.score(ok, PROFILE, [], [], CFG).final == 0.0


def test_login_sentinel_failed_window_and_rtt() -> None:
    old = [ev(i, -30 + i, "login", HOME, success=False) for i in range(3)]  # > 10 min before
    s = login_sentinel.score(ev(9, 6 * 60, "login", HOME, success=False), PROFILE, [], old, CFG)
    assert "failed_attempts" not in s.features
    slow = ev(9, 6 * 60, "login", {**HOME, "rtt_ms": 450}, success=True)
    feats = login_sentinel.score(slow, PROFILE, [], [], CFG).features
    assert feats == {"rtt_country_mismatch": "450ms for NO"}


def test_device_agent() -> None:
    known_login = ev(1, 0, "login", HOME, success=True)
    assert not device.accepts(known_login, PROFILE)
    assert device.accepts(ev(2, 0, "login", ATTACK, success=True), PROFILE)
    reg = ev(3, 1, "device", ATTACK, action="register", emulator=True)
    s = device.score(reg, PROFILE, [], [], CFG)
    assert s.base == pytest.approx(0.65) and set(s.features) == {"never_seen", "emulator_headless_ua"}
    ring = ev(4, 1, "device", {**ATTACK, "ua_family": "Chrome 118 / Android 13"}, action="register",
              emulator=False)
    s = device.score(ring, PROFILE, [], [], CFG, ScoreContext(device_other_users=2))
    assert s.base == pytest.approx(0.65) and "shared_device" in s.features
    one = device.score(ring, PROFILE, [], [], CFG, ScoreContext(device_other_users=1))
    assert "shared_device" not in one.features


def test_transaction_agent() -> None:
    add = ev(1, 5, "txn", ATTACK, kind="payee_add", amount=0.0, payee_id="pay_mule", payee_new=True)
    xfer = ev(2, 15, "txn", ATTACK, kind="transfer", amount=700.0, payee_id="pay_mule", payee_new=True)
    s = transaction.score(xfer, PROFILE, [], [add], CFG)
    assert set(s.features) == {"new_payee", "amount_over_avg", "transfer_after_payee_add"}
    assert s.final == pytest.approx(0.80)
    test_pay = ev(3, 20, "txn", ATTACK, kind="payment", amount=1.0, payee_id="pay_mule", payee_new=True)
    risky = ScoreContext(risky_logins=(T0,))
    assert transaction.score(test_pay, PROFILE, [], [], CFG, risky).final == pytest.approx(0.55)
    assert transaction.score(test_pay, PROFILE, [], [], CFG).final == pytest.approx(0.25)
    reset = ev(4, 0, "support", None, kind="password_reset", contact_change=False)
    normal = ev(5, 60, "txn", HOME, kind="payment", amount=40.0, payee_id="pay_u_1_0", payee_new=False)
    assert transaction.score(normal, PROFILE, [], [reset], CFG).features == {
        "first_after_credential_change": "password_reset"
    }
    assert transaction.score(normal, PROFILE, [], [reset, normal.model_copy(update={"event_id": "x",
                             "ts": T0 + timedelta(minutes=30)})], CFG).final == 0.0


def test_support_channel_sim_swap_vs_benign() -> None:
    lost = ev(1, 0, "support", kind="lost_phone", channel="phone", contact_change=False,
              caller_matches_profile=False,
              text="URGENT: lost my phone, need my number moved to a new SIM right now, please hurry")
    s = support_channel.score(lost, PROFILE, [], [], CFG)
    assert support_channel.AGENT == "support_channel"
    assert s.final == pytest.approx(0.40) and set(s.features) == {"urgency_language", "caller_mismatch"}
    change = ev(2, 12, "support", kind="phone_change", contact_change=True, caller_matches_profile=False,
                text="Move my number to this new SIM immediately, I can't wait.")
    assert support_channel.score(change, PROFILE, [], [lost], CFG).final == pytest.approx(0.70)
    benign = ev(3, 0, "support", kind="email_change", contact_change=True, caller_matches_profile=True,
                text="Please change my email address to my new work one.")
    assert support_channel.score(benign, PROFILE, [], [], CFG).final == pytest.approx(0.30)
    after = support_channel.score(benign, PROFILE, [], [], CFG, ScoreContext(risky_logins=(T0,)))
    assert after.final == pytest.approx(0.60)


def test_pattern_boost_reaches_reasons() -> None:
    hit = PatternHit(pattern_id="fp_cs_1", match_quality=0.9, band="high")
    s = login_sentinel.score(ev(1, 0, "login", ATTACK, success=True), PROFILE, [hit], [], CFG)
    assert s.boost == pytest.approx(0.315) and s.matched_pattern_ids == ["fp_cs_1"]
    assert "pattern_match" in s.features and any("fp_cs_1" in r for r in s.reasons)
