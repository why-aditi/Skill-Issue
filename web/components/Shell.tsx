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
      <header className="sticky top-0 z-20 border-b border-line bg-bg/90 backdrop-blur">
        <div className="mx-auto flex max-w-[1800px] items-center gap-6 px-6 py-3">
          <Link href="/" className="font-mono text-sm font-bold tracking-tight text-accent">
            SKILL_ISSUE<span className="text-dim">://ato-hive</span>
          </Link>
          <nav className="flex gap-1">
            {NAV.map(([href, label]) => {
              const on = href === "/" ? path === "/" : path.startsWith(href);
              return (
                <Link key={href} href={href} className={`rounded px-3 py-1.5 text-sm ${on ? "bg-white/10 text-fg" : "text-dim hover:text-fg"}`}>
                  {label}
                </Link>
              );
            })}
          </nav>
          <label className="ml-auto flex cursor-pointer items-center gap-2 text-xs text-dim">
            <input type="checkbox" checked={reveal} onChange={(e) => setReveal(e.target.checked)} className="accent-[var(--color-warn)]" />
            Reveal ground truth
          </label>
        </div>
      </header>
      <main className="mx-auto max-w-[1800px] px-6 py-6">
        {server === "up" ? (
          children
        ) : server === "waking" ? (
          <div className="py-24 text-center">
            <p className="animate-pulse font-mono text-accent">waking up the server…</p>
            <p className="mt-2 text-sm text-dim">Free hosting sleeps when idle; this can take up to a minute.</p>
          </div>
        ) : (
          <div className="py-24 text-center">
            <p className="font-mono text-bad">server didn&apos;t answer at {API_URL}</p>
            <Button className="mt-4" onClick={() => { setServer("waking"); setAttempt((a) => a + 1); }}>
              Try again
            </Button>
          </div>
        )}
      </main>
    </RevealContext.Provider>
  );
}
