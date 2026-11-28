// Minimal shadcn/ui-style primitives (copied pattern, no dependency).
import type { ButtonHTMLAttributes, ReactNode } from "react";
import type { Action } from "@/lib/types";

export function Card({ title, children, className = "", right }: { title?: ReactNode; children: ReactNode; className?: string; right?: ReactNode }) {
  return (
    <section className={`rounded-lg border border-line bg-panel p-4 ${className}`}>
      {title && (
        <div className="mb-3 flex items-center justify-between gap-2">
          <h2 className="text-xs font-semibold uppercase tracking-wider text-dim">{title}</h2>
          {right}
        </div>
      )}
      {children}
    </section>
  );
}

export function Button({ variant = "default", className = "", ...p }: ButtonHTMLAttributes<HTMLButtonElement> & { variant?: "default" | "good" | "bad" | "ghost" }) {
  const v = {
    default: "bg-accent text-black hover:brightness-110",
    good: "bg-good text-black hover:brightness-110",
    bad: "bg-bad text-white hover:brightness-110",
    ghost: "border border-line text-fg hover:bg-white/5",
  }[variant];
  return <button {...p} className={`rounded-md px-3 py-1.5 text-sm font-medium transition disabled:opacity-40 ${v} ${className}`} />;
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

export const Empty = ({ children }: { children: ReactNode }) => <p className="py-6 text-center text-sm text-dim">{children}</p>;
export const Loading = () => <p className="py-6 text-center text-sm text-dim animate-pulse">Loading…</p>;

/** Standard loading / error / content switch for a useApi result. */
export function Async<T>({ q, children }: { q: { data: T | null; error: string | null; reload: () => void }; children: (d: T) => ReactNode }) {
  if (q.error) return <ErrorBox error={q.error} onRetry={q.reload} />;
  if (q.data === null) return <Loading />;
  return <>{children(q.data)}</>;
}
