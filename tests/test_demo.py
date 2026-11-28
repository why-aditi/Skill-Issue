"""bench/demo.py: prime fills a real LLMRouter disk cache, verify replays it with cache_only=True.
No network (the router's provider call is faked), no Postgres (data prep / run row / events faked)."""

from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import bench.demo as bd
import bench.run as br
from data.schema import Event
from llm.router import LLMRouter, Provider

T0 = datetime(2026, 1, 1, tzinfo=UTC)
EVENTS = [
    Event(event_id=f"ev_{i}", ts=T0 + timedelta(hours=i), day=1 + i // 2, type="login", user_id=f"u_{i % 2}")
    for i in range(4)
]


@pytest.fixture
def demo(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    state: dict[str, Any] = {"live": 0, "seeds": [], "modes": []}

    def tiny_pipeline(run_id: str, mode: str, bus: Any, *, llm: Any, **_: Any) -> Any:
        state["modes"].append(mode)

        async def on_event(ev: Event) -> None:
            try:
                await llm.complete(
                    [{"role": "user", "content": f"case for {ev.event_id}"}], purpose="case_analyst"
                )
            except Exception:
                pass  # the real Case Analyst swallows LLM errors into its STEP_UP fallback

        return on_event

    monkeypatch.setattr(br, "agents_pipeline", lambda: tiny_pipeline)
    monkeypatch.setattr(bd, "prepare_data", lambda seed: state["seeds"].append(seed))
    monkeypatch.setattr(bd, "_record_run", lambda run_id, seed, speed: None)
    monkeypatch.setattr(bd, "_load_events", lambda: EVENTS)
    return state


def router(tmp: Path, state: dict[str, Any], cache_only: bool) -> LLMRouter:
    r = LLMRouter([Provider("groq", ["k"])], cache_dir=tmp, cache_only=cache_only)

    async def fake_call(*args: Any) -> Any:
        state["live"] += 1
        msg = SimpleNamespace(content=f"answer {state['live']}")
        return SimpleNamespace(choices=[SimpleNamespace(message=msg)], usage=None)

    r._call = fake_call  # type: ignore[method-assign]
    return r


async def test_prime_then_verify_zero_live_calls(demo: dict[str, Any], tmp_path: Path) -> None:
    live = router(tmp_path, demo, cache_only=False)
    g = await bd.prime_demo_cache(router=live, speed=0)
    assert (g.live_calls, demo["live"]) == (4, 4) and demo["seeds"] == [bd.DEMO_SEED]
    live.close()

    cached = router(tmp_path, demo, cache_only=True)
    g = await bd.verify_demo_mode(router=cached, speed=0)
    assert (g.live_calls, g.cache_hits, demo["live"]) == (0, 4, 4)
    assert demo["modes"] == ["meko", "meko"]
    cached.close()


async def test_verify_fails_on_empty_cache(demo: dict[str, Any], tmp_path: Path) -> None:
    cached = router(tmp_path, demo, cache_only=True)
    with pytest.raises(bd.DemoNotCached, match="4 miss"):
        await bd.verify_demo_mode(router=cached, speed=0)
    assert demo["live"] == 0
    cached.close()
    with pytest.raises(ValueError):
        await bd.verify_demo_mode(router=router(tmp_path, demo, cache_only=False), speed=0)


def test_demo_speed_is_api_demo_speed() -> None:
    from api.main import DEMO_SPEED

    assert bd.demo_speed() == DEMO_SPEED
