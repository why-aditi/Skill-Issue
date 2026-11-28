"""§7.1 Login Sentinel. Input: login events + profile + last 24 h of the user's logins.

Features (weights in agents/config.yaml `login_sentinel`): new ASN, new country, new UA family,
attack-IP flag (RBA `is_attack_ip`), >=3 failed in 10 min, unusual hour (outside usual +-2 h),
RTT inconsistent with country (home-country login with RTT >= rtt_mismatch_ms; our rule).
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import timedelta

from agents.config import AgentsConfig
from agents.contracts import PatternHit, Score, SignalAgent
from agents.scorers import NO_CONTEXT, ScoreContext, finish, within
from data.schema import Event, UserProfile

AGENT: SignalAgent = "login_sentinel"
EVENT_TYPES = frozenset({"login"})


def accepts(event: Event, profile: UserProfile | None) -> bool:
    return event.type in EVENT_TYPES


def _hour_gap(a: int, b: int) -> int:
    d = abs(a - b) % 24
    return min(d, 24 - d)


def score(
    event: Event,
    profile: UserProfile | None,
    pattern_hits: Sequence[PatternHit],
    history: Sequence[Event],
    cfg: AgentsConfig,
    ctx: ScoreContext = NO_CONTEXT,
) -> Score:
    c = cfg.login_sentinel
    w = c.weights
    base, feats, reasons = 0.0, dict[str, object](), list[str]()

    def fire(name: str, value: object, reason: str) -> None:
        nonlocal base
        base += w[name]
        feats[name] = value
        reasons.append(reason)

    if profile is not None:
        if event.asn is not None and event.asn not in profile.usual_asns:
            fire("new_asn", f"{event.asn} (never seen)", "login from a network this user has never used")
        if event.country and profile.home_country and event.country != profile.home_country:
            fire("new_country", f"{event.country} (home {profile.home_country})",
                 f"login from {event.country}, outside the user's home country")
        if event.ua_family and event.ua_family not in profile.usual_ua_families:
            fire("new_ua_family", f"{event.ua_family} (new)", "browser/OS this user has never used")
        if profile.usual_login_hours and min(
            _hour_gap(event.ts.hour, h) for h in profile.usual_login_hours
        ) > c.usual_hour_tolerance_h:
            fire("unusual_hour", f"{event.ts.hour:02d}h (usual {sorted(set(profile.usual_login_hours))})",
                 "login at an hour this user is normally not active")
        if (event.rtt_ms is not None and event.country == profile.home_country
                and event.rtt_ms >= c.rtt_mismatch_ms):
            fire("rtt_country_mismatch", f"{event.rtt_ms}ms for {event.country}",
                 "network round-trip time is too slow for the claimed country")
    if event.payload.get("is_attack_ip"):
        fire("attack_ip", True, "IP address is on the known-attack list")
    window = timedelta(minutes=c.failed_window_min)
    failed = sum(
        1 for e in history
        if e.type == "login" and e.payload.get("success") is False and within(e.ts, event.ts, window)
    ) + (event.payload.get("success") is False)
    if failed >= c.failed_attempts_min:
        fire("failed_attempts", failed, f"{failed} failed logins in the last {c.failed_window_min} minutes")
    return finish(base, feats, reasons, pattern_hits, cfg)
