"""§7.3 Transaction Agent. Input: txn events.

Features (weights in agents/config.yaml `transaction`): new payee, amount > 3x avg, test amount < 2
within 1 h of a risky login, transfer within 30 min of payee add, first txn after password/phone
change.
STUB (Phase 1): returns base 0; Phase 2 implements the features.
"""

from __future__ import annotations

from collections.abc import Sequence

from agents.config import AgentsConfig
from agents.contracts import PatternHit, Score, SignalAgent
from agents.scorers import finish
from data.schema import Event, UserProfile

AGENT: SignalAgent = "transaction"
EVENT_TYPES = frozenset({"txn"})


def score(
    event: Event,
    profile: UserProfile | None,
    pattern_hits: Sequence[PatternHit],
    history: Sequence[Event],
    cfg: AgentsConfig,
) -> Score:
    return finish(0.0, {}, [], pattern_hits, cfg)
