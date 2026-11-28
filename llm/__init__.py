"""LLM layer (spec §8): one router, fallback chain, disk cache, rate limits, token accounting."""

from llm.calllog import MemoryCallLogger, SqlCallLogger, no_op_logger
from llm.fake import FakeLLM
from llm.models import (
    CacheMissError,
    LLMCallRecord,
    LLMClient,
    LLMError,
    LLMOutputError,
    LLMResult,
    LLMUnavailableError,
)
from llm.router import TIERS, LLMRouter, Provider, cache_key

__all__ = [
    "TIERS",
    "CacheMissError",
    "FakeLLM",
    "LLMCallRecord",
    "LLMClient",
    "LLMError",
    "LLMOutputError",
    "LLMResult",
    "LLMRouter",
    "LLMUnavailableError",
    "MemoryCallLogger",
    "Provider",
    "SqlCallLogger",
    "cache_key",
    "no_op_logger",
]
