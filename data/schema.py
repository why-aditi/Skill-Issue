"""The one event shape for every channel (spec §4). Shared by data/, sim/, api/, agents/."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field

EventType = Literal["login", "device", "txn", "support"]


class Truth(BaseModel):
    campaign_id: str | None = None
    is_attack: bool = False
    is_takeover_point: bool = False


class Event(BaseModel):
    event_id: str  # "ev_000123"
    ts: datetime  # simulated time (UTC); Day 1 starts 2026-01-01T00:00:00Z
    day: int = Field(ge=1, le=5)
    type: EventType
    user_id: str  # "u_4821"
    ip: str | None = None
    asn: int | None = None
    country: str | None = None
    ua_family: str | None = None
    device_fp: str | None = None
    rtt_ms: int | None = None
    payload: dict[str, Any] = Field(default_factory=dict)
    truth: Truth = Field(default_factory=Truth)  # hidden from agents; scorer + UI reveal only

    def for_agents(self) -> dict[str, Any]:
        """Event as agents may see it: truth stripped."""
        return self.model_dump(mode="json", exclude={"truth"})


class UserProfile(BaseModel):
    """Baseline profile built from 30-day history (users table)."""

    user_id: str
    home_country: str | None = None
    usual_asns: list[int] = Field(default_factory=list)
    usual_ua_families: list[str] = Field(default_factory=list)
    known_devices: list[str] = Field(default_factory=list)
    usual_login_hours: list[int] = Field(default_factory=list)
    avg_txn_amount: float = 0.0
