"""Quota meter (spec §6): free Cloud plan = 10,000 retrievals and 1,000 conversation writes a month,
per account. Each identity is its own account. Local Meko has no quota (remaining -> None)."""

from __future__ import annotations

import os
from collections import Counter
from typing import Literal

from meko.models import Identity

QuotaKind = Literal["retrievals", "conversation_writes"]
RETRIEVAL_TOOLS = frozenset({"context_search", "memory_search"})
CONVERSATION_WRITE_TOOLS = frozenset({"conversation_add_message"})  # Meko: conversation_create is free
RETRIEVALS_PER_MONTH = 10_000
CONVERSATION_WRITES_PER_MONTH = 1_000
RUN_BUDGET_FRACTION = 0.8  # refuse a Cloud run that would use more than 80% of what is left


class QuotaExceededError(RuntimeError):
    pass


class QuotaMeter:
    def __init__(
        self,
        mode: Literal["local", "cloud"] = "cloud",
        retrievals: int = RETRIEVALS_PER_MONTH,
        conversation_writes: int = CONVERSATION_WRITES_PER_MONTH,
    ) -> None:
        self.mode = mode
        self.limits: dict[QuotaKind, int] = {
            "retrievals": retrievals,
            "conversation_writes": conversation_writes,
        }
        self.used: dict[Identity, Counter[QuotaKind]] = {"librarian": Counter(), "field": Counter()}

    @classmethod
    def from_env(cls) -> QuotaMeter:
        mode = (os.getenv("MEKO_MODE") or "local").split()[0]
        return cls("local" if mode == "local" else "cloud")

    def record(self, identity: Identity, tool: str) -> None:
        if tool in RETRIEVAL_TOOLS:
            self.used[identity]["retrievals"] += 1
        elif tool in CONVERSATION_WRITE_TOOLS:
            self.used[identity]["conversation_writes"] += 1

    def remaining(self, identity: Identity, kind: QuotaKind) -> int | None:
        if self.mode == "local":
            return None
        return max(0, self.limits[kind] - self.used[identity][kind])

    def snapshot(self) -> dict[str, int | None]:
        """Shape of api/hooks.quota(). Conversation writes are the Librarian account's: per the §6 call
        map only the Case Analyst (librarian identity) writes conversations."""
        return {
            "librarian_retrievals": self.remaining("librarian", "retrievals"),
            "field_retrievals": self.remaining("field", "retrievals"),
            "conversation_writes": self.remaining("librarian", "conversation_writes"),
        }

    def check_run_budget(self, identity: Identity, retrievals: int, conversation_writes: int = 0) -> None:
        """Raise QuotaExceededError if a planned Cloud run would exceed 80% of the remaining quota."""
        plan: tuple[tuple[QuotaKind, int], ...] = (
            ("retrievals", retrievals),
            ("conversation_writes", conversation_writes),
        )
        for kind, need in plan:
            left = self.remaining(identity, kind)
            if left is not None and need > RUN_BUDGET_FRACTION * left:
                raise QuotaExceededError(f"{identity}: run needs {need} {kind}, over 80% of the {left} left")


_meter: QuotaMeter | None = None


def get_meter() -> QuotaMeter:
    """Process-wide meter shared by every MekoClient that is not given its own."""
    global _meter
    if _meter is None:
        _meter = QuotaMeter.from_env()
    return _meter
