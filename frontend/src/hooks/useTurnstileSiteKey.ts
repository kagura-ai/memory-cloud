"use client";

/**
 * useTurnstileSiteKey (#3243)
 *
 * The Turnstile site key of this deployment, from `/auth/config`: `siteKey`
 * is `null` while Turnstile is off, the read has not answered yet or it
 * failed. A form renders `TurnstileWidget` only with a key, so a deployment
 * without Turnstile shows and sends exactly what it did before.
 *
 * `loading` is true while the form is `enabled` and the read has not settled.
 * A form keeps its submit disabled meanwhile: sent before the key is known,
 * a request carries no token, is refused (403 `AUTH-314`) and uses up one
 * unit of the client's rate limit. A read that fails settles too (`siteKey`
 * null, the form works as without Turnstile), and so does one that has not
 * answered within `SETTLE_TIMEOUT_MS`.
 *
 * Read only while `enabled`, once per page load (module-cached: a later mount
 * is settled from its first render). A form that is refused for a missing
 * token while it knows no key (the read failed) calls
 * `refreshTurnstileSiteKey`: the config is read again and every mounted form
 * gets the key, so the widget appears and the retry can work.
 */

import { useEffect, useState } from "react";
import { getAuthConfig } from "@/lib/auth/auth";

/** How long a form waits for the read before it works without a key. */
export const SETTLE_TIMEOUT_MS = 10_000;

export interface TurnstileSiteKeyState {
  /** The site key; `null` while Turnstile is off or the key is not known. */
  siteKey: string | null;
  /** The read has not settled: keep the submit disabled. */
  loading: boolean;
}

let cache: string | null | undefined;
let inflight: Promise<string | null> | null = null;
const listeners = new Set<(siteKey: string | null) => void>();

function readSiteKey(): Promise<string | null> {
  if (!inflight) {
    // Inside the chain, so a throw of the read itself is a failed read too.
    inflight = Promise.resolve()
      .then(() => getAuthConfig())
      .then((config) => {
        cache = config?.turnstile_site_key || null;
        return cache;
      })
      .catch(() => {
        // Not cached: a later mount reads again.
        inflight = null;
        return null;
      });
  }
  return inflight;
}

export function useTurnstileSiteKey(enabled = true): TurnstileSiteKeyState {
  const [state, setState] = useState<{
    siteKey: string | null;
    settled: boolean;
  }>(() => ({ siteKey: cache ?? null, settled: cache !== undefined }));

  useEffect(() => {
    if (!enabled) return;
    let alive = true;
    const settle = (siteKey: string | null) => {
      if (alive) setState({ siteKey, settled: true });
    };
    void readSiteKey().then(settle);
    // A read that never answers must not keep the form unusable.
    const timer = setTimeout(() => {
      if (alive) {
        setState((current) =>
          current.settled ? current : { ...current, settled: true },
        );
      }
    }, SETTLE_TIMEOUT_MS);
    listeners.add(settle);
    return () => {
      alive = false;
      clearTimeout(timer);
      listeners.delete(settle);
    };
  }, [enabled]);

  return { siteKey: state.siteKey, loading: enabled && !state.settled };
}

/** Read `/auth/config` again and hand the key to every mounted form. */
export function refreshTurnstileSiteKey(): Promise<string | null> {
  cache = undefined;
  inflight = null;
  return readSiteKey().then((value) => {
    listeners.forEach((listener) => listener(value));
    return value;
  });
}

/** Test hook: forget the cached read. */
export function __resetTurnstileSiteKey(): void {
  cache = undefined;
  inflight = null;
  listeners.clear();
}
