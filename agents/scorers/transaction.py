"""§7.3 Transaction Agent. Input: txn events (payload: kind payment|payee_add|transfer, amount,
payee_id, payee_new).

Features (weights in agents/config.yaml `transaction`): new payee, amount > 3x avg, test amount < 2
within 1 h of a risky login (`ctx.risky_logins`), transfer within 30 min of adding that payee, first
transaction after a password reset / phone change (support event within credential_change_window_h).
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import timedelta

from agents.config import AgentsConfig
from agents.contracts import PatternHit, Score, SignalAgent
from agents.scorers import NO_CONTEXT, ScoreContext, finish, within
from data.schema import Event, UserProfile

AGENT: SignalAgent = "transaction"
EVENT_TYPES = frozenset({"txn"})
CREDENTIAL_CHANGES = frozenset({"password_reset", "phone_change"})


def accepts(event: Event, profile: UserProfile | None) -> bool:
    return event.type in EVENT_TYPES


def score(
    event: Event,
    profile: UserProfile | None,
    pattern_hits: Sequence[PatternHit],
    history: Sequence[Event],
    cfg: AgentsConfig,
    ctx: ScoreContext = NO_CONTEXT,
) -> Score:
    c = cfg.transaction
    w = c.weights
    p = event.payload
    amount = float(p.get("amount") or 0.0)
    kind = p.get("kind")
    base, feats, reasons = 0.0, dict[str, object](), list[str]()

    def fire(name: str, value: object, reason: str) -> None:
        nonlocal base
        base += w[name]
        feats[name] = value
        reasons.append(reason)

    if p.get("payee_new"):
        fire("new_payee", p.get("payee_id"), "money sent to (or payee added for) a new recipient")
    avg = profile.avg_txn_amount if profile is not None else 0.0
    if avg > 0 and amount > c.amount_avg_multiple * avg:
        fire("amount_over_avg", f"{amount:.2f} (avg {avg:.2f})",
             f"amount is over {c.amount_avg_multiple:g}x the user's average")
    if 0 < amount < c.test_amount_max and any(
        within(t, event.ts, timedelta(hours=c.test_window_h)) for t in ctx.risky_logins
    ):
        fire("test_after_risky_login", f"{amount:.2f}", "tiny 'test' payment shortly after a risky login")
    if kind == "transfer" and any(
        e.type == "txn" and e.payload.get("kind") == "payee_add"
        and e.payload.get("payee_id") == p.get("payee_id")
        and within(e.ts, event.ts, timedelta(minutes=c.payee_transfer_window_min))
        for e in history
    ):
        fire("transfer_after_payee_add", p.get("payee_id"),
             f"transfer within {c.payee_transfer_window_min} minutes of adding the payee")
    window = timedelta(hours=c.credential_change_window_h)
    change = next(
        (e for e in reversed(history)
         if e.type == "support" and e.payload.get("kind") in CREDENTIAL_CHANGES
         and within(e.ts, event.ts, window)),
        None,
    )
    if change is not None and not any(e.type == "txn" and e.ts > change.ts for e in history):
        fire("first_after_credential_change", change.payload.get("kind"),
             "first transaction after a password or phone change")
    return finish(base, feats, reasons, pattern_hits, cfg)
