"use client";

import Link from "next/link";
import { useParams } from "next/navigation";
import { useState, type ReactNode } from "react";
import { API_URL, post, useApi, useReadOnly, useReveal, withReveal } from "@/lib/api";
import type { Action, CaseDetail, CaseTrace, EventOut, EvidenceBullet, PatternOut, ScoreOut, UserProfile } from "@/lib/types";
import { ACTION_WORDS, Async, Badge, Bar, Button, Card, Empty, ErrorBox, FingerprintSummary, STATUS_WORDS, TONE_BAR, TONE_FILL, actionTone, type Tone } from "@/components/ui";

// The page is read by people who have never seen the system (explain-a-decision study, Dec 2026 pilot):
// everything the API sends as key=value or JSON is turned into short plain phrases here; the raw text stays one click away.

const ACTION_MEANING: Record<Action, string> = {
  ALLOW: "ALLOW = let the activity through.",
  STEP_UP: "STEP_UP = ask the owner for extra verification (like a one-time code) before going on.",
  BLOCK: "BLOCK = stop the activity and lock the account until it is checked.",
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
const bareCountry = (code: string | null | undefined) => country(code).replace(/^the /, "");

const hhmm = (h: number | string) => `${String(h).padStart(2, "0")}:00`;
const joinAnd = (xs: string[]) => (xs.length < 2 ? xs.join("") : `${xs.slice(0, -1).join(", ")} and ${xs[xs.length - 1]}`);
const when = (iso: string | null | undefined, day?: number | null) => {
  const t = iso ? iso.slice(11, 16) : null;
  return day ? (t ? `Day ${day}, ${t}` : `Day ${day}`) : t ?? "unknown time";
};
const humanWord = (s: string) => {
  const w = s.replace(/_/g, " ");
  return w.charAt(0).toUpperCase() + w.slice(1);
};

const EVENT_NOUN: Record<string, string> = { login: "Login", device: "Device", txn: "Payment", support: "Support" };

/* ---------- Evidence parsing ---------- */

/** `_fallback_trace` bullets read "<agent> scored <event> at <score>: k=v, k=v" (or "; "-joined reasons). */
const BULLET = /^(\w+) scored (\S+) at ([\d.]+): (.*)$/s;

function humanise(pairs: [string, string][]): string[] {
  const f = new Map(pairs);
  const out: string[] = [];
  const asn = f.get("new_asn")?.match(/^(\d+)/)?.[1];
  const ctry = f.get("new_country")?.match(/^(\w+) \(home (\w+)\)/);
  if (asn && ctry) out.push(`New network AS${asn}, in ${country(ctry[1])} (home: ${bareCountry(ctry[2])})`);
  else if (asn) out.push(`New network AS${asn}, never used by this account`);
  else if (ctry) out.push(`From ${country(ctry[1])} (home: ${bareCountry(ctry[2])})`);
  for (const [k, v] of pairs) {
    if ((k === "new_asn" && asn) || (k === "new_country" && ctry)) continue;
    out.push(describe(k, v));
  }
  return out;
}

function describe(k: string, v: string): string {
  let m: RegExpMatchArray | null;
  switch (k) {
    case "attack_ip":
      return "IP is on the known-attack list";
    case "unusual_hour":
      if ((m = v.match(/^(\d+)h \(usual \[([\d, ]*)\]\)/)))
        return `Odd hour: ${hhmm(m[1])} (usually ${joinAnd(m[2].split(/,\s*/).filter(Boolean).map(hhmm))})`;
      break;
    case "new_ua_family":
      return `New browser: ${v.replace(/ \(new\)$/, "")}`;
    case "never_seen":
      return `New device: ${v.replace(/ \(new\)$/, "")}`;
    case "emulator_headless_ua":
      return `Automated or emulated browser (${v})`;
    case "pattern_match":
      if ((m = v.match(/^(\S+) \((\w+), q=([\d.]+)\)/))) {
        const band = { high: "strong", mid: "partial" }[m[2]] ?? m[2];
        return `Matches attacker fingerprint ${m[1]} (${band}, quality ${m[3]} of 1)`;
      }
      break;
    case "rtt_country_mismatch":
      if ((m = v.match(/^(\d+)ms for (\w+)/))) return `Connection too slow (${m[1]} ms) for ${country(m[2])}`;
      break;
    case "failed_attempts":
      return `${v} failed logins in a few minutes`;
    case "shared_device":
      if ((m = v.match(/^(\S+) used by (\d+) other accounts today/))) return `Device ${m[1]} used by ${m[2]} other accounts today`;
      break;
    case "new_payee":
      return `New payee (${v})`;
    case "amount_over_avg":
      if ((m = v.match(/^([\d.]+) \(avg ([\d.]+)\)/))) return `Amount ${m[1]} vs. usual ${m[2]}`;
      break;
    case "test_after_risky_login":
      return `Tiny "test" payment (${v}) right after a risky login`;
    case "transfer_after_payee_add":
      return `Transfer soon after adding the payee (${v})`;
    case "first_after_credential_change":
      return `First payment after a password or phone change (${v.replace(/_/g, " ")})`;
    case "contact_change":
      return `Asks to change contact details (${v.replace(/_/g, " ")})`;
    case "after_risky_login":
      return "Right after a risky login";
    case "urgency_language":
      return `Pushy language: ${v.split("|").map((w) => `"${w}"`).join(", ")}`;
    case "caller_mismatch":
      return "Caller doesn't match the account's profile";
  }
  return v === "True" ? humanWord(k) : `${humanWord(k)}: ${v}`;
}

/** Split a structured bullet into agent, event, score and plain reasons. */
function readBullet(b: EvidenceBullet, events: EventOut[]) {
  const m = b.text.match(BULLET);
  if (!m) return null; // free-text bullet (e.g. from a Meko trace): shown as written
  const [, agent, eventId, score, rest] = m;
  const ev = events.find((e) => e.event_id === eventId);
  const reasons = /^\w+=/.test(rest)
    ? humanise(rest.split(/,\s(?=[a-z_]{2,}=)/).map((x) => [x.slice(0, x.indexOf("=")), x.slice(x.indexOf("=") + 1)] as [string, string]))
    : rest.split(/;\s*/).filter(Boolean).map(humanWord);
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

function Panel({ title, children, className = "", aside, ...rest }: { title: string; children: ReactNode; className?: string; aside?: ReactNode; "data-testid"?: string }) {
  return (
    <Card title={title} right={aside && <span className="text-xs font-semibold text-dim">{aside}</span>} className={`min-w-0 ${className}`} {...rest}>
      {children}
    </Card>
  );
}

function Stat({ label, big, value, tone, note }: { label: string; big: string; value: number; tone: Tone; note: string }) {
  return (
    <div className="flex min-w-0 flex-col rounded-2xl border-2 border-ink bg-panel p-4 shadow-pop">
      <p className="text-sm font-bold">{label}</p>
      <p className="mt-1 font-display text-5xl leading-none font-black tracking-tight xl:text-6xl">{big}</p>
      <Bar value={value} tone={tone} className="mt-3" />
      <p className="mt-2 text-xs text-dim">{note}</p>
    </div>
  );
}

const Pill = ({ href, children }: { href: string; children: ReactNode }) => (
  <a href={href} className="rounded-full border-2 border-ink/25 bg-panel px-2.5 py-0.5 text-xs font-bold text-accent hover:border-ink">{children}</a>
);

/* ---------- Why: evidence bullets ---------- */

function Evidence({ t, events, signals }: { t: CaseTrace; events: EventOut[]; signals: ScoreOut[] }) {
  return (
    <>
      {t.llm_error && <div className="mb-4"><ErrorBox error="The analyst LLM call failed; this trace is partial." /></div>}
      <ol data-testid="evidence" className="space-y-4">
        {t.evidence.map((b, i) => {
          const r = readBullet(b, events);
          const href = sourceHref(b);
          const evId = bulletEventId(b);
          const sig = r && signals.find((s) => s.event_id === r.eventId && s.agent === r.agent);
          return (
            <li key={i} id={`reason-${i + 1}`} className="jump-target grid scroll-mt-24 grid-cols-[2rem_minmax(0,1fr)] gap-x-3 rounded-xl">
              <span className="grid h-8 w-8 place-items-center rounded-full border-2 border-ink bg-warn font-display text-sm font-black">{i + 1}</span>
              <div className="min-w-0 rounded-xl border-2 border-line p-3">
                {r ? (
                  <>
                    <div className="flex flex-wrap items-center gap-2">
                      <span className="font-display text-sm font-bold">{agentName(r.agent)}</span>
                      <span className="rounded-full bg-ink px-2 py-px text-xs font-bold text-white tabular-nums">risk {r.score}</span>
                      <span className="text-xs text-dim">{r.ev ? `${EVENT_NOUN[r.ev.type] ?? r.ev.type}, ${when(r.ev.ts, r.ev.day)}` : `event ${r.eventId}`}</span>
                    </div>
                    {sig && sig.pattern_boost > 0 && (
                      <p className="mt-1 text-xs text-dim tabular-nums">
                        {sig.base_score.toFixed(2)} own checks + {sig.pattern_boost.toFixed(2)} fingerprint match{sig.base_score + sig.pattern_boost > 1 ? ", capped at 1.00" : ""}
                      </p>
                    )}
                    <ul className="mt-2 space-y-1 text-[15px] leading-snug">
                      {r.reasons.map((x, j) => (
                        <li key={j} className="flex gap-2">
                          <span aria-hidden className="mt-[0.45em] h-2 w-2 shrink-0 rounded-sm bg-bad" />
                          <span className="min-w-0 break-words">{x}</span>
                        </li>
                      ))}
                    </ul>
                  </>
                ) : (
                  <p className="leading-snug break-words">{b.text}</p>
                )}
                <div className="mt-2.5 flex flex-wrap items-center gap-2">
                  {evId && <Pill href={`#ev-${evId}`}>In timeline</Pill>}
                  {href && !href.startsWith("#ev-") && !(r && href.startsWith("#sig-")) && (
                    <Pill href={href}>{b.source_kind === "fingerprint" ? "Fingerprint" : `${b.source_kind} ${b.source_id}`}</Pill>
                  )}
                  {!href && <Badge>{b.source_kind} {b.source_id}</Badge>}
                  {r && (
                    <details className="text-xs text-dim">
                      <summary className="cursor-pointer font-semibold select-none hover:text-fg">As recorded</summary>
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
    </>
  );
}

/* ---------- Fine print: steps, terms, cost, raw ---------- */

function FinePrint({ t }: { t: CaseTrace }) {
  const cost = [
    ["tokens", t.cost.tokens],
    ["Meko searches", t.cost.meko_searches],
    ["latency", t.cost.latency_ms === undefined ? undefined : `${t.cost.latency_ms} ms`],
  ].filter(([, v]) => v !== undefined);
  return (
    <div className="space-y-3 text-sm">
      <div>
        <p className="font-bold">How it got there</p>
        <ol className="mt-1 list-decimal space-y-0.5 pl-5 text-dim">{t.steps_considered.map((s, i) => <li key={i}>{humaniseSentence(s)}</li>)}</ol>
      </div>
      <p data-testid="terms" className="rounded-xl bg-bg p-3 text-xs leading-relaxed">
        <b>Terms.</b> ASN = the network (internet provider) a login came from, written AS + number. Risk score = how
        suspicious one event looked, 0 to 1. fp_… = a device ID; fp_cs_… = an attacker fingerprint learned from earlier
        confirmed cases.
      </p>
      <p data-testid="cost-line" className="font-mono text-xs text-dim">
        Cost: {cost.map(([k, v]) => `${typeof v === "number" ? v.toLocaleString() : v} ${k}`).join(" · ") || "not recorded"}
      </p>
      <details className="rounded-xl border-2 border-line p-2 text-xs">
        <summary className="cursor-pointer font-semibold">Technical details</summary>
        <pre className="mt-2 max-h-80 overflow-auto whitespace-pre-wrap break-all font-mono">{JSON.stringify(t.technical, null, 2)}</pre>
      </details>
    </div>
  );
}

/* ---------- Timeline ---------- */

function describeEvent(e: EventOut): { title: string; detail: string[]; quote?: string } {
  const p = e.payload as Record<string, unknown>;
  const where = e.country ? `, ${bareCountry(e.country)}` : "";
  const tech = [e.asn != null && `AS${e.asn}`, e.ip && `IP ${e.ip}`, e.ua_family, e.device_fp].filter(Boolean) as string[];
  const flags: string[] = [];
  if (p.is_attack_ip === true) flags.push("known-attack IP");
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
      const amt = typeof p.amount === "number" ? ` ${p.amount.toFixed(2)}` : "";
      const payee = p.payee_new === true ? " to a new payee" : p.payee_new === false ? " to a known payee" : "";
      return { title: `${kind}${amt}${payee}${where}`, detail: [...flags, ...tech] };
    }
    case "support": {
      const kind = typeof p.kind === "string" ? humanWord(p.kind) : "Support contact";
      const ch = typeof p.channel === "string" ? ` by ${p.channel}` : "";
      const extra = [
        p.contact_change === true && "wants contact details changed",
        p.caller_matches_profile === false && "caller doesn't match profile",
        p.caller_matches_profile === true && "caller matches profile",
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
  const tone = actionTone(c.decision?.action);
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
          <li key={e.event_id} id={`ev-${e.event_id}`} className="jump-target relative grid scroll-mt-24 grid-cols-[1.25rem_minmax(0,1fr)] gap-x-3 rounded-xl">
            <span aria-hidden className="relative flex justify-center">
              {!last && <span className="absolute top-4 bottom-0 w-0.5 bg-ink/20" />}
              <span className={`relative mt-1 rounded-full border-2 border-ink ${isPin ? `h-5 w-5 ${TONE_BAR[tone]}` : sigs.length ? "h-3.5 w-3.5 bg-ink" : "h-3.5 w-3.5 bg-panel"}`} />
            </span>
            <div className={`min-w-0 pb-5 ${isPin ? `mb-3 rounded-xl border-2 border-ink px-3 pt-2 shadow-pop-sm ${TONE_FILL[tone]}` : ""}`}>
              {isPin && <p className="font-display text-xs font-black">{exact ? "Decided here" : "Last event before the decision"}</p>}
              <p className="text-xs font-semibold tabular-nums opacity-70">{when(e.ts, e.day)}</p>
              <p className="font-bold leading-snug">{d.title}</p>
              {d.quote && <p className="mt-0.5 text-[15px] italic">&ldquo;{d.quote}&rdquo;</p>}
              {d.detail.length > 0 && (
                <div className="mt-1 flex flex-wrap gap-1">
                  {d.detail.map((x, j) => <span key={j} className="rounded-md bg-ink/[0.07] px-1.5 py-px font-mono text-[11px] break-all">{x}</span>)}
                </div>
              )}
              {sigs.map((s) => {
                const first = !sigSeen.has(s.event_id);
                sigSeen.add(s.event_id);
                return (
                  <p key={s.agent} id={first ? `sig-${s.event_id}` : undefined} className="jump-target mt-1 scroll-mt-24 rounded text-sm">
                    {agentName(s.agent)}: risk <b className="tabular-nums">{s.final_score.toFixed(2)}</b>
                    {s.pattern_boost > 0 && <span className="opacity-70"> (incl. +{s.pattern_boost.toFixed(2)} fingerprint)</span>}
                  </p>
                );
              })}
              {(reasons.length > 0 || (reveal && e.truth?.campaign_id)) && (
                <div className="mt-1.5 flex flex-wrap items-center gap-1.5">
                  {reasons.map((n) => <Pill key={n} href={`#reason-${n}`}>Reason {n}</Pill>)}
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
    ["Home", p.home_country ? bareCountry(p.home_country) : "not known"],
    ["Networks", p.usual_asns.length ? p.usual_asns.map((a) => `AS${a}`).join(", ") : "none recorded"],
    ["Login hours", p.usual_login_hours.length ? joinAnd([...new Set(p.usual_login_hours)].sort((a, b) => a - b).map(hhmm)) : "none recorded"],
    ["Browsers", p.usual_ua_families.join("; ") || "none recorded"],
    ["Devices", p.known_devices.join(", ") || "none"],
    ["Avg payment", p.avg_txn_amount.toFixed(2)],
  ];
  return (
    <dl className="grid grid-cols-[auto_minmax(0,1fr)] gap-x-4 gap-y-1.5 text-sm">
      {rows.map(([k, v]) => (
        <div key={k} className="contents">
          <dt className="text-dim">{k}</dt>
          <dd className="font-semibold break-words">{v}</dd>
        </div>
      ))}
    </dl>
  );
}

function FingerprintCard({ p }: { p: PatternOut }) {
  return (
    <div id={`fp-${p.pattern_id}`} className="jump-target scroll-mt-24 rounded-xl border-2 border-bad bg-bad/[0.06] p-3">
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
  const readOnly = useReadOnly();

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
        const t = trace.data;
        const reasonsByEvent = new Map<string, number[]>();
        t?.evidence.forEach((b, i) => {
          const ev = bulletEventId(b);
          if (ev) reasonsByEvent.set(ev, [...(reasonsByEvent.get(ev) ?? []), i + 1]);
        });
        const pending = trace.error ? <ErrorBox error={trace.error} onRetry={trace.reload} /> : <p className="animate-pulse text-sm font-medium opacity-70">Writing it up… (up to a minute)</p>;
        return (
          <div className="space-y-6 pb-12">
            <section data-testid="verdict-card" className="space-y-5">
              <div className="flex flex-wrap items-center justify-between gap-3 text-sm">
                <p className="font-semibold text-dim">
                  <Link href="/cases" className="hover:text-fg">Cases</Link> <span aria-hidden>/</span> <span className="font-mono text-xs text-fg">{c.case_id}</span>
                </p>
                <div className="flex flex-wrap gap-2">
                  <a href={`${API_URL}/cases/${id}/artifact`} target="_blank" rel="noreferrer" className="rounded-xl border-2 border-ink bg-panel px-4 py-1.5 text-sm font-bold shadow-pop-sm hover:-translate-y-px hover:shadow-pop">Download case file</a>
                  <Button variant="good" disabled={readOnly || busy || c.status === "confirmed"} onClick={() => verdict("confirm")}>Confirm</Button>
                  <Button variant="bad" disabled={readOnly || busy || c.status === "dismissed"} onClick={() => verdict("dismiss")}>Dismiss</Button>
                  {readOnly && <p data-testid="read-only-note" className="basis-full text-right text-xs font-semibold text-dim">Read-only demo: Confirm and Dismiss are off.</p>}
                </div>
              </div>
              {actErr && <ErrorBox error={actErr} />}

              <div className="grid gap-6 lg:grid-cols-[minmax(0,7fr)_minmax(0,6fr)]">
                {/* The verdict sticker: the one loud thing on the page. */}
                <div className={`sticker rounded-3xl border-2 border-ink p-6 shadow-pop-lg sm:p-8 ${TONE_FILL[tone]}`}>
                  <div className="flex flex-wrap items-center gap-2">
                    <span className="rounded-full bg-ink px-3 py-1 font-mono text-sm font-bold text-white">{action ?? "PENDING"}</span>
                    <span className="rounded-full border-2 border-ink bg-panel px-3 py-0.5 text-sm font-bold text-ink">{STATUS_WORDS[c.status] ?? c.status}</span>
                    {c.takeover_lead_events !== null && (
                      <span data-testid="lead" className="rounded-full border-2 border-ink bg-good px-3 py-0.5 text-sm font-bold text-ink">Caught {c.takeover_lead_events} steps before takeover</span>
                    )}
                  </div>
                  <h1 className="mt-4 font-display text-6xl leading-[0.95] font-black tracking-tight xl:text-7xl">
                    {action ? `${ACTION_WORDS[action]}.` : "Deciding…"}
                  </h1>
                  <p className="mt-3 text-lg font-semibold">
                    Account <span className="font-mono">{c.user_id}</span>, {c.decision ? `decided ${when(c.decision.decided_at, c.day)}` : `opened ${when(c.opened_at, c.day)}`}
                  </p>
                  {action && <p data-testid="action-meaning" className="mt-1 max-w-[60ch] font-medium opacity-90">{ACTION_MEANING[action]}</p>}
                  <div className="mt-5 rounded-2xl border-2 border-ink bg-panel p-4 text-ink">
                    {t ? (
                      <>
                        {/* The Postgres fallback writes this sentence from a template, not the analyst: label it by source. */}
                        <p className="text-xs font-bold text-dim">{t.technical?.source === "postgres_fallback" ? "Summary" : "The analyst’s summary"}</p>
                        <p data-testid="verdict-sentence" className="mt-1 text-lg leading-snug font-semibold">{humaniseSentence(t.verdict_sentence)}</p>
                      </>
                    ) : pending}
                  </div>
                </div>

                <div className="grid gap-5 sm:grid-cols-2 sm:grid-rows-[auto_1fr]">
                  <Stat label="Risk at opening" big={c.risk_at_open.toFixed(2)} value={c.risk_at_open} tone={tone} note="0 = normal, 1 = max suspicious" />
                  {c.decision ? (
                    <Stat label="Confidence" big={`${Math.round(c.decision.confidence * 100)}%`} value={c.decision.confidence} tone="accent" note="How sure the analyst is" />
                  ) : (
                    <div className="grid place-items-center rounded-2xl border-2 border-dashed border-ink/40 p-4 text-sm font-semibold text-dim">No decision yet</div>
                  )}
                  <div className="flex flex-col justify-center rounded-2xl border-2 border-ink bg-warn p-5 shadow-pop sm:col-span-2">
                    <p className="font-display text-base font-black">What would change its mind</p>
                    {t ? <p className="mt-2 text-xl leading-snug font-semibold">{t.what_would_change_my_mind}</p> : <div className="mt-2">{pending}</div>}
                  </div>
                </div>
              </div>
            </section>

            {/* Row 1: the reasoning and the events, side by side, same height. */}
            <div className="grid gap-6 lg:grid-cols-2">
              <Panel title="Why" aside={t ? `${t.evidence.length} reason${t.evidence.length === 1 ? "" : "s"}, oldest first` : undefined} data-testid="why-panel">
                <Async q={trace}>{(tr) => <Evidence t={tr} events={c.events} signals={c.signals} />}</Async>
              </Panel>
              <Panel title="What happened" aside={`${c.events.length} event${c.events.length === 1 ? "" : "s"}, up to the decision`}>
                {c.events.length === 0 ? <Empty>No events.</Empty> : <Timeline c={c} reasonsByEvent={reasonsByEvent} reveal={reveal} />}
              </Panel>
            </div>

            {/* Row 2: context, three equal columns. */}
            <div className={`grid gap-6 md:grid-cols-2 ${c.profile ? "xl:grid-cols-3" : ""}`}>
              <Panel title="Matched attacker" aside={c.matched_patterns.length > 1 ? `${c.matched_patterns.length} matched` : undefined}>
                {c.matched_patterns.length === 0 ? (
                  <p className="text-sm text-dim">None. No known attacker matched.</p>
                ) : (
                  <div className="space-y-3">{c.matched_patterns.map((p) => <FingerprintCard key={p.pattern_id} p={p} />)}</div>
                )}
              </Panel>
              {c.profile && (
                <Panel title="Normal for this account">
                  <NormalFor p={c.profile} />
                </Panel>
              )}
              <Panel title="Fine print" className={c.profile ? "md:col-span-2 xl:col-span-1" : ""}>
                {t ? <FinePrint t={t} /> : pending}
              </Panel>
            </div>
          </div>
        );
      }}
    </Async>
  );
}
