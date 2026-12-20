"use client";

/**
 * Lists of the experimental Sleep jobs (#3245): the lane picker's ledger
 * (picked, confirmed and asked rows) and Sleep's open questions.
 *
 * Each list is read on mount and again when `reloadKey` changes (the
 * config's `updated_at`, so a save re-reads them), and on demand after a
 * revert or an answer. A response lands only if no newer request superseded
 * it. No polling.
 */

import { useCallback, useEffect, useRef, useState } from "react";
import {
  listLaneDecisions,
  listLaneQuestions,
  type LaneDecision,
  type LaneQuestion,
} from "@/lib/api/sleepJobs";

/** The most rows of one state the card lists (the route's page maximum). */
export const LANE_LIST_LIMIT = 200;

export interface SleepList<T> {
  data: T | null;
  error: unknown;
  loading: boolean;
  /** Read again; resolves when the response landed (or failed). */
  reload: () => Promise<void>;
}

interface ListState<T> {
  data: T | null;
  error: unknown;
  loading: boolean;
}

/**
 * One list read by `fetcher`; `null` reads nothing (the list is not shown).
 * `fetcher` must be stable for a given source (wrap it in useCallback).
 */
export function useSleepList<T>(
  fetcher: (() => Promise<T>) | null,
  reloadKey: string,
): SleepList<T> {
  const [state, setState] = useState<ListState<T>>({
    data: null,
    error: null,
    loading: fetcher !== null,
  });
  const seq = useRef(0);

  const run = useCallback(async (fetch: () => Promise<T>) => {
    const n = ++seq.current;
    try {
      const data = await fetch();
      if (n === seq.current) setState({ data, error: null, loading: false });
    } catch (error) {
      if (n === seq.current)
        setState((prev) => ({ data: prev.data, error, loading: false }));
    }
  }, []);

  useEffect(() => {
    if (fetcher) void run(fetcher);
  }, [fetcher, reloadKey, run]);

  const reload = useCallback(async () => {
    if (!fetcher) return;
    setState((prev) => ({ ...prev, loading: true }));
    await run(fetcher);
  }, [fetcher, run]);

  return { ...state, loading: fetcher !== null && state.loading, reload };
}

export interface LaneLists {
  picked: LaneDecision[];
  confirmed: LaneDecision[];
  /**
   * Open questions in the ledger (state `asked`): what a revert withdraws.
   * Read whatever the questions job's state, since rows a run left stay
   * open while the job is blocked or switched off.
   */
  asked: LaneDecision[];
  /** Per state: more rows exist than the card lists. */
  more: { picked: boolean; confirmed: boolean; asked: boolean };
}

/** The ledger rows the card lists or counts: picked, confirmed and asked. */
export function useLaneLists(
  contextId: string,
  enabled: boolean,
  reloadKey: string,
): SleepList<LaneLists> {
  const fetcher = useCallback(async (): Promise<LaneLists> => {
    const [picked, confirmed, asked] = await Promise.all(
      (["picked", "confirmed", "asked"] as const).map((state) =>
        listLaneDecisions(contextId, { state, limit: LANE_LIST_LIMIT }),
      ),
    );
    return {
      picked: picked.decisions,
      confirmed: confirmed.decisions,
      asked: asked.decisions,
      more: {
        picked: picked.next_cursor !== null,
        confirmed: confirmed.next_cursor !== null,
        asked: asked.next_cursor !== null,
      },
    };
  }, [contextId]);
  return useSleepList(enabled ? fetcher : null, reloadKey);
}

/** Sleep's open questions; read only while the questions job runs. */
export function useLaneQuestions(
  contextId: string,
  enabled: boolean,
  reloadKey: string,
): SleepList<LaneQuestion[]> {
  const fetcher = useCallback(
    async () => (await listLaneQuestions(contextId)).questions,
    [contextId],
  );
  return useSleepList(enabled ? fetcher : null, reloadKey);
}

/** A relayed answer (a client over MCP or the API) can be taken back. */
export function isRelayed(decision: LaneDecision): boolean {
  return decision.answered_via === "mcp" || decision.answered_via === "rest";
}

/** The text of a failed read or call, for an inline error or a toast. */
export function errorText(error: unknown, fallback: string): string {
  return error instanceof Error && error.message ? error.message : fallback;
}

/** The HTTP status of a failed call, when it carries one. */
export function errorStatus(error: unknown): number | undefined {
  const status = (error as { status?: unknown } | null)?.status;
  return typeof status === "number" ? status : undefined;
}
