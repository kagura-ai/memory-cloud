/**
 * useStoreTurns (#3091)
 *
 * The context's `store_turns` status (`GET /api/v1/contexts/{id}/store-turns`),
 * read once per context by the context page so the settings section, the
 * search settings and the memory list read the same answer. `setStatus` takes
 * the answer of a `PUT`.
 */

"use client";

import { useCallback, useEffect, useState } from "react";
import { getStoreTurns } from "@/lib/api/contexts";
import type { StoreTurns } from "@/lib/types/context";

export interface UseStoreTurnsResult {
  status: StoreTurns | null;
  loading: boolean;
  error: string | null;
  setStatus: (status: StoreTurns) => void;
}

export function useStoreTurns(
  contextId: string,
  enabled: boolean,
  loadFailedMessage: string,
): UseStoreTurnsResult {
  const [result, setResult] = useState<{
    contextId: string;
    status: StoreTurns | null;
    error: string | null;
  } | null>(null);

  useEffect(() => {
    if (!enabled || !contextId) return;
    let cancelled = false;
    getStoreTurns(contextId).then(
      (status) => {
        if (!cancelled) setResult({ contextId, status, error: null });
      },
      (err: unknown) => {
        if (cancelled) return;
        setResult({
          contextId,
          status: null,
          error: err instanceof Error && err.message ? err.message : loadFailedMessage,
        });
      },
    );
    return () => {
      cancelled = true;
    };
  }, [contextId, enabled, loadFailedMessage]);

  const setStatus = useCallback(
    (status: StoreTurns) => setResult({ contextId, status, error: null }),
    [contextId],
  );

  const current = result !== null && result.contextId === contextId ? result : null;
  return {
    status: enabled ? (current?.status ?? null) : null,
    loading: enabled && current === null,
    error: enabled ? (current?.error ?? null) : null,
    setStatus,
  };
}
