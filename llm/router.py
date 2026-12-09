"""The one LLM entry point (spec §8): Groq gpt-oss -> Groq Qwen, disk cache, token buckets.

Rules implemented here:
- Keys are rotated within a provider before switching provider (GROQ_API_KEY, then GROQ_API_KEY_2).
- allow_fallback=False (benchmark runs) restricts every call to the tier's first model; failure raises
  instead of silently answering from another provider, so a run can never be scored on a fallback.
- Cache key = SHA-256 of (model, temperature, full prompt, json_mode), stored in llm/.cache/ (SQLite).
- Every call (cache hits included, with the original token counts) is logged to llm_calls and, when a
  conversation_id is given, reported to Meko track_token_usage.
- A 429 moves to the provider's next key at once (each key has its own per-minute token limit); only
  when every key got a 429 does it wait, with a jittered exponential backoff (8, 16, 32 s: long enough
  for Groq's per-minute token limit, which a 6K-token baseline prompt hits on its second call), max 3
  rounds. Any other error drops that key for this call. Then the next provider is tried.
- json_mode output is parsed (and validated against `schema` if given) with one repair retry.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import random
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import diskcache
from dotenv import load_dotenv
from pydantic import BaseModel

from llm.calllog import SqlCallLogger, no_op_logger
from llm.models import (
    CacheMissError,
    CallLogger,
    LLMCallRecord,
    LLMOutputError,
    LLMResult,
    LLMUnavailableError,
    Messages,
    ModelTier,
    TokenTracker,
)
from llm.ratelimit import TokenBucket

DEFAULT_CACHE_DIR = Path(__file__).parent / ".cache"

# Fallback chain per tier as (provider, litellm model). Exact versions pinned, never "-latest".
TIERS: dict[ModelTier, list[tuple[str, str]]] = {
    "default": [
        ("groq", "groq/openai/gpt-oss-120b"),
        ("groq", "groq/qwen/qwen3.8-27b"),  # own per-model Groq quota
    ],
    "large": [
        # Qwen first: the benchmark judge must be a different family from the gpt-oss decider
        # (call it with allow_fallback=False so it never falls back to gpt-oss).
        ("groq", "groq/qwen/qwen3.8-27b"),
        ("groq", "groq/openai/gpt-oss-120b"),
    ],
    "dev": [("groq", "groq/openai/gpt-oss-20b")],
}


@dataclass(frozen=True)
class Provider:
    name: str
    keys: list[str]
    rpm: float = 25.0


def cache_key(model: str, temperature: float, messages: Messages, json_mode: bool) -> str:
    blob = json.dumps(
        {"model": model, "temperature": temperature, "messages": messages, "json_mode": json_mode},
        sort_keys=True,
        ensure_ascii=False,
    )
    return hashlib.sha256(blob.encode()).hexdigest()


def _env_keys(*names: str) -> list[str]:
    return [v for n in names if (v := os.getenv(n, "").strip())]


def _parse_json(text: str, schema: type[BaseModel] | None) -> dict[str, Any]:
    parsed = json.loads(text)  # JSONDecodeError is a ValueError
    if not isinstance(parsed, dict):
        raise ValueError(f"expected a JSON object, got {type(parsed).__name__}")
    if schema is not None:
        schema.model_validate(parsed)  # ValidationError is a ValueError
    return parsed


class LLMRouter:
    def __init__(
        self,
        providers: list[Provider],
        *,
        cache_dir: Path | str = DEFAULT_CACHE_DIR,
        allow_fallback: bool = True,
        cache_only: bool = False,
        logger: CallLogger = no_op_logger,
        token_tracker: TokenTracker | None = None,
        max_retries: int = 3,
        retry_base_s: float = 8.0,
        timeout_s: float = 60.0,
    ) -> None:
        self.providers = {p.name: p for p in providers if p.keys}
        self.cache = diskcache.Cache(str(cache_dir))
        self.allow_fallback = allow_fallback
        self.cache_only = cache_only
        self.logger = logger
        self.token_tracker = token_tracker
        self.max_retries = max_retries
        self.retry_base_s = retry_base_s
        self.timeout_s = timeout_s
        self._buckets = {
            (p.name, i): TokenBucket(p.rpm) for p in self.providers.values() for i in range(len(p.keys))
        }

    @classmethod
    def from_env(
        cls,
        *,
        cache_dir: Path | str = DEFAULT_CACHE_DIR,
        allow_fallback: bool = True,
        cache_only: bool | None = None,
        logger: CallLogger | None = None,
        token_tracker: TokenTracker | None = None,
    ) -> LLMRouter:
        """Keys from .env; cache_only defaults to DEMO_MODE; logs to Postgres llm_calls by default."""
        load_dotenv()
        providers = [
            Provider("groq", _env_keys("GROQ_API_KEY", "GROQ_API_KEY_2")),
        ]
        if cache_only is None:
            cache_only = os.getenv("DEMO_MODE", "false").strip().lower() in {"1", "true", "yes"}
        return cls(
            providers,
            cache_dir=cache_dir,
            allow_fallback=allow_fallback,
            cache_only=cache_only,
            logger=logger if logger is not None else SqlCallLogger(),
            token_tracker=token_tracker,
        )

    def clear_cache(self) -> None:
        """Benchmark: call between conditions so token counts are real (spec §11)."""
        self.cache.clear()

    def close(self) -> None:
        self.cache.close()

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
    ) -> LLMResult:
        """`purpose` is the calling agent (logged as llm_calls.agent). Temperature 0 except drafting (0.2)."""
        ctx = (purpose, run_id, conversation_id)
        first = await self._complete_once(messages, json_mode, model_tier, temperature, ctx)
        if not json_mode:
            return first
        try:
            return first.model_copy(update={"parsed": _parse_json(first.text, schema)})
        except ValueError as err:
            problem = str(err)
        repair = [
            *messages,
            {"role": "assistant", "content": first.text},
            {
                "role": "user",
                "content": f"Your reply was not valid JSON for the required format ({problem[:500]}). "
                "Reply with only the corrected JSON object.",
            },
        ]
        second = await self._complete_once(repair, json_mode, model_tier, temperature, ctx)
        try:
            parsed = _parse_json(second.text, schema)
        except ValueError as err:
            raise LLMOutputError(f"{purpose}: invalid JSON after one repair retry: {err}") from err
        return second.model_copy(
            update={
                "parsed": parsed,
                "prompt_tokens": first.prompt_tokens + second.prompt_tokens,
                "completion_tokens": first.completion_tokens + second.completion_tokens,
                "latency_ms": first.latency_ms + second.latency_ms,
                "cached": first.cached and second.cached,
                "fell_back": first.fell_back or second.fell_back,
            }
        )

    async def _complete_once(
        self,
        messages: Messages,
        json_mode: bool,
        model_tier: ModelTier,
        temperature: float,
        ctx: tuple[str, str | None, str | None],
    ) -> LLMResult:
        chain = TIERS[model_tier] if self.allow_fallback else TIERS[model_tier][:1]
        errors: list[str] = []
        for i, (prov, model) in enumerate(chain):
            key = cache_key(model, temperature, messages, json_mode)
            start = time.perf_counter()
            hit = self.cache.get(key)
            if isinstance(hit, dict):
                result = LLMResult(**hit, cached=True, fell_back=i > 0, latency_ms=_ms_since(start))
                await self._record(result, key, ctx)
                return result
            if self.cache_only:
                continue
            provider = self.providers.get(prov)
            if provider is None:
                errors.append(f"{prov}: no API key configured")
                continue
            answered = await self._call_keys(
                prov, provider.keys, model, messages, json_mode, temperature, errors
            )
            if answered is not None:
                resp, start = answered
                usage = getattr(resp, "usage", None)
                result = LLMResult(
                    text=resp.choices[0].message.content or "",
                    provider=prov,
                    model=model,
                    prompt_tokens=int(getattr(usage, "prompt_tokens", 0) or 0),
                    completion_tokens=int(getattr(usage, "completion_tokens", 0) or 0),
                    cached=False,
                    fell_back=i > 0,
                    latency_ms=_ms_since(start),
                )
                self.cache.set(
                    key,
                    result.model_dump(
                        include={"text", "provider", "model", "prompt_tokens", "completion_tokens"}
                    ),
                )
                await self._record(result, key, ctx)
                return result
        if self.cache_only:
            raise CacheMissError(
                f"{ctx[0]}: prompt not in llm cache and cache_only is on (DEMO_MODE); no live call made"
            )
        raise LLMUnavailableError(
            f"{ctx[0]}: no provider answered (allow_fallback={self.allow_fallback}): " + "; ".join(errors)
        )

    async def _call_keys(
        self,
        prov: str,
        keys: list[str],
        model: str,
        messages: Messages,
        json_mode: bool,
        temperature: float,
        errors: list[str],
    ) -> tuple[Any, float] | None:
        """(response, start time) from the first of the provider's keys that answers, or None.

        Each key has its own per-minute token limit, so a 429 moves on to the next key at once; only a
        round in which every remaining key got a 429 waits (8/16/32 s with jitter, max_retries rounds).
        A key that fails any other way is dropped for this call. Errors go to `errors`."""
        live = list(range(len(keys)))
        for attempt in range(self.max_retries + 1):
            limited: list[int] = []
            for k in live:
                start = time.perf_counter()
                try:
                    return await self._call(prov, k, keys[k], model, messages, json_mode, temperature), start
                except Exception as err:  # provider/network failure: next key, then next provider
                    if getattr(err, "status_code", None) == 429:
                        limited.append(k)
                        if attempt == self.max_retries:
                            errors.append(f"{prov}[key {k + 1}] {model}: {type(err).__name__}: {err}")
                    else:
                        errors.append(f"{prov}[key {k + 1}] {model}: {type(err).__name__}: {err}")
            live = limited
            if not live or attempt == self.max_retries:
                return None
            await asyncio.sleep(self.retry_base_s * 2**attempt * random.uniform(0.5, 1.5))
        return None

    async def _call(
        self,
        prov: str,
        key_index: int,
        api_key: str,
        model: str,
        messages: Messages,
        json_mode: bool,
        temperature: float,
    ) -> Any:
        os.environ.setdefault("LITELLM_LOCAL_MODEL_COST_MAP", "True")  # no network fetch at import
        import litellm

        kwargs: dict[str, Any] = {
            "model": model,
            "messages": messages,
            "temperature": temperature,
            "api_key": api_key,
            "timeout": self.timeout_s,
        }
        if json_mode:
            kwargs["response_format"] = {"type": "json_object"}
        await self._buckets[(prov, key_index)].acquire()
        return await litellm.acompletion(**kwargs)

    async def _record(
        self, result: LLMResult, prompt_hash: str, ctx: tuple[str, str | None, str | None]
    ) -> None:
        purpose, run_id, conversation_id = ctx
        await self.logger(
            LLMCallRecord(
                call_id=uuid.uuid4().hex,
                run_id=run_id,
                agent=purpose,
                provider=result.provider,
                model=result.model,
                prompt_hash=prompt_hash,
                tokens_in=result.prompt_tokens,
                tokens_out=result.completion_tokens,
                latency_ms=result.latency_ms,
                cache_hit=result.cached,
            )
        )
        if conversation_id is not None and self.token_tracker is not None:
            await self.token_tracker(conversation_id, result)


def _ms_since(start: float) -> int:
    return int((time.perf_counter() - start) * 1000)
