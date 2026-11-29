"""What agents/ needs from meko/, llm/ and Postgres, as Protocols, so agents/ type-checks before
`meko.client.MekoClient` / `meko.fake.FakeMeko` and `llm.router.LLMRouter` / `llm.fake.FakeLLM` land.

Meko methods take `(*args, **kwargs)` on purpose: mypy treats that as "any signature", so the real
client matches structurally whatever its exact parameters end up being. The docstrings record how
agents/ will call each one (keyword args).
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from typing import Any, Protocol

from data.schema import Event, UserProfile


class MekoPort(Protocol):
    """Subset of `meko.client.MekoClient` (Meko tool names, §6 call map)."""

    async def context_search(self, *args: Any, **kwargs: Any) -> Any:
        """(query: str, datapack: str, ...) -> hits with match scores. Logged for self-learning."""

    async def memory_search(self, *args: Any, **kwargs: Any) -> Any:
        """(query: str, datapack: str) -> memories. Librarian only (not self-learning logged)."""

    async def memory_add(self, *args: Any, **kwargs: Any) -> Any:
        """(text: str, datapack: str, metadata: dict) -> memory id."""

    async def memory_update(self, *args: Any, **kwargs: Any) -> Any:
        """(memory_id: str, text: str) -> None. Text only: Meko memory metadata is immutable."""

    async def memory_promote(self, *args: Any, **kwargs: Any) -> Any:
        """(memory_id: str) -> None. Moves a draft fingerprint into shared knowledge (one-way)."""

    async def memory_delete_by_id(self, *args: Any, **kwargs: Any) -> Any:
        """(memory_id: str) -> None. On pattern reject."""

    async def conversation_create(self, *args: Any, **kwargs: Any) -> Any:
        """(datapack: str, metadata: dict) -> conversation id."""

    async def conversation_add_message(self, *args: Any, **kwargs: Any) -> Any:
        """(conversation_id: str, input: str, output: str, reasoning, plan, metadata) -> None."""

    async def conversation_get(self, *args: Any, **kwargs: Any) -> Any:
        """(conversation_id: str) -> turns (resume reads plan + completed steps)."""

    async def artifact_put(self, *args: Any, **kwargs: Any) -> Any:
        """(datapack: str, name: str, content) -> artifact hash. Case file for non-ALLOW."""

    async def track_token_usage(self, *args: Any, **kwargs: Any) -> Any:
        """(model: str, input_tokens: int, output_tokens: int, conversation_id=, name=) -> None."""


class LLMResultLike(Protocol):
    """Fields of `llm.router.LLMResult` that agents read."""

    @property
    def text(self) -> str: ...
    @property
    def json(self) -> Any: ...  # parsed JSON when json_mode=True, else None
    @property
    def provider(self) -> str: ...
    @property
    def model(self) -> str: ...
    @property
    def prompt_tokens(self) -> int: ...
    @property
    def completion_tokens(self) -> int: ...
    @property
    def cached(self) -> bool: ...
    @property
    def fell_back(self) -> bool: ...


class LLMPort(Protocol):
    """`llm.router.LLMRouter` / `llm.fake.FakeLLM`."""

    async def complete(
        self, messages: list[dict[str, Any]], *, purpose: str, json_mode: bool = False, **kwargs: Any
    ) -> LLMResultLike: ...


class ProfileStore(Protocol):
    """Read-only SQL tool (§5): `get_user_profile`, `recent_events(user_id, hours)`."""

    def get_user_profile(self, user_id: str) -> UserProfile | None: ...

    def recent_events(self, user_id: str, hours: int, *, until: datetime) -> Sequence[Event]: ...
