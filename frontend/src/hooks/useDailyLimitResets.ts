"use client";

/**
 * useDailyLimitResets (#3260)
 *
 * The workspace's daily creation limit resets, read from the shared
 * `/workspace/usage/current` answer (`lib/usageCurrentStore`), so the
 * sidebar card and the usage tab show the same numbers and both change after
 * a use. Adds no request of its own while another reader (the capacity-lock
 * banner mounted next to the sidebar) has one in flight or has answered.
 *
 * `resets` is `null` until the payload is known and whenever it carries no
 * `daily_limit_resets` (feature off, plan not listed, window ended); callers
 * render nothing from `null`. Re-reads when the window regains focus, at most
 * once a minute, and only while the workspace has resets: a focus within a
 * minute of the last answer schedules that read for when the minute is over
 * (one per focus, cancelled by a blur), so a person who comes back right
 * after their agent reached the limit sees the Use button without another
 * focus. No polling: the sidebar adds no request of its own per page load.
 * A delete re-reads through the capacity banner (`CAPACITY_REFRESH_EVENT`),
 * which publishes to the same shared answer.
 */

import { useCallback, useEffect } from "react";
import { useWorkspace } from "@/contexts/WorkspaceContext";
import type { DailyLimitResets } from "@/lib/api/usage";
import {
  loadUsageCurrent,
  refreshUsageCurrentIfStale,
  usageCurrentFetchedAt,
  usageCurrentFor,
  useUsageCurrent,
} from "@/lib/usageCurrentStore";

export const FOCUS_REFRESH_MIN_MS = 60_000;

export interface UseDailyLimitResets {
  /** `null` while unknown and whenever the workspace has no resets. */
  resets: DailyLimitResets | null;
  /** The workspace is at its total memory limit, so a reset would not help. */
  atMemoryLimit: boolean;
  /** Workspaces the signed-in user owns; `null` while unknown. */
  ownedWorkspaces: number | null;
  /** Reads the usage again (after a use), for every reader. */
  refresh: () => Promise<void>;
}

export function useDailyLimitResets(): UseDailyLimitResets {
  const { currentWorkspaceId } = useWorkspace();
  const usage = useUsageCurrent(currentWorkspaceId);
  const resets = usage?.daily_limit_resets ?? null;
  const hasResets = resets !== null;

  useEffect(() => {
    if (!currentWorkspaceId || usageCurrentFor(currentWorkspaceId)) return;
    // Joins a read already in flight; a failure leaves the card hidden.
    loadUsageCurrent(currentWorkspaceId).catch(() => undefined);
  }, [currentWorkspaceId]);

  useEffect(() => {
    if (!currentWorkspaceId || !hasResets) return;
    let timer: ReturnType<typeof setTimeout> | undefined;
    const cancel = () => {
      if (timer !== undefined) clearTimeout(timer);
      timer = undefined;
    };
    const read = () => {
      timer = undefined;
      refreshUsageCurrentIfStale(
        currentWorkspaceId,
        FOCUS_REFRESH_MIN_MS,
      ).catch(() => undefined);
    };
    const onFocus = () => {
      cancel();
      const fetchedAt = usageCurrentFetchedAt(currentWorkspaceId);
      const wait =
        fetchedAt === null ? 0 : fetchedAt + FOCUS_REFRESH_MIN_MS - Date.now();
      if (wait <= 0) read();
      else timer = setTimeout(read, wait);
    };
    window.addEventListener("focus", onFocus);
    window.addEventListener("blur", cancel);
    return () => {
      cancel();
      window.removeEventListener("focus", onFocus);
      window.removeEventListener("blur", cancel);
    };
  }, [currentWorkspaceId, hasResets]);

  const refresh = useCallback(async () => {
    if (!currentWorkspaceId) return;
    try {
      await loadUsageCurrent(currentWorkspaceId, { force: true });
    } catch {
      // Keep the last known numbers; the server stays the authority.
    }
  }, [currentWorkspaceId]);

  return {
    resets,
    atMemoryLimit: usage
      ? usage.usage.memory_count >= usage.plan.memory_limit
      : false,
    ownedWorkspaces: usage?.usage.workspaces?.used ?? null,
    refresh,
  };
}
