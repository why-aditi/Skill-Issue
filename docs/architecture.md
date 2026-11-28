# Architecture

The [README](../README.md) gives the overview. This document covers the internals: how an event moves through the system, where state lives, and the contracts between components.

## Components

| Component | Code | Role |
|---|---|---|
| Event schema | `data/schema.py` | One `Event` shape for all four channels (`login`, `device`, `txn`, `support`). `truth` is the ground truth; agents never see it. |
| Data pipeline | `data/` | `sample_rba.py` samples 300 users from the RBA CSV. `synthesize.py` adds the device, transaction and support layers and plants 15 campaigns from `campaigns.yaml`. `load.py` loads Postgres. |
| Event bus | `sim/bus.py` | In-process asyncio pub/sub. It keeps the run's history, so an SSE client that connects late still gets the whole run in order. |
| Replayer | `sim/replayer.py` | Replays events by `ts` at 1x–500x (`speed=0` is instant). Supports pause, resume and stop. Awaits an `on_event` hook per event, then publishes `event`, `day_end` and `run_end`. |
| Agents | `agents/` | Four rule-based signal agents, the LLM Case Analyst and the LLM Pattern Librarian. |
| Meko client | `meko/` | Typed wrappers for every Meko tool. Each call is logged to `meko_calls`, which also drives the quota meter. |
| LLM router | `llm/` | LiteLLM fallback chain Groq → Mistral → Groq Qwen. Adds a SQLite disk cache, a token bucket per key, and logging to `llm_calls` plus `track_token_usage`. |
| API | `api/main.py` | FastAPI REST plus one SSE stream. Response models are in `api/schemas.py`. |
| Agent hooks | `api/hooks.py` | The seam between the API and the agents. Each hook is a typed no-op until the agent code fills it. |
| Web | `web/` | Next.js 15 console. `web/lib/types.ts` mirrors `api/schemas.py`. |
| Benchmark | `bench/` | `score.py` computes metrics, `export.py` aggregates results to CSV, and `run_e2e.py` runs a full run plus the go/no-go gate. |

## LLM models (pinned)

| Order | Provider | Model | Used for |
|---|---|---|---|
| 1 | Groq | `openai/gpt-oss-120b` | Case Analyst and Librarian; every benchmark call, in both conditions |
| 2 | Mistral | `mistral-small-2603` | Live-demo fallback |
| 2 | Mistral | `mistral-medium-2604` | Fingerprint drafting fallback; benchmark explanation judge (a different family from the decider) |
| 3 | Groq | `qwen/qwen3.8-27b` | Last-resort fallback (separate per-model Groq quota) |
| dev | Groq | `openai/gpt-oss-20b` | Unit tests and prompt iteration |

**Change from the spec (Nov 28, 2026).** Groq no longer serves `llama-3.3-70b-versatile` or `llama-3.1-8b-instant`, Mistral has no `mistral-large`, and GitHub Models was retired on July 30, 2026. Model availability was checked against each provider's model list with our keys. Groq free tier per model: 30 req/min, 1,000 req/day, 8K tokens/min, **200K tokens/day** per org. The token cap, not the request cap, limits benchmark runs.

## One event, end to end

1. `POST /runs` creates a `runs` row and starts the replayer as a background task. Only one run can be active at a time; a second request gets 409.
2. For each event, the replayer awaits `hooks.pipeline(run_id, mode, bus)`, which returns the per-event coroutine.
3. The signal agent for the event's channel scores it from rules (spec §7) and the user's profile in `users`. If the base score is 0.2 or more, the agent first runs a `context_search` on `si-patterns`. That search is cached per (ASN, IP /24, UA family, device) per simulated hour. A promoted fingerprint match adds a boost: 0.35 × quality in the High band (0.75 or more), or 0.15 × quality in the Mid band (0.50–0.75).
4. The score is written to `scores` and published as `event_scored`. If the final score is 0.4 or more, the agent also writes a risk-signal memory to `si-signals` and publishes `signal_written`.
5. Account risk is `1 − Π(1 − finalᵢ)` over the account's signals in the last 24 hours. When it reaches 0.6, a `cases` row is opened and `case_opened` is published.
6. The Case Analyst runs gather → retrieve → decide → record. It writes a `decisions` row and publishes `decision`. For any action other than ALLOW, it also stores a case file as a Meko artifact. If the JSON is still invalid after one retry, the action defaults to STEP_UP and the trace is flagged `llm_error`. It never silently allows.
7. When a case is confirmed (from ground truth in benchmark mode, or by the analyst in the UI), the Librarian drafts or updates a fingerprint and publishes `pattern_drafted`. Approval calls `memory_promote` and publishes `pattern_promoted`.
8. At each `day_end`, the Librarian's night shift runs the self-learning loop. Before/after scores go to the `selflearning` table and are published as `selflearn_result`.

## Where state lives

**Postgres holds transactional state; Meko holds knowledge.** Postgres stores only the Meko IDs that link the two.

| Postgres table | Holds |
|---|---|
| `users` | Baseline profile from 30-day history (home country, usual ASNs, UA families, devices, login hours, average transaction amount) |
| `events` | The replayable stream, with `truth` stored as JSONB |
| `scores` | Every deterministic score per run (base, boost, final, features, matched pattern IDs) |
| `cases`, `decisions` | One case per account that crosses the threshold, and the decision on it, with its Meko conversation ID, artifact hash, tokens and latency |
| `patterns` | Approval-queue mirror (draft / approved / rejected / promoted). The fingerprint text itself lives in Meko. |
| `runs`, `metrics` | Benchmark runs and computed metrics per run and per day |
| `llm_calls`, `meko_calls` | Token accounting and Meko quota meter |
| `selflearning` | Night-shift before/after scores |

Migrations are in `alembic/`. Locally every DB session runs in UTC, so simulated times serialize as `Z` whatever the host's timezone. The demo uses an AMP Postgres database in the `si-ops` datapack.

| Meko datapack | Written by | Read by |
|---|---|---|
| `si-signals` | Signal agents | Case Analyst |
| `si-patterns` | Librarian (drafts are private; promoted fingerprints are shared) | Signal agents, Case Analyst |
| `si-playbooks` | Humans, plus Librarian gap fills | Case Analyst, Librarian |
| `si-ops` | Case Analyst (conversations, artifacts) | UI, judges |

**Memory isolation.** A Meko `agent_id` labels the trace but does not isolate memory: `memory_search` returns the current user's memories from every agent namespace. Isolation therefore comes from two Meko identities:
- **librarian** (owner of `si-patterns`) runs the Librarian and the Case Analyst.
- **field** (contributor) runs the four signal agents. It sees only its own memories plus promoted fingerprints.

If contributor isolation turns out not to hold, the fallback is a separate `si-patterns-draft` datapack that only the Librarian joins.

## Contracts

### Agent hooks (`api/hooks.py`)

| Hook | Called from | Expected behaviour |
|---|---|---|
| `pipeline(run_id, mode, bus)` | `POST /runs` | Returns the per-event coroutine, or `None` if not wired yet. While it returns `None`, the e2e test skips. |
| `meko_trace(case_id, meko_conversation_id)` | `GET /cases/{id}/trace` | Trace from the Meko conversation. If it returns `None`, the API builds a plain-English trace from Postgres. |
| `case_artifact(case_id, meko_artifact_hash)` | `GET /cases/{id}/artifact` | Case file via `artifact_get`. The fallback is a JSON case file built from Postgres. |
| `on_verdict(case_id, "confirmed"\|"dismissed")` | `POST /cases/{id}/confirm\|dismiss` | Feeds the Librarian. |
| `resume_case(case_id)` | `POST /cases/{id}/resume` | Resumes from the last conversation turn without repeating LLM calls. Returns 501 until wired. |
| `promote_pattern` / `reject_pattern` | `POST /patterns/{id}/approve\|reject` | `memory_promote` / `memory_delete_by_id` |
| `meko_status`, `quota` | `GET /health` | Meko reachability and remaining quota |

### SSE stream (`GET /runs/{id}/stream`)

Each frame is `event: <name>` followed by `data: <json>`. Every payload has a model in `api/schemas.py:SSE_PAYLOADS`, and `tests/test_api.py` checks each frame against it. The pipeline must publish with `bus.publish(name, Model(...).model_dump(mode="json"))`.

`truth` is stripped unless the client asks with `?reveal=1`. A heartbeat comment is sent every 15 seconds.

Agent names in `scores.agent` and in payloads must be one of `login_sentinel`, `device`, `transaction`, `support_channel`, `case_analyst`, `librarian`.

### Write endpoints

Write endpoints require the `X-Demo-Token` header: a missing token gets 401 and a wrong one gets 403. CORS is limited to `WEB_ORIGIN`.

## Demo mode

`POST /runs {demo: true}` loads a frozen seed and replays at a fixed speed. It serves LLM answers only from the disk cache, so the live link makes zero live LLM calls and every recording is identical. *(Phase 6.)*
