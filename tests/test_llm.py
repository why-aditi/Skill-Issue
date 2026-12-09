"""llm/ router tests. litellm.acompletion is monkeypatched: no network."""

from __future__ import annotations

import os
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import BaseModel

os.environ.setdefault("LITELLM_LOCAL_MODEL_COST_MAP", "True")
import litellm  # noqa: E402

from llm import (  # noqa: E402
    CacheMissError,
    FakeLLM,
    LLMOutputError,
    LLMResult,
    LLMRouter,
    LLMUnavailableError,
    MemoryCallLogger,
    Provider,
    cache_key,
)
from llm.ratelimit import TokenBucket  # noqa: E402

MSGS = [{"role": "user", "content": "decide in json"}]


def resp(text: str, pin: int = 10, pout: int = 5) -> SimpleNamespace:
    return SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content=text))],
        usage=SimpleNamespace(prompt_tokens=pin, completion_tokens=pout),
    )


class FakeCompletion:
    """Scripted acompletion: (model, api_key) -> texts or exceptions, popped in order."""

    def __init__(self, script: dict[tuple[str, str], list[Any]]) -> None:
        self.script = script
        self.calls: list[dict[str, Any]] = []

    async def __call__(self, **kw: Any) -> SimpleNamespace:
        self.calls.append(kw)
        item = self.script[(kw["model"], kw["api_key"])].pop(0)
        if isinstance(item, Exception):
            raise item
        return resp(item)


GROQ = "groq/openai/gpt-oss-120b"
QWEN = "groq/qwen/qwen3.8-27b"


def make_router(tmp_path: Path, **kw: Any) -> tuple[LLMRouter, MemoryCallLogger]:
    log = MemoryCallLogger()
    providers = [Provider("groq", ["g1", "g2"])]
    kw.setdefault("retry_base_s", 0.0)
    return LLMRouter(providers, cache_dir=tmp_path / "cache", logger=log, **kw), log


def patch(monkeypatch: pytest.MonkeyPatch, script: dict[tuple[str, str], list[Any]]) -> FakeCompletion:
    fake = FakeCompletion(script)
    monkeypatch.setattr(litellm, "acompletion", fake)
    return fake


async def test_call_logs_and_caches(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake = patch(monkeypatch, {(GROQ, "g1"): ["hello"]})
    router, log = make_router(tmp_path)
    r1 = await router.complete(MSGS, purpose="case_analyst", run_id="run_1")
    assert (r1.text, r1.provider, r1.model, r1.cached, r1.fell_back) == ("hello", "groq", GROQ, False, False)
    assert (r1.prompt_tokens, r1.completion_tokens) == (10, 5)
    r2 = await router.complete(MSGS, purpose="case_analyst", run_id="run_1")
    assert r2.cached and r2.text == "hello"
    assert len(fake.calls) == 1
    assert fake.calls[0]["temperature"] == 0.0 and "response_format" not in fake.calls[0]
    # Cache hits are logged with the original token counts.
    assert [(r.cache_hit, r.tokens_in, r.tokens_out, r.agent, r.run_id) for r in log.records] == [
        (False, 10, 5, "case_analyst", "run_1"),
        (True, 10, 5, "case_analyst", "run_1"),
    ]
    assert log.records[0].prompt_hash == cache_key(GROQ, 0.0, MSGS, False)
    router.clear_cache()
    fake.script[(GROQ, "g1")].append("again")
    assert not (await router.complete(MSGS, purpose="x")).cached


def test_cache_key_covers_model_temperature_prompt_json_mode() -> None:
    base = cache_key(GROQ, 0.0, MSGS, False)
    assert base == cache_key(GROQ, 0.0, [dict(m) for m in MSGS], False)
    assert base != cache_key(QWEN, 0.0, MSGS, False)
    assert base != cache_key(GROQ, 0.2, MSGS, False)
    assert base != cache_key(GROQ, 0.0, [{"role": "user", "content": "other"}], False)
    assert base != cache_key(GROQ, 0.0, MSGS, True)


async def test_rotates_groq_keys_before_switching_provider(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = patch(monkeypatch, {(GROQ, "g1"): [RuntimeError("401")], (GROQ, "g2"): ["from key 2"]})
    router, _ = make_router(tmp_path)
    r = await router.complete(MSGS, purpose="x")
    assert (r.text, r.provider, r.fell_back) == ("from key 2", "groq", False)
    assert [c["api_key"] for c in fake.calls] == ["g1", "g2"]


async def test_falls_back_to_qwen(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    patch(
        monkeypatch,
        {
            (GROQ, "g1"): [RuntimeError("down")],
            (GROQ, "g2"): [RuntimeError("down")],
            (QWEN, "g1"): ["qwen says"],
        },
    )
    router, log = make_router(tmp_path)
    r = await router.complete(MSGS, purpose="x")
    assert (r.provider, r.model, r.fell_back) == ("groq", QWEN, True)
    assert log.records[0].model == QWEN


async def test_benchmark_mode_raises_instead_of_falling_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = patch(
        monkeypatch,
        {
            (GROQ, "g1"): [RuntimeError("down")],
            (GROQ, "g2"): [RuntimeError("down")],
            (QWEN, "g1"): ["should not be used"],
        },
    )
    router, log = make_router(tmp_path, allow_fallback=False)
    with pytest.raises(LLMUnavailableError, match="allow_fallback=False"):
        await router.complete(MSGS, purpose="x")
    assert {c["model"] for c in fake.calls} == {GROQ}
    assert log.records == []


def record_sleeps(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    import asyncio

    slept: list[float] = []

    async def sleep(s: float) -> None:
        slept.append(s)

    monkeypatch.setattr(asyncio, "sleep", sleep)
    return slept


async def test_429_tries_the_other_key_before_waiting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each Groq key has its own per-minute token limit: a 429 on key 1 goes to key 2 at once."""
    rl = litellm.RateLimitError("slow down", "groq", GROQ)
    fake = patch(monkeypatch, {(GROQ, "g1"): [rl], (GROQ, "g2"): ["ok"]})
    slept = record_sleeps(monkeypatch)
    router, _ = make_router(tmp_path, retry_base_s=8.0)
    r = await router.complete(MSGS, purpose="x")
    assert r.text == "ok" and not r.fell_back
    assert [c["api_key"] for c in fake.calls] == ["g1", "g2"] and slept == []


async def test_retries_429_then_succeeds(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Both keys limited: wait (8 s, then 16 s, with +-50% jitter), then go round the keys again."""
    rl = litellm.RateLimitError("slow down", "groq", GROQ)
    fake = patch(monkeypatch, {(GROQ, "g1"): [rl, rl, "ok"], (GROQ, "g2"): [rl, rl]})
    slept = record_sleeps(monkeypatch)
    router, _ = make_router(tmp_path, retry_base_s=8.0)
    assert (await router.complete(MSGS, purpose="x")).text == "ok"
    assert [c["api_key"] for c in fake.calls] == ["g1", "g2", "g1", "g2", "g1"]
    assert len(slept) == 2 and 4 <= slept[0] <= 12 and 8 <= slept[1] <= 24


async def test_429_on_every_key_exhausts_retries(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rl = litellm.RateLimitError("tokens per day (TPD)", "groq", GROQ)
    fake = patch(monkeypatch, {(GROQ, "g1"): [rl] * 4, (GROQ, "g2"): [rl] * 4})
    slept = record_sleeps(monkeypatch)
    router, _ = make_router(tmp_path, allow_fallback=False)
    with pytest.raises(LLMUnavailableError, match=r"key 1.*TPD.*key 2.*TPD"):
        await router.complete(MSGS, purpose="x")
    assert [c["api_key"] for c in fake.calls] == ["g1", "g2"] * 4  # 1 try + max 3 retries each
    assert len(slept) == 3  # one wait per round, not per key


async def test_other_error_drops_the_key_429_keeps_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rl = litellm.RateLimitError("slow down", "groq", GROQ)
    fake = patch(monkeypatch, {(GROQ, "g1"): [RuntimeError("401"), "never"], (GROQ, "g2"): [rl, "ok"]})
    record_sleeps(monkeypatch)
    router, _ = make_router(tmp_path)
    assert (await router.complete(MSGS, purpose="x")).text == "ok"
    assert [c["api_key"] for c in fake.calls] == ["g1", "g2", "g2"]


async def test_cache_only_never_calls_live(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake = patch(monkeypatch, {(GROQ, "g1"): ["warm"]})
    live, _ = make_router(tmp_path)
    await live.complete(MSGS, purpose="x")
    live.close()
    demo, log = make_router(tmp_path, cache_only=True)
    assert (await demo.complete(MSGS, purpose="x")).cached
    with pytest.raises(CacheMissError, match="cache_only"):
        await demo.complete([{"role": "user", "content": "never seen"}], purpose="x")
    assert len(fake.calls) == 1
    assert [r.cache_hit for r in log.records] == [True]


class Verdict(BaseModel):
    action: str
    confidence: float


async def test_json_mode_parses_and_repairs_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake = patch(
        monkeypatch, {(GROQ, "g1"): ['{"action": "BLOCK"}', '{"action": "BLOCK", "confidence": 0.9}']}
    )
    router, log = make_router(tmp_path)
    r = await router.complete(MSGS, purpose="x", json_mode=True, schema=Verdict)
    assert r.parsed == {"action": "BLOCK", "confidence": 0.9}
    assert (r.prompt_tokens, r.completion_tokens) == (20, 10)  # both calls counted
    assert fake.calls[0]["response_format"] == {"type": "json_object"}
    assert fake.calls[1]["messages"][-2] == {"role": "assistant", "content": '{"action": "BLOCK"}'}
    assert len(log.records) == 2


async def test_json_mode_fails_after_one_repair(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake = patch(monkeypatch, {(GROQ, "g1"): ["not json", "still not"]})
    router, _ = make_router(tmp_path)
    with pytest.raises(LLMOutputError):
        await router.complete(MSGS, purpose="x", json_mode=True)
    assert len(fake.calls) == 2


async def test_track_token_usage_called_per_call(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    patch(monkeypatch, {(GROQ, "g1"): ["a"]})
    seen: list[tuple[str, LLMResult]] = []

    async def tracker(conversation_id: str, result: LLMResult) -> None:
        seen.append((conversation_id, result))

    router, _ = make_router(tmp_path, token_tracker=tracker)
    await router.complete(MSGS, purpose="x", conversation_id="conv_1")
    await router.complete(MSGS, purpose="x", conversation_id="conv_1")  # cache hit still tracked
    await router.complete(MSGS, purpose="x")  # no conversation -> not tracked
    assert [(c, r.cached, r.prompt_tokens) for c, r in seen] == [("conv_1", False, 10), ("conv_1", True, 10)]


async def test_token_bucket_throttles() -> None:
    bucket = TokenBucket(rate_per_min=1200, burst=1)  # 20/s
    start = time.monotonic()
    for _ in range(3):
        await bucket.acquire()
    assert time.monotonic() - start >= 0.09


def test_from_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GROQ_API_KEY", "a")
    monkeypatch.setenv("GROQ_API_KEY_2", "b")
    monkeypatch.setenv("DEMO_MODE", "true")
    router = LLMRouter.from_env(cache_dir=tmp_path, logger=MemoryCallLogger())
    assert router.providers["groq"].keys == ["a", "b"]
    assert set(router.providers) == {"groq"}
    assert router.cache_only and router.allow_fallback


async def test_fake_llm_list_and_callable() -> None:
    fake = FakeLLM(["plain", {"action": "ALLOW"}])
    assert (await fake.complete(MSGS, purpose="a")).text == "plain"
    r = await fake.complete(MSGS, purpose="b", json_mode=True)
    assert r.parsed == {"action": "ALLOW"} and r.provider == "fake"
    assert fake.call_count == 2 and fake.calls[1]["purpose"] == "b"
    with pytest.raises(AssertionError):
        await fake.complete(MSGS, purpose="c")

    echo = FakeLLM(lambda messages, purpose: f"{purpose}:{messages[-1]['content']}")
    assert (await echo.complete(MSGS, purpose="p")).text == "p:decide in json"
    with pytest.raises(LLMOutputError):
        await FakeLLM(["nope"]).complete(MSGS, purpose="x", json_mode=True)
