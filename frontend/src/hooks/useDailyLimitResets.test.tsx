/**
 * useDailyLimitResets + the shared usage read (#3260).
 *
 * The sidebar card and the usage tab read one `/workspace/usage/current`
 * answer: the hook joins a read already in flight (the capacity banner's),
 * asks nothing once an answer is there, re-reads on focus only while the
 * workspace has resets (a focus within a minute of the last answer schedules
 * that read for when the minute is over), and a use from either card updates
 * both.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  act,
  cleanup,
  fireEvent,
  render,
  renderHook,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import type { DailyLimitResets, UsageCurrentResponse } from "@/lib/api/usage";

vi.mock("next-intl", () => ({
  useTranslations: () => (k: string, values?: Record<string, unknown>) =>
    values
      ? `${k}(${Object.entries(values)
          .map(([name, v]) => `${name}=${String(v)}`)
          .join(",")})`
      : k,
  useLocale: () => "en",
}));
vi.mock("@/hooks/use-toast", () => ({ useToast: () => ({ toast: vi.fn() }) }));
vi.mock("@/contexts/AuthContext", () => ({
  useAuth: () => ({ user: { timezone: "UTC" } }),
}));
vi.mock("@/contexts/WorkspaceContext", () => ({
  useWorkspace: () => ({
    currentWorkspaceId: "ws-1",
    currentWorkspace: { id: "ws-1", current_user_role: "owner" },
    loading: false,
  }),
}));
vi.mock("@/hooks/useSystemFeatures", () => ({
  useSystemFeatures: () => ({ plan_page: true }),
}));
const mockGetUsage = vi.fn();
const mockPost = vi.fn();
vi.mock("@/lib/api/workspaces", () => ({
  getWorkspaceUsageCurrent: (...a: unknown[]) => mockGetUsage(...a),
  postDailyLimitReset: (...a: unknown[]) => mockPost(...a),
}));

import {
  FOCUS_REFRESH_MIN_MS,
  useDailyLimitResets,
} from "./useDailyLimitResets";
import {
  loadUsageCurrent,
  resetUsageCurrentStore,
} from "@/lib/usageCurrentStore";
import { DailyLimitResetCard } from "@/components/dashboard/DailyLimitResetCard";
import { DailyLimitResetSidebarCard } from "@/components/dashboard/DailyLimitResetSidebarCard";
import { useDailyLimitResetAction } from "@/components/dashboard/DailyLimitResetDialog";

function resets(overrides: Partial<DailyLimitResets> = {}): DailyLimitResets {
  return {
    resets_left: 3,
    resets_total: 3,
    amount: 20,
    expires_at: "2026-09-25T12:00:00Z",
    extra_today: 0,
    can_use: true,
    ...overrides,
  };
}

function usage(
  daily?: DailyLimitResets,
  memoryCount = 10,
): UsageCurrentResponse {
  return {
    plan: { memory_limit: 100 },
    usage: {
      memory_count: memoryCount,
      workspaces: { used: 1, limit: 1, remaining: 0 },
    },
    daily_limit_resets: daily,
  } as unknown as UsageCurrentResponse;
}

beforeEach(() => {
  resetUsageCurrentStore();
  mockGetUsage.mockReset();
  mockPost.mockReset();
});
afterEach(() => {
  cleanup();
  vi.useRealTimers();
});

describe("useDailyLimitResets — requests", () => {
  it("joins the read already in flight instead of asking again", async () => {
    mockGetUsage.mockResolvedValue(usage(resets()));
    const banner = loadUsageCurrent("ws-1");
    const { result } = renderHook(() => useDailyLimitResets());
    await act(async () => {
      await banner;
    });
    expect(result.current.resets?.resets_left).toBe(3);
    expect(mockGetUsage).toHaveBeenCalledTimes(1);
  });

  it("asks nothing when an answer is already there", async () => {
    mockGetUsage.mockResolvedValue(usage(resets()));
    await loadUsageCurrent("ws-1");
    const { result } = renderHook(() => useDailyLimitResets());
    expect(result.current.resets?.resets_left).toBe(3);
    expect(mockGetUsage).toHaveBeenCalledTimes(1);
  });

  it("reads once on mount when nobody else has", async () => {
    mockGetUsage.mockResolvedValue(usage(resets()));
    const { result } = renderHook(() => useDailyLimitResets());
    expect(result.current.resets).toBeNull();
    await waitFor(() => expect(result.current.resets).not.toBeNull());
    expect(mockGetUsage).toHaveBeenCalledTimes(1);
  });

  it("is null without resets and makes no request on focus then", async () => {
    mockGetUsage.mockResolvedValue(usage(undefined));
    await loadUsageCurrent("ws-1");
    const { result } = renderHook(() => useDailyLimitResets());
    expect(result.current.resets).toBeNull();
    vi.useFakeTimers({ toFake: ["Date"] });
    vi.setSystemTime(Date.now() + FOCUS_REFRESH_MIN_MS * 2);
    act(() => {
      window.dispatchEvent(new Event("focus"));
    });
    expect(mockGetUsage).toHaveBeenCalledTimes(1);
  });

  it("re-reads on focus while the workspace has resets, at most once a minute", async () => {
    mockGetUsage.mockResolvedValue(usage(resets()));
    await loadUsageCurrent("ws-1");
    renderHook(() => useDailyLimitResets());
    act(() => {
      window.dispatchEvent(new Event("focus"));
    });
    expect(mockGetUsage).toHaveBeenCalledTimes(1);
    vi.useFakeTimers({ toFake: ["Date"] });
    vi.setSystemTime(Date.now() + FOCUS_REFRESH_MIN_MS + 1);
    await act(async () => {
      window.dispatchEvent(new Event("focus"));
      window.dispatchEvent(new Event("focus"));
    });
    expect(mockGetUsage).toHaveBeenCalledTimes(2);
  });

  it("a focus within the minute schedules one read for when the answer turns a minute old", async () => {
    vi.useFakeTimers();
    mockGetUsage.mockResolvedValue(usage(resets()));
    await loadUsageCurrent("ws-1");
    renderHook(() => useDailyLimitResets());
    await act(async () => {
      vi.advanceTimersByTime(20_000);
      window.dispatchEvent(new Event("focus"));
      // A second focus does not add a second timer.
      window.dispatchEvent(new Event("focus"));
    });
    expect(mockGetUsage).toHaveBeenCalledTimes(1);
    await act(async () => {
      vi.advanceTimersByTime(FOCUS_REFRESH_MIN_MS - 20_000 - 1);
    });
    expect(mockGetUsage).toHaveBeenCalledTimes(1);
    await act(async () => {
      vi.advanceTimersByTime(2);
    });
    expect(mockGetUsage).toHaveBeenCalledTimes(2);
    // One read per focus, no polling.
    await act(async () => {
      vi.advanceTimersByTime(FOCUS_REFRESH_MIN_MS * 5);
    });
    expect(mockGetUsage).toHaveBeenCalledTimes(2);
  });

  it("a blur cancels the scheduled read", async () => {
    vi.useFakeTimers();
    mockGetUsage.mockResolvedValue(usage(resets()));
    await loadUsageCurrent("ws-1");
    renderHook(() => useDailyLimitResets());
    await act(async () => {
      window.dispatchEvent(new Event("focus"));
      window.dispatchEvent(new Event("blur"));
      vi.advanceTimersByTime(FOCUS_REFRESH_MIN_MS * 2);
    });
    expect(mockGetUsage).toHaveBeenCalledTimes(1);
  });

  it("reports the total memory limit from the same answer", async () => {
    mockGetUsage.mockResolvedValue(usage(resets({ can_use: false }), 100));
    await loadUsageCurrent("ws-1");
    const { result } = renderHook(() => useDailyLimitResets());
    expect(result.current.atMemoryLimit).toBe(true);
    expect(result.current.ownedWorkspaces).toBe(1);
  });

  it("lets only the newest read publish", async () => {
    let finishOld!: (v: UsageCurrentResponse) => void;
    mockGetUsage.mockReturnValueOnce(
      new Promise((r) => {
        finishOld = r;
      }),
    );
    mockGetUsage.mockResolvedValueOnce(usage(resets({ resets_left: 1 })));
    const old = loadUsageCurrent("ws-1");
    await loadUsageCurrent("ws-1", { force: true });
    finishOld(usage(resets({ resets_left: 3 })));
    await old;
    const { result } = renderHook(() => useDailyLimitResets());
    expect(result.current.resets?.resets_left).toBe(1);
  });
});

// The sidebar wiring (Sidebar.tsx) next to the usage tab card.
function Both() {
  const daily = useDailyLimitResets();
  const action = useDailyLimitResetAction(daily.resets, daily.refresh);
  return (
    <>
      <DailyLimitResetSidebarCard
        resets={daily.resets}
        atMemoryLimit={daily.atMemoryLimit}
        canManage={action.canManage}
        busy={action.busy}
        onUse={action.requestUse}
        canOpenUsage
      />
      {action.dialog}
      {daily.resets && (
        <DailyLimitResetCard resets={daily.resets} onUsed={daily.refresh} />
      )}
    </>
  );
}

describe("one confirmation, one call, both cards refreshed", () => {
  const sidebar = () => screen.getByTestId("daily-limit-resets-sidebar");
  const usageCard = () => screen.getByTestId("daily-limit-resets");
  const used = {
    resets_left: 2,
    resets_total: 3,
    amount: 20,
    expires_at: "2026-09-25T12:00:00Z",
    memories_per_day: 70,
    memories_created_today: 50,
  };

  it.each([
    [
      "the sidebar",
      () => within(sidebar()).getByRole("button", { name: "useButton" }),
    ],
    [
      "the usage tab",
      () => within(usageCard()).getByRole("button", { name: "useButton" }),
    ],
  ])("a use from %s updates both", async (_where, button) => {
    mockGetUsage.mockResolvedValueOnce(usage(resets()));
    mockGetUsage.mockResolvedValueOnce(
      usage(resets({ resets_left: 2, can_use: false, extra_today: 20 })),
    );
    mockPost.mockResolvedValue(used);
    render(<Both />);
    await screen.findByTestId("daily-limit-resets-sidebar");
    expect(within(usageCard()).getByText("left(left=3,total=3)")).toBeTruthy();

    fireEvent.click(button());
    expect(
      screen.getByText("confirmDescription(amount=20,left=2)"),
    ).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "confirmAction" }));

    await waitFor(() =>
      expect(
        within(usageCard()).getByText("left(left=2,total=3)"),
      ).toBeTruthy(),
    );
    expect(within(sidebar()).getByText(/^sidebarLeft\(left=2,/)).toBeTruthy();
    expect(mockPost).toHaveBeenCalledTimes(1);
    expect(mockPost).toHaveBeenCalledWith("ws-1");
    expect(mockGetUsage).toHaveBeenCalledTimes(2);
  });
});
