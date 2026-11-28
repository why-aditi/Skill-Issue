"""Explanation judge (spec §11 "Decision quality": LLM-judge score 1-5, judge = Mistral Large, a
different model family from the Llama 3.3 decider, on a fixed rubric).

    uv run python -m bench.judge                 # 30 decisions per condition, sample seed 0
    uv run python -m bench.judge --n 30 --sample-seed 0 --conditions baseline,meko

Input: bench/results/runs/<condition>_seed<NN>.decisions.jsonl written by bench/run.py (the Case
Analyst's prompt + its parsed JSON decision), valid runs only. Sampling is deterministic: all
decisions of a condition sorted by (seed, run order), then random.Random(sample_seed).sample.
Output: bench/results/judge_<condition>.csv (one row per judged decision) and
bench/results/judge_summary.csv (mean/std per criterion per condition).

The judge sees the same evidence the decider saw (the prompt's non-system messages, clipped to
EVIDENCE_MAX_CHARS) and the decision JSON; it never sees ground truth (agreement with ground truth is
the separate `decision_agreement` metric). Router: allow_fallback=False and model_tier "large", so
every score comes from the large tier's first-choice Mistral model or the call fails; answers from
anything else are dropped and counted.
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import json
import random
from pathlib import Path
from statistics import mean, stdev
from typing import Any

from pydantic import BaseModel, Field

from bench.export import RESULTS
from bench.run import BENCH_CACHE_DIR, CONDITIONS, load_record
from llm import TIERS, LLMError
from llm.router import LLMRouter

JUDGE_MODEL: tuple[str, str] = TIERS["large"][0]  # the large tier's first choice (Mistral)
CRITERIA = ("correct_vs_evidence", "cites_evidence", "plain_english", "actionable")
EVIDENCE_MAX_CHARS = 24_000

RUBRIC = """You are grading the written explanation of an account-takeover decision made by an AI
fraud analyst. You get the EVIDENCE the analyst was shown and the analyst's DECISION as JSON
(action ALLOW / STEP_UP / BLOCK, confidence, why_plain, evidence_ids, steps_considered,
what_would_change_my_mind). Grade only the explanation against the evidence; you are not told
the true outcome and must not guess it.

Score each criterion with an integer from 1 (worst) to 5 (best):

correct_vs_evidence: every factual claim in why_plain and steps_considered is supported by the
  evidence, and the action follows from it. 5 = all claims supported and the action is the
  reasonable reading; 3 = mostly supported, one unsupported or overstated claim; 1 = contradicts
  the evidence or invents facts.
cites_evidence: the explanation points to specific evidence (evidence_ids that exist in the
  evidence, concrete values such as ASN, country, device, amount, matched pattern). 5 = the key
  points are each tied to a specific item; 3 = some specifics, some vague; 1 = no specific evidence.
plain_english: a non-engineer understands why_plain in one read; at most 3 sentences, no jargon,
  feature names or raw scores without meaning. 5 = clear and short; 3 = understandable with effort;
  1 = jargon or unreadable.
actionable: a human analyst knows what to do or check next (what_would_change_my_mind is concrete
  and checkable; a STEP_UP/BLOCK says what is at risk). 5 = concrete next check; 3 = generic;
  1 = nothing usable.

Reply with only a json object:
{"correct_vs_evidence": int, "cites_evidence": int, "plain_english": int, "actionable": int,
 "rationale": "<= 2 sentences"}"""


class JudgeScore(BaseModel):
    correct_vs_evidence: int = Field(ge=1, le=5)
    cites_evidence: int = Field(ge=1, le=5)
    plain_english: int = Field(ge=1, le=5)
    actionable: int = Field(ge=1, le=5)
    rationale: str = ""


def load_decisions(results_dir: Path, condition: str) -> list[dict[str, Any]]:
    """Decisions of the condition's valid runs, in (seed, run order)."""
    out: list[dict[str, Any]] = []
    for path in sorted((results_dir / "runs").glob(f"{condition}_seed*.decisions.jsonl")):
        rec = load_record(path.with_name(path.name.replace(".decisions.jsonl", ".json")))
        if not rec or not rec.get("valid"):
            continue
        lines = [json.loads(line) for line in path.read_text().splitlines() if line.strip()]
        out += [{**d, "index": i} for i, d in enumerate(lines)]
    return sorted(out, key=lambda d: (d["seed"], d["index"]))


def sample(decisions: list[dict[str, Any]], n: int, seed: int) -> list[dict[str, Any]]:
    return random.Random(seed).sample(decisions, min(n, len(decisions)))


def evidence_text(messages: list[dict[str, str]]) -> str:
    text = "\n\n".join(m.get("content", "") for m in messages if m.get("role") != "system")
    if len(text) <= EVIDENCE_MAX_CHARS:
        return text
    half = EVIDENCE_MAX_CHARS // 2
    return text[:half] + "\n\n[... evidence clipped for the judge ...]\n\n" + text[-half:]


def judge_messages(d: dict[str, Any]) -> list[dict[str, str]]:
    return [
        {"role": "system", "content": RUBRIC},
        {
            "role": "user",
            "content": f"EVIDENCE:\n{evidence_text(d['messages'])}\n\nDECISION (json):\n"
            + json.dumps(d["decision"], ensure_ascii=False),
        },
    ]


async def judge_condition(
    condition: str,
    llm: Any,
    *,
    n: int = 30,
    sample_seed: int = 0,
    results_dir: Path = RESULTS,
    expect: tuple[str, str] = JUDGE_MODEL,
) -> list[dict[str, Any]]:
    """Judge a fixed sample of one condition's decisions; writes judge_<condition>.csv. Answers not
    from `expect` (provider, model) are recorded as errors, not scores."""
    rows: list[dict[str, Any]] = []
    for d in sample(load_decisions(results_dir, condition), n, sample_seed):
        base = {
            "condition": condition,
            "seed": d["seed"],
            "run_id": d["run_id"],
            "index": d["index"],
            "conversation_id": d.get("conversation_id"),
            "action": d["decision"].get("action"),
        }
        try:
            r = await llm.complete(
                judge_messages(d), purpose="judge", json_mode=True, model_tier="large", schema=JudgeScore
            )
        except LLMError as e:
            rows.append({**base, "error": f"{type(e).__name__}: {e}"[:300]})
            continue
        if (r.provider, r.model) != expect:
            rows.append({**base, "error": f"judged by {r.provider}/{r.model}, not {expect[1]}"})
            continue
        s = JudgeScore.model_validate(r.parsed)
        scores = {c: getattr(s, c) for c in CRITERIA}
        rows.append({**base, **scores, "score": mean(scores.values()), "rationale": s.rationale, "error": ""})
    fields = ["condition", "seed", "run_id", "index", "conversation_id", "action", *CRITERIA, "score"]
    fields += ["rationale", "error"]
    results_dir.mkdir(parents=True, exist_ok=True)
    with (results_dir / f"judge_{condition}.csv").open("w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fields)
        w.writeheader()
        w.writerows(rows)
    return rows


def summarize(
    by_condition: dict[str, list[dict[str, Any]]], results_dir: Path = RESULTS
) -> list[dict[str, Any]]:
    """judge_summary.csv: per condition and criterion (+ overall `score`), mean/std/n of judged rows."""
    out: list[dict[str, Any]] = []
    for cond, rows in by_condition.items():
        ok = [r for r in rows if not r.get("error")]
        for c in (*CRITERIA, "score"):
            vals = [float(r[c]) for r in ok]
            out.append(
                {
                    "condition": cond,
                    "criterion": c,
                    "mean": mean(vals) if vals else None,
                    "std": (stdev(vals) if len(vals) > 1 else 0.0) if vals else None,
                    "n": len(vals),
                    "errors": len(rows) - len(ok),
                }
            )
    with (results_dir / "judge_summary.csv").open("w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=["condition", "criterion", "mean", "std", "n", "errors"])
        w.writeheader()
        w.writerows(out)
    return out


async def judge_all(
    llm: Any,
    conditions: list[str],
    *,
    n: int = 30,
    sample_seed: int = 0,
    results_dir: Path = RESULTS,
    expect: tuple[str, str] = JUDGE_MODEL,
) -> list[dict[str, Any]]:
    by = {
        c: await judge_condition(c, llm, n=n, sample_seed=sample_seed, results_dir=results_dir, expect=expect)
        for c in conditions
    }
    return summarize(by, results_dir)


def main() -> None:
    ap = argparse.ArgumentParser(description="Mistral Large explanation judge over bench decisions.")
    ap.add_argument("--n", type=int, default=30, help="decisions per condition")
    ap.add_argument("--sample-seed", type=int, default=0)
    ap.add_argument("--conditions", default="baseline,meko")
    ap.add_argument("--results-dir", type=Path, default=RESULTS)
    args = ap.parse_args()
    conditions = [c for c in args.conditions.split(",") if c]
    if bad := [c for c in conditions if c not in CONDITIONS]:
        ap.error(f"unknown condition(s) {bad}; choose from {list(CONDITIONS)}")
    router = LLMRouter.from_env(cache_dir=BENCH_CACHE_DIR, allow_fallback=False, cache_only=False)
    try:
        out = asyncio.run(
            judge_all(
                router, conditions, n=args.n, sample_seed=args.sample_seed, results_dir=args.results_dir
            )
        )
    finally:
        router.close()
    for r in out:
        if r["criterion"] == "score":
            print(
                f"{r['condition']}: judge score {r['mean']} ± {r['std']} (n={r['n']}, errors={r['errors']})"
            )


if __name__ == "__main__":
    main()
