"use client";

import Link from "next/link";
import { usePathname } from "next/navigation";
import { useEffect, useState, type ReactNode } from "react";
import { API_URL, RevealContext } from "@/lib/api";
import { Button } from "./ui";

const NAV = [
  ["/", "Live Hive"],
  ["/cases", "Cases"],
  ["/patterns", "Approvals"],
  ["/memory", "Memory Map"],
  ["/results", "Results"],
] as const;

const KEY = "skill-issue:reveal";

export default function Shell({ children }: { children: ReactNode }) {
  const path = usePathname();
  const [reveal, setRevealState] = useState(false);
  const [server, setServer] = useState<"waking" | "up" | "down">("waking");
  const [attempt, setAttempt] = useState(0);

  useEffect(() => {
    try {
      setRevealState(localStorage.getItem(KEY) === "1");
    } catch {}
  }, []);
  const setReveal = (v: boolean) => {
    setRevealState(v);
    try {
      localStorage.setItem(KEY, v ? "1" : "0");
    } catch {}
  };

  // Free hosts sleep: ping /health until it answers (~90 s), then render the app.
  useEffect(() => {
    let stop = false;
    (async () => {
      for (let i = 0; i < 30 && !stop; i++) {
        try {
          const r = await fetch(`${API_URL}/health`, { cache: "no-store" });
          if (r.ok) return setServer("up");
        } catch {}
        await new Promise((r) => setTimeout(r, 3000));
      }
      if (!stop) setServer("down");
    })();
    return () => {
      stop = true;
    };
  }, [attempt]);

  return (
    <RevealContext.Provider value={{ reveal, setReveal }}>
      <header className="sticky top-0 z-20 border-b border-line bg-bg/85 backdrop-blur">
        <div className="mx-auto flex max-w-[1440px] flex-wrap items-center gap-x-8 gap-y-2 px-6 lg:px-10">
          <Link href="/" className="flex items-baseline gap-2 py-3">
            <span className="font-serif text-xl font-semibold tracking-tight text-fg">Skill Issue</span>
            <span className="hidden text-xs text-dim sm:inline">account-takeover watch</span>
          </Link>
          <nav aria-label="Main" className="flex flex-wrap gap-5 self-stretch">
            {NAV.map(([href, label]) => {
              const on = href === "/" ? path === "/" : path.startsWith(href);
              return (
                <Link
                  key={href}
                  href={href}
                  aria-current={on ? "page" : undefined}
                  className={`-mb-px flex items-center border-b-2 py-3 text-sm transition-colors ${on ? "border-accent text-fg" : "border-transparent text-dim hover:text-fg"}`}
                >
                  {label}
                </Link>
              );
            })}
          </nav>
          <label className="ml-auto flex cursor-pointer items-center gap-2 py-3 text-xs text-dim hover:text-fg" title="Show which events belong to a simulated attack (for checking the system)">
            <input type="checkbox" checked={reveal} onChange={(e) => setReveal(e.target.checked)} className="accent-[var(--color-warn)]" />
            Reveal ground truth
          </label>
        </div>
      </header>
      <main className="mx-auto max-w-[1440px] px-6 py-8 lg:px-10">
        {server === "up" ? (
          children
        ) : server === "waking" ? (
          <div className="py-24 text-center">
            <p className="animate-pulse font-serif text-2xl text-fg">The server is waking up…</p>
            <p className="mt-2 text-sm text-dim">Free hosting sleeps when idle; this can take up to a minute.</p>
          </div>
        ) : (
          <div className="py-24 text-center">
            <p className="font-serif text-2xl text-bad">The server didn&apos;t answer</p>
            <p className="mt-2 font-mono text-sm text-dim">{API_URL}</p>
            <Button className="mt-4" onClick={() => { setServer("waking"); setAttempt((a) => a + 1); }}>
              Try again
            </Button>
          </div>
        )}
      </main>
    </RevealContext.Provider>
  );
}
