"""Memory text formats from spec §6, structured so hybrid search matches on `key=value` tokens."""

from __future__ import annotations

from collections.abc import Mapping, Sequence


def _kv(features: Mapping[str, object]) -> str:
    return ", ".join(f"{k}={v}" for k, v in features.items())


def signal_text(
    user_id: str, agent: str, day: int, score: float, features: Mapping[str, object], summary: str
) -> str:
    """si-signals memory (one per scored event with final score >= 0.4)."""
    return (
        f"RISK SIGNAL | user={user_id} | agent={agent} | day={day} | score={score:.2f}\n"
        f"features: {_kv(features)}\n"
        f"summary: {summary}"
    )


def fingerprint_text(
    fingerprint_id: str,
    attack_type: str,
    first_seen_day: int,
    infrastructure: Mapping[str, object],
    behaviour: str,
    response: str,
    case_ids: Sequence[str],
) -> str:
    """si-patterns attacker fingerprint (drafted by the Librarian, then promoted)."""
    return (
        f"ATTACKER FINGERPRINT {fingerprint_id} | type={attack_type} | confirmed_cases={len(case_ids)} | "
        f"first_seen=day{first_seen_day}\n"
        f"infrastructure: {_kv(infrastructure)}\n"
        f"behaviour: {behaviour}\n"
        f"response: {response}\n"
        f"evidence: cases {', '.join(case_ids)}"
    )
