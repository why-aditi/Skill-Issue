"""§7.2 Device Agent. Input: device events + login events with a new device fingerprint.

Features (weights in agents/config.yaml `device`): device never seen, emulator/headless UA, device
shared with >=2 other users today.
STUB (Phase 1): returns base 0; Phase 2 implements the features.
"""

from __future__ import annotations

from collections.abc import Sequence

from agents.config import AgentsConfig
from agents.contracts import PatternHit, Score, SignalAgent
from agents.scorers import finish
from data.schema import Event, UserProfile

AGENT: SignalAgent = "device"
EVENT_TYPES = frozenset({"device", "login"})  # logins only with a new device_fp


def score(
    event: Event,
    profile: UserProfile | None,
    pattern_hits: Sequence[PatternHit],
    history: Sequence[Event],
    cfg: AgentsConfig,
) -> Score:
    return finish(0.0, {}, [], pattern_hits, cfg)
