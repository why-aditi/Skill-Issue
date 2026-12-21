"use client";

import Link from "next/link";
import { useRouter, useSearchParams } from "next/navigation";
import { Suspense } from "react";
import { simTime, useApi } from "@/lib/api";
import type { Action, CaseStatus, CaseSummary } from "@/lib/types";
import { ACTION_WORDS, ActionBadge, Async, Badge, Bar, Card, Empty, PageHeader, STATUS_TONE, STATUS_WORDS, TONE_FILL, actionTone } from "@/components/ui";

const STATUSES: (CaseStatus | "")[] = ["", "open", "decided", "confirmed", "dismissed"];
const ACTIONS: Action[] = ["BLOCK", "STEP_UP", "ALLOW"];

function Tally({ cases }: { cases: CaseSummary[] }) {
  return (
    <div className="grid grid-cols-2 gap-3 md:grid-cols-4">
      <div className="rounded-2xl border-2 border-ink bg-ink px-5 py-4 text-white shadow-pop-sm">
        <p className="text-sm font-semibold opacity-75">Cases</p>
        <p className="font-display text-4xl font-black">{cases.length}</p>
      </div>
      {ACTIONS.map((a) => (
        <div key={a} className={`rounded-2xl border-2 border-ink px-5 py-4 shadow-pop-sm ${TONE_FILL[actionTone(a)]}`}>
          <p className="text-sm font-semibold opacity-80">{ACTION_WORDS[a]}</p>
          <p className="font-display text-4xl font-black">{cases.filter((c) => c.action === a).length}</p>
        </div>
      ))}
    </div>
  );
}

function CasesList() {
  const sp = useSearchParams();
  const router = useRouter();
  const runId = sp.get("run_id") ?? "";
  const status = sp.get("status") ?? "";
  const qs = new URLSearchParams(Object.entries({ run_id: runId, status }).filter(([, v]) => v)).toString();
  const q = useApi<CaseSummary[]>(`/cases${qs ? `?${qs}` : ""}`);
  const setParam = (k: string, v: string) => {
    const p = new URLSearchParams(sp.toString());
    if (v) p.set(k, v);
    else p.delete(k);
    router.replace(`/cases?${p}`);
  };

  return (
    <>
      <PageHeader
        title="Cases"
        lede="One case = one account that looked fishy. Open it to see the call and why."
        actions={
          <label className="flex items-center gap-2 text-sm font-semibold">
            Run
            <input placeholder="run_id, then Enter" defaultValue={runId} onKeyDown={(e) => e.key === "Enter" && setParam("run_id", e.currentTarget.value)} className="w-52 rounded-xl border-2 border-ink bg-panel px-3 py-1.5 font-mono text-sm" />
          </label>
        }
      />
      <div role="group" aria-label="Status" className="mb-5 flex flex-wrap items-center gap-2">
        {STATUSES.map((s) => {
          const on = s === status;
          return (
            <button
              key={s}
              type="button"
              aria-pressed={on}
              onClick={() => setParam("status", s)}
              className={`rounded-full border-2 px-3.5 py-1 text-sm font-bold transition-colors ${on ? "border-ink bg-ink text-white" : "border-ink/25 bg-panel hover:border-ink"}`}
            >
              {s ? STATUS_WORDS[s] : "All"}
            </button>
          );
        })}
      </div>
      <Async q={q}>
        {(cases) => (
          <div className="space-y-5">
            {cases.length > 0 && <Tally cases={cases} />}
            <Card className="!p-0 overflow-hidden">
              {cases.length === 0 ? (
                <Empty>No cases here. Start a run on Live Hive, or clear the filters.</Empty>
              ) : (
                <div className="overflow-x-auto">
                  <table className="w-full text-sm">
                    <thead className="border-b-2 border-ink bg-bg text-left text-xs">
                      <tr className="[&>th]:px-5 [&>th]:py-3 [&>th]:font-bold">
                        <th>Case</th><th>Account</th><th>Decision</th><th className="w-60">Risk</th><th>Review</th><th>Opened (sim)</th>
                      </tr>
                    </thead>
                    <tbody>
                      {cases.map((c) => {
                        const t = actionTone(c.action);
                        return (
                          <tr key={c.case_id} className="border-t border-line transition-colors hover:bg-warn/25 [&>td]:px-5 [&>td]:py-3">
                            <td><Link className="font-mono font-semibold text-accent underline-offset-2 hover:underline" href={`/cases/${c.case_id}`}>{c.case_id}</Link></td>
                            <td className="font-mono">{c.user_id}</td>
                            <td>
                              <span className="flex items-center gap-2">
                                <ActionBadge action={c.action} />
                                <span className="font-semibold">{c.action ? ACTION_WORDS[c.action] : "Pending"}</span>
                              </span>
                            </td>
                            <td>
                              <span className="flex items-center gap-3">
                                <span className="w-9 font-bold tabular-nums">{c.risk_at_open.toFixed(2)}</span>
                                <Bar value={c.risk_at_open} tone={t} className="w-36" />
                              </span>
                            </td>
                            <td><Badge tone={STATUS_TONE[c.status] ?? "dim"}>{STATUS_WORDS[c.status] ?? c.status}</Badge></td>
                            <td className="text-dim">{simTime(c.opened_at, c.day)}</td>
                          </tr>
                        );
                      })}
                    </tbody>
                  </table>
                </div>
              )}
            </Card>
          </div>
        )}
      </Async>
    </>
  );
}

export default function CasesPage() {
  return (
    <Suspense>
      <CasesList />
    </Suspense>
  );
}
