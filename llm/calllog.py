"""`llm_calls` loggers: Postgres for real runs, in-memory for tests."""

from __future__ import annotations

import asyncio

from llm.models import LLMCallRecord


class MemoryCallLogger:
    def __init__(self) -> None:
        self.records: list[LLMCallRecord] = []

    async def __call__(self, record: LLMCallRecord) -> None:
        self.records.append(record)


class SqlCallLogger:
    """Inserts into `llm_calls` via api.db (imported lazily so llm/ imports without a database)."""

    async def __call__(self, record: LLMCallRecord) -> None:
        await asyncio.to_thread(self._insert, record)

    @staticmethod
    def _insert(record: LLMCallRecord) -> None:
        from api.db import LlmCall, SessionLocal

        with SessionLocal() as s:
            s.add(LlmCall(**record.model_dump()))
            s.commit()


async def no_op_logger(record: LLMCallRecord) -> None:
    return None
