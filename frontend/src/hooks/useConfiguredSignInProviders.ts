"use client";

/**
 * useConfiguredSignInProviders (#3162)
 *
 * The OAuth providers a person can sign in with on this deployment: those
 * `/auth/config` reports as enabled (their client id is set). A linked
 * provider that is not configured here is no way back in, so the last-method
 * guards count only these, as the backend does.
 *
 * Read only while `enabled`, once per page load (module-cached). `null` while
 * unknown (not read yet, or the read failed): callers keep their previous
 * behaviour then, and the backend still refuses a removal that would leave no
 * way in.
 */

import { useEffect, useState } from "react";
import { getAuthConfig } from "@/lib/auth/auth";

export type SignInProvider = "google" | "github";

let cache: SignInProvider[] | null = null;
let inflight: Promise<SignInProvider[] | null> | null = null;

function readConfigured(): Promise<SignInProvider[] | null> {
  if (!inflight) {
    inflight = getAuthConfig()
      .then((config) => {
        const providers: SignInProvider[] = [];
        if (config?.google_oauth_enabled) providers.push("google");
        if (config?.github_oauth_enabled) providers.push("github");
        cache = providers;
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

export function useConfiguredSignInProviders(
  enabled = true,
): SignInProvider[] | null {
  const [providers, setProviders] = useState<SignInProvider[] | null>(cache);

  useEffect(() => {
    if (!enabled) return;
    let alive = true;
    void readConfigured().then((value) => {
      if (alive) setProviders(value);
    });
    return () => {
      alive = false;
    };
  }, [enabled]);

  return providers;
}

/** Test hook: forget the cached read. */
export function __resetConfiguredSignInProviders(): void {
  cache = null;
  inflight = null;
}
