"use client";

import Link from "next/link";
import { useEffect, useRef, useState } from "react";
import { api, post, simTime, useReadOnly, useReveal, withReveal, API_URL } from "@/lib/api";
import type { AgentName, CaseSummary, EventOut, EventType, RunCreate, RunMode, RunStatus, SseName, SsePayloads } from "@/lib/types";
import { ACTION_WORDS, Badge, Bar, Button, Card, Empty, ErrorBox, PageHeader, TONE_FILL, actionTone } from "@/components/ui";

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
  const readOnly = useReadOnly();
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

  const field = "rounded-xl border-2 border-ink bg-panel px-2.5 py-1.5 text-sm font-semibold text-fg";
  const pct = run ? Math.round(run.progress * 100) : 0;
  return (
    <div className="space-y-6">
      <PageHeader
        title="Live Hive"
        lede="Fake bank traffic streams in. Four checks score it. Risky accounts become cases."
        actions={
          <div className="-rotate-2 rounded-2xl border-2 border-ink bg-warn px-5 py-2 text-right shadow-pop">
            <div data-testid="day-counter" className="font-display text-3xl font-black">
              {clock.day ? `Day ${clock.day}` : "Day —"}
            </div>
            <div className="text-xs font-semibold">{clock.ts ? `Sim time ${simTime(clock.ts).slice(11)}` : "Not started"}</div>
          </div>
        }
      />

      {readOnly ? (
        <Card className="!p-4">
          <div data-testid="read-only-banner" className="flex flex-wrap items-center gap-3 text-sm">
            <span className="rounded-full border-2 border-ink bg-warn px-3 py-1 text-xs font-bold">Read-only demo</span>
            <span>
              A recorded Meko run (seed 5, <span className="font-mono text-xs">e2e_8a826c26</span>). To start your own run, see the{" "}
              <a href="https://github.com/why-aditi/Skill-Issue#run-it-locally" className="font-semibold text-accent underline-offset-2 hover:underline">README</a>.
            </span>
            <span className="ml-auto flex gap-2">
              <Link href="/cases" className="rounded-xl border-2 border-ink bg-accent px-4 py-1.5 font-bold text-white shadow-pop-sm">Open the cases</Link>
              <Link href="/results" className="rounded-xl border-2 border-ink bg-panel px-4 py-1.5 font-bold shadow-pop-sm">See the results</Link>
            </span>
          </div>
        </Card>
      ) : (
      <Card className="!p-4">
        <div className="flex flex-wrap items-end gap-3 text-sm">
          <label className="flex flex-col gap-1 text-xs font-semibold text-dim">
            Mode
            <select value={form.mode} onChange={(e) => setForm({ ...form, mode: e.target.value as RunMode })} className={field}>
              <option value="meko">meko</option>
              <option value="baseline">baseline</option>
            </select>
          </label>
          <label className="flex flex-col gap-1 text-xs font-semibold text-dim">
            Seed
            <input type="number" value={form.seed} onChange={(e) => setForm({ ...form, seed: Number(e.target.value) })} className={`w-24 ${field}`} />
          </label>
          <label className="flex flex-col gap-1 text-xs font-semibold text-dim">
            Speed ×
            <input type="number" min={1} max={500} value={form.speed} onChange={(e) => setForm({ ...form, speed: Number(e.target.value) })} className={`w-24 ${field}`} />
          </label>
          <label className="flex items-center gap-2 pb-2 text-sm font-semibold">
            <input type="checkbox" checked={form.demo} onChange={(e) => setForm({ ...form, demo: e.target.checked })} className="h-4 w-4 accent-[var(--color-ink)]" /> Demo mode
          </label>
          <div className="flex flex-wrap gap-2 pb-0.5">
            <Button onClick={start} disabled={active} className="!px-5">
              {runState === "running" ? "Running…" : "Start run"}
            </Button>
            <Button variant="ghost" onClick={() => control("pause")} disabled={runState !== "running"}>Pause</Button>
            <Button variant="ghost" onClick={() => control("resume")} disabled={runState !== "paused"}>Resume</Button>
            <Button variant="bad" onClick={() => control("stop")} disabled={!active}>Stop</Button>
          </div>
          <div className="ml-auto flex min-w-64 flex-1 flex-col items-end gap-1.5 pb-1 xl:max-w-md">
            <span className="font-mono text-xs text-dim">
              {run ? `${run.run_id} · ${run.mode} · seed ${run.seed} · ${run.state} · ${pct}% · stream ${stream}` : "No run yet"}
            </span>
            <Bar value={run ? run.progress : 0} tone="accent" className="w-full" />
          </div>
        </div>
        {error && <div className="mt-3"><ErrorBox error={error} onRetry={start} /></div>}
      </Card>
      )}

      <dl className="grid grid-cols-3 gap-3 sm:grid-cols-6">
        {COUNTERS.map(([k, label]) => (
          <div key={k} className={`rounded-2xl border-2 border-ink px-4 py-3 shadow-pop-sm ${k === "cases" ? "bg-bad text-white" : k === "decisions" ? "bg-accent text-white" : "bg-panel"}`}>
            <dt className="text-xs font-semibold opacity-75">{label}</dt>
            <dd data-testid={`counter-${k}`} className="mt-1 font-display text-3xl font-black tabular-nums">
              {run ? run.counters[k].toLocaleString() : "—"}
            </dd>
          </div>
        ))}
      </dl>

      <div className="flex flex-wrap items-center gap-2">
        <span className="mr-1 font-display text-sm font-bold">Checks</span>
        {AGENTS.map((a) => (
          <span key={`${a}-${fired[a] ?? 0}`} data-testid={`agent-${a}`} data-fired={fired[a] ?? 0} className={`inline-flex items-center gap-1.5 rounded-full border-2 px-3 py-1 text-xs font-bold ${fired[a] ? "animate-flash border-ink bg-panel" : "border-line bg-panel/60 text-dim"}`}>
            <span aria-hidden className={`h-2 w-2 rounded-full ${fired[a] ? "bg-good" : "bg-line"}`} />
            {AGENT_LABEL[a]} {fired[a] ? <span className="tabular-nums text-accent">×{fired[a]}</span> : null}
          </span>
        ))}
      </div>

      <div className="grid gap-5 xl:grid-cols-[minmax(0,1fr)_22rem]">
        <div className="grid grid-cols-2 gap-4 lg:grid-cols-4">
          {LANES.map((lane) => (
            <Card key={lane} title={<>{LANE_LABEL[lane]}<span className="mt-0.5 block font-sans text-xs font-medium text-dim">by {AGENT_LABEL[LANE_AGENT[lane]]}</span></>} className={`${run ? "h-[34rem]" : "h-64"} overflow-hidden !p-4`}>
              <ul data-testid={`lane-${lane}`} className="space-y-1.5">
                {lanes[lane].length === 0 && (
                  <Empty>
                    {run ? "Waiting…" : readOnly ? (
                      <>Recorded run: see the <Link href="/cases" className="font-semibold text-accent">cases</Link> and <Link href="/results" className="font-semibold text-accent">results</Link></>
                    ) : "Hit Start run"}
                  </Empty>
                )}
                {lanes[lane].map(({ ev, score }) => {
                  const hot = score !== undefined && score >= 0.4;
                  return (
                    <li key={ev.event_id} className={`animate-slide-in rounded-lg border-2 px-2.5 py-1.5 text-xs ${hot ? "border-ink bg-warn" : "border-line bg-panel"}`}>
                      <div className="flex justify-between gap-2">
                        <span className="truncate font-mono font-semibold">{ev.user_id}</span>
                        <span className="shrink-0 tabular-nums opacity-70">{ev.ts.slice(11, 19)}</span>
                      </div>
                      <div className="flex justify-between gap-2">
                        <span className="truncate opacity-70">{ev.country ?? ""} {ev.ip ?? ""}</span>
                        {score !== undefined && <span className={`tabular-nums ${hot ? "font-black" : "text-dim"}`}>{score.toFixed(2)}</span>}
                      </div>
                      {reveal && ev.truth?.campaign_id && <Badge tone="bad" className="mt-1">{ev.truth.campaign_id}{ev.truth.is_takeover_point ? " · takeover" : ""}</Badge>}
                    </li>
                  );
                })}
              </ul>
            </Card>
          ))}
        </div>
        <Card title="Cases opened" right={toasts.length > 0 && <Badge tone="bad">{toasts.length} new</Badge>} className={`flex ${run ? "h-[34rem]" : "h-64"} flex-col overflow-hidden !p-4`}>
          {toasts.length === 0 ? (
            <Empty>No cases yet. Quiet day.</Empty>
          ) : (
            <ul className="space-y-2.5">
              {toasts.map((c) => {
                const t = actionTone(c.action);
                return (
                  <li key={c.case_id} className="animate-slide-in">
                    <Link href={`/cases/${c.case_id}`} className={`block rounded-xl border-2 border-ink p-2.5 text-sm shadow-pop-sm transition-transform hover:-translate-y-0.5 ${TONE_FILL[t]}`}>
                      <div className="flex items-center justify-between gap-2">
                        <span className="truncate font-mono text-xs font-semibold">{c.case_id}</span>
                        <span className="rounded-full bg-ink px-2 py-px font-mono text-[11px] font-bold text-white">{c.action ?? "PENDING"}</span>
                      </div>
                      <div className="mt-0.5 font-display text-base font-bold">{c.action ? ACTION_WORDS[c.action] : "Deciding…"}</div>
                      <div className="text-xs font-medium opacity-80">
                        {c.user_id}, risk {c.risk_at_open.toFixed(2)}, {simTime(c.opened_at, c.day)}
                      </div>
                    </Link>
                  </li>
                );
              })}
            </ul>
          )}
          {runId && <Link href={`/cases?run_id=${runId}`} className="mt-auto pt-3 text-sm font-bold text-accent underline-offset-2 hover:underline">All cases for this run</Link>}
        </Card>
      </div>
    </div>
  );
}
