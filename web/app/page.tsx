"use client";

import Link from "next/link";
import { useEffect, useRef, useState } from "react";
import { api, post, simTime, useReveal, withReveal, API_URL } from "@/lib/api";
import type { CaseSummary, Event, EventType, RunCreate, RunMode, RunStatus, ScoreOut, SseName } from "@/lib/types";
import { ActionBadge, Badge, Button, Card, Empty, ErrorBox } from "@/components/ui";

const LANES: EventType[] = ["login", "device", "txn", "support"];
const LANE_LABEL: Record<EventType, string> = { login: "Login", device: "Device", txn: "Transaction", support: "Support" };
const AGENTS = ["Login Sentinel", "Device", "Transaction", "Support-Channel", "Case Analyst", "Librarian"] as const;
type Agent = (typeof AGENTS)[number];
const LANE_AGENT: Record<EventType, Agent> = { login: "Login Sentinel", device: "Device", txn: "Transaction", support: "Support-Channel" };
const COUNTERS = [
  ["events", "Events"],
  ["signals", "Signals"],
  ["cases", "Cases"],
  ["decisions", "Decisions"],
  ["meko_calls", "Meko calls"],
  ["llm_calls", "LLM calls"],
] as const;
const SSE: SseName[] = ["event", "event_scored", "signal_written", "case_opened", "decision", "pattern_drafted", "pattern_promoted", "selflearn_result", "day_end", "run_end"];

/** Backend agent names aren't enumerated in the contract; match loosely. */
function agentOf(name: unknown): Agent | null {
  const s = String(name ?? "").toLowerCase();
  if (s.includes("login") || s.includes("sentinel")) return "Login Sentinel";
  if (s.includes("device")) return "Device";
  if (s.includes("txn") || s.includes("transaction")) return "Transaction";
  if (s.includes("support")) return "Support-Channel";
  if (s.includes("case") || s.includes("analyst")) return "Case Analyst";
  if (s.includes("librarian")) return "Librarian";
  return null;
}

type Row = { ev: Event; score?: number };
type Toast = CaseSummary & { action: CaseSummary["action"] };
const MAX_ROWS = 40;

export default function LiveHive() {
  const reveal = useReveal();
  const [form, setForm] = useState<RunCreate>({ mode: "meko", seed: 42, speed: 100, demo: false });
  const [run, setRun] = useState<RunStatus | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [stream, setStream] = useState<"idle" | "live" | "reconnecting" | "ended">("idle");
  const [lanes, setLanes] = useState<Record<EventType, Row[]>>({ login: [], device: [], txn: [], support: [] });
  const [fired, setFired] = useState<Record<string, number>>({});
  const [toasts, setToasts] = useState<Toast[]>([]);
  const [clock, setClock] = useState<{ ts: string | null; day: number | null }>({ ts: null, day: null });
  const laneOf = useRef(new Map<string, EventType>());
  const runId = run?.run_id;

  async function start() {
    setError(null);
    try {
      const r = await post<RunStatus>("/runs", form);
      setLanes({ login: [], device: [], txn: [], support: [] });
      setToasts([]);
      setFired({});
      laneOf.current.clear();
      setClock({ ts: r.sim_time, day: r.day });
      setRun(r);
    } catch (e) {
      setError((e as Error).message);
    }
  }

  // Live stream
  useEffect(() => {
    if (!runId) return;
    const es = new EventSource(API_URL + withReveal(`/runs/${runId}/stream`, reveal));
    const fire = (a: Agent | null) => a && setFired((f) => ({ ...f, [a]: (f[a] ?? 0) + 1 }));
    const handlers: Partial<Record<SseName, (d: Record<string, unknown>) => void>> = {
      event: (d) => {
        const ev = d as unknown as Event;
        if (!LANES.includes(ev.type)) return;
        laneOf.current.set(ev.event_id, ev.type);
        setClock({ ts: ev.ts, day: ev.day });
        setLanes((l) => ({ ...l, [ev.type]: [{ ev }, ...l[ev.type]].slice(0, MAX_ROWS) }));
      },
      event_scored: (d) => {
        const s = d as unknown as ScoreOut;
        const lane = laneOf.current.get(s.event_id);
        fire(agentOf(s.agent) ?? (lane ? LANE_AGENT[lane] : null));
        if (lane) setLanes((l) => ({ ...l, [lane]: l[lane].map((r) => (r.ev.event_id === s.event_id ? { ...r, score: s.final_score } : r)) }));
      },
      signal_written: (d) => fire(agentOf(d.agent)),
      case_opened: (d) => {
        fire("Case Analyst");
        setToasts((t) => [d as unknown as Toast, ...t].slice(0, 5));
      },
      decision: (d) => {
        fire("Case Analyst");
        if (d.case_id) setToasts((t) => t.map((c) => (c.case_id === d.case_id ? { ...c, action: d.action as Toast["action"] } : c)));
      },
      pattern_drafted: () => fire("Librarian"),
      pattern_promoted: () => fire("Librarian"),
      selflearn_result: () => fire("Librarian"),
      day_end: (d) => typeof d.day === "number" && setClock((c) => ({ ...c, day: d.day as number })),
      run_end: () => {
        es.close();
        setStream("ended");
      },
    };
    for (const name of SSE)
      es.addEventListener(name, (m) => {
        try {
          handlers[name]?.(JSON.parse((m as MessageEvent).data));
        } catch {}
      });
    es.onopen = () => setStream("live");
    es.onerror = () => es.readyState !== EventSource.CLOSED && setStream((s) => (s === "ended" ? s : "reconnecting"));
    return () => es.close();
  }, [runId, reveal]);

  // Counters: poll run status while it runs
  const runState = run?.state;
  useEffect(() => {
    if (!runId || runState === "finished" || runState === "stopped") return;
    const t = setInterval(() => {
      api<RunStatus>(`/runs/${runId}`)
        .then((r) => {
          setRun(r);
          setClock((c) => (c.ts ? c : { ts: r.sim_time, day: r.day }));
        })
        .catch(() => {});
    }, 1000);
    return () => clearInterval(t);
  }, [runId, runState]);

  return (
    <div className="space-y-4">
      <div className="grid grid-cols-[minmax(0,1fr)_auto] gap-4">
        <Card title="Run control">
          <div className="flex flex-wrap items-end gap-3 text-sm">
            <label className="flex flex-col gap-1 text-xs text-dim">
              Mode
              <select value={form.mode} onChange={(e) => setForm({ ...form, mode: e.target.value as RunMode })} className="rounded border border-line bg-bg px-2 py-1.5 text-sm text-fg">
                <option value="meko">meko</option>
                <option value="baseline">baseline</option>
              </select>
            </label>
            <label className="flex flex-col gap-1 text-xs text-dim">
              Seed
              <input type="number" value={form.seed} onChange={(e) => setForm({ ...form, seed: Number(e.target.value) })} className="w-24 rounded border border-line bg-bg px-2 py-1.5 text-sm text-fg" />
            </label>
            <label className="flex flex-col gap-1 text-xs text-dim">
              Speed ×
              <input type="number" min={1} max={500} value={form.speed} onChange={(e) => setForm({ ...form, speed: Number(e.target.value) })} className="w-24 rounded border border-line bg-bg px-2 py-1.5 text-sm text-fg" />
            </label>
            <label className="flex items-center gap-2 pb-2 text-xs text-dim">
              <input type="checkbox" checked={form.demo} onChange={(e) => setForm({ ...form, demo: e.target.checked })} /> demo mode
            </label>
            <Button onClick={start} disabled={runState === "running"}>
              {runState === "running" ? "Running…" : "Start run"}
            </Button>
            {run && (
              <span className="pb-1.5 font-mono text-xs text-dim">
                {run.run_id} · {run.mode} · seed {run.seed} · {run.state} · {Math.round(run.progress * 100)}% · stream {stream}
              </span>
            )}
          </div>
          {error && <div className="mt-3"><ErrorBox error={error} onRetry={start} /></div>}
        </Card>
        <Card title="Simulated clock" className="min-w-56">
          <div data-testid="day-counter" className="font-mono text-3xl font-bold text-accent">
            {clock.day ? `Day ${clock.day}` : "Day —"}
          </div>
          <div className="font-mono text-sm text-dim">{clock.ts ? simTime(clock.ts) : "not started"}</div>
        </Card>
      </div>

      <div className="grid grid-cols-6 gap-3">
        {COUNTERS.map(([k, label]) => (
          <Card key={k} className="!p-3">
            <div className="text-[11px] uppercase tracking-wider text-dim">{label}</div>
            <div data-testid={`counter-${k}`} className="font-mono text-2xl font-semibold">
              {run ? run.counters[k].toLocaleString() : "—"}
            </div>
          </Card>
        ))}
      </div>

      <div className="flex flex-wrap gap-2">
        {AGENTS.map((a) => (
          <span key={`${a}-${fired[a] ?? 0}`} data-testid={`agent-${a}`} data-fired={fired[a] ?? 0} className={`rounded-full border px-3 py-1 text-xs ${fired[a] ? "animate-flash border-accent/60 text-accent" : "border-line text-dim"}`}>
            ● {a} {fired[a] ? <span className="font-mono text-dim">×{fired[a]}</span> : null}
          </span>
        ))}
      </div>

      <div className="grid grid-cols-[minmax(0,1fr)_18rem] gap-4">
        <div className="grid grid-cols-4 gap-3">
          {LANES.map((lane) => (
            <Card key={lane} title={LANE_LABEL[lane]} right={<span className="font-mono text-[11px] text-dim">{LANE_AGENT[lane]}</span>} className="h-[32rem] overflow-hidden">
              <ul data-testid={`lane-${lane}`} className="space-y-1.5">
                {lanes[lane].length === 0 && <Empty>{run ? "waiting for events…" : "start a run"}</Empty>}
                {lanes[lane].map(({ ev, score }) => (
                  <li key={ev.event_id} className={`animate-slide-in rounded border px-2 py-1 font-mono text-[11px] ${score !== undefined && score >= 0.4 ? "border-warn/50 bg-warn/5" : "border-line"}`}>
                    <div className="flex justify-between gap-2">
                      <span className="truncate">{ev.user_id}</span>
                      <span className="shrink-0 text-dim">{ev.ts.slice(11, 19)}</span>
                    </div>
                    <div className="flex justify-between gap-2 text-dim">
                      <span className="truncate">{ev.country ?? ""} {ev.ip ?? ""}</span>
                      {score !== undefined && <span className={score >= 0.4 ? "text-warn" : ""}>{score.toFixed(2)}</span>}
                    </div>
                    {reveal && ev.truth?.campaign_id && <Badge tone="bad" className="mt-1">{ev.truth.campaign_id}{ev.truth.is_takeover_point ? " · takeover" : ""}</Badge>}
                  </li>
                ))}
              </ul>
            </Card>
          ))}
        </div>
        <Card title="Cases" className="h-[32rem] overflow-hidden">
          {toasts.length === 0 ? (
            <Empty>No cases yet</Empty>
          ) : (
            <ul className="space-y-2">
              {toasts.map((c) => (
                <li key={c.case_id} className="animate-slide-in">
                  <Link href={`/cases/${c.case_id}`} className="block rounded-md border border-accent/40 bg-accent/5 p-2 text-sm hover:bg-accent/10">
                    <div className="flex items-center justify-between">
                      <span className="font-mono">{c.case_id}</span>
                      <ActionBadge action={c.action} />
                    </div>
                    <div className="text-xs text-dim">
                      {c.user_id} · risk {c.risk_at_open.toFixed(2)} · {simTime(c.opened_at, c.day)}
                    </div>
                  </Link>
                </li>
              ))}
            </ul>
          )}
          {runId && <Link href={`/cases?run_id=${runId}`} className="mt-3 block text-xs text-accent">All cases for this run →</Link>}
        </Card>
      </div>
    </div>
  );
}
