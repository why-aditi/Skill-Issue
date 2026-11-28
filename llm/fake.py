"""Scripted stand-in for LLMRouter in tests: same `complete` signature, no network, counts calls."""

from __future__ import annotations

import json
from collections.abc import Callable, Sequence
from typing import Any

from pydantic import BaseModel

from llm.models import LLMOutputError, LLMResult, Messages, ModelTier

Response = str | dict[str, Any] | LLMResult
Responder = Callable[[Messages, str], Response]  # (messages, purpose) -> response


class FakeLLM:
    """Responses are popped in order from a list, or produced by a callable(messages, purpose).

    A dict response becomes JSON text plus `parsed`; a str response in json_mode is parsed.
    Token counts are a rough len/4 estimate so token accounting code has non-zero numbers.
    """

    def __init__(self, responses: Sequence[Response] | Responder) -> None:
        self._responder = responses if callable(responses) else None
        self._queue: list[Response] = [] if callable(responses) else list(responses)
        self.calls: list[dict[str, Any]] = []

    @property
    def call_count(self) -> int:
        return len(self.calls)

    async def complete(
        self,
        messages: Messages,
        *,
        purpose: str,
        json_mode: bool = False,
        model_tier: ModelTier = "default",
        temperature: float = 0.0,
        schema: type[BaseModel] | None = None,
        run_id: str | None = None,
        conversation_id: str | None = None,
    ) -> LLMResult:
        self.calls.append(
            {
                "messages": messages,
                "purpose": purpose,
                "json_mode": json_mode,
                "model_tier": model_tier,
                "temperature": temperature,
                "run_id": run_id,
                "conversation_id": conversation_id,
            }
        )
        if self._responder is not None:
            resp = self._responder(messages, purpose)
        elif self._queue:
            resp = self._queue.pop(0)
        else:
            raise AssertionError(f"FakeLLM: no scripted response left for call {self.call_count} ({purpose})")
        if isinstance(resp, LLMResult):
            return resp
        text = json.dumps(resp) if isinstance(resp, dict) else resp
        parsed: dict[str, Any] | None = None
        if json_mode:
            try:
                parsed = resp if isinstance(resp, dict) else json.loads(text)
                if schema is not None:
                    schema.model_validate(parsed)
            except ValueError as err:
                raise LLMOutputError(f"FakeLLM: scripted response is not valid JSON: {err}") from err
        prompt = sum(len(m.get("content", "")) for m in messages)
        return LLMResult(
            text=text,
            parsed=parsed,
            provider="fake",
            model="fake",
            prompt_tokens=prompt // 4,
            completion_tokens=len(text) // 4,
        )
