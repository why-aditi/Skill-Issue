"""Typed Meko results (spec §6), normalised from the real Meko Cloud MCP responses by meko/client.py.

The server's raw shapes differ per tool (`id` vs `memory_id`, `memory` vs `data`, `state` vs
`status`, ...); the client maps them onto these models so agents/ reads one stable shape. Unknown
fields are kept (extra="allow") so a Meko minor version that adds fields does not break us.
"""

from __future__ import annotations

import os
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict

Identity = Literal["librarian", "field"]
Band = Literal["high", "mid", "low", "none"]
DatapackKind = Literal["signals", "patterns", "playbooks", "ops"]


def datapack(kind: DatapackKind) -> str:
    """Datapack name for this environment: si-* for demo, dev-* when MEKO_DATAPACK_PREFIX=dev (spec §2).
    Agents pass names; MekoClient resolves them to Meko's datapack UUIDs."""
    return f"{os.getenv('MEKO_DATAPACK_PREFIX', 'si')}-{kind}"


def band(match_quality: float | None) -> Band:
    """Match band (spec §7, and Meko's self-learning bands): High >= 0.75, Mid 0.50-0.75."""
    if match_quality is None or match_quality <= 0:
        return "none"
    return "high" if match_quality >= 0.75 else "mid" if match_quality >= 0.50 else "low"


class _M(BaseModel):
    model_config = ConfigDict(extra="allow")


class Datapack(_M):
    datapack_id: str
    name: str
    description: str = ""
    grant: str | None = None  # owner | maintainer | contributor | viewer


class Document(_M):
    """A knowledge-base upload. `document_id` is Meko's document *key* (user/datapack/sha256/filename):
    the only id the upload returns and what knowledgebase_document_status takes. The UUID that
    knowledgebase_delete_document needs only appears on search hits (SearchHit.document_id)."""

    document_id: str
    datapack: str
    filename: str = ""
    status: str = "processing"  # processing | ready | failed
    state: str = ""  # Meko's raw state: awaiting_upload | indexing | completed | failed | abandoned | ...
    already_uploaded: bool = False
    message: str = ""


class SearchHit(_M):
    """`score` is the sufficiency score Meko bands on (memory: raw_similarity_score; knowledge:
    1 - cosine distance), so band(score) agrees with Meko's self-learning `best_score`.
    `rank_score` is Meko's fused ranking score. Promoted memories live in the knowledge base on the
    server; they come back as source="memory", metadata["promoted"]=True (original metadata is lost)."""

    id: str  # memory_id, or the knowledge chunk id
    source: Literal["memory", "knowledge"]
    datapack: str
    text: str
    score: float
    rank_score: float | None = None
    document_id: str | None = None  # knowledge chunks
    metadata: dict[str, Any] = {}


class ContextSearchResult(_M):
    query: str
    hits: list[SearchHit] = []
    match_quality: float | None = None  # best hit score; None when nothing matched
    log_id: str | None = None  # Meko Cloud does not return it; read it from selflearning_*
    server_bands: dict[str, str] = {}  # datapack -> Meko's own match_quality band ("high"|"mid"|"low")

    @property
    def band(self) -> Band:
        return band(self.match_quality)


class Memory(_M):
    memory_id: str
    datapack: str
    text: str
    metadata: dict[str, Any] = {}
    agent_id: str | None = None
    owner: Identity | None = None
    promoted: bool = False


class MemorySearchResult(_M):
    memories: list[Memory] = []
    scores: list[float] = []


class MemoryPage(_M):
    memories: list[Memory] = []
    total: int = 0
    page: int = 1
    total_pages: int = 1


class MemoryUpdated(_M):
    memory_id: str
    text: str
    updated: bool = True


class Promoted(_M):
    promoted_ids: list[str] = []
    not_found_ids: list[str] = []


class Deleted(_M):
    memory_id: str
    deleted: bool = True


class Message(_M):
    message_id: str
    input: str = ""
    output: str = ""
    reasoning: str | None = None
    plan: list[str] = []
    metadata: dict[str, Any] = {}


class MessageAdded(_M):
    message_id: str
    conversation_id: str
    status: str = "accepted"


class Conversation(_M):
    conversation_id: str
    datapack: str
    agent_id: str | None = None
    title: str = ""
    metadata: dict[str, Any] = {}
    messages: list[Message] = []
    message_count: int = 0


class TokenUsage(_M):
    recorded: bool
    name: str
    model: str
    input_tokens: int
    output_tokens: int


class ArtifactRef(_M):
    hash: str  # Meko's content_hash (sha256 of the bytes)
    name: str = ""
    artifact_id: str | None = None
    size_bytes: int | None = None


class Artifact(_M):
    hash: str
    name: str = ""
    content: str
    content_type: str = "application/json"


class Todo(_M):
    kind: str  # Meko to-do id: add_context | clarify_prompts | refresh_sources | check_source_errors | ...
    datapack: str
    detail: str = ""  # title
    count: int = 0  # searches affected
    state: str = ""  # todo | done
    examples: list[dict[str, Any]] = []


class SelfLearningStatus(_M):
    todos: list[Todo] = []
    open_fixes: list[str] = []
    quality: dict[str, Any] = {}


class QueryLogEntry(_M):
    log_id: str
    query: str
    datapacks: list[str]
    best_score: float | None = None
    band: str | None = None
    reason: str | None = None
    state: str | None = None  # shortfalls only: open | unverified | verified
    count: int = 1


class QueryLog(_M):
    entries: list[QueryLogEntry] = []


class VerifyResult(_M):
    log_id: str
    query: str = ""
    score_before: float | None = None
    score_after: float | None = None
    verdict: str  # improved | unchanged | worse | no_baseline
    outcome: str = ""  # Meko's raw outcome: improved | no_change | worse | no_baseline
    test_prompt_id: str | None = None
    indexing: bool = False
