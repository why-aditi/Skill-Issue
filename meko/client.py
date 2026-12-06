"""Thin typed client over Meko Cloud MCP (spec §6 call map). One async method per Meko tool, named after it.

Every call goes through `_request`: retries on transient errors, logs a `meko_calls` row, meters quota.
The wire transport is `_call(tool, args)` only (FakeMeko in meko/fake.py overrides just that, plus
`_post_upload` for the knowledge-base upload's storage POST), so both share the decoding below.

How the real API is bridged (verified against Meko Cloud, Nov 2026):

- Datapacks are addressed by UUID (`datapack_id`). Agents keep passing names (`meko.models.datapack`,
  which honours MEKO_DATAPACK_PREFIX); the client resolves name -> id with one `datapack_list` and
  caches it per client. A UUID is passed through unchanged.
- Nearly every tool requires `conversation_id` (it nests the Langfuse trace; it does not scope data).
  Each client lazily creates one *working conversation* with `conversation_create(session_id=...)`,
  which Meko de-duplicates, so every process of the same identity and run reuses the same conversation.
  It lives in the datapack the identity writes its own records to: si-ops for the librarian
  (Case Analyst / Librarian), si-signals for the field identity (signal agents are contributors there).
  Calls about a specific case conversation (add_message, get, track_token_usage) use that id.
  Only `datapack_list` runs before the working conversation exists; it uses a random hex id, which
  Meko accepts for lookups.
- Conversations are owned by (datapack, agent_id): conversation_get/add_message fail unless both match
  the create call. The client records them per conversation id; conversations it did not create in
  this process default to (si-ops, WORK_AGENT), which is what the Case Analyst creates.
- Tool results arrive as {"result": "<json text>"}, and tool errors usually arrive as a *successful*
  result with {"error": code, "detail": ...}. `_decode` unwraps both.
"""

from __future__ import annotations

import ast
import asyncio
import base64
import hashlib
import json
import logging
import mimetypes
import os
import re
import time
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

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
    MemoryPage,
    MemorySearchResult,
    MemoryUpdated,
    Message,
    MessageAdded,
    Promoted,
    QueryLog,
    QueryLogEntry,
    SearchHit,
    SelfLearningStatus,
    Todo,
    TokenUsage,
    VerifyResult,
    datapack,
)
from meko.quota import QuotaMeter, get_meter

log = logging.getLogger(__name__)

WORK_AGENT = "skill_issue"  # agent_id of every conversation this client creates
WORK_DATAPACK: dict[Identity, Literal["ops", "signals"]] = {"librarian": "ops", "field": "signals"}
KB_HEAD_BYTES = 3072
_UUID = re.compile(r"^[0-9a-fA-F]{8}-?[0-9a-fA-F]{4}-?[0-9a-fA-F]{4}-?[0-9a-fA-F]{4}-?[0-9a-fA-F]{12}$")
_FORCE_SOURCE = {"auto": "auto", "memory": "memory", "knowledge": "knowledge_base"}
_KB_STATUS = {"completed": "ready", "failed": "failed", "abandoned": "failed", "oversized": "failed"}
_VERDICT = {"improved": "improved", "worse": "worse", "no_change": "unchanged"}


class MekoError(RuntimeError):
    pass


class MekoTransientError(MekoError):
    """Network blip, timeout, 429 or 5xx: safe to retry."""


class MekoToolError(MekoError):
    """The tool ran and reported an error (bad args, not found, ...): not retried."""


class MekoPermissionError(MekoToolError):
    """Identity lacks the datapack role for this call (e.g. a contributor calling memory_promote)."""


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


# ---- response decoding ---------------------------------------------------------------------------
def _loads(text: str) -> Any:
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return text


def _decode(tool: str, raw: Any) -> Any:
    """Unwrap {"result": "<json>"} (possibly JSON-in-JSON) and raise on an error-shaped payload."""
    data = raw
    if isinstance(data, dict) and set(data) == {"result"} and isinstance(data["result"], str):
        data = _loads(data["result"])
    if isinstance(data, str):
        data = _loads(data)
    if isinstance(data, dict) and data.get("error"):
        _raise_for(tool, data)
    return data


def _raise_for(tool: str, data: dict[str, Any]) -> None:
    err = data["error"]
    if isinstance(err, dict):  # REST-style {"data": null, "error": {"code", "message"}}
        code, detail = str(err.get("code", "")), str(err.get("message", ""))
    else:
        code, detail = str(err), str(data.get("detail") or data.get("message") or "")
    status = data.get("status")
    msg = f"{tool}: {code}: {detail}".rstrip(": ")
    low = f"{code} {detail}".lower()
    if status == 429 or code.upper() in {"RATE_LIMITED", "PAT_RATE_LIMITED"} or "rate limit" in low:
        raise MekoTransientError(msg)
    if isinstance(status, int) and status >= 500:
        raise MekoTransientError(msg)
    if (
        status == 403
        or code.upper() in {"FORBIDDEN", "READ_ONLY_ACCESS", "INSUFFICIENT_SCOPE"}
        or "permission" in low
        or "forbidden" in low
    ):
        raise MekoPermissionError(msg)
    raise MekoToolError(msg)


def _as_dict(v: Any) -> dict[str, Any]:
    """Metadata arrives as a dict, a JSON string, or (conversation_get) a Python repr string."""
    if isinstance(v, dict):
        return v
    if isinstance(v, str) and v.strip():
        for parse in (json.loads, ast.literal_eval):
            try:
                out = parse(v)
            except (ValueError, SyntaxError):
                continue
            if isinstance(out, dict):
                return out
    return {}


def _text(v: Any) -> str:
    """conversation_get parses a JSON message output back into an object; re-serialise it."""
    if v is None:
        return ""
    return v if isinstance(v, str) else json.dumps(v)


def _conv_key(conversation_id: str) -> str:
    return conversation_id.replace("-", "").lower()


def _items(data: Any, *keys: str) -> list[dict[str, Any]]:
    if isinstance(data, list):
        return [x for x in data if isinstance(x, dict)]
    if isinstance(data, dict):
        for k in keys:
            if isinstance(data.get(k), list):
                return [x for x in data[k] if isinstance(x, dict)]
    return []


def _clamp(x: float) -> float:
    return round(max(0.0, min(1.0, x)), 4)


def _transient_mcp(err: Any) -> bool:
    """MCPError codes the streamable-HTTP client synthesises for transport trouble on an open session
    (HTTP 4xx/5xx without a JSON-RPC body, session expired, stream closed, read timeout)."""
    from mcp.types import CONNECTION_CLOSED, INTERNAL_ERROR, REQUEST_TIMEOUT

    codes = (CONNECTION_CLOSED, INTERNAL_ERROR, REQUEST_TIMEOUT)
    return err.code in codes or "Session terminated" in str(err)


class _Session:
    """One long-lived MCP session per client: a new session per call cost ~5.5 s against Meko Cloud,
    a reused one ~1.1 s per call (Nov 2026). The transport's anyio task group must be exited by the
    task that entered it, so an owner task holds it open; calls from any task share the session.
    Restarted after a transport failure (`reset`) or when a new event loop is running (asyncio.run)."""

    def __init__(self, url: str, headers: dict[str, str] | None, timeout_s: float) -> None:
        self.url, self.headers, self.timeout_s = url, headers, timeout_s
        self.session: Any = None
        self.task: asyncio.Task[None] | None = None
        self.loop: asyncio.AbstractEventLoop | None = None
        self.stop: asyncio.Event | None = None
        self.lock: asyncio.Lock | None = None

    async def get(self) -> Any:
        loop = asyncio.get_running_loop()
        if self.loop is not loop:  # first use, or a new asyncio.run: the old loop's task is gone
            self.loop, self.lock, self.task, self.session = loop, asyncio.Lock(), None, None
        assert self.lock is not None
        async with self.lock:
            if self.session is None or self.task is None or self.task.done():
                ready: asyncio.Future[Any] = loop.create_future()
                self.stop = asyncio.Event()
                self.task = loop.create_task(self._own(ready, self.stop))
                self.session = await ready
        return self.session

    async def _own(self, ready: asyncio.Future[Any], stop: asyncio.Event) -> None:
        import httpx2
        from mcp import ClientSession
        from mcp.client.streamable_http import streamable_http_client
        from mcp.shared._httpx_utils import create_mcp_http_client

        try:
            async with (
                create_mcp_http_client(headers=self.headers, timeout=httpx2.Timeout(self.timeout_s)) as http,
                streamable_http_client(self.url, http_client=http) as (read, write),
                ClientSession(read, write) as session,
            ):
                await session.initialize()
                ready.set_result(session)
                await stop.wait()
        except BaseException as exc:  # noqa: BLE001 - handed to the waiting caller, or the session just ends
            if not ready.done():
                if isinstance(exc, asyncio.CancelledError):
                    ready.cancel()
                else:
                    ready.set_exception(exc)
            elif isinstance(exc, asyncio.CancelledError):
                raise
            log.debug("meko session ended: %r", exc)

    def reset(self) -> None:
        """Drop the session; the next call opens a new one."""
        if self.stop is not None:
            self.stop.set()
        self.session = None

    async def close(self) -> None:
        task = self.task
        self.reset()
        if task is not None and not task.done() and self.loop is asyncio.get_running_loop():
            await task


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
        conversation_id: str | None = None,
        work_datapack: str | None = None,
    ) -> None:
        self.identity: Identity = identity
        self.url = url
        self.api_key = api_key
        self.logger: CallLogger = logger if logger is not None else db_call_logger
        self.meter = meter if meter is not None else get_meter()
        self.run_id = run_id  # set per benchmark run so meko_calls rows link to it
        self.timeout_s = timeout_s
        self.conversation_id = conversation_id  # working conversation; created lazily when None
        self.work_datapack = work_datapack  # its datapack; default datapack(WORK_DATAPACK[identity])
        self._bootstrap_conv = uuid.uuid4().hex
        self._dp_ids: dict[str, str] = {}  # datapack name -> id
        self._dp_names: dict[str, str] = {}  # id -> name
        self._convs: dict[str, tuple[str, str]] = {}  # conversation key -> (datapack name, agent_id)
        self._mem_dp: dict[str, str] = {}  # memory_id -> datapack name
        self._art_dp: dict[str, str] = {}  # content_hash -> datapack name
        self._log_dp: dict[str, str] = {}  # self-learning log_id -> datapack name
        headers = {"Authorization": f"Bearer {api_key}"} if api_key else None
        self._session = _Session(url, headers, timeout_s)

    async def aclose(self) -> None:
        """Close the MCP session now (otherwise it closes when its event loop shuts down)."""
        await self._session.close()

    @classmethod
    def from_env(cls, identity: Identity, **kw: Any) -> MekoClient:
        from dotenv import load_dotenv

        load_dotenv()
        key_var = "MEKO_LIBRARIAN_API_KEY" if identity == "librarian" else "MEKO_FIELD_API_KEY"
        return cls(
            identity, os.getenv("MEKO_URL", "http://localhost:7777/mcp"), os.getenv(key_var) or None, **kw
        )

    # ---- plumbing -----------------------------------------------------------
    async def _call(self, tool: str, args: dict[str, Any]) -> Any:
        """One MCP tools/call over the client's long-lived session; returns the raw structured content
        or parsed text. Any transport-level failure drops the session, so the retry reconnects."""
        import httpx2
        from mcp import MCPError

        try:
            session = await self._session.get()
            res = await session.call_tool(tool, args, read_timeout_seconds=self.timeout_s)
        except Exception as exc:
            # The MCP transport runs in an anyio task group, so errors arrive wrapped in ExceptionGroups.
            leaf: BaseException = exc
            while isinstance(leaf, BaseExceptionGroup) and leaf.exceptions:
                leaf = leaf.exceptions[0]
            if isinstance(leaf, MCPError) and not _transient_mcp(leaf):
                raise MekoToolError(f"{tool}: {leaf}") from exc  # a JSON-RPC error: the session is fine
            self._session.reset()
            if isinstance(leaf, httpx2.HTTPStatusError):
                code = leaf.response.status_code
                if code == 429 or code >= 500:
                    raise MekoTransientError(f"{tool}: HTTP {code}") from exc
                raise MekoToolError(f"{tool}: HTTP {code}") from exc
            if isinstance(leaf, MCPError | httpx2.TransportError | TimeoutError | OSError):
                raise MekoTransientError(f"{tool}: {leaf!r}") from exc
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
        return _loads(text) if text else {}

    async def _request(
        self,
        tool: str,
        args: dict[str, Any],
        *,
        dp: str | None = None,
        quality: Callable[[Any], float | None] | None = None,
    ) -> Any:
        args = {k: v for k, v in args.items() if v is not None}
        t0 = time.perf_counter()
        ok, q = False, None
        try:
            for attempt in range(self.RETRIES + 1):
                try:
                    out = _decode(tool, await self._call(tool, args))
                    break
                except MekoTransientError as exc:
                    if attempt == self.RETRIES:
                        raise
                    log.info("meko %s transient (%s), retry %d", tool, exc, attempt + 1)
                    await asyncio.sleep(self.BACKOFF_S * 2**attempt)
            q = quality(out) if quality else None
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
                    datapack=dp,
                    latency_ms=int((time.perf_counter() - t0) * 1000),
                    match_quality=q,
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

    # ---- ids: datapacks and the working conversation --------------------------
    def _remember_datapack(self, d: dict[str, Any]) -> Datapack:
        dp = Datapack.model_validate(
            {**d, "datapack_id": d["datapack_id"], "name": d.get("datapack_name") or d.get("name", "")}
        )
        self._dp_ids[dp.name] = dp.datapack_id
        self._dp_names[dp.datapack_id] = dp.name
        return dp

    async def datapack_list(self) -> list[Datapack]:
        data = await self._request("datapack_list", {"conversation_id": self._bootstrap_conv})
        return [self._remember_datapack(d) for d in _items(data, "datapacks", "items")]

    async def datapack_id(self, name: str) -> str:
        """Meko's datapack UUID for a datapack name (cached; one datapack_list on a miss)."""
        if _UUID.match(name):
            return name
        if name not in self._dp_ids:
            await self.datapack_list()
        if name not in self._dp_ids:
            raise MekoToolError(f"datapack not found (or not shared with {self.identity}): {name}")
        return self._dp_ids[name]

    def _dp_name(self, name_or_id: str) -> str:
        return self._dp_names.get(name_or_id, name_or_id)

    async def working_conversation(self) -> str:
        """The per-client conversation every call nests under (created once; Meko de-dups session_id)."""
        if self.conversation_id is None:
            conv = await self.conversation_create(
                self.work_datapack or datapack(WORK_DATAPACK[self.identity]),
                f"Skill Issue {self.identity} calls",
                metadata={"identity": self.identity, "run_id": self.run_id},
                session_id=f"skill-issue-{self.identity}-{self.run_id or 'default'}",
            )
            self.conversation_id = conv.conversation_id
        return self.conversation_id

    async def _ctx(self, dp: str | None, conversation_id: str | None = None) -> dict[str, Any]:
        """conversation_id + datapack_id for a call into datapack `dp` (a name or an id)."""
        out: dict[str, Any] = {"conversation_id": conversation_id or await self.working_conversation()}
        if dp is not None:
            out["datapack_id"] = await self.datapack_id(dp)
        return out

    # ---- setup: datapacks + knowledge base ----------------------------------
    async def datapack_create(self, name: str, description: str = "") -> Datapack:
        data = await self._request(
            "datapack_create", {"name": name, "conversation_id": self._bootstrap_conv}, dp=name
        )
        dp = self._remember_datapack({**data, "datapack_name": data.get("datapack_name") or name})
        if description:
            return await self.datapack_update(dp.datapack_id, description)
        return dp

    async def datapack_describe(self, datapack: str) -> Datapack:
        args = {"datapack_id": await self.datapack_id(datapack), "conversation_id": self._bootstrap_conv}
        return self._remember_datapack(await self._request("datapack_describe", args, dp=datapack))

    async def datapack_update(self, datapack: str, description: str | None = None) -> Datapack:
        args = {**await self._ctx(datapack), "description": description}
        await self._request("datapack_update", args, dp=self._dp_name(datapack))
        return await self.datapack_describe(datapack)

    async def knowledgebase_upload_document(
        self, datapack: str, filename: str, content: str | bytes, *, conversation_id: str | None = None
    ) -> Document:
        """Meko's two-step upload: the tool returns a presigned storage URL (or already_uploaded), then the
        bytes go to storage as multipart/form-data. Indexing is async: poll knowledgebase_document_status.
        Identical bytes are de-duplicated by Meko; a changed file under the same name is a NEW document
        (the old version stays until deleted; MCP cannot list documents by filename)."""
        body = content.encode("utf-8") if isinstance(content, str) else content
        args = {
            **await self._ctx(datapack, conversation_id),
            "filename": filename,
            "size": len(body),
            "content_hash": hashlib.sha256(body).hexdigest(),
            "content_head_base64": base64.b64encode(body[:KB_HEAD_BYTES]).decode(),
        }
        data = await self._request("knowledgebase_upload_document", args, dp=datapack)
        already = bool(data.get("already_uploaded"))
        if not already:
            await self._post_upload(str(data["url"]), dict(data.get("fields") or {}), filename, body)
        return Document(
            document_id=str(data["key"]),
            datapack=datapack,
            filename=filename,
            status="processing",
            state="indexing" if already else "awaiting_upload",
            already_uploaded=already,
        )

    async def _post_upload(self, url: str, fields: dict[str, str], filename: str, body: bytes) -> None:
        """POST the bytes to the presigned storage URL (no Meko API key: the URL carries the auth)."""
        import httpx

        ctype = mimetypes.guess_type(filename)[0] or "application/octet-stream"
        try:
            async with httpx.AsyncClient(timeout=self.timeout_s) as http:
                resp = await http.post(url, data=fields, files={"file": (filename, body, ctype)})
        except httpx.TransportError as exc:
            raise MekoTransientError(f"knowledge-base upload of {filename}: {exc!r}") from exc
        if resp.status_code >= 500:
            raise MekoTransientError(f"knowledge-base upload of {filename}: HTTP {resp.status_code}")
        if resp.status_code >= 300:
            raise MekoToolError(
                f"knowledge-base upload of {filename}: HTTP {resp.status_code} {resp.text[:200]}"
            )

    async def knowledgebase_document_status(self, datapack: str, document_id: str) -> Document:
        args = {**await self._ctx(datapack), "document_key": document_id}
        data = await self._request("knowledgebase_document_status", args, dp=datapack)
        state = str(data.get("state") or "")
        return Document(
            document_id=document_id,
            datapack=datapack,
            filename=str(data.get("filename") or ""),
            status=_KB_STATUS.get(state, "processing"),
            state=state,
            message=str(data.get("message") or ""),
        )

    async def knowledgebase_delete_document(self, datapack: str, document_id: str) -> dict[str, Any]:
        """`document_id` is the UUID from a knowledge search hit (SearchHit.document_id), not the key."""
        args = {**await self._ctx(datapack), "document_id": document_id}
        out: dict[str, Any] = await self._request("knowledgebase_delete_document", args, dp=datapack)
        return out

    # ---- retrieval ------------------------------------------------------------
    def _memory_hit(self, m: dict[str, Any], dp: str) -> SearchHit:
        raw = m.get("raw_similarity_score")
        score = raw if raw is not None else m.get("score") or 0.0
        return SearchHit(
            id=str(m["id"]),
            source="memory",
            datapack=dp,
            text=str(m.get("memory") or m.get("data") or ""),
            score=_clamp(float(score)),
            rank_score=m.get("score"),
            metadata={**_as_dict(m.get("metadata")), "promoted": False, "agent_id": m.get("agent_id")},
        )

    def _kb_hit(self, k: dict[str, Any], dp: str) -> SearchHit:
        dist = k.get("distance")
        score = 1.0 - float(dist) if dist is not None else float(k.get("rerank_score") or 0.0)
        meta = _as_dict(k.get("metadata_filters"))
        if meta.get("source") == "memory" and meta.get("memory_id"):  # a promoted memory
            return SearchHit(
                id=str(meta["memory_id"]),
                source="memory",
                datapack=dp,
                text=str(k.get("chunk_text") or ""),
                score=_clamp(score),
                rank_score=k.get("rerank_score"),
                document_id=k.get("document_id"),
                metadata={"promoted": True, "agent_id": meta.get("agent_id")},
            )
        return SearchHit(
            id=str(k.get("id")),
            source="knowledge",
            datapack=dp,
            text=str(k.get("chunk_text") or ""),
            score=_clamp(score),
            rank_score=k.get("rerank_score"),
            document_id=k.get("document_id"),
            metadata=meta,
        )

    def _hits(self, data: Any, dp: str) -> list[SearchHit]:
        buckets = data.get("results") if isinstance(data, dict) else None
        if not isinstance(buckets, dict):
            return []
        hits = [self._memory_hit(m, dp) for m in buckets.get("memory") or [] if isinstance(m, dict)]
        hits += [self._kb_hit(k, dp) for k in buckets.get("knowledge_base") or [] if isinstance(k, dict)]
        return hits  # the conversation bucket is not used by agents

    async def context_search(
        self,
        query: str,
        datapacks: list[str],
        *,
        force_source: Literal["auto", "memory", "knowledge"] = "auto",
        limit: int = 5,
        conversation_id: str | None = None,
    ) -> ContextSearchResult:
        """Hybrid search over memories + KB; the only search that feeds self-learning (spec §6).
        Meko searches one datapack per call, so this makes one call per datapack and merges by score."""
        hits: list[SearchHit] = []
        bands: dict[str, str] = {}
        for dp in datapacks:
            args = {
                **await self._ctx(dp, conversation_id),
                "query": query,
                "limit": limit,
                "force_source": _FORCE_SOURCE[force_source],
            }

            def best(data: Any, dp: str = dp) -> float | None:
                return max((h.score for h in self._hits(data, dp)), default=None)

            data = await self._request("context_search", args, dp=dp, quality=best)
            hits += self._hits(data, dp)
            if isinstance(data, dict) and isinstance(data.get("match_quality"), str):
                bands[dp] = data["match_quality"]
        # A knowledge hit's score is 1 - distance, so a passage at distance >= 1 scores 0: keep knowledge
        # hits anyway (ranked last) instead of dropping playbook text the search did return.
        hits = [h for h in hits if h.score > 0 or h.source == "knowledge"]
        hits.sort(key=lambda h: (-h.score, h.id))
        hits = hits[:limit]
        for h in hits:
            if h.source == "memory":
                self._mem_dp[h.id] = h.datapack
        return ContextSearchResult(
            query=query, hits=hits, match_quality=hits[0].score if hits else None, server_bands=bands
        )

    # ---- memory ---------------------------------------------------------------
    def _memory(self, m: dict[str, Any], dp: str, *, owner: Identity | None = None) -> Memory:
        mem = Memory(
            memory_id=str(m["id"]),
            datapack=dp,
            text=str(m.get("memory") or m.get("data") or ""),
            metadata=_as_dict(m.get("metadata")),
            agent_id=m.get("agent_id"),
            owner=owner,
            promoted=bool(m.get("promoted_to_kb_at")),
        )
        self._mem_dp[mem.memory_id] = dp
        return mem

    def _mem_pack(self, memory_id: str, datapack: str | None) -> str:
        """Datapack of a memory: explicit, else where this client last saw it, else si-patterns
        (memories addressed by id outside a search are Librarian fingerprints)."""
        return datapack or self._mem_dp.get(memory_id) or datapack_name("patterns")

    async def memory_add(
        self,
        datapack: str,
        text: str,
        *,
        metadata: dict[str, Any] | None = None,
        agent_id: str | None = None,
        conversation_id: str | None = None,
    ) -> Memory:
        """Stored verbatim (no dedupe). `metadata` is kept by Meko until the memory is promoted."""
        args = {
            **await self._ctx(datapack, conversation_id),
            "text": text,
            "metadata": json.dumps(metadata, default=str) if metadata else None,
            "agent_id": agent_id,
        }
        data = await self._request("memory_add", args, dp=datapack)
        rows = _items(data, "results")
        if not rows:
            raise MekoToolError(f"memory_add: no memory returned ({str(data)[:200]})")
        return self._memory(
            {"metadata": metadata or {}, "agent_id": agent_id, **rows[0], "memory": text},
            datapack,
            owner=self.identity,
        )

    async def memory_search(self, datapack: str, query: str, *, limit: int = 5) -> MemorySearchResult:
        """The caller's own private memories (Meko applies a min-score floor; promoted ones are not
        returned, observed Nov 2026). Not query-logged for self-learning."""
        args = {**await self._ctx(datapack), "query": query, "limit": limit}
        rows = _items(await self._request("memory_search", args, dp=datapack), "results")
        return MemorySearchResult(
            memories=[self._memory(r, datapack, owner=self.identity) for r in rows],
            scores=[float(r.get("score") or 0.0) for r in rows],
        )

    async def memory_get_all(
        self, datapack: str, *, promoted: bool = False, page: int = 1, page_size: int = 20
    ) -> MemoryPage:
        """One page, newest first. promoted=True pages through the datapack's promoted memories."""
        args = {**await self._ctx(datapack), "promoted": promoted, "page": page, "page_size": page_size}
        data = await self._request("memory_get_all", args, dp=datapack)
        rows = _items(data, "promoted_memories" if promoted else "memories")
        return MemoryPage(
            memories=[self._memory({**r, "promoted_to_kb_at": promoted or None}, datapack) for r in rows],
            total=int(data.get("total") or 0),
            page=int(data.get("page") or page),
            total_pages=int(data.get("total_pages") or 1),
        )

    async def memory_get_by_id(self, memory_id: str, *, datapack: str | None = None) -> Memory:
        """Private memories only: a promoted memory is no longer found by id."""
        dp = self._mem_pack(memory_id, datapack)
        args = {**await self._ctx(dp), "memory_id": memory_id}
        return self._memory(await self._request("memory_get_by_id", args, dp=dp), dp)

    async def memory_update(self, memory_id: str, text: str, *, datapack: str | None = None) -> MemoryUpdated:
        """Replaces the text only: Meko keeps the memory's original metadata and has no way to change it.
        Fails with memory_is_promoted once promoted."""
        dp = self._mem_pack(memory_id, datapack)
        args = {**await self._ctx(dp), "memory_id": memory_id, "text": text}
        await self._request("memory_update", args, dp=dp)
        return MemoryUpdated(memory_id=memory_id, text=text)

    async def memory_promote(
        self, memory_id: str | Sequence[str], *, datapack: str | None = None
    ) -> Promoted:
        """Owner/maintainer only. One-way: the memory moves into the datapack's shared knowledge (searched
        as a knowledge-base chunk; its metadata is dropped) and leaves the private store, so it can no
        longer be fetched, updated or deleted through MCP (Cloud UI Learnings tab only)."""
        ids = [memory_id] if isinstance(memory_id, str) else list(memory_id)
        dp = self._mem_pack(ids[0], datapack)
        args = {**await self._ctx(dp), "memory_ids": ids}
        data = await self._request("memory_promote", args, dp=dp)
        missing = [str(x) for x in data.get("not_found_ids") or []]
        if missing:
            raise MekoToolError(f"memory_promote: memory not found: {', '.join(missing)}")
        done = [str(x) for x in [*(data.get("inserted_ids") or []), *(data.get("updated_ids") or [])]]
        return Promoted(promoted_ids=done or ids, not_found_ids=missing)

    async def memory_delete_by_id(self, memory_id: str, *, datapack: str | None = None) -> Deleted:
        dp = self._mem_pack(memory_id, datapack)
        args = {**await self._ctx(dp), "memory_id": memory_id}
        await self._request("memory_delete_by_id", args, dp=dp)
        self._mem_dp.pop(memory_id, None)
        return Deleted(memory_id=memory_id)

    # ---- conversations, tokens, artifacts -------------------------------------
    def _conv_of(self, conversation_id: str) -> tuple[str, str]:
        return self._convs.get(_conv_key(conversation_id), (datapack_name("ops"), WORK_AGENT))

    async def conversation_create(
        self,
        datapack: str,
        title: str,
        *,
        metadata: dict[str, Any] | None = None,
        agent_id: str = WORK_AGENT,
        session_id: str | None = None,
    ) -> Conversation:
        args = {
            "datapack_id": await self.datapack_id(datapack),
            "title": title,
            "agent_id": agent_id,
            "metadata": json.dumps(metadata, default=str) if metadata else None,
            "session_id": session_id,
            "run_id": self.run_id,
        }
        data = await self._request("conversation_create", args, dp=datapack)
        cid = str(data["id"])
        self._convs[_conv_key(cid)] = (datapack, agent_id)
        return Conversation(
            conversation_id=cid,
            datapack=datapack,
            agent_id=agent_id,
            title=str(data.get("title") or title),
            metadata=_as_dict(data.get("metadata")),
        )

    async def conversation_add_message(
        self,
        conversation_id: str,
        input: str,
        output: str,
        *,
        reasoning: str | None = None,
        plan: str | Sequence[str] | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> MessageAdded:
        """One turn (Meko counts each against the conversation-turn quota). Written in the background:
        conversation_get may lag a moment behind."""
        dp, agent = self._conv_of(conversation_id)
        args = {
            "conversation_id": conversation_id,
            "datapack_id": await self.datapack_id(dp),
            "agent_id": agent,
            "input": input,
            "output": output,
            "reasoning": reasoning,
            "plan": [plan] if isinstance(plan, str) else list(plan) if plan is not None else None,
            "metadata": json.dumps(metadata, default=str) if metadata else None,
        }
        data = await self._request("conversation_add_message", args, dp=dp)
        return MessageAdded(
            message_id=str(data.get("message_id") or ""),
            conversation_id=str(data.get("conversation_id") or conversation_id),
            status=str(data.get("status") or "accepted"),
        )

    async def conversation_get(self, conversation_id: str, *, limit: int = 100) -> Conversation:
        dp, agent = self._conv_of(conversation_id)
        args = {
            "conversation_id": conversation_id,
            "datapack_id": await self.datapack_id(dp),
            "agent_id": agent,
            "include_messages": True,
            "limit": limit,
        }
        data = await self._request("conversation_get", args, dp=dp)
        msgs = [
            Message(
                message_id=str(m.get("message_id") or ""),
                input=_text(m.get("input")),
                output=_text(m.get("output")),
                reasoning=m.get("reasoning"),
                plan=[m["plan"]] if isinstance(m.get("plan"), str) else list(m.get("plan") or []),
                metadata=_as_dict(m.get("metadata")),
            )
            for m in _items(data, "messages")
        ]
        return Conversation(
            conversation_id=str(data.get("id") or conversation_id),
            datapack=dp,
            agent_id=data.get("agent_id") or agent,
            title=str(data.get("title") or ""),
            metadata=_as_dict(data.get("metadata")),
            messages=msgs,
            message_count=int(data.get("message_count") or len(msgs)),
        )

    async def conversation_delete(self, conversation_id: str) -> None:
        dp, agent = self._conv_of(conversation_id)
        args = {
            "conversation_id": conversation_id,
            "datapack_id": await self.datapack_id(dp),
            "agent_id": agent,
        }
        await self._request("conversation_delete", args, dp=dp)
        self._convs.pop(_conv_key(conversation_id), None)
        if self.conversation_id and _conv_key(self.conversation_id) == _conv_key(conversation_id):
            self.conversation_id = None

    async def track_token_usage(
        self,
        model: str,
        input_tokens: int,
        output_tokens: int,
        *,
        conversation_id: str | None = None,
        name: str = "LLM Response",
    ) -> TokenUsage:
        """One generation row under the conversation's trace. Meko has no metadata field here: put the
        agent in `name`, and the case/run in the conversation."""
        cid = conversation_id or await self.working_conversation()
        dp, _ = self._conv_of(cid)
        args = {
            "conversation_id": cid,
            "datapack_id": await self.datapack_id(dp),
            "name": name,
            "model": model or None,
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "total_tokens": input_tokens + output_tokens,
        }
        data = await self._request("track_token_usage", args, dp=dp)
        return TokenUsage(
            recorded=bool(data.get("recorded", True)),
            name=name,
            model=model,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
        )

    async def artifact_put(
        self,
        datapack: str,
        name: str,
        content: str | bytes,
        *,
        content_type: str = "application/json",
        conversation_id: str | None = None,
    ) -> ArtifactRef:
        """Content-addressed (sha256) and idempotent; <= 5 MB. Meko stores no metadata on artifacts."""
        body = content.encode("utf-8") if isinstance(content, str) else content
        args = {
            **await self._ctx(datapack, conversation_id),
            "filename": name,
            "content_base64": base64.b64encode(body).decode(),
            "content_type": content_type,
        }
        data = await self._request("artifact_put", args, dp=datapack)
        ref = ArtifactRef(
            hash=str(data["content_hash"]),
            name=str(data.get("filename") or name),
            artifact_id=data.get("artifact_id"),
            size_bytes=data.get("size_bytes"),
        )
        self._art_dp[ref.hash] = datapack
        return ref

    async def artifact_get(self, hash: str, *, datapack: str | None = None) -> Artifact:
        """Artifacts are per datapack; default: where this client stored it, else si-ops (case files)."""
        dp = datapack or self._art_dp.get(hash) or datapack_name("ops")
        args = {**await self._ctx(dp), "content_hash": hash}
        data = await self._request("artifact_get", args, dp=dp)
        b64 = data.get("content_base64") or data.get("content_base64_large")
        if b64:
            body = base64.b64decode(b64)
        elif data.get("local_path"):  # >= 1 MB: Meko writes it to a local file
            body = Path(str(data["local_path"])).read_bytes()
        else:
            raise MekoToolError(f"artifact_get: no content for {hash}")
        return Artifact(
            hash=str(data.get("content_hash") or hash),
            name=str(data.get("filename") or ""),
            content=body.decode("utf-8", errors="replace"),
            content_type=str(data.get("content_type") or "application/octet-stream"),
        )

    # ---- self-learning (owner / maintainer only) -----------------------------------
    @staticmethod
    def _window(last: int | str | None) -> str | None:
        return f"{last}d" if isinstance(last, int) else last

    def _entry(self, r: dict[str, Any], dp: str) -> QueryLogEntry:
        log_id = str(r.get("log_id") or r.get("id"))
        self._log_dp[log_id] = dp
        return QueryLogEntry(
            log_id=log_id,
            query=str(r.get("query") or ""),
            datapacks=[dp],
            best_score=r.get("best_score"),
            band=r.get("band"),
            reason=r.get("reason"),
            state=r.get("state"),
            count=int(r.get("count") or 1),
        )

    async def selflearning_status(
        self, datapack: str, *, last: int | str | None = None
    ) -> SelfLearningStatus:
        """`last`: window in days (int) or "Nd"; default Meko's 14 days."""
        args = {**await self._ctx(datapack), "last": self._window(last)}
        data = await self._request("selflearning_status", args, dp=datapack)
        todos = [
            Todo(
                kind=str(t.get("id")),
                datapack=datapack,
                detail=str(t.get("title") or ""),
                count=int(t.get("searches") or 0),
                state=str(t.get("state") or ""),
                examples=list(t.get("examples") or []),
            )
            for t in _items(data, "todos")
        ]
        return SelfLearningStatus(
            todos=todos,
            open_fixes=list(data.get("open_fixes") or []),
            quality=dict(data.get("quality") or {}),
        )

    async def selflearning_shortfalls(
        self,
        datapack: str,
        *,
        todo_id: str = "add_context",
        threshold: float | None = None,
        last: int | str | None = None,
        max_pages: int = 5,
    ) -> QueryLog:
        """Distinct searches behind one to-do (10 a page). `threshold` keeps only best_score < threshold
        (None scores count as 0)."""
        entries: list[QueryLogEntry] = []
        for page in range(1, max_pages + 1):
            args = {**await self._ctx(datapack), "todo_id": todo_id, "page": page, "last": self._window(last)}
            data = await self._request("selflearning_shortfalls", args, dp=datapack)
            entries += [self._entry(r, datapack) for r in _items(data, "searches")]
            if not data.get("has_more"):
                break
        if threshold is not None:
            entries = [e for e in entries if (e.best_score or 0.0) < threshold]
        return QueryLog(entries=entries)

    async def selflearning_query_log(
        self, datapack: str, *, limit: int = 50, band: str = "all", last: int | str | None = None
    ) -> QueryLog:
        """Newest first, 10 a page, up to `limit` rows. Meko's default band is only "low"; here "all"."""
        entries: list[QueryLogEntry] = []
        page = 1
        while len(entries) < limit:
            args = {**await self._ctx(datapack), "band": band, "page": page, "last": self._window(last)}
            data = await self._request("selflearning_query_log", args, dp=datapack)
            entries += [self._entry(r, datapack) for r in _items(data, "rows")]
            if not data.get("has_more"):
                break
            page += 1
        return QueryLog(entries=entries[:limit])

    async def selflearning_verify(
        self, log_id: str, *, datapack: str | None = None, test_prompt_id: str | None = None
    ) -> VerifyResult:
        """Replay a logged search (saved as a test prompt; max 50 per datapack) and compare. ~10 replays
        /min/datapack/user on Cloud, so callers pace them."""
        dp = datapack or self._log_dp.get(log_id) or datapack_name("playbooks")
        args = {
            **await self._ctx(dp),
            "log_id": None if test_prompt_id else log_id,
            "test_prompt_id": test_prompt_id,
        }
        data = await self._request("selflearning_verify", args, dp=dp)
        before = (data.get("before") or {}).get("best_score")
        after = (data.get("after") or {}).get("best_score")
        outcome = str(data.get("outcome") or "")
        verdict = _VERDICT.get(outcome)
        if verdict is None:  # no_baseline: judge on the scores
            b, a = before or 0.0, after or 0.0
            verdict = "improved" if a > b else "worse" if a < b else "unchanged"
        return VerifyResult(
            log_id=log_id,
            query=str(data.get("query") or ""),
            score_before=before,
            score_after=after,
            verdict=verdict,
            outcome=outcome,
            test_prompt_id=data.get("test_prompt_id"),
            indexing=bool(data.get("indexing")),
        )


def datapack_name(kind: Literal["signals", "patterns", "playbooks", "ops"]) -> str:
    return datapack(kind)
