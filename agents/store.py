"""The agents' read-only SQL tool (§5): `get_user_profile`, `recent_events(user_id, hours, until=)`.

Both stores satisfy `agents.ports.ProfileStore`. Events come back oldest first with `truth`
stripped (ground truth is hidden from agents), in the window (until - hours, until].
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Sequence
from datetime import datetime, timedelta
from typing import Any

from data.schema import Event, Truth, UserProfile


def _blind(e: Event) -> Event:
    return e if e.truth == Truth() else e.model_copy(update={"truth": Truth()})


class InMemoryStore:
    """For tests and in-process replays: profiles up front, events added as they are replayed."""

    def __init__(self, profiles: Iterable[UserProfile] = (), events: Iterable[Event] = ()) -> None:
        self.profiles: dict[str, UserProfile] = {p.user_id: p for p in profiles}
        self.events: dict[str, list[Event]] = {}
        for e in events:
            self.add_event(e)

    def add_event(self, event: Event) -> None:
        evs = self.events.setdefault(event.user_id, [])
        evs.append(_blind(event))
        if len(evs) > 1 and (evs[-2].ts, evs[-2].event_id) > (event.ts, event.event_id):
            evs.sort(key=lambda e: (e.ts, e.event_id))

    def get_user_profile(self, user_id: str) -> UserProfile | None:
        return self.profiles.get(user_id)

    def recent_events(self, user_id: str, hours: int, *, until: datetime) -> Sequence[Event]:
        start = until - timedelta(hours=hours)
        return [e for e in self.events.get(user_id, []) if start < e.ts <= until]


class SqlProfileStore:
    """Over api.db `users` / `events`. Profiles are cached (they do not change during a run).
    `session_factory` defaults to api.db.SessionLocal."""

    def __init__(self, session_factory: Callable[[], Any] | None = None) -> None:
        from api import db

        self._db = db
        self._session = session_factory or db.SessionLocal
        self._profiles: dict[str, UserProfile | None] = {}

    def get_user_profile(self, user_id: str) -> UserProfile | None:
        if user_id not in self._profiles:
            with self._session() as s:
                r = s.get(self._db.User, user_id)
                self._profiles[user_id] = None if r is None else UserProfile(
                    user_id=r.user_id,
                    home_country=r.home_country,
                    usual_asns=list(r.usual_asns or []),
                    usual_ua_families=list(r.usual_ua_families or []),
                    known_devices=list(r.known_devices or []),
                    usual_login_hours=list(r.usual_login_hours or []),
                    avg_txn_amount=r.avg_txn_amount or 0.0,
                )
        return self._profiles[user_id]

    def recent_events(self, user_id: str, hours: int, *, until: datetime) -> Sequence[Event]:
        from sqlalchemy import select

        E = self._db.EventRow
        q = (
            select(E)
            .where(E.user_id == user_id, E.ts > until - timedelta(hours=hours), E.ts <= until)
            .order_by(E.ts, E.event_id)
        )
        cols = [k for k in Event.model_fields if k != "truth"]
        with self._session() as s:
            return [
                Event.model_validate({**{k: getattr(r, k) for k in cols}, "payload": r.payload or {}})
                for r in s.scalars(q)
            ]
