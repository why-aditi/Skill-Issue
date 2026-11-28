"""Deterministic signal agents (spec §7.1-7.4). Every scorer module has the same shape:

    accepts(event, profile) -> bool
    score(event, profile, pattern_hits, history, cfg, ctx=ScoreContext()) -> Score

`history` is the user's recent events the agent is allowed to see, oldest first, excluding `event`.
`ctx` carries the few cross-event facts a single user's history cannot give (risky-login times from
the Login Sentinel's own scores, how many other users used this device today); the pipeline fills it.
Scorers are pure: no Meko, no LLM, no clock. Without a profile, profile-based features stay quiet.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Protocol

from agents.config import AgentsConfig
from agents.contracts import PatternHit, Score, SignalAgent
from data.schema import Event, UserProfile


@dataclass(frozen=True)
class ScoreContext:
    risky_logins: Sequence[datetime] = ()  # this user's logins with Login Sentinel final >= 0.4
    device_other_users: int = 0  # distinct other users seen on event.device_fp today


NO_CONTEXT = ScoreContext()


def within(ts: datetime, now: datetime, window: timedelta) -> bool:
    """`ts` is in the half-open window [now - window, now]."""
    return now - window <= ts <= now


def finish(
    base: float,
    features: dict[str, object],
    reasons: list[str],
    hits: Sequence[PatternHit],
    cfg: AgentsConfig,
) -> Score:
    """§7 common contract: boost = 0.35 x best quality at High band, 0.15 x at Mid, else 0;
    final = min(1, base + boost)."""
    pb = cfg.pattern_boost
    boost, matched = 0.0, []
    if hits:
        best = max(hits, key=lambda h: h.match_quality)
        q = best.match_quality
        if q >= pb.high_band_min:
            boost = pb.high_weight * q
        elif q >= pb.mid_band_min:
            boost = pb.mid_weight * q
        if boost:
            matched = [best.pattern_id]
            features = {**features, "pattern_match": f"{best.pattern_id} ({best.band}, q={q:.2f})"}
            reasons = [*reasons, f"matches known attacker fingerprint {best.pattern_id}"]
    base = round(min(1.0, base), 4)
    boost = round(boost, 4)
    return Score(
        base=base,
        boost=boost,
        final=min(1.0, round(base + boost, 4)),
        features=dict(features),
        reasons=reasons,
        matched_pattern_ids=matched,
    )


class Scorer(Protocol):
    """A scorer module (login_sentinel, device, transaction, support_channel) satisfies this."""

    AGENT: SignalAgent
    EVENT_TYPES: frozenset[str]

    def accepts(self, event: Event, profile: UserProfile | None) -> bool: ...

    def score(
        self,
        event: Event,
        profile: UserProfile | None,
        pattern_hits: Sequence[PatternHit],
        history: Sequence[Event],
        cfg: AgentsConfig,
        ctx: ScoreContext = ...,
    ) -> Score: ...
