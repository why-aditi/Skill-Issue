"use client";

import Link from "next/link";
import { useState } from "react";
import { post, useApi, useReadOnly } from "@/lib/api";
import type { PatternOut, SelfLearnOut } from "@/lib/types";
import { Async, Badge, Button, Card, Empty, ErrorBox, FingerprintSummary, PageHeader } from "@/components/ui";

const Sources = ({ ids }: { ids: string[] }) => (
  <div className="flex flex-wrap gap-1 text-xs">
    <span className="text-dim">From</span>
    {ids.map((c) => <Link key={c} href={`/cases/${c}`} className="font-mono font-semibold text-accent underline-offset-2 hover:underline">{c}</Link>)}
    {ids.length === 0 && <span className="text-dim">no source case</span>}
  </div>
);

const Count = ({ n, label, tone }: { n: number | undefined; label: string; tone: string }) => (
  <div className={`rounded-2xl border-2 border-ink px-4 py-2 shadow-pop-sm ${tone}`}>
    <span className="font-display text-3xl font-black">{n ?? "–"}</span> <span className="text-sm font-bold">{label}</span>
  </div>
);

function SelfLearning() {
  const [day, setDay] = useState("");
  const q = useApi<SelfLearnOut[]>(`/selflearning${day ? `?day=${day}` : ""}`);
  return (
    <Card
      className="lg:col-span-2 xl:col-span-1"
      title="Overnight self-learning"
      right={
        <select value={day} onChange={(e) => setDay(e.target.value)} className="rounded-xl border-2 border-ink bg-panel px-2 py-1 text-xs font-semibold">
          <option value="">All days</option>
          {[1, 2, 3, 4, 5].map((d) => <option key={d} value={d}>Day {d}</option>)}
        </select>
      }
    >
      <p className="-mt-2 mb-4 text-sm text-dim">Weak memory search? The Librarian fills the gap and retries. Match score before → after, 0 to 1.</p>
      <Async q={q}>
        {(rows) =>
          rows.length === 0 ? <Empty>No self-learning runs yet.</Empty> : (
            <ul className="-mr-2 max-h-[78vh] space-y-3 overflow-y-auto pr-2">
              {rows.map((r, i) => (
                <li key={i} className="rounded-xl border-2 border-line p-3 text-sm">
                  <div className="flex items-center justify-between gap-2">
                    <p className="flex items-baseline gap-2 font-display text-2xl font-black tabular-nums">
                      <span className="text-bad">{r.score_before.toFixed(2)}</span>
                      <span aria-label="to" className="text-base text-dim">→</span>
                      <span className={r.score_after === null ? "text-base text-dim" : "text-good"}>{r.score_after === null ? "pending" : r.score_after.toFixed(2)}</span>
                    </p>
                    {r.verdict && <Badge tone={r.verdict === "verified" ? "good" : "dim"}>{r.verdict.replace(/_/g, " ")}</Badge>}
                  </div>
                  <p className="mt-1 text-xs font-semibold">Day {r.day}, filled: {r.gap_kind.replace(/_/g, " ")}</p>
                  <details className="mt-1 text-xs text-dim">
                    <summary className="cursor-pointer font-semibold select-none hover:text-fg">Search text</summary>
                    <p className="mt-1 font-mono leading-relaxed break-all">{r.query}</p>
                  </details>
                </li>
              ))}
            </ul>
          )
        }
      </Async>
    </Card>
  );
}

export default function PatternsPage() {
  const drafts = useApi<PatternOut[]>("/patterns?status=draft");
  const promoted = useApi<PatternOut[]>("/patterns?status=promoted");
  const [leaving, setLeaving] = useState<string | null>(null);
  const [err, setErr] = useState<string | null>(null);
  const readOnly = useReadOnly();

  async function act(p: PatternOut, kind: "approve" | "reject") {
    setErr(null);
    try {
      await post(`/patterns/${p.pattern_id}/${kind}`);
      if (kind === "approve") {
        setLeaving(p.pattern_id);
        await new Promise((r) => setTimeout(r, 700)); // let the promote animation play
      }
      setLeaving(null);
      drafts.reload();
      promoted.reload();
    } catch (e) {
      setErr((e as Error).message);
    }
  }

  return (
    <>
      <PageHeader
        title="Approvals"
        lede="Confirmed case → the Librarian drafts an attacker fingerprint. Approve it and every check scores matching events higher."
        actions={
          <>
            <Count n={drafts.data?.length} label="to review" tone="bg-warn" />
            <Count n={promoted.data?.length} label="live" tone="bg-good" />
          </>
        }
      />
      <div className="grid gap-6 lg:grid-cols-2 xl:grid-cols-[minmax(0,1fr)_minmax(0,1fr)_24rem]">
        <Card title="Drafts to review">
          {err && <div className="mb-3"><ErrorBox error={err} /></div>}
          {readOnly && <p data-testid="read-only-note" className="mb-3 text-xs font-semibold text-dim">Read-only demo: Approve and Reject are off.</p>}
          <Async q={drafts}>
            {(ps) =>
              ps.length === 0 ? <Empty>No drafts. Confirm a case to make one.</Empty> : (
                <ul data-testid="drafts" className="-mr-2 max-h-[78vh] space-y-3 overflow-y-auto pr-2">
                  {ps.map((p) => (
                    <li key={p.pattern_id} data-testid={`draft-${p.pattern_id}`} className={`rounded-xl border-2 border-ink bg-warn/20 p-4 ${leaving === p.pattern_id ? "animate-promote" : ""}`}>
                      <FingerprintSummary p={p} link={false} />
                      <div className="mt-3 flex flex-wrap items-center justify-between gap-2 border-t-2 border-ink/15 pt-3">
                        <Sources ids={p.source_case_ids} />
                        <div className="flex shrink-0 gap-2">
                          <Button variant="ghost" disabled={readOnly} onClick={() => act(p, "reject")}>Reject</Button>
                          <Button variant="good" disabled={readOnly} onClick={() => act(p, "approve")}>Approve</Button>
                        </div>
                      </div>
                    </li>
                  ))}
                </ul>
              )
            }
          </Async>
        </Card>
        <Card title="Live in every check">
          <Async q={promoted}>
            {(ps) =>
              ps.length === 0 ? <Empty>Nothing promoted yet.</Empty> : (
                <ul data-testid="promoted" className="-mr-2 max-h-[78vh] space-y-3 overflow-y-auto pr-2">
                  {ps.map((p) => (
                    <li key={p.pattern_id} data-testid={`promoted-${p.pattern_id}`} className="animate-slide-in rounded-xl border-2 border-ink bg-good/15 p-4">
                      <FingerprintSummary p={p} link={false} />
                      <div className="mt-3 flex flex-wrap items-center justify-between gap-2 border-t-2 border-ink/15 pt-3 text-xs">
                        <Sources ids={p.source_case_ids} />
                        <span className="rounded-full bg-ink px-2 py-0.5 font-bold text-white">{p.used_by_agents} agents used this</span>
                      </div>
                    </li>
                  ))}
                </ul>
              )
            }
          </Async>
        </Card>
        <SelfLearning />
      </div>
    </>
  );
}
