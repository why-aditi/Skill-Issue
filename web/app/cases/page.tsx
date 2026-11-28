"use client";

import Link from "next/link";
import { useRouter, useSearchParams } from "next/navigation";
import { Suspense } from "react";
import { simTime, useApi } from "@/lib/api";
import type { CaseStatus, CaseSummary } from "@/lib/types";
import { ActionBadge, Async, Badge, Card, Empty } from "@/components/ui";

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

  return (
    <Card
      title="Cases"
      right={
        <div className="flex gap-2 text-xs">
          <input placeholder="run_id" defaultValue={runId} onKeyDown={(e) => e.key === "Enter" && setParam("run_id", e.currentTarget.value)} className="w-40 rounded border border-line bg-bg px-2 py-1 font-mono" />
          <select value={status} onChange={(e) => setParam("status", e.target.value)} className="rounded border border-line bg-bg px-2 py-1">
            {STATUSES.map((s) => (
              <option key={s} value={s}>{s || "any status"}</option>
            ))}
          </select>
        </div>
      }
    >
      <Async q={q}>
        {(cases) =>
          cases.length === 0 ? (
            <Empty>No cases match. Start a run on Live Hive.</Empty>
          ) : (
            <table className="w-full text-sm">
              <thead className="text-left text-xs uppercase tracking-wider text-dim">
                <tr><th className="py-2">Case</th><th>Account</th><th>Opened (sim)</th><th>Risk</th><th>Status</th><th>Action</th></tr>
              </thead>
              <tbody className="font-mono">
                {cases.map((c) => (
                  <tr key={c.case_id} className="border-t border-line hover:bg-white/5">
                    <td className="py-2"><Link className="text-accent" href={`/cases/${c.case_id}`}>{c.case_id}</Link></td>
                    <td>{c.user_id}</td>
                    <td className="text-dim">{simTime(c.opened_at, c.day)}</td>
                    <td>{c.risk_at_open.toFixed(2)}</td>
                    <td><Badge>{c.status}</Badge></td>
                    <td><ActionBadge action={c.action} /></td>
                  </tr>
                ))}
              </tbody>
            </table>
          )
        }
      </Async>
    </Card>
  );
}

export default function CasesPage() {
  return (
    <Suspense>
      <CasesList />
    </Suspense>
  );
}
