"""Account-risk aggregation and case opening (spec §3 step 4, §7.5 trigger).

account risk = 1 - prod(1 - final_i) over the account's signals in the rolling 24 h window;
a case opens when it reaches thresholds.case_open (0.6).
"""

from __future__ import annotations

import math
from collections.abc import Iterable
from datetime import datetime, timedelta

from agents.config import AgentsConfig
from agents.contracts import AccountRisk, Signal


def account_risk(user_id: str, signals: Iterable[Signal], as_of: datetime, cfg: AgentsConfig) -> AccountRisk:
    window_start = as_of - timedelta(hours=cfg.thresholds.account_window_hours)
    live = [s for s in signals if s.scored.user_id == user_id and window_start < s.scored.ts <= as_of]
    risk = 1.0 - math.prod(1.0 - s.scored.score.final for s in live)
    return AccountRisk(
        user_id=user_id, as_of=as_of, risk=risk, signal_event_ids=[s.scored.event_id for s in live]
    )


def should_open_case(risk: AccountRisk, cfg: AgentsConfig) -> bool:
    return risk.risk >= cfg.thresholds.case_open


class Aggregator:
    """Per-run signal window. STUB (Phase 1): keeps every signal; Phase 2 prunes the window and
    suppresses re-opening a case for an account that already has an open one."""

    def __init__(self, cfg: AgentsConfig) -> None:
        self.cfg = cfg
        self.signals: dict[str, list[Signal]] = {}

    def add(self, signal: Signal) -> AccountRisk:
        uid = signal.scored.user_id
        self.signals.setdefault(uid, []).append(signal)
        return account_risk(uid, self.signals[uid], signal.scored.ts, self.cfg)
