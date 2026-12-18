"use client";

import Link from "next/link";
import { useParams } from "next/navigation";
import { useState, type ReactNode } from "react";
import { API_URL, post, useApi, useReveal, withReveal } from "@/lib/api";
import type { Action, CaseDetail, CaseTrace, EventOut, EvidenceBullet, PatternOut, ScoreOut, UserProfile } from "@/lib/types";
import { ACTION_WORDS, ActionBadge, Async, Badge, Button, Empty, ErrorBox, FingerprintSummary, STATUS_WORDS, actionTone } from "@/components/ui";

// The page is read by people who have never seen the system (explain-a-decision study, Dec 2026 pilot):
// everything the API sends as key=value or JSON is turned into sentences here; the raw text stays one click away.

const ACTION_MEANING: Record<Action, string> = {
  ALLOW: "ALLOW means: let the activity through.",
  STEP_UP: "STEP_UP means: ask the account owner for extra verification, such as a one-time code, before going on.",
  BLOCK: "BLOCK means: stop the activity and lock the account until it is checked.",
};

const AGENT: Record<string, string> = {
  login_sentinel: "Login check",
  device: "Device check",
  transaction: "Payment check",
  support_channel: "Support-call check",
  case_analyst: "Case analyst",
  librarian: "Librarian",
};
const agentName = (a: string) => AGENT[a] ?? a.replace(/_/g, " ");

const TONE_TEXT = { bad: "text-bad", warn: "text-warn", good: "text-good", dim: "text-fg" } as const;
const TONE_BG = { bad: "bg-bad", warn: "bg-warn", good: "bg-good", dim: "bg-dim" } as const;

const regionNames = typeof Intl !== "undefined" && "DisplayNames" in Intl ? new Intl.DisplayNames(["en"], { type: "region" }) : null;
function country(code: string | null | undefined) {
  if (!code) return "an unknown country";
  let name = code;
  try {
    name = regionNames?.of(code.toUpperCase()) ?? code;
  } catch {}
  // "in the Netherlands", "from the United States"
  return /^(United|Netherlands|Czech|Philippines|Bahamas|Gambia|Maldives|Dominican|Central African|Comoros|Marshall|Solomon|Cayman)/.test(name) ? `the ${name}` : name;
}

const hhmm = (h: number | string) => `${String(h).padStart(2, "0")}:00`;
const joinAnd = (xs: string[]) => (xs.length < 2 ? xs.join("") : `${xs.slice(0, -1).join(", ")} and ${xs[xs.length - 1]}`);
const when = (iso: string | null | undefined, day?: number | null) => {
  const t = iso ? iso.slice(11, 16) : null;
  return day ? (t ? `Day ${day} at ${t}` : `Day ${day}`) : t ?? "unknown time";
};
const humanWord = (s: string) => {
  const w = s.replace(/_/g, " ");
  return w.charAt(0).toUpperCase() + w.slice(1);
};

const EVENT_NOUN: Record<string, string> = { login: "login", device: "device activity", txn: "payment", support: "support contact" };
const EVENT_SUBJECT: Record<string, string> = { login: "Login", device: "Device activity", txn: "Payment", support: "Support contact" };

/* ---------- Evidence parsing ---------- */

type Reason = { text: string };
/** `_fallback_trace` bullets read "<agent> scored <event> at <score>: k=v, k=v" (or "; "-joined reasons). */
const BULLET = /^(\w+) scored (\S+) at ([\d.]+): (.*)$/s;

function humanise(pairs: [string, string][], subject: string): Reason[] {
  const f = new Map(pairs);
  const S = subject || "Activity";
  const out: Reason[] = [];
  const asn = f.get("new_asn")?.match(/^(\d+)/)?.[1];
  const ctry = f.get("new_country")?.match(/^(\w+) \(home (\w+)\)/);
  if (asn && ctry) out.push({ text: `${S} from a new network (AS${asn}) in ${country(ctry[1])}; home is ${country(ctry[2])}` });
  else if (asn) out.push({ text: `${S} from a new network (AS${asn}) this account has never used` });
  else if (ctry) out.push({ text: `${S} from ${country(ctry[1])}; home is ${country(ctry[2])}` });
  for (const [k, v] of pairs) {
    if ((k === "new_asn" && asn) || (k === "new_country" && ctry)) continue;
    out.push(describe(k, v));
  }
  return out;
}

function describe(k: string, v: string): Reason {
  let m: RegExpMatchArray | null;
  switch (k) {
    case "attack_ip":
      return { text: "The IP address is on the known-attack list" };
    case "unusual_hour":
      if ((m = v.match(/^(\d+)h \(usual \[([\d, ]*)\]\)/)))
        return { text: `At ${hhmm(m[1])}, an unusual hour; this account usually logs in around ${joinAnd(m[2].split(/,\s*/).filter(Boolean).map(hhmm))}` };
      break;
    case "new_ua_family":
      return { text: `A browser and system this account has never used: ${v.replace(/ \(new\)$/, "")}` };
    case "never_seen":
      return { text: `A device this account has never used (device ${v.replace(/ \(new\)$/, "")})` };
    case "emulator_headless_ua":
      return { text: `An automated or emulated browser (${v})` };
    case "pattern_match":
      if ((m = v.match(/^(\S+) \((\w+), q=([\d.]+)\)/))) {
        const band = { high: "strong match", mid: "partial match" }[m[2]] ?? `${m[2]} match`;
        return { text: `Matches known attacker fingerprint ${m[1]}: ${band}, quality ${m[3]} of 1` };
      }
      break;
    case "rtt_country_mismatch":
      if ((m = v.match(/^(\d+)ms for (\w+)/))) return { text: `Connection too slow (${m[1]} ms) for a login from ${country(m[2])}` };
      break;
    case "failed_attempts":
      return { text: `${v} failed logins within a few minutes` };
    case "shared_device":
      if ((m = v.match(/^(\S+) used by (\d+) other accounts today/))) return { text: `The same device was used by ${m[2]} other accounts today (device ${m[1]})` };
      break;
    case "new_payee":
      return { text: `Money sent to, or payee added for, a new recipient (${v})` };
    case "amount_over_avg":
      if ((m = v.match(/^([\d.]+) \(avg ([\d.]+)\)/))) return { text: `Amount ${m[1]}, against this account's average of ${m[2]}` };
      break;
    case "test_after_risky_login":
      return { text: `A tiny "test" payment (${v}) shortly after a risky login` };
    case "transfer_after_payee_add":
      return { text: `A transfer soon after adding the payee (${v})` };
    case "first_after_credential_change":
      return { text: `First payment after a password or phone change (${v.replace(/_/g, " ")})` };
    case "contact_change":
      return { text: `A request to change contact details (${v.replace(/_/g, " ")})` };
    case "after_risky_login":
      return { text: "Shortly after a risky login" };
    case "urgency_language":
      return { text: `Urgent or pressuring language: ${v.split("|").map((w) => `"${w}"`).join(", ")}` };
    case "caller_mismatch":
      return { text: "The caller does not match the account's profile" };
  }
  return { text: v === "True" ? humanWord(k) : `${humanWord(k)}: ${v}` };
}

/** Same as parseBullet, but phrased with the event it points at. */
function readBullet(b: EvidenceBullet, events: EventOut[]) {
  const m = b.text.match(BULLET);
  if (!m) return null; // free-text bullet (e.g. from a Meko trace): shown as written
  const [, agent, eventId, score, rest] = m;
  const ev = events.find((e) => e.event_id === eventId);
  const reasons: Reason[] = /^\w+=/.test(rest)
    ? humanise(
        rest.split(/,\s(?=[a-z_]{2,}=)/).map((x) => [x.slice(0, x.indexOf("=")), x.slice(x.indexOf("=") + 1)] as [string, string]),
        ev ? EVENT_SUBJECT[ev.type] ?? "" : "",
      )
    : rest.split(/;\s*/).filter(Boolean).map((r) => ({ text: humanWord(r) }));
  return { agent, eventId, score, ev, reasons };
}

function sourceHref(b: EvidenceBullet) {
  if (b.source_kind === "event") return `#ev-${b.source_id}`;
  if (b.source_kind === "signal") return `#sig-${b.source_id}`;
  if (b.source_kind === "fingerprint") return `#fp-${b.source_id}`;
  return null; // playbook passages have no page of their own
}

/** Event id each bullet is about: parsed from the text, else its event/signal source. */
function bulletEventId(b: EvidenceBullet) {
  const m = b.text.match(BULLET);
  if (m) return m[2];
  return b.source_kind === "event" || b.source_kind === "signal" ? b.source_id : null;
}

const humaniseSentence = (s: string) => s.replace(/\b(login_sentinel|support_channel|case_analyst|transaction|librarian|device)\b/g, (a) => agentName(a).toLowerCase());

/* ---------- Small pieces ---------- */

function Section({ title, children, className = "", aside }: { title: string; children: ReactNode; className?: string; aside?: ReactNode }) {
  return (
    <section className={className}>
      <div className="mb-3 flex items-baseline justify-between gap-3 border-b border-line pb-2">
        <h2 className="text-base font-semibold text-fg">{title}</h2>
        {aside && <span className="text-xs text-dim">{aside}</span>}
      </div>
      {children}
    </section>
  );
}

function Meter({ label, value, shown, hint, tone }: { label: string; value: number; shown: string; hint: string; tone: keyof typeof TONE_BG }) {
  return (
    <div className="min-w-0">
      <div className="flex items-baseline justify-between gap-3">
        <span className="text-sm text-dim">{label}</span>
        <span className="font-semibold tabular-nums">{shown}</span>
      </div>
      <div className="mt-1.5 h-1.5 overflow-hidden rounded-full bg-line" aria-hidden>
        <div className={`h-full rounded-full ${TONE_BG[tone]}`} style={{ width: `${Math.max(0, Math.min(1, value)) * 100}%` }} />
      </div>
      <p className="mt-1.5 text-xs text-dim">{hint}</p>
    </div>
  );
}

/* ---------- Why panel ---------- */

function WhyPanel({ t, events, signals }: { t: CaseTrace; events: EventOut[]; signals: ScoreOut[] }) {
  const cost = [
    ["tokens", t.cost.tokens],
    ["Meko searches", t.cost.meko_searches],
    ["latency", t.cost.latency_ms === undefined ? undefined : `${t.cost.latency_ms} ms`],
  ].filter(([, v]) => v !== undefined);
  return (
    <div data-testid="why-panel" className="space-y-7">
      {t.llm_error && <ErrorBox error="The analyst LLM call failed; this trace is partial." />}
      <blockquote className="border-l-2 border-line pl-4">
        {/* The Postgres fallback writes this sentence from a template, not the analyst: label it by source. */}
        <p className="text-xs text-dim">{t.technical?.source === "postgres_fallback" ? "Summary" : "The analyst’s summary"}</p>
        <p data-testid="verdict-sentence" className="mt-1 font-serif text-xl leading-snug text-fg">{humaniseSentence(t.verdict_sentence)}</p>
      </blockquote>

      <Section title="Why it decided this" aside={`${t.evidence.length} reason${t.evidence.length === 1 ? "" : "s"}, oldest first`}>
        <ol data-testid="evidence" className="space-y-5">
          {t.evidence.map((b, i) => {
            const r = readBullet(b, events);
            const href = sourceHref(b);
            const evId = bulletEventId(b);
            const sig = r && signals.find((s) => s.event_id === r.eventId && s.agent === r.agent);
            return (
              <li key={i} id={`reason-${i + 1}`} className="jump-target grid scroll-mt-20 grid-cols-[1.75rem_minmax(0,1fr)] gap-x-3 rounded-md">
                <span className="mt-0.5 flex h-6 w-6 items-center justify-center rounded-full border border-line text-xs font-semibold tabular-nums text-dim">{i + 1}</span>
                <div className="min-w-0">
                  {r ? (
                    <>
                      <p className="font-medium leading-snug">
                        {agentName(r.agent)} gave the {r.ev ? `${EVENT_NOUN[r.ev.type] ?? r.ev.type} on ${when(r.ev.ts, r.ev.day)}` : `event ${r.eventId}`} a risk score of{" "}
                        <span className="tabular-nums">{r.score}</span>
                        {sig && sig.pattern_boost > 0 && (
                          <span className="font-normal text-dim">
                            {" "}({sig.base_score.toFixed(2)} from its own checks, plus {sig.pattern_boost.toFixed(2)} for the fingerprint match{sig.base_score + sig.pattern_boost > 1 ? "; capped at 1.00" : ""})
                          </span>
                        )}
                      </p>
                      <div role="list" className="mt-2 space-y-1.5 text-[15px] leading-relaxed">
                        {r.reasons.map((x, j) => (
                          <div role="listitem" key={j} className="flex gap-2.5">
                            <span aria-hidden className="mt-[0.6em] h-1 w-1 shrink-0 rounded-full bg-dim" />
                            <span className="min-w-0 break-words">
                              {x.text}
                            </span>
                          </div>
                        ))}
                      </div>
                    </>
                  ) : (
                    <p className="leading-relaxed break-words">{b.text}</p>
                  )}
                  <div className="mt-2 flex flex-wrap items-center gap-x-4 gap-y-1 text-sm">
                    {evId && <a href={`#ev-${evId}`} className="text-accent underline-offset-2 hover:underline">See it in the timeline</a>}
                    {href && !href.startsWith("#ev-") && !(r && href.startsWith("#sig-")) && (
                      <a href={href} className="text-accent underline-offset-2 hover:underline">
                        {b.source_kind === "fingerprint" ? "See the matched fingerprint" : `See ${b.source_kind} ${b.source_id}`}
                      </a>
                    )}
                    {!href && <Badge>{b.source_kind} {b.source_id}</Badge>}
                    {r && (
                      <details className="group text-xs text-dim">
                        <summary className="cursor-pointer select-none hover:text-fg">As recorded</summary>
                        <p className="mt-1 font-mono break-all">{b.text}</p>
                      </details>
                    )}
                  </div>
                </div>
              </li>
            );
          })}
        </ol>
        {t.evidence.length === 0 && <Empty>No evidence recorded.</Empty>}
      </Section>

      <div className="rounded-lg border border-line bg-bg/60 p-4">
        <h2 className="text-base font-semibold">What would change its mind</h2>
        <p className="mt-1 text-[15px] leading-relaxed">{t.what_would_change_my_mind}</p>
      </div>

      <div className="space-y-4 text-sm text-dim">
        <div>
          <h3 className="font-medium text-fg">How it got there</h3>
          <ol className="mt-1 list-decimal space-y-0.5 pl-5">{t.steps_considered.map((s, i) => <li key={i}>{humaniseSentence(s)}</li>)}</ol>
        </div>
        <p data-testid="terms" className="text-xs leading-relaxed">
          Terms: ASN = the network (internet provider) a login came from, written AS and a number. Risk score = how
          suspicious one event looked, from 0 to 1. fp_… = a device ID; fp_cs_… and similar = an attacker fingerprint,
          a set of network, browser and device details learned from earlier confirmed cases.
        </p>
        <p data-testid="cost-line" className="font-mono text-xs">
          Cost: {cost.map(([k, v]) => `${typeof v === "number" ? v.toLocaleString() : v} ${k}`).join(" · ") || "not recorded"}
        </p>
        <details className="rounded-md border border-line p-2 text-xs">
          <summary className="cursor-pointer">Technical details</summary>
          <pre className="mt-2 max-h-80 overflow-auto whitespace-pre-wrap break-all font-mono">{JSON.stringify(t.technical, null, 2)}</pre>
        </details>
      </div>
    </div>
  );
}

/* ---------- Timeline ---------- */

function describeEvent(e: EventOut): { title: string; detail: string[]; quote?: string } {
  const p = e.payload as Record<string, unknown>;
  const where = e.country ? ` from ${country(e.country)}` : "";
  const tech = [e.asn != null && `network AS${e.asn}`, e.ip && `IP ${e.ip}`, e.ua_family, e.device_fp && `device ${e.device_fp}`].filter(Boolean) as string[];
  const flags: string[] = [];
  if (p.is_attack_ip === true) flags.push("IP on the known-attack list");
  if (p.emulator === true) flags.push("emulator");
  switch (e.type) {
    case "login": {
      const ok = p.success === true ? " succeeded" : p.success === false ? " failed" : "";
      return { title: `Login${ok}${where}`, detail: [...flags, ...tech] };
    }
    case "device": {
      const act = typeof p.action === "string" ? humanWord(p.action).toLowerCase() : "activity";
      return { title: `Device ${p.action === "register" ? "registered" : act}${where}`, detail: [...flags, ...tech] };
    }
    case "txn": {
      const kind = typeof p.kind === "string" ? humanWord(p.kind) : "Transaction";
      const amt = typeof p.amount === "number" ? ` of ${p.amount.toFixed(2)}` : "";
      const payee = p.payee_new === true ? " to a new payee" : p.payee_new === false ? " to a known payee" : "";
      return { title: `${kind}${amt}${payee}${where}`, detail: [...flags, ...tech] };
    }
    case "support": {
      const kind = typeof p.kind === "string" ? humanWord(p.kind) : "Support contact";
      const ch = typeof p.channel === "string" ? ` by ${p.channel}` : "";
      const extra = [
        p.contact_change === true && "asks to change contact details",
        p.caller_matches_profile === false && "caller does not match the profile",
        p.caller_matches_profile === true && "caller matches the profile",
      ].filter(Boolean) as string[];
      return { title: `Support: ${kind.toLowerCase()}${ch}`, detail: [...extra, ...tech], quote: typeof p.text === "string" ? p.text : undefined };
    }
  }
  return { title: humanWord(e.type), detail: tech };
}

function Timeline({ c, reasonsByEvent, reveal }: { c: CaseDetail; reasonsByEvent: Map<string, number[]>; reveal: boolean }) {
  const decidedAt = c.decision ? Date.parse(c.decision.decided_at) : null;
  const upTo = decidedAt === null ? [] : c.events.filter((e) => Date.parse(e.ts) <= decidedAt);
  const pinned = upTo.length ? upTo[upTo.length - 1] : null;
  const exact = pinned && decidedAt !== null && Date.parse(pinned.ts) === decidedAt;
  const sigSeen = new Set<string>();
  return (
    <ol className="relative">
      {c.events.map((e, i) => {
        const d = describeEvent(e);
        const isPin = pinned?.event_id === e.event_id;
        const sigs = c.signals.filter((s) => s.event_id === e.event_id);
        const reasons = reasonsByEvent.get(e.event_id) ?? [];
        const last = i === c.events.length - 1;
        return (
          <li key={e.event_id} id={`ev-${e.event_id}`} className="jump-target relative grid scroll-mt-20 grid-cols-[1.25rem_minmax(0,1fr)] gap-x-3 rounded-md">
            <span aria-hidden className="relative flex justify-center">
              {!last && <span className="absolute top-4 bottom-0 w-px bg-line" />}
              <span className={`relative mt-1.5 rounded-full ${isPin ? `h-3.5 w-3.5 ring-4 ring-panel ${TONE_BG[actionTone(c.decision?.action)]}` : sigs.length ? "h-2.5 w-2.5 bg-fg/70" : "h-2.5 w-2.5 border border-dim bg-panel"}`} />
            </span>
            <div className={`min-w-0 pb-5 ${isPin ? "-mx-1 mb-3 rounded-md border border-line bg-bg/60 px-3 pt-2" : ""}`}>
              {isPin && (
                <p className={`mb-0.5 text-sm font-semibold ${TONE_TEXT[actionTone(c.decision?.action)]}`}>
                  {exact ? "The decision was made at this event" : "Last event before the decision"}
                </p>
              )}
              <p className="text-xs text-dim tabular-nums">{when(e.ts, e.day)}</p>
              <p className="font-medium leading-snug">{d.title}</p>
              {d.quote && <p className="mt-0.5 font-serif text-[15px] italic text-fg/85">&ldquo;{d.quote}&rdquo;</p>}
              {d.detail.length > 0 && <p className="mt-0.5 text-xs leading-relaxed break-words text-dim">{d.detail.join(", ")}</p>}
              {sigs.map((s) => {
                const first = !sigSeen.has(s.event_id);
                sigSeen.add(s.event_id);
                return (
                  <p key={s.agent} id={first ? `sig-${s.event_id}` : undefined} className="jump-target mt-1 scroll-mt-20 rounded text-sm">
                    {agentName(s.agent)} risk score <b className="tabular-nums">{s.final_score.toFixed(2)}</b>
                    {s.pattern_boost > 0 && <span className="text-dim"> (incl. {s.pattern_boost.toFixed(2)} for the fingerprint match)</span>}
                  </p>
                );
              })}
              {(reasons.length > 0 || (reveal && e.truth?.campaign_id)) && (
                <div className="mt-1.5 flex flex-wrap items-center gap-2 text-sm">
                  {reasons.map((n) => (
                    <a key={n} href={`#reason-${n}`} className="rounded-full border border-line px-2 py-0.5 text-xs text-accent hover:border-accent">Reason {n}</a>
                  ))}
                  {reveal && e.truth?.campaign_id && <Badge tone="bad">{e.truth.campaign_id}{e.truth.is_takeover_point ? " · takeover" : ""}</Badge>}
                </div>
              )}
            </div>
          </li>
        );
      })}
    </ol>
  );
}

/* ---------- Side facts ---------- */

function NormalFor({ p }: { p: UserProfile }) {
  const rows: [string, string][] = [
    ["Home country", p.home_country ? country(p.home_country).replace(/^the /, "") : "not known"],
    ["Usual networks", p.usual_asns.length ? p.usual_asns.map((a) => `AS${a}`).join(", ") : "none recorded"],
    ["Usual login hours", p.usual_login_hours.length ? joinAnd([...new Set(p.usual_login_hours)].sort((a, b) => a - b).map(hhmm)) : "none recorded"],
    ["Usual browsers", p.usual_ua_families.join("; ") || "none recorded"],
    ["Known devices", p.known_devices.join(", ") || "none"],
    ["Average payment", p.avg_txn_amount.toFixed(2)],
  ];
  return (
    <dl className="grid grid-cols-[auto_minmax(0,1fr)] gap-x-4 gap-y-1.5 text-sm">
      {rows.map(([k, v]) => (
        <div key={k} className="contents">
          <dt className="text-dim">{k}</dt>
          <dd className="break-words">{v}</dd>
        </div>
      ))}
    </dl>
  );
}

function FingerprintCard({ p }: { p: PatternOut }) {
  return (
    <div id={`fp-${p.pattern_id}`} className="jump-target scroll-mt-20 rounded-lg border border-line bg-bg/60 p-4">
      <FingerprintSummary p={p} />
    </div>
  );
}

/* ---------- Page ---------- */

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
      {(c) => {
        const action = c.decision?.action ?? c.action;
        const tone = actionTone(action);
        const reasonsByEvent = new Map<string, number[]>();
        trace.data?.evidence.forEach((b, i) => {
          const ev = bulletEventId(b);
          if (ev) reasonsByEvent.set(ev, [...(reasonsByEvent.get(ev) ?? []), i + 1]);
        });
        return (
          <div className="space-y-10 pb-12">
            <section data-testid="verdict-card" className="space-y-5">
              <div className="flex flex-wrap items-center justify-between gap-3 text-sm">
                <p className="text-dim">
                  <Link href="/cases" className="hover:text-fg">Cases</Link> <span aria-hidden>/</span> <span className="font-mono text-xs">{c.case_id}</span>
                </p>
                <div className="flex flex-wrap gap-2">
                  <a href={`${API_URL}/cases/${id}/artifact`} target="_blank" rel="noreferrer" className="rounded-md border border-line px-3 py-1.5 text-sm hover:bg-white/5">Download case file</a>
                  <Button variant="good" disabled={busy || c.status === "confirmed"} onClick={() => verdict("confirm")}>Confirm</Button>
                  <Button variant="bad" disabled={busy || c.status === "dismissed"} onClick={() => verdict("dismiss")}>Dismiss</Button>
                </div>
              </div>

              <div className={`border-l-4 pl-5 sm:pl-7 ${{ bad: "border-bad", warn: "border-warn", good: "border-good", dim: "border-line" }[tone]}`}>
                <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-sm text-dim">
                  <ActionBadge action={action} />
                  <span>{STATUS_WORDS[c.status] ?? c.status}</span>
                </div>
                <h1 className={`mt-2 font-serif text-4xl leading-[1.05] font-semibold tracking-tight sm:text-5xl ${TONE_TEXT[tone]}`}>
                  {action ? ACTION_WORDS[action] : "Waiting for a decision"}
                </h1>
                <p className="mt-2 text-lg">
                  Account <span className="font-mono text-base">{c.user_id}</span>
                  {c.decision ? `, decided on ${when(c.decision.decided_at, c.day)}` : `, case opened on ${when(c.opened_at, c.day)}`}
                </p>
                {action && <p data-testid="action-meaning" className="mt-1 max-w-[68ch] text-[15px] text-fg/85">{ACTION_MEANING[action]}</p>}
                {c.takeover_lead_events !== null && (
                  <p data-testid="lead" className="mt-3 text-lg font-semibold text-good">Caught {c.takeover_lead_events} steps before takeover</p>
                )}
                <div className="mt-5 grid max-w-2xl gap-6 sm:grid-cols-2">
                  <Meter label="Risk when the case opened" value={c.risk_at_open} shown={`${c.risk_at_open.toFixed(2)} of 1`} hint="How suspicious the account's activity scored, from 0 to 1." tone={tone} />
                  {c.decision && (
                    <Meter label="Confidence in this decision" value={c.decision.confidence} shown={`${Math.round(c.decision.confidence * 100)}%`} hint="How sure the analyst is of this decision." tone={tone} />
                  )}
                </div>
                {actErr && <div className="mt-3"><ErrorBox error={actErr} /></div>}
              </div>
            </section>

            <div className="grid gap-x-12 gap-y-10 lg:grid-cols-[minmax(0,7fr)_minmax(0,5fr)]">
              <div className="min-w-0">
                <Async q={trace}>{(t) => <WhyPanel t={t} events={c.events} signals={c.signals} />}</Async>
              </div>
              <div className="min-w-0 space-y-10">
                <Section title="What happened" aside={`${c.events.length} event${c.events.length === 1 ? "" : "s"}, up to the decision`}>
                  {c.events.length === 0 ? <Empty>No events.</Empty> : <Timeline c={c} reasonsByEvent={reasonsByEvent} reveal={reveal} />}
                </Section>
                {c.profile && (
                  <Section title="What is normal for this account">
                    <NormalFor p={c.profile} />
                  </Section>
                )}
                <Section title="Matched attacker fingerprint" aside={c.matched_patterns.length > 1 ? `${c.matched_patterns.length} matched` : undefined}>
                  {c.matched_patterns.length === 0 ? (
                    <p className="text-sm text-dim">None. This case did not match any known attacker.</p>
                  ) : (
                    <div className="space-y-3">{c.matched_patterns.map((p) => <FingerprintCard key={p.pattern_id} p={p} />)}</div>
                  )}
                </Section>
              </div>
            </div>
          </div>
        );
      }}
    </Async>
  );
}
