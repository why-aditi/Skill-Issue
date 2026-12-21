"use client";

import { Background, Controls, Position, ReactFlow, type Edge, type Node } from "@xyflow/react";
import "@xyflow/react/dist/style.css";
import { useRouter } from "next/navigation";
import { useMemo } from "react";
import { useApi } from "@/lib/api";
import type { CaseSummary, PatternOut } from "@/lib/types";
import { Async, Empty, PageHeader } from "@/components/ui";

// Same palette as globals.css (React Flow styles nodes inline).
const INK = "#0f1b26";
const C = { pink: "#ff3d6e", pinkBg: "#ffe0e8", cobalt: "#0a66ff", mint: "#10c487", mintBg: "#d9f7ec", lemonBg: "#fff4c2", line: "#c9dae8" };
const box = (border: string, bg = "#ffffff", w = 2) => ({ background: bg, color: INK, border: `${w}px solid ${border}`, borderRadius: 12, fontSize: 11, fontWeight: 600, fontFamily: "ui-monospace, monospace", width: 180, boxShadow: `2px 2px 0 ${INK}` });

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
  // Story first: returning attackers and their cases at the top, quiet nodes below.
  const caseRank = (c: CaseSummary) =>
    returningCases.has(c.case_id) ? 0 : patterns.some((p) => returning.has(p.pattern_id) && p.source_case_ids.includes(c.case_id)) ? 1 : c.matched_pattern_ids.length ? 2 : 3;
  const patRank = (p: PatternOut) => (returning.has(p.pattern_id) ? 0 : p.source_case_ids.some((id) => caseIds.has(id)) ? 1 : 2);
  patterns = [...patterns].sort((a, b) => patRank(a) - patRank(b));
  cases = [...cases].sort((a, b) => caseRank(a) - caseRank(b));
  patterns.forEach((p, i) =>
    nodes.push({
      id: `p:${p.pattern_id}`,
      position: { x: 0, y: i * 90 },
      data: { label: `◆ ${p.pattern_id} · ${p.status}${returning.has(p.pattern_id) ? " · RETURNING" : ""}` },
      style: returning.has(p.pattern_id) ? box(C.pink, C.pinkBg, 3) : p.status === "promoted" ? box(INK, C.mintBg) : box(INK, C.lemonBg),
    }),
  );
  const accounts = [...new Set(cases.map((c) => c.user_id))];
  const returningAccounts = new Set(cases.filter((c) => returningCases.has(c.case_id)).map((c) => c.user_id));
  cases.forEach((c, i) =>
    nodes.push({ id: `c:${c.case_id}`, position: { x: 320, y: i * 60 }, data: { label: `${c.case_id} · D${c.day} · ${c.action ?? "…"}` }, style: box(returningCases.has(c.case_id) ? C.pink : INK, returningCases.has(c.case_id) ? C.pinkBg : "#ffffff") }),
  );
  accounts.forEach((u, i) => nodes.push({ id: `u:${u}`, position: { x: 640, y: i * 70 }, data: { label: `● ${u}` }, style: { ...box(returningAccounts.has(u) ? C.pink : INK), borderRadius: 999 } }));
  for (const p of patterns)
    for (const cid of p.source_case_ids)
      if (caseIds.has(cid)) edges.push({ id: `src:${p.pattern_id}:${cid}`, source: `p:${p.pattern_id}`, target: `c:${cid}`, label: "learned from", style: { stroke: C.cobalt, strokeWidth: 2 } });
  for (const [cid, pids] of Object.entries(matches))
    for (const pid of pids)
      if (patterns.some((p) => p.pattern_id === pid) && !edges.some((e) => e.id === `src:${pid}:${cid}`))
        edges.push({ id: `m:${pid}:${cid}`, source: `p:${pid}`, target: `c:${cid}`, label: "matched", animated: true, style: { stroke: C.pink, strokeWidth: 2.5 } });
  for (const c of cases) edges.push({ id: `a:${c.case_id}`, source: `c:${c.case_id}`, target: `u:${c.user_id}`, style: { stroke: C.line, strokeWidth: 1.5 } });
  for (const n of nodes) Object.assign(n, { sourcePosition: Position.Right, targetPosition: Position.Left });
  for (const e of edges) Object.assign(e, { labelStyle: { fill: INK, fontSize: 10, fontWeight: 700 }, labelBgStyle: { fill: "#eaf5ff" } });
  const focusCases = cases.filter((c) => caseRank(c) < 2);
  const focus = [...[...returning].map((id) => `p:${id}`), ...focusCases.map((c) => `c:${c.case_id}`), ...focusCases.map((c) => `u:${c.user_id}`)];
  return { nodes, edges, returning: returning.size, focus };
}

function Graph({ patterns, cases }: { patterns: PatternOut[]; cases: CaseSummary[] }) {
  const router = useRouter();
  const g = useMemo(() => buildGraph(patterns, cases), [patterns, cases]);
  if (g.nodes.length === 0) return <Empty>No fingerprints or cases yet.</Empty>;
  return (
    <>
      <div className="mb-4 flex flex-wrap items-stretch gap-3">
        <Stat n={patterns.length} label={`fingerprint${patterns.length === 1 ? "" : "s"}`} cls="bg-panel" />
        <Stat n={cases.length} label={`case${cases.length === 1 ? "" : "s"}`} cls="bg-panel" />
        <p className="flex items-center gap-2 rounded-2xl border-2 border-ink bg-bad px-4 py-2 font-bold text-white shadow-pop-sm">
          <span className="font-display text-2xl font-black">{g.returning}</span> returning attacker{g.returning === 1 ? "" : "s"}
        </p>
        <div className="ml-auto flex flex-wrap items-center gap-4 self-center text-xs font-semibold">
          <span className="flex items-center gap-1.5"><span aria-hidden className="h-1 w-6 rounded bg-accent" />learned from</span>
          <span className="flex items-center gap-1.5"><span aria-hidden className="h-1 w-6 rounded bg-bad" />matched later</span>
          <span className="flex items-center gap-1.5"><span aria-hidden className="h-3 w-3 rounded border-2 border-ink bg-[#d9f7ec]" />live</span>
          <span className="flex items-center gap-1.5"><span aria-hidden className="h-3 w-3 rounded border-2 border-ink bg-[#fff4c2]" />draft</span>
          <span className="text-dim">Click a case to open it</span>
        </div>
      </div>
      <div data-testid="memory-graph" className="h-[72vh] min-h-[480px] overflow-hidden rounded-2xl border-2 border-ink bg-panel shadow-pop">
        <ReactFlow nodes={g.nodes} edges={g.edges} fitView fitViewOptions={g.focus.length ? { nodes: g.focus.map((id) => ({ id })), padding: 0.15 } : undefined} colorMode="light" proOptions={{ hideAttribution: true }} onNodeClick={(_, n) => n.id.startsWith("c:") && router.push(`/cases/${n.id.slice(2)}`)}>
          <Background color="#b5cadb" gap={22} />
          <Controls />
        </ReactFlow>
      </div>
    </>
  );
}

const Stat = ({ n, label, cls }: { n: number; label: string; cls: string }) => (
  <p className={`flex items-center gap-2 rounded-2xl border-2 border-ink px-4 py-2 font-bold shadow-pop-sm ${cls}`}>
    <span className="font-display text-2xl font-black">{n}</span> {label}
  </p>
);

export default function MemoryPage() {
  const patterns = useApi<PatternOut[]>("/patterns");
  const cases = useApi<CaseSummary[]>("/cases");
  return (
    <>
      <PageHeader
        title="Memory map"
        lede="Fingerprints → cases → accounts. Pink = a returning attacker: matched by a case it wasn't learned from."
      />
      <Async q={patterns}>{(ps) => <Async q={cases}>{(cs) => <Graph patterns={ps} cases={cs} />}</Async>}</Async>
    </>
  );
}
