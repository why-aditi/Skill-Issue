"""Failure drills (Build Phases Phase 6; spec §8, §15): Groq down, Meko slow, bad JSON, empty search.

Each drill runs a real case through `decide_case` (FakeMeko + FakeLLM, no network), then builds the
plain-English trace from the Meko conversation. Every drill must degrade to a decision (never ALLOW on
failure) and the trace must say what degraded instead of inventing evidence. The last drill pushes the
same failures through the pipeline and checks it keeps processing later events.
"""

from __future__ import annotations

import asyncio
import time
from typing import Any

import pytest

from agents import trace
from agents.contracts import DecisionRecord
from agents.pipeline import pipeline
from api.schemas import CaseTrace
from llm import FakeLLM, LLMUnavailableError
from llm.models import LLMResult, Messages
from meko import FakeMeko, MekoTransientError, MemoryCallLog
from sim.bus import EventBus
from tests.test_case_analyst import BLOCK, run, seeded
from tests.test_pipeline import campaign, store_for, victim

STEP_UP = {**BLOCK, "action": "STEP_UP", "confidence": 0.6, "why_plain": "Stepped up: odd login."}


def down(messages: Messages, purpose: str) -> LLMResult:
    raise LLMUnavailableError("groq: 503 Service Unavailable (all keys); no fallback allowed")


def bad_json() -> LLMResult:
    return LLMResult(text='{"action": "BLOCK", "confidence": ', provider="fake", model="fake")


class SlowSearchMeko(FakeMeko):
    """context_search never answers within the client timeout; every other tool works.
    Mirrors MekoClient._call, which maps a TimeoutError to MekoTransientError (then retried)."""

    BACKOFF_S = 0.0

    def __init__(self, *args: Any, **kw: Any) -> None:
        super().__init__(*args, **kw)
        self.timeout_s = 0.01

    async def _call(self, tool: str, args: dict[str, Any]) -> dict[str, Any]:
        if tool == "context_search":
            try:
                await asyncio.wait_for(asyncio.sleep(5), self.timeout_s)
            except TimeoutError as exc:
                raise MekoTransientError(f"{tool}: {exc!r}") from exc
        return await super()._call(tool, args)


def trace_of(meko: FakeMeko, rec: DecisionRecord) -> CaseTrace:
    assert rec.meko_conversation_id
    t = trace.meko_trace(rec.case_id, rec.meko_conversation_id, meko=meko)
    assert t is not None
    assert t.technical["completed_steps"][-1] == "record"
    return t


def evidence_ids(t: CaseTrace) -> set[str]:
    return {e.source_id for e in t.evidence}


def test_groq_down_steps_up_with_llm_error() -> None:
    async def go() -> tuple[FakeMeko, DecisionRecord, FakeLLM]:
        meko, _ = await seeded()
        llm = FakeLLM(down)
        return meko, await run(llm, meko), llm

    meko, rec, llm = asyncio.run(go())
    assert llm.call_count == 1  # unavailable is not retried by the analyst (the router already tried)
    assert rec.decision.action == "STEP_UP" and rec.llm_error
    assert rec.meko_artifact_hash  # run continued through record: the case file was written
    t = trace_of(meko, rec)
    assert t.llm_error and t.verdict_sentence.startswith("Stepped up")
    assert "model was unavailable" in t.verdict_sentence and "safe default" in t.verdict_sentence
    assert any("model was unavailable" in s and "safe default" in s for s in t.steps_considered)
    assert t.technical["llm_failure"] == "unavailable"
    assert "fallback" in t.technical["completed_steps"]


def test_meko_slow_search_still_decides() -> None:
    async def go() -> tuple[FakeMeko, DecisionRecord, MemoryCallLog, list[str]]:
        seed, _ = await seeded()
        log = MemoryCallLog()
        meko = SlowSearchMeko("librarian", seed.backend, logger=log)
        prompts: list[str] = []

        def answer(messages: Messages, purpose: str) -> dict[str, Any]:
            prompts.append("\n".join(m["content"] for m in messages))
            return STEP_UP

        return meko, await run(FakeLLM(answer), meko), log, prompts

    t0 = time.perf_counter()
    meko, rec, log, prompts = asyncio.run(go())
    assert time.perf_counter() - t0 < 5  # timeouts + backoff patched: the drill stays fast
    searches = [r for r in log.records if r.tool == "context_search"]
    assert len(searches) == 1 and not searches[0].ok  # gave up after the client's retries
    assert rec.decision.action == "STEP_UP" and not rec.llm_error
    assert "retrieval failed" in prompts[0]  # the analyst is told its context is incomplete
    t = trace_of(meko, rec)
    assert t.technical["retrieval_error"] is True
    assert any("Meko retrieval failed or timed out" in s for s in t.steps_considered)
    assert t.cost["meko_searches"] == 0
    # the search returned nothing; only events and listed fingerprints (not a search) can be cited
    assert {e.source_kind for e in t.evidence} <= {"event", "signal", "fingerprint"}
    assert not {e.source_kind for e in t.evidence} & {"playbook"}


def test_bad_json_twice_steps_up_with_llm_error() -> None:
    async def go() -> tuple[FakeMeko, DecisionRecord, FakeLLM]:
        meko, _ = await seeded()
        llm = FakeLLM([bad_json(), bad_json()])
        return meko, await run(llm, meko), llm

    meko, rec, llm = asyncio.run(go())
    assert llm.call_count == 2  # one retry, then the guardrail
    assert rec.decision.action == "STEP_UP" and rec.llm_error
    t = trace_of(meko, rec)
    assert t.llm_error and t.verdict_sentence.startswith("Stepped up")
    assert t.technical["llm_failure"] == "invalid_output"
    assert any("invalid decision JSON twice" in s for s in t.steps_considered)
    assert any("validation twice" in s for s in t.steps_considered)


def test_empty_search_decides_without_inventing_evidence() -> None:
    async def go() -> tuple[FakeMeko, DecisionRecord, list[str]]:
        meko = FakeMeko("librarian")  # empty datapacks: every context_search returns no hits
        prompts: list[str] = []

        def answer(messages: Messages, purpose: str) -> dict[str, Any]:
            prompts.append("\n".join(m["content"] for m in messages))
            return {**STEP_UP, "evidence_ids": ["fp_cs02"]}  # cites a fingerprint it was never shown

        return meko, await run(FakeLLM(answer), meko, prior_signals=[]), prompts  # no signals this run

    meko, rec, prompts = asyncio.run(go())
    assert rec.decision.action == "STEP_UP" and not rec.llm_error
    assert "ev_3" in prompts[0]  # decided from the gathered events
    t = trace_of(meko, rec)
    assert t.technical["retrieval_error"] is False and t.cost["meko_searches"] == 1  # playbooks only
    assert any("No matching attacker fingerprints or prior signals" in s for s in t.steps_considered)
    assert "fp_cs02" not in evidence_ids(t)  # an unknown id is dropped, not shown as evidence
    assert evidence_ids(t) <= {"ev_1", "ev_2", "ev_3"}  # only gathered events, if anything


@pytest.mark.parametrize("drill", ["groq_down", "meko_slow", "bad_json", "empty_search"])
async def test_pipeline_keeps_going_and_never_allows(drill: str) -> None:
    vics = [victim("u_a"), victim("u_b")]
    events = campaign("cs_01", vics)
    bus = EventBus()
    lib, _ = FakeMeko.pair()
    meko: FakeMeko = SlowSearchMeko("librarian", lib.backend) if drill == "meko_slow" else lib

    def respond(messages: Messages, purpose: str) -> Any:
        if drill == "groq_down":
            return down(messages, purpose)
        if drill == "bad_json":
            return bad_json()
        return STEP_UP

    p = pipeline("r1", "meko", bus, cfg=None, meko=meko, llm=FakeLLM(respond), store=store_for(vics))
    for e in events:
        await p(e)
    await p.aclose()
    names = [n for n, _ in bus.history]
    decisions = [d for n, d in bus.history if n == "decision"]
    assert len(decisions) == names.count("case_opened") == 2  # one case per victim, both decided
    assert all(d["action"] == "STEP_UP" for d in decisions)  # never ALLOW on failure
    scored = {d["event_id"] for n, d in bus.history if n == "event_scored"}
    assert scored == {e.event_id for e in events}  # every later event was still processed
    assert names.index("case_opened") < len(names) - 1 - names[::-1].index("event_scored")
