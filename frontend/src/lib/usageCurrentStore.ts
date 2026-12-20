"use client";

/**
 * One shared read of `GET /workspace/usage/current` (#3260).
 *
 * The capacity-lock banner, the sidebar's daily limit reset card and the
 * usage tab all read this payload. Going through `loadUsageCurrent` lets them
 * share one request: a call made while a read for the same workspace is in
 * flight joins it, and every answer is published here so the other readers
 * see it without asking again. `force` starts a new read even with one in
 * flight (after a change the earlier read cannot reflect); only the newest
 * read may publish, so a slow earlier answer never overwrites a later one.
 */

import { useSyncExternalStore } from "react";
import type { UsageCurrentResponse } from "@/lib/api/usage";
import { getWorkspaceUsageCurrent } from "@/lib/api/workspaces";

interface Snapshot {
  workspaceId: string;
  data: UsageCurrentResponse;
  fetchedAt: number;
}

let snapshot: Snapshot | null = null;
let inflight: {
  workspaceId: string;
  promise: Promise<UsageCurrentResponse>;
} | null = null;
let issued = 0;
let published = 0;
const listeners = new Set<() => void>();

function subscribe(listener: () => void): () => void {
  listeners.add(listener);
  return () => {
    listeners.delete(listener);
  };
}

export function loadUsageCurrent(
  workspaceId: string,
  options: { force?: boolean } = {},
): Promise<UsageCurrentResponse> {
  if (!options.force && inflight?.workspaceId === workspaceId) {
    return inflight.promise;
  }
  const seq = ++issued;
  const promise: Promise<UsageCurrentResponse> = (async () =>
    getWorkspaceUsageCurrent())()
    .then((data) => {
      if (seq > published) {
        published = seq;
        snapshot = { workspaceId, data, fetchedAt: Date.now() };
        listeners.forEach((listener) => listener());
      }
      return data;
    })
    .finally(() => {
      if (inflight?.promise === promise) inflight = null;
    });
  inflight = { workspaceId, promise };
  return promise;
}

/** The last answer for `workspaceId`, or null when none has landed yet. */
export function usageCurrentFor(
  workspaceId: string | null | undefined,
): UsageCurrentResponse | null {
  return workspaceId && snapshot?.workspaceId === workspaceId
    ? snapshot.data
    : null;
}

/** Reads again unless an answer for `workspaceId` is younger than `maxAgeMs`. */
export async function refreshUsageCurrentIfStale(
  workspaceId: string,
  maxAgeMs: number,
): Promise<void> {
  if (
    snapshot?.workspaceId === workspaceId &&
    Date.now() - snapshot.fetchedAt < maxAgeMs
  )
    return;
  await loadUsageCurrent(workspaceId);
}

/** The shared payload for `workspaceId`; re-renders when a new answer lands. */
export function useUsageCurrent(
  workspaceId: string | null | undefined,
): UsageCurrentResponse | null {
  const current = useSyncExternalStore(
    subscribe,
    () => snapshot,
    () => null,
  );
  return workspaceId && current?.workspaceId === workspaceId
    ? current.data
    : null;
}

/** Tests only: forget every answer and request. */
export function resetUsageCurrentStore(): void {
  snapshot = null;
  inflight = null;
  // A read still in flight from before must not publish afterwards.
  published = issued;
  listeners.forEach((listener) => listener());
}
