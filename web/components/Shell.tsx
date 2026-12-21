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
      <header className="sticky top-0 z-20 border-b-2 border-ink bg-panel">
        <div className="mx-auto flex max-w-[1800px] flex-wrap items-center gap-x-6 gap-y-2 px-6 py-2.5 lg:px-10">
          <Link href="/" className="flex items-center gap-3">
            <span aria-hidden className="grid h-9 w-9 place-items-center rounded-xl border-2 border-ink bg-warn font-display text-sm font-black shadow-pop-sm">SI</span>
            <span className="font-display text-lg font-black tracking-tight">Skill Issue</span>
            <span className="hidden -rotate-2 rounded-full border-2 border-ink bg-bad px-2.5 py-0.5 text-xs font-bold text-white xl:inline">Same trick twice? Skill issue.</span>
          </Link>
          <nav aria-label="Main" className="flex flex-wrap gap-1.5">
            {NAV.map(([href, label]) => {
              const on = href === "/" ? path === "/" : path.startsWith(href);
              return (
                <Link
                  key={href}
                  href={href}
                  aria-current={on ? "page" : undefined}
                  className={`rounded-full border-2 px-3.5 py-1.5 text-sm font-semibold transition-colors ${on ? "border-ink bg-ink text-white" : "border-transparent text-dim hover:border-ink hover:text-fg"}`}
                >
                  {label}
                </Link>
              );
            })}
          </nav>
          <label
            className={`ml-auto flex cursor-pointer items-center gap-2 rounded-full border-2 border-ink px-3 py-1.5 text-sm font-semibold transition-colors ${reveal ? "bg-warn" : "bg-panel hover:bg-bg"}`}
            title="Show which events belong to a simulated attack (for checking the system)"
          >
            <input type="checkbox" checked={reveal} onChange={(e) => setReveal(e.target.checked)} className="h-4 w-4 accent-[var(--color-ink)]" />
            Reveal ground truth
          </label>
        </div>
      </header>
      <main className="mx-auto max-w-[1800px] px-6 py-8 lg:px-10">
        {server === "up" ? (
          children
        ) : server === "waking" ? (
          <div className="py-28 text-center">
            <p className="animate-pulse font-display text-3xl font-black">The server is waking up…</p>
            <p className="mt-3 text-dim">Free hosting naps. Up to a minute.</p>
          </div>
        ) : (
          <div className="py-28 text-center">
            <p className="font-display text-3xl font-black text-bad">Server didn&apos;t answer</p>
            <p className="mt-2 font-mono text-sm text-dim">{API_URL}</p>
            <Button className="mt-5" onClick={() => { setServer("waking"); setAttempt((a) => a + 1); }}>
              Try again
            </Button>
          </div>
        )}
      </main>
    </RevealContext.Provider>
  );
}
