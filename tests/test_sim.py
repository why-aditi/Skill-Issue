import asyncio
from datetime import UTC, datetime, timedelta

from data.schema import Event
from sim.bus import EventBus
from sim.replayer import Replayer

T0 = datetime(2026, 1, 1, tzinfo=UTC)


def ev(i: int, hours: float) -> Event:
    ts = T0 + timedelta(hours=hours)
    return Event(event_id=f"ev_{i:03d}", ts=ts, day=int(hours // 24) + 1, type="login", user_id="u_1")


EVENTS = [ev(2, 1), ev(1, 0), ev(3, 25), ev(4, 49)]  # deliberately unsorted; days 1,1,2,3


async def test_order_and_day_end() -> None:
    bus = EventBus()
    seen: list[str] = []

    async def hook(e: Event) -> None:
        seen.append(e.event_id)

    await Replayer(EVENTS, bus, speed=0, on_event=hook).run()
    names = [(n, d.get("event_id") or d.get("day")) for n, d in bus.history]
    assert names == [
        ("event", "ev_001"),
        ("event", "ev_002"),
        ("day_end", 1),
        ("event", "ev_003"),
        ("day_end", 2),
        ("event", "ev_004"),
        ("day_end", 3),
        ("run_end", None),
    ]
    assert seen == ["ev_001", "ev_002", "ev_003", "ev_004"]
    assert bus.history[-1][1] == {"state": "finished", "events": 4}


async def test_subscriber_gets_fanout() -> None:
    bus = EventBus()
    q1, q2 = bus.subscribe(), bus.subscribe()
    bus.publish("x", {"a": 1})
    assert q1.get_nowait() == q2.get_nowait() == ("x", {"a": 1})
    bus.unsubscribe(q1)
    bus.publish("y", {})
    assert q1.empty() and q2.get_nowait() == ("y", {})
    assert bus.subscribe().qsize() == 2  # late subscriber gets history


async def test_pause_resume_stop() -> None:
    bus = EventBus()
    gate = asyncio.Event()

    async def hook(e: Event) -> None:
        if e.event_id == "ev_002":
            rp.pause()
            gate.set()

    rp = Replayer(EVENTS, bus, speed=0, on_event=hook)
    task = asyncio.create_task(rp.run())
    await gate.wait()
    for _ in range(5):
        await asyncio.sleep(0)
    assert rp.state == "paused" and rp.index == 2
    rp.resume()
    await task
    assert rp.state == "finished" and rp.progress == 1.0

    bus2 = EventBus()
    rp2 = Replayer(EVENTS, bus2, speed=0)
    rp2.pause()
    task2 = asyncio.create_task(rp2.run())
    await asyncio.sleep(0)
    rp2.stop()
    await task2
    assert rp2.state == "stopped" and bus2.history == [("run_end", {"state": "stopped", "events": 0})]


async def test_speed_sleeps_are_capped() -> None:
    loop = asyncio.get_running_loop()
    start = loop.time()
    await Replayer(EVENTS, EventBus(), speed=1, max_sleep=0.01).run()  # 49h gap at 1x, capped
    assert loop.time() - start < 1
