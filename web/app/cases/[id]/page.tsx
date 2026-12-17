"use client";

import Link from "next/link";
import { useParams } from "next/navigation";
import { useState } from "react";
import { API_URL, post, simTime, useApi, useReveal, withReveal } from "@/lib/api";
import type { CaseDetail, CaseTrace, EvidenceBullet } from "@/lib/types";
import { ActionBadge, Async, Badge, Button, Card, Empty, ErrorBox, actionTone } from "@/components/ui";

// Plain-English meaning of each action and the page's terms: first-time readers had to guess them (Dec 2026 pilot).
const ACTION_MEANING: Record<string, string> = {
  ALLOW: "ALLOW: let the activity through.",
  STEP_UP: "STEP_UP: ask the account owner for extra verification, such as a one-time code, before going on.",
  BLOCK: "BLOCK: stop the activity and lock the account until it is checked.",
};

const fpText = (f: Record<string, unknown>) => (typeof f.text === "string" ? f.text : JSON.stringify(f));

function sourceHref(b: EvidenceBullet) {
  if (b.source_kind === "event") return `#ev-${b.source_id}`;
  if (b.source_kind === "signal") return `#sig-${b.source_id}`;
  if (b.source_kind === "fingerprint") return `#fp-${b.source_id}`;
  return null; // playbook passages have no page of their own
}

function WhyPanel({ t }: { t: CaseTrace }) {
  const cost = [
    ["tokens", t.cost.tokens],
    ["Meko searches", t.cost.meko_searches],
    ["latency", t.cost.latency_ms === undefined ? undefined : `${t.cost.latency_ms} ms`],
  ].filter(([, v]) => v !== undefined);
  return (
    <div data-testid="why-panel" className="space-y-4">
      {t.llm_error && <ErrorBox error="The analyst LLM call failed; this trace is partial." />}
      <p data-testid="verdict-sentence" className="text-lg font-medium leading-snug">{t.verdict_sentence}</p>
      <p data-testid="terms" className="text-xs text-dim">
        Terms: ASN = the network (internet provider) a login came from. fp_… = a device ID; fp_cs_… and similar = an
        attacker fingerprint learned from earlier confirmed cases. ua_family = browser and operating system.
      </p>
      <div>
        <h3 className="mb-1 text-xs uppercase tracking-wider text-dim">Evidence</h3>
        <ol data-testid="evidence" className="list-decimal space-y-1.5 pl-5">
          {t.evidence.map((b, i) => {
            const href = sourceHref(b);
            return (
              <li key={i}>
                {b.text}{" "}
                {href ? (
                  <a href={href} className="font-mono text-xs text-accent">[{b.source_kind} {b.source_id}]</a>
                ) : (
                  <Badge>{b.source_kind} {b.source_id}</Badge>
                )}
              </li>
            );
          })}
        </ol>
        {t.evidence.length === 0 && <Empty>No evidence recorded.</Empty>}
      </div>
      <div className="grid grid-cols-2 gap-4">
        <div>
          <h3 className="mb-1 text-xs uppercase tracking-wider text-dim">What the agent considered</h3>
          <ol className="list-decimal space-y-1 pl-5 text-sm">{t.steps_considered.map((s, i) => <li key={i}>{s}</li>)}</ol>
        </div>
        <div>
          <h3 className="mb-1 text-xs uppercase tracking-wider text-dim">What would change its mind</h3>
          <p className="text-sm">{t.what_would_change_my_mind}</p>
        </div>
      </div>
      <p data-testid="cost-line" className="font-mono text-xs text-dim">
        Cost: {cost.map(([k, v]) => `${typeof v === "number" ? v.toLocaleString() : v} ${k}`).join(" · ") || "not recorded"}
      </p>
      <details className="rounded border border-line p-2 text-xs">
        <summary className="cursor-pointer text-dim">Technical details</summary>
        <pre className="mt-2 max-h-80 overflow-auto whitespace-pre-wrap break-all font-mono">{JSON.stringify(t.technical, null, 2)}</pre>
      </details>
    </div>
  );
}

export default function CasePage() {
  const { id } = useParams<{ id: string }>();
  const reveal = useReveal();
  const q = useApi<CaseDetail>(withReveal(`/cases/${id}`, reveal));
  const trace = useApi<CaseTrace>(`/cases/${id}/trace`);
  const [busy, setBusy] = useState(false);
  const [actErr, setActErr] = useState<string | null>(null);

  async function verdict(kind: "confirm" | "dismiss") {
    setBusy(true);
    setActErr(null);
    try {
      await post(`/cases/${id}/${kind}`);
      q.reload();
    } catch (e) {
      setActErr((e as Error).message);
    } finally {
      setBusy(false);
    }
  }

  return (
    <Async q={q}>
      {(c) => (
        <div className="space-y-4">
          <section data-testid="verdict-card" className={`rounded-lg border p-5 bg-panel ${{ bad: "border-bad/60", warn: "border-warn/60", good: "border-good/60", dim: "border-line" }[actionTone(c.decision?.action)]}`}>
            <div className="flex flex-wrap items-center gap-3">
              <span className="text-2xl font-bold"><ActionBadge action={c.decision?.action ?? c.action} /></span>
              <span className="font-mono text-lg">{c.user_id}</span>
              <Badge>{c.status}</Badge>
              <span className="font-mono text-xs text-dim">{c.case_id} · opened {simTime(c.opened_at, c.day)} · risk {c.risk_at_open.toFixed(2)}</span>
              {c.decision && <span className="font-mono text-xs text-dim">confidence {c.decision.confidence.toFixed(2)} · decided {simTime(c.decision.decided_at, c.day)}</span>}
              <div className="ml-auto flex gap-2">
                <a href={`${API_URL}/cases/${id}/artifact`} target="_blank" rel="noreferrer" className="rounded-md border border-line px-3 py-1.5 text-sm hover:bg-white/5">Download case file</a>
                <Button variant="good" disabled={busy || c.status === "confirmed"} onClick={() => verdict("confirm")}>Confirm</Button>
                <Button variant="bad" disabled={busy || c.status === "dismissed"} onClick={() => verdict("dismiss")}>Dismiss</Button>
              </div>
            </div>
            {c.takeover_lead_events !== null && (
              <p data-testid="lead" className="mt-3 text-lg font-semibold text-good">Caught {c.takeover_lead_events} steps before takeover</p>
            )}
            {(c.decision?.action ?? c.action) && (
              <p data-testid="action-meaning" className="mt-2 text-sm">
                {ACTION_MEANING[(c.decision?.action ?? c.action) as string]} Risk = how suspicious the account&apos;s
                activity scored (0–1); confidence = how sure the analyst is of this decision.
              </p>
            )}
            {actErr && <div className="mt-3"><ErrorBox error={actErr} /></div>}
          </section>

          <div className="grid grid-cols-[minmax(0,3fr)_minmax(0,2fr)] gap-4">
            <Card title="Why?">
              <Async q={trace}>{(t) => <WhyPanel t={t} />}</Async>
            </Card>
            <div className="space-y-4">
              <Card title={`Matched fingerprints (${c.matched_patterns.length})`}>
                {c.matched_patterns.length === 0 ? (
                  <Empty>No shared fingerprint matched.</Empty>
                ) : (
                  <ul className="space-y-2">
                    {c.matched_patterns.map((p) => (
                      <li key={p.pattern_id} id={`fp-${p.pattern_id}`} className="rounded border border-accent/40 p-2 target:ring-2 target:ring-accent">
                        <div className="flex justify-between font-mono text-xs"><Link href="/patterns" className="text-accent">{p.pattern_id}</Link><Badge>{p.status}</Badge></div>
                        <p className="mt-1 font-mono text-xs text-dim">{fpText(p.features)}</p>
                      </li>
                    ))}
                  </ul>
                )}
              </Card>
              <Card title={`Signals (${c.signals.length})`}>
                {c.signals.length === 0 ? <Empty>No signals ≥ 0.4.</Empty> : (
                  <>
                  <p className="mb-1 text-xs text-dim">Up to the decision. Score + fingerprint boost = final, capped at 1.00.</p>
                  <ul className="space-y-1 font-mono text-xs">
                    {c.signals.map((s) => (
                      <li key={`${s.event_id}-${s.agent}`} id={`sig-${s.event_id}`} className="flex justify-between gap-2 rounded px-1 target:ring-2 target:ring-accent">
                        <span>{s.agent} · {s.event_id}</span>
                        <span>{s.base_score.toFixed(2)}{s.pattern_boost ? <span className="text-accent"> +{s.pattern_boost.toFixed(2)}</span> : null} = <b>{s.final_score.toFixed(2)}</b></span>
                      </li>
                    ))}
                  </ul>
                  </>
                )}
              </Card>
            </div>
          </div>

          <Card title={`Evidence timeline (${c.events.length} events)`}>
            {c.events.length === 0 ? <Empty>No events.</Empty> : (
              <ol className="space-y-1 font-mono text-xs">
                {c.events.map((e) => (
                  <li key={e.event_id} id={`ev-${e.event_id}`} className="grid grid-cols-[10rem_5rem_8rem_minmax(0,1fr)_auto] gap-3 rounded px-1 py-0.5 target:ring-2 target:ring-accent">
                    <span className="text-dim">{simTime(e.ts, e.day)}</span>
                    <span>{e.type}</span>
                    <span className="text-dim">{e.event_id}</span>
                    <span className="truncate">{[e.country, e.ip, e.asn && `AS${e.asn}`, e.ua_family, e.device_fp].filter(Boolean).join(" · ")} {Object.keys(e.payload).length ? JSON.stringify(e.payload) : ""}</span>
                    <span>{reveal && e.truth?.campaign_id && <Badge tone="bad">{e.truth.campaign_id}{e.truth.is_takeover_point ? " · takeover" : ""}</Badge>}</span>
                  </li>
                ))}
              </ol>
            )}
          </Card>
        </div>
      )}
    </Async>
  );
}
