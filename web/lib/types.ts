// Mirrors api/schemas.py and data/schema.py exactly. datetime -> ISO string (simulated time).

export type EventType = "login" | "device" | "txn" | "support";

export interface Truth {
  campaign_id: string | null;
  is_attack: boolean;
  is_takeover_point: boolean;
}

export interface Event {
  event_id: string;
  ts: string;
  day: number;
  type: EventType;
  user_id: string;
  ip: string | null;
  asn: number | null;
  country: string | null;
  ua_family: string | null;
  device_fp: string | null;
  rtt_ms: number | null;
  payload: Record<string, unknown>;
  truth: Truth;
}

/** Event as the API serves it (SSE `event`, CaseDetail.events): truth absent/null unless ?reveal=1. */
export type EventOut = Omit<Event, "truth"> & { truth?: Truth | null };

export interface UserProfile {
  user_id: string;
  home_country: string | null;
  usual_asns: number[];
  usual_ua_families: string[];
  known_devices: string[];
  usual_login_hours: number[];
  avg_txn_amount: number;
}

export type Action = "ALLOW" | "STEP_UP" | "BLOCK";
export type CaseStatus = "open" | "decided" | "confirmed" | "dismissed";
export type PatternStatus = "draft" | "approved" | "rejected" | "promoted";
export type RunMode = "meko" | "baseline";
export type RunState = "running" | "paused" | "stopped" | "finished";
export type AgentName = "login_sentinel" | "device" | "transaction" | "support_channel" | "case_analyst" | "librarian";

export interface RunCreate {
  mode: RunMode;
  seed: number;
  speed: number;
  demo: boolean;
}

export interface RunCounters {
  events: number;
  signals: number;
  cases: number;
  decisions: number;
  llm_calls: number;
  meko_calls: number;
}

export interface RunStatus {
  run_id: string;
  mode: RunMode;
  seed: number;
  state: RunState;
  day: number;
  sim_time: string | null;
  progress: number;
  counters: RunCounters;
}

export type SseName = keyof SsePayloads;

export interface DecisionOut {
  decision_id: string;
  action: Action;
  confidence: number;
  decided_at: string;
  meko_conversation_id: string | null;
  meko_artifact_hash: string | null;
  tokens_in: number;
  tokens_out: number;
  latency_ms: number;
}

export interface CaseSummary {
  case_id: string;
  run_id: string;
  user_id: string;
  opened_at: string;
  day: number;
  risk_at_open: number;
  status: CaseStatus;
  action: Action | null;
  matched_pattern_ids: string[];
}

export interface ScoreOut {
  event_id: string;
  agent: AgentName;
  base_score: number;
  pattern_boost: number;
  final_score: number;
  features: Record<string, unknown>;
  matched_pattern_ids: string[];
}

export interface CaseDetail extends CaseSummary {
  profile: UserProfile | null;
  events: EventOut[];
  signals: ScoreOut[];
  matched_patterns: PatternOut[];
  decision: DecisionOut | null;
  takeover_lead_events: number | null;
}

export interface EvidenceBullet {
  text: string;
  source_kind: "event" | "signal" | "fingerprint" | "playbook";
  source_id: string;
}

export interface CaseTrace {
  verdict_sentence: string;
  evidence: EvidenceBullet[];
  steps_considered: string[];
  what_would_change_my_mind: string;
  cost: Record<string, number>;
  technical: Record<string, unknown>;
  llm_error: boolean;
}

export interface PatternOut {
  pattern_id: string;
  meko_memory_id: string | null;
  status: PatternStatus;
  source_case_ids: string[];
  features: Record<string, unknown>;
  approved_by: string | null;
  approved_at: string | null;
  used_by_agents: number;
}

export interface DayMetric {
  day: number | null;
  name: string;
  value: number;
}

export interface BenchRow {
  metric: string;
  baseline_mean: number | null;
  baseline_std: number | null;
  meko_mean: number | null;
  meko_std: number | null;
  n_baseline: number;
  n_meko: number;
}

export interface BenchSummary {
  rows: BenchRow[];
  lead_time_by_day: Record<string, number | null>[];
  reproduce: string;
  returning_stopped?: Record<string, number[]>; // per valid seed
  returning_total?: number;
  benign_check?: { mean: number; baseline_mean: number; passed: boolean; seeds: number[] } | null;
}

export interface SelfLearnOut {
  day: number;
  query: string;
  gap_kind: string;
  score_before: number;
  score_after: number | null;
  verdict: string | null;
}

type Probe = "ok" | "down" | "unconfigured";
export interface Health {
  ok: boolean;
  postgres: boolean;
  meko: Probe;
  llm: Record<string, Probe>;
  quota: Record<string, number | null>;
  demo_mode: boolean;
}

// SSE payloads: data of each `event: <name>` frame (api/schemas.py SSE_PAYLOADS)
export interface SignalWritten {
  event_id: string;
  user_id: string;
  agent: AgentName;
  final_score: number;
  meko_memory_id: string | null;
}

export interface DecisionEvent extends DecisionOut {
  case_id: string;
  user_id: string;
}

export interface DayEnd {
  day: number;
}

export interface RunEnd {
  state: RunState;
  events: number;
  error?: boolean; // omitted by the replayer's normal run_end
}

export interface SsePayloads {
  event: EventOut;
  event_scored: ScoreOut;
  signal_written: SignalWritten;
  case_opened: CaseSummary;
  decision: DecisionEvent;
  pattern_drafted: PatternOut;
  pattern_promoted: PatternOut;
  selflearn_result: SelfLearnOut;
  day_end: DayEnd;
  run_end: RunEnd;
}
