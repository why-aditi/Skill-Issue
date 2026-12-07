"""In-memory, deterministic Meko for tests. Same public API as MekoClient (it subclasses it and replaces
only the transport: `_call`, and `_post_upload` for the knowledge-base storage POST), so datapack-id
resolution, the working conversation, response decoding, logging, quota metering and model mapping
are all exercised.

It mirrors the REAL Meko Cloud MCP interface (tool args and response shapes observed Nov 2026):
- datapacks are addressed by UUID; `datapack_list` maps names to ids. conversation_id is required where
  Meko requires it (any well-formed hex id passes, as on Cloud; conversations must exist only for
  conversation_* calls, which also check datapack + agent_id like Cloud does).
- results are wrapped as {"result": "<json text>"}; tool errors come back as {"error", "detail"}
  payloads, not MCP errors. conversation_get returns conversation metadata as a Python-repr string and
  parses a JSON message output back into an object, exactly like Cloud.

Modelled behaviour (spec §6 + Meko docs):
- roles: the creator is owner; other identities are contributors (`set_role`; None = not a member).
  The 4 standard datapacks exist up front with librarian=owner, field=contributor.
- visibility: a contributor sees its own private memories (+ promoted knowledge). `owner_sees_private`
  (default True) lets the owner also see members' private memories. NOTE: Meko's docs say memory_search
  returns only the caller's own memories (others' are visible in the portal/REST list only), so on
  Cloud the owner does NOT see a contributor's private memories over MCP; pass False to model that.
- memory_promote (owner/maintainer only) MOVES the memory into the datapack's shared knowledge: it
  leaves the private store (get/search no longer find it; update/delete fail with memory_is_promoted)
  and is searched as a knowledge-base chunk with metadata_filters {source: memory, memory_id, agent_id};
  its original metadata is dropped.
- memory_update replaces the text only (metadata is immutable).
- context_search: one datapack per call; keyword overlap (share of query tokens in the text) over
  visible memories, KB chunks (blank-line separated) and promoted memories. The best score gives the
  band; every call is query-logged per datapack for selflearning_* with Meko's reasons (vague_prompt
  for < 4 words, nothing_matched, weak_match, partial_match). memory_search is not logged.
- knowledge base: upload returns a presigned-URL payload; the bytes arrive via `_post_upload`; status is
  then `completed`. Identical bytes -> already_uploaded. A changed file under the same filename is a
  second document (the old one stays), as on Cloud.
"""

from __future__ import annotations

import base64
import hashlib
import json
import re
from dataclasses import dataclass, field
from typing import Any, Literal

from meko.client import CallLogger, MekoClient, MekoToolError, MemoryCallLog
from meko.models import Identity, band, datapack
from meko.quota import QuotaMeter

Role = Literal["owner", "maintainer", "contributor", "viewer"]
_TOKEN = re.compile(r"[a-z0-9_./:=-]+")
IDENTITIES: tuple[Identity, ...] = ("librarian", "field")
USER_IDS: dict[Identity, str] = {
    "librarian": "11111111-1111-4111-8111-111111111111",
    "field": "22222222-2222-4222-8222-222222222222",
}
UPLOAD_URL = "https://fake-kb-uploads.s3.amazonaws.com"
_WRITE_ROLES = ("owner", "maintainer", "contributor")
_ADMIN_ROLES = ("owner", "maintainer")


def tokens(text: str) -> set[str]:
    """Lower-case word tokens; `key=value` also yields `key` and `value` so both forms match."""
    out: set[str] = set()
    for t in _TOKEN.findall(text.lower()):
        t = t.strip(".,:;-")
        if not t:
            continue
        out.add(t)
        if "=" in t:
            out.update(p for p in t.split("=") if p)
    return out


def overlap(query: str, text: str) -> float:
    q = tokens(query)
    return round(len(q & tokens(text)) / len(q), 4) if q else 0.0


class _ToolErr(Exception):
    """Raised inside a handler; returned to the client as an error payload, like Cloud does."""

    def __init__(self, error: str, detail: str, status: int | None = None, **extra: Any) -> None:
        super().__init__(detail)
        self.payload: dict[str, Any] = {"error": error, "detail": detail, **extra}
        if status is not None:
            self.payload["status"] = status


@dataclass
class _Mem:
    memory_id: str
    text: str
    metadata: dict[str, Any]
    agent_id: str | None
    owner: Identity
    conversation_id: str
    created_at: str

    def dump(self, datapack_id: str, score: float | None = None) -> dict[str, Any]:
        out: dict[str, Any] = {
            "id": self.memory_id,
            "memory": self.text,
            "hash": hashlib.md5(self.text.encode()).hexdigest(),  # noqa: S324 - mirrors Cloud's field
            "metadata": {**self.metadata, "meko_datapack_id": datapack_id},
            "score": score,
            "created_at": self.created_at,
            "updated_at": self.created_at,
            "user_id": USER_IDS[self.owner],
            "agent_id": self.agent_id,
            "run_id": self.conversation_id.replace("-", ""),
            "role": "user",
        }
        if score is not None:
            out["raw_similarity_score"] = score
        return out


@dataclass
class _Promoted:
    row_id: str
    memory: _Mem
    promoted_by: Identity


@dataclass
class _Pack:
    datapack_id: str
    name: str
    description: str
    roles: dict[Identity, Role | None]
    memories: dict[str, _Mem] = field(default_factory=dict)  # private store
    promoted: dict[str, _Promoted] = field(default_factory=dict)  # memory_id -> shared knowledge row


@dataclass
class _LogEntry:
    log_id: str
    query: str
    datapack_id: str
    best_score: float | None
    band: str
    reason: str | None
    identity: Identity
    force_source: str


def _todo_of(reason: str | None) -> str | None:
    if reason is None:
        return None
    return "clarify_prompts" if reason == "vague_prompt" else "add_context"


class FakeMekoBackend:
    """The shared 'server': hand the same backend to a librarian and a field FakeMeko."""

    def __init__(self, standard_datapacks: bool = True, *, owner_sees_private: bool = True) -> None:
        self.owner_sees_private = owner_sees_private
        self.packs: dict[str, _Pack] = {}  # datapack name -> pack (tools address packs by id)
        self.pack_ids: dict[str, _Pack] = {}  # datapack_id -> pack
        self.docs: dict[str, dict[str, Any]] = {}  # document uuid -> {datapack_id, key, filename, chunks}
        self.uploads: dict[str, dict[str, Any]] = {}  # document key -> pending/finished upload
        self.conversations: dict[str, dict[str, Any]] = {}  # 32-hex id -> conversation
        self.artifacts: dict[tuple[str, str], dict[str, Any]] = {}  # (datapack_id, hash) -> artifact
        self.token_usage: list[dict[str, Any]] = []
        self.query_log: list[_LogEntry] = []
        self.test_prompts: dict[str, str] = {}  # test_prompt_id -> log_id
        self.test_prompt_packs: dict[str, str] = {}  # test_prompt_id -> datapack_id
        self.test_prompt_limit = 50  # Cloud: saved test prompts per datapack
        self._n = 0
        if standard_datapacks:
            for kind in ("signals", "patterns", "playbooks", "ops"):
                self._create(datapack(kind), "", "librarian")

    def next_id(self) -> str:
        self._n += 1
        return f"{self._n:08x}-0000-4000-8000-{self._n:012x}"

    def ts(self) -> str:
        return f"2026-11-29T00:00:{self._n % 60:02d}.000000+00:00"

    def _create(self, name: str, description: str, creator: Identity) -> _Pack:
        roles: dict[Identity, Role | None] = {
            i: ("owner" if i == creator else "contributor") for i in IDENTITIES
        }
        p = _Pack(self.next_id(), name, description, roles)
        self.packs[name] = self.pack_ids[p.datapack_id] = p
        return p

    def set_role(self, identity: Identity, datapack_name: str, role: Role | None) -> None:
        self.packs[datapack_name].roles[identity] = role

    # -- helpers used by FakeMeko --
    def pack(self, datapack_id: str | None, who: Identity, need: tuple[str, ...] = ()) -> _Pack:
        if datapack_id is None:
            raise _ToolErr("datapack_id_required", "Pass datapack_id (no default datapack in the fake).")
        p = self.pack_ids.get(datapack_id)
        role = p.roles.get(who) if p is not None else None
        if p is None or role is None:
            raise _ToolErr("NOT_FOUND", f"datapack not found: {datapack_id}", 404)
        if need and role not in need:
            raise _ToolErr("FORBIDDEN", f"{who} ({role}) may not do this on {p.name}", 403)
        return p

    def visible(self, p: _Pack, m: _Mem, who: Identity) -> bool:
        role = p.roles.get(who)
        if role is None:
            return False
        return m.owner == who or (self.owner_sees_private and role in _ADMIN_ROLES)

    def memory_hits(self, p: _Pack, query: str, who: Identity) -> list[tuple[float, _Mem]]:
        scored = [(overlap(query, m.text), m) for m in p.memories.values() if self.visible(p, m, who)]
        return sorted((s for s in scored if s[0] > 0), key=lambda s: (-s[0], s[1].memory_id))

    def kb_hits(self, p: _Pack, query: str) -> list[tuple[float, dict[str, Any]]]:
        out: list[tuple[float, dict[str, Any]]] = []
        for doc_id, d in self.docs.items():
            if d["datapack_id"] != p.datapack_id:
                continue
            for i, chunk in enumerate(d["chunks"]):
                row = {
                    "id": f"{doc_id[:-4]}{i:04x}",
                    "chunk_text": chunk,
                    "document_id": doc_id,
                    "metadata_filters": {},
                }
                out.append((overlap(query, chunk), row))
        for pr in p.promoted.values():
            m = pr.memory
            row = {
                "id": pr.row_id,
                "chunk_text": m.text,
                "document_id": m.conversation_id,
                "metadata_filters": {"source": "memory", "agent_id": m.agent_id, "memory_id": m.memory_id},
            }
            out.append((overlap(query, m.text), row))
        out = [o for o in out if o[0] > 0]
        out.sort(key=lambda o: (-o[0], o[1]["id"]))
        return out

    def search(self, query: str, p: _Pack, who: Identity, force_source: str, limit: int) -> dict[str, Any]:
        mem = (
            [m.dump(p.datapack_id, s) for s, m in self.memory_hits(p, query, who)[:limit]]
            if force_source in ("auto", "memory")
            else None
        )
        kb = (
            [
                {**row, "distance": round(1 - s, 4), "rerank_score": s}
                for s, row in self.kb_hits(p, query)[:limit]
            ]
            if force_source in ("auto", "knowledge_base")
            else None
        )
        conv: dict[str, list[Any]] | None = (
            {"hits": [], "thread": []} if force_source in ("auto", "conversation") else None
        )
        return {"knowledge_base": kb, "memory": mem, "conversation": conv}


def _best(results: dict[str, Any]) -> float | None:
    scores = [m["raw_similarity_score"] for m in results.get("memory") or []]
    scores += [1 - k["distance"] for k in results.get("knowledge_base") or []]
    return round(max(scores), 4) if scores else None


def _reason(query: str, best: float | None, force_source: str) -> str | None:
    b = band(best)
    if b == "high":
        return None
    if len(query.split()) < 4:
        return "vague_prompt"
    if best is None:
        return "source_not_searched" if force_source != "auto" else "nothing_matched"
    return "weak_match" if b == "low" else "partial_match"


def _band_name(best: float | None) -> str:
    b = band(best)
    return "low" if b == "none" else b


class FakeMeko(MekoClient):
    def __init__(
        self,
        identity: Identity = "librarian",
        backend: FakeMekoBackend | None = None,
        *,
        logger: CallLogger | None = None,
        meter: QuotaMeter | None = None,
        run_id: str | None = None,
    ) -> None:
        super().__init__(
            identity,
            "fake://meko",
            None,
            logger=logger if logger is not None else MemoryCallLog(),
            meter=meter if meter is not None else QuotaMeter("cloud"),
            run_id=run_id,
        )
        self.backend = backend if backend is not None else FakeMekoBackend()

    @classmethod
    def pair(
        cls, backend: FakeMekoBackend | None = None, logger: CallLogger | None = None
    ) -> tuple[FakeMeko, FakeMeko]:
        """(librarian, field) clients over one backend, one logger and one quota meter."""
        b = backend if backend is not None else FakeMekoBackend()
        lg = logger if logger is not None else MemoryCallLog()
        meter = QuotaMeter("cloud")
        return cls("librarian", b, logger=lg, meter=meter), cls("field", b, logger=lg, meter=meter)

    async def ping(self) -> bool:
        return True

    async def _call(self, tool: str, args: dict[str, Any]) -> Any:
        handler = getattr(self, f"_t_{tool}", None)
        if handler is None:
            raise MekoToolError(f"Unknown tool: {tool}")
        try:
            out = handler(**args)
        except _ToolErr as exc:
            out = exc.payload
        except TypeError as exc:  # missing / unexpected argument: Cloud's pydantic validation error
            raise MekoToolError(f"{tool}: validation error: {exc}") from exc
        return {"result": json.dumps(out)}

    async def _post_upload(self, url: str, fields: dict[str, str], filename: str, body: bytes) -> None:
        up = self.backend.uploads.get(fields.get("key", ""))
        if url != UPLOAD_URL or up is None:
            raise MekoToolError("knowledge-base upload: HTTP 403 bad policy")
        if len(body) != up["size"] or hashlib.sha256(body).hexdigest() != up["content_hash"]:
            raise MekoToolError("knowledge-base upload: HTTP 400 size or checksum mismatch")
        doc_id = self.backend.next_id()
        text = body.decode("utf-8")
        chunks = [c.strip() for c in re.split(r"\n\s*\n", text) if c.strip()]
        self.backend.docs[doc_id] = {
            "datapack_id": up["datapack_id"],
            "key": fields["key"],
            "filename": filename,
            "chunks": chunks,
            "content_hash": up["content_hash"],
        }
        up["state"] = "completed"

    # ---- shared checks -------------------------------------------------------
    @staticmethod
    def _need_conv(conversation_id: str | None) -> None:
        if not conversation_id:
            raise _ToolErr(
                "conversation_id_required",
                "Pass conversation_id from the stored chat (conversation_create / add_message).",
            )
        try:
            int(conversation_id.replace("-", ""), 16)
        except ValueError as exc:
            raise MekoToolError(f"invalid literal for int() with base 16: {conversation_id!r}") from exc

    def _pack(
        self, datapack_id: str | None, conversation_id: str | None, need: tuple[str, ...] = ()
    ) -> _Pack:
        self._need_conv(conversation_id)
        return self.backend.pack(datapack_id, self.identity, need)

    def _find_mem(self, p: _Pack, memory_id: str, op: str | None = None) -> _Mem:
        m = p.memories.get(memory_id)
        if m is not None and self.backend.visible(p, m, self.identity):
            return m
        if memory_id in p.promoted and op is not None:
            raise _ToolErr(
                "memory_is_promoted",
                f"Memory {memory_id} was promoted to the datapack's shared knowledge base and evicted from "
                "the private memory store. Promoted memories are not yet mutable through MCP.",
                memory_id=memory_id,
                operation=op,
            )
        raise _ToolErr("not_found", f"No memory found with id {memory_id}.")

    # ---- datapacks -----------------------------------------------------------------
    def _dp_row(self, p: _Pack) -> dict[str, Any]:
        return {
            "datapack_id": p.datapack_id,
            "datapack_name": p.name,
            "description": p.description,
            "grant": p.roles[self.identity],
            "user_id": USER_IDS[self.identity],
        }

    def _t_datapack_list(
        self,
        conversation_id: str | None = None,
        datapack_id: str | None = None,
        query: str | None = None,
        limit: int | None = None,
    ) -> Any:
        self._need_conv(conversation_id)
        rows = [
            self._dp_row(p)
            for p in self.backend.packs.values()
            if p.roles.get(self.identity) is not None and (query is None or query.lower() in p.name.lower())
        ]
        return rows[:limit] if limit else rows

    def _t_datapack_create(
        self,
        name: str,
        conversation_id: str | None = None,
        datapack_id: str | None = None,
        folder_id: str | None = None,
    ) -> dict[str, Any]:
        p = self.backend._create(name, "", self.identity)
        return self._dp_row(p)

    def _t_datapack_describe(
        self, datapack_id: str | None = None, include_status: bool = False, conversation_id: str | None = None
    ) -> dict[str, Any]:
        p = self._pack(datapack_id, conversation_id)
        return {**self._dp_row(p), "memory_count": len(p.memories)}

    def _t_datapack_update(
        self,
        datapack_id: str,
        conversation_id: str | None = None,
        name: str | None = None,
        description: str | None = None,
        conversation_search_opt_out: bool | None = None,
    ) -> dict[str, Any]:
        p = self._pack(datapack_id, conversation_id, _ADMIN_ROLES)
        if name:
            self.backend.packs[name] = self.backend.packs.pop(p.name)
            p.name = name
        if description:
            p.description = description
        return {"message": "Datapack updated successfully"}

    # ---- knowledge base ---------------------------------------------------------------
    def _t_knowledgebase_upload_document(
        self,
        filename: str,
        size: int,
        content_hash: str,
        conversation_id: str,
        content_head_base64: str,
        datapack_id: str | None = None,
        agent_id: str | None = None,
    ) -> dict[str, Any]:
        p = self._pack(datapack_id, conversation_id, _ADMIN_ROLES)
        if size <= 0 or not re.fullmatch(r"[0-9a-f]{64}", content_hash):
            raise _ToolErr("VALIDATION_ERROR", "size must be > 0 and content_hash 64 hex chars", 400)
        base64.b64decode(content_head_base64, validate=True)
        key = f"{USER_IDS[self.identity]}/{p.datapack_id}/{content_hash}/{filename}"
        if any(
            d["datapack_id"] == p.datapack_id and d["content_hash"] == content_hash
            for d in self.backend.docs.values()
        ):
            return {"datapack_id": p.datapack_id, "url": "", "key": key, "already_uploaded": True}
        self.backend.uploads[key] = {
            "datapack_id": p.datapack_id,
            "size": size,
            "content_hash": content_hash,
            "filename": filename,
            "state": "awaiting_upload",
        }
        fields = {"key": key, "policy": "fake-policy", "x-amz-checksum-sha256": content_hash}
        return {
            "datapack_id": p.datapack_id,
            "url": UPLOAD_URL,
            "fields": fields,
            "key": key,
            "already_uploaded": False,
        }

    def _t_knowledgebase_document_status(
        self,
        document_key: str,
        conversation_id: str,
        datapack_id: str | None = None,
        agent_id: str | None = None,
    ) -> dict[str, Any]:
        p = self._pack(datapack_id, conversation_id)
        up = self.backend.uploads.get(document_key)
        doc = next((d for d in self.backend.docs.values() if d["key"] == document_key), None)
        if (up is None and doc is None) or (up or doc or {}).get("datapack_id") != p.datapack_id:
            raise _ToolErr("NOT_FOUND", f"no upload or document with key {document_key}", 404)
        state = "completed" if doc is not None else str((up or {})["state"])
        name = (doc or up or {})["filename"]
        return {"document_key": document_key, "filename": name, "state": state, "message": f"fake: {state}"}

    def _t_knowledgebase_delete_document(
        self, document_id: str, conversation_id: str, datapack_id: str | None = None
    ) -> dict[str, Any]:
        p = self._pack(datapack_id, conversation_id, _ADMIN_ROLES)
        d = self.backend.docs.get(document_id)
        if d is None or d["datapack_id"] != p.datapack_id:
            raise _ToolErr("NOT_FOUND", "document not found in this datapack", 404)
        del self.backend.docs[document_id]
        return {"chunks_deleted": len(d["chunks"]), "document_id": document_id, "s3_deleted": True}

    # ---- retrieval --------------------------------------------------------------------
    def _t_context_search(
        self,
        query: str,
        conversation_id: str,
        agent_id: str | None = None,
        datapack_id: str | None = None,
        limit: int = 10,
        force_source: str = "auto",
        prompt: str | None = None,
        verify: bool = False,
        conversation_hit_distance: float | None = None,
    ) -> dict[str, Any]:
        p = self._pack(datapack_id, conversation_id)
        results = self.backend.search(query, p, self.identity, force_source, limit)
        best = _best(results)
        self.backend.query_log.append(
            _LogEntry(
                self.backend.next_id(),
                query,
                p.datapack_id,
                best,
                _band_name(best),
                _reason(query, best, force_source),
                self.identity,
                force_source,
            )
        )
        return {"results": results, "match_quality": _band_name(best), "agent_hint": "fake"}

    # ---- memory -------------------------------------------------------------------------
    def _t_memory_add(
        self,
        text: str,
        conversation_id: str,
        agent_id: str | None = None,
        run_id: str | None = None,
        metadata: str | None = None,
        messages: str | None = None,
        datapack_id: str | None = None,
    ) -> dict[str, Any]:
        p = self._pack(datapack_id, conversation_id, _WRITE_ROLES)
        meta = json.loads(metadata) if metadata else {}
        m = _Mem(
            self.backend.next_id(), text, meta, agent_id, self.identity, conversation_id, self.backend.ts()
        )
        p.memories[m.memory_id] = m
        return {
            "results": [{"id": m.memory_id, "memory": text, "event": "ADD", "actor_id": None, "role": "user"}]
        }

    def _t_memory_search(
        self,
        query: str,
        conversation_id: str,
        agent_id: str | None = None,
        limit: int = 10,
        datapack_id: str | None = None,
        run_id: str | None = None,
    ) -> dict[str, Any]:
        p = self._pack(datapack_id, conversation_id)
        return {
            "results": [
                m.dump(p.datapack_id, s) for s, m in self.backend.memory_hits(p, query, self.identity)[:limit]
            ]
        }

    def _t_memory_get_all(
        self,
        conversation_id: str,
        agent_id: str | None = None,
        run_id: str | None = None,
        datapack_id: str | None = None,
        promoted: bool = False,
        page: int = 1,
        page_size: int = 20,
    ) -> dict[str, Any]:
        p = self._pack(datapack_id, conversation_id)
        rows: list[dict[str, Any]]
        if promoted:
            rows = [
                {
                    "id": pr.memory.memory_id,
                    "conversation_id": pr.memory.conversation_id,
                    "agent_id": pr.memory.agent_id,
                    "data": pr.memory.text,
                    "created_at": pr.memory.created_at,
                    "promoted_to_kb_at": self.backend.ts(),
                }
                for pr in p.promoted.values()
            ]
            key = "promoted_memories"
        else:
            rows = [
                {
                    "id": m.memory_id,
                    "data": m.text,
                    "agent_id": m.agent_id,
                    "conversation_id": m.conversation_id,
                    "user_id": USER_IDS[m.owner],
                    "created_at": m.created_at,
                    "is_mine": m.owner == self.identity,
                }
                for m in p.memories.values()
                if m.owner == self.identity  # "the current user's memories"
            ]
            key = "memories"
        rows.reverse()  # newest first
        pages = max(1, -(-len(rows) // page_size))
        return {
            key: rows[(page - 1) * page_size : page * page_size],
            "total": len(rows),
            "page": page,
            "page_size": page_size,
            "total_pages": pages,
        }

    def _t_memory_get_by_id(
        self,
        memory_id: str,
        conversation_id: str,
        agent_id: str | None = None,
        datapack_id: str | None = None,
    ) -> dict[str, Any]:
        p = self._pack(datapack_id, conversation_id)
        return self._find_mem(p, memory_id).dump(p.datapack_id)

    def _t_memory_update(
        self,
        memory_id: str,
        text: str,
        conversation_id: str,
        agent_id: str | None = None,
        datapack_id: str | None = None,
    ) -> dict[str, Any]:
        p = self._pack(datapack_id, conversation_id, _WRITE_ROLES)
        m = self._find_mem(p, memory_id, "update")
        if m.owner != self.identity and p.roles[self.identity] not in _ADMIN_ROLES:
            raise _ToolErr("FORBIDDEN", f"cannot update {memory_id}", 403)
        m.text = text
        return {"message": "Memory updated successfully!"}

    def _t_memory_promote(
        self,
        conversation_id: str,
        memory_ids: list[str],
        agent_id: str | None = None,
        datapack_id: str | None = None,
    ) -> dict[str, Any]:
        p = self._pack(datapack_id, conversation_id)
        if p.roles[self.identity] not in _ADMIN_ROLES:
            raise _ToolErr("FORBIDDEN", "Only datapack owners and maintainers may promote.", 403)
        inserted, not_found = [], []
        for mid in memory_ids:
            m = p.memories.get(mid)
            if m is None or not self.backend.visible(p, m, self.identity):
                not_found.append(mid)
                continue
            del p.memories[mid]
            p.promoted[mid] = _Promoted(self.backend.next_id(), m, self.identity)
            inserted.append(mid)
        return {"inserted_ids": inserted, "updated_ids": [], "not_found_ids": not_found}

    def _t_memory_delete_by_id(
        self,
        memory_id: str,
        conversation_id: str,
        agent_id: str | None = None,
        datapack_id: str | None = None,
    ) -> dict[str, Any]:
        p = self._pack(datapack_id, conversation_id)
        m = self._find_mem(p, memory_id, "deletion")
        if m.owner != self.identity and p.roles[self.identity] not in _ADMIN_ROLES:
            raise _ToolErr("FORBIDDEN", f"cannot delete {memory_id}", 403)
        del p.memories[memory_id]
        return {"message": "Memory deleted successfully!"}

    # ---- conversations ----------------------------------------------------------------
    def _conv(self, conversation_id: str, datapack_id: str | None, agent_id: str | None) -> dict[str, Any]:
        self._need_conv(conversation_id)
        c = self.backend.conversations.get(conversation_id.replace("-", "").lower())
        if c is None or c["datapack_id"] != datapack_id or c["owner"] != self.identity:
            raise _ToolErr("not_found", f"Conversation {conversation_id} not found.")
        if c["agent_id"] != (agent_id or "meko_agent"):
            raise _ToolErr(
                "agent_id_mismatch",
                f"Conversation {conversation_id} belongs to agent '{c['agent_id']}', "
                f"not '{agent_id or 'meko_agent'}'.",
            )
        return c

    def _t_conversation_create(
        self,
        agent_id: str | None = None,
        run_id: str | None = None,
        title: str | None = None,
        metadata: str | None = None,
        session_id: str = "",
        datapack_id: str | None = None,
    ) -> dict[str, Any]:
        p = self.backend.pack(datapack_id, self.identity, _WRITE_ROLES)
        cid = (
            hashlib.sha256(f"{USER_IDS[self.identity]}:{session_id}".encode()).hexdigest()[:32]
            if session_id
            else self.backend.next_id().replace("-", "")
        )
        conv = self.backend.conversations.get(cid)
        if conv is None:
            conv = {
                "id": cid,
                "datapack_id": p.datapack_id,
                "agent_id": agent_id or "meko_agent",
                "owner": self.identity,
                "messages": [],
                "metadata": {},
            }
            self.backend.conversations[cid] = conv
        conv.update(
            title=title, run_id=run_id, metadata=json.loads(metadata) if metadata else conv["metadata"]
        )
        return {
            "id": cid,
            "agent_id": conv["agent_id"],
            "user_id": USER_IDS[self.identity],
            "run_id": run_id,
            "title": title,
            "metadata": conv["metadata"],
            "created_at": self.backend.ts(),
        }

    def _t_conversation_add_message(
        self,
        conversation_id: str,
        input: str,
        output: str,
        agent_id: str | None = None,
        reasoning: str | None = None,
        metadata: str | None = None,
        seed: str | None = None,
        datapack_id: str | None = None,
        plan: list[str] | None = None,
    ) -> dict[str, Any]:
        c = self._conv(conversation_id, datapack_id, agent_id)
        mid = self.backend.next_id().replace("-", "")
        c["messages"].append(
            {
                "message_id": mid,
                "conversation_id": c["id"],
                "input": input,
                "output": output,
                "reasoning": reasoning,
                "plan": plan,
                "metadata": json.loads(metadata) if metadata else {},
                "created_at": self.backend.ts(),
            }
        )
        return {"status": "accepted", "message_id": mid, "conversation_id": c["id"]}

    def _t_conversation_get(
        self,
        conversation_id: str,
        agent_id: str | None = None,
        include_messages: bool = False,
        limit: int = 100,
        offset: int = 0,
        datapack_id: str | None = None,
    ) -> dict[str, Any]:
        c = self._conv(conversation_id, datapack_id, agent_id)
        out = {
            "id": c["id"],
            "agent_id": c["agent_id"],
            "user_id": USER_IDS[self.identity],
            "title": c["title"],
            "metadata": repr(c["metadata"]),
            "message_count": len(c["messages"]),
        }  # repr: as on Cloud
        if include_messages:
            msgs = []
            for m in c["messages"][offset : offset + limit]:
                try:  # Cloud hands a JSON output back as an object
                    output: Any = json.loads(m["output"])
                except (json.JSONDecodeError, TypeError):
                    output = m["output"]
                msgs.append({**m, "output": output})
            out["messages"] = msgs
        return out

    def _t_conversation_delete(
        self, conversation_id: str, agent_id: str | None = None, datapack_id: str | None = None
    ) -> dict[str, Any]:
        c = self._conv(conversation_id, datapack_id, agent_id)
        del self.backend.conversations[c["id"]]
        return {"status": "deleted", "conversation_id": c["id"]}

    def _t_track_token_usage(
        self,
        conversation_id: str,
        name: str,
        input_tokens: int | None = None,
        output_tokens: int | None = None,
        total_tokens: int | None = None,
        model: str | None = None,
        message_id: str | None = None,
        datapack_id: str | None = None,
    ) -> dict[str, Any]:
        self._need_conv(conversation_id)
        self.backend.pack(datapack_id, self.identity)
        self.backend.token_usage.append(
            {
                "conversation_id": conversation_id,
                "name": name,
                "model": model,
                "input_tokens": input_tokens,
                "output_tokens": output_tokens,
                "total_tokens": total_tokens,
                "datapack_id": datapack_id,
            }
        )
        return {"recorded": True}

    # ---- artifacts ------------------------------------------------------------------------
    def _t_artifact_put(
        self,
        filename: str,
        content_base64: str,
        content_type: str,
        conversation_id: str,
        datapack_id: str | None = None,
        agent_id: str | None = None,
    ) -> dict[str, Any]:
        p = self._pack(datapack_id, conversation_id, _WRITE_ROLES)
        body = base64.b64decode(content_base64)
        h = hashlib.sha256(body).hexdigest()
        a = self.backend.artifacts.get((p.datapack_id, h))
        if a is None:
            a = {
                "artifact_id": self.backend.next_id(),
                "content_hash": h,
                "filename": filename,
                "content_type": content_type,
                "size_bytes": len(body),
                "stored_in": "db",
            }
            self.backend.artifacts[(p.datapack_id, h)] = {**a, "content_base64": content_base64}
        return {k: v for k, v in a.items() if k != "content_base64"}

    def _t_artifact_get(
        self,
        content_hash: str,
        conversation_id: str,
        datapack_id: str | None = None,
        agent_id: str | None = None,
    ) -> dict[str, Any]:
        p = self._pack(datapack_id, conversation_id)
        a = self.backend.artifacts.get((p.datapack_id, content_hash))
        if a is None:
            raise _ToolErr("ARTIFACT_NOT_FOUND", "no artifact with that hash in this datapack")
        return dict(a)

    # ---- self-learning (owner / maintainer) -----------------------------------------------
    def _entries(self, p: _Pack) -> list[_LogEntry]:
        """The datapack's search log: every member's context_search on it (owner/maintainer view)."""
        return [e for e in self.backend.query_log if e.datapack_id == p.datapack_id]

    def _t_selflearning_status(
        self, datapack_id: str | None = None, last: str | None = None, conversation_id: str | None = None
    ) -> dict[str, Any]:
        p = self._pack(datapack_id, conversation_id, _ADMIN_ROLES)
        entries = self._entries(p)
        todos = []
        for tid, title in (
            ("add_context", "Add context"),
            ("clarify_prompts", "Make vague prompts specific"),
        ):
            mine = [e for e in entries if _todo_of(e.reason) == tid]
            todos.append(
                {
                    "id": tid,
                    "group": "improve",
                    "state": "todo" if mine else "done",
                    "title": title,
                    "searches": len(mine),
                    "points": 0,
                    "shortfall": [],
                    "examples": [{"log_id": e.log_id, "label": e.query, "count": 1} for e in mine[:3]],
                }
            )
        high = sum(e.band == "high" for e in entries)
        return {
            "datapack_id": p.datapack_id,
            "quality": {"searches": len(entries), "high": high},
            "todos": todos,
            "open_fixes": [t["id"] for t in todos if t["state"] == "todo"],
        }

    def _t_selflearning_shortfalls(
        self,
        todo_id: str,
        datapack_id: str | None = None,
        page: int = 1,
        last: str | None = None,
        conversation_id: str | None = None,
    ) -> dict[str, Any]:
        p = self._pack(datapack_id, conversation_id, _ADMIN_ROLES)
        by_query: dict[str, list[_LogEntry]] = {}
        for e in self._entries(p):
            if _todo_of(e.reason) == todo_id:
                by_query.setdefault(e.query, []).append(e)
        rows = [
            {
                "log_id": es[-1].log_id,
                "query": q,
                "count": len(es),
                "band": es[-1].band,
                "best_score": es[-1].best_score,
                "reason": es[-1].reason,
                "state": "open",
                "test_prompt_id": None,
                "latest_run": None,
            }
            for q, es in sorted(by_query.items(), key=lambda kv: -len(kv[1]))
        ]
        chunk = rows[(page - 1) * 10 : page * 10]
        return {
            "datapack_id": p.datapack_id,
            "todo": todo_id,
            "page": page,
            "total": len(rows),
            "has_more": page * 10 < len(rows),
            "searches": chunk,
        }

    def _t_selflearning_query_log(
        self,
        datapack_id: str | None = None,
        band: str = "low",
        reason: str | None = None,
        category: str | None = None,
        log_id: str | None = None,
        page: int = 1,
        last: str | None = None,
        conversation_id: str | None = None,
    ) -> dict[str, Any]:
        p = self._pack(datapack_id, conversation_id, _ADMIN_ROLES)
        bands = {"low", "mid", "high"} if band == "all" else set(band.split(","))
        entries = [
            e
            for e in reversed(self._entries(p))
            if e.band in bands and (reason is None or e.reason == reason)
        ]
        rows = [
            {
                "id": e.log_id,
                "query": e.query,
                "band": e.band,
                "best_score": e.best_score,
                "reason": e.reason,
                "todos": [t for t in [_todo_of(e.reason)] if t],
            }
            for e in entries
        ]
        return {
            "datapack_id": p.datapack_id,
            "band": band,
            "page": page,
            "total": len(rows),
            "has_more": page * 10 < len(rows),
            "rows": rows[(page - 1) * 10 : page * 10],
        }

    def _t_selflearning_verify(
        self,
        datapack_id: str | None = None,
        log_id: str | None = None,
        test_prompt_id: str | None = None,
        conversation_id: str | None = None,
    ) -> dict[str, Any]:
        p = self._pack(datapack_id, conversation_id, _ADMIN_ROLES)
        if test_prompt_id is not None:
            log_id = self.backend.test_prompts.get(test_prompt_id)
            if log_id is None:
                raise _ToolErr("not_found", f"no saved test prompt {test_prompt_id}")
        e = next((x for x in self._entries(p) if x.log_id == log_id), None)
        if e is None:
            raise _ToolErr("NOT_FOUND", f"no search {log_id} in this datapack", 404)
        tp = next((k for k, v in self.backend.test_prompts.items() if v == e.log_id), None)
        if tp is None:
            packs = self.backend.test_prompt_packs
            if sum(d == p.datapack_id for d in packs.values()) >= self.backend.test_prompt_limit:
                raise _ToolErr(
                    "LIMIT_REACHED", "this datapack has reached its limit of saved test prompts", 409
                )
            tp = self.backend.next_id()
            self.backend.test_prompts[tp] = e.log_id
            packs[tp] = p.datapack_id
        after = _best(self.backend.search(e.query, p, self.identity, e.force_source, 1))  # not logged
        b, a = e.best_score or 0.0, after or 0.0
        outcome = "improved" if a > b else "worse" if a < b else "no_change"
        return {
            "datapack_id": p.datapack_id,
            "test_prompt_id": tp,
            "query": e.query,
            "before": {"band": e.band, "best_score": e.best_score, "source": "baseline"},
            "after": {"run_no": 1, "band": _band_name(after), "best_score": after},
            "outcome": outcome,
            "nothing_added_since_last_run": False,
            "indexing": False,
        }
