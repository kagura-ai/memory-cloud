/** Role-restricted tabs stay discoverable; their protected panels never mount (#2630). */

import { describe, it, expect, beforeEach, vi, afterEach } from "vitest";
import { render, screen, waitFor, cleanup, fireEvent } from "@testing-library/react";

import ContextDetailPage from "./page";

// ---------- Mocks ------------------------------------------------------------

const mockGetContext = vi.fn();
const mockGetStoreTurns = vi.fn();
// #3393: what a member without the settings panel is told is read from here.
const mockGetSearchConfig = vi.hoisted(() => vi.fn());
vi.mock("@/lib/api/contexts", () => ({
  getContextSearchConfig: (...a: unknown[]) => mockGetSearchConfig(...a),
  getContext: (...a: unknown[]) => mockGetContext(...a),
  getStoreTurns: (...a: unknown[]) => mockGetStoreTurns(...a),
}));

// #2764: the Health tab is decided by the caller's memory-health breakdown.
const mockGetMemoryHealthBreakdown = vi.fn();
vi.mock("@/lib/api/memory-health", () => ({
  getMemoryHealthBreakdown: (...a: unknown[]) => mockGetMemoryHealthBreakdown(...a),
}));
vi.mock("@/components/contexts/MemoryHealthReport", () => ({
  MemoryHealthReport: ({ scope }: { scope: string }) => (
    <div data-testid="health-panel" data-scope={scope} />
  ),
}));

const mockUseParams = vi.fn();
const mockUseSearchParams = vi.fn();
const mockReplace = vi.fn();
const mockPush = vi.fn();
vi.mock("next/navigation", () => ({
  useParams: () => mockUseParams(),
  useSearchParams: () => mockUseSearchParams(),
  useRouter: () => ({ push: mockPush, replace: mockReplace }),
  usePathname: () => "/workspace/contexts/ctx-1",
}));

// useTranslations must return a stable identity — fetchContext's useCallback
// depends on `t`, and the page's data-load useEffect depends on fetchContext.
// A new t on every render would trigger an infinite re-fetch loop in the test.
const stableT = (k: string) => k;
vi.mock("next-intl", () => ({
  useTranslations: () => stableT,
}));

const mockUseAuth = vi.fn();
vi.mock("@/contexts/AuthContext", () => ({ useAuth: () => mockUseAuth() }));

const mockUseWorkspace = vi.fn();
vi.mock("@/contexts/WorkspaceContext", () => ({
  useWorkspace: () => mockUseWorkspace(),
}));

const mockUseMemoryContext = vi.fn();
vi.mock("@/contexts/MemoryContextContext", () => ({
  useMemoryContext: () => mockUseMemoryContext(),
}));

// Stub the lazy-loaded admin tab panels so happy-dom doesn't have to render
// d3 (graph) or fetch lists. We only care about which tab triggers / panels
// are present in the DOM, not what they contain.
vi.mock("@/components/contexts/OverviewTabPanel", () => ({
  OverviewTabPanel: () => <div data-testid="overview-panel" />,
}));
vi.mock("@/components/contexts/ConnectionsTabPanel", () => ({
  ConnectionsTabPanel: () => <div data-testid="connections-panel" />,
}));
vi.mock("@/components/contexts/SettingsTabPanel", () => ({
  SettingsTabPanel: () => <div data-testid="settings-panel" />,
}));
vi.mock("@/components/contexts/SearchSettingsSection", () => ({
  SearchSettingsSection: ({
    storeTurnsEnabled,
    sleepMode,
    isPrivate,
    isPublic,
  }: {
    storeTurnsEnabled?: boolean;
    sleepMode?: string;
    isPrivate?: boolean;
    isPublic?: boolean;
  }) => (
    <div
      data-testid="search-settings"
      data-store-turns={String(storeTurnsEnabled)}
      data-sleep-jobs-inputs={`${sleepMode}|${isPrivate}|${isPublic}`}
    />
  ),
}));
// #3091: the section's own behaviour is covered in StoreTurnsSection.test.tsx.
vi.mock("@/components/contexts/StoreTurnsSection", () => ({
  storeTurnsSectionHidden: (s: { enabled: boolean; disabled_reason: string | null } | null) =>
    s !== null && !s.enabled && s.disabled_reason === "deployment",
  StoreTurnsSection: ({ status }: { status: { enabled: boolean } | null }) => (
    <div data-testid="store-turns-section" data-enabled={String(status?.enabled)} />
  ),
}));
vi.mock("@/components/contexts/MembersSection", () => ({
  MembersSection: () => <div data-testid="members-section" />,
}));
// #2895: the Members tab's panel; its own behaviour is covered in
// ContextMembersTabPanel.test.tsx. The stub exposes the Settings switch.
vi.mock("@/components/contexts/ContextMembersTabPanel", () => ({
  ContextMembersTabPanel: ({ onOpenSettings }: { onOpenSettings: () => void }) => (
    <div data-testid="members-panel">
      <button type="button" onClick={onOpenSettings}>
        open-settings
      </button>
    </div>
  ),
}));
vi.mock("@/components/contexts/ProtectionSection", () => ({
  ProtectionSection: () => <div data-testid="protection-section" />,
}));
// #3101: the card's own behaviour is covered in SearchDiagnosisCard.test.tsx.
vi.mock("@/components/contexts/SearchDiagnosisCard", () => ({
  SearchDiagnosisCard: () => <div data-testid="search-diagnosis" />,
}));
vi.mock("@/components/contexts/GraphTabPanel", () => ({
  GraphTabPanel: () => <div data-testid="graph-panel" />,
}));

// next/dynamic is used only to lazy-load GraphTabPanel. Stub the dynamic
// loader to a no-op so happy-dom doesn't have to chase the import graph
// (and the page renders synchronously in the test).
vi.mock("next/dynamic", () => ({
  default: () => () => null,
}));

// ---------- Helpers ----------------------------------------------------------

type Role = "owner" | "admin" | "member" | "viewer";

function makeContext() {
  return {
    id: "ctx-1",
    workspace_id: "ws-1",
    name: "test-ctx",
    display_name: "Test Context",
    description: "",
    summary: "",
    usage_guide: "",
    is_private: true,
    is_public: false,
    is_default: false,
    is_locked: false,
    embedding_model: "small",
    resource_id: null,
    created_by: "user-1",
  };
}

function setupWithRole(role: Role, urlTab: string | null = null) {
  mockUseParams.mockReturnValue({ id: "ctx-1" });
  mockUseSearchParams.mockReturnValue(
    new URLSearchParams(urlTab ? `tab=${urlTab}` : ""),
  );
  mockUseAuth.mockReturnValue({ user: { id: "user-1" } });
  mockUseWorkspace.mockReturnValue({
    currentWorkspace: {
      id: "ws-1",
      plan_name: "pro",
      current_user_role: role,
    },
  });
  mockUseMemoryContext.mockReturnValue({ currentContext: null });
  mockGetContext.mockResolvedValue(makeContext());
  mockGetStoreTurns.mockResolvedValue(storeTurnsStatus());
}

/** #3091: a store_turns status as the server answers it. */
function storeTurnsStatus(overrides: Record<string, unknown> = {}) {
  return {
    enabled: false,
    send: false,
    reason: "off",
    type: "conversation",
    retention_days: 30,
    turn_retention_days: null,
    retention_default_days: 30,
    tombstone_grace_days: 7,
    changed_at: null,
    changed_by: null,
    turn_count: 0,
    unjudged_count: 0,
    unjudged_hold_days: 7,
    can_change: true,
    disabled_reason: null,
    notice: "",
    notice_version: "2",
    also_changed: [],
    ...overrides,
  };
}

/** A breakdown naming the given context ids (the caller's own contexts). */
function breakdownListing(...contextIds: string[]) {
  return {
    generated_at: "2026-11-11T00:00:00Z",
    overall_status: "ok",
    contexts: contextIds.map((id) => ({
      context_id: id,
      name: id,
      overall_status: "ok",
      sections: { consolidation: "ok", graph: "ok", retrieval: "ok" },
    })),
  };
}

// Default: the viewer did not create ctx-1, so no Health tab.
beforeEach(() => {
  mockGetContext.mockReset();
  mockGetStoreTurns.mockReset();
  mockGetSearchConfig.mockReset();
  mockGetSearchConfig.mockResolvedValue({});
  mockGetMemoryHealthBreakdown.mockReset();
  mockGetMemoryHealthBreakdown.mockResolvedValue(breakdownListing());
  mockUseParams.mockReset();
  mockUseSearchParams.mockReset();
  mockUseAuth.mockReset();
  mockUseWorkspace.mockReset();
  mockUseMemoryContext.mockReset();
  mockReplace.mockReset();
  mockPush.mockReset();
});

afterEach(() => {
  cleanup();
});

// ---------- Tests ------------------------------------------------------------

it.each(["feed", "stopping"])("explains %s management and disables context settings", async (mode) => {
  setupWithRole("owner", "settings");
  mockGetContext.mockResolvedValue({ ...makeContext(), feed_management_mode: mode });
  render(<ContextDetailPage />);
  expect(await screen.findByText("feedManaged.title")).toBeInTheDocument();
  expect(screen.getByText(mode === "stopping" ? "feedManaged.stopping" : "feedManaged.description")).toBeInTheDocument();
  expect(screen.getByTestId("settings-panel").closest("fieldset")).toBeDisabled();
});

it("keeps the search diagnosis readable on a feed-managed context (#3101)", async () => {
  setupWithRole("owner", "settings");
  mockGetContext.mockResolvedValue({ ...makeContext(), feed_management_mode: "feed" });
  render(<ContextDetailPage />);
  const card = await screen.findByTestId("search-diagnosis");
  expect(card.closest("fieldset")).toBeNull();
  expect(screen.getByTestId("settings-panel").closest("fieldset")).toBeDisabled();
});

describe("ContextDetailPage tab visibility (#398)", () => {
  it.each(["owner", "admin"] as const)(
    "shows all four tabs for %s",
    async (role) => {
      setupWithRole(role);
      render(<ContextDetailPage />);
      await waitFor(() =>
        expect(screen.getByText("tabs.overview")).toBeInTheDocument(),
      );
      expect(screen.getByText("tabs.connections")).toBeInTheDocument();
      expect(screen.getByText("tabs.graph")).toBeInTheDocument();
      expect(screen.getByText("tabs.settings")).toBeInTheDocument();
    },
  );

  it.each(["member", "viewer"] as const)(
    "offers ordinary tabs, but not allowlisted analyses, for %s",
    async (role) => {
      setupWithRole(role);
      render(<ContextDetailPage />);
      await waitFor(() =>
        expect(screen.getByText("tabs.overview")).toBeInTheDocument(),
      );
      expect(screen.getByRole("tab", { name: "tabs.connections" })).toBeInTheDocument();
      expect(screen.getByRole("tab", { name: "tabs.graph" })).toBeInTheDocument();
      expect(screen.getByRole("tab", { name: "tabs.settings" })).toBeInTheDocument();
    },
  );
});

describe("ContextDetailPage deep-link tab guard (#398)", () => {
  it("offers a verified member's workspace and keeps the context URL when switching", async () => {
    setupWithRole("owner", "settings");
    const other = { id: "other", name: "Project North", current_user_role: "admin" };
    const switchWorkspace = vi.fn().mockResolvedValue(undefined);
    const active = { ...mockUseWorkspace(), workspaces: [other], switchWorkspace };
    mockUseWorkspace.mockReturnValue(active);
    mockGetContext.mockResolvedValue({ ...makeContext(), workspace_id: "other" });
    const view = render(<ContextDetailPage />);
    expect(await screen.findByText("Project North")).toBeVisible();
    expect(screen.queryByText("failedToLoad")).not.toBeInTheDocument();
    expect(screen.queryByTestId("settings-panel")).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "switchWorkspace.action" }));
    await waitFor(() => expect(switchWorkspace).toHaveBeenCalledWith("other"));
    mockUseWorkspace.mockReturnValue({ ...active, currentWorkspace: other });
    view.rerender(<ContextDetailPage />);
    expect(await screen.findByTestId("settings-panel")).toBeInTheDocument();
    expect(mockPush).not.toHaveBeenCalled();
    expect(mockReplace).not.toHaveBeenCalled();
  });
  it("never mounts a restricted panel for a different workspace’s context", async () => {
    setupWithRole("owner", "settings");
    mockGetContext.mockResolvedValue({ ...makeContext(), workspace_id: "other" });
    render(<ContextDetailPage />);
    await screen.findByText("failedToLoad");
    expect(screen.queryByTestId("settings-panel")).toBeNull();
    expect(screen.queryByRole("tab")).toBeNull();
  });
  it.each(["member", "viewer"] as const)(
    "explains the role in place for %s with a settings deep link",
    async (role) => {
      setupWithRole(role, "settings");
      render(<ContextDetailPage />);
      await screen.findByText("admin");
      expect(screen.getByRole("tab", { name: "tabs.settings" })).toHaveAttribute("aria-selected", "true");
      expect(screen.queryByTestId("settings-panel")).toBeNull();
      expect(mockReplace).not.toHaveBeenCalled();
    },
  );

  it("tells a member which external reranker is in use (#3393)", async () => {
    mockGetSearchConfig.mockResolvedValue({
      external_reranker_provider: "cohere",
    });
    setupWithRole("member", "settings");
    render(<ContextDetailPage />);
    expect(await screen.findByText("externalRerankerInUse")).toBeInTheDocument();
    expect(mockGetSearchConfig).toHaveBeenCalledWith("ctx-1");
    expect(screen.queryByTestId("search-settings")).toBeNull();
  });

  it.each(["owner", "admin"] as const)(
    "does NOT snap URL away from ?tab=settings when %s lands on it",
    async (role) => {
      setupWithRole(role, "settings");
      render(<ContextDetailPage />);
      await waitFor(() =>
        expect(screen.getByText("tabs.overview")).toBeInTheDocument(),
      );
      // Admin/owner can stay on settings — no snap should fire. We only assert
      // that no replace call carries tab=overview (a tab=settings replace can
      // still occur if useTabParam promotes the URL — that's fine).
      const overviewSnaps = mockReplace.mock.calls.filter(
        (c) =>
          typeof c[0] === "string" && (c[0] as string).includes("tab=overview"),
      );
      expect(overviewSnaps.length).toBe(0);
    },
  );

  // On a hard reload `currentWorkspace` is null while WorkspaceContext
  // hydrates. Without the workspace-loaded guard, canSeeAdminTabs collapses
  // to false and the snap effect would clobber an admin's deep-link target
  // before their role resolves.
  it("does NOT snap URL while WorkspaceContext is still loading (currentWorkspace=null)", async () => {
    mockUseParams.mockReturnValue({ id: "ctx-1" });
    mockUseSearchParams.mockReturnValue(new URLSearchParams("tab=settings"));
    mockUseAuth.mockReturnValue({ user: { id: "user-1" } });
    mockUseWorkspace.mockReturnValue({ currentWorkspace: null });
    mockUseMemoryContext.mockReturnValue({ currentContext: null });
    mockGetContext.mockResolvedValue(makeContext());

    render(<ContextDetailPage />);
    expect(mockGetContext).not.toHaveBeenCalled();
    const overviewSnaps = mockReplace.mock.calls.filter(
      (c) =>
        typeof c[0] === "string" && (c[0] as string).includes("tab=overview"),
    );
    expect(overviewSnaps.length).toBe(0);
  });
});

describe("ContextDetailPage Health tab (#2764)", () => {
  it.each(["owner", "member"] as const)(
    "shows the Health tab to a %s who created the context, with the report for it",
    async (role) => {
      setupWithRole(role, "health");
      mockGetMemoryHealthBreakdown.mockResolvedValue(
        breakdownListing("other-ctx", "ctx-1"),
      );
      render(<ContextDetailPage />);
      const tab = await screen.findByRole("tab", { name: "tabLabel" });
      expect(tab).toHaveAttribute("aria-selected", "true");
      expect(screen.getByTestId("health-panel")).toHaveAttribute("data-scope", "ctx-1");
      expect(mockGetMemoryHealthBreakdown).toHaveBeenCalledTimes(1);
    },
  );

  it("shows no Health tab when the breakdown does not list the context", async () => {
    setupWithRole("owner");
    mockGetMemoryHealthBreakdown.mockResolvedValue(breakdownListing("other-ctx"));
    render(<ContextDetailPage />);
    await screen.findByRole("tab", { name: "tabs.overview" });
    await waitFor(() => expect(mockGetMemoryHealthBreakdown).toHaveBeenCalled());
    // Let the breakdown promise settle before asserting absence.
    await new Promise((r) => setTimeout(r, 0));
    expect(screen.queryByRole("tab", { name: "tabLabel" })).toBeNull();
  });

  it("falls back to the default tab on a ?tab=health deep link to someone else's context", async () => {
    setupWithRole("owner", "health");
    mockGetMemoryHealthBreakdown.mockResolvedValue(breakdownListing("other-ctx"));
    render(<ContextDetailPage />);
    await screen.findByRole("tab", { name: "tabs.overview" });
    await new Promise((r) => setTimeout(r, 0));
    expect(screen.getByRole("tab", { name: "tabs.overview" })).toHaveAttribute(
      "aria-selected",
      "true",
    );
    expect(screen.queryByTestId("health-panel")).toBeNull();
    expect(screen.queryByRole("tab", { name: "tabLabel" })).toBeNull();
  });

  it("shows no Health tab while the breakdown is still loading", async () => {
    setupWithRole("owner", "health");
    mockGetMemoryHealthBreakdown.mockReturnValue(new Promise(() => {}));
    render(<ContextDetailPage />);
    await screen.findByRole("tab", { name: "tabs.overview" });
    expect(screen.queryByRole("tab", { name: "tabLabel" })).toBeNull();
    expect(screen.queryByTestId("health-panel")).toBeNull();
  });

  it("renders the page without the tab and without an error when the breakdown fails", async () => {
    setupWithRole("owner");
    mockGetMemoryHealthBreakdown.mockRejectedValue(new Error("boom"));
    render(<ContextDetailPage />);
    await screen.findByRole("tab", { name: "tabs.overview" });
    await waitFor(() => expect(mockGetMemoryHealthBreakdown).toHaveBeenCalled());
    await new Promise((r) => setTimeout(r, 0));
    expect(screen.queryByRole("tab", { name: "tabLabel" })).toBeNull();
    expect(screen.queryByText("failedToLoad")).toBeNull();
    expect(screen.queryByText("boom")).toBeNull();
    expect(screen.getByTestId("overview-panel")).toBeInTheDocument();
  });
});

describe("ContextDetailPage Members tab (#2895)", () => {
  const ROLES = ["owner", "admin", "member", "viewer"] as const;

  it.each(ROLES)("shows the Members tab to %s, just before Settings", async (role) => {
    setupWithRole(role);
    render(<ContextDetailPage />);
    await screen.findByRole("tab", { name: "tabs.members" });
    const names = screen.getAllByRole("tab").map((tab) => tab.textContent);
    expect(names.slice(-2)).toEqual(["tabs.members", "tabs.settings"]);
  });

  it("keeps Members just before Settings when the Health tab is shown", async () => {
    setupWithRole("owner");
    mockGetMemoryHealthBreakdown.mockResolvedValue(breakdownListing("ctx-1"));
    render(<ContextDetailPage />);
    await screen.findByRole("tab", { name: "tabLabel" });
    const names = screen.getAllByRole("tab").map((tab) => tab.textContent);
    expect(names.slice(-3)).toEqual(["tabLabel", "tabs.members", "tabs.settings"]);
  });

  it.each(ROLES)("?tab=members opens the Members tab for %s", async (role) => {
    setupWithRole(role, "members");
    render(<ContextDetailPage />);
    expect(await screen.findByTestId("members-panel")).toBeInTheDocument();
    expect(screen.getByRole("tab", { name: "tabs.members" })).toHaveAttribute(
      "aria-selected",
      "true",
    );
    // The panel is the tab's content, not the admin-only role guidance.
    expect(screen.queryByText("admin")).toBeNull();
    const overviewSnaps = mockReplace.mock.calls.filter(
      (c) => typeof c[0] === "string" && (c[0] as string).includes("tab=overview"),
    );
    expect(overviewSnaps.length).toBe(0);
  });

  it("an unknown tab value still falls back to Overview", async () => {
    setupWithRole("viewer", "bogus");
    render(<ContextDetailPage />);
    expect(await screen.findByTestId("overview-panel")).toBeInTheDocument();
    expect(screen.getByRole("tab", { name: "tabs.overview" })).toHaveAttribute(
      "aria-selected",
      "true",
    );
    expect(screen.queryByTestId("members-panel")).toBeNull();
  });

  it.each(["owner", "admin"] as const)(
    "the Settings tab no longer contains the members section for %s",
    async (role) => {
      setupWithRole(role, "settings");
      mockGetContext.mockResolvedValue({ ...makeContext(), is_private: false });
      render(<ContextDetailPage />);
      expect(await screen.findByTestId("settings-panel")).toBeInTheDocument();
      expect(screen.queryByTestId("members-section")).toBeNull();
      expect(screen.queryByTestId("members-panel")).toBeNull();
    },
  );

  it("the panel's Settings button switches to the Settings tab", async () => {
    setupWithRole("owner", "members");
    render(<ContextDetailPage />);
    await screen.findByTestId("members-panel");
    fireEvent.click(screen.getByRole("button", { name: "open-settings" }));
    expect(mockReplace).toHaveBeenCalledWith("/workspace/contexts/ctx-1?tab=settings");
  });
});

describe("ContextDetailPage — store_turns (#3091)", () => {
  it("renders the section after the search settings and tells them its state", async () => {
    setupWithRole("owner", "settings");
    mockGetStoreTurns.mockResolvedValue(
      storeTurnsStatus({ enabled: true, send: true, reason: null }),
    );
    render(<ContextDetailPage />);
    const section = await screen.findByTestId("store-turns-section");
    await waitFor(() => expect(section.getAttribute("data-enabled")).toBe("true"));
    expect(
      screen.getByTestId("search-settings").getAttribute("data-store-turns"),
    ).toBe("true");
    expect(mockGetStoreTurns).toHaveBeenCalledWith("ctx-1");
  });

  it("tells the search settings what the Sleep jobs' state reads (#3245)", async () => {
    setupWithRole("owner", "settings");
    mockGetContext.mockResolvedValue({
      ...makeContext(),
      sleep_mode: "skip",
      is_private: false,
      is_public: true,
    });
    render(<ContextDetailPage />);
    const search = await screen.findByTestId("search-settings");
    expect(search.getAttribute("data-sleep-jobs-inputs")).toBe("skip|false|true");
  });

  it("keeps the protection section (lock and delete) last (#3144)", async () => {
    setupWithRole("owner", "settings");
    mockGetStoreTurns.mockResolvedValue(
      storeTurnsStatus({ enabled: true, send: true, reason: null }),
    );
    render(<ContextDetailPage />);
    const turns = await screen.findByTestId("store-turns-section");
    const search = screen.getByTestId("search-settings");
    const protection = screen.getByTestId("protection-section");
    const panel = protection.closest('[role="tabpanel"]');
    expect(panel).not.toBeNull();
    const sections = Array.from(panel!.querySelectorAll("[data-testid]")).map((el) =>
      el.getAttribute("data-testid"),
    );
    expect(sections[sections.length - 1]).toBe("protection-section");
    expect(
      search.compareDocumentPosition(turns) & Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();
  });

  it("leaves the section out where the deployment does not store turns", async () => {
    setupWithRole("owner", "settings");
    mockGetStoreTurns.mockResolvedValue(
      storeTurnsStatus({ can_change: false, disabled_reason: "deployment" }),
    );
    render(<ContextDetailPage />);
    await screen.findByTestId("search-settings");
    await waitFor(() => expect(mockGetStoreTurns).toHaveBeenCalled());
    await waitFor(() =>
      expect(screen.queryByTestId("store-turns-section")).toBeNull(),
    );
  });

  it("reads nothing for a role that cannot open the settings", async () => {
    setupWithRole("member", "settings");
    render(<ContextDetailPage />);
    await screen.findByText("tabs.settings");
    expect(mockGetStoreTurns).not.toHaveBeenCalled();
  });
});
