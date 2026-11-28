"""In-memory, deterministic Meko for tests. Same public API as MekoClient (it subclasses it and replaces
only `_call`), so logging, quota metering and response validation are exercised too.

Modelled behaviour (spec §6):
- datapack roles: the creator is owner; other identities are contributors (override with `set_role`;
  role None = not a member, for the §15 si-patterns-draft fallback). The 4 standard datapacks exist up
  front with librarian=owner, field=contributor.
- visibility: an owner sees every memory in the datapack; a contributor sees its own + promoted ones.
  So a Librarian draft fingerprint is invisible to the field identity until memory_promote.
- context_search: keyword overlap (share of query tokens found in the text) over visible memories and
  KB passages (blank-line separated chunks); match_quality = best score. Every call is query-logged
  for selflearning_*; memory_search is not.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from typing import Any, Literal

from meko.client import CallLogger, MekoClient, MekoPermissionError, MekoToolError, MemoryCallLog
from meko.models import Identity, datapack
from meko.quota import QuotaMeter

Role = Literal["owner", "contributor"]
_TOKEN = re.compile(r"[a-z0-9_./:=-]+")
IDENTITIES: tuple[Identity, ...] = ("librarian", "field")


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


@dataclass
class _Mem:
    memory_id: str
    datapack: str
    text: str
    metadata: dict[str, Any]
    agent_id: str | None
    owner: Identity
    promoted: bool = False

    def dump(self) -> dict[str, Any]:
        return dict(self.__dict__)


@dataclass
class _Pack:
    name: str
    description: str
    roles: dict[Identity, Role | None]
    memories: dict[str, _Mem] = field(default_factory=dict)


@dataclass
class _LogEntry:
    log_id: str
    query: str
    datapacks: list[str]
    best_score: float | None
    identity: Identity
    force_source: str


class FakeMekoBackend:
    """The shared 'server': hand the same backend to a librarian and a field FakeMeko."""

    def __init__(self, standard_datapacks: bool = True) -> None:
        self.packs: dict[str, _Pack] = {}
        self.docs: dict[str, dict[str, Any]] = {}  # document_id -> {datapack, filename, chunks}
        self.conversations: dict[str, dict[str, Any]] = {}
        self.artifacts: dict[str, dict[str, Any]] = {}
        self.token_usage: list[dict[str, Any]] = []
        self.query_log: list[_LogEntry] = []
        self._n = 0
        if standard_datapacks:
            for kind in ("signals", "patterns", "playbooks", "ops"):
                self._create(datapack(kind), "", "librarian")

    def next_id(self, prefix: str) -> str:
        self._n += 1
        return f"{prefix}_{self._n:05d}"

    def _create(self, name: str, description: str, creator: Identity) -> _Pack:
        roles: dict[Identity, Role | None] = {
            i: ("owner" if i == creator else "contributor") for i in IDENTITIES
        }
        self.packs[name] = _Pack(name, description, roles)
        return self.packs[name]

    def set_role(self, identity: Identity, datapack_name: str, role: Role | None) -> None:
        self.packs[datapack_name].roles[identity] = role

    # -- helpers used by FakeMeko --
    def pack(self, name: str, who: Identity) -> _Pack:
        p = self.packs.get(name)
        if p is None:
            raise MekoToolError(f"datapack not found: {name}")
        if p.roles.get(who) is None:
            raise MekoPermissionError(f"{who} is not a member of {name}")
        return p

    def memory(self, memory_id: str, who: Identity) -> tuple[_Pack, _Mem]:
        for p in self.packs.values():
            m = p.memories.get(memory_id)
            if m is not None and self.visible(p, m, who):
                return p, m
        raise MekoToolError(f"memory not found: {memory_id}")

    @staticmethod
    def visible(p: _Pack, m: _Mem, who: Identity) -> bool:
        role = p.roles.get(who)
        return role == "owner" or (role == "contributor" and (m.owner == who or m.promoted))

    def search(
        self, query: str, datapacks: list[str], who: Identity, force_source: str, limit: int
    ) -> list[dict[str, Any]]:
        hits: list[dict[str, Any]] = []
        for name in datapacks:
            p = self.pack(name, who)
            if force_source in ("auto", "memory"):
                for m in p.memories.values():
                    if self.visible(p, m, who):
                        hits.append(
                            {
                                "id": m.memory_id,
                                "source": "memory",
                                "datapack": name,
                                "text": m.text,
                                "score": overlap(query, m.text),
                                "metadata": {**m.metadata, "promoted": m.promoted, "owner": m.owner},
                            }
                        )
            if force_source in ("auto", "knowledge"):
                for doc_id, d in self.docs.items():
                    if d["datapack"] != name:
                        continue
                    for i, chunk in enumerate(d["chunks"]):
                        hits.append(
                            {
                                "id": f"{doc_id}#{i}",
                                "source": "knowledge",
                                "datapack": name,
                                "text": chunk,
                                "score": overlap(query, chunk),
                                "metadata": {"filename": d["filename"]},
                            }
                        )
        hits = [h for h in hits if h["score"] > 0]
        hits.sort(key=lambda h: (-h["score"], h["id"]))
        return hits[:limit]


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

    async def _call(self, tool: str, args: dict[str, Any]) -> dict[str, Any]:
        handler = getattr(self, f"_t_{tool}", None)
        if handler is None:
            raise MekoToolError(f"unknown tool: {tool}")
        out: dict[str, Any] = handler(**args)
        return out

    # ---- tool handlers (args mirror MekoClient's wire args) ----
    def _t_datapack_create(self, name: str, description: str = "") -> dict[str, Any]:
        p = self.backend.packs.get(name) or self.backend._create(name, description, self.identity)
        return {"name": p.name, "description": p.description}

    def _t_datapack_update(self, datapack: str, description: str | None = None) -> dict[str, Any]:
        p = self.backend.pack(datapack, self.identity)
        if p.roles[self.identity] != "owner":
            raise MekoPermissionError(f"only the owner can update {datapack}")
        if description is not None:
            p.description = description
        return {"name": p.name, "description": p.description}

    def _t_knowledgebase_upload_document(self, datapack: str, filename: str, content: str) -> dict[str, Any]:
        self.backend.pack(datapack, self.identity)
        # Re-uploading a filename replaces it (the Librarian's playbook gap fills).
        for doc_id, d in list(self.backend.docs.items()):
            if d["datapack"] == datapack and d["filename"] == filename:
                del self.backend.docs[doc_id]
        doc_id = self.backend.next_id("doc")
        chunks = [c.strip() for c in re.split(r"\n\s*\n", content) if c.strip()]
        self.backend.docs[doc_id] = {"datapack": datapack, "filename": filename, "chunks": chunks}
        return {"document_id": doc_id, "datapack": datapack, "filename": filename, "status": "processing"}

    def _t_knowledgebase_document_status(self, datapack: str, document_id: str) -> dict[str, Any]:
        d = self.backend.docs.get(document_id)
        if d is None or d["datapack"] != datapack:
            raise MekoToolError(f"document not found: {document_id}")
        return {
            "document_id": document_id,
            "datapack": datapack,
            "filename": d["filename"],
            "status": "ready",
        }

    def _t_context_search(
        self, query: str, datapacks: list[str], force_source: str = "auto", limit: int = 5
    ) -> dict[str, Any]:
        hits = self.backend.search(query, datapacks, self.identity, force_source, limit)
        best = hits[0]["score"] if hits else None
        log_id = self.backend.next_id("qlog")
        self.backend.query_log.append(
            _LogEntry(log_id, query, list(datapacks), best, self.identity, force_source)
        )
        return {"query": query, "hits": hits, "match_quality": best, "log_id": log_id}

    def _t_memory_add(
        self, datapack: str, text: str, metadata: dict[str, Any], agent_id: str | None = None
    ) -> dict[str, Any]:
        p = self.backend.pack(datapack, self.identity)
        m = _Mem(self.backend.next_id("mem"), datapack, text, dict(metadata), agent_id, self.identity)
        p.memories[m.memory_id] = m
        return m.dump()

    def _t_memory_search(self, datapack: str, query: str, limit: int = 5) -> dict[str, Any]:
        p = self.backend.pack(datapack, self.identity)
        scored = [
            (overlap(query, m.text), m)
            for m in p.memories.values()
            if self.backend.visible(p, m, self.identity)
        ]
        scored = sorted((s for s in scored if s[0] > 0), key=lambda s: (-s[0], s[1].memory_id))[:limit]
        return {"memories": [m.dump() for _, m in scored], "scores": [s for s, _ in scored]}

    def _t_memory_update(
        self, memory_id: str, text: str | None = None, metadata: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        p, m = self.backend.memory(memory_id, self.identity)
        if m.owner != self.identity and p.roles[self.identity] != "owner":
            raise MekoPermissionError(f"cannot update {memory_id}")
        if text is not None:
            m.text = text
        if metadata is not None:
            m.metadata = {**m.metadata, **metadata}
        return m.dump()

    def _t_memory_promote(self, memory_id: str) -> dict[str, Any]:
        p, m = self.backend.memory(memory_id, self.identity)
        if p.roles[self.identity] != "owner":
            raise MekoPermissionError(f"only the owner of {p.name} can promote")
        m.promoted = True
        return m.dump()

    def _t_memory_delete_by_id(self, memory_id: str) -> dict[str, Any]:
        p, m = self.backend.memory(memory_id, self.identity)
        if m.owner != self.identity and p.roles[self.identity] != "owner":
            raise MekoPermissionError(f"cannot delete {memory_id}")
        del p.memories[memory_id]
        return {"memory_id": memory_id, "deleted": True}

    def _t_memory_get_by_id(self, memory_id: str) -> dict[str, Any]:
        return self.backend.memory(memory_id, self.identity)[1].dump()

    def _t_conversation_create(self, datapack: str, title: str, metadata: dict[str, Any]) -> dict[str, Any]:
        self.backend.pack(datapack, self.identity)
        cid = self.backend.next_id("conv")
        conv = {
            "conversation_id": cid,
            "datapack": datapack,
            "title": title,
            "metadata": dict(metadata),
            "messages": [],
            "owner": self.identity,
        }
        self.backend.conversations[cid] = conv
        return {k: v for k, v in conv.items() if k != "owner"}

    def _conv(self, conversation_id: str) -> dict[str, Any]:
        c = self.backend.conversations.get(conversation_id)
        if c is None or c["owner"] != self.identity:
            raise MekoToolError(f"conversation not found: {conversation_id}")
        return c

    def _t_conversation_add_message(
        self,
        conversation_id: str,
        role: str,
        content: str,
        metadata: dict[str, Any],
        reasoning: str | None = None,
        plan: str | None = None,
    ) -> dict[str, Any]:
        c = self._conv(conversation_id)
        msg = {
            "message_id": self.backend.next_id("msg"),
            "role": role,
            "content": content,
            "reasoning": reasoning,
            "plan": plan,
            "metadata": dict(metadata),
        }
        c["messages"].append(msg)
        return dict(msg)

    def _t_conversation_get(self, conversation_id: str) -> dict[str, Any]:
        c = self._conv(conversation_id)
        return {**{k: v for k, v in c.items() if k != "owner"}, "messages": [dict(m) for m in c["messages"]]}

    def _t_track_token_usage(
        self,
        model: str,
        input_tokens: int,
        output_tokens: int,
        metadata: dict[str, Any],
        conversation_id: str | None = None,
    ) -> dict[str, Any]:
        if conversation_id is not None:
            self._conv(conversation_id)
        rec = {
            "usage_id": self.backend.next_id("tok"),
            "model": model,
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "conversation_id": conversation_id,
            "metadata": dict(metadata),
        }
        self.backend.token_usage.append(rec)
        return dict(rec)

    def _t_artifact_put(
        self, datapack: str, name: str, content: str, content_type: str, metadata: dict[str, Any]
    ) -> dict[str, Any]:
        self.backend.pack(datapack, self.identity)
        h = hashlib.sha256(content.encode()).hexdigest()
        self.backend.artifacts[h] = {
            "hash": h,
            "name": name,
            "content": content,
            "content_type": content_type,
            "metadata": dict(metadata),
            "datapack": datapack,
        }
        return {"hash": h, "name": name}

    def _t_artifact_get(self, hash: str) -> dict[str, Any]:
        a = self.backend.artifacts.get(hash)
        if a is None:
            raise MekoToolError(f"artifact not found: {hash}")
        self.backend.pack(a["datapack"], self.identity)
        return dict(a)

    def _entries(self, datapack: str) -> list[_LogEntry]:
        self.backend.pack(datapack, self.identity)
        return [e for e in self.backend.query_log if datapack in e.datapacks and e.identity == self.identity]

    @staticmethod
    def _dump_entry(e: _LogEntry) -> dict[str, Any]:
        return {"log_id": e.log_id, "query": e.query, "datapacks": e.datapacks, "best_score": e.best_score}

    def _t_selflearning_status(self, datapack: str, last: int = 1) -> dict[str, Any]:
        weak = [e for e in self._entries(datapack) if (e.best_score or 0.0) < 0.50]
        todos = []
        if weak:
            todos.append(
                {
                    "kind": "add_context",
                    "datapack": datapack,
                    "detail": f"{len(weak)} searches scored below 0.50",
                    "count": len(weak),
                }
            )
        return {"todos": todos[:last] if last > 0 else todos}

    def _t_selflearning_shortfalls(
        self, datapack: str, threshold: float = 0.50, limit: int = 20
    ) -> dict[str, Any]:
        weak = [e for e in self._entries(datapack) if (e.best_score or 0.0) < threshold]
        return {"entries": [self._dump_entry(e) for e in weak[:limit]]}

    def _t_selflearning_query_log(self, datapack: str, limit: int = 50) -> dict[str, Any]:
        return {"entries": [self._dump_entry(e) for e in self._entries(datapack)[-limit:]]}

    def _t_selflearning_verify(self, log_id: str) -> dict[str, Any]:
        e = next(
            (e for e in self.backend.query_log if e.log_id == log_id and e.identity == self.identity), None
        )
        if e is None:
            raise MekoToolError(f"query log entry not found: {log_id}")
        hits = self.backend.search(e.query, e.datapacks, self.identity, e.force_source, 1)
        after = hits[0]["score"] if hits else None
        before_v, after_v = e.best_score or 0.0, after or 0.0
        verdict = "improved" if after_v > before_v else "worse" if after_v < before_v else "unchanged"
        return {
            "log_id": log_id,
            "query": e.query,
            "score_before": e.best_score,
            "score_after": after,
            "verdict": verdict,
        }
