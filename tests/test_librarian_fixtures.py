"""Shared fixtures for the Librarian / night-shift tests (FakeMeko + FakeLLM, no network, no Postgres)."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

from agents.contracts import Case
from data.schema import Event, UserProfile
from llm import FakeLLM
from llm.models import Messages

T0 = datetime(2026, 1, 1, tzinfo=UTC)
ATTACK = {"asn": 64512, "ip": "185.22.14.7", "ua_family": "HeadlessChrome/Linux", "device_fp": "d_bot1"}
OTHER = {"asn": 70000, "ip": "45.9.1.3", "ua_family": "python-requests", "device_fp": "d_bot9"}


def at(h: float) -> datetime:
    return T0 + timedelta(hours=h)


class FakeStore:
    def __init__(self, events: Sequence[Event], profiles: Sequence[UserProfile]) -> None:
        self.events = list(events)
        self.profiles = {p.user_id: p for p in profiles}

    def get_user_profile(self, user_id: str) -> UserProfile | None:
        return self.profiles.get(user_id)

    def recent_events(self, user_id: str, hours: int, *, until: datetime) -> Sequence[Event]:
        lo = until - timedelta(hours=hours)
        return [e for e in self.events if e.user_id == user_id and lo <= e.ts <= until]


_n = 0


def ev(user: str, h: float, infra: dict[str, Any], typ: str = "login", **payload: Any) -> Event:
    global _n
    _n += 1
    return Event(
        event_id=f"ev_{_n:05d}",
        ts=at(h),
        day=int(h // 24) + 1,
        type=typ,
        user_id=user,
        ip=infra["ip"],
        asn=infra["asn"],
        country="RO",
        ua_family=infra["ua_family"],
        device_fp=infra["device_fp"],
        payload=payload,
    )


def profile(user: str) -> UserProfile:
    return UserProfile(
        user_id=user,
        home_country="IN",
        usual_asns=[100],
        usual_ua_families=["Chrome/Windows"],
        known_devices=[f"d_{user}"],
    )


def home(user: str, h: float) -> Event:
    e = ev(user, h, {"asn": 100, "ip": "10.0.0.1", "ua_family": "Chrome/Windows", "device_fp": f"d_{user}"})
    return e.model_copy(update={"country": "IN"})


def scenario(attack_ip: bool = False) -> tuple[FakeStore, dict[str, Case]]:
    """u_a, u_b hit by the same infrastructure (ATTACK); u_c by OTHER. Cases open at each user's attack."""
    events: list[Event] = []
    cases: dict[str, Case] = {}
    for i, (user, infra, h) in enumerate([("u_a", ATTACK, 2), ("u_b", ATTACK, 10), ("u_c", OTHER, 20)]):
        events.append(home(user, h - 1))
        events += [ev(user, h + k / 60, infra, success=False, is_attack_ip=attack_ip) for k in range(5)]
        events.append(ev(user, h + 0.1, infra, success=True, is_attack_ip=attack_ip))
        cases[user] = Case(
            case_id=f"c_{i + 1:03d}",
            run_id="r1",
            user_id=user,
            opened_at=at(h + 0.2),
            trigger_event_id=events[-1].event_id,
            risk_at_open=0.8,
            status="confirmed",
        )
    return FakeStore(events, [profile(u) for u in ("u_a", "u_b", "u_c")]), cases


DRAFT_REPLY = {
    "pattern_id": "fp_llm",
    "type": "credential_stuffing",
    "confirmed_cases": 1,
    "first_seen_day": 1,
    "infrastructure": {"asn": 1},
    "behaviour": "4-8 failed logins in <5 min, then success",
    "response": "STEP_UP on first success from this infrastructure; BLOCK on payee add",
}


def section_reply(query: str) -> str:
    return (
        f"## Guidance: {query}\n\n- Look for {query} together with asn=64512 from 185.22.14.0/24 "
        "and fp_cs_abc123.\n- STEP_UP first; BLOCK when money moves."
    )


def librarian_llm(section_query: str = "") -> FakeLLM:
    def respond(messages: Messages, purpose: str) -> str | dict[str, Any]:
        if "Pattern Librarian" in messages[0]["content"]:
            return dict(DRAFT_REPLY)
        return section_reply(section_query)

    return FakeLLM(respond)
