"""Plain-English trace (spec §10) and case-file hooks built from the Meko conversation."""

from __future__ import annotations

import asyncio
import inspect

from agents import trace
from api import hooks
from api.schemas import CaseTrace
from llm import FakeLLM
from tests.test_case_analyst import BLOCK, run, seeded


def test_hook_signatures_match() -> None:
    for name in ("meko_trace", "case_artifact"):
        mine = list(inspect.signature(getattr(trace, name)).parameters)[:2]
        assert mine == list(inspect.signature(getattr(hooks, name)).parameters)


def test_trace_shape_and_artifact() -> None:
    async def go() -> tuple[object, object]:
        meko, _ = await seeded()
        return meko, await run(FakeLLM([BLOCK]), meko)

    meko, rec = asyncio.run(go())
    t = trace.meko_trace("c_001", rec.meko_conversation_id, meko=meko)  # type: ignore[attr-defined]
    assert isinstance(t, CaseTrace)
    assert t.verdict_sentence.startswith("Blocked")
    assert len(t.evidence) == 3
    assert t.evidence[0].source_kind == "fingerprint" and t.evidence[0].source_id == "fp_cs02"
    assert "confirmed attacker fingerprint fp_cs02" in t.evidence[0].text
    assert {e.source_kind for e in t.evidence} <= {"event", "signal", "fingerprint", "playbook"}
    assert t.steps_considered == BLOCK["steps_considered"]
    assert t.what_would_change_my_mind == BLOCK["what_would_change_my_mind"]
    assert set(t.cost) == {"tokens", "meko_searches", "latency_ms"} and t.cost["meko_searches"] == 3
    assert t.technical["prompt_hash"] and t.technical["completed_steps"][-1] == "record"
    assert not t.llm_error
    art = trace.case_artifact("c_001", rec.meko_artifact_hash, meko=meko)  # type: ignore[attr-defined]
    assert art is not None and art["source"] == "meko" and "markdown" in art
    assert trace.case_artifact("c_001", None, meko=meko) is None  # type: ignore[arg-type]


def test_trace_for_fallback_flags_llm_error() -> None:
    async def go() -> tuple[object, object]:
        meko, _ = await seeded()
        return meko, await run(FakeLLM(["nope"]), meko)

    meko, rec = asyncio.run(go())
    t = trace.meko_trace("c_001", rec.meko_conversation_id, meko=meko)  # type: ignore[attr-defined]
    assert t is not None and t.llm_error and t.verdict_sentence.startswith("Stepped up")
