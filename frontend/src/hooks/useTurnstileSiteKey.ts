"use client";

/**
 * useTurnstileSiteKey (#3243)
 *
 * The Turnstile site key of this deployment, from `/auth/config`; `null`
 * while Turnstile is off, the read has not answered yet or it failed. A form
 * renders `TurnstileWidget` only with a key, so a deployment without
 * Turnstile shows and sends exactly what it did before.
 *
 * Read only while `enabled`, once per page load (module-cached). A form that
 * is refused for a missing token while it knows no key (the read failed, or
 * had not answered when it was submitted) calls `refreshTurnstileSiteKey`:
 * the config is read again and every mounted form gets the key, so the
 * widget appears and the retry can work.
 */

import { useEffect, useState } from "react";
import { getAuthConfig } from "@/lib/auth/auth";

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

export function useTurnstileSiteKey(enabled = true): string | null {
  const [siteKey, setSiteKey] = useState<string | null>(cache ?? null);

  useEffect(() => {
    if (!enabled) return;
    let alive = true;
    void readSiteKey().then((value) => {
      if (alive) setSiteKey(value);
    });
    listeners.add(setSiteKey);
    return () => {
      alive = false;
      listeners.delete(setSiteKey);
    };
  }, [enabled]);

  return siteKey;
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
