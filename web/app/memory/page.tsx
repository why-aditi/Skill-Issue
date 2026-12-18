"use client";

import { Background, Controls, Position, ReactFlow, type Edge, type Node } from "@xyflow/react";
import "@xyflow/react/dist/style.css";
import { useRouter } from "next/navigation";
import { useMemo } from "react";
import { useApi } from "@/lib/api";
import type { CaseSummary, PatternOut } from "@/lib/types";
import { Async, Card, Empty, PageHeader } from "@/components/ui";

const box = (border: string, bg = "#0d1117") => ({ background: bg, color: "#d7e0ea", border: `1px solid ${border}`, borderRadius: 8, fontSize: 11, fontFamily: "ui-monospace, monospace", width: 170 });

function buildGraph(patterns: PatternOut[], cases: CaseSummary[]) {
  const matches = Object.fromEntries(cases.map((c) => [c.case_id, c.matched_pattern_ids]));
  const nodes: Node[] = [];
  const edges: Edge[] = [];
  const caseIds = new Set(cases.map((c) => c.case_id));
  // A returning attacker = a fingerprint matched by a case that didn't create it.
  const returning = new Set<string>();
  const returningCases = new Set<string>();
  for (const [cid, pids] of Object.entries(matches))
    for (const pid of pids) {
      const p = patterns.find((x) => x.pattern_id === pid);
      if (p && !p.source_case_ids.includes(cid)) {
        returning.add(pid);
        returningCases.add(cid);
      }
    }
  patterns.forEach((p, i) =>
    nodes.push({
      id: `p:${p.pattern_id}`,
      position: { x: 0, y: i * 90 },
      data: { label: `◆ ${p.pattern_id} · ${p.status}${returning.has(p.pattern_id) ? " · RETURNING" : ""}` },
      style: returning.has(p.pattern_id) ? box("#f43f5e", "#2a0d14") : box(p.status === "promoted" ? "#4ade80" : "#3ee0c5"),
    }),
  );
  const accounts = [...new Set(cases.map((c) => c.user_id))];
  const returningAccounts = new Set(cases.filter((c) => returningCases.has(c.case_id)).map((c) => c.user_id));
  cases.forEach((c, i) =>
    nodes.push({ id: `c:${c.case_id}`, position: { x: 320, y: i * 60 }, data: { label: `${c.case_id} · D${c.day} · ${c.action ?? "…"}` }, style: box(returningCases.has(c.case_id) ? "#f43f5e" : "#1f2733") }),
  );
  accounts.forEach((u, i) => nodes.push({ id: `u:${u}`, position: { x: 640, y: i * 70 }, data: { label: `● ${u}` }, style: box(returningAccounts.has(u) ? "#f43f5e" : "#7d8a99") }));
  for (const p of patterns)
    for (const cid of p.source_case_ids)
      if (caseIds.has(cid)) edges.push({ id: `src:${p.pattern_id}:${cid}`, source: `p:${p.pattern_id}`, target: `c:${cid}`, label: "learned from", style: { stroke: "#3ee0c5" } });
  for (const [cid, pids] of Object.entries(matches))
    for (const pid of pids)
      if (patterns.some((p) => p.pattern_id === pid) && !edges.some((e) => e.id === `src:${pid}:${cid}`))
        edges.push({ id: `m:${pid}:${cid}`, source: `p:${pid}`, target: `c:${cid}`, label: "matched", animated: true, style: { stroke: "#f43f5e" } });
  for (const c of cases) edges.push({ id: `a:${c.case_id}`, source: `c:${c.case_id}`, target: `u:${c.user_id}`, style: { stroke: "#1f2733" } });
  for (const n of nodes) Object.assign(n, { sourcePosition: Position.Right, targetPosition: Position.Left });
  for (const e of edges) Object.assign(e, { labelStyle: { fill: "#d7e0ea", fontSize: 10 }, labelBgStyle: { fill: "#0d1117" } });
  return { nodes, edges, returning: returning.size };
}

function Graph({ patterns, cases }: { patterns: PatternOut[]; cases: CaseSummary[] }) {
  const router = useRouter();
  const g = useMemo(() => buildGraph(patterns, cases), [patterns, cases]);
  if (g.nodes.length === 0) return <Empty>No fingerprints or cases yet.</Empty>;
  return (
    <>
      <div className="mb-3 flex flex-wrap items-center gap-x-6 gap-y-2 text-sm">
        <span>{patterns.length} fingerprints</span>
        <span>{cases.length} cases</span>
        <span className="font-semibold text-bad">{g.returning} returning attacker{g.returning === 1 ? "" : "s"}</span>
        <span className="ml-auto flex flex-wrap gap-4 text-xs text-dim">
          <span className="flex items-center gap-1.5"><span aria-hidden className="h-0.5 w-5 bg-accent" />learned from</span>
          <span className="flex items-center gap-1.5"><span aria-hidden className="h-0.5 w-5 bg-bad" />matched later</span>
          <span>Click a case to open it</span>
        </span>
      </div>
      <div data-testid="memory-graph" className="h-[68vh] overflow-hidden rounded-lg border border-line bg-bg">
        <ReactFlow nodes={g.nodes} edges={g.edges} fitView colorMode="dark" proOptions={{ hideAttribution: true }} onNodeClick={(_, n) => n.id.startsWith("c:") && router.push(`/cases/${n.id.slice(2)}`)}>
          <Background />
          <Controls />
        </ReactFlow>
      </div>
    </>
  );
}

export default function MemoryPage() {
  const patterns = useApi<PatternOut[]>("/patterns");
  const cases = useApi<CaseSummary[]>("/cases");
  return (
    <>
      <PageHeader
        title="Memory map"
        lede="Attacker fingerprints on the left, the cases that taught or matched them in the middle, accounts on the right. Red marks a returning attacker: a fingerprint matched by a case it was not learned from."
      />
      <Card>
        <Async q={patterns}>{(ps) => <Async q={cases}>{(cs) => <Graph patterns={ps} cases={cs} />}</Async>}</Async>
      </Card>
    </>
  );
}
