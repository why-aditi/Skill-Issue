"""Shared LLM types (spec §8). Agents type against `LLMClient`; LLMRouter and FakeLLM both satisfy it."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any, Literal, Protocol

from pydantic import BaseModel

Messages = list[dict[str, str]]
# default: Groq gpt-oss-120b (Case Analyst, Librarian, every benchmark call)
# large:   Groq qwen3.8-27b (fingerprint drafting, benchmark explanation judge; different family)
# dev:     Groq gpt-oss-20b (prompt iteration)
# Pinned per docs/architecture.md "LLM models (pinned)"; Groq dropped Llama; Mistral API is paid-only.
ModelTier = Literal["default", "large", "dev"]


class LLMResult(BaseModel):
    text: str
    parsed: dict[str, Any] | None = None  # set when json_mode
    provider: str
    model: str
    prompt_tokens: int = 0
    completion_tokens: int = 0
    cached: bool = False
    fell_back: bool = False  # answered by a provider/model other than the tier's first choice
    latency_ms: int = 0


class LLMCallRecord(BaseModel):
    """One row of the `llm_calls` table (spec §5)."""

    call_id: str
    run_id: str | None
    agent: str
    provider: str
    model: str
    prompt_hash: str
    tokens_in: int
    tokens_out: int
    latency_ms: int
    cache_hit: bool


CallLogger = Callable[[LLMCallRecord], Awaitable[None]]
# Meko `track_token_usage` on the case conversation: (conversation_id, result) -> None
TokenTracker = Callable[[str, LLMResult], Awaitable[None]]


class LLMError(RuntimeError):
    pass


class LLMUnavailableError(LLMError):
    """Every allowed provider/key failed (or fallback was disallowed and the primary failed)."""


class CacheMissError(LLMError):
    """cache_only (demo mode) and the prompt is not in the cache: no live call is made."""


class LLMOutputError(LLMError):
    """json_mode output still invalid after the one repair retry."""


class LLMClient(Protocol):
    async def complete(
        self,
        messages: Messages,
        *,
        purpose: str,
        json_mode: bool = False,
        model_tier: ModelTier = "default",
        temperature: float = 0.0,
        schema: type[BaseModel] | None = None,
        run_id: str | None = None,
        conversation_id: str | None = None,
    ) -> LLMResult: ...
