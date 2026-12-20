/**
 * Tests for UsageStats (Issue #571).
 *
 * Covers the gate1 scope:
 *   - Sleep-enabled contexts card is rendered iff usage.sleep_contexts !== null
 *   - Progress value clamps at 100% when used / limit > 1 (visible via the
 *     rendered progress aria-valuenow, since used/limit text is also shown
 *     verbatim and the clamping is a separate calculation)
 *   - "sleepContextsWithAddon" text only shown when limit > 0 && addon > 0;
 *     "sleepContextsTier" otherwise (defense-in-depth gate from #560 loop 8)
 *   - Memory / API Calls Today / API Calls This Week cards render numbers
 *   - Loading state, error state
 *
 * Recharts ResponsiveContainer needs DOM dimensions to render. Happy-dom
 * reports zero-sized parents, which would normally suppress chart children
 * silently. We mock the recharts surface to a pass-through so the trend
 * card itself renders (and its chart container is testable as a presence
 * check), without depending on layout.
 */

import { act, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { UsageStats } from "./UsageStats";
import { loadUsageCurrent, resetUsageCurrentStore } from "@/lib/usageCurrentStore";
import type {
  PlanLimits,
  CurrentUsage,
  UsageCurrentResponse,
} from "@/lib/api/usage";

// ---------- Mocks ------------------------------------------------------------

// UsageStats calls useRouter() for the upsell CTA (#1139); happy-dom has no
// app router mounted, so the hook must be mocked or every render throws.
vi.mock("next/navigation", () => ({
  useRouter: () => ({ push: vi.fn() }),
}));

const mockGetWorkspaceUsageCurrent = vi.fn();
const mockGetWorkspaceUsageHistory = vi.fn();
const mockGetWorkspaceUsageBreakdown = vi.fn();
vi.mock("@/lib/api/workspaces", () => ({
  getWorkspaceUsageCurrent: (...a: unknown[]) =>
    mockGetWorkspaceUsageCurrent(...a),
  getWorkspaceUsageHistory: (...a: unknown[]) =>
    mockGetWorkspaceUsageHistory(...a),
  getWorkspaceUsageBreakdown: (...a: unknown[]) =>
    mockGetWorkspaceUsageBreakdown(...a),
  postDailyLimitReset: vi.fn(),
}));

// Translator returns the key plus the `addon` var and the `count`/`limit`
// pair that this test file asserts on. Other interpolations fall through
// to the bare key — the tests query by stable key text rather than
// rendered numbers, so the `percent` branch is never exercised.
const stableT = (key: string, vars?: Record<string, unknown>) => {
  if (vars && "addon" in vars) return `${key}:+${vars.addon}`;
  if (vars && "count" in vars && "limit" in vars)
    return `${key}:${vars.count}/${vars.limit}`;
  return key;
};
vi.mock("next-intl", () => ({
  useTranslations: (_ns: string) => stableT,
  useLocale: () => "en",
}));

vi.mock("@/contexts/MemoryContextContext", () => ({
  useMemoryContext: () => ({ contextId: "ctx-1" }),
}));

vi.mock("@/hooks/useSystemFeatures", () => ({
  useSystemFeatures: () => ({ plan_page: true }),
}));

const mockUseWorkspace = vi.fn();
vi.mock("@/contexts/WorkspaceContext", () => ({
  useWorkspace: () => mockUseWorkspace(),
}));

vi.mock("@/contexts/AuthContext", () => ({
  useAuth: () => ({ user: { id: "user-1", timezone: "UTC" } }),
}));

// QuotaWarning renders its own conditional UI based on quota; stub it out
// so the unit under test is the rest of UsageStats, not the warning banner.
vi.mock("@/components/common/QuotaWarning", () => ({
  QuotaWarning: () => null,
}));

// Recharts pass-through. ResponsiveContainer would otherwise depend on layout
// dimensions that happy-dom can't compute.
vi.mock("recharts", () => {
  const PassThrough = ({ children }: { children?: React.ReactNode }) => (
    <div data-testid="recharts-stub">{children}</div>
  );
  const Empty = () => null;
  return {
    LineChart: PassThrough,
    Line: Empty,
    ResponsiveContainer: PassThrough,
    Tooltip: Empty,
    XAxis: Empty,
    YAxis: Empty,
    CartesianGrid: Empty,
  };
});

// ---------- Helpers ----------------------------------------------------------

function makePlan(overrides: Partial<PlanLimits> = {}): PlanLimits {
  return {
    plan_name: "free",
    memory_limit: 1000,
    daily_total_limit: 100,
    weekly_total_limit: 500,
    mcp_calls_per_day: 50,
    mcp_calls_per_week: 250,
    rest_calls_per_day: 40,
    rest_calls_per_week: 200,
    public_calls_per_day: 10,
    public_calls_per_week: 50,
    memories_per_day: 50, // Issue #1549
    ...overrides,
  };
}

function makeUsage(overrides: Partial<CurrentUsage> = {}): CurrentUsage {
  return {
    memory_count: 42,
    memories_created_today: 12, // Issue #1549
    api_calls_today: 17,
    api_calls_this_week: 89,
    mcp_calls_today: 7,
    mcp_calls_this_week: 30,
    rest_calls_today: 8,
    rest_calls_this_week: 40,
    public_calls_today: 2,
    public_calls_this_week: 19,
    sleep_contexts: null,
    // Distinct from common sleep_contexts test ratios so getByText
    // matchers on "1 / 3" or "5 / 2" don't accidentally hit the
    // workspaces card too.
    workspaces: { used: 4, limit: 8, remaining: 4 },
    ...overrides,
  };
}

function makeCurrentResponse(
  overrides: Partial<UsageCurrentResponse> = {},
): UsageCurrentResponse {
  return {
    plan: makePlan(),
    usage: makeUsage(),
    memory_usage: {
      current: 42,
      limit: 1000,
      percentage: 4.2,
      is_warning: false,
      is_critical: false,
      is_exceeded: false,
    },
    daily_api_usage: {
      current: 17,
      limit: 100,
      percentage: 17,
      is_warning: false,
      is_critical: false,
      is_exceeded: false,
    },
    weekly_api_usage: {
      current: 89,
      limit: 500,
      percentage: 17.8,
      is_warning: false,
      is_critical: false,
      is_exceeded: false,
    },
    memories_today_usage: {
      current: 12,
      limit: 50,
      percentage: 24,
      is_warning: false,
      is_critical: false,
      is_exceeded: false,
    },
    ...overrides,
  };
}

const HISTORY_OK = {
  daily_stats: [{ date: "2026-05-10", count: 5 }],
  total_requests: 5,
  period_start: "2026-05-10T00:00:00Z",
  period_end: "2026-05-17T00:00:00Z",
};

const BREAKDOWN_OK = {
  by_endpoint: [
    { endpoint: "/api/v1/memory/recall", count: 30, percentage: 60 },
    { endpoint: "/api/v1/memory/remember", count: 20, percentage: 40 },
  ],
  total_requests: 50,
  period_days: 30,
};

beforeEach(() => {
  vi.clearAllMocks();
  resetUsageCurrentStore();
  mockUseWorkspace.mockReturnValue({ currentWorkspaceId: "ws-1" });
  // History/Breakdown are stable across all tests in this file — only
  // the current-usage shape varies per case.
  mockGetWorkspaceUsageHistory.mockResolvedValue(HISTORY_OK);
  mockGetWorkspaceUsageBreakdown.mockResolvedValue(BREAKDOWN_OK);
});

// ---------- Sleep-enabled contexts card -------------------------------------

describe("UsageStats — sleep-enabled contexts card", () => {
  it("does NOT render the sleep_contexts card when usage.sleep_contexts is null", async () => {
    mockGetWorkspaceUsageCurrent.mockResolvedValue(
      makeCurrentResponse({ usage: makeUsage({ sleep_contexts: null }) }),
    );
    render(<UsageStats />);

    // Wait for the dashboard body to land (memories card is always present).
    await screen.findByText("memories");
    expect(screen.queryByText("sleepEnabledContexts")).not.toBeInTheDocument();
  });

  it("renders the sleep_contexts card when sleep_contexts has values", async () => {
    mockGetWorkspaceUsageCurrent.mockResolvedValue(
      makeCurrentResponse({
        usage: makeUsage({
          sleep_contexts: { used: 1, limit: 3, addon_bonus: 0, remaining: 2 },
        }),
      }),
    );
    render(<UsageStats />);

    await screen.findByText("sleepEnabledContexts");
    // "1 / 3" rendered. Use a function matcher because the text spans
    // multiple spans (number, slash, number).
    expect(
      screen.getByText((_content, node) => node?.textContent === "1 / 3"),
    ).toBeInTheDocument();
  });

  it("clamps the progress value at 100% when used / limit > 1", async () => {
    mockGetWorkspaceUsageCurrent.mockResolvedValue(
      makeCurrentResponse({
        usage: makeUsage({
          sleep_contexts: { used: 5, limit: 2, addon_bonus: 0, remaining: 0 },
        }),
      }),
    );
    render(<UsageStats />);

    // The local shadcn Progress (src/components/ui/progress.tsx) renders
    // the percentage as `transform: translateX(-${100-pct}%)` on an
    // inner div with bg-primary — there is no role="progressbar".
    // Without the clamp, used=5/limit=2 would compute 250%, leaving the
    // residual at -150 (an off-screen positive translate). The clamp
    // must drive the residual to 0 regardless of sign convention.
    const title = await screen.findByText("sleepEnabledContexts");
    const card = title.closest("div.rounded-xl");
    const indicator = card?.querySelector<HTMLElement>(
      "[class*='bg-primary']",
    );
    expect(indicator).toBeTruthy();
    const match = indicator!.style.transform.match(
      /translateX\((-?\d+(?:\.\d+)?)%\)/,
    );
    expect(match).not.toBeNull();
    // Math.abs normalizes the `Object.is(-0, +0) === false` quirk —
    // the assertion is that the clamp drove the residual to zero,
    // regardless of which sign convention the transform emits.
    expect(Math.abs(Number(match![1]))).toBe(0);
  });

  it("shows sleepContextsWithAddon ONLY when limit > 0 AND addon_bonus > 0", async () => {
    mockGetWorkspaceUsageCurrent.mockResolvedValue(
      makeCurrentResponse({
        usage: makeUsage({
          sleep_contexts: { used: 1, limit: 5, addon_bonus: 2, remaining: 4 },
        }),
      }),
    );
    render(<UsageStats />);

    await screen.findByText("sleepContextsWithAddon:+2");
    expect(screen.queryByText("sleepContextsTier")).not.toBeInTheDocument();
  });

  it("shows sleepContextsTier when limit > 0 but addon_bonus === 0", async () => {
    mockGetWorkspaceUsageCurrent.mockResolvedValue(
      makeCurrentResponse({
        usage: makeUsage({
          sleep_contexts: { used: 1, limit: 5, addon_bonus: 0, remaining: 4 },
        }),
      }),
    );
    render(<UsageStats />);

    await screen.findByText("sleepContextsTier");
    expect(
      screen.queryByText(/sleepContextsWithAddon/),
    ).not.toBeInTheDocument();
  });

  it("shows sleepContextsTier (NOT the addon text) when limit === 0 even if addon_bonus > 0", async () => {
    // Defense-in-depth gate from #560 loop 8: backend normalizes
    // addon_bonus to 0 for zero-base tiers, but the explicit
    // `limit > 0` guard means the card still falls back to the tier
    // text even if a future regression leaks a non-zero addon.
    mockGetWorkspaceUsageCurrent.mockResolvedValue(
      makeCurrentResponse({
        usage: makeUsage({
          sleep_contexts: { used: 0, limit: 0, addon_bonus: 2, remaining: 0 },
        }),
      }),
    );
    render(<UsageStats />);

    await screen.findByText("sleepContextsTier");
    expect(
      screen.queryByText(/sleepContextsWithAddon/),
    ).not.toBeInTheDocument();
  });
});

// ---------- Memory / API Today / API This Week cards ------------------------

describe("UsageStats — primary usage cards", () => {
  it("renders Memory / API Today / API This Week cards with the right numbers", async () => {
    mockGetWorkspaceUsageCurrent.mockResolvedValue(makeCurrentResponse());
    render(<UsageStats />);

    // Card titles
    await screen.findByText("memories");
    expect(screen.getByText("apiCallsToday")).toBeInTheDocument();
    expect(screen.getByText("apiCallsThisWeek")).toBeInTheDocument();

    // The values render as separate spans split by "/". Use textContent
    // matchers so we assert the combined "42 / 1000" form.
    expect(
      screen.getByText((_c, node) => node?.textContent === "42 / 1000"),
    ).toBeInTheDocument();
    expect(
      screen.getByText((_c, node) => node?.textContent === "17 / 100"),
    ).toBeInTheDocument();
    expect(
      screen.getByText((_c, node) => node?.textContent === "89 / 500"),
    ).toBeInTheDocument();
  });
});

// ---------- Header plan label (#1646 X1) --------------------------------------

describe("UsageStats — header plan label", () => {
  afterEach(() => {
    vi.unstubAllEnvs();
  });

  it("renders a canonical tier through the plan-label resolution, not upper-cased", async () => {
    vi.stubEnv("NEXT_PUBLIC_PLAN_PRO_DISPLAY_NAME", "Team");
    mockGetWorkspaceUsageCurrent.mockResolvedValue(
      makeCurrentResponse({ plan: makePlan({ plan_name: "pro" }) }),
    );
    render(<UsageStats />);

    const heading = await screen.findByRole("heading", {
      level: 2,
      name: /^usage/,
    });
    expect(heading).toHaveTextContent(/^usage - Team plan$/);
    expect(heading).not.toHaveTextContent("PRO");
  });

  it("renders an operator-defined tier name verbatim", async () => {
    mockGetWorkspaceUsageCurrent.mockResolvedValue(
      makeCurrentResponse({ plan: makePlan({ plan_name: "enterprise" }) }),
    );
    render(<UsageStats />);

    const heading = await screen.findByRole("heading", {
      level: 2,
      name: /^usage/,
    });
    expect(heading).toHaveTextContent(/^usage - enterprise plan$/);
  });
});

// ---------- Memories created today (#1549) -----------------------------------

describe("UsageStats — memories created today line", () => {
  it("renders 'created today' under the Memories card when the payload carries it", async () => {
    mockGetWorkspaceUsageCurrent.mockResolvedValue(makeCurrentResponse());
    render(<UsageStats />);

    await screen.findByText("memories");
    // stableT echoes count/limit so the numbers are asserted, not just the key.
    expect(screen.getByText("memoriesCreatedToday:12/50")).toBeInTheDocument();
  });

  it("does NOT render the line when the backend predates the field", async () => {
    // Rolling deploy: an older API omits both fields entirely.
    const plan = makePlan();
    delete (plan as Partial<PlanLimits>).memories_per_day;
    const usage = makeUsage();
    delete (usage as Partial<CurrentUsage>).memories_created_today;
    mockGetWorkspaceUsageCurrent.mockResolvedValue(
      makeCurrentResponse({ plan, usage, memories_today_usage: undefined }),
    );
    render(<UsageStats />);

    await screen.findByText("memories");
    expect(screen.queryByText(/memoriesCreatedToday/)).not.toBeInTheDocument();
  });

  it("does NOT render the line when the daily limit is 0 (zero-floor tier)", async () => {
    mockGetWorkspaceUsageCurrent.mockResolvedValue(
      makeCurrentResponse({ plan: makePlan({ memories_per_day: 0 }) }),
    );
    render(<UsageStats />);

    await screen.findByText("memories");
    expect(screen.queryByText(/memoriesCreatedToday/)).not.toBeInTheDocument();
  });
});

// ---------- Daily limit resets (#3260) ---------------------------------------

describe("UsageStats — daily limit resets", () => {
  it("renders the resets card when the payload carries daily_limit_resets", async () => {
    mockGetWorkspaceUsageCurrent.mockResolvedValue(
      makeCurrentResponse({
        daily_limit_resets: {
          resets_left: 2,
          resets_total: 3,
          amount: 20,
          expires_at: "2026-09-25T12:00:00Z",
          extra_today: 0,
          can_use: false,
        },
      }),
    );
    render(<UsageStats />);

    await screen.findByText("memories");
    expect(screen.getByTestId("daily-limit-resets")).toBeInTheDocument();
  });

  it("tells the card when the workspace is at its total memory limit", async () => {
    mockUseWorkspace.mockReturnValue({
      currentWorkspaceId: "ws-1",
      currentWorkspace: { id: "ws-1", current_user_role: "owner" },
    });
    mockGetWorkspaceUsageCurrent.mockResolvedValue(
      makeCurrentResponse({
        plan: makePlan({ memory_limit: 42 }),
        usage: makeUsage({ memory_count: 42 }),
        daily_limit_resets: {
          resets_left: 2,
          resets_total: 3,
          amount: 20,
          expires_at: "2026-09-25T12:00:00Z",
          extra_today: 0,
          can_use: false,
        },
      }),
    );
    render(<UsageStats />);

    await screen.findByTestId("daily-limit-resets");
    expect(screen.getByText(/memoryLimitReached/)).toBeInTheDocument();
  });

  it("shows a newer shared answer (a use from the sidebar) without reloading", async () => {
    const daily = {
      resets_left: 3,
      resets_total: 3,
      amount: 20,
      expires_at: "2026-09-25T12:00:00Z",
      extra_today: 0,
      can_use: true,
    };
    mockGetWorkspaceUsageCurrent.mockResolvedValueOnce(
      makeCurrentResponse({ daily_limit_resets: daily }),
    );
    render(<UsageStats />);
    await screen.findByTestId("daily-limit-resets");
    expect(screen.getAllByText("left")).toBeTruthy();

    mockGetWorkspaceUsageCurrent.mockResolvedValueOnce(
      makeCurrentResponse({
        daily_limit_resets: { ...daily, resets_left: 2, can_use: false, extra_today: 20 },
      }),
    );
    await act(async () => {
      await loadUsageCurrent("ws-1", { force: true });
    });
    expect(screen.getByText(/^extraToday/)).toBeInTheDocument();
    expect(mockGetWorkspaceUsageCurrent).toHaveBeenCalledTimes(2);
  });

  it("hands the parent the new meters when a newer shared answer lands", async () => {
    const meter = (used: number, limit: number) => ({
      id: "memories_per_day",
      used,
      limit,
      bonus: 0,
      unit: "count" as const,
      scope: "workspace" as const,
      period: "day" as const,
    });
    const onQuotasLoaded = vi.fn();
    mockGetWorkspaceUsageCurrent.mockResolvedValueOnce(
      makeCurrentResponse({ quota_usage: [meter(20, 20)] }),
    );
    render(<UsageStats onQuotasLoaded={onQuotasLoaded} />);
    await waitFor(() => expect(onQuotasLoaded).toHaveBeenCalled());
    expect(onQuotasLoaded).toHaveBeenCalledTimes(1);
    expect(onQuotasLoaded).toHaveBeenLastCalledWith("ws-1", [meter(20, 20)]);

    // A reset used from the sidebar refreshes the shared read only.
    mockGetWorkspaceUsageCurrent.mockResolvedValueOnce(
      makeCurrentResponse({ quota_usage: [meter(20, 40)] }),
    );
    await act(async () => {
      await loadUsageCurrent("ws-1", { force: true });
    });
    expect(onQuotasLoaded).toHaveBeenCalledTimes(2);
    expect(onQuotasLoaded).toHaveBeenLastCalledWith("ws-1", [meter(20, 40)]);
  });

  it("renders no resets card when the key is absent (feature off)", async () => {
    mockGetWorkspaceUsageCurrent.mockResolvedValue(makeCurrentResponse());
    render(<UsageStats />);

    await screen.findByText("memories");
    expect(screen.queryByTestId("daily-limit-resets")).not.toBeInTheDocument();
  });
});

// ---------- Loading and error states ----------------------------------------

describe("UsageStats — loading and error states", () => {
  it("renders loading skeletons while the first fetch is in flight", async () => {
    // Hold the current-usage fetch with a deferred promise so the loading
    // branch is observable, then resolve before the test exits — leaving an
    // unresolved `new Promise(() => {})` would retain worker references and
    // contribute to vmForks teardown timeouts (memory `1961cb46`).
    let resolveCurrent: (v: UsageCurrentResponse) => void = () => {};
    mockGetWorkspaceUsageCurrent.mockReturnValueOnce(
      new Promise<UsageCurrentResponse>((r) => {
        resolveCurrent = r;
      }),
    );

    render(<UsageStats />);

    // Dashboard cards must NOT have rendered while the fetch is in flight.
    expect(screen.queryByText("memories")).not.toBeInTheDocument();
    expect(screen.queryByText("apiCallsToday")).not.toBeInTheDocument();
    // Skeleton block present (component uses animate-pulse).
    expect(document.querySelector("[class*='animate-pulse']")).not.toBeNull();

    // Flush so the worker can clean up.
    resolveCurrent(makeCurrentResponse());
    await screen.findByText("memories");
  });

  it("renders the error Alert when the current-usage fetch rejects", async () => {
    mockGetWorkspaceUsageCurrent.mockRejectedValue(new Error("boom"));
    render(<UsageStats />);

    // Error message from the rejected promise lands in the Alert body.
    // The component prefers err.message over the fallback "failedToLoad" key.
    await screen.findByText("boom");
    // Dashboard cards must not render after error.
    expect(screen.queryByText("memories")).not.toBeInTheDocument();
  });

  it("refuses an answer for another workspace (switched in another tab) with the plain fallback", async () => {
    mockGetWorkspaceUsageCurrent.mockResolvedValue({
      ...makeCurrentResponse(),
      workspace_id: "ws-2",
    });
    render(<UsageStats />);

    await screen.findByText("failedToLoad");
    expect(screen.queryByText("memories")).not.toBeInTheDocument();
  });
});
