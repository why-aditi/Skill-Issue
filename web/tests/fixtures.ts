import { test as base, expect, type Page, type Route } from "@playwright/test";
import type { BenchSummary, CaseDetail, CaseSummary, CaseTrace, Event, Health, PatternOut, RunStatus, ScoreOut, SelfLearnOut, SseName, SsePayloads } from "../lib/types";

export const API = "http://localhost:8000";

export const health: Health = { ok: true, postgres: true, meko: "ok", llm: { groq: "ok" }, quota: { librarian: 900 }, demo_mode: true };

const ev = (id: string, type: Event["type"], user: string, ts: string, campaign: string | null = null): Event => ({
  event_id: id, ts, day: 1, type, user_id: user, ip: "203.0.113.9", asn: 64500, country: "NL", ua_family: "Chrome",
  device_fp: "fp_1", rtt_ms: 40, payload: {}, truth: { campaign_id: campaign, is_attack: !!campaign, is_takeover_point: false },
});

export const events: Event[] = [
  ev("ev_000001", "login", "u_4821", "2026-01-01T09:00:01Z", "camp_1"),
  ev("ev_000002", "device", "u_4821", "2026-01-01T09:00:05Z"),
  ev("ev_000003", "txn", "u_1002", "2026-01-01T09:01:00Z"),
  ev("ev_000004", "support", "u_2001", "2026-01-01T09:02:00Z"),
];

const score: ScoreOut = { event_id: "ev_000001", agent: "login_sentinel", base_score: 0.62, pattern_boost: 0.2, final_score: 0.82, features: {}, matched_pattern_ids: ["pat_1"] };

export const caseSummary: CaseSummary = { case_id: "case_1", run_id: "run_1", user_id: "u_4821", opened_at: "2026-01-03T10:15:00Z", day: 3, risk_at_open: 0.82, status: "decided", action: "STEP_UP", matched_pattern_ids: ["pat_1"] };

export const runStatus = (events: number, state: RunStatus["state"] = "running"): RunStatus => ({
  run_id: "run_1", mode: "meko", seed: 42, state, day: 1, sim_time: "2026-01-01T09:00:00Z", progress: events / 100,
  counters: { events, signals: Math.floor(events / 4), cases: 1, decisions: 1, llm_calls: 3, meko_calls: 7 },
});

const decision: CaseDetail["decision"] = { decision_id: "dec_1", action: "STEP_UP", confidence: 0.91, decided_at: "2026-01-03T10:15:04Z", meko_conversation_id: "conv_1", meko_artifact_hash: "abc", tokens_in: 1800, tokens_out: 220, latency_ms: 2100 };

const frame = <K extends SseName>(name: K, data: SsePayloads[K]) => `event: ${name}\ndata: ${JSON.stringify(data)}\n\n`;
export const sseBody = [
  ...events.map((e) => frame("event", { ...e, truth: undefined })), // truth stripped, as without ?reveal=1
  frame("event_scored", score),
  frame("signal_written", { event_id: "ev_000001", user_id: "u_4821", agent: "login_sentinel", final_score: 0.82, meko_memory_id: "mem_9" }),
  frame("case_opened", caseSummary),
  frame("decision", { ...decision!, case_id: "case_1", user_id: "u_4821" }),
  frame("run_end", { state: "finished", events: 4 }),
].join("");

export const draft: PatternOut = { pattern_id: "pat_2", meko_memory_id: "mem_2", status: "draft", source_case_ids: ["case_1"], features: { text: "ASN 64500 + headless UA + reset within 5 min", asn: 64500 }, approved_by: null, approved_at: null, used_by_agents: 0 };
export const promoted: PatternOut = { ...draft, pattern_id: "pat_1", meko_memory_id: "mem_1", status: "promoted", source_case_ids: ["case_0"], approved_by: "analyst", approved_at: "2026-01-01T12:00:00Z", used_by_agents: 3 };

export const caseDetail: CaseDetail = {
  ...caseSummary,
  profile: null,
  events: events.slice(0, 2),
  signals: [score],
  matched_patterns: [promoted],
  decision,
  takeover_lead_events: 4,
};

export const trace: CaseTrace = {
  verdict_sentence: "Stepped up: same attacker as 3 confirmed takeovers on Day 1, now trying account u_4821.",
  evidence: [
    { text: "Login from ASN 64500, never seen for this user", source_kind: "event", source_id: "ev_000001" },
    { text: "Login Sentinel scored 0.82 with fingerprint boost", source_kind: "signal", source_id: "ev_000001" },
    { text: "Matches promoted fingerprint pat_1", source_kind: "fingerprint", source_id: "pat_1" },
  ],
  steps_considered: ["Search shared fingerprints", "Compare to profile"],
  what_would_change_my_mind: "A login from a known device in the home country.",
  cost: { tokens: 2020, meko_searches: 2, latency_ms: 2100 },
  technical: { prompt_hash: "deadbeef" },
  llm_error: false,
};

export const selflearn: SelfLearnOut[] = [{ day: 2, query: "headless chrome reset burst", gap_kind: "missing_fingerprint", score_before: 0.31, score_after: 0.82, verdict: "verified" }];

export const bench: BenchSummary = {
  rows: [
    { metric: "caught_before_takeover", baseline_mean: 0.4, baseline_std: 0.05, meko_mean: 0.87, meko_std: 0.04, n_baseline: 10, n_meko: 10 },
    { metric: "false_positive_rate", baseline_mean: 0.12, baseline_std: 0.02, meko_mean: 0.09, meko_std: 0.01, n_baseline: 10, n_meko: 10 },
    { metric: "tokens_per_decision", baseline_mean: 9120, baseline_std: 410, meko_mean: 2310, meko_std: 120, n_baseline: 10, n_meko: 10 },
  ],
  lead_time_by_day: [1, 2, 3, 4, 5].map((day) => ({ day, baseline: 1, meko: day > 2 ? day + 1 : 1 })),
  reproduce: "uv run python -m bench.run --seeds 10",
  benign_check: { mean: 27.8, baseline_mean: 23.8, passed: false, seeds: [1, 2, 3, 4, 5] },
};

const CORS = { "access-control-allow-origin": "*", "access-control-allow-headers": "*", "access-control-allow-methods": "GET,POST,OPTIONS" };
const json = (route: Route, body: unknown) => route.fulfill({ status: 200, headers: CORS, contentType: "application/json", body: JSON.stringify(body) });

/** Mock the whole API; state is per page so approve moves a draft to promoted. */
export async function mockApi(page: Page) {
  let polls = 0;
  let state: RunStatus["state"] = "running";
  const patterns = [draft, promoted].map((p) => ({ ...p }));
  await page.route(`${API}/**`, (route) => {
    const req = route.request();
    const url = new URL(req.url());
    const p = url.pathname;
    if (req.method() === "OPTIONS") return route.fulfill({ status: 204, headers: CORS });
    if (p === "/health") return json(route, health);
    if (p === "/runs" && req.method() === "POST") return json(route, runStatus(0, (state = "running")));
    const ctl = p.match(/^\/runs\/run_1\/(pause|resume|stop)$/);
    if (ctl) {
      state = ({ pause: "paused", resume: "running", stop: "stopped" } as const)[ctl[1] as "pause" | "resume" | "stop"];
      return json(route, runStatus(polls, state));
    }
    if (p === "/runs/run_1/stream") return route.fulfill({ status: 200, headers: { ...CORS, "content-type": "text/event-stream" }, body: sseBody });
    if (p === "/runs/run_1") return json(route, runStatus(Math.min(100, (polls += 12)), state));
    if (p === "/cases") return json(route, [caseSummary]);
    if (p === "/cases/case_1") return json(route, caseDetail);
    if (p === "/cases/case_1/trace") return json(route, trace);
    if (/^\/cases\/case_1\/(confirm|dismiss)$/.test(p)) return json(route, caseSummary);
    if (p === "/patterns") {
      const s = url.searchParams.get("status");
      return json(route, patterns.filter((x) => !s || x.status === s));
    }
    const m = p.match(/^\/patterns\/(\w+)\/(approve|reject)$/);
    if (m) {
      const pat = patterns.find((x) => x.pattern_id === m[1])!;
      pat.status = m[2] === "approve" ? "promoted" : "rejected";
      return json(route, pat);
    }
    if (p === "/selflearning") return json(route, selflearn);
    if (p === "/bench/summary") return json(route, bench);
    return route.fulfill({ status: 404, headers: CORS, body: "unmocked" });
  });
}

/** Every test gets a mocked API and fails on console errors / page errors. Tests run writable (a runtime
 * demo token, as a local build with NEXT_PUBLIC_DEMO_TOKEN would have) unless they set `readOnly`,
 * which is how the public deploy behaves: built without a token. */
export const test = base.extend<{ errors: string[]; readOnly: boolean }>({
  readOnly: [false, { option: true }],
  errors: [
    async ({ page, readOnly }, use) => {
      if (!readOnly) await page.addInitScript(() => { window.__SI_DEMO_TOKEN__ = "test-token"; });
      const errors: string[] = [];
      page.on("console", (m) => m.type() === "error" && errors.push(m.text()));
      page.on("pageerror", (e) => errors.push(e.message));
      await mockApi(page);
      await use(errors);
      expect(errors).toEqual([]);
    },
    { auto: true },
  ],
});
export { expect };
