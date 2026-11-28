"""§7.4 Support-Channel Agent. Input: support events (payload: kind, channel, text, contact_change,
caller_matches_profile).

Features (weights in agents/config.yaml `support_channel`): contact-detail change, request within
24 h of a risky login (`ctx.risky_logins`), urgency language (configured keyword list), caller
details mismatch profile. The optional LLM intent classifier (voice stretch) is not used here.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import timedelta

from agents.config import AgentsConfig
from agents.contracts import PatternHit, Score, SignalAgent
from agents.scorers import NO_CONTEXT, ScoreContext, finish, within
from data.schema import Event, UserProfile

AGENT: SignalAgent = "support_channel"
EVENT_TYPES = frozenset({"support"})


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
    c = cfg.support_channel
    w = c.weights
    p = event.payload
    base, feats, reasons = 0.0, dict[str, object](), list[str]()
    if p.get("contact_change"):
        base += w["contact_change"]
        feats["contact_change"] = p.get("kind")
        reasons.append("request to change the account's contact details")
    if any(within(t, event.ts, timedelta(hours=c.risky_login_window_h)) for t in ctx.risky_logins):
        base += w["after_risky_login"]
        feats["after_risky_login"] = True
        reasons.append(f"support request within {c.risky_login_window_h} h of a risky login")
    text = str(p.get("text") or "").lower()
    hits = [k for k in c.urgency_keywords if k.lower() in text]
    if hits:
        base += w["urgency_language"]
        feats["urgency_language"] = "|".join(hits)
        reasons.append("pressure / urgency language in the request")
    if p.get("caller_matches_profile") is False:
        base += w["caller_mismatch"]
        feats["caller_mismatch"] = True
        reasons.append("caller details do not match the customer's profile")
    return finish(base, feats, reasons, pattern_hits, cfg)
