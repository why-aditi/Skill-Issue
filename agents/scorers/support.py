"""§7.4 Support-Channel Agent. Input: support events (reset, phone/email change, lost phone).

Features (weights in agents/config.yaml `support`): contact-detail change, within 24 h of a risky
login, urgency language, caller details mismatch profile.
STUB (Phase 1): returns base 0; Phase 2 implements the features.
"""

from __future__ import annotations

from collections.abc import Sequence

from agents.config import AgentsConfig
from agents.contracts import PatternHit, Score, SignalAgent
from agents.scorers import finish
from data.schema import Event, UserProfile

AGENT: SignalAgent = "support"
EVENT_TYPES = frozenset({"support"})


def score(
    event: Event,
    profile: UserProfile | None,
    pattern_hits: Sequence[PatternHit],
    history: Sequence[Event],
    cfg: AgentsConfig,
) -> Score:
    return finish(0.0, {}, [], pattern_hits, cfg)
