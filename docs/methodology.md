# Benchmark methodology

**Claim under test:** with shared, governed memory through Meko, the same agents catch returning attackers earlier, with equal or better accuracy, for fewer tokens.

## Conditions

| | Baseline | Meko |
|---|---|---|
| Agents, rules, weights, prompts, model | identical | identical |
| Context for the Case Analyst | All of the account's events, every prior signal and the full playbook text, stuffed into the prompt (no cap; truncated oldest-first and flagged only if it exceeds the model's window) | `context_search` results only (signals, fingerprints, top playbook passages), capped at 6,000 input tokens |
| Cross-agent learning | none: each agent sees only its own history | promoted fingerprints shared through `si-patterns` |
| Pattern boost | off | on |
| Meko | — | local `meko` on one machine (same engine as Cloud, no quota) |

**Optional ablation:** Meko with retrieval but no promotion. It separates the value of retrieval from the value of shared memory.

### Why this is fair

The only thing that changes is how context reaches the Case Analyst, and whether what one agent learns reaches the others. The data, the rules and the model are identical in both conditions.

- **Same model everywhere.** Every LLM call in both conditions goes to Groq `openai/gpt-oss-120b` at temperature 0. A run that falls back to another provider is marked invalid and rerun.
- **Real token counts.** The LLM disk cache is cleared between conditions. Cache hits are logged with their original token counts, so the totals stay honest.
- **No human in the loop.** In benchmark mode the Librarian auto-approves drafts from ground-truth cases after 2 hours of simulated time.

## Runs

- **10 seeds per condition, the same seed list for both.** A seed varies event jitter and benign noise, never the campaigns.
- **Full 5-day replay per run** of about 1,950 events: 300 users and 15 planted campaigns, 5 of them returning attackers (see [README § Data](../README.md#data)).
- **Spread over 2–3 days** to stay inside Groq's free daily limit. The estimate is about 60 cases per run × 20 runs, so about 1,200 LLM calls.

## Metrics, as implemented in `bench/score.py`

Escalation means a decision of STEP_UP or BLOCK.

| Metric | Definition |
|---|---|
| Caught before takeover | Attack campaigns with an escalation on one of the campaign's victims after the campaign's first event and strictly before its takeover point, divided by the number of attack campaigns |
| Lead time | For a caught campaign: the number of the campaign's events from the first escalation up to and including the takeover point (so it is at least 1). A missed campaign scores 0. Higher is better. |
| Returning-attacker lead time (headline) | Lead time over the 5 returning campaigns (`returns_of` in `data/campaigns.yaml`) |
| False positive rate | Benign accounts that were escalated, divided by benign accounts with any case. An account is benign if it has no attack event. |
| Decision quality | Agreement with ground truth, plus a 1–5 explanation score from Qwen (`qwen/qwen3.8-27b` on Groq, called without fallback) on a fixed rubric over 30 sampled decisions per condition. The judge is a different model family from the decider. *(Not implemented yet.)* |
| Tokens per decision; total tokens; LLM calls per 100 events | From `llm_calls` |
| Latency p50 / p95 per decision | From `decisions` |
| Meko searches by match band | From `meko_calls`: high ≥ 0.75, medium 0.50–0.75, low < 0.50, none |
| Per-day lead time | Lead time grouped by the takeover day; this should rise on Days 3–5 for Meko only |

Results are reported as mean ± std across the 10 seeds.

`bench/export.py` writes:
- `bench/results/summary.csv`, one row per metric with baseline and Meko mean, std and n. The Results screen reads this file.
- `lead_time_by_day.csv` and `runs.csv`.

## Acceptance thresholds (`bench/run_e2e.py`)

| Check | When | Pass if |
|---|---|---|
| Phase 2 go/no-go (`--gate`) | Dec 3 | ≥ 10 of 15 caught; ≥ 3 of 5 returning attackers caught earlier on return than the first time; ≤ 3 benign accounts stepped up or blocked; < 150 LLM calls in the run |
| Spec §13 end-to-end (nightly) | every night | ≥ 12 of 15 caught; ≤ 2 benign accounts **blocked**; all 5 returning attackers caught earlier |

Scoring rules for these checks:
- **The 15 campaigns** are the 13 attack campaigns plus the 2 benign-travel decoys. A decoy counts as caught when none of its users is escalated.
- **"Caught earlier"** means the returning campaign needed strictly fewer of its own events before its first escalation than its original did. A missed original counts as infinitely late. One limit follows: an original caught on its very first event cannot be beaten.

## Reproduce

```sh
make setup                                        # deps, data (seed 42), DB
uv run python -m bench.run_e2e --gate             # one full run + go/no-go
uv run python -m bench.score --run-id <run_id>    # metrics for a run
uv run python -m bench.export                     # aggregate -> bench/results/*.csv
```

The command that runs the full 10 + 10 seeds (`bench/run.py --mode meko|baseline --seeds 1..10`) arrives with the agent pipeline in Phase 5.

## Known limits

- **Synthetic data.** The logins are sampled from the RBA dataset, a synthesized release modelled on a real SSO service. The device, transaction and support layers and the 15 campaigns are generated by our own scripts. This makes the comparison controlled, but it is not evidence of production performance.
- **Small campaign count.** With only 5 returning attackers, the headline metric has wide variance. That is why we report std and per-campaign results, not just means.
- **One model family.** All decisions come from gpt-oss-120b, so results may not transfer to other models.
- **Thin baselines.** Sampled users average about 6 history logins, so behavioural features such as usual login hours are noisy for benign users.
