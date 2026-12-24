/**
 * Tests for the Workspace > Plan page (#1141).
 *
 * Covers the currency/amount drift fix:
 *   - the page NEVER renders a hardcoded `$` price (pricePerMonth removed) —
 *     price/currency is owned by the payment service, not memory-cloud.
 *   - subscribed (paid tier) owners get the "review or change" button + a hint
 *     pointing at the billing portal for the real amount.
 *   - free (unsubscribed) owners keep the original "change plan" wording and
 *     see no billing-amount hint.
 *   - non-owners see the owner-only note and no billing button.
 *
 * #1646 D3: the ENABLE_PLAN_PAGE-off notice is the `plan_page` deployment
 * gate rendered by FeatureGateNotice (`gate.deployment.*` — the key-echo
 * translator shows the relative key), and it never carries a CTA.
 */

import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { describe, it, expect, vi, beforeEach } from "vitest";

import type { ApplicationReturnNoticeProps } from "@/components/plan/ApplicationReturnNotice";
import { ApiError } from "@/lib/api/base";
import { resetApplicationReturnFallback } from "@/lib/navigation/applicationReturn";

import WorkspacePlanPage from "./page";

// ---------- Mocks ------------------------------------------------------------

// Translator stub: surfaces the i18n key (plus interpolated price, if any) so
// the test can assert on key choice without depending on catalog wording.
const stableTranslator = (key: string, values?: Record<string, unknown>) =>
  values && "price" in values ? `${key}|${values.price}` : key;
vi.mock("next-intl", () => ({
  useTranslations: (_namespace: string) => stableTranslator,
  useLocale: () => "en",
}));
// FeatureGateNotice routes any CTA with the app router — there must be none.
const mockPush = vi.fn();
const mockReplace = vi.fn();
let mockSearchParams = new URLSearchParams();
vi.mock("next/navigation", () => ({
  useRouter: () => ({ push: mockPush, replace: mockReplace }),
  usePathname: () => "/workspace/settings/plan",
  useSearchParams: () => mockSearchParams,
}));
// #2950: the real notice (one test renders it) reads the signed-in user.
const OWNER_ID = "user-owner";
vi.mock("@/contexts/AuthContext", () => ({
  useAuth: () => ({
    user: { id: OWNER_ID, email: "owner@example.com", name: "Owner" },
    refetchUser: async () => undefined,
  }),
}));
// useFeatureGate subscribes to the shared tier matrix; plan_page has no
// matrix test, so it never waits on it. Mocked so jsdom never fetches.
vi.mock("@/hooks/usePlanFeatures", () => ({
  usePlanTierMatrix: () => null,
}));
vi.mock("@/i18n", () => ({ useLocale: () => ({ locale: "en" }) }));

let mockWorkspace: {
  id?: string;
  name?: string;
  owner_user_id?: string;
  current_user_role?: string;
  plan_name?: string;
} | null = null;
vi.mock("@/contexts/WorkspaceContext", () => ({
  useWorkspace: () => ({
    currentWorkspaceId: "ws-1",
    currentWorkspace: mockWorkspace,
    refreshWorkspaces: async () => undefined,
  }),
}));

const mockToast = vi.fn();
vi.mock("@/hooks/use-toast", () => ({
  useToast: () => ({ toast: mockToast }),
}));

const mockGetWorkspacePlan = vi.fn();
vi.mock("@/lib/api/workspaces", () => ({
  getWorkspacePlan: (...args: unknown[]) => mockGetWorkspacePlan(...args),
}));
const mockMintBillingHandoff = vi.fn();
vi.mock("@/lib/api/billing", () => ({
  mintBillingHandoff: (...args: unknown[]) => mockMintBillingHandoff(...args),
}));
vi.mock("@/lib/api/base", () => ({
  ApiError: class ApiError extends Error {
    status: number;
    constructor(init?: { message?: string; status?: number }) {
      super(init?.message);
      this.status = init?.status ?? 0;
    }
  },
}));
// Keep the real tier predicates (isPlanTier / isPaidTier); echo the tier as
// its label so assertions don't depend on S/M/L/XL vs env overrides.
vi.mock("@/lib/utils/planLabel", async () => ({
  ...(await vi.importActual<typeof import("@/lib/utils/planLabel")>(
    "@/lib/utils/planLabel",
  )),
  planLabelFromEnv: (tier: string) => tier,
}));
// The comparison matrix self-fetches and is covered by its own test; stub it
// here so this suite stays focused on the page's plan/billing concerns (#1138).
vi.mock("@/components/plan/PlanFeatureMatrix", () => ({
  PlanFeatureMatrix: () => null,
}));
// #2950: the notice has its own test; here only whether and how the page
// renders it. The stub keeps the props it was given; one test renders the
// real notice instead.
let mockNoticeProps: ApplicationReturnNoticeProps | null = null;
let mockRealNotice = false;
vi.mock("@/components/plan/ApplicationReturnNotice", async () => {
  const actual = await vi.importActual<
    typeof import("@/components/plan/ApplicationReturnNotice")
  >("@/components/plan/ApplicationReturnNotice");
  return {
    ApplicationReturnNotice: (props: ApplicationReturnNoticeProps) => {
      mockNoticeProps = props;
      if (mockRealNotice) return <actual.ApplicationReturnNotice {...props} />;
      return <div data-testid="application-return-notice" data-plan-label={props.planLabel} />;
    },
  };
});
// #1145: the page is gated behind the backend ENABLE_PLAN_PAGE flag. Default
// the mocked hook to enabled; flip per-test for the disabled-notice case.
let mockFeatures: Record<string, boolean> | null = { plan_page: true };
let mockReturnUrl: string | null = null;
vi.mock("@/hooks/useSystemFeatures", () => ({
  useSystemFeatures: () => mockFeatures,
  useSystemInfo: () => ({ kagura_public_return_url: mockReturnUrl }),
}));

const planInfo = (overrides: Record<string, unknown> = {}) => ({
  workspace_id: "ws-1",
  workspace_name: "WS",
  current_plan: "basic",
  plan_display_name: "Starter",
  usage: { memories: 0, contexts: 0 },
  quotas: {
    memory_limit: 1,
    max_contexts: 1,
    mcp_calls_per_day: 1,
    mcp_calls_per_week: 1,
    rest_calls_per_day: 1,
    public_calls_per_day: 1,
    max_resource_tokens: 3,
    max_quota_capacity: 30000,
  },
  can_upgrade: false,
  can_downgrade: false,
  ...overrides,
});

beforeEach(() => {
  vi.clearAllMocks();
  mockNoticeProps = null;
  mockRealNotice = false;
  mockReturnUrl = null;
  mockSearchParams = new URLSearchParams();
  window.sessionStorage.clear();
  resetApplicationReturnFallback();
  mockFeatures = { plan_page: true };
  mockGetWorkspacePlan.mockResolvedValue(planInfo());
});

// ---------- Tests ------------------------------------------------------------

describe("WorkspacePlanPage (#1141)", () => {
  it("renders a not-available notice when the Plan feature is disabled (#1145)", async () => {
    mockFeatures = { plan_page: false };
    mockWorkspace = { current_user_role: "owner", plan_name: "basic" };
    render(<WorkspacePlanPage />);
    expect(await screen.findByText("deployment.title")).toBeInTheDocument();
    expect(screen.queryByText("planPage.currentPlan")).toBeNull();
    // Disabled → the owner-only plan fetch must be skipped (no wasted call).
    expect(mockGetWorkspacePlan).not.toHaveBeenCalled();
  });

  it("never renders a price", async () => {
    mockWorkspace = { current_user_role: "owner", plan_name: "basic" };
    render(<WorkspacePlanPage />);
    await screen.findByText("planPage.currentPlan");
    // Prices live in the billing service (#1733): the plan payload has no
    // price field, and the page shows no currency amount of its own.
    expect(screen.queryByText(/planPage\.pricePerMonth/)).toBeNull();
    expect(document.body.textContent ?? "").not.toMatch(/[$¥]\s*\d/);
  });

  it("subscribed (paid) owner sees the review-or-change button + billing hint", async () => {
    mockWorkspace = { current_user_role: "owner", plan_name: "basic" };
    render(<WorkspacePlanPage />);
    expect(
      await screen.findByText("planPage.reviewOrChangePlan"),
    ).toBeInTheDocument();
    expect(screen.getByText("planPage.billingAmountHint")).toBeInTheDocument();
    expect(screen.queryByText("planPage.manageBilling")).toBeNull();
  });

  it("promax (paid) owner is subscribed: review-or-change button + billing hint (#1548)", async () => {
    mockWorkspace = { current_user_role: "owner", plan_name: "promax" };
    render(<WorkspacePlanPage />);
    expect(
      await screen.findByText("planPage.reviewOrChangePlan"),
    ).toBeInTheDocument();
    expect(screen.getByText("planPage.billingAmountHint")).toBeInTheDocument();
    expect(screen.queryByText("planPage.manageBilling")).toBeNull();
    // promax is a known tier → label resolves via planLabelFromEnv (echo),
    // not the backend display_name.
    expect(screen.getByText("promax")).toBeInTheDocument();
    expect(screen.queryByText("Starter")).toBeNull();
  });

  it("shows the paused-features banner when the plan API reports suspensions (#1939)", async () => {
    mockWorkspace = { current_user_role: "owner", plan_name: "free" };
    mockGetWorkspacePlan.mockResolvedValue(
      planInfo({ current_plan: "free", suspended: ["connectors", "public"] }),
    );
    render(<WorkspacePlanPage />);
    expect(
      await screen.findByText("planPage.suspended.title"),
    ).toBeInTheDocument();
    expect(
      screen.getByText("planPage.suspended.features.connectors"),
    ).toBeInTheDocument();
    expect(
      screen.getByText("planPage.suspended.features.public"),
    ).toBeInTheDocument();
  });

  it("shows no paused-features banner when nothing is suspended (#1939)", async () => {
    mockWorkspace = { current_user_role: "owner", plan_name: "free" };
    mockGetWorkspacePlan.mockResolvedValue(planInfo({ suspended: [] }));
    render(<WorkspacePlanPage />);
    await screen.findByText("planPage.currentPlan");
    expect(screen.queryByText("planPage.suspended.title")).toBeNull();
  });

  it("ignores a billing handoff response after leaving the selected workspace", async () => {
    mockWorkspace = { current_user_role: "owner", plan_name: "free" };
    let resolveHandoff!: (value: { url: string }) => void;
    mockMintBillingHandoff.mockImplementationOnce(() => new Promise(resolve => { resolveHandoff = resolve; }));
    const { unmount } = render(<WorkspacePlanPage />);
    fireEvent.click(await screen.findByText("planPage.manageBilling"));
    unmount();
    const before = window.location.href;
    await act(async () => { resolveHandoff({ url: before + "#stale-billing" }); });
    expect(window.location.href).toBe(before);
    expect(mockToast).not.toHaveBeenCalled();
  });

  it("free (unsubscribed) owner keeps the change-plan wording and shows no hint", async () => {
    mockWorkspace = { current_user_role: "owner", plan_name: "free" };
    render(<WorkspacePlanPage />);
    expect(
      await screen.findByText("planPage.manageBilling"),
    ).toBeInTheDocument();
    expect(screen.queryByText("planPage.reviewOrChangePlan")).toBeNull();
    expect(screen.queryByText("planPage.billingAmountHint")).toBeNull();
  });

  it("keeps the button label stable while the handoff is in flight (no flicker)", async () => {
    mockWorkspace = { current_user_role: "owner", plan_name: "basic" };
    let resolveHandoff: (v: { url?: string }) => void = () => {};
    mockMintBillingHandoff.mockImplementation(
      () =>
        new Promise((resolve) => {
          resolveHandoff = resolve;
        }),
    );
    render(<WorkspacePlanPage />);
    const button = await screen.findByRole("button", {
      name: /planPage\.reviewOrChangePlan/,
    });
    // A persistent role="status" live region exists and is empty at rest, so
    // assistive tech reliably announces when its text flips (a conditionally
    // mounted sr-only span is not re-read on toggle).
    const liveRegion = screen.getByRole("status");
    expect(liveRegion).toHaveClass("sr-only");
    expect(liveRegion).toHaveTextContent("");

    fireEvent.click(button);
    // In flight the visible label must NOT swap (billing-disabled deployments
    // reject in milliseconds → a swap reads as a flicker). Busy state = spinner
    // + disabled + aria-busy + the live region announcing "opening".
    expect(screen.getByText("planPage.reviewOrChangePlan")).toBeInTheDocument();
    expect(button).toBeDisabled();
    expect(button).toHaveAttribute("aria-busy", "true");
    expect(liveRegion).toHaveTextContent("planPage.opening");
    // The visible affordance is the spinner, not a text swap: assert the
    // Sparkles icon was replaced by the spinner (no lucide-sparkles present).
    expect(button.querySelector(".lucide-sparkles")).toBeNull();

    resolveHandoff({});
    await waitFor(() => expect(button).not.toBeDisabled());
    expect(button).toHaveAttribute("aria-busy", "false");
    expect(liveRegion).toHaveTextContent("");
  });

  it("labels the usage block as current entitlements next to the create matrix (#1560)", async () => {
    mockWorkspace = { current_user_role: "owner", plan_name: "basic" };
    render(<WorkspacePlanPage />);
    // Effective view (may serve on this tier) vs the matrix's create view —
    // both sections say which one they are so a non-zero effective
    // public-calls figure beside a ✗ matrix row does not read as a conflict.
    expect(
      await screen.findByText("planPage.usageDescription"),
    ).toBeInTheDocument();
    expect(screen.getByText("planPage.publicPerDay")).toBeInTheDocument();
    expect(screen.getByText("planMatrix.description")).toBeInTheDocument();
  });

  it("non-owner sees the owner-only note and no billing button", async () => {
    mockWorkspace = { current_user_role: "member", plan_name: "basic" };
    render(<WorkspacePlanPage />);
    expect(await screen.findByText("planPage.ownerOnly")).toBeInTheDocument();
    expect(screen.queryByText("planPage.reviewOrChangePlan")).toBeNull();
    expect(screen.queryByText("planPage.manageBilling")).toBeNull();
  });
});

describe("WorkspacePlanPage link back to the application (#2950)", () => {
  it("renders the notice for an owner", async () => {
    mockWorkspace = { name: "Research", current_user_role: "owner", plan_name: "free" };
    render(<WorkspacePlanPage />);
    const notice = await screen.findByTestId("application-return-notice");
    // The top plan's label, whatever the workspace is on.
    expect(notice).toHaveAttribute("data-plan-label", "promax");
    expect(mockNoticeProps?.workspace).toBe(mockWorkspace);
    // Above "Current plan".
    const currentPlan = screen.getByText("planPage.currentPlan");
    expect(
      notice.compareDocumentPosition(currentPlan) & Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();
    // Where keyboard focus goes when the notice goes away: the plan section.
    const focusTarget = mockNoticeProps?.focusTargetRef.current;
    expect(focusTarget).toHaveAttribute("tabindex", "-1");
    expect(focusTarget).toContainElement(currentPlan);
  });

  it("with the plan page on and an address set, the notice renders even when the billing handoff answers 503", async () => {
    mockRealNotice = true;
    mockReturnUrl = "https://app.example.com/return";
    mockSearchParams = new URLSearchParams("return=kagura-public");
    mockWorkspace = {
      id: "ws-1",
      name: "Research",
      owner_user_id: OWNER_ID,
      current_user_role: "owner",
      plan_name: "free",
    };
    mockMintBillingHandoff.mockRejectedValueOnce(
      new ApiError({ message: "billing unavailable", status: 503 }),
    );
    render(<WorkspacePlanPage />);
    const title = "planPage.applicationReturn.title";
    expect(await screen.findByRole("region", { name: title })).toBeInTheDocument();
    expect(mockReplace).toHaveBeenCalledWith("/workspace/settings/plan", { scroll: false });

    fireEvent.click(screen.getByText("planPage.manageBilling"));
    await waitFor(() =>
      expect(mockToast).toHaveBeenCalledWith(
        expect.objectContaining({ description: "planPage.unavailable" }),
      ),
    );
    // Nothing in the notice depends on the handoff: it stays, with its texts.
    expect(screen.getByRole("region", { name: title })).toBeInTheDocument();
    expect(screen.getByText("planPage.applicationReturn.notOnPlan")).toBeInTheDocument();
    expect(
      screen.getByRole("link", { name: "planPage.applicationReturn.returnLink" }),
    ).toHaveAttribute("href", "https://app.example.com/return");
  });

  it.each(["admin", "member", "viewer"])("not for a non-owner (%s)", async (role) => {
    mockWorkspace = { name: "Research", current_user_role: role, plan_name: "free" };
    render(<WorkspacePlanPage />);
    await screen.findByText("planPage.ownerOnly");
    expect(screen.queryByTestId("application-return-notice")).toBeNull();
  });

  it("a quiet plan reload keeps the page and the last plan on failure", async () => {
    mockWorkspace = { name: "Research", current_user_role: "owner", plan_name: "free" };
    mockGetWorkspacePlan.mockResolvedValueOnce(planInfo({ plan_display_name: "Starter" }));
    render(<WorkspacePlanPage />);
    await screen.findByTestId("application-return-notice");
    expect(screen.getByText("planPage.usageTitle")).toBeInTheDocument();
    expect(mockGetWorkspacePlan).toHaveBeenCalledTimes(1);

    let rejectReload!: (reason: Error) => void;
    mockGetWorkspacePlan.mockImplementationOnce(
      () => new Promise((_resolve, reject) => { rejectReload = reject; }),
    );
    act(() => { mockNoticeProps?.onRechecked(); });
    // No spinner while the quiet reload is in flight.
    expect(screen.queryByText("loading")).toBeNull();
    expect(screen.getByTestId("application-return-notice")).toBeInTheDocument();
    await act(async () => { rejectReload(new Error("network down")); });

    expect(mockGetWorkspacePlan).toHaveBeenCalledTimes(2);
    expect(screen.queryByText("network down")).toBeNull();
    expect(screen.queryByText("loading")).toBeNull();
    expect(screen.getByText("planPage.currentPlan")).toBeInTheDocument();
    // The last plan stays on the page.
    expect(screen.getByText("planPage.usageTitle")).toBeInTheDocument();
    expect(screen.getByTestId("application-return-notice")).toBeInTheDocument();

    // A successful quiet reload replaces the plan.
    mockGetWorkspacePlan.mockResolvedValueOnce(
      planInfo({ suspended: ["connectors"] }),
    );
    await act(async () => { mockNoticeProps?.onRechecked(); });
    expect(await screen.findByText("planPage.suspended.title")).toBeInTheDocument();
  });
});

describe("WorkspacePlanPage deployment notice (#1646 D3)", () => {
  it.each([
    ["ENABLE_PLAN_PAGE off", { plan_page: false }],
    ["a failed /system/info (fail closed)", {}],
  ] as const)(
    "%s: the notice sits inside the page's own header",
    async (_label, info) => {
      mockFeatures = { ...info };
      mockWorkspace = { current_user_role: "owner", plan_name: "basic" };
      render(<WorkspacePlanPage />);

      expect(
        await screen.findByRole("heading", { name: "planPage.title" }),
      ).toBeInTheDocument();
      expect(screen.getByText("planPage.description")).toBeInTheDocument();
      expect(screen.getByText("deployment.title")).toBeInTheDocument();
      expect(screen.getByText("deployment.description")).toBeInTheDocument();
      expect(mockGetWorkspacePlan).not.toHaveBeenCalled();
    },
  );

  it.each(["owner", "admin", "member"])(
    "never offers a CTA — the Plan page cannot send you to the Plan page (%s)",
    async (role) => {
      mockFeatures = { plan_page: false };
      mockWorkspace = { current_user_role: role, plan_name: "free" };
      render(<WorkspacePlanPage />);

      await screen.findByText("deployment.title");
      expect(screen.queryAllByRole("button")).toHaveLength(0);
      expect(screen.queryByText(/\.action$/)).toBeNull();
      expect(mockPush).not.toHaveBeenCalled();
    },
  );

  it("keeps the spinner while /system/info is pending, and fetches nothing", () => {
    mockFeatures = null;
    mockWorkspace = { current_user_role: "owner", plan_name: "basic" };
    render(<WorkspacePlanPage />);

    expect(screen.getByText("loading")).toBeInTheDocument();
    expect(screen.queryByText("deployment.title")).toBeNull();
    expect(mockGetWorkspacePlan).not.toHaveBeenCalled();
  });

  it("a non-owner on an enabled page falls through to today's flow, not a role notice", async () => {
    mockWorkspace = { current_user_role: "admin", plan_name: "basic" };
    render(<WorkspacePlanPage />);

    expect(await screen.findByText("planPage.ownerOnly")).toBeInTheDocument();
    expect(screen.queryByText("role.owner.title")).toBeNull();
    expect(screen.queryByText("deployment.title")).toBeNull();
  });
});

describe("WorkspacePlanPage — stored turns meter (#3091)", () => {
  const TURN_QUOTAS = {
    memory_limit: 1,
    max_contexts: 1,
    mcp_calls_per_day: 1,
    mcp_calls_per_week: 1,
    rest_calls_per_day: 1,
    public_calls_per_day: 1,
    max_resource_tokens: 3,
    max_quota_capacity: 30000,
    turn_memory_limit: 5000,
    turns_per_day: 250,
  };

  it("shows the pool and its daily limit where the deployment stores turns", async () => {
    mockWorkspace = { current_user_role: "owner", plan_name: "basic" };
    mockGetWorkspacePlan.mockResolvedValue(
      planInfo({
        quotas: TURN_QUOTAS,
        turn_memory_count: 1234,
        store_turns_available: true,
      }),
    );
    render(<WorkspacePlanPage />);
    expect(await screen.findByText("planMeter")).toBeInTheDocument();
    expect(screen.getByText("1,234 / 5,000")).toBeInTheDocument();
    expect(screen.getByText("planPerDay")).toBeInTheDocument();
    expect(screen.getByText("250")).toBeInTheDocument();
  });

  it("shows the pool while stored turns remain on a deployment that stopped storing them", async () => {
    mockWorkspace = { current_user_role: "owner", plan_name: "basic" };
    mockGetWorkspacePlan.mockResolvedValue(
      planInfo({
        quotas: TURN_QUOTAS,
        turn_memory_count: 3,
        store_turns_available: false,
      }),
    );
    render(<WorkspacePlanPage />);
    expect(await screen.findByText("planMeter")).toBeInTheDocument();
  });

  it("leaves the meter out where the deployment stores no turns and none exist", async () => {
    mockWorkspace = { current_user_role: "owner", plan_name: "basic" };
    mockGetWorkspacePlan.mockResolvedValue(
      planInfo({
        quotas: TURN_QUOTAS,
        turn_memory_count: 0,
        store_turns_available: false,
      }),
    );
    render(<WorkspacePlanPage />);
    await screen.findByText("planPage.currentPlan");
    expect(screen.queryByText("planMeter")).toBeNull();
  });

  it("leaves the meter out for a backend that predates the fields", async () => {
    mockWorkspace = { current_user_role: "owner", plan_name: "basic" };
    render(<WorkspacePlanPage />);
    await screen.findByText("planPage.currentPlan");
    expect(screen.queryByText("planMeter")).toBeNull();
  });
});

describe("Plan page referral bonus (#3310)", () => {
  const withBonus = (bonus?: number) => {
    const info = planInfo();
    return { ...info, quotas: { ...info.quotas, referral_memory_bonus: bonus } };
  };

  beforeEach(() => {
    mockWorkspace = { id: "ws-1", current_user_role: "owner", plan_name: "basic" };
  });

  it.each([
    ["named as a part of the memory limit", { plan_page: true, referrals: true }, 500, 1],
    ["not named when there is none", { plan_page: true, referrals: true }, 0, 0],
    ["not named for an older backend", { plan_page: true, referrals: true }, undefined, 0],
    ["not named while the program is off", { plan_page: true }, 500, 0],
  ])("is %s", async (_label, features, bonus, count) => {
    mockFeatures = features as Record<string, boolean>;
    mockGetWorkspacePlan.mockResolvedValue(withBonus(bonus));
    render(<WorkspacePlanPage />);
    await screen.findByText("planPage.memories");
    expect(screen.queryAllByText(/quotaReferralBonus/)).toHaveLength(count);
  });
});
