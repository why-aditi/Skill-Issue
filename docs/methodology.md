# Benchmark methodology

**Claim under test:** with shared, governed memory through Meko, the same agents stop returning attackers outright (BLOCK on the fingerprint learned from their first visit, where that first visit only got STEP_UP), without adding friction for normal users, with equal or better accuracy, for fewer tokens.

The claim used to be "catch returning attackers earlier". On our data every original campaign is already caught at its first event, so a return cannot be caught any sooner, and lead time is at its maximum in both conditions. What memory changes is the action: a STEP_UP is friction that a SIM-swap attacker can pass, a BLOCK stops them. Lead time is still reported, but it is no longer the headline (Dec 2026).

## Conditions

| | Baseline | Meko |
|---|---|---|
| Agents, rules, weights, prompts, model | identical | identical |
| Context for the Case Analyst | All of the account's events, every prior signal and the full playbook text, stuffed into the prompt and cut to 3,500 input tokens in the benchmark (see "Baseline prompt cap" below). Cut first: events older than Meko's 48 h window, oldest first; then playbook sections, keeping the false-positive guide longest and the step-up policy next (its rules are also in the system prompt); then signals; then the recent events. A cut prompt is flagged in it and on the decision | The last 48 h of events, the account's signals in the 24 h risk window, the fingerprints in `si-patterns` that match the latest login's infrastructure, the top playbook passages from one `context_search`, and one line of counts over the 48 h events (logins, payments, new payees, contact changes, password resets, new devices; see "Meko account-activity line" below); capped at 6,000 input tokens. No raw event list |
| Cross-agent learning | none: each agent sees only its own history | promoted fingerprints shared through `si-patterns` |
| Pattern boost | off | on |
| Meko | — | Meko Cloud (`mcp.mekodata.ai`) |

**Optional ablation:** Meko with retrieval but no promotion. It separates the value of retrieval from the value of shared memory.

### Why this is fair

The only thing that changes is how context reaches the Case Analyst, and whether what one agent learns reaches the others. The data, the rules and the model are identical in both conditions.

- **Same decision model.** Every decision, in both conditions, comes from the Case Analyst on Groq `openai/gpt-oss-120b` at temperature 0. The Librarian, which only runs in the Meko condition, drafts fingerprints with Groq `qwen/qwen3.8-27b` (the large tier's first choice, at temperature 0.2). It writes memory, never decides a case. `bench/run.py` holds each agent to its own tier's first choice (`EXPECT_BY_AGENT`): a run with any other answering model, or any fallback, is marked invalid and rerun.
- **Comparable prompt budget.** The baseline gets at most 3,500 input tokens per decision and Meko at most 6,000. Meko's prompts average about 1.7K tokens, so its cap rarely binds and the baseline still gets about twice Meko's typical context (see below).
- **Real token counts.** The LLM disk cache is cleared between conditions. Cache hits are logged with their original token counts, so the totals stay honest.
- **No human in the loop.** In benchmark mode the Librarian auto-approves drafts from ground-truth cases after 2 hours of simulated time.

### Baseline prompt cap

Uncapped, the baseline prompt was the account's whole history plus all of `kb/` (close to 6,000 tokens of playbook text on its own, by our estimate). On Groq's free tier about a quarter of baseline requests were over the model's per-request token limit ("Request too large"). Those cases fell back to STEP_UP, which made every baseline run invalid under `bench/run.py` and stopped its loop, and the forced STEP_UPs inflated the baseline's benign count, which flattered Meko on the benign check. So the baseline is capped. The first cap was Meko's 6,000 input tokens, but every baseline call fills the cap (about 6.1K tokens a call, about 96 calls a seed, so about 590K tokens), more than the 400K a day our two free-tier keys allow. The baseline cap is therefore 3,500 (the default; `SI_BASELINE_PROMPT_TOKENS` overrides it), about 345K tokens a seed; about 4K is the most that fits in a day, with no margin. At 3,500 a baseline prompt keeps the system prompt, the profile, the last 48 h of events, the account's signals and the whole false-positive guide (travel, VPNs, shared devices, new phones, explainable payments), plus as much of the step-up policy as fits; older history and the attack-typology and fraud-ring guides are cut. The false-positive guide is kept before the step-up policy because the system prompt already states the step-up rules, and because it is what keeps benign users from a step-up: cutting it would inflate the baseline's benign count and flatter Meko on the benign check. Meko keeps its 6,000 cap; its prompts average about 1.7K tokens. The account profile (usual countries, networks, devices) is always in the prompt, so cutting older raw events loses less than it seems. The cap is recorded in `runs.config.baseline_prompt_tokens`. With a paid Groq tier the cap can be lifted (`SI_BASELINE_PROMPT_TOKENS=128000`); results from capped and uncapped baselines are not comparable.

### Meko account-activity line

Meko mode shows no raw event list (§7.5), only signals, and an event that scores under the signal threshold never becomes one. A usual-size payment to a known payee is such an event. So Meko could see that a login was risky but not that nothing risky followed it, which is what the policy says to judge a takeover on ("Takeover shows in what happens after the login"). On seed 1 this cost Meko both travel decoys. Each case opens on the traveller's second login, after a usual-size payment to a known payee. The baseline, which sees the raw events, allowed both (confidence 0.82–0.85). Meko stepped both up at 0.55, citing only the new country, ASN and hour, and the policy pairs confidence under 0.6 with STEP_UP.

From the Meko seed 1 rerun (Dec 11) on, the Meko prompt has one `account_activity` line (`agents.prompts.activity_summary`), built in code, not by an LLM, from the same 48 h of events the case gathered, up to the case. It holds counts only, for example: "3 successful logins, no failed logins; 1 payment or transfer (largest 0.9x the usual amount); no new payees; no test-size payments (under 2); no payments over 3x the usual amount; no contact changes; no password resets; every device in the profile; no support contacts". The thresholds are the transaction scorer's. There are no verdict words, and it is about 80 tokens and never cut. The baseline prompt is unchanged, since it already shows these events. `runs.config.meko_activity_summary` records whether a Meko run had the line; `SI_MEKO_ACTIVITY_SUMMARY=0` turns it off to reproduce earlier Meko runs.

The change was made after Meko seed 1, the only Meko run so far, and before any other seed. Meko seed 1 is rerun with the line. `bench.run` counts a Meko record only if it carries `meko_activity_summary: true`, so the first run, e2e_391632bd, stays on disk for reference but is left out of the results, and the resumable command reruns that seed. All 5 reported Meko seeds run the same code.

## Runs

- **5 seeds per condition, the same seed list for both** (seeds 1–5), done Dec 9–17 as scheduled below, every run valid (the Meko seed 1 rerun took the spare day). Results: [README § Benchmark results](../README.md#benchmark-results). A seed varies event jitter and benign noise, never the campaigns.
- **Full 5-day replay per run** of about 1,950 events: 300 users and 15 planted campaigns, 5 of them returning attackers (see [README § Data](../README.md#data)).
- **Baseline days and Meko days on the free tier.** Groq's free tier allows about 200K gpt-oss-120b tokens per key per day, 400K on our two keys; the Librarian's Qwen calls count against Qwen's own daily limit. A baseline seed at the 3,500 cap uses about 345K gpt-oss tokens (about 96 calls), so it needs a day to itself. A Meko seed uses about 180K gpt-oss tokens (plus about 19K Qwen), so two fit in one day. Each Meko day also uses about 60 Field-key searches. The schedule:

  | Day | Runs |
  |---|---|
  | Dec 9 | Meko seed 1 (without the account-activity line; superseded) |
  | Dec 10 | baseline seed 1 |
  | Dec 11 | Meko seeds 1 (rerun, with the line) and 2 |
  | Dec 12 | baseline seed 2 |
  | Dec 13 | baseline seed 3 |
  | Dec 14 | Meko seeds 3 and 4 |
  | Dec 15–16 | baseline seeds 4 and 5 |
  | Dec 17 | Meko seed 5 |
 Nothing else runs on Groq on benchmark days (no demos, no gate reruns). A run that hits the limit stops at that call and is rerun the next day (`RunAborted`). Groq's per-minute limit (about 8K tokens per key) only slows a run: the router tries the other key, then backs off 8/16/32 s.
- **Meko searches:** about 40 Field-key `context_search` calls per Meko seed, so about 200–250 for 5 seeds with reruns. Baseline seeds make none.

## Metrics, as implemented in `bench/score.py`

Escalation means a decision of STEP_UP or BLOCK.

| Metric | Definition |
|---|---|
| Caught before takeover | Attack campaigns with an escalation on one of the campaign's victims after the campaign's first event and strictly before its takeover point, divided by the number of attack campaigns |
| Lead time | For a caught campaign: the number of the campaign's events from the first escalation up to and including the takeover point (so it is at least 1). A missed campaign scores 0. Higher is better. |
| Returning attackers stopped by memory (headline) | Returning campaigns (`returns_of` in `data/campaigns.yaml`) that meet all five rules under "Scoring rules" below, out of 5 |
| Returning-attacker lead time | Lead time over the 5 returning campaigns. Reported, not gated: it cannot improve on an original caught at its first event |
| False positive rate | Benign accounts that were escalated (STEP_UP or BLOCK), divided by benign accounts with any case. An account is benign if it has no attack event. Still reported with step-ups counted, even though the gates only limit blocks |
| Benign accounts blocked; benign accounts stepped up or blocked | Counts over all benign accounts (244–251 a seed on seeds 1–5), Meko and baseline side by side |
| Decision quality | Agreement with ground truth, plus a 1–5 explanation score from Qwen (`qwen/qwen3.8-27b` on Groq, called without fallback) on a fixed rubric over 30 sampled decisions per condition. The judge is a different model family from the decider. `bench/judge.py`, sample seed 0; results: baseline 4.82 ± 0.23, Meko 4.79 ± 0.22 |
| Tokens per decision; total tokens; LLM calls per 100 events | From `llm_calls`, every agent of the run. Meko's totals include the Librarian's Qwen drafting (about 19K of about 196K tokens and 28 of 119 calls on Meko seed 1), so "fewer tokens" is measured against everything Meko spends |
| Latency p50 / p95 per decision | From `decisions` |
| Meko searches by match band | From `meko_calls`: high ≥ 0.75, medium 0.50–0.75, low < 0.50, none |
| Per-day lead time | Lead time grouped by the takeover day; this should rise on Days 3–5 for Meko only |

Results are reported as mean ± std across the seeds where both conditions have a valid run (paired by seed).

`bench/export.py` writes:
- `bench/results/summary.csv`, one row per metric with baseline and Meko mean, std and n. The Results screen reads this file.
- `lead_time_by_day.csv` and `runs.csv`.

## Acceptance thresholds (`bench/run_e2e.py`, `bench/run.py`)

| Check | When | Pass if |
|---|---|---|
| Phase 2 go/no-go (`--gate`) | Dec 3 | ≥ 10 of 15 caught; ≥ 3 of 5 returning attackers stopped by memory; ≤ 3 benign accounts **blocked**; < 150 LLM calls in the Meko run (cache hits don't count). Benign accounts stepped up or blocked are reported next to the baseline run's, not gated (see below) |
| Spec §13 end-to-end (nightly) | every night | ≥ 12 of 15 caught; ≤ 2 benign accounts **blocked**; all 5 returning attackers stopped by memory; benign step-ups reported, not gated |
| Benign friction (`bench/run.py`, `benign_check.json`) | after the 5 + 5 seeds (more if run) | Mean benign accounts stepped up or blocked with Meko ≤ the baseline's mean, over the seeds with a valid run of both conditions (paired by seed) |

Both checks need a baseline run to compare with: `--with-baseline` replays one first (Groq only, no Meko searches), or `--baseline-run-id` uses a stored one. Without one, the check fails.

Why step-ups no longer count against the gate: almost all of them are one case, a login from a new ASN and a new device (signal 0.40, risk 0.64), where the analyst asks for MFA. That is defensible banking behaviour, and it is the same signal that catches our attacks at their first event. Requiring a second independent signal before opening a case removes them, but the dry run (`bench/dry_gate.py`) showed it loses the SIM-swap and stuffing catches. So blocks are limited in absolute terms, and step-ups are limited relative to the baseline: memory must not add friction for normal users. In run e2e_36251df1, 50 of 247 benign accounts (about 20%) were stepped up and none was blocked.

Why the step-up comparison is over seeds, not one run: the Case Analyst re-decides borderline benign cases differently on every run. Each run's case ids are new, so no prompt is served from the cache, and gpt-oss on Groq at temperature 0 still varies on cases near the 0.6 confidence line. Runs e2e_b7053068 and e2e_97e8a597 had the same cases, trigger events and risk at open for every benign account, yet 21 and 28 benign accounts were stepped up. The 14 accounts that changed had signals-only prompts, with no playbook passage or fingerprint, and confidence between 0.40 and 0.85. A single run against a single baseline run would pass or fail on that noise, so the binding check compares means over the paired seeds (5, or more if days allow), each with its own baseline run.

Scoring rules for these checks:
- **The 15 campaigns** are the 13 attack campaigns plus the 2 benign-travel decoys. A decoy counts as caught when none of its users is escalated.
- **"Stopped by memory"** (`bench/run_e2e.py`, `ReturnResult`): a returning campaign counts when all five hold:
  1. Its original was not blocked (no BLOCK on the original's victims between the original's first and last event), **or** every BLOCK on the original was memory's doing within the original itself: the fingerprint reason, on a fingerprint learned in this run from a *different* victim of the same original. This is the fraud-ring case: the ring's first victims teach the fingerprint that blocks its later victims, so the original is already stopped by memory and the return is blocked on the same fingerprint (Dec 2026).
  2. The return got a BLOCK on one of its victims after its first event and strictly before its takeover point.
  3. That BLOCK's recorded reason (`decisions.block_reason`, set by the code-level policy check `case_analyst.block_reason`) is the promoted High-band fingerprint, not money movement.
  4. One of that BLOCK's matched fingerprints (`decisions.matched_pattern_ids`) was learned **in this run** from a case on the original's victims (`patterns.source_case_ids` → `cases` of this run). A promoted fingerprint left in Meko by an earlier run does not count.
  5. In the baseline run, the same return was not blocked, and when rule 1 passed on its second branch, the original was not blocked either. If the baseline blocks them too, the improvement is not coming from memory.
- **Decision rows from before migration 0002** have no `block_reason`, so a return blocked in such a run is reported as "reason not recorded" and does not count.
- **"Caught earlier"** is still printed for information: the returning campaign needed strictly fewer of its own events before its first escalation than its original did. An original caught on its very first event cannot be beaten, which is why it is not gated.

## Reproduce

```sh
make setup                                        # deps, data (seed 42), DB
uv run python -m bench.run_e2e --gate --with-baseline   # baseline run, Meko run, go/no-go
uv run python -m bench.run_e2e --gate --run-id <meko_run> --baseline-run-id <baseline_run>  # rescore stored runs
uv run python -m bench.score --run-id <run_id>    # metrics for a run
uv run python -m bench.export                     # aggregate -> bench/results/*.csv
```

The 5 + 5 seeds on the schedule above, resumable (a seed with a valid record is skipped, so the same command picks up the next seed): one baseline seed on a baseline day, two Meko seeds on a Meko day (one on Dec 17).

```sh
uv run python -m bench.run --mode baseline --seeds 1..5 --max-runs 1   # baseline day; cap 3,500 (default)
uv run python -m bench.run --mode meko --seeds 1..5 --max-runs 2 --playbook-search field --playbook-datapack si-playbooks   # Meko day
```

`bench.run` sets the same environment as `bench.run_e2e`: no night-shift playbook uploads (`SI_PLAYBOOK_WRITES=0`), only fingerprints learned in the run (`SI_FINGERPRINTS_THIS_RUN=1`) and no per-step conversation turns. A value already set in the environment wins, and each run record keeps the values it ran with under `env`. A run stops at its first LLM call that can't be answered (Groq's daily token limit is the usual cause): it is invalid from that call on, so the rest of the replay would only spend Meko searches and Groq tokens. Its record has `aborted` set and no scores, and the next invocation reruns that seed. A failed Meko retrieval (a `context_search` or `memory_get_all` timeout or error) doesn't stop the run: the Case Analyst decides that case without the missing context, flagged in its prompt. Each record counts these failures under `meko_retrieval_errors`, with case id and error type in `meko_retrieval_failures`. Records from before Dec 11 don't have these fields; Meko seeds 1 and 2 had one `context_search` ConnectTimeout each, on the first case (cs_01), which still got STEP_UP.

## Known limits

- **Synthetic data.** The logins are sampled from the RBA dataset, a synthesized release modelled on a real SSO service. The device, transaction and support layers and the 15 campaigns are generated by our own scripts. This makes the comparison controlled, but it is not evidence of production performance.
- **Small campaign count.** With only 5 returning attackers, the headline metric has wide variance. That is why we report std and per-campaign results, not just means.
- **Lead time saturates.** Every original is caught at its first event, so returning-attacker lead time cannot separate the conditions on this data. See the claim above.
- **Meko search budget.** Meko Cloud counts retrievals, and a key has 1,000 for its lifetime. To fit several seeds, the Case Analyst makes at most one `context_search` per case (playbooks, cached per run, simulated day and query). It takes the account's signals from the run itself and lists fingerprints with `memory_get_all` once per simulated hour, matching them locally. On the synthetic data, a full replay went from 172 retrievals to 42. Fewer weak searches also gives the Librarian's night shift fewer gaps to fill. The quota is per key, so the playbook search can run on the field key instead (`--playbook-search field`, or `SI_PLAYBOOK_SEARCH=field`) once the librarian key's is spent. On Meko Cloud a contributor got 0 hits on knowledge-base documents the pack's owner uploaded (Dec 2026), so the field key may need a playbooks pack it owns, with `kb/` uploaded under the field key (`--playbook-datapack`, or `SI_PLAYBOOK_DATAPACK`). `python -m bench.playbooks` searches, resets and uploads a playbook pack under either key; a reset finds documents through search hits, so it costs searches. Its weak searches then go to the field key's log, which the night shift doesn't read.
- **Gate runs leave the playbooks alone.** `bench.run_e2e` turns off the night shift's playbook uploads (`SI_PLAYBOOK_WRITES=0`; `--playbook-writes` turns them back on). The gaps are still recorded, as `skipped`, and fingerprint fills still run. With uploads on, one run wrote 31 sections to dev-playbooks, so the next run read a different knowledge base and dev-playbooks needed a reset before every run.
- **Unchecked fills.** Meko keeps at most 50 saved test prompts per datapack, and `selflearning_verify` saves one per replay. Once a datapack is full (`LIMIT_REACHED`), the fill already uploaded is recorded as `unverified`. The night shift then skips playbook fills on that datapack (`unverifiable`) until it is reset, rather than adding text nothing checks. Fingerprint fills still go in, recorded as `unverified`, since they come from confirmed cases.
- **Single-victim originals teach memory only during the return.** A fingerprint is promoted only after confirmed cases on 2 different accounts, or 1 with an attack-IP flag (§7.6). An original with one victim and no flagged IP leaves only a draft, so the return's first case, on a new victim, is the second confirmed account: it gets STEP_UP, and the fingerprint is promoted just after it. On the synthetic data this applies to ls_01 and ss_01.
  - **Low-and-slow (ls_01r) can still be stopped.** Its next login matches the new fingerprint at the High band before the takeover. An account normally gets one case per 24 h, so in run e2e_b7053068 that match opened no case. Since Dec 2026 the pipeline follows the policy's "Escalation within one account": after a STEP_UP, an event on a promoted High-band fingerprint opens one more case in the window (`Pipeline.escalate`, at most once per account per window).
  - **SIM swap (ss_01r) cannot be stopped by memory under rule 2.** Its takeover point is the third support call, before the attacker's first login. Support events carry no ASN, IP prefix, UA family or device, which are the only fields a fingerprint matches on, so no fingerprint can match before the takeover. The system still steps up at the phone-number change, before the takeover, which is the policy's earliest safe point for a SIM swap. Stopping it by memory would need a fingerprint of the support call itself (caller mismatch, urgency phrases, phone change). So 4 of 5 is the most this rule can reach on the synthetic data.
- **Victims, not cases.** The aggregator opens one case per account per 24 h, so a low-and-slow attack that spans two days gave one victim 2 cases, which used to be enough to promote (ls_02 on the synthetic data). Promotion now counts distinct accounts. Drafts written before this change, which don't record their accounts, fall back to the case count until a new case is merged into them.
- **Promoted fingerprints outlive runs.** Meko cannot delete a promoted memory over MCP, and a delete in the web UI leaves it in the `memory_get_all` listing, so fingerprints promoted in one run are still listed in the next. In run e2e_e7291910 they blocked four originals on day 1, so no return could count (rule 1). `bench.run_e2e` therefore sets `SI_FINGERPRINTS_THIS_RUN=1`: the pattern check and the Case Analyst use only promoted fingerprints that the run itself drafted (`patterns.features.run_id`). For the same reason, the Librarian doesn't merge a gate run's confirmed case into an earlier run's fingerprint: the merged fingerprint would keep the earlier run's id and stay hidden from the run that learned it, so it drafts a new one. Other runs, such as the demo, keep memory across runs.
- **Capped baseline.** The baseline sees 3,500 tokens per decision, not the whole history or all of `kb/` (see "Baseline prompt cap"). That is about twice Meko's typical prompt, but it cuts older history, the attack-typology and fraud-ring guides and, for cases with many recent events, most of the step-up policy (whose rules the system prompt repeats). A stronger baseline with the full history needs a paid Groq tier.
- **Meko condition changed after seed 1.** The account-activity line was added after the first Meko run, prompted by its two travel-decoy step-ups (see "Meko account-activity line"). Meko seed 1 is rerun so every reported Meko seed has it, but the fix was chosen after seeing one seed's results. It gives Meko counts over events the baseline already sees in full, not new data.
- **Travellers on their own device.** Meko stepped up both travel decoys (dc_01, dc_02: known device, new country) in all 5 seeds, giving "new country/ASN at unusual hour"; the baseline allowed them in 9 of the 10 decoy cases (5 runs, 2 decoys each). This costs 2 of the 15 campaigns and 2 benign step-ups a seed, about half of Meko's +4.0 over the baseline in the benign-friction check, which fails (27.8 vs 23.8). The decoy-free breakdown (25.8 vs 23.6) was worked out after seeing the results; the check itself was not changed.
- **Retrieval timeouts.** The Case Analyst's Meko retrievals have an 8 s deadline. In seeds 1–4 one timed out per run, always on the first case (seeds 1–2: `context_search` connection timeouts); seed 5 had three. In seeds 3–5 the first-case timeout matches the librarian client's cold start, reproduced live (`datapack_list` about 8.5 s plus `conversation_create` about 2.6 s on Meko Cloud) running inside that deadline; since Dec 17 the pipeline opens the client on its first event (`Pipeline.warm_librarian`, after the benchmark). Seed 5's other two were single `memory_get_all` calls over 8 s. Every timed-out case was still stepped up.
- **One decision model.** All decisions come from gpt-oss-120b, so results may not transfer to other models. The Librarian's fingerprint drafts come from Qwen; the fingerprint fields the pattern check matches on (ASN, IP prefix, UA family, device) are set in code, not by the model.
- **Thin baselines.** Sampled users average about 6 history logins, so behavioural features such as usual login hours are noisy for benign users.
