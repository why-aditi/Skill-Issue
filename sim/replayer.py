"""Replays Events onto the bus in time order at 1x-500x simulated speed (spec §3 step 1).

Agent hook: `on_event` is awaited for every event before the replayer moves on. Aditi's
pipeline (signal agents -> case opening -> Case Analyst) plugs in there and publishes its own
`event_scored` / `signal_written` / `case_opened` / `decision` messages on the same bus.
Until then it is None and the replayer only emits `event`, `day_end` and `run_end`.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import Literal

from sqlalchemy import select

from data.schema import Event
from sim.bus import EventBus

OnEvent = Callable[[Event], Awaitable[None]]
State = Literal["running", "paused", "stopped", "finished"]

# Cap on real sleep per inter-event gap: keeps 500x of a 5-day stream to minutes, not hours.
MAX_SLEEP_S = 0.25


def load_events() -> list[Event]:
    """All events from Postgres `events`, ordered by simulated time."""
    from api.db import EventRow, SessionLocal

    with SessionLocal() as s:
        rows = s.scalars(select(EventRow).order_by(EventRow.ts, EventRow.event_id)).all()
        return [row_to_event(r) for r in rows]


def row_to_event(r: object) -> Event:
    cols = Event.model_fields.keys()
    d = {k: getattr(r, k) for k in cols}
    d["payload"], d["truth"] = d["payload"] or {}, d["truth"] or {}
    return Event.model_validate(d)


class Replayer:
    def __init__(
        self,
        events: list[Event],
        bus: EventBus,
        speed: float = 100.0,  # 0 = instant (tests / bench)
        on_event: OnEvent | None = None,
        max_sleep: float = MAX_SLEEP_S,
    ) -> None:
        self.events = sorted(events, key=lambda e: (e.ts, e.event_id))
        self.bus = bus
        self.speed = speed
        self.on_event = on_event
        self.max_sleep = max_sleep
        self.state: State = "running"
        self.index = 0
        self.day = self.events[0].day if self.events else 1
        self.sim_time: datetime | None = None
        self._resume = asyncio.Event()
        self._resume.set()

    @property
    def progress(self) -> float:
        return self.index / len(self.events) if self.events else 1.0

    @property
    def stopped(self) -> bool:  # property so mypy doesn't narrow state across awaits
        return self.state == "stopped"

    def pause(self) -> None:
        if self.state == "running":
            self.state = "paused"
            self._resume.clear()

    def resume(self) -> None:
        if self.state == "paused":
            self.state = "running"
            self._resume.set()

    def stop(self) -> None:
        if self.state in ("running", "paused"):
            self.state = "stopped"
            self._resume.set()

    async def run(self) -> None:
        prev: datetime | None = None
        for ev in self.events:
            await self._resume.wait()
            if self.stopped:
                break
            if prev is not None:
                gap = (ev.ts - prev).total_seconds() / self.speed if self.speed > 0 else 0.0
                await asyncio.sleep(min(gap, self.max_sleep))
                await self._resume.wait()  # pause may arrive during the sleep
                if self.stopped:
                    break
            if ev.day != self.day:
                self.bus.publish("day_end", {"day": self.day})
                self.day = ev.day
            self.sim_time = prev = ev.ts
            self.bus.publish("event", ev.model_dump(mode="json"))
            if self.on_event is not None:
                await self.on_event(ev)
            self.index += 1
        if self.state != "stopped":
            if self.events:
                self.bus.publish("day_end", {"day": self.day})
            self.state = "finished"
        self.bus.publish("run_end", {"state": self.state, "events": self.index})
