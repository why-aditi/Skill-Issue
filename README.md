# Skill Issue

**Same trick twice? Skill issue.**

Skill Issue is a multi-agent account-takeover (ATO) defence. When one agent becomes suspicious, every agent remembers. Four cheap rule-based agents watch logins, devices, transactions and support calls. An LLM Case Analyst decides what to do about risky accounts. A Pattern Librarian turns confirmed attacks into shared attacker fingerprints, and a human approves each fingerprint before it spreads. The memory layer is [Meko](https://mekodata.ai), so an attacker caught on Day 1 is stopped at the first probe when they come back on Day 3.

Built for **ContextCon** (Meko by YugabyteDB × HackerEarth). It targets theme 03, agentic fraud detection, and also covers theme 07 (auditability) and theme 08 (token efficiency).

[![Built with Meko](https://img.shields.io/badge/built%20with-Meko-4b7bec)](https://mekodata.ai)
![Python 3.12](https://img.shields.io/badge/python-3.12-blue)
![Next.js 15](https://img.shields.io/badge/next.js-15-black)

> **Status (Dec 17, 2026): 5 + 5 seed benchmark done.** With Meko, every attack was caught before takeover (65 of 65) and 3 of 5 returning attackers were blocked by memory in every seed (baseline: 0), with 39% fewer tokens. Meko also stepped up more benign accounts than the baseline (27.8 vs 23.8 a seed), so the benign-friction check **fails**; see [Benchmark results](#benchmark-results). The demo link and the video come next. No number in this README is a placeholder dressed up as a result.

---

## The problem

Account takeover is rarely one event. It is a failed-login burst, then a new device, then a payee added, then a transfer. Or it is a "lost my phone" support call, a number change and a password reset. Each detector sees one piece, and none of them shares what it learned. So when the same attacker returns next week with the same infrastructure, everyone starts from zero again.

## The idea

The agents never talk to each other directly. Everything one agent learns reaches the others only through Meko, and only after a human approves it.

```mermaid
flowchart LR
    SIM[Simulator<br/>~2,000 events from Postgres] --> SA

    subgraph SA [Signal agents · rules, no LLM]
        LS[Login Sentinel]
        DV[Device]
        TX[Transaction]
        SC[Support-Channel]
    end

    SA -- "account risk ≥ 0.6" --> CA[Case Analyst · LLM<br/>ALLOW / STEP_UP / BLOCK]
    CA -- confirmed cases --> PL[Pattern Librarian · LLM<br/>drafts fingerprints]
    HU[Human fraud analyst] -- approve / reject --> PL

    subgraph MEKO [Meko · one MCP endpoint]
        S[(si-signals<br/>risk signals)]
        P[(si-patterns<br/>draft → promoted fingerprints)]
        K[(si-playbooks<br/>knowledge base)]
        O[(si-ops<br/>traces · case files · AMP Postgres)]
    end

    SA -- write signals --> S
    P -- pattern check --> SA
    CA -- search · record --> S & P & K & O
    PL -- promote --> P

    API[FastAPI + SSE] --> UI[Next.js console]
    HU --- UI
```

1. **Simulator.** Replays the event stream in time order at 1x to 500x speed onto an in-process bus.
2. **Signal agents.** Score each event with fixed rules. A risky event is checked against the promoted attacker fingerprints, listed once per simulated hour and matched locally on ASN, IP /24, browser family and device; a match adds a pattern boost. A score of 0.4 or more is written to Meko as a risk signal.
3. **Case Analyst.** An account opens a case when its 24-hour risk, `1 − Π(1 − scoreᵢ)`, reaches 0.6, at most once per 24 hours, with one exception: after a STEP_UP, an event matching a promoted fingerprint at the High band opens one more case, so memory learned in between can still BLOCK. The Case Analyst gathers the account's signals and fingerprints, searches the playbooks once, and makes one LLM call that returns strict JSON. It records the case file in Meko.
4. **Pattern Librarian.** Drafts or updates a fingerprint from confirmed takeovers. A fingerprint needs confirmed cases on at least two different accounts, or one plus an attack-IP flag. A human approves it in the UI, and `memory_promote` makes it visible to every agent.
5. **Night shift.** At the end of each simulated day, the Librarian runs Meko's self-learning loop: it finds weak searches, fills the gap, and verifies that the scores improved. Gate runs skip playbook fills, so every run reads the same playbooks.

The LLM only wakes up for accounts that cross the risk threshold. The target is under 1 LLM call per 10 events, which keeps runs inside free-tier limits and makes benchmarks reproducible.

## Screens

| Screen | Path | What it shows |
|---|---|---|
| Live Hive | `/` | Events streaming into four lanes; agent badges light up; cases pop in; simulated day and clock; Meko and LLM call counters; pause, resume and stop |
| Cases | `/cases`, `/cases/[id]` | Verdict card; the **2-minute "Why?" view** (verdict sentence, 3 linked evidence bullets, steps considered, what would change its mind, cost line, technical details); evidence timeline; matched fingerprints; case-file download; Confirm and Dismiss |
| Approvals | `/patterns` | Draft fingerprints with their source cases; Approve and Reject; promoted list; self-learning before → after scores |
| Memory Map | `/memory` | Graph of fingerprints, cases and accounts, with returning attackers highlighted |
| Results | `/results` | Lead time by day, caught-before-takeover, false positives, tokens per decision; baseline vs Meko table |

A **Reveal ground truth** toggle shows the planted campaigns; it is off in the main demo. The UI always shows simulated time, never the wall clock, and every number on screen comes from the API.

## Meko feature map

Every Meko primitive the project uses, and where it lives in the code. ✅ means built and used in the Phase 2 gate run; 🚧 means in progress.

| Meko primitive | Used for | Where |
|---|---|---|
| 4 datapacks (`si-signals`, `si-patterns`, `si-playbooks`, `si-ops`) | Raw signals kept apart from governed patterns, knowledge and ops | ✅ `meko/` |
| `memory_add` | Risk signals (score ≥ 0.4); draft fingerprints | ✅ `agents/pipeline.py`, `agents/librarian.py` |
| `context_search` | Case Analyst playbook retrieval (knowledge-base route, one search per case) | ✅ `agents/case_analyst.py` |
| `memory_get_all` | Pattern check: promoted fingerprints listed once per simulated hour, matched locally | ✅ `agents/pipeline.py` |
| `memory_update` · `memory_promote` · `memory_delete_by_id` | Merge evidence into a fingerprint · approve → shared · reject | ✅ `agents/librarian.py`, called from `POST /patterns/{id}/approve\|reject` (`api/main.py`, `api/hooks.py`) |
| Two Meko identities (librarian = owner, field = contributor) | Field agents see a fingerprint only after it is promoted | ✅ `meko/client.py` |
| Knowledge base (`knowledgebase_upload_document`) | Fraud playbooks in `kb/` | ✅ `agents/librarian.py` |
| Conversations (`conversation_create`, `conversation_add_message`) | Case Analyst reasoning, plan and completed steps on every turn | ✅ off in bench runs (`--trace-turns` turns it on): Meko caps conversation writes per account |
| `track_token_usage` | Token accounting per LLM call, mirrored in Postgres `llm_calls` | 🚧 `llm/` |
| Artifacts (`artifact_put`, `artifact_get`) | Case file for every non-ALLOW decision | 🚧; today `GET /cases/{id}/artifact` ✅ serves a JSON case file built from Postgres |
| Self-learning (`selflearning_status`, `_shortfalls`, `_query_log`, `_verify`) | Librarian night shift that closes its own knowledge gaps | ✅ `agents/selflearn.py`; before/after scores in the `selflearning` table |
| `conversation_get` | Plain-English trace, and resuming a killed case without repeating LLM calls | 🚧; `GET /cases/{id}/trace` ✅ falls back to a trace built from Postgres |
| AMP Postgres | Transactional state (users, events, scores, cases, decisions, runs, metrics) | ✅ `api/db.py`, `alembic/` |

## Data

There is one 5-day stream of **1,954 events for 300 users**, seed 42:

| Layer | Events | Source |
|---|---|---|
| Logins | 1,104 | Real rows sampled from the RBA dataset (below), plus campaign logins |
| Device | 250 | Synthetic: new-device registrations and changes |
| Transactions | 450 | Synthetic: normal spend per user, plus campaign test charges, payee adds and transfers |
| Support / account recovery | 150 | Synthetic: password resets, phone and email changes, "lost my phone" tickets |

There are **15 planted campaigns** (`data/campaigns.yaml`):

| Campaign type | Count | Returning attackers |
|---|---|---|
| Credential stuffing | 4 | 2 return (Day 3, Day 4) |
| SIM-swap | 3 | 1 returns (Day 4) |
| Low-and-slow | 3 | 1 returns (Day 5) |
| Fraud ring | 3 | 1 returns (Day 3) |
| Decoy (benign travel) | 2 | Tests false positives |

Returning attackers reuse the same ASN, IP /24, browser family, device fingerprint and timing, against **new victims**. Each attack has one takeover point: the first event where money or the account is lost. "Caught before takeover" means a STEP_UP or BLOCK before that event. Ground truth is hidden from the agents; only the scorer and the reveal toggle can see it.

**Source dataset.** Wiefling, S., Jørgensen, P. R., Thunem, S., Lo Iacono, L. *Login Data Set for Risk-Based Authentication* (v1.0.0), Zenodo, 2022. [doi:10.5281/zenodo.6782156](https://doi.org/10.5281/zenodo.6782156), licensed [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/). It accompanies *Pump Up Password Security! Evaluating and Enhancing Risk-Based Authentication on a Real-World Large-Scale Online Service*, ACM TOPS ([doi:10.1145/3546069](https://doi.org/10.1145/3546069)).

The RBA dataset is **synthesized**, not raw logs: its authors generated it to match the statistics of 33M+ logins at a Norwegian SSO service. IPs, user agents, timestamps and round-trip times are artificial. No real person's data is used anywhere in this project.

## Benchmark

We run the same 6 agents on the same events **with and without Meko**, 5 seeds each.

| | Baseline | Meko |
|---|---|---|
| Agents, rules, model, prompts | identical | identical |
| Context for the Case Analyst | raw history and the playbook text in the prompt, cut to 3,500 tokens (older history first) | `context_search` results only (6,000-token cap) |
| Cross-agent learning | none | promoted fingerprints via `si-patterns` |
| Pattern boost | off | on |

Every decision, in both conditions, comes from the same model, Groq `openai/gpt-oss-120b` at temperature 0. The Librarian (Meko condition only) drafts fingerprint text with Groq `qwen/qwen3.8-27b`; its tokens count in Meko's totals. A run where any agent's answer came from another model, or fell back, is invalid and is rerun. Benchmark runs use Meko Cloud.

**Metrics**
- Caught before takeover.
- Returning attackers stopped by memory (the headline): of the 5 returning campaigns, how many were blocked on the fingerprint learned from their first visit when that first visit was only stepped up, and were not blocked in the baseline.
- Lead time, the number of events between the first STEP_UP or BLOCK and the takeover.
- False positive rate.
- Decision quality: agreement with ground truth, plus explanation quality judged by Qwen (`qwen/qwen3.8-27b` on Groq, a different model family from the decider).
- Tokens per decision, LLM calls per 100 events, and p50/p95 latency.

Full protocol: [docs/methodology.md](docs/methodology.md). Internals: [docs/architecture.md](docs/architecture.md).

**Phase 2 go/no-go gate (Dec 8, 2026, one seed, Meko Cloud).** Run `e2e_97e8a597` against baseline run `e2e_5f0ac9c0`:

| Check | Threshold | Result |
|---|---|---|
| Campaigns caught before takeover | ≥ 10 of 15 | 14 of 15: every attack; the one miss is a decoy that was stepped up |
| Returning attackers stopped by memory | ≥ 3 of 5 | 4 of 5, each blocked on a fingerprint learned in the same run |
| Benign accounts blocked | ≤ 3 | 0 |
| LLM calls that reached the provider | < 150 | 108 (92 decisions) |
| Benign accounts stepped up or blocked | reported; gated on the mean over paired seeds | 28 of 247, baseline 29 |

The one returning attacker not stopped is the SIM swap (ss_01r). It takes over through a support call before any login, so no infrastructure fingerprint can match in time: 4 of 5 is the ceiling on this data ([methodology](docs/methodology.md#known-limits)). It is still stepped up before the takeover.

Benign step-ups are compared over seeds, not per run. The Case Analyst decides borderline benign cases differently from run to run: runs `e2e_b7053068` and `e2e_97e8a597` opened the same benign cases and stepped up 21 and 28 accounts. So the binding check is the mean over the seeds with Meko against the mean over the same seeds without it (5, or more if days allow) (`bench/run.py`, `benign_check.json`).

### Benchmark results

5 seeds per condition, Dec 9–17, 2026, every run valid. Mean ± std over seeds 1–5, paired by seed, from [`bench/results/summary.csv`](bench/results/summary.csv); per-run records and every Case Analyst prompt and answer are in [`bench/results/runs/`](bench/results/runs/).

| Metric | Baseline | Meko |
|---|---|---|
| Attack campaigns caught before takeover | 98.5% ± 3.4 (64 of 65) | **100% ± 0 (65 of 65)** |
| Returning attackers stopped by memory (headline) | 0 of 5, every seed | **3 of 5, every seed** |
| Benign accounts blocked | 0 | 0 |
| Benign accounts stepped up or blocked (of 244–251 a seed) | **23.8 ± 2.9** | 27.8 ± 2.2 |
| False positive rate (benign accounts with a case) | **0.48 ± 0.06** | 0.56 ± 0.05 |
| Decision agreement with ground truth | 0.71 ± 0.04 | 0.69 ± 0.03 |
| Explanation quality, judged by Qwen (1–5, 30 decisions each) | 4.82 ± 0.23 | 4.79 ± 0.22 |
| Lead time (events before takeover) | 3.82 ± 0.07 | 3.85 ± 0 |
| Total tokens per run | 361.9K ± 4.5K | **220.5K ± 4.7K** (−39%) |
| Tokens per decision | 3,968 ± 12 | **2,391 ± 29** (−40%) |
| LLM calls per 100 events | **4.67** | 6.15 (includes the Librarian's Qwen calls) |
| Decision latency p50 / p95 | 11.1 s / 35.0 s | **6.4 s / 9.5 s** |

**Benign-friction check: FAIL.** Meko stepped up 4.0 more benign accounts a seed than the baseline (sd 3.9 over the 5 pairs; per seed 28/27, 24/24, 29/25, 29/19, 29/24). The check was fixed before the benchmark and is reported as it came out.

Where the gap comes from, worked out after seeing the results: two of the benign accounts are the travel decoys dc_01 and dc_02, users logging in from their own device in a new country. Meko stepped both up in every seed ("new country/ASN at unusual hour"); the baseline let them through in 9 of the 10 decoy cases (5 runs, 2 decoys each). Without those two accounts, Meko averages 25.8 and the baseline 23.6, so the decoys account for about half of the gap. The rest are borderline benign cases decided differently from run to run, mostly seed 4 (12 accounts stepped up by Meko only, 4 by the baseline only).

The same two decoys are the only campaigns Meko missed: counting them, Meko caught 13 of 15 in every seed (65 of 75) and the baseline 73 of 75: one decoy stepped up (dc_02, seed 2) and one missed attack. That attack is the fraud-ring return fr_01r on seed 4, allowed at confidence 0.72 about 20 minutes before its takeover; Meko stepped that login up in every seed.

**Returning attackers.** Meko blocked cs_01r, cs_02r and ls_01r on a fingerprint learned earlier in the same run, in all 5 seeds. fr_01r and ss_01r were stepped up before their takeover but not blocked. ss_01r can't be stopped by memory on this data ([methodology](docs/methodology.md#known-limits)). fr_01r was blocked in the Dec 8 gate run but not in any benchmark seed.

**Other notes**
- Meko's prompts are smaller, so its decisions are faster. Part of the baseline's latency is Groq's free-tier per-minute limit: its logs show 216–221 provider retries per run.
- Meko made about 60 `context_search` calls a seed: 6 had a medium match and the rest no match. The returning-attacker blocks come from fingerprints, which the Case Analyst lists with `memory_get_all` and matches locally, not from search.
- Some Meko retrievals timed out (1 in each of seeds 1–4, 3 in seed 5). The Case Analyst then decided without that context, flagged in its prompt; every one of those cases was still stepped up. Seeds 1–2's were `context_search` connection timeouts on the first case. In seeds 3–5 the first-case timeout matches a cold Meko client inside the 8 s search deadline (reproduced live, fixed after the benchmark in #29); seed 5's other two were single slow Meko Cloud calls.
- Explanation quality is about the same in both conditions and near the top of the scale, so it doesn't separate them. Qwen (`qwen/qwen3.8-27b`, a different family from the decider) scored 30 sampled decisions per condition on 4 criteria without seeing ground truth (`bench/judge.py`; scores in `bench/results/judge_*.csv`). Baseline / Meko: correct against the evidence 4.93 / 5.00, cites evidence 4.47 / 4.50, plain English 5.00 / 5.00, actionable 4.87 / 4.67. Only one decision was marked down for accuracy: a baseline STEP_UP (3 of 5) that said "multiple failed logins" where there were 2.

Reproduce:

```sh
uv run python -m bench.score --run-id <run_id>   # metrics for one run
uv run python -m bench.export                    # -> bench/results/summary.csv, runs.csv
uv run python -m bench.run_e2e --gate --with-baseline   # Phase 2 go/no-go: baseline run + Meko run
```

## Explain-a-decision study

_Pending: needs three people who have never seen the app._ Each explains one decision from the "Why?" view and must get it right in under 2 minutes.

**Protocol.** Open `/cases/<id>` for the person's case on a local stack loaded with Meko seed 5 (run `e2e_8a826c26`; a new `bench.run` reloads the data and removes it). Say only: "This is a fraud system's decision about one account. Tell me what it decided and why." Start the timer when the page is on screen and stop it when they finish. It counts as right if they give the action and the reason in the key below in their own words. Don't help; note where they got stuck.

The keys only use what the page shows. For benchmark cases the Why panel is built from Postgres (`postgres_fallback`, since benchmark runs don't record the analyst's conversation turns), so its verdict sentence and "what would change its mind" are templates; the reasons are in the evidence lines, the matched fingerprints and the timeline. The page shows only signals up to the decision, so what happened after it (such as 047's later payment to a new payee) is not part of the answer.

| Case | Decision | Right if they say |
|---|---|---|
| `c_e2e_8a826c26_041` (cs_01r, returning attacker) | BLOCK, 0.95 | blocked; a failed 2 a.m. login from a new network in the Netherlands, on a new device with a headless browser, matches a known attacker's fingerprint |
| `c_e2e_8a826c26_047` (fr_01r, fraud-ring return) | STEP_UP, 0.86 | asked for extra verification; a login from a new network and a new phone in Romania, after a login the day before from another new network at an unusual hour |
| `c_e2e_8a826c26_042` (dc_01, benign traveller) | STEP_UP, 0.55 | asked for extra verification; logins from a new network in Spain, one at an unusual hour (2 a.m.), with no attacker fingerprint |

| Person | Case | Time | Right? | Notes |
|---|---|---|---|---|
| 1 | 041 | | | |
| 2 | 047 | | | |
| 3 | 042 | | | |

## Run it locally

Requirements:
- Python 3.12 with [uv](https://docs.astral.sh/uv/), Node 22 or newer with pnpm, and Postgres 16 or newer.
- [Meko](https://docs.mekodata.ai/quick-start/) running locally on Apple Silicon or Linux, or a Meko Cloud account.

```sh
git clone https://github.com/why-aditi/Skill-Issue.git && cd Skill-Issue
cp .env.example .env            # fill in keys; see the comments in the file
make setup                      # deps (uv + pnpm), data (seed 42), DB create + migrate + load
make api                        # FastAPI on :8000
make web                        # Next.js on :3000 (second terminal)
```

Open http://localhost:3000 and press **Start run**.

`make data` reads the RBA CSV from `RBA_CSV_PATH`, by default `data/raw/rba-dataset.csv`. Download it from [Zenodo](https://zenodo.org/records/6782156) (1.1 GB zip, 9 GB unzipped); sampling streams it in about 4 minutes. If the CSV is missing, the script falls back to an RBA-shaped synthetic sample, so everything still runs.

Local Meko install (Apple Silicon, macOS 14 or newer):

```sh
curl -fsSL https://mekodata.ai/install.sh | sh
meko status        # wait for "Context engine ready"; MCP is at http://127.0.0.1:7777/mcp
```

| Command | Does |
|---|---|
| `make setup` | `install` + `data` + `load` in one go |
| `make test` | pytest (unit, API, simulator, bench). The full 5-day e2e test skips until the agent pipeline is wired |
| `make lint` | ruff + mypy (strict on `agents/`, `meko/`, `bench/`) |
| `make e2e` | Playwright UI tests (mocked API; run `pnpm build` in `web/` first) |
| `make smoke` | Postgres connect + API `/health` |

`NEXT_PUBLIC_API_URL` and `NEXT_PUBLIC_DEMO_TOKEN` are read when the web app is **built**, so set them before `pnpm build`.

## API

FastAPI, typed with Pydantic (`api/schemas.py`). Write endpoints need the `X-Demo-Token` header.

| Method | Path | Does |
|---|---|---|
| POST | `/runs` | Start a run: `{mode: meko\|baseline, seed, speed, demo}` |
| POST | `/runs/{id}/pause` · `/resume` · `/stop` | Control the simulator |
| GET | `/runs/{id}` | Status, progress, counters |
| GET | `/runs/{id}/stream` | SSE: `event`, `event_scored`, `signal_written`, `case_opened`, `decision`, `pattern_drafted`, `pattern_promoted`, `selflearn_result`, `day_end`, `run_end` |
| GET | `/cases` · `/cases/{id}` · `/cases/{id}/trace` · `/cases/{id}/artifact` | Case list, detail, plain-English trace, case file |
| POST | `/cases/{id}/confirm` · `/dismiss` · `/resume` | Analyst verdict; resume a killed workflow |
| GET / POST | `/patterns` · `/patterns/{id}/approve` · `/reject` | Approval queue |
| GET | `/metrics` · `/bench/summary` · `/selflearning` · `/health` | Dashboard data and status |

## Repo layout

```
agents/   LangGraph agents, scoring rules, prompts
meko/     typed Meko client (MCP), call logging, quota meter
llm/      LiteLLM router (Groq gpt-oss → Groq Qwen), disk cache
data/     RBA sampling, synthetic layers, campaign specs, loader
sim/      event bus + replayer
api/      FastAPI app, Postgres models, response contract, agent hooks
web/      Next.js console
bench/    metrics, baseline vs Meko export, e2e gate
kb/       fraud playbooks uploaded to the Meko knowledge base
tests/    pytest; Playwright tests live in web/tests/
docs/     architecture.md, methodology.md, build spec and phases
```

## Limits

- **Synthetic data.** The data is synthesized logins plus synthetic device, transaction and support layers, with 15 planted campaigns. That is good for a controlled comparison, but it is not proof of production performance.
- **Small scale.** There are only 5 returning attackers, so the headline number has wide error bars.
- **Run-to-run noise.** Borderline benign decisions change between runs of the same seed (21 and 28 step-ups in two runs), so friction is judged on means over seeds.
- **Meko adds friction for travellers.** Meko stepped up benign users on their own device in a new country in every seed, and stepped up more benign accounts than the baseline overall (27.8 vs 23.8), so the benign-friction check fails.
- **SIM swaps can't be stopped by memory.** A SIM-swap takeover happens on a support call, which has no infrastructure for a fingerprint to match. The system steps it up at the phone change instead.
- **Free tiers.** Groq's free tier allows about 200K tokens per key per day, so the benchmark runs 5 seeds per condition rather than 10, with a baseline seed on a day of its own and two Meko seeds per Meko day. It also rejected the uncapped baseline's largest prompts (23 of 91 baseline decisions fell back to STEP_UP in the gate run), so the baseline is capped at 3,500 tokens in the benchmark: at Meko's 6,000 a baseline seed needs about 590K tokens, more than a day's 400K. Meko's prompts average about 1.7K tokens. Meko Cloud's free tier caps conversation writes, searches and saved test prompts.
- **One decision model.** Every decision uses gpt-oss-120b on Groq's free tier; only the Librarian's fingerprint drafts use Qwen.
- **Thin baselines.** Sampled users average about 6 logins of history, so behavioural baselines, such as usual login hours, are thin.

## Team

- **Aditi** ([@why-aditi](https://github.com/why-aditi)): agents, Meko integration, benchmark.
- **Keshav** ([@keshav1441](https://github.com/keshav1441)): data pipeline, backend, frontend, hosting.
