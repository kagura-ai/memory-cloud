/**
 * useSleepList — one list of the experimental Sleep jobs (#3245).
 *
 * Read on mount and when `reloadKey` changes, and on `reload()`. A response
 * lands only if no newer request superseded it, so a late answer to an older
 * read never replaces a fresher list. A failed read keeps the last list.
 *
 * useLaneLists reads the ledger's picked, confirmed and asked rows (the open
 * questions a revert withdraws, whether or not the questions job runs) and
 * says, per state, whether more rows exist than it lists.
 */

import { describe, it, expect, vi, beforeEach } from "vitest";
import { act, renderHook, waitFor } from "@testing-library/react";

vi.mock("@/lib/api/sleepJobs", () => ({
  listLaneDecisions: vi.fn(),
  listLaneQuestions: vi.fn(),
}));

import { listLaneDecisions, type LaneDecision } from "@/lib/api/sleepJobs";
import { useLaneLists, useSleepList } from "./useSleepJobLists";

/** A fetcher whose calls resolve or fail when the test says so. */
function deferredFetcher() {
  const calls: {
    resolve: (v: string[]) => void;
    reject: (e: unknown) => void;
  }[] = [];
  const fetcher = vi.fn(
    () =>
      new Promise<string[]>((resolve, reject) => {
        calls.push({ resolve, reject });
      }),
  );
  return { fetcher, calls };
}

describe("useSleepList", () => {
  it("reads on mount and again on reload", async () => {
    const { fetcher, calls } = deferredFetcher();
    const { result } = renderHook(() => useSleepList(fetcher, "k1"));
    expect(result.current.loading).toBe(true);
    await act(async () => calls[0].resolve(["a"]));
    expect(result.current.data).toEqual(["a"]);
    expect(result.current.loading).toBe(false);

    let done: Promise<void> = Promise.resolve();
    act(() => {
      done = result.current.reload();
    });
    expect(result.current.loading).toBe(true);
    await act(async () => {
      calls[1].resolve(["b"]);
      await done;
    });
    expect(fetcher).toHaveBeenCalledTimes(2);
    expect(result.current.data).toEqual(["b"]);
  });

  it("reads again when the reload key changes", async () => {
    const { fetcher, calls } = deferredFetcher();
    const { result, rerender } = renderHook(
      ({ k }) => useSleepList(fetcher, k),
      { initialProps: { k: "k1" } },
    );
    await act(async () => calls[0].resolve(["a"]));
    rerender({ k: "k2" });
    await waitFor(() => expect(fetcher).toHaveBeenCalledTimes(2));
    await act(async () => calls[1].resolve(["b"]));
    expect(result.current.data).toEqual(["b"]);
  });

  it("drops a response a newer read superseded", async () => {
    const { fetcher, calls } = deferredFetcher();
    const { result } = renderHook(() => useSleepList(fetcher, "k1"));
    await act(async () => calls[0].resolve(["first"]));

    let older: Promise<void> = Promise.resolve();
    let newer: Promise<void> = Promise.resolve();
    act(() => {
      older = result.current.reload();
    });
    act(() => {
      newer = result.current.reload();
    });
    // The newer read lands first, then the older one answers late.
    await act(async () => {
      calls[2].resolve(["fresh"]);
      await newer;
    });
    expect(result.current.data).toEqual(["fresh"]);
    await act(async () => {
      calls[1].resolve(["stale"]);
      await older;
    });
    expect(result.current.data).toEqual(["fresh"]);
  });

  it("drops a late failure of a superseded read", async () => {
    const { fetcher, calls } = deferredFetcher();
    const { result } = renderHook(() => useSleepList(fetcher, "k1"));
    await act(async () => calls[0].resolve(["first"]));

    let older: Promise<void> = Promise.resolve();
    act(() => {
      older = result.current.reload();
    });
    act(() => {
      void result.current.reload();
    });
    await act(async () => calls[2].resolve(["fresh"]));
    await act(async () => {
      calls[1].reject(new Error("late"));
      await older;
    });
    expect(result.current.data).toEqual(["fresh"]);
    expect(result.current.error).toBeNull();
  });

  it("a failed read keeps the last list and reports the error", async () => {
    const { fetcher, calls } = deferredFetcher();
    const { result } = renderHook(() => useSleepList(fetcher, "k1"));
    await act(async () => calls[0].resolve(["a"]));
    const error = new Error("Over capacity");
    await act(async () => {
      const done = result.current.reload();
      calls[1].reject(error);
      await done;
    });
    expect(result.current.data).toEqual(["a"]);
    expect(result.current.error).toBe(error);
    expect(result.current.loading).toBe(false);
  });

  it("reads nothing without a fetcher", async () => {
    const { result } = renderHook(() => useSleepList<string[]>(null, "k1"));
    expect(result.current.loading).toBe(false);
    await act(async () => result.current.reload());
    expect(result.current.data).toBeNull();
  });
});

describe("useLaneLists", () => {
  const mockList = vi.mocked(listLaneDecisions);
  const rowOf = (state: string) =>
    ({
      decision_id: `d-${state}`,
      memory_id: `m-${state}`,
      state,
    }) as unknown as LaneDecision;

  beforeEach(() => mockList.mockReset());

  it("reads the picked, confirmed and asked rows, and which are cut", async () => {
    mockList.mockImplementation(async (_ctx, options) => ({
      decisions: [rowOf(options?.state ?? "")],
      next_cursor: options?.state === "confirmed" ? "c2" : null,
    }));
    const { result } = renderHook(() => useLaneLists("ctx-1", true, "k1"));
    await waitFor(() => expect(result.current.data).not.toBeNull());
    for (const state of ["picked", "confirmed", "asked"])
      expect(mockList).toHaveBeenCalledWith("ctx-1", { state, limit: 200 });
    expect(result.current.data).toEqual({
      picked: [rowOf("picked")],
      confirmed: [rowOf("confirmed")],
      asked: [rowOf("asked")],
      more: { picked: false, confirmed: true, asked: false },
    });
  });

  it("reads nothing while disabled", async () => {
    renderHook(() => useLaneLists("ctx-1", false, "k1"));
    await act(async () => {});
    expect(mockList).not.toHaveBeenCalled();
  });
});
