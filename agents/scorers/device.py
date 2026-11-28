"""§7.2 Device Agent. Input: device events + login events with a new device fingerprint
(device_fp not in the profile's known devices).

Features (weights in agents/config.yaml `device`): device never seen (not in the 30-day profile),
emulator/headless UA (`payload.emulator` or a configured UA marker), device shared with >=2 other
users today (`ctx.device_other_users`, counted by the pipeline across accounts).
"""

from __future__ import annotations

from collections.abc import Sequence

from agents.config import AgentsConfig
from agents.contracts import PatternHit, Score, SignalAgent
from agents.scorers import NO_CONTEXT, ScoreContext, finish
from data.schema import Event, UserProfile

AGENT: SignalAgent = "device"
EVENT_TYPES = frozenset({"device", "login"})


def _new_device(event: Event, profile: UserProfile | None) -> bool:
    return event.device_fp is not None and (profile is None or event.device_fp not in profile.known_devices)


def accepts(event: Event, profile: UserProfile | None) -> bool:
    return event.type == "device" or (event.type == "login" and _new_device(event, profile))


def score(
    event: Event,
    profile: UserProfile | None,
    pattern_hits: Sequence[PatternHit],
    history: Sequence[Event],
    cfg: AgentsConfig,
    ctx: ScoreContext = NO_CONTEXT,
) -> Score:
    c = cfg.device
    w = c.weights
    base, feats, reasons = 0.0, dict[str, object](), list[str]()
    if profile is not None and _new_device(event, profile):
        base += w["never_seen"]
        feats["never_seen"] = f"{event.device_fp} (new)"
        reasons.append("device this user has never used before")
    ua = (event.ua_family or "").lower()
    marker = next((m for m in c.emulator_ua_markers if m.lower() in ua), None)
    if event.payload.get("emulator") or marker:
        base += w["emulator_headless_ua"]
        feats["emulator_headless_ua"] = event.ua_family or "emulator"
        reasons.append("automated or emulated browser (headless / scripting / emulator)")
    if ctx.device_other_users >= c.shared_min_other_users:
        base += w["shared_device"]
        feats["shared_device"] = f"{event.device_fp} used by {ctx.device_other_users} other accounts today"
        reasons.append(f"same device used by {ctx.device_other_users} other accounts today")
    return finish(base, feats, reasons, pattern_hits, cfg)
