"""§7.1 Login Sentinel. Input: login events + profile + last 24 h of the user's logins.

Features (weights in agents/config.yaml `login_sentinel`): new ASN, new country, new UA family,
attack-IP flag, >=3 failed in 10 min, unusual hour (+-2 h), RTT/country mismatch.
STUB (Phase 1): returns base 0; Phase 2 implements the features.
"""

from __future__ import annotations

from collections.abc import Sequence

from agents.config import AgentsConfig
from agents.contracts import PatternHit, Score, SignalAgent
from agents.scorers import finish
from data.schema import Event, UserProfile

AGENT: SignalAgent = "login_sentinel"
EVENT_TYPES = frozenset({"login"})


def score(
    event: Event,
    profile: UserProfile | None,
    pattern_hits: Sequence[PatternHit],
    history: Sequence[Event],
    cfg: AgentsConfig,
) -> Score:
    return finish(0.0, {}, [], pattern_hits, cfg)
