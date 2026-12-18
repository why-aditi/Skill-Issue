"use client";

import Link from "next/link";
import { useEffect, useRef, useState } from "react";
import { api, post, simTime, useReveal, withReveal, API_URL } from "@/lib/api";
import type { AgentName, CaseSummary, EventOut, EventType, RunCreate, RunMode, RunStatus, SseName, SsePayloads } from "@/lib/types";
import { ACTION_WORDS, ActionBadge, Badge, Button, Card, Empty, ErrorBox, PageHeader, actionTone } from "@/components/ui";

const LANES: EventType[] = ["login", "device", "txn", "support"];
const LANE_LABEL: Record<EventType, string> = { login: "Login", device: "Device", txn: "Transaction", support: "Support" };
const AGENT_LABEL: Record<AgentName, string> = {
  login_sentinel: "Login Sentinel",
  device: "Device",
  transaction: "Transaction",
  support_channel: "Support-Channel",
  case_analyst: "Case Analyst",
  librarian: "Librarian",
};
const AGENTS = Object.keys(AGENT_LABEL) as AgentName[];
const LANE_AGENT: Record<EventType, AgentName> = { login: "login_sentinel", device: "device", txn: "transaction", support: "support_channel" };
const COUNTERS = [
  ["events", "Events"],
  ["signals", "Signals"],
  ["cases", "Cases"],
  ["decisions", "Decisions"],
  ["meko_calls", "Meko calls"],
  ["llm_calls", "LLM calls"],
] as const;
const SSE: SseName[] = ["event", "event_scored", "signal_written", "case_opened", "decision", "pattern_drafted", "pattern_promoted", "selflearn_result", "day_end", "run_end"];

type Row = { ev: EventOut; score?: number };
const MAX_ROWS = 40;

export default function LiveHive() {
  const reveal = useReveal();
  const [form, setForm] = useState<RunCreate>({ mode: "meko", seed: 42, speed: 100, demo: false });
  const [run, setRun] = useState<RunStatus | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [stream, setStream] = useState<"idle" | "live" | "reconnecting" | "ended">("idle");
  const [lanes, setLanes] = useState<Record<EventType, Row[]>>({ login: [], device: [], txn: [], support: [] });
  const [fired, setFired] = useState<Record<string, number>>({});
  const [toasts, setToasts] = useState<CaseSummary[]>([]);
  const [clock, setClock] = useState<{ ts: string | null; day: number | null }>({ ts: null, day: null });
  const laneOf = useRef(new Map<string, EventType>());
  const runId = run?.run_id;
  const runState = run?.state;
  const active = runState === "running" || runState === "paused";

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

  async function control(action: "pause" | "resume" | "stop") {
    if (!runId) return;
    setError(null);
    try {
      setRun(await post<RunStatus>(`/runs/${runId}/${action}`));
    } catch (e) {
      setError((e as Error).message);
    }
  }

  // Live stream
  useEffect(() => {
    if (!runId) return;
    const es = new EventSource(API_URL + withReveal(`/runs/${runId}/stream`, reveal));
    const fire = (a: AgentName) => setFired((f) => ({ ...f, [a]: (f[a] ?? 0) + 1 }));
    const handlers: { [K in SseName]?: (d: SsePayloads[K]) => void } = {
      event: (ev) => {
        if (!LANES.includes(ev.type)) return;
        laneOf.current.set(ev.event_id, ev.type);
        setClock({ ts: ev.ts, day: ev.day });
        setLanes((l) => ({ ...l, [ev.type]: [{ ev }, ...l[ev.type]].slice(0, MAX_ROWS) }));
      },
      event_scored: (s) => {
        const lane = laneOf.current.get(s.event_id);
        fire(s.agent);
        if (lane) setLanes((l) => ({ ...l, [lane]: l[lane].map((r) => (r.ev.event_id === s.event_id ? { ...r, score: s.final_score } : r)) }));
      },
      signal_written: (d) => fire(d.agent),
      case_opened: (d) => {
        fire("case_analyst");
        setToasts((t) => [d, ...t].slice(0, 5));
      },
      decision: (d) => {
        fire("case_analyst");
        setToasts((t) => t.map((c) => (c.case_id === d.case_id ? { ...c, action: d.action } : c)));
      },
      pattern_drafted: () => fire("librarian"),
      pattern_promoted: () => fire("librarian"),
      selflearn_result: () => fire("librarian"),
      day_end: (d) => setClock((c) => ({ ...c, day: d.day })),
      run_end: () => {
        es.close();
        setStream("ended");
      },
    };
    for (const name of SSE)
      es.addEventListener(name, (m) => {
        try {
          (handlers[name] as ((d: unknown) => void) | undefined)?.(JSON.parse((m as MessageEvent).data));
        } catch {}
      });
    es.onopen = () => setStream("live");
    es.onerror = () => es.readyState !== EventSource.CLOSED && setStream((s) => (s === "ended" ? s : "reconnecting"));
    return () => es.close();
  }, [runId, reveal]);

  // Counters: poll run status while it runs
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

  const field = "rounded-md border border-line bg-bg px-2.5 py-1.5 text-sm text-fg";
  return (
    <div className="space-y-6">
      <PageHeader
        title="Live Hive"
        lede="Simulated bank activity streams in below. Each check scores the events in its lane; when an account looks risky, a case opens on the right."
        actions={
          <div className="text-right">
            <div data-testid="day-counter" className="font-serif text-3xl font-semibold text-fg">
              {clock.day ? `Day ${clock.day}` : "Day —"}
            </div>
            <div className="text-xs text-dim">{clock.ts ? `Simulated time ${simTime(clock.ts).slice(11)}` : "Not started"}</div>
          </div>
        }
      />

      <Card>
        <div className="flex flex-wrap items-end gap-3 text-sm">
          <label className="flex flex-col gap-1 text-xs text-dim">
            Mode
            <select value={form.mode} onChange={(e) => setForm({ ...form, mode: e.target.value as RunMode })} className={field}>
              <option value="meko">meko</option>
              <option value="baseline">baseline</option>
            </select>
          </label>
          <label className="flex flex-col gap-1 text-xs text-dim">
            Seed
            <input type="number" value={form.seed} onChange={(e) => setForm({ ...form, seed: Number(e.target.value) })} className={`w-24 ${field}`} />
          </label>
          <label className="flex flex-col gap-1 text-xs text-dim">
            Speed ×
            <input type="number" min={1} max={500} value={form.speed} onChange={(e) => setForm({ ...form, speed: Number(e.target.value) })} className={`w-24 ${field}`} />
          </label>
          <label className="flex items-center gap-2 pb-2 text-xs text-dim">
            <input type="checkbox" checked={form.demo} onChange={(e) => setForm({ ...form, demo: e.target.checked })} /> Demo mode
          </label>
          <div className="flex flex-wrap gap-2">
            <Button onClick={start} disabled={active}>
              {runState === "running" ? "Running…" : "Start run"}
            </Button>
            <Button variant="ghost" onClick={() => control("pause")} disabled={runState !== "running"}>Pause</Button>
            <Button variant="ghost" onClick={() => control("resume")} disabled={runState !== "paused"}>Resume</Button>
            <Button variant="bad" onClick={() => control("stop")} disabled={!active}>Stop</Button>
          </div>
          {run && (
            <span className="ml-auto pb-1.5 font-mono text-xs text-dim">
              {run.run_id} · {run.mode} · seed {run.seed} · {run.state} · {Math.round(run.progress * 100)}% · stream {stream}
            </span>
          )}
        </div>
        {run && (
          <div className="mt-4 h-1 overflow-hidden rounded-full bg-line" aria-hidden>
            <div className="h-full rounded-full bg-accent transition-[width] duration-700" style={{ width: `${Math.round(run.progress * 100)}%` }} />
          </div>
        )}
        {error && <div className="mt-3"><ErrorBox error={error} onRetry={start} /></div>}
      </Card>

      <dl className="grid grid-cols-3 overflow-hidden rounded-xl border border-line bg-panel sm:grid-cols-6">
        {COUNTERS.map(([k, label], i) => (
          <div key={k} className={`px-4 py-3 ${i ? "border-l border-line" : ""}`}>
            <dt className="text-xs text-dim">{label}</dt>
            <dd data-testid={`counter-${k}`} className="mt-0.5 text-2xl font-semibold tabular-nums">
              {run ? run.counters[k].toLocaleString() : "—"}
            </dd>
          </div>
        ))}
      </dl>

      <div className="flex flex-wrap items-center gap-2">
        <span className="mr-1 text-xs text-dim">Checks at work</span>
        {AGENTS.map((a) => (
          <span key={`${a}-${fired[a] ?? 0}`} data-testid={`agent-${a}`} data-fired={fired[a] ?? 0} className={`inline-flex items-center gap-1.5 rounded-full border px-3 py-1 text-xs ${fired[a] ? "animate-flash border-accent/60 text-fg" : "border-line text-dim"}`}>
            <span aria-hidden className={`h-1.5 w-1.5 rounded-full ${fired[a] ? "bg-accent" : "bg-line"}`} />
            {AGENT_LABEL[a]} {fired[a] ? <span className="tabular-nums text-dim">×{fired[a]}</span> : null}
          </span>
        ))}
      </div>

      <div className="grid gap-4 xl:grid-cols-[minmax(0,1fr)_19rem]">
        <div className="grid grid-cols-2 gap-4 lg:grid-cols-4">
          {LANES.map((lane) => (
            <Card key={lane} title={<>{LANE_LABEL[lane]}<span className="block text-xs font-normal text-dim">scored by {AGENT_LABEL[LANE_AGENT[lane]]}</span></>} className="h-[32rem] overflow-hidden !p-4">
              <ul data-testid={`lane-${lane}`} className="space-y-1.5">
                {lanes[lane].length === 0 && <Empty>{run ? "Waiting for events…" : "Start a run to see events"}</Empty>}
                {lanes[lane].map(({ ev, score }) => {
                  const hot = score !== undefined && score >= 0.4;
                  return (
                    <li key={ev.event_id} className={`animate-slide-in rounded-md border px-2.5 py-1.5 text-xs ${hot ? "border-warn/50 bg-warn/5" : "border-line"}`}>
                      <div className="flex justify-between gap-2">
                        <span className="truncate font-mono">{ev.user_id}</span>
                        <span className="shrink-0 tabular-nums text-dim">{ev.ts.slice(11, 19)}</span>
                      </div>
                      <div className="flex justify-between gap-2 text-dim">
                        <span className="truncate">{ev.country ?? ""} {ev.ip ?? ""}</span>
                        {score !== undefined && <span className={`tabular-nums ${hot ? "font-semibold text-warn" : ""}`}>{score.toFixed(2)}</span>}
                      </div>
                      {reveal && ev.truth?.campaign_id && <Badge tone="bad" className="mt-1">{ev.truth.campaign_id}{ev.truth.is_takeover_point ? " · takeover" : ""}</Badge>}
                    </li>
                  );
                })}
              </ul>
            </Card>
          ))}
        </div>
        <Card title="Cases opened" className="h-[32rem] overflow-hidden !p-4">
          {toasts.length === 0 ? (
            <Empty>No cases yet</Empty>
          ) : (
            <ul className="space-y-2">
              {toasts.map((c) => {
                const t = actionTone(c.action);
                return (
                  <li key={c.case_id} className="animate-slide-in">
                    <Link href={`/cases/${c.case_id}`} className={`block rounded-md border-l-2 bg-bg/60 p-2.5 text-sm hover:bg-white/5 ${{ bad: "border-bad", warn: "border-warn", good: "border-good", dim: "border-line" }[t]}`}>
                      <div className="flex items-center justify-between gap-2">
                        <span className="truncate font-mono text-xs">{c.case_id}</span>
                        <ActionBadge action={c.action} />
                      </div>
                      <div className="mt-0.5 font-medium">{c.action ? ACTION_WORDS[c.action] : "Deciding…"}</div>
                      <div className="text-xs text-dim">
                        Account {c.user_id}, risk {c.risk_at_open.toFixed(2)}, {simTime(c.opened_at, c.day)}
                      </div>
                    </Link>
                  </li>
                );
              })}
            </ul>
          )}
          {runId && <Link href={`/cases?run_id=${runId}`} className="mt-3 block text-sm text-accent underline-offset-2 hover:underline">All cases for this run</Link>}
        </Card>
      </div>
    </div>
  );
}
