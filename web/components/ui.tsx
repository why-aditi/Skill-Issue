// Small UI primitives (no dependency): ink outlines, hard "sticker" shadows, one colour per meaning.
import Link from "next/link";
import type { ButtonHTMLAttributes, ReactNode } from "react";
import type { Action, CaseStatus, PatternOut } from "@/lib/types";

export type Tone = "dim" | "good" | "bad" | "warn" | "accent";

/** Fill + text colour for each tone, used by stickers, pills and stat tiles. */
export const TONE_FILL: Record<Tone, string> = {
  dim: "bg-panel text-fg",
  good: "bg-good text-ink",
  bad: "bg-bad text-white",
  warn: "bg-warn text-ink",
  accent: "bg-accent text-white",
};
export const TONE_BAR: Record<Tone, string> = { dim: "bg-dim", good: "bg-good", bad: "bg-bad", warn: "bg-warn", accent: "bg-accent" };

/** Every page opens the same way: a chunky title, one short line, optional actions. */
export function PageHeader({ title, lede, actions, children }: { title: ReactNode; lede?: ReactNode; actions?: ReactNode; children?: ReactNode }) {
  return (
    <header className="mb-8 flex flex-wrap items-end justify-between gap-x-10 gap-y-4">
      <div className="min-w-0">
        <h1 className="font-display text-4xl leading-none font-black tracking-tight lg:text-5xl">{title}</h1>
        {lede && <p className="mt-3 max-w-[70ch] text-base text-dim">{lede}</p>}
        {children}
      </div>
      {actions && <div className="flex flex-wrap items-center gap-3">{actions}</div>}
    </header>
  );
}

export function Card({ title, children, className = "", right, ...rest }: { title?: ReactNode; children: ReactNode; className?: string; right?: ReactNode; "data-testid"?: string }) {
  return (
    <section {...rest} className={`rounded-2xl border-2 border-ink bg-panel p-5 shadow-pop ${className}`}>
      {title && (
        <div className="mb-4 flex flex-wrap items-center justify-between gap-3">
          <h2 className="font-display text-base font-bold tracking-tight">{title}</h2>
          {right}
        </div>
      )}
      {children}
    </section>
  );
}

export function Button({ variant = "default", className = "", ...p }: ButtonHTMLAttributes<HTMLButtonElement> & { variant?: "default" | "good" | "bad" | "ghost" }) {
  const v = {
    default: "bg-accent text-white",
    good: "bg-good text-ink",
    bad: "bg-bad text-white",
    ghost: "bg-panel text-fg",
  }[variant];
  return (
    <button
      {...p}
      className={`rounded-xl border-2 border-ink px-4 py-1.5 text-sm font-bold shadow-pop-sm transition-[transform,box-shadow] hover:-translate-y-px hover:shadow-pop active:translate-x-0.5 active:translate-y-0.5 active:shadow-none disabled:cursor-not-allowed disabled:opacity-35 disabled:shadow-none disabled:hover:translate-y-0 ${v} ${className}`}
    />
  );
}

export function Badge({ children, tone = "dim", className = "" }: { children: ReactNode; tone?: Tone; className?: string }) {
  return <span className={`inline-flex items-center gap-1 rounded-full border-2 border-ink px-2 py-px text-[11px] font-bold ${TONE_FILL[tone]} ${className}`}>{children}</span>;
}

export const actionTone = (a: Action | null | undefined): Tone => (a === "BLOCK" ? "bad" : a === "STEP_UP" ? "warn" : a === "ALLOW" ? "good" : "dim");

/** The same plain words for each action everywhere in the app. */
export const ACTION_WORDS: Record<Action, string> = { ALLOW: "Allowed", STEP_UP: "Extra check", BLOCK: "Blocked" };
/** Benchmark runs set "confirmed" from ground truth, so these never claim a human reviewed the case. */
export const STATUS_WORDS: Record<CaseStatus, string> = {
  open: "Open",
  decided: "Needs review",
  confirmed: "Confirmed",
  dismissed: "Dismissed",
};
export const STATUS_TONE: Record<CaseStatus, Tone> = { open: "dim", decided: "accent", confirmed: "good", dismissed: "dim" };

export function ActionBadge({ action }: { action: Action | null | undefined }) {
  return <Badge tone={actionTone(action)} className="font-mono">{action ?? "PENDING"}</Badge>;
}

export function ErrorBox({ error, onRetry }: { error: string; onRetry?: () => void }) {
  return (
    <div role="alert" className="flex items-center justify-between gap-3 rounded-xl border-2 border-ink bg-bad/15 p-3 text-sm font-semibold">
      <span>Couldn&apos;t load: {error}</span>
      {onRetry && <Button variant="ghost" onClick={onRetry}>Retry</Button>}
    </div>
  );
}

export const Empty = ({ children }: { children: ReactNode }) => <p className="py-10 text-center text-sm font-medium text-dim">{children}</p>;
export const Loading = () => <p className="animate-pulse py-10 text-center text-sm font-medium text-dim">Loading…</p>;

/** Standard loading / error / content switch for a useApi result. */
export function Async<T>({ q, children }: { q: { data: T | null; error: string | null; reload: () => void }; children: (d: T) => ReactNode }) {
  if (q.error) return <ErrorBox error={q.error} onRetry={q.reload} />;
  if (q.data === null) return <Loading />;
  return <>{children(q.data)}</>;
}

/** A 0–1 value as a chunky bar. */
export function Bar({ value, tone, className = "" }: { value: number; tone: Tone; className?: string }) {
  return (
    <span className={`block h-3 overflow-hidden rounded-full border-2 border-ink bg-panel ${className}`} aria-hidden>
      <span className={`block h-full ${TONE_BAR[tone]}`} style={{ width: `${Math.max(0, Math.min(1, value)) * 100}%` }} />
    </span>
  );
}

/* ---------- Attacker fingerprint: short facts, full text behind a disclosure ---------- */

const humanWord = (s: string) => {
  const w = s.replace(/_/g, " ");
  return w.charAt(0).toUpperCase() + w.slice(1);
};

const PATTERN_STATUS: Record<string, string> = {
  promoted: "Live in every check",
  approved: "Approved",
  draft: "Draft, not approved",
  rejected: "Rejected",
};

const TYPE_MEANING: Record<string, string> = {
  credential_stuffing: "leaked passwords tried on many accounts",
};

export function FingerprintSummary({ p, link = true }: { p: PatternOut; link?: boolean }) {
  const f = p.features;
  const text = typeof f.text === "string" ? f.text : JSON.stringify(f, null, 2);
  const draft = (typeof f.draft === "object" && f.draft ? f.draft : {}) as Record<string, unknown>;
  const type = typeof draft.type === "string" ? draft.type : text.match(/type=(\w+)/)?.[1];
  const infra = (typeof draft.infrastructure === "object" && draft.infrastructure ? draft.infrastructure : {}) as Record<string, unknown>;
  const chips = [
    infra.asn != null && `AS${infra.asn}`,
    typeof infra.ip_prefix === "string" && `IP ${infra.ip_prefix}`,
    typeof infra.ua_family === "string" && infra.ua_family,
    typeof infra.device_fp === "string" && `device ${infra.device_fp}`,
  ].filter(Boolean) as string[];
  const infraLine = !chips.length ? text.match(/^infrastructure: (.*)$/m)?.[1] : undefined;
  const behaviour = typeof draft.behaviour === "string" ? draft.behaviour : text.match(/^behaviour: (.*)$/m)?.[1];
  const response = typeof draft.response === "string" ? draft.response : text.match(/^response: (.*)$/m)?.[1];
  const cases = typeof draft.confirmed_cases === "number" ? draft.confirmed_cases : p.source_case_ids.length;
  const parsed = Boolean(type || chips.length || infraLine || behaviour || response);
  const status = `${PATTERN_STATUS[p.status] ?? p.status}${p.approved_by === "auto" ? ", auto-approved" : p.approved_by ? `, approved by ${p.approved_by}` : ""}`;
  return (
    <div className="min-w-0">
      <div className="flex flex-wrap items-baseline justify-between gap-2">
        <p className="font-display text-sm font-bold">Known attacker{type ? `: ${humanWord(type).toLowerCase()}` : ""}</p>
        {link ? <Link href="/patterns" className="font-mono text-xs font-semibold text-accent underline-offset-2 hover:underline">{p.pattern_id}</Link> : <span className="font-mono text-xs text-dim">{p.pattern_id}</span>}
      </div>
      {type && TYPE_MEANING[type] && <p className="mt-0.5 text-xs text-dim">= {TYPE_MEANING[type]}</p>}
      {!parsed && <p className="mt-2 text-sm leading-relaxed break-words">{text}</p>}
      {(chips.length > 0 || infraLine) && (
        <div className="mt-3">
          <p className="text-xs font-semibold text-dim">Matches on</p>
          <div className="mt-1 flex flex-wrap gap-1.5">
            {chips.length ? chips.map((c) => <span key={c} className="rounded-md border border-ink/30 bg-bg px-1.5 py-0.5 font-mono text-xs break-all">{c}</span>) : <span className="text-sm">{infraLine}</span>}
          </div>
        </div>
      )}
      <dl className="mt-3 grid grid-cols-[auto_minmax(0,1fr)] gap-x-3 gap-y-1 text-sm">
        {behaviour && (<><dt className="text-dim">Does</dt><dd className="break-words">{humanWord(behaviour)}</dd></>)}
        <dt className="text-dim">Status</dt><dd>{status}</dd>
        <dt className="text-dim">From</dt><dd>{cases} confirmed case{cases === 1 ? "" : "s"}</dd>
      </dl>
      {(response || parsed) && (
        <details className="mt-3 text-xs text-dim">
          <summary className="cursor-pointer font-semibold select-none hover:text-fg">{response ? "Its rule + full text" : "Full fingerprint text"}</summary>
          {response && <p className="mt-2 text-sm text-fg">{response}</p>}
          <pre className="mt-2 max-h-72 overflow-auto whitespace-pre-wrap break-all font-mono">{text}</pre>
        </details>
      )}
    </div>
  );
}
