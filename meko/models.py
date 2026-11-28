"""Typed Meko responses (spec §6). Unknown server fields are kept (extra="allow") so a Meko minor
version that adds fields does not break us; fields we rely on are explicit."""

from __future__ import annotations

import os
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict

Identity = Literal["librarian", "field"]
Band = Literal["high", "mid", "low", "none"]
DatapackKind = Literal["signals", "patterns", "playbooks", "ops"]


def datapack(kind: DatapackKind) -> str:
    """Datapack name for this environment: si-* for demo, dev-* when MEKO_DATAPACK_PREFIX=dev (spec §2)."""
    return f"{os.getenv('MEKO_DATAPACK_PREFIX', 'si')}-{kind}"


def band(match_quality: float | None) -> Band:
    """Match band used by signal-agent boosts (spec §7): High >= 0.75, Mid 0.50-0.75."""
    if match_quality is None or match_quality <= 0:
        return "none"
    return "high" if match_quality >= 0.75 else "mid" if match_quality >= 0.50 else "low"


class _M(BaseModel):
    model_config = ConfigDict(extra="allow")


class Datapack(_M):
    name: str
    description: str = ""


class Document(_M):
    document_id: str
    datapack: str
    filename: str = ""
    status: str = "processing"  # processing | ready | failed


class SearchHit(_M):
    id: str  # memory_id, or "<document_id>#<chunk>" for knowledge passages
    source: Literal["memory", "knowledge"]
    datapack: str
    text: str
    score: float
    metadata: dict[str, Any] = {}


class ContextSearchResult(_M):
    query: str
    hits: list[SearchHit] = []
    match_quality: float | None = None  # best hit score; None when nothing matched
    log_id: str | None = None  # self-learning query-log entry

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


class Deleted(_M):
    memory_id: str
    deleted: bool = True


class Message(_M):
    message_id: str
    role: str
    content: str
    reasoning: str | None = None
    plan: str | None = None
    metadata: dict[str, Any] = {}


class Conversation(_M):
    conversation_id: str
    datapack: str
    title: str = ""
    metadata: dict[str, Any] = {}
    messages: list[Message] = []


class TokenUsage(_M):
    usage_id: str
    model: str
    input_tokens: int
    output_tokens: int


class ArtifactRef(_M):
    hash: str
    name: str = ""


class Artifact(_M):
    hash: str
    name: str = ""
    content: str
    content_type: str = "application/json"
    metadata: dict[str, Any] = {}


class Todo(_M):
    kind: str  # add_context | clarify_prompts | refresh_sources
    datapack: str
    detail: str = ""
    count: int = 0


class SelfLearningStatus(_M):
    todos: list[Todo] = []


class QueryLogEntry(_M):
    log_id: str
    query: str
    datapacks: list[str]
    best_score: float | None = None


class QueryLog(_M):
    entries: list[QueryLogEntry] = []


class VerifyResult(_M):
    log_id: str
    query: str = ""
    score_before: float | None = None
    score_after: float | None = None
    verdict: str  # improved | unchanged | worse
