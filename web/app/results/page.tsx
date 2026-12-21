"use client";

import { CartesianGrid, Legend, Line, LineChart, ResponsiveContainer, Tooltip, XAxis, YAxis } from "recharts";
import { useApi } from "@/lib/api";
import type { BenchRow, BenchSummary } from "@/lib/types";
import { Async, Card, Empty, PageHeader } from "@/components/ui";

// Series colours on white: baseline a muted slate grey, Meko the brand cobalt.
const BASE = "#8c9aa6";
const MEKO = "#0a66ff";
const INK = "#0f1b26";
const axis = { stroke: INK, fontSize: 12 };
const tip = { contentStyle: { background: "#fff", border: `2px solid ${INK}`, borderRadius: 12, fontSize: 12 }, labelStyle: { color: INK, fontWeight: 700 } };

const legendText = (v: string) => <span style={{ color: INK, fontWeight: 600 }}>{v}</span>;
const fmt = (m: number | null, s: number | null) => (m === null ? "—" : `${+m.toFixed(2)}${s === null ? "" : ` ± ${+s.toFixed(2)}`}`);

const pct = (m: number | null) => (m === null ? "—" : `${Math.round(m * 100)}%`);
const whole = (m: number | null) => (m === null ? "—" : Math.round(m).toLocaleString("en-US"));
const HEADLINES = [
  [/caught/i, "Caught before takeover", "higher", pct],
  [/false/i, "False positives", "lower", (m: number | null) => (m === null ? "—" : m.toFixed(2))],
  [/tokens_per/i, "Tokens per decision", "lower", whole],
] as const;

// The headline metric: returning attackers stopped by memory, per seed (bench/results/runs/*.json).
function ReturningTile({ s }: { s: BenchSummary }) {
  const meko = s.returning_stopped?.meko ?? [];
  const base = s.returning_stopped?.baseline ?? [];
  const total = s.returning_total ?? 0;
  const show = (xs: number[]) => (xs.length === 0 ? "—" : new Set(xs).size === 1 ? `${xs[0]}/${total}` : `${(xs.reduce((a, b) => a + b, 0) / xs.length).toFixed(1)}/${total}`);
  const every = (xs: number[]) => (xs.length > 1 && new Set(xs).size === 1 ? `every seed (${xs.length})` : `mean of ${xs.length}`);
  return (
    <section className="flex h-full min-w-0 flex-col rounded-2xl border-2 border-ink bg-panel p-5 shadow-pop">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <h2 className="font-display text-base font-bold">Returning attackers blocked by memory</h2>
        <span className="rounded-full border-2 border-ink/25 px-2 py-px text-xs font-bold text-dim">higher is better</span>
      </div>
      {meko.length === 0 ? <Empty>Not reported</Empty> : (
        <>
          <p className="mt-3 flex flex-wrap items-baseline gap-x-3">
            <span className="font-display text-4xl font-black tracking-tight 2xl:text-5xl" style={{ color: MEKO }}>{show(meko)}</span>
            <span className="text-sm font-bold">Meko, {every(meko)}</span>
          </p>
          <p className="mt-4 text-sm"><span className="font-semibold">Baseline</span> <span className="font-mono">{show(base)}</span> <span className="text-dim">{base.length ? every(base) : ""}</span></p>
        </>
      )}
    </section>
  );
}

function MetricTile({ label, better, row, show }: { label: string; better: "higher" | "lower"; row: BenchRow | undefined; show: (m: number | null) => string }) {
  const max = Math.max(row?.baseline_mean ?? 0, row?.meko_mean ?? 0) || 1;
  const wins = row && row.meko_mean !== null && row.baseline_mean !== null && (better === "higher" ? row.meko_mean > row.baseline_mean : row.meko_mean < row.baseline_mean);
  return (
    <section className="flex h-full min-w-0 flex-col rounded-2xl border-2 border-ink bg-panel p-5 shadow-pop">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <h2 className="font-display text-base font-bold">{label}</h2>
        <span className="rounded-full border-2 border-ink/25 px-2 py-px text-xs font-bold text-dim">{better} is better</span>
      </div>
      {!row ? <Empty>Not reported</Empty> : (
        <>
          <p className="mt-3 flex flex-wrap items-baseline gap-x-3">
            <span className="font-display text-4xl font-black tracking-tight 2xl:text-5xl" style={{ color: MEKO }}>{show(row.meko_mean)}</span>
            <span className="text-sm font-bold">Meko</span>
            {wins ? <span className="rounded-full border-2 border-ink bg-good px-2 py-px text-xs font-bold">beats baseline</span> : row.meko_mean !== row.baseline_mean && <span className="rounded-full border-2 border-ink/30 px-2 py-px text-xs font-bold text-dim">baseline does better</span>}
          </p>
          <div className="mt-4 space-y-2 text-sm">
            {([["Meko", row.meko_mean, row.meko_std, MEKO], ["Baseline", row.baseline_mean, row.baseline_std, BASE]] as const).map(([name, m, s, color]) => (
              <div key={name} className="grid grid-cols-[5rem_minmax(0,1fr)_auto] items-center gap-3">
                <span className="font-semibold">{name}</span>
                <span className="block h-4 overflow-hidden rounded-full border-2 border-ink bg-bg" aria-hidden>
                  <span className="block h-full" style={{ width: `${((m ?? 0) / max) * 100}%`, background: color }} />
                </span>
                <span className="font-mono text-xs">{fmt(m, s)}</span>
              </div>
            ))}
          </div>
        </>
      )}
    </section>
  );
}

// Seeds per condition: the smallest n across rows and both conditions (every row should agree).
const seeds = (s: BenchSummary) => (s.rows.length ? Math.min(...s.rows.flatMap((r) => [r.n_baseline, r.n_meko])) : 0);

// The pre-registered benign-friction check (bench/results/benign_check.json), reported as it came out.
function BenignCheck({ s }: { s: BenchSummary }) {
  const b = s.benign_check;
  if (!b) return null;
  return (
    <div data-testid="benign-check" className="flex flex-wrap items-center gap-3 rounded-2xl border-2 border-ink bg-panel px-5 py-3 text-sm shadow-pop-sm">
      <span className={`rounded-full border-2 border-ink px-3 py-0.5 text-xs font-black ${b.passed ? "bg-good" : "bg-bad text-white"}`}>{b.passed ? "PASS" : "FAIL"}</span>
      <span>
        <b>Benign friction check:</b> Meko stepped up {b.mean.toFixed(1)} benign accounts a seed, the baseline {b.baseline_mean.toFixed(1)}.
        {!b.passed && " About half of the gap is the two travel decoys (see the README)."}
      </span>
    </div>
  );
}

function Results({ s }: { s: BenchSummary }) {
  return (
    <div className="space-y-6">
      <PageHeader
        title="Results"
        lede={<>Same simulated attacks, two ways. <b style={{ color: BASE }}>Baseline</b>: no shared memory. <b style={{ color: MEKO }}>Meko</b>: checks share attacker fingerprints. Mean ± std over {seeds(s)} seeded runs each.</>}
      />
      <BenignCheck s={s} />
      <div className="grid gap-6 md:grid-cols-2 xl:grid-cols-4">
        <ReturningTile s={s} />
        {HEADLINES.map(([re, label, better, show]) => <MetricTile key={label} label={label} better={better} show={show} row={s.rows.find((r) => re.test(r.metric))} />)}
      </div>
      <Card title="Lead time by day" right={<span className="text-xs font-semibold text-dim">events caught before takeover, higher is better</span>}>
        {s.lead_time_by_day.length === 0 ? <Empty>No per-day lead time yet.</Empty> : (
          <div className="h-80" data-testid="lead-chart">
            <ResponsiveContainer>
              <LineChart data={s.lead_time_by_day} margin={{ top: 8, right: 12, bottom: 0, left: 0 }}>
                <CartesianGrid stroke="#c9dae8" vertical={false} />
                <XAxis dataKey="day" {...axis} tickFormatter={(d) => `Day ${d}`} />
                <YAxis {...axis} width={40} />
                <Tooltip {...tip} labelFormatter={(d) => `Day ${d}`} />
                <Legend wrapperStyle={{ fontSize: 13 }} formatter={legendText} />
                <Line dataKey="baseline" stroke={BASE} strokeWidth={3} dot={{ r: 5, stroke: INK, strokeWidth: 2, fill: BASE }} connectNulls />
                <Line dataKey="meko" stroke={MEKO} strokeWidth={4} dot={{ r: 6, stroke: INK, strokeWidth: 2, fill: MEKO }} connectNulls />
              </LineChart>
            </ResponsiveContainer>
          </div>
        )}
      </Card>
      <Card title="Baseline vs Meko" right={<span className="text-xs font-semibold text-dim">mean ± std, n = runs</span>}>
        {s.rows.length === 0 ? <Empty>No benchmark rows yet.</Empty> : (
          <div className="overflow-x-auto">
            <table data-testid="bench-table" className="w-full text-sm">
              <thead className="text-left text-xs">
                <tr className="[&>th]:pb-2 [&>th]:font-bold"><th>Metric</th><th>Baseline</th><th>n</th><th>Meko</th><th>n</th></tr>
              </thead>
              <tbody className="font-mono">
                {s.rows.map((r) => (
                  <tr key={r.metric} className="border-t border-line [&>td]:pr-3">
                    <td className="py-2 font-sans">
                      <span className="font-semibold">{r.metric.replace(/_/g, " ")}</span>
                      <span className="ml-2 font-mono text-[11px] text-dim">{r.metric}</span>
                    </td>
                    <td>{fmt(r.baseline_mean, r.baseline_std)}</td>
                    <td className="text-dim">{r.n_baseline}</td>
                    <td className="font-bold" style={{ color: MEKO }}>{fmt(r.meko_mean, r.meko_std)}</td>
                    <td className="text-dim">{r.n_meko}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </Card>
      <section className="flex flex-wrap items-center gap-x-5 gap-y-3 rounded-2xl border-2 border-ink bg-ink p-4 text-white shadow-pop">
        <h2 className="font-display text-base font-bold">Reproduce it</h2>
        <pre className="min-w-0 flex-1 whitespace-pre-wrap break-all font-mono text-xs text-warn">{s.reproduce}</pre>
        <span className="text-xs opacity-70">From the repo root.</span>
      </section>
    </div>
  );
}

export default function ResultsPage() {
  const q = useApi<BenchSummary>("/bench/summary");
  return <Async q={q}>{(s) => <Results s={s} />}</Async>;
}
