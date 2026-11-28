"use client";

import Link from "next/link";
import { useState } from "react";
import { post, useApi } from "@/lib/api";
import type { PatternOut, SelfLearnOut } from "@/lib/types";
import { Async, Badge, Button, Card, Empty, ErrorBox } from "@/components/ui";

function DiffLines({ features }: { features: Record<string, unknown> }) {
  const { text, ...rest } = features;
  return (
    <pre className="overflow-x-auto whitespace-pre-wrap break-words rounded bg-bg p-2 font-mono text-xs leading-relaxed">
      {typeof text === "string" && <div className="text-good">+ {text}</div>}
      {Object.entries(rest).map(([k, v]) => (
        <div key={k} className="text-good/80">+ {k}: {typeof v === "string" ? v : JSON.stringify(v)}</div>
      ))}
    </pre>
  );
}

const Sources = ({ ids }: { ids: string[] }) => (
  <div className="flex flex-wrap gap-1 text-xs">
    <span className="text-dim">from</span>
    {ids.map((c) => <Link key={c} href={`/cases/${c}`} className="font-mono text-accent">{c}</Link>)}
    {ids.length === 0 && <span className="text-dim">no source case</span>}
  </div>
);

function SelfLearning() {
  const [day, setDay] = useState("");
  const q = useApi<SelfLearnOut[]>(`/selflearning${day ? `?day=${day}` : ""}`);
  return (
    <Card
      title="Self-learning (night shift)"
      right={
        <select value={day} onChange={(e) => setDay(e.target.value)} className="rounded border border-line bg-bg px-2 py-1 text-xs">
          <option value="">all days</option>
          {[1, 2, 3, 4, 5].map((d) => <option key={d} value={d}>Day {d}</option>)}
        </select>
      }
    >
      <Async q={q}>
        {(rows) =>
          rows.length === 0 ? <Empty>No self-learning runs yet.</Empty> : (
            <ul className="space-y-3">
              {rows.map((r, i) => (
                <li key={i} className="rounded border border-line p-3 text-sm">
                  <div className="flex justify-between text-xs text-dim"><span>Day {r.day} · weak search</span>{r.verdict && <Badge tone="good">{r.verdict}</Badge>}</div>
                  <p className="mt-1 font-mono text-xs">&ldquo;{r.query}&rdquo;</p>
                  <p className="mt-1 text-xs text-dim">gap filled: <span className="text-fg">{r.gap_kind}</span></p>
                  <p className="mt-2 font-mono text-lg">
                    <span className="text-bad">{r.score_before.toFixed(2)}</span>
                    <span className="mx-2 text-dim">→</span>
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
    <div className="grid grid-cols-[minmax(0,1fr)_minmax(0,1fr)_22rem] gap-4">
      <Card title="Drafts awaiting approval">
        {err && <div className="mb-3"><ErrorBox error={err} /></div>}
        <Async q={drafts}>
          {(ps) =>
            ps.length === 0 ? <Empty>No draft fingerprints. The Librarian drafts them after confirmed cases.</Empty> : (
              <ul data-testid="drafts" className="space-y-3">
                {ps.map((p) => (
                  <li key={p.pattern_id} data-testid={`draft-${p.pattern_id}`} className={`rounded-md border border-line p-3 ${leaving === p.pattern_id ? "animate-promote" : ""}`}>
                    <div className="mb-2 flex items-center justify-between font-mono text-xs"><span>{p.pattern_id}</span><Badge tone="warn">draft</Badge></div>
                    <DiffLines features={p.features} />
                    <div className="mt-2 flex items-center justify-between gap-2">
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
      <Card title="Promoted (shared memory)">
        <Async q={promoted}>
          {(ps) =>
            ps.length === 0 ? <Empty>Nothing promoted yet.</Empty> : (
              <ul data-testid="promoted" className="space-y-3">
                {ps.map((p) => (
                  <li key={p.pattern_id} data-testid={`promoted-${p.pattern_id}`} className="animate-slide-in rounded-md border border-good/40 p-3">
                    <div className="mb-2 flex items-center justify-between font-mono text-xs">
                      <span>{p.pattern_id}</span>
                      <span className="text-good">{p.used_by_agents} agents used this</span>
                    </div>
                    <DiffLines features={p.features} />
                    <div className="mt-2 flex justify-between text-xs text-dim">
                      <Sources ids={p.source_case_ids} />
                      {p.approved_by && <span>approved by {p.approved_by}</span>}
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
  );
}
