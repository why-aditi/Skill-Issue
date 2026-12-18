"use client";

import Link from "next/link";
import { useState } from "react";
import { post, useApi } from "@/lib/api";
import type { PatternOut, SelfLearnOut } from "@/lib/types";
import { Async, Badge, Button, Card, Empty, ErrorBox, FingerprintSummary, PageHeader } from "@/components/ui";

const Sources = ({ ids }: { ids: string[] }) => (
  <div className="flex flex-wrap gap-1 text-xs">
    <span className="text-dim">Learned from</span>
    {ids.map((c) => <Link key={c} href={`/cases/${c}`} className="font-mono text-accent underline-offset-2 hover:underline">{c}</Link>)}
    {ids.length === 0 && <span className="text-dim">no source case</span>}
  </div>
);

function SelfLearning() {
  const [day, setDay] = useState("");
  const q = useApi<SelfLearnOut[]>(`/selflearning${day ? `?day=${day}` : ""}`);
  return (
    <Card
      title="Self-learning overnight"
      right={
        <select value={day} onChange={(e) => setDay(e.target.value)} className="rounded-md border border-line bg-bg px-2 py-1 text-xs">
          <option value="">All days</option>
          {[1, 2, 3, 4, 5].map((d) => <option key={d} value={d}>Day {d}</option>)}
        </select>
      }
    >
      <p className="-mt-2 mb-4 text-sm text-dim">When a memory search came back weak, the Librarian filled the gap and searched again. The numbers are the match score before and after, from 0 to 1.</p>
      <Async q={q}>
        {(rows) =>
          rows.length === 0 ? <Empty>No self-learning runs yet.</Empty> : (
            <ul className="space-y-3">
              {rows.map((r, i) => (
                <li key={i} className="rounded-lg border border-line bg-bg/60 p-3 text-sm">
                  <div className="flex items-center justify-between text-xs text-dim"><span>Day {r.day}, weak search</span>{r.verdict && <Badge tone={r.verdict === "verified" ? "good" : "dim"}>{r.verdict.replace(/_/g, " ")}</Badge>}</div>
                  <p className="mt-1.5 line-clamp-4 font-mono text-xs leading-relaxed break-all text-fg/85" title={r.query}>{r.query}</p>
                  <p className="mt-1 text-xs text-dim">Gap filled: <span className="text-fg">{r.gap_kind.replace(/_/g, " ")}</span></p>
                  <p className="mt-2 flex items-baseline gap-2 text-lg font-semibold tabular-nums">
                    <span className="text-bad">{r.score_before.toFixed(2)}</span>
                    <span className="text-sm font-normal text-dim">to</span>
                    <span className={r.score_after === null ? "text-dim" : "text-good"}>{r.score_after === null ? "pending" : r.score_after.toFixed(2)}</span>
                  </p>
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
        lede="After a case is confirmed, the Librarian drafts an attacker fingerprint from it. Approve a draft to share it with every check; promoted fingerprints raise the risk score of any event that matches them."
      />
      <div className="grid gap-5 lg:grid-cols-2 xl:grid-cols-[minmax(0,1fr)_minmax(0,1fr)_22rem]">
        <Card title="Drafts awaiting approval">
          {err && <div className="mb-3"><ErrorBox error={err} /></div>}
          <Async q={drafts}>
            {(ps) =>
              ps.length === 0 ? <Empty>No draft fingerprints. The Librarian drafts them after confirmed cases.</Empty> : (
                <ul data-testid="drafts" className="space-y-3">
                  {ps.map((p) => (
                    <li key={p.pattern_id} data-testid={`draft-${p.pattern_id}`} className={`rounded-lg border border-warn/40 bg-bg/60 p-4 ${leaving === p.pattern_id ? "animate-promote" : ""}`}>
                      <FingerprintSummary p={p} link={false} />
                      <div className="mt-3 flex flex-wrap items-center justify-between gap-2 border-t border-line pt-3">
                        <Sources ids={p.source_case_ids} />
                        <div className="flex shrink-0 gap-2">
                          <Button variant="ghost" onClick={() => act(p, "reject")}>Reject</Button>
                          <Button variant="good" onClick={() => act(p, "approve")}>Approve</Button>
                        </div>
                      </div>
                    </li>
                  ))}
                </ul>
              )
            }
          </Async>
        </Card>
        <Card title="Promoted, shared with every check">
          <Async q={promoted}>
            {(ps) =>
              ps.length === 0 ? <Empty>Nothing promoted yet.</Empty> : (
                <ul data-testid="promoted" className="space-y-3">
                  {ps.map((p) => (
                    <li key={p.pattern_id} data-testid={`promoted-${p.pattern_id}`} className="animate-slide-in rounded-lg border border-good/40 bg-bg/60 p-4">
                      <FingerprintSummary p={p} link={false} />
                      <div className="mt-3 flex flex-wrap items-center justify-between gap-2 border-t border-line pt-3 text-xs">
                        <Sources ids={p.source_case_ids} />
                        <span className="text-good">{p.used_by_agents} agents used this</span>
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
