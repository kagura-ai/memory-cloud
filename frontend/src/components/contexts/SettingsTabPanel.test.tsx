/**
 * Tests for SettingsTabPanel (Issue #571).
 *
 * Covers the gate1 scope:
 *   - Sleep mode section gated by isOwner (workspace role === "owner")
 *   - Sleep quota fetched on mount only for owners
 *   - wouldExceedSleepQuota derivation across 4 branches, asserted via the
 *     visible message branch (the `sleep_reports` gate's control hint,
 *     `plan.hint` since #1646, vs sleepQuotaExceeded) instead of opening the
 *     Radix Select. Radix interactive primitives do
 *     not respond cleanly to fireEvent.click in happy-dom — see
 *     MCPConfigBlock.test.tsx for the canonical side-channel approach used in
 *     this codebase.
 *   - Sleep quota refetched after a successful save (initial + post-save fetch)
 *   - Privacy transition AlertDialog opens on shared → private toggle and
 *     respects confirm/cancel
 *   - resource_id input filters keystrokes to lowercase + [a-z0-9_-] only
 *   - Skip-mode AlertDialog (#504) is closed on mount; full open/confirm/cancel
 *     flow requires opening the Radix Select trigger, which is the same
 *     happy-dom limitation documented in MCPConfigBlock.test.tsx — closed-on-mount
 *     covers the "doesn't accidentally render" regression, which is the
 *     reachable contract.
 */

import { useState } from "react";
import {
  render,
  screen,
  waitFor,
  fireEvent,
  within,
} from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { SettingsTabPanel } from "./SettingsTabPanel";
import en from "@/messages/en.json";
import ja from "@/messages/ja.json";
import type { Context } from "@/lib/types/context";

// ---------- Mocks ------------------------------------------------------------

const mockGetContext = vi.fn();
const mockUpdateContext = vi.fn();
vi.mock("@/lib/api/contexts", () => ({
  getContext: (...a: unknown[]) => mockGetContext(...a),
  updateContext: (...a: unknown[]) => mockUpdateContext(...a),
}));

const mockGetWorkspaceUsageCurrent = vi.fn();
vi.mock("@/lib/api/workspaces", () => ({
  getWorkspaceUsageCurrent: (...a: unknown[]) =>
    mockGetWorkspaceUsageCurrent(...a),
}));

const mockToast = vi.fn();
vi.mock("@/hooks/use-toast", () => ({
  useToast: () => ({ toast: mockToast }),
}));

// #1646: FeatureGateNotice's upgrade CTA navigates with the app router.
const mockPush = vi.fn();
vi.mock("next/navigation", () => ({
  useRouter: () => ({ push: mockPush }),
}));

// Stable key-as-text translator. Vars are folded into the key so we can
// distinguish e.g. sleepQuotaUsage rendered with different used/limit values.
const stableT = (key: string, vars?: Record<string, unknown>) => {
  if (!vars) return key;
  if ("used" in vars && "limit" in vars) {
    return `${key}:${vars.used}/${vars.limit}+${vars.addon ?? 0}`;
  }
  if ("count" in vars) return `${key}:${vars.count}`;
  return key;
};
vi.mock("next-intl", () => ({
  useTranslations: (_ns: string) => stableT,
  useLocale: () => "en",
}));

const mockUseWorkspace = vi.fn();
vi.mock("@/contexts/WorkspaceContext", () => ({
  useWorkspace: () => mockUseWorkspace(),
}));

// #1560: the Make Public gate is the tier matrix's `public_contexts` boolean
// (tri-state; `null` = resolving), not a tier-name rank. One answer for every
// plan feature: the `shared_contexts` gate (#1583) has its own per-feature
// mock in SettingsTabPanel.sharingGate.test.tsx. #1645: read through
// useFeatureGates; the tri-state maps onto its descriptors.
let mockPlanFeature: boolean | null = true;
// #1645: whether the workspace's tier has Sleep Maintenance at all — the
// `sleep_reports` plan gate. Set with the usage fixture below, because the
// tier limit and the usage payload's limit are one predicate (zero floor).
let mockTierHasSleep: boolean | null = true;
// #1646: the hook's `canUpgrade` on a plan gate (Plan page on + owner).
let mockCanUpgrade = false;
const gateCache = new Map<string, Record<string, unknown>>();
function planGate(
  feature: string,
  value: boolean | null,
  requiredPlan: string,
  planLabel: string,
) {
  if (value === null) return { state: "pending", feature, canUpgrade: false };
  if (value) return { state: "allowed", feature, canUpgrade: false };
  return {
    state: "plan",
    feature,
    requiredPlan,
    planLabel,
    canUpgrade: mockCanUpgrade,
  };
}
function mockGates() {
  // Stable per answer, like the real hook's memo.
  const cacheKey = `${mockPlanFeature}:${mockTierHasSleep}:${mockCanUpgrade}`;
  if (!gateCache.has(cacheKey)) {
    gateCache.set(cacheKey, {
      public_contexts: planGate(
        "public_contexts",
        mockPlanFeature,
        "promax",
        "XL",
      ),
      shared_contexts: planGate("shared_contexts", mockPlanFeature, "pro", "L"),
      sleep_reports: planGate("sleep_reports", mockTierHasSleep, "pro", "L"),
    });
  }
  return gateCache.get(cacheKey);
}
vi.mock("@/hooks/useFeatureGate", () => ({
  useFeatureGates: () => mockGates(),
}));

vi.mock("@/contexts/AuthContext", () => ({
  useAuth: () => ({ user: { id: "user-1" } }),
}));

// #1645: save refusals are lifted with the shared tier matrix; this suite
// asserts no refusal copy, so it stays unresolved.
vi.mock("@/hooks/usePlanFeatures", () => ({
  usePlanTierMatrix: () => null,
}));

// ---------- Helpers ----------------------------------------------------------

const CTX_ID = "11111111-1111-1111-1111-111111111111";

function makeContext(overrides: Partial<Context> = {}): Context {
  return {
    id: CTX_ID,
    name: "demo",
    display_name: "Demo Context",
    description: "",
    summary: "",
    usage_guide: "",
    collection_name: "ctx_demo",
    is_default: false,
    is_private: true,
    is_public: false,
    is_locked: false,
    sleep_mode: "full",
    resource_id: null,
    created_by: "user-1",
    created_by_name: "Owner",
    created_at: "2026-05-01T00:00:00Z",
    updated_at: "2026-05-01T00:00:00Z",
    use_rerank: null,
    reranker_provider: null,
    embedding_model: "text-embedding-3-small",
    embedding_dimensions: 1536,
    member_count: 1,
    memory_count: 0,
    last_activity_at: null,
    ...overrides,
  };
}

// #1551: making a context public is XL-only, so the default workspace is on
// promax; the public-gate tests below pass a lower plan explicitly.
function setRole(
  role: "owner" | "admin" | "member" | "viewer",
  plan_name = "promax",
) {
  mockUseWorkspace.mockReturnValue({
    currentWorkspace: { id: "ws-1", current_user_role: role, plan_name },
    currentWorkspaceId: "ws-1",
  });
}

function buildQuotaResponse(
  used: number,
  limit: number,
  addon_bonus = 0,
  remaining = Math.max(0, limit - used),
) {
  return {
    plan: {} as never,
    usage: {
      memory_count: 0,
      api_calls_today: 0,
      api_calls_this_week: 0,
      mcp_calls_today: 0,
      mcp_calls_this_week: 0,
      rest_calls_today: 0,
      rest_calls_this_week: 0,
      public_calls_today: 0,
      public_calls_this_week: 0,
      sleep_contexts: { used, limit, addon_bonus, remaining },
      workspaces: { used: 0, limit: 0, remaining: 0 },
    },
    memory_usage: {} as never,
    daily_api_usage: {} as never,
    weekly_api_usage: {} as never,
  };
}

function setQuotaResponse(
  used: number,
  limit: number,
  addon_bonus = 0,
  remaining = Math.max(0, limit - used),
) {
  mockGetWorkspaceUsageCurrent.mockResolvedValue(
    buildQuotaResponse(used, limit, addon_bonus, remaining),
  );
  mockTierHasSleep = limit > 0;
}

const noop = () => {};

beforeEach(() => {
  vi.clearAllMocks();
  // Default: owner with no quota constraint. Tests override as needed.
  setRole("owner");
  setQuotaResponse(0, 10);
  mockPlanFeature = true; // #1560: public_contexts included unless a test says otherwise
  mockCanUpgrade = false;
});

// ---------- Public toggle is XL-only (#1551) ---------------------------------

describe("SettingsTabPanel — public toggle is XL-only (#1551)", () => {
  it("pro: replaces the Make Public control with an XL upsell", () => {
    setRole("owner", "pro");
    mockPlanFeature = false; // #1560: the matrix says public_contexts=false here
    render(
      <SettingsTabPanel
        contextId={CTX_ID}
        context={makeContext({ is_private: false, is_public: false })}
        onContextUpdated={noop}
      />,
    );

    // #1646: the gate notice, "create" scope — already-public contexts keep
    // serving. No CTA: this gate cannot be upgraded from here.
    expect(screen.getByText("plan.newTitle")).toBeInTheDocument();
    expect(screen.getByText("plan.newDescription")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /makePublic/ })).toBeNull();
    expect(screen.queryByRole("button", { name: "plan.action" })).toBeNull();
  });

  it("pro, owner on a Plan-page deployment: the public notice offers the upgrade (#1646)", () => {
    setRole("owner", "pro");
    mockPlanFeature = false;
    mockCanUpgrade = true;
    render(
      <SettingsTabPanel
        contextId={CTX_ID}
        context={makeContext({ is_private: false, is_public: false })}
        onContextUpdated={noop}
      />,
    );

    fireEvent.click(screen.getByRole("button", { name: "plan.action" }));
    expect(mockPush).toHaveBeenCalledWith("/workspace/settings/plan");
  });

  it("pro: an already-public context keeps its Unpublish control (may serve)", () => {
    setRole("owner", "pro");
    mockPlanFeature = false;
    render(
      <SettingsTabPanel
        contextId={CTX_ID}
        context={makeContext({
          is_private: false,
          is_public: true,
          resource_id: "products",
        })}
        onContextUpdated={noop}
      />,
    );

    expect(
      screen.getByRole("button", { name: "unpublish" }),
    ).toBeInTheDocument();
    expect(screen.queryByText("plan.newTitle")).toBeNull();
  });

  it("promax: shows the Make Public control", () => {
    setRole("owner");
    render(
      <SettingsTabPanel
        contextId={CTX_ID}
        context={makeContext({ is_private: false, is_public: false })}
        onContextUpdated={noop}
      />,
    );

    expect(
      screen.getByRole("button", { name: /makePublic/ }),
    ).toBeInTheDocument();
    expect(screen.queryByText("plan.newTitle")).toBeNull();
  });

  // #1560: the gate follows the API boolean, not the tier's name/rank.
  it("pro with public_contexts=true from the matrix: shows the Make Public control (#1560)", () => {
    setRole("owner", "pro");
    mockPlanFeature = true;
    render(
      <SettingsTabPanel
        contextId={CTX_ID}
        context={makeContext({ is_private: false, is_public: false })}
        onContextUpdated={noop}
      />,
    );

    expect(
      screen.getByRole("button", { name: /makePublic/ }),
    ).toBeInTheDocument();
    expect(screen.queryByText("plan.newTitle")).toBeNull();
  });

  it("pending gate: neither the control nor the upsell while the matrix resolves (#1560)", () => {
    setRole("owner", "pro");
    mockPlanFeature = null;
    render(
      <SettingsTabPanel
        contextId={CTX_ID}
        context={makeContext({ is_private: false, is_public: false })}
        onContextUpdated={noop}
      />,
    );

    expect(screen.queryByRole("button", { name: /makePublic/ })).toBeNull();
    expect(screen.queryByText("plan.newTitle")).toBeNull();
  });
});

// ---------- Sleep mode section visibility -----------------------------------

describe("SettingsTabPanel — unpublish notice", () => {
  it("says the resource ID's tokens are revoked when the context has one", () => {
    setRole("owner");
    render(
      <SettingsTabPanel
        contextId={CTX_ID}
        context={makeContext({
          is_private: false,
          is_public: true,
          resource_id: "products",
        })}
        onContextUpdated={noop}
      />,
    );

    fireEvent.click(screen.getByRole("button", { name: "unpublish" }));

    expect(screen.getByText("unpublishPending")).toBeInTheDocument();
    expect(screen.getByText("unpublishRevokesTokens")).toBeInTheDocument();
  });

  it("says nothing about tokens for a context without a resource ID", () => {
    setRole("owner");
    render(
      <SettingsTabPanel
        contextId={CTX_ID}
        context={makeContext({ is_private: false, is_public: true })}
        onContextUpdated={noop}
      />,
    );

    fireEvent.click(screen.getByRole("button", { name: "unpublish" }));

    expect(screen.getByText("unpublishPending")).toBeInTheDocument();
    expect(screen.queryByText("unpublishRevokesTokens")).toBeNull();
  });

  it("has the warning in both languages", () => {
    const enMessages = en as unknown as Record<string, Record<string, string>>;
    const jaMessages = ja as unknown as Record<string, Record<string, string>>;
    const section = Object.keys(enMessages).find(
      (key) => enMessages[key]?.unpublishPending !== undefined,
    );
    expect(section).toBeDefined();
    expect(enMessages[section!].unpublishRevokesTokens).toMatch(/token/i);
    expect(jaMessages[section!].unpublishRevokesTokens).toMatch(/トークン/);
  });
});

describe("SettingsTabPanel — sleep mode section visibility", () => {
  it("renders the sleep mode section and fetches quota when isOwner", async () => {
    render(
      <SettingsTabPanel
        contextId={CTX_ID}
        context={makeContext()}
        onContextUpdated={noop}
      />,
    );

    // Section title appears (Card with sleepModeTitle).
    expect(screen.getByText("sleepModeTitle")).toBeInTheDocument();

    // Owner triggers the mount-time quota fetch.
    await waitFor(() => {
      expect(mockGetWorkspaceUsageCurrent).toHaveBeenCalledTimes(1);
    });
  });

  it("hides the sleep mode section and skips quota fetch when not owner", () => {
    setRole("member");
    render(
      <SettingsTabPanel
        contextId={CTX_ID}
        context={makeContext()}
        onContextUpdated={noop}
      />,
    );

    expect(screen.queryByText("sleepModeTitle")).not.toBeInTheDocument();
    expect(mockGetWorkspaceUsageCurrent).not.toHaveBeenCalled();
  });
});

// ---------- wouldExceedSleepQuota derivation (4 branches) -------------------

describe("SettingsTabPanel — wouldExceedSleepQuota derivation", () => {
  it("shows sleepQuotaExceeded when current mode is skip AND used >= limit AND limit > 0", async () => {
    setQuotaResponse(3, 3);
    render(
      <SettingsTabPanel
        contextId={CTX_ID}
        context={makeContext({ sleep_mode: "skip" })}
        onContextUpdated={noop}
      />,
    );

    // The error message renders once the quota fetch resolves.
    await screen.findByText("sleepQuotaExceeded");
    expect(screen.queryByText("plan.hint")).not.toBeInTheDocument();
  });

  it("shows the sleep_reports gate hint instead when limit === 0 (tier without sleep)", async () => {
    setQuotaResponse(0, 0);
    render(
      <SettingsTabPanel
        contextId={CTX_ID}
        context={makeContext({ sleep_mode: "skip" })}
        onContextUpdated={noop}
      />,
    );

    // #1646: the control variant's hint, with no badge (it would repeat it).
    await screen.findByText("plan.hint");
    expect(screen.queryByText("sleepQuotaExceeded")).not.toBeInTheDocument();
    expect(screen.queryByText("plan.badge")).not.toBeInTheDocument();
  });

  it("renders neither blocked nor exceeded message when there is headroom (used < limit)", async () => {
    setQuotaResponse(1, 3);
    render(
      <SettingsTabPanel
        contextId={CTX_ID}
        context={makeContext({ sleep_mode: "skip" })}
        onContextUpdated={noop}
      />,
    );

    // Wait for fetch to resolve so the usage line appears, then assert no
    // blocked/exceeded text.
    await screen.findByText(/sleepQuotaUsage:1\/3/);
    expect(screen.queryByText("sleepQuotaExceeded")).not.toBeInTheDocument();
    expect(screen.queryByText("plan.hint")).not.toBeInTheDocument();
  });

  it("does NOT block lateral changes when current mode is not skip even with used >= limit", async () => {
    // sleep_mode = "full" (already counts toward the quota), used >= limit.
    // A lateral change to edges_only doesn't increase the count, so the
    // derivation must NOT flag this as exceeding.
    setQuotaResponse(3, 3);
    render(
      <SettingsTabPanel
        contextId={CTX_ID}
        context={makeContext({ sleep_mode: "full" })}
        onContextUpdated={noop}
      />,
    );

    await screen.findByText(/sleepQuotaUsage:3\/3/);
    expect(screen.queryByText("sleepQuotaExceeded")).not.toBeInTheDocument();
    expect(screen.queryByText("plan.hint")).not.toBeInTheDocument();
  });
});

// #1645: the `sleep_reports` plan gate answers from the tier matrix, the
// usage payload from the server. While the matrix is still resolving (or its
// fetch keeps failing) the gate is pending, and a pending gate must not unlock
// a control the server's own usage figure already closes.
describe("SettingsTabPanel — sleep options while the sleep gate is pending (#1645)", () => {
  async function openSleepSelect() {
    // The sleep select is the one showing the context's current mode.
    await screen.findByText("sleepModeTitle");
    const trigger = screen
      .getAllByRole("combobox")
      .find((el) => el.textContent?.includes("sleepModeSkip"));
    if (!trigger) throw new Error("sleep mode select not found");
    fireEvent.pointerDown(trigger, { button: 0, pointerType: "mouse" });
    fireEvent.click(trigger);
    return screen.findByRole("option", { name: "sleepModeFull" });
  }

  it("a tier without sleep: full and edges_only stay disabled, with no tier claim yet", async () => {
    setQuotaResponse(0, 0);
    mockTierHasSleep = null; // the matrix has not answered
    render(
      <SettingsTabPanel
        contextId={CTX_ID}
        context={makeContext({ sleep_mode: "skip" })}
        onContextUpdated={noop}
      />,
    );

    await screen.findByText(/sleepQuotaUsage:0\/0/);
    const full = await openSleepSelect();
    expect(full).toHaveAttribute("aria-disabled", "true");
    expect(
      screen.getByRole("option", { name: "sleepModeEdgesOnly" }),
    ).toHaveAttribute("aria-disabled", "true");
    // Pending names no tier: the tier copy waits for the matrix, and the
    // cap copy would be wrong (there is no cap to raise on this tier).
    expect(screen.queryByText(/^plan\.hint/)).toBeNull();
    expect(screen.queryByText("sleepQuotaExceeded")).toBeNull();
  });

  it("the cap reached on an entitled tier still says so while the gate is pending", async () => {
    setQuotaResponse(3, 3);
    mockTierHasSleep = null;
    render(
      <SettingsTabPanel
        contextId={CTX_ID}
        context={makeContext({ sleep_mode: "skip" })}
        onContextUpdated={noop}
      />,
    );

    await screen.findByText("sleepQuotaExceeded");
    expect(screen.queryByText(/^plan\.hint/)).toBeNull();
  });

  it("headroom on an entitled tier: the options stay enabled while the gate is pending", async () => {
    setQuotaResponse(1, 3);
    mockTierHasSleep = null;
    render(
      <SettingsTabPanel
        contextId={CTX_ID}
        context={makeContext({ sleep_mode: "skip" })}
        onContextUpdated={noop}
      />,
    );

    await screen.findByText(/sleepQuotaUsage:1\/3/);
    const full = await openSleepSelect();
    expect(full).not.toHaveAttribute("aria-disabled", "true");
  });
});

// #1646 (P12): the tier half of the sleep select is the `sleep_reports` plan
// gate's `control` hint — the Select points at it, it names the tier the gate
// names, and it offers the upgrade only where the gate allows one.
describe("SettingsTabPanel — the sleep tier gate's control hint (#1646)", () => {
  function renderTierless() {
    setQuotaResponse(0, 0);
    render(
      <SettingsTabPanel
        contextId={CTX_ID}
        context={makeContext({ sleep_mode: "skip" })}
        onContextUpdated={noop}
      />,
    );
  }

  function sleepTrigger() {
    const trigger = screen
      .getAllByRole("combobox")
      .find((el) => el.textContent?.includes("sleepModeSkip"));
    if (!trigger) throw new Error("sleep mode select not found");
    return trigger;
  }

  it("the sleep select is described by the hint", async () => {
    renderTierless();

    const hint = await screen.findByText("plan.hint");
    expect(hint.id).toBe("context-sleep-gate-hint");
    expect(sleepTrigger()).toHaveAttribute(
      "aria-describedby",
      "context-sleep-gate-hint",
    );
  });

  it("the cap reached on an entitled tier points the select at nothing", async () => {
    setQuotaResponse(3, 3);
    render(
      <SettingsTabPanel
        contextId={CTX_ID}
        context={makeContext({ sleep_mode: "skip" })}
        onContextUpdated={noop}
      />,
    );

    await screen.findByText("sleepQuotaExceeded");
    expect(sleepTrigger()).not.toHaveAttribute("aria-describedby");
  });

  it("no upgrade CTA unless the gate allows one", async () => {
    renderTierless();

    await screen.findByText("plan.hint");
    expect(screen.queryByRole("button", { name: "plan.action" })).toBeNull();
  });

  it("an owner on a Plan-page deployment gets the upgrade CTA", async () => {
    mockCanUpgrade = true;
    renderTierless();

    fireEvent.click(await screen.findByRole("button", { name: "plan.action" }));
    expect(mockPush).toHaveBeenCalledWith("/workspace/settings/plan");
  });
});

// ---------- Sleep quota refetched after save --------------------------------

describe("SettingsTabPanel — sleep quota refetched after save", () => {
  it("refetches getWorkspaceUsageCurrent after updateContext resolves", async () => {
    // Initial fetch: 1/3. Post-save fetch: 0/3 (a skip→non-skip transition
    // would free a slot). Two distinct values let us assert the second
    // fetch fired without polling for both side effects.
    mockGetWorkspaceUsageCurrent
      .mockResolvedValueOnce(buildQuotaResponse(1, 3))
      .mockResolvedValueOnce(buildQuotaResponse(0, 3));
    mockUpdateContext.mockResolvedValue(undefined);
    mockGetContext.mockResolvedValue(makeContext({ sleep_mode: "full" }));

    render(
      <SettingsTabPanel
        contextId={CTX_ID}
        context={makeContext({ sleep_mode: "full" })}
        onContextUpdated={noop}
      />,
    );

    // Mark dirty, then save. The save path is updateContext → refreshContext
    // → second quota fetch — the second-fetch assertion subsumes the first.
    fireEvent.change(screen.getByDisplayValue("Demo Context"), {
      target: { value: "Renamed" },
    });
    fireEvent.click(await screen.findByRole("button", { name: /saveChanges/ }));

    await waitFor(() => {
      expect(mockGetWorkspaceUsageCurrent).toHaveBeenCalledTimes(2);
    });
    expect(mockUpdateContext).toHaveBeenCalledTimes(1);
  });
});

describe("SettingsTabPanel — save bar placement (#2159)", () => {
  it("is a sticky footer in the section, not a viewport-fixed overlay", async () => {
    render(
      <SettingsTabPanel
        contextId={CTX_ID}
        context={makeContext()}
        onContextUpdated={noop}
      />,
    );
    fireEvent.change(screen.getByDisplayValue("Demo Context"), {
      target: { value: "Renamed" },
    });
    const save = await screen.findByRole("button", { name: /saveChanges/ });
    // The bar is the button row's outer wrapper.
    const bar = save.closest("div.sticky");
    expect(bar).not.toBeNull();
    expect(bar!.className).toContain("bottom-0");
    expect(bar!.className).not.toMatch(/\bfixed\b/);
  });
});

describe("SettingsTabPanel — save bar stands out (#2595)", () => {
  // Discard reloads the context and hands it to the parent; the bar only
  // clears when the parent passes the fresh context back down.
  function Harness() {
    const [ctx, setCtx] = useState(() => makeContext());
    return (
      <SettingsTabPanel
        contextId={CTX_ID}
        context={ctx}
        onContextUpdated={setCtx}
      />
    );
  }

  it("announces the unsaved state in an accented strip that goes on discard", async () => {
    mockGetContext.mockResolvedValue(makeContext());
    render(<Harness />);
    // The live region is already mounted, and empty, before anything is
    // unsaved: a region inserted together with its text is not reliably
    // announced, a change inside an existing one is.
    const status = screen.getByRole("status");
    expect(status).toHaveAttribute("aria-live", "polite");
    expect(status).toBeEmptyDOMElement();
    expect(status.closest("div.sticky")).toBeNull();

    fireEvent.change(screen.getByDisplayValue("Demo Context"), {
      target: { value: "Renamed" },
    });

    await waitFor(() => expect(status).toHaveTextContent("unsavedChanges"));
    expect(screen.getByRole("status")).toBe(status);
    expect(status.className).toContain("font-medium");
    expect(status.className).toContain("text-foreground");
    // A decorative leading icon in the accent colour.
    const icon = status.querySelector("svg");
    expect(icon).not.toBeNull();
    expect(icon).toHaveAttribute("aria-hidden", "true");
    expect(icon!.getAttribute("class")).toContain("text-amber-500");
    // Only the label is live: the buttons' "saving" relabel is not re-read.
    expect(within(status).queryByRole("button")).toBeNull();

    const bar = status.closest("div.sticky");
    expect(bar).not.toBeNull();
    expect(bar!.className).toContain("border-amber-500/50");
    expect(bar!.className).toContain("shadow-lg");
    expect(bar!.className).toContain("animate-in");
    expect(bar!.className).toContain("motion-reduce:animate-none");
    expect(bar!.querySelector(".bg-amber-500\\/10")).not.toBeNull();

    fireEvent.click(screen.getByRole("button", { name: "discard" }));
    await waitFor(() => expect(status).toBeEmptyDOMElement());
    expect(screen.getByRole("status")).toBe(status);
    expect(status.closest("div.sticky")).toBeNull();
    expect(
      screen.queryByRole("button", { name: "discard" }),
    ).not.toBeInTheDocument();
    expect(mockGetContext).toHaveBeenCalledWith(CTX_ID);
    expect(screen.getByDisplayValue("Demo Context")).toBeInTheDocument();
  });
});

// ---------- Privacy transition dialog ---------------------------------------

describe("SettingsTabPanel — privacy transition dialog", () => {
  it("opens makePrivateTitle dialog when toggling from shared → private", async () => {
    // Initial: shared (is_private=false). The "makePrivate" button should
    // open the AlertDialog instead of immediately changing state.
    render(
      <SettingsTabPanel
        contextId={CTX_ID}
        context={makeContext({ is_private: false })}
        onContextUpdated={noop}
      />,
    );

    expect(screen.queryByText("makePrivateTitle")).not.toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "makePrivate" }));
    expect(await screen.findByText("makePrivateTitle")).toBeInTheDocument();
    expect(screen.getByText("makePrivateWarning")).toBeInTheDocument();
  });

  it("does NOT open the dialog when toggling private → shared (one-way protection)", () => {
    // Initial: private. Clicking makeShared just flips the state with no
    // confirmation dialog — only the destructive direction is gated.
    render(
      <SettingsTabPanel
        contextId={CTX_ID}
        context={makeContext({ is_private: true })}
        onContextUpdated={noop}
      />,
    );

    fireEvent.click(screen.getByRole("button", { name: "makeShared" }));
    expect(screen.queryByText("makePrivateTitle")).not.toBeInTheDocument();
    // The button label flips to makePrivate after toggling to shared.
    expect(
      screen.getByRole("button", { name: "makePrivate" }),
    ).toBeInTheDocument();
  });
});

// ---------- resource_id input filter ----------------------------------------

describe("SettingsTabPanel — resource_id input validation", () => {
  it("filters keystrokes to lowercase + [a-z0-9_-] only when typing in the resource_id input", async () => {
    // resource_id input renders when:
    //   - shared (is_private=false)
    //   - not yet public (is_public=false)
    //   - isOwner
    render(
      <SettingsTabPanel
        contextId={CTX_ID}
        context={makeContext({ is_private: false, is_public: false })}
        onContextUpdated={noop}
      />,
    );

    const input = (await screen.findByPlaceholderText(
      "resourceIdPlaceholder",
    )) as HTMLInputElement;

    // Mixed case + hyphen + symbol + underscore + digits → only [a-z0-9_-]
    // survives (hyphens included, #2284), and uppercase is lowercased first.
    fireEvent.change(input, { target: { value: "ABC-def_123!" } });
    expect(input.value).toBe("abc-def_123");
  });
});

// ---------- Skip-mode confirmation dialog (#504) ----------------------------

describe("SettingsTabPanel — skip-mode confirmation dialog", () => {
  it("does not render the skip-mode dialog on mount", () => {
    render(
      <SettingsTabPanel
        contextId={CTX_ID}
        context={makeContext({ sleep_mode: "full" })}
        onContextUpdated={noop}
      />,
    );
    // The AlertDialog's title only enters the DOM when open=true. Radix
    // Select cannot be triggered via fireEvent.click in happy-dom (see
    // MCPConfigBlock.test.tsx for the canonical limitation note), so the
    // open/confirm/cancel flow is not exercised end-to-end. This guards
    // the "doesn't accidentally render" regression — which is the
    // reachable side-channel without adding @testing-library/user-event.
    expect(screen.queryByText("sleepModeSkipTitle")).not.toBeInTheDocument();
  });
});

// ---------- Dirty-field-only save (#1193) ------------------------------------

describe("SettingsTabPanel — dirty-field-only save (#1193)", () => {
  it("sends ONLY the changed field on save", async () => {
    mockUpdateContext.mockResolvedValue(undefined);
    mockGetContext.mockResolvedValue(makeContext());

    render(
      <SettingsTabPanel
        contextId={CTX_ID}
        context={makeContext()}
        onContextUpdated={noop}
      />,
    );

    fireEvent.change(screen.getByDisplayValue("Demo Context"), {
      target: { value: "Renamed" },
    });
    fireEvent.click(await screen.findByRole("button", { name: /saveChanges/ }));

    await waitFor(() => expect(mockUpdateContext).toHaveBeenCalledTimes(1));
    expect(mockUpdateContext).toHaveBeenCalledWith(CTX_ID, {
      display_name: "Renamed",
    });
  });

  it("does NOT re-send an untouched over-cap legacy summary", async () => {
    // Regression pin for the prod incident: an MCP-written 516-char summary
    // made EVERY save 422 because the panel re-submitted all fields. With
    // dirty-only payloads the oversized untouched summary stays out.
    const longSummary = "x".repeat(600);
    mockUpdateContext.mockResolvedValue(undefined);
    mockGetContext.mockResolvedValue(makeContext({ summary: longSummary }));

    render(
      <SettingsTabPanel
        contextId={CTX_ID}
        context={makeContext({ summary: longSummary })}
        onContextUpdated={noop}
      />,
    );

    fireEvent.change(screen.getByDisplayValue("Demo Context"), {
      target: { value: "Renamed" },
    });
    fireEvent.click(await screen.findByRole("button", { name: /saveChanges/ }));

    await waitFor(() => expect(mockUpdateContext).toHaveBeenCalledTimes(1));
    const payload = mockUpdateContext.mock.calls[0][1] as Record<
      string,
      unknown
    >;
    expect(payload).not.toHaveProperty("summary");
    expect(payload).toEqual({ display_name: "Renamed" });
  });

  it("edit-then-revert save is a no-op: no request, no refresh (#1194 review)", async () => {
    // isDirty is a one-way flag, so the save bar stays visible after a
    // revert — the empty payload must short-circuit instead of firing a
    // request and a misleading "Saved" toast.
    render(
      <SettingsTabPanel
        contextId={CTX_ID}
        context={makeContext()}
        onContextUpdated={noop}
      />,
    );

    const input = screen.getByDisplayValue("Demo Context");
    fireEvent.change(input, { target: { value: "Renamed" } });
    fireEvent.change(input, { target: { value: "Demo Context" } });
    fireEvent.click(await screen.findByRole("button", { name: /saveChanges/ }));

    await waitFor(() => {
      // Save bar clears (isDirty reset) without any network activity.
      expect(
        screen.queryByRole("button", { name: /saveChanges/ }),
      ).not.toBeInTheDocument();
    });
    expect(mockUpdateContext).not.toHaveBeenCalled();
    expect(mockGetContext).not.toHaveBeenCalled();
  });
});

// ---------- Public endpoint note (#2995) -------------------------------------

describe("SettingsTabPanel — public endpoint note (#2995)", () => {
  const publicContext = (overrides: Partial<Context> = {}) =>
    makeContext({
      is_private: false,
      is_public: true,
      resource_id: "example-shop",
      ...overrides,
    });

  it.each([
    ["false", { public_mcp_endpoint_live: false }],
    ["undefined", {}],
  ])("shows no note when the flag is %s", (_label, overrides) => {
    render(
      <SettingsTabPanel
        contextId={CTX_ID}
        context={publicContext(overrides)}
        onContextUpdated={noop}
      />,
    );
    expect(screen.queryByTestId("public-endpoint-note")).toBeNull();
    expect(screen.queryByText("publicEndpointNote.title")).toBeNull();
  });

  it("shows the owner-managed note on a live endpoint", () => {
    render(
      <SettingsTabPanel
        contextId={CTX_ID}
        context={publicContext({ public_mcp_endpoint_live: true })}
        onContextUpdated={noop}
      />,
    );
    const note = screen.getByTestId("public-endpoint-note");
    expect(within(note).getByText("publicEndpointNote.title")).toBeInTheDocument();
    expect(within(note).getByText("publicEndpointNote.owner")).toBeInTheDocument();
    expect(within(note).queryByText("publicEndpointNote.managed")).toBeNull();
  });

  it.each(["feed", "stopping"] as const)(
    "shows the app-managed note while the context is %s-managed",
    (mode) => {
      render(
        <SettingsTabPanel
          contextId={CTX_ID}
          context={publicContext({
            public_mcp_endpoint_live: true,
            feed_management_mode: mode,
          })}
          onContextUpdated={noop}
        />,
      );
      const note = screen.getByTestId("public-endpoint-note");
      expect(within(note).getByText("publicEndpointNote.managed")).toBeInTheDocument();
      expect(within(note).queryByText("publicEndpointNote.owner")).toBeNull();
    },
  );

  it("is shown to an admin as well as the owner", () => {
    setRole("admin");
    render(
      <SettingsTabPanel
        contextId={CTX_ID}
        context={publicContext({
          public_mcp_endpoint_live: true,
          feed_management_mode: "manual",
        })}
        onContextUpdated={noop}
      />,
    );
    expect(
      within(screen.getByTestId("public-endpoint-note")).getByText(
        "publicEndpointNote.owner",
      ),
    ).toBeInTheDocument();
  });

  it("both variants name the owner's PATCH route with the real resource id", () => {
    for (const messages of [en, ja]) {
      const note = messages.contextSettings.publicEndpointNote;
      for (const text of [note.owner, note.managed]) {
        expect(text).toContain(
          "PATCH /api/v1/resources/{resourceId}/public-mcp",
        );
      }
    }
  });
});
