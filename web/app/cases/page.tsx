"use client";

import Link from "next/link";
import { useRouter, useSearchParams } from "next/navigation";
import { Suspense } from "react";
import { simTime, useApi } from "@/lib/api";
import type { CaseStatus, CaseSummary } from "@/lib/types";
import { ACTION_WORDS, ActionBadge, Async, Card, Empty, PageHeader, STATUS_WORDS, actionTone } from "@/components/ui";

const STATUSES: (CaseStatus | "")[] = ["", "open", "decided", "confirmed", "dismissed"];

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

  const tone = { bad: "text-bad", warn: "text-warn", good: "text-good", dim: "text-dim" } as const;
  const bar = { bad: "bg-bad", warn: "bg-warn", good: "bg-good", dim: "bg-dim" } as const;
  return (
    <>
      <PageHeader
        title="Cases"
        lede="Each case is one account the system grew suspicious of. Open a case to see what it decided and why."
        actions={
          <>
            <label className="flex items-center gap-2 text-xs text-dim">
              Run
              <input placeholder="run_id" defaultValue={runId} onKeyDown={(e) => e.key === "Enter" && setParam("run_id", e.currentTarget.value)} className="w-44 rounded-md border border-line bg-panel px-2.5 py-1.5 font-mono text-sm text-fg" />
            </label>
            <label className="flex items-center gap-2 text-xs text-dim">
              Status
              <select value={status} onChange={(e) => setParam("status", e.target.value)} className="rounded-md border border-line bg-panel px-2.5 py-1.5 text-sm text-fg">
                {STATUSES.map((s) => (
                  <option key={s} value={s}>{s ? STATUS_WORDS[s] : "Any status"}</option>
                ))}
              </select>
            </label>
          </>
        }
      />
      <Card>
        <Async q={q}>
          {(cases) =>
            cases.length === 0 ? (
              <Empty>No cases match. Start a run on Live Hive, or clear the filters.</Empty>
            ) : (
              <div className="overflow-x-auto">
                <table className="w-full text-sm">
                  <thead className="text-left text-xs text-dim">
                    <tr className="[&>th]:pb-3 [&>th]:font-medium">
                      <th>Case</th><th>Account</th><th>Decision</th><th className="w-44">Risk at opening</th><th>Review</th><th>Opened (simulated time)</th>
                    </tr>
                  </thead>
                  <tbody>
                    {cases.map((c) => {
                      const t = actionTone(c.action);
                      return (
                        <tr key={c.case_id} className="border-t border-line transition-colors hover:bg-white/[0.03] [&>td]:py-3 [&>td]:pr-4">
                          <td><Link className="font-mono text-accent underline-offset-2 hover:underline" href={`/cases/${c.case_id}`}>{c.case_id}</Link></td>
                          <td className="font-mono">{c.user_id}</td>
                          <td>
                            <span className="flex items-center gap-2">
                              <span className={`font-medium ${tone[t]}`}>{c.action ? ACTION_WORDS[c.action] : "Pending"}</span>
                              <ActionBadge action={c.action} />
                            </span>
                          </td>
                          <td>
                            <span className="flex items-center gap-2">
                              <span className="w-9 tabular-nums">{c.risk_at_open.toFixed(2)}</span>
                              <span className="h-1.5 w-24 overflow-hidden rounded-full bg-line" aria-hidden>
                                <span className={`block h-full rounded-full ${bar[t]}`} style={{ width: `${Math.min(1, c.risk_at_open) * 100}%` }} />
                              </span>
                            </span>
                          </td>
                          <td className="text-dim">{STATUS_WORDS[c.status] ?? c.status}</td>
                          <td className="text-dim">{simTime(c.opened_at, c.day)}</td>
                        </tr>
                      );
                    })}
                  </tbody>
                </table>
              </div>
            )
          }
        </Async>
      </Card>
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
