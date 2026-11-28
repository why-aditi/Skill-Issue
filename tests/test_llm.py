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


GROQ = "groq/llama-3.3-70b-versatile"
MISTRAL = "mistral/mistral-small-2503"


def make_router(tmp_path: Path, **kw: Any) -> tuple[LLMRouter, MemoryCallLogger]:
    log = MemoryCallLogger()
    providers = [Provider("groq", ["g1", "g2"]), Provider("mistral", ["m1"]), Provider("github", ["h1"])]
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
    assert base != cache_key(MISTRAL, 0.0, MSGS, False)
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


async def test_falls_back_to_mistral(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    patch(
        monkeypatch,
        {
            (GROQ, "g1"): [RuntimeError("down")],
            (GROQ, "g2"): [RuntimeError("down")],
            (MISTRAL, "m1"): ["mistral says"],
        },
    )
    router, log = make_router(tmp_path)
    r = await router.complete(MSGS, purpose="x")
    assert (r.provider, r.model, r.fell_back) == ("mistral", MISTRAL, True)
    assert log.records[0].provider == "mistral"


async def test_benchmark_mode_raises_instead_of_falling_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = patch(
        monkeypatch,
        {
            (GROQ, "g1"): [RuntimeError("down")],
            (GROQ, "g2"): [RuntimeError("down")],
            (MISTRAL, "m1"): ["should not be used"],
        },
    )
    router, log = make_router(tmp_path, allow_fallback=False)
    with pytest.raises(LLMUnavailableError, match="allow_fallback=False"):
        await router.complete(MSGS, purpose="x")
    assert {c["model"] for c in fake.calls} == {GROQ}
    assert log.records == []


async def test_retries_429_then_succeeds(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rl = litellm.RateLimitError("slow down", "groq", GROQ)
    fake = patch(monkeypatch, {(GROQ, "g1"): [rl, rl, "ok"]})
    router, _ = make_router(tmp_path)
    assert (await router.complete(MSGS, purpose="x")).text == "ok"
    assert len(fake.calls) == 3


async def test_429_exhausts_retries_then_rotates_key(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rl = litellm.RateLimitError("slow down", "groq", GROQ)
    fake = patch(monkeypatch, {(GROQ, "g1"): [rl, rl, rl, rl], (GROQ, "g2"): ["ok"]})
    router, _ = make_router(tmp_path)
    r = await router.complete(MSGS, purpose="x")
    assert r.text == "ok" and not r.fell_back
    assert [c["api_key"] for c in fake.calls] == ["g1"] * 4 + ["g2"]  # 1 try + max 3 retries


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
    monkeypatch.setenv("MISTRAL_API_KEY", "")
    monkeypatch.setenv("GITHUB_MODELS_TOKEN", "c")
    monkeypatch.setenv("DEMO_MODE", "true")
    router = LLMRouter.from_env(cache_dir=tmp_path, logger=MemoryCallLogger())
    assert router.providers["groq"].keys == ["a", "b"]
    assert "mistral" not in router.providers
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
