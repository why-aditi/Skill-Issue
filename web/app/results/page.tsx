"use client";

import { Bar, BarChart, CartesianGrid, Legend, Line, LineChart, ResponsiveContainer, Tooltip, XAxis, YAxis } from "recharts";
import { useApi } from "@/lib/api";
import type { BenchRow, BenchSummary } from "@/lib/types";
import { Async, Card, Empty, PageHeader } from "@/components/ui";

// Validated (dataviz validate_palette.js, dark surface #0d1117).
const BASE = "#8a8fd6";
const MEKO = "#1fae97";
const axis = { stroke: "#7d8a99", fontSize: 11 };
const tip = { contentStyle: { background: "#0d1117", border: "1px solid #1f2733", fontSize: 12 }, labelStyle: { color: "#d7e0ea" } };

const legendText = (v: string) => <span style={{ color: "#d7e0ea" }}>{v}</span>;
const fmt = (m: number | null, s: number | null) => (m === null ? "—" : `${+m.toFixed(2)}${s === null ? "" : ` ± ${+s.toFixed(2)}`}`);

const HEADLINES = [
  [/caught/i, "Caught before takeover"],
  [/false/i, "False positives"],
  [/token/i, "Tokens / decision"],
] as const;

function MetricBars({ label, row }: { label: string; row: BenchRow | undefined }) {
  return (
    <Card title={label}>
      {!row ? <Empty>Not reported</Empty> : (
        <div className="h-44">
          <ResponsiveContainer>
            <BarChart data={[{ name: row.metric, baseline: row.baseline_mean, meko: row.meko_mean }]} barGap={2}>
              <CartesianGrid stroke="#1f2733" vertical={false} />
              <XAxis dataKey="name" {...axis} />
              <YAxis {...axis} width={48} />
              <Tooltip {...tip} cursor={{ fill: "rgba(255,255,255,0.04)" }} />
              <Legend wrapperStyle={{ fontSize: 12 }} formatter={legendText} />
              <Bar dataKey="baseline" fill={BASE} radius={[4, 4, 0, 0]} maxBarSize={48} />
              <Bar dataKey="meko" fill={MEKO} radius={[4, 4, 0, 0]} maxBarSize={48} />
            </BarChart>
          </ResponsiveContainer>
        </div>
      )}
    </Card>
  );
}

function Results({ s }: { s: BenchSummary }) {
  return (
    <div className="space-y-5">
      <PageHeader
        title="Results"
        lede={<>The same simulated attacks, run with and without shared memory. <span style={{ color: BASE }}>Baseline</span> has no shared memory; <span style={{ color: MEKO }}>Meko</span> shares attacker fingerprints between checks. Values are the mean ± standard deviation over n seeded runs.</>}
      />
      <div className="grid gap-5 lg:grid-cols-[minmax(0,2fr)_minmax(0,1fr)]">
        <Card title="Lead time by day" right={<span className="text-xs text-dim">events caught before takeover; higher is better</span>}>
          {s.lead_time_by_day.length === 0 ? <Empty>No per-day lead time yet.</Empty> : (
            <div className="h-72" data-testid="lead-chart">
              <ResponsiveContainer>
                <LineChart data={s.lead_time_by_day}>
                  <CartesianGrid stroke="#1f2733" vertical={false} />
                  <XAxis dataKey="day" {...axis} tickFormatter={(d) => `Day ${d}`} />
                  <YAxis {...axis} width={40} />
                  <Tooltip {...tip} labelFormatter={(d) => `Day ${d}`} />
                  <Legend wrapperStyle={{ fontSize: 12 }} formatter={legendText} />
                  <Line dataKey="baseline" stroke={BASE} strokeWidth={2} dot={{ r: 4 }} connectNulls />
                  <Line dataKey="meko" stroke={MEKO} strokeWidth={2} dot={{ r: 4 }} connectNulls />
                </LineChart>
              </ResponsiveContainer>
            </div>
          )}
        </Card>
        <Card title="Reproduce these numbers">
          <p className="-mt-2 mb-3 text-sm text-dim">Run from the repository root.</p>
          <pre className="whitespace-pre-wrap break-all rounded bg-bg p-3 font-mono text-xs text-accent">{s.reproduce}</pre>
        </Card>
      </div>
      <div className="grid gap-5 md:grid-cols-3">
        {HEADLINES.map(([re, label]) => <MetricBars key={label} label={label} row={s.rows.find((r) => re.test(r.metric))} />)}
      </div>
      <Card title="Baseline against Meko" right={<span className="text-xs text-dim">mean ± std, n = number of runs</span>}>
        {s.rows.length === 0 ? <Empty>No benchmark rows yet.</Empty> : (
          <table data-testid="bench-table" className="w-full text-sm">
            <thead className="text-left text-xs text-dim">
              <tr className="[&>th]:font-medium"><th className="py-2">Metric</th><th>Baseline</th><th>n</th><th>Meko</th><th>n</th></tr>
            </thead>
            <tbody className="font-mono">
              {s.rows.map((r) => (
                <tr key={r.metric} className="border-t border-line">
                  <td className="py-2.5 font-sans">{r.metric.replace(/_/g, " ")}<span className="ml-2 font-mono text-xs text-dim">{r.metric}</span></td>
                  <td>{fmt(r.baseline_mean, r.baseline_std)}</td>
                  <td className="text-dim">{r.n_baseline}</td>
                  <td className="text-accent">{fmt(r.meko_mean, r.meko_std)}</td>
                  <td className="text-dim">{r.n_meko}</td>
                </tr>
              ))}
            </tbody>
          </table>
        )}
      </Card>
    </div>
  );
}

export default function ResultsPage() {
  const q = useApi<BenchSummary>("/bench/summary");
  return <Async q={q}>{(s) => <Results s={s} />}</Async>;
}
