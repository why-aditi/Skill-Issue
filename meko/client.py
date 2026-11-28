"""Thin typed client over Meko MCP (spec §6 call map). One async method per Meko tool, named after it.
Every call goes through `_request`: retries on transient errors, logs a `meko_calls` row, meters quota.
The wire transport is `_call(tool, args)` only; FakeMeko (meko/fake.py) overrides just that."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal, TypeVar

from pydantic import BaseModel

from meko.models import (
    Artifact,
    ArtifactRef,
    ContextSearchResult,
    Conversation,
    Datapack,
    Deleted,
    Document,
    Identity,
    Memory,
    MemorySearchResult,
    Message,
    QueryLog,
    SelfLearningStatus,
    TokenUsage,
    VerifyResult,
)
from meko.quota import QuotaMeter, get_meter

log = logging.getLogger(__name__)
T = TypeVar("T", bound=BaseModel)


class MekoError(RuntimeError):
    pass


class MekoTransientError(MekoError):
    """Network blip, timeout, 429 or 5xx: safe to retry."""


class MekoToolError(MekoError):
    """The tool ran and reported an error (bad args, not found, ...): not retried."""


class MekoPermissionError(MekoToolError):
    """Identity lacks the datapack role for this call (e.g. field identity calling memory_promote)."""


@dataclass(frozen=True)
class CallRecord:
    """One `meko_calls` row (plus identity, which the table does not store yet)."""

    call_id: str
    run_id: str | None
    identity: Identity
    tool: str
    datapack: str | None
    latency_ms: int
    match_quality: float | None
    ok: bool


CallLogger = Callable[[CallRecord], None]


class MemoryCallLog:
    """In-memory logger for tests: `MekoClient(..., logger=log)` then inspect `log.records`."""

    def __init__(self) -> None:
        self.records: list[CallRecord] = []

    def __call__(self, rec: CallRecord) -> None:
        self.records.append(rec)


def db_call_logger(rec: CallRecord) -> None:
    """Write the record to Postgres `meko_calls`. A logging failure never fails the Meko call."""
    try:
        from api.db import MekoCall, SessionLocal

        with SessionLocal() as s:
            s.add(
                MekoCall(
                    call_id=rec.call_id,
                    run_id=rec.run_id,
                    tool=rec.tool,
                    datapack=rec.datapack,
                    latency_ms=rec.latency_ms,
                    match_quality=rec.match_quality,
                    ok=rec.ok,
                )
            )
            s.commit()
    except Exception as exc:  # noqa: BLE001 - DB down must not break agents
        log.warning("meko_calls insert failed: %s", exc)


def _datapack_of(args: dict[str, Any]) -> str | None:
    if isinstance(args.get("datapack"), str):
        return str(args["datapack"])
    if isinstance(args.get("datapacks"), list):
        return ",".join(str(d) for d in args["datapacks"])
    return None


class MekoClient:
    RETRIES = 3  # attempts after the first
    BACKOFF_S = 0.5  # 0.5, 1, 2 s

    def __init__(
        self,
        identity: Identity,
        url: str,
        api_key: str | None,
        *,
        logger: CallLogger | None = None,
        meter: QuotaMeter | None = None,
        run_id: str | None = None,
        timeout_s: float = 30.0,
    ) -> None:
        self.identity: Identity = identity
        self.url = url
        self.api_key = api_key
        self.logger: CallLogger = logger if logger is not None else db_call_logger
        self.meter = meter if meter is not None else get_meter()
        self.run_id = run_id  # set per benchmark run so meko_calls rows link to it
        self.timeout_s = timeout_s

    @classmethod
    def from_env(cls, identity: Identity, **kw: Any) -> MekoClient:
        from dotenv import load_dotenv

        load_dotenv()
        key_var = "MEKO_LIBRARIAN_API_KEY" if identity == "librarian" else "MEKO_FIELD_API_KEY"
        return cls(
            identity, os.getenv("MEKO_URL", "http://localhost:7777/mcp"), os.getenv(key_var) or None, **kw
        )

    # ---- plumbing -----------------------------------------------------------
    async def _call(self, tool: str, args: dict[str, Any]) -> dict[str, Any]:
        """One MCP tools/call over streamable HTTP. A session per call keeps this safe across
        asyncio tasks (the MCP transport's task group must be exited by the task that entered it)."""
        import httpx2
        from mcp import ClientSession, MCPError
        from mcp.client.streamable_http import streamable_http_client
        from mcp.shared._httpx_utils import create_mcp_http_client

        headers = {"Authorization": f"Bearer {self.api_key}"} if self.api_key else None
        try:
            async with (
                create_mcp_http_client(headers=headers, timeout=httpx2.Timeout(self.timeout_s)) as http,
                streamable_http_client(self.url, http_client=http) as (read, write),
                ClientSession(read, write) as session,
            ):
                await session.initialize()
                res = await session.call_tool(tool, args, read_timeout_seconds=self.timeout_s)
        except Exception as exc:
            # The MCP transport runs in an anyio task group, so errors arrive wrapped in ExceptionGroups.
            leaf: BaseException = exc
            while isinstance(leaf, BaseExceptionGroup) and leaf.exceptions:
                leaf = leaf.exceptions[0]
            if isinstance(leaf, httpx2.HTTPStatusError):
                code = leaf.response.status_code
                if code == 429 or code >= 500:
                    raise MekoTransientError(f"{tool}: HTTP {code}") from exc
                raise MekoToolError(f"{tool}: HTTP {code}") from exc
            if isinstance(leaf, httpx2.TransportError | TimeoutError | OSError):
                raise MekoTransientError(f"{tool}: {leaf!r}") from exc
            if isinstance(leaf, MCPError):
                raise MekoToolError(f"{tool}: {leaf}") from exc
            raise
        text = "".join(getattr(c, "text", "") for c in res.content)
        if res.is_error:
            low = text.lower()
            if "rate limit" in low or "429" in low or "too many requests" in low:
                raise MekoTransientError(f"{tool}: {text}")
            if "permission" in low or "forbidden" in low or "not allowed" in low:
                raise MekoPermissionError(f"{tool}: {text}")
            raise MekoToolError(f"{tool}: {text}")
        if isinstance(res.structured_content, dict):
            return res.structured_content
        try:
            data = json.loads(text) if text else {}
        except json.JSONDecodeError:
            return {"text": text}
        return data if isinstance(data, dict) else {"result": data}

    async def _request(self, tool: str, args: dict[str, Any], model: type[T]) -> T:
        args = {k: v for k, v in args.items() if v is not None}
        t0 = time.perf_counter()
        ok, quality = False, None
        try:
            for attempt in range(self.RETRIES + 1):
                try:
                    raw = await self._call(tool, args)
                    break
                except MekoTransientError as exc:
                    if attempt == self.RETRIES:
                        raise
                    log.info("meko %s transient (%s), retry %d", tool, exc, attempt + 1)
                    await asyncio.sleep(self.BACKOFF_S * 2**attempt)
            out = model.model_validate(raw)
            quality = getattr(out, "match_quality", None)
            ok = True
            self.meter.record(self.identity, tool)
            return out
        finally:
            self.logger(
                CallRecord(
                    call_id=uuid.uuid4().hex,
                    run_id=self.run_id,
                    identity=self.identity,
                    tool=tool,
                    datapack=_datapack_of(args),
                    latency_ms=int((time.perf_counter() - t0) * 1000),
                    match_quality=quality,
                    ok=ok,
                )
            )

    async def ping(self) -> bool:
        """True if Meko answers an MCP handshake + tools/list with this identity (not logged)."""
        from mcp import ClientSession
        from mcp.client.streamable_http import streamable_http_client
        from mcp.shared._httpx_utils import create_mcp_http_client

        headers = {"Authorization": f"Bearer {self.api_key}"} if self.api_key else None
        try:
            async with (
                create_mcp_http_client(headers=headers) as http,
                streamable_http_client(self.url, http_client=http) as (read, write),
                ClientSession(read, write) as session,
            ):
                await session.initialize()
                await session.list_tools()
            return True
        except Exception:  # noqa: BLE001
            return False

    # ---- setup: datapacks + knowledge base ----------------------------------
    async def datapack_create(self, name: str, description: str = "") -> Datapack:
        return await self._request("datapack_create", {"name": name, "description": description}, Datapack)

    async def datapack_update(self, datapack: str, description: str | None = None) -> Datapack:
        return await self._request(
            "datapack_update", {"datapack": datapack, "description": description}, Datapack
        )

    async def knowledgebase_upload_document(self, datapack: str, filename: str, content: str) -> Document:
        return await self._request(
            "knowledgebase_upload_document",
            {"datapack": datapack, "filename": filename, "content": content},
            Document,
        )

    async def knowledgebase_document_status(self, datapack: str, document_id: str) -> Document:
        return await self._request(
            "knowledgebase_document_status", {"datapack": datapack, "document_id": document_id}, Document
        )

    # ---- retrieval ------------------------------------------------------------
    async def context_search(
        self,
        query: str,
        datapacks: list[str],
        *,
        force_source: Literal["auto", "memory", "knowledge"] = "auto",
        limit: int = 5,
    ) -> ContextSearchResult:
        """Hybrid search over memories + KB; the only search that feeds self-learning (spec §6)."""
        return await self._request(
            "context_search",
            {"query": query, "datapacks": datapacks, "force_source": force_source, "limit": limit},
            ContextSearchResult,
        )

    # ---- memory ---------------------------------------------------------------
    async def memory_add(
        self, datapack: str, text: str, *, metadata: dict[str, Any] | None = None, agent_id: str | None = None
    ) -> Memory:
        return await self._request(
            "memory_add",
            {"datapack": datapack, "text": text, "metadata": metadata or {}, "agent_id": agent_id},
            Memory,
        )

    async def memory_search(self, datapack: str, query: str, *, limit: int = 5) -> MemorySearchResult:
        return await self._request(
            "memory_search", {"datapack": datapack, "query": query, "limit": limit}, MemorySearchResult
        )

    async def memory_update(
        self, memory_id: str, *, text: str | None = None, metadata: dict[str, Any] | None = None
    ) -> Memory:
        return await self._request(
            "memory_update", {"memory_id": memory_id, "text": text, "metadata": metadata}, Memory
        )

    async def memory_promote(self, memory_id: str) -> Memory:
        """Owner only: makes a private draft visible to every datapack member."""
        return await self._request("memory_promote", {"memory_id": memory_id}, Memory)

    async def memory_delete_by_id(self, memory_id: str) -> Deleted:
        return await self._request("memory_delete_by_id", {"memory_id": memory_id}, Deleted)

    async def memory_get_by_id(self, memory_id: str) -> Memory:
        return await self._request("memory_get_by_id", {"memory_id": memory_id}, Memory)

    # ---- conversations, tokens, artifacts -------------------------------------
    async def conversation_create(
        self, datapack: str, title: str, *, metadata: dict[str, Any] | None = None
    ) -> Conversation:
        return await self._request(
            "conversation_create",
            {"datapack": datapack, "title": title, "metadata": metadata or {}},
            Conversation,
        )

    async def conversation_add_message(
        self,
        conversation_id: str,
        role: str,
        content: str,
        *,
        reasoning: str | None = None,
        plan: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> Message:
        return await self._request(
            "conversation_add_message",
            {
                "conversation_id": conversation_id,
                "role": role,
                "content": content,
                "reasoning": reasoning,
                "plan": plan,
                "metadata": metadata or {},
            },
            Message,
        )

    async def conversation_get(self, conversation_id: str) -> Conversation:
        return await self._request("conversation_get", {"conversation_id": conversation_id}, Conversation)

    async def track_token_usage(
        self,
        model: str,
        input_tokens: int,
        output_tokens: int,
        *,
        conversation_id: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> TokenUsage:
        return await self._request(
            "track_token_usage",
            {
                "model": model,
                "input_tokens": input_tokens,
                "output_tokens": output_tokens,
                "conversation_id": conversation_id,
                "metadata": metadata or {},
            },
            TokenUsage,
        )

    async def artifact_put(
        self,
        datapack: str,
        name: str,
        content: str,
        *,
        content_type: str = "application/json",
        metadata: dict[str, Any] | None = None,
    ) -> ArtifactRef:
        return await self._request(
            "artifact_put",
            {
                "datapack": datapack,
                "name": name,
                "content": content,
                "content_type": content_type,
                "metadata": metadata or {},
            },
            ArtifactRef,
        )

    async def artifact_get(self, hash: str) -> Artifact:
        return await self._request("artifact_get", {"hash": hash}, Artifact)

    # ---- self-learning ----------------------------------------------------------
    async def selflearning_status(self, datapack: str, *, last: int = 1) -> SelfLearningStatus:
        return await self._request(
            "selflearning_status", {"datapack": datapack, "last": last}, SelfLearningStatus
        )

    async def selflearning_shortfalls(
        self, datapack: str, *, threshold: float = 0.50, limit: int = 20
    ) -> QueryLog:
        """Weak context_searches (best score < threshold)."""
        return await self._request(
            "selflearning_shortfalls",
            {"datapack": datapack, "threshold": threshold, "limit": limit},
            QueryLog,
        )

    async def selflearning_query_log(self, datapack: str, *, limit: int = 50) -> QueryLog:
        return await self._request("selflearning_query_log", {"datapack": datapack, "limit": limit}, QueryLog)

    async def selflearning_verify(self, log_id: str) -> VerifyResult:
        """Replay a logged query; ~10 replays/min/datapack/user on Cloud, so callers batch with a sleep."""
        return await self._request("selflearning_verify", {"log_id": log_id}, VerifyResult)
