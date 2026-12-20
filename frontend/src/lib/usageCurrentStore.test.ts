/**
 * The shared `/workspace/usage/current` read (#3260): what may publish.
 *
 * The server answers for the account's current workspace, which another tab
 * can change, so an answer naming another workspace is not kept under the
 * one asked for. Only the newest read publishes: an older answer landing
 * after a forced re-read started never replaces what that re-read was for,
 * even when the re-read fails.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { UsageCurrentResponse } from "@/lib/api/usage";

const mockGetUsage = vi.fn();
vi.mock("@/lib/api/workspaces", () => ({
  getWorkspaceUsageCurrent: (...a: unknown[]) => mockGetUsage(...a),
}));

import {
  UsageWorkspaceChangedError,
  loadUsageCurrent,
  resetUsageCurrentStore,
  usageCurrentFetchedAt,
  usageCurrentFor,
} from "./usageCurrentStore";

function usage(memoryCount: number, workspaceId?: string): UsageCurrentResponse {
  return {
    ...(workspaceId ? { workspace_id: workspaceId } : {}),
    plan: { memory_limit: 100 },
    usage: { memory_count: memoryCount },
  } as unknown as UsageCurrentResponse;
}

function pending(): {
  promise: Promise<UsageCurrentResponse>;
  resolve: (v: UsageCurrentResponse) => void;
  reject: (e: unknown) => void;
} {
  let resolve!: (v: UsageCurrentResponse) => void;
  let reject!: (e: unknown) => void;
  const promise = new Promise<UsageCurrentResponse>((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

beforeEach(() => {
  resetUsageCurrentStore();
  mockGetUsage.mockReset();
});
afterEach(() => {
  vi.useRealTimers();
});

describe("usageCurrentStore — the workspace an answer is for", () => {
  it("keeps an answer that names the workspace asked for", async () => {
    mockGetUsage.mockResolvedValue(usage(5, "ws-1"));
    await loadUsageCurrent("ws-1");
    expect(usageCurrentFor("ws-1")?.usage.memory_count).toBe(5);
  });

  it("refuses an answer for another workspace and keeps nothing", async () => {
    mockGetUsage.mockResolvedValue(usage(5, "ws-2"));
    await expect(loadUsageCurrent("ws-1")).rejects.toBeInstanceOf(
      UsageWorkspaceChangedError,
    );
    expect(usageCurrentFor("ws-1")).toBeNull();
    expect(usageCurrentFor("ws-2")).toBeNull();
  });

  it("keeps the earlier answer when a later one is for another workspace", async () => {
    mockGetUsage.mockResolvedValueOnce(usage(5, "ws-1"));
    mockGetUsage.mockResolvedValueOnce(usage(9, "ws-2"));
    await loadUsageCurrent("ws-1");
    await expect(
      loadUsageCurrent("ws-1", { force: true }),
    ).rejects.toBeInstanceOf(UsageWorkspaceChangedError);
    expect(usageCurrentFor("ws-1")?.usage.memory_count).toBe(5);
  });
});

describe("usageCurrentStore — only the newest read publishes", () => {
  it("an older answer landing after a forced re-read started is not published, also when the re-read fails", async () => {
    vi.useFakeTimers({ toFake: ["Date"] });
    vi.setSystemTime(new Date("2026-09-18T12:00:00Z"));
    mockGetUsage.mockResolvedValueOnce(usage(1, "ws-1"));
    await loadUsageCurrent("ws-1");
    const firstAt = usageCurrentFetchedAt("ws-1");

    vi.setSystemTime(new Date("2026-09-18T12:00:30Z"));
    const older = pending();
    const forced = pending();
    mockGetUsage.mockReturnValueOnce(older.promise);
    mockGetUsage.mockReturnValueOnce(forced.promise);
    const olderRead = loadUsageCurrent("ws-1", { force: true });
    const forcedRead = loadUsageCurrent("ws-1", { force: true });

    older.resolve(usage(2, "ws-1"));
    // The caller of the older read still gets its answer.
    await expect(olderRead).resolves.toMatchObject({ usage: { memory_count: 2 } });
    forced.reject(new Error("network"));
    await expect(forcedRead).rejects.toThrow("network");

    // What was published before both reads stays, with its own time, so it
    // is re-read once it is a minute old.
    expect(usageCurrentFor("ws-1")?.usage.memory_count).toBe(1);
    expect(usageCurrentFetchedAt("ws-1")).toBe(firstAt);
  });

  it("a forced re-read that answers publishes over the older one", async () => {
    const older = pending();
    mockGetUsage.mockReturnValueOnce(older.promise);
    mockGetUsage.mockResolvedValueOnce(usage(3, "ws-1"));
    const olderRead = loadUsageCurrent("ws-1");
    await loadUsageCurrent("ws-1", { force: true });
    older.resolve(usage(2, "ws-1"));
    await olderRead;
    expect(usageCurrentFor("ws-1")?.usage.memory_count).toBe(3);
  });
});

describe("usageCurrentStore — reset", () => {
  it("forgets the answer, and a read in flight from before never publishes", async () => {
    mockGetUsage.mockResolvedValueOnce(usage(1, "ws-1"));
    await loadUsageCurrent("ws-1");
    const inFlight = pending();
    mockGetUsage.mockReturnValueOnce(inFlight.promise);
    const read = loadUsageCurrent("ws-1", { force: true });

    resetUsageCurrentStore();
    expect(usageCurrentFor("ws-1")).toBeNull();

    inFlight.resolve(usage(2, "ws-1"));
    await read;
    expect(usageCurrentFor("ws-1")).toBeNull();
    expect(usageCurrentFetchedAt("ws-1")).toBeNull();
  });
});
