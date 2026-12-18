// Minimal shadcn/ui-style primitives (copied pattern, no dependency).
import Link from "next/link";
import type { ButtonHTMLAttributes, ReactNode } from "react";
import type { Action, CaseStatus, PatternOut } from "@/lib/types";

/** Every page opens the same way: a serif title, one plain sentence on what the page is for, optional actions. */
export function PageHeader({ title, lede, actions, children }: { title: ReactNode; lede?: ReactNode; actions?: ReactNode; children?: ReactNode }) {
  return (
    <header className="mb-8 flex flex-wrap items-end justify-between gap-x-8 gap-y-4">
      <div className="min-w-0 max-w-3xl">
        <h1 className="font-serif text-4xl leading-tight font-semibold tracking-tight text-fg">{title}</h1>
        {lede && <p className="mt-2 text-[15px] leading-relaxed text-dim">{lede}</p>}
        {children}
      </div>
      {actions && <div className="flex flex-wrap items-center gap-2">{actions}</div>}
    </header>
  );
}

export function Card({ title, children, className = "", right }: { title?: ReactNode; children: ReactNode; className?: string; right?: ReactNode }) {
  return (
    <section className={`rounded-xl border border-line bg-panel p-5 ${className}`}>
      {title && (
        <div className="mb-4 flex items-baseline justify-between gap-3">
          <h2 className="text-base font-semibold text-fg">{title}</h2>
          {right}
        </div>
      )}
      {children}
    </section>
  );
}

export function Button({ variant = "default", className = "", ...p }: ButtonHTMLAttributes<HTMLButtonElement> & { variant?: "default" | "good" | "bad" | "ghost" }) {
  const v = {
    default: "bg-accent text-ink hover:brightness-110",
    good: "bg-good text-ink hover:brightness-110",
    bad: "bg-bad text-white hover:brightness-110",
    ghost: "border border-line text-fg hover:bg-white/5",
  }[variant];
  return (
    <button
      {...p}
      className={`rounded-md px-3.5 py-1.5 text-sm font-medium transition focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-accent disabled:cursor-not-allowed disabled:opacity-40 ${v} ${className}`}
    />
  );
}

export function Badge({ children, tone = "dim", className = "" }: { children: ReactNode; tone?: "dim" | "good" | "bad" | "warn" | "accent"; className?: string }) {
  const t = {
    dim: "border-line text-dim",
    good: "border-good/50 text-good",
    bad: "border-bad/50 text-bad",
    warn: "border-warn/50 text-warn",
    accent: "border-accent/50 text-accent",
  }[tone];
  return <span className={`inline-flex items-center rounded border px-1.5 py-0.5 font-mono text-[11px] ${t} ${className}`}>{children}</span>;
}

export const actionTone = (a: Action | null | undefined) => (a === "BLOCK" ? "bad" : a === "STEP_UP" ? "warn" : a === "ALLOW" ? "good" : "dim");

/** The same plain words for each action everywhere in the app. */
export const ACTION_WORDS: Record<Action, string> = { ALLOW: "Allowed", STEP_UP: "Extra check required", BLOCK: "Blocked" };
export const STATUS_WORDS: Record<CaseStatus, string> = {
  open: "Open, no decision yet",
  decided: "Decided, not yet reviewed",
  confirmed: "Confirmed by a reviewer",
  dismissed: "Dismissed by a reviewer",
};

export function ActionBadge({ action }: { action: Action | null | undefined }) {
  return <Badge tone={actionTone(action)}>{action ?? "PENDING"}</Badge>;
}

export function ErrorBox({ error, onRetry }: { error: string; onRetry?: () => void }) {
  return (
    <div role="alert" className="flex items-center justify-between gap-3 rounded-md border border-bad/50 bg-bad/10 p-3 text-sm text-bad">
      <span>Couldn&apos;t load: {error}</span>
      {onRetry && <Button variant="ghost" onClick={onRetry}>Retry</Button>}
    </div>
  );
}

export const Empty = ({ children }: { children: ReactNode }) => <p className="py-8 text-center text-sm text-dim">{children}</p>;
export const Loading = () => <p className="py-8 text-center text-sm text-dim animate-pulse">Loading…</p>;

/** Standard loading / error / content switch for a useApi result. */
export function Async<T>({ q, children }: { q: { data: T | null; error: string | null; reload: () => void }; children: (d: T) => ReactNode }) {
  if (q.error) return <ErrorBox error={q.error} onRetry={q.reload} />;
  if (q.data === null) return <Loading />;
  return <>{children(q.data)}</>;
}

/* ---------- Attacker fingerprint: short summary, full text behind a disclosure ---------- */

const humanWord = (s: string) => {
  const w = s.replace(/_/g, " ");
  return w.charAt(0).toUpperCase() + w.slice(1);
};
const joinAnd = (xs: string[]) => (xs.length < 2 ? xs.join("") : `${xs.slice(0, -1).join(", ")} and ${xs[xs.length - 1]}`);

const PATTERN_STATUS: Record<string, string> = {
  promoted: "Promoted: in use by the checks",
  approved: "Approved",
  draft: "Draft: not yet approved",
  rejected: "Rejected",
};

const TYPE_MEANING: Record<string, string> = {
  credential_stuffing: "trying leaked passwords on many accounts",
};

export function FingerprintSummary({ p, link = true }: { p: PatternOut; link?: boolean }) {
  const f = p.features;
  const text = typeof f.text === "string" ? f.text : JSON.stringify(f, null, 2);
  const draft = (typeof f.draft === "object" && f.draft ? f.draft : {}) as Record<string, unknown>;
  const type = typeof draft.type === "string" ? draft.type : text.match(/type=(\w+)/)?.[1];
  const infra = (typeof draft.infrastructure === "object" && draft.infrastructure ? draft.infrastructure : {}) as Record<string, unknown>;
  const matches = [
    infra.asn != null && `network AS${infra.asn}`,
    typeof infra.ip_prefix === "string" && `IP range ${infra.ip_prefix}`,
    typeof infra.ua_family === "string" && `browser ${infra.ua_family}`,
    typeof infra.device_fp === "string" && `device ${infra.device_fp}`,
  ].filter(Boolean) as string[];
  const infraLine = !matches.length ? text.match(/^infrastructure: (.*)$/m)?.[1] : undefined;
  const behaviour = typeof draft.behaviour === "string" ? draft.behaviour : text.match(/^behaviour: (.*)$/m)?.[1];
  const response = typeof draft.response === "string" ? draft.response : text.match(/^response: (.*)$/m)?.[1];
  const cases = typeof draft.confirmed_cases === "number" ? draft.confirmed_cases : p.source_case_ids.length;
  const parsed = Boolean(type || matches.length || infraLine || behaviour || response);
  const facts: [string, string][] = [
    ...(matches.length || infraLine ? [["Matches on", matches.length ? joinAnd(matches) : infraLine!] as [string, string]] : []),
    ...(behaviour ? [["Behaviour", humanWord(behaviour)] as [string, string]] : []),
    ["Status", `${PATTERN_STATUS[p.status] ?? p.status}${p.approved_by ? `, approved by ${p.approved_by}` : ""}`],
    ["Learned from", `${cases} confirmed case${cases === 1 ? "" : "s"}`],
    ...(response ? [["Its rule", response] as [string, string]] : []),
  ];
  return (
    <div className="min-w-0">
      <div className="flex flex-wrap items-baseline justify-between gap-2">
        <p className="font-semibold">Known attacker{type ? `: ${humanWord(type).toLowerCase()}` : ""}</p>
        {link ? <Link href="/patterns" className="font-mono text-xs text-accent">{p.pattern_id}</Link> : <span className="font-mono text-xs text-dim">{p.pattern_id}</span>}
      </div>
      {type && TYPE_MEANING[type] && <p className="mt-0.5 text-xs text-dim">{humanWord(type)} = {TYPE_MEANING[type]}.</p>}
      {!parsed && <p className="mt-2 text-sm leading-relaxed break-words">{text}</p>}
      <dl className="mt-3 grid grid-cols-[auto_minmax(0,1fr)] gap-x-4 gap-y-1.5 text-sm">
        {facts.map(([k, v]) => (
          <div key={k} className="contents">
            <dt className="text-dim">{k}</dt>
            <dd className="break-words">{v}</dd>
          </div>
        ))}
      </dl>
      {parsed && (
        <details className="mt-3 text-xs text-dim">
          <summary className="cursor-pointer select-none hover:text-fg">Full fingerprint text</summary>
          <pre className="mt-2 max-h-72 overflow-auto whitespace-pre-wrap break-all font-mono">{text}</pre>
        </details>
      )}
    </div>
  );
}
