"""Demo mode (Build Phases Phase 6): the recorded demo replays with ZERO live LLM calls.

    uv run python -m bench.demo prime    # 1) live LLM: one full replay fills the llm/.cache disk cache
    uv run python -m bench.demo verify   # 2) replay with LLMRouter(cache_only=True): asserts 0 live calls

Then run the API with DEMO_MODE=true (LLMRouter.from_env reads it as cache_only) and start the run
with `demo: true`. Both commands use the fixed DEMO_SEED and api.main.DEMO_SPEED (the speed a
`demo: true` POST /runs uses), the default cache dir llm/.cache (what the API reads; bench.run uses
llm/.cache/bench, so benchmarks never evict the demo cache) and the Meko condition.

Prompts must be byte-identical between prime and verify/demo for the cache to hit, so Meko must be
in the same state each time (reset the local Meko datapacks before `prime`, and again before
`verify` and the recording); `verify` failing with cache misses usually means it was not.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

from bench.run import GuardedLLM, make_pipeline, prepare_data
from data.schema import Event
from llm.router import LLMRouter
from sim.bus import EventBus

DEMO_SEED = 42
DEMO_CONDITION = "meko"


class DemoNotCached(AssertionError):
    """verify_demo_mode found live LLM calls or cache misses."""


def demo_speed() -> float:
    from api.main import DEMO_SPEED

    return DEMO_SPEED


def _record_run(run_id: str, seed: int, speed: float) -> None:
    from api.db import Run, SessionLocal

    with SessionLocal() as s:
        s.add(
            Run(
                run_id=run_id,
                mode=DEMO_CONDITION,
                seed=seed,
                started_at=datetime.now(UTC),
                config={"speed": speed, "demo": True, "demo_cache": True},
            )
        )
        s.commit()


def _load_events() -> list[Event]:
    from sim.replayer import load_events

    return load_events()


async def replay_once(seed: int, llm: Any, *, speed: float | None = None) -> str:
    """Build + load data for `seed`, then one full replay through the pipeline at `speed`."""
    from sim.replayer import MAX_SLEEP_S, Replayer

    speed = demo_speed() if speed is None else speed
    await asyncio.to_thread(prepare_data, seed)
    run_id = f"demo_{uuid4().hex[:8]}"
    await asyncio.to_thread(_record_run, run_id, seed, speed)
    bus = EventBus()
    on_event = make_pipeline(DEMO_CONDITION, llm)(run_id, DEMO_CONDITION, bus)
    if on_event is None:
        raise RuntimeError("agents pipeline returned None (not wired)")
    events = await asyncio.to_thread(_load_events)
    await Replayer(events, bus, speed, on_event=on_event, max_sleep=MAX_SLEEP_S if speed else 0).run()
    return run_id


async def prime_demo_cache(
    seed: int = DEMO_SEED, *, router: Any = None, speed: float | None = None
) -> GuardedLLM:
    """One full replay with the live LLM so every demo prompt lands in the disk cache."""
    router = router or LLMRouter.from_env(cache_only=False)
    guard = GuardedLLM(router, expect=None)
    await replay_once(seed, guard, speed=speed)
    if guard.unavailable:
        raise RuntimeError(
            f"{len(guard.unavailable)} LLM call(s) failed while priming: {guard.unavailable[:3]}"
        )
    return guard


async def verify_demo_mode(
    seed: int = DEMO_SEED, *, router: Any = None, speed: float | None = None
) -> GuardedLLM:
    """Replay again cache-only; raise DemoNotCached unless every LLM call was a cache hit."""
    router = router or LLMRouter.from_env(cache_only=True)
    if not router.cache_only:
        raise ValueError("verify_demo_mode needs an LLMRouter with cache_only=True")
    guard = GuardedLLM(router, expect=None)
    await replay_once(seed, guard, speed=speed)
    if guard.live_calls or guard.unavailable:
        raise DemoNotCached(
            f"demo not fully cached: {guard.live_calls} live call(s), {len(guard.unavailable)} miss(es): "
            f"{guard.unavailable[:3]}"
        )
    return guard


def main() -> None:
    ap = argparse.ArgumentParser(description="Prime / verify the demo-mode LLM cache.")
    ap.add_argument("command", choices=["prime", "verify"])
    ap.add_argument("--seed", type=int, default=DEMO_SEED)
    args = ap.parse_args()
    fn = prime_demo_cache if args.command == "prime" else verify_demo_mode
    try:
        g = asyncio.run(fn(args.seed))
    except DemoNotCached as e:
        print(f"FAIL: {e}")
        sys.exit(1)
    print(f"{args.command} ok: {g.live_calls} live call(s), {g.cache_hits} cache hit(s), seed {args.seed}")


if __name__ == "__main__":
    main()
