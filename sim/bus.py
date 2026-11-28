"""In-process asyncio pub/sub event bus (spec §3 step 1, §9 notes: one run at a time)."""

from __future__ import annotations

import asyncio
from typing import Any

Message = tuple[str, dict[str, Any]]


class EventBus:
    """Fans every published message out to all subscriber queues.

    Keeps the run's history so a late subscriber (UI reconnect, SSE opened after POST /runs)
    sees the whole run in order. shortcut: history is unbounded in memory, fine for one ~2k-event run.
    """

    def __init__(self) -> None:
        self._subs: list[asyncio.Queue[Message]] = []
        self.history: list[Message] = []

    def publish(self, name: str, data: dict[str, Any]) -> None:
        msg = (name, data)
        self.history.append(msg)
        for q in self._subs:
            q.put_nowait(msg)

    def subscribe(self, replay: bool = True) -> asyncio.Queue[Message]:
        q: asyncio.Queue[Message] = asyncio.Queue()
        if replay:
            for msg in self.history:
                q.put_nowait(msg)
        self._subs.append(q)
        return q

    def unsubscribe(self, q: asyncio.Queue[Message]) -> None:
        if q in self._subs:
            self._subs.remove(q)
