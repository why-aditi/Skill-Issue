"""Deterministic signal agents (spec §7.1-7.4). Every scorer has the same shape:

    score(event, profile, pattern_hits, history, cfg) -> Score

`history` is the user's recent events the agent is allowed to see (SQL `recent_events`), oldest
first, excluding `event`. Scorers are pure: no Meko, no LLM, no clock.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Protocol

from agents.config import AgentsConfig
from agents.contracts import PatternHit, Score, SignalAgent
from data.schema import Event, UserProfile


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
    base = min(1.0, base)
    return Score(
        base=base,
        boost=boost,
        final=min(1.0, base + boost),
        features=dict(features),
        reasons=reasons,
        matched_pattern_ids=matched,
    )


class Scorer(Protocol):
    """A scorer module (login_sentinel, device, transaction, support) satisfies this."""

    AGENT: SignalAgent
    EVENT_TYPES: frozenset[str]

    def score(
        self,
        event: Event,
        profile: UserProfile | None,
        pattern_hits: Sequence[PatternHit],
        history: Sequence[Event],
        cfg: AgentsConfig,
    ) -> Score: ...
