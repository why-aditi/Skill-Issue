"""bench/judge.py with FakeLLM over decision files shaped like bench/run.py's."""

import csv
import json
from pathlib import Path
from typing import Any

import pytest

import bench.judge as bj
from llm import FakeLLM, LLMResult, LLMUnavailableError
from llm.router import TIERS

FAKE = ("fake", "fake")


def _write_run(tmp: Path, condition: str, seed: int, n: int, valid: bool = True) -> None:
    runs = tmp / "runs"
    runs.mkdir(parents=True, exist_ok=True)
    stem = f"{condition}_seed{seed:02d}"
    (runs / f"{stem}.json").write_text(json.dumps({"run_id": f"r{seed}", "valid": valid}))
    with (runs / f"{stem}.decisions.jsonl").open("w") as f:
        for i in range(n):
            msgs = [{"role": "system", "content": "SYS"}, {"role": "user", "content": f"evidence {seed}-{i}"}]
            dec = {"action": "STEP_UP", "why_plain": f"why {seed}-{i}", "evidence_ids": [f"ev_{i}"]}
            f.write(json.dumps({"condition": condition, "seed": seed, "run_id": f"r{seed}", "messages": msgs,
                                "decision": dec}) + "\n")  # fmt: skip


def scorer(messages: Any, purpose: str) -> dict[str, Any]:
    assert purpose == "judge" and "json" in messages[0]["content"]
    assert "SYS" not in messages[1]["content"]  # decider's system prompt is not evidence
    return {
        "correct_vs_evidence": 5,
        "cites_evidence": 4,
        "plain_english": 3,
        "actionable": 4,
        "rationale": "ok",
    }


def test_rubric_names_every_criterion() -> None:
    assert all(c in bj.RUBRIC for c in bj.CRITERIA) and "json" in bj.RUBRIC
    assert bj.JUDGE_MODEL == TIERS["large"][0] != TIERS["default"][0]  # judge != decider


def test_load_and_sample_are_deterministic(tmp_path: Path) -> None:
    _write_run(tmp_path, "meko", 2, 20)
    _write_run(tmp_path, "meko", 1, 20)
    _write_run(tmp_path, "meko", 3, 50, valid=False)  # invalid run: never judged
    decs = bj.load_decisions(tmp_path, "meko")
    assert len(decs) == 40 and decs[0]["seed"] == 1 and decs[-1]["seed"] == 2
    a = [(d["seed"], d["index"]) for d in bj.sample(decs, 30, 0)]
    assert a == [(d["seed"], d["index"]) for d in bj.sample(bj.load_decisions(tmp_path, "meko"), 30, 0)]
    assert len(set(a)) == 30 and len(bj.sample(decs[:5], 30, 0)) == 5


def test_evidence_clipped() -> None:
    long = [{"role": "user", "content": "a" * (bj.EVIDENCE_MAX_CHARS * 2)}]
    assert len(bj.evidence_text(long)) < bj.EVIDENCE_MAX_CHARS + 100


async def test_judge_all_writes_csvs(tmp_path: Path) -> None:
    _write_run(tmp_path, "meko", 1, 40)
    _write_run(tmp_path, "baseline", 1, 3)
    llm = FakeLLM(scorer)
    summary = await bj.judge_all(llm, ["baseline", "meko"], results_dir=tmp_path, expect=FAKE)
    assert llm.call_count == 33 and all(c["model_tier"] == "large" and c["json_mode"] for c in llm.calls)
    with (tmp_path / "judge_meko.csv").open() as f:
        rows = list(csv.DictReader(f))
    assert len(rows) == 30 and float(rows[0]["score"]) == 4.0 and rows[0]["error"] == ""
    overall = {(r["condition"], r["criterion"]): r for r in summary}
    assert overall[("meko", "score")]["mean"] == 4.0 and overall[("baseline", "score")]["n"] == 3
    assert (tmp_path / "judge_summary.csv").exists()


async def test_wrong_model_and_errors_are_not_scored(tmp_path: Path) -> None:
    _write_run(tmp_path, "meko", 1, 2)
    calls = iter([LLMResult(text="{}", parsed={}, provider="groq", model="groq/x")])

    def responder(messages: Any, purpose: str) -> Any:
        r = next(calls, None)
        if r is None:
            raise LLMUnavailableError("mistral down")
        return r

    rows = await bj.judge_condition("meko", FakeLLM(responder), results_dir=tmp_path)
    assert [bool(r["error"]) for r in rows] == [True, True]
    assert "groq/x" in rows[0]["error"] or "groq/x" in rows[1]["error"]
    (s,) = [r for r in bj.summarize({"meko": rows}, tmp_path) if r["criterion"] == "score"]
    assert s["n"] == 0 and s["errors"] == 2 and s["mean"] is None


def test_judge_score_schema_bounds() -> None:
    with pytest.raises(ValueError):
        bj.JudgeScore(correct_vs_evidence=6, cites_evidence=1, plain_english=1, actionable=1)
