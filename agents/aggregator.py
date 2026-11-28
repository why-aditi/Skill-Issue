"""Account-risk aggregation and case opening (spec §3 step 4, §7.5 trigger).

account risk = 1 - prod(1 - final_i) over the account's signals in the rolling 24 h window;
a case opens when it reaches thresholds.case_open (0.6).

One case per account at a time (our rule; the spec does not say when a second case may open): an
account's case stays active while it is open (undecided) and for the 24 h risk window after it
opened, because the signals that opened it are still in that window and would otherwise re-open a
case (and spend an LLM call) after every decision. A dismissed case frees the account at once.
"""

from __future__ import annotations

import math
from collections.abc import Iterable
from datetime import datetime, timedelta

from agents.config import AgentsConfig
from agents.contracts import AccountRisk, Case, Signal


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
    """Per-run state: each account's signals in the rolling window and its latest case."""

    def __init__(self, cfg: AgentsConfig) -> None:
        self.cfg = cfg
        self.window = timedelta(hours=cfg.thresholds.account_window_hours)
        self.signals: dict[str, list[Signal]] = {}
        self.cases: dict[str, Case] = {}  # user_id -> latest case

    def add(self, signal: Signal) -> AccountRisk:
        uid, now = signal.scored.user_id, signal.scored.ts
        live = [s for s in self.signals.get(uid, []) if s.scored.ts > now - self.window]
        live.append(signal)
        self.signals[uid] = live
        return account_risk(uid, live, now, self.cfg)

    def has_active_case(self, user_id: str, as_of: datetime) -> bool:
        c = self.cases.get(user_id)
        if c is None or c.status == "dismissed":
            return False
        return c.status == "open" or as_of < c.opened_at + self.window

    def should_open(self, risk: AccountRisk) -> bool:
        return should_open_case(risk, self.cfg) and not self.has_active_case(risk.user_id, risk.as_of)

    def set_case(self, case: Case) -> None:
        self.cases[case.user_id] = case
