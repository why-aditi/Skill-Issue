"use client";

import { createContext, useCallback, useContext, useEffect, useState, useSyncExternalStore } from "react";

export const API_URL = (process.env.NEXT_PUBLIC_API_URL || "http://localhost:8000").replace(/\/$/, "");
const BUILD_TOKEN = process.env.NEXT_PUBLIC_DEMO_TOKEN || "";

declare global {
  interface Window {
    __SI_DEMO_TOKEN__?: string;
  }
}
// The e2e tests set window.__SI_DEMO_TOKEN__ to drive the writable UI on a build without a token.
// Harmless elsewhere: the API still checks the token on every write.
const demoToken = () => (typeof window === "undefined" ? "" : window.__SI_DEMO_TOKEN__) || BUILD_TOKEN;
const noSubscribe = () => () => {};

/** True when writes would be refused: the site was built without NEXT_PUBLIC_DEMO_TOKEN, like the
 * public Vercel demo. Starting runs, confirming cases and approving fingerprints are then hidden or off. */
export const useReadOnly = () => useSyncExternalStore(noSubscribe, () => !demoToken(), () => !BUILD_TOKEN);

export async function api<T>(path: string, init?: RequestInit): Promise<T> {
  const write = init?.method && init.method !== "GET";
  const res = await fetch(API_URL + path, {
    ...init,
    headers: {
      ...(init?.body ? { "Content-Type": "application/json" } : {}),
      ...(write ? { "X-Demo-Token": demoToken() } : {}),
      ...init?.headers,
    },
  });
  if (!res.ok) throw new Error(`${res.status} ${res.statusText} on ${path}`);
  return (await res.json()) as T;
}

export const post = <T,>(path: string, body?: unknown) =>
  api<T>(path, { method: "POST", body: body === undefined ? undefined : JSON.stringify(body) });

/** Fetch `path` (null = skip). Refetches when path changes. */
export function useApi<T>(path: string | null) {
  const [data, setData] = useState<T | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [nonce, setNonce] = useState(0);
  useEffect(() => {
    if (!path) return;
    let live = true;
    setError(null);
    api<T>(path)
      .then((d) => live && setData(d))
      .catch((e: Error) => live && setError(e.message));
    return () => {
      live = false;
    };
  }, [path, nonce]);
  const reload = useCallback(() => setNonce((n) => n + 1), []);
  return { data, error, loading: !data && !error, reload, setData };
}

export const RevealContext = createContext<{ reveal: boolean; setReveal: (v: boolean) => void }>({
  reveal: false,
  setReveal: () => {},
});
export const useReveal = () => useContext(RevealContext).reveal;

/** Append ?reveal=1 (or &reveal=1) when ground truth is revealed. */
export const withReveal = (path: string, reveal: boolean) =>
  reveal ? path + (path.includes("?") ? "&" : "?") + "reveal=1" : path;

/** Simulated time only: "Day 3 · 14:05:12". Never wall clock. */
export function simTime(iso: string | null | undefined, day?: number | null) {
  if (!iso) return day ? `Day ${day}` : "—";
  const t = iso.slice(11, 19);
  return day ? `Day ${day} · ${t}` : `${iso.slice(0, 10)} ${t}`;
}
