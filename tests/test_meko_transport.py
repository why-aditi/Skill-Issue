"""MekoClient's long-lived MCP session against a real local streamable-HTTP server (no Meko, no keys)."""

from __future__ import annotations

import asyncio
import socket
import threading
import time
from collections.abc import Iterator
from typing import Any

import pytest
import uvicorn
from mcp.server.mcpserver import MCPServer

from meko import MemoryCallLog
from meko.client import MekoClient, MekoToolError

calls: list[str] = []


def _server() -> MCPServer:
    srv = MCPServer("meko-transport-test")

    @srv.tool()
    def echo(text: str) -> dict[str, Any]:
        calls.append(text)
        return {"echo": text}

    @srv.tool()
    def boom() -> dict[str, Any]:
        raise ValueError("tool failed")

    return srv


@pytest.fixture(scope="module")
def url() -> Iterator[str]:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(_server().streamable_http_app(), port=port, log_level="warning"))
    t = threading.Thread(target=server.run, daemon=True)
    t.start()
    deadline = time.time() + 10
    while not server.started and time.time() < deadline:
        time.sleep(0.05)
    yield f"http://127.0.0.1:{port}/mcp"
    server.should_exit = True
    t.join(5)


def client(url: str) -> MekoClient:
    return MekoClient("librarian", url, None, logger=MemoryCallLog(), timeout_s=5)


def test_one_session_is_reused_across_calls_and_tasks(url: str) -> None:
    async def go() -> None:
        c = client(url)
        assert await c._call("echo", {"text": "a"}) == {"echo": "a"}
        owner = c._session.task
        await c._call("echo", {"text": "b"})
        # a call from another task (as asyncio.wait_for in the Case Analyst does) shares the session
        await asyncio.wait_for(c._call("echo", {"text": "c"}), 5)
        await asyncio.gather(*(c._call("echo", {"text": f"g{i}"}) for i in range(3)))
        assert c._session.task is owner and not owner.done()
        await c.aclose()
        assert owner.done()

    asyncio.run(go())


def test_reconnects_after_reset_and_on_a_new_event_loop(url: str) -> None:
    c = client(url)

    async def call(text: str) -> Any:
        return await c._call("echo", {"text": text})

    async def first() -> asyncio.Task[None] | None:
        await call("x")
        old = c._session.task
        c._session.reset()  # what a transport failure does
        assert await call("y") == {"echo": "y"}
        assert c._session.task is not old
        return c._session.task

    asyncio.run(first())
    # api/hooks.py calls asyncio.run per request: the client must open a fresh session on the new loop
    assert asyncio.run(call("z")) == {"echo": "z"}


def test_tool_error_is_not_retried_and_keeps_the_session(url: str) -> None:
    async def go() -> None:
        c = client(url)
        await c._call("echo", {"text": "ok"})
        owner = c._session.task
        with pytest.raises(MekoToolError, match="boom"):
            await c._call("boom", {})
        assert c._session.task is owner and c._session.session is not None
        await c.aclose()

    asyncio.run(go())
