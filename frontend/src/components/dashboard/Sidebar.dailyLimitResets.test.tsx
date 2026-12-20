/**
 * Sidebar × daily limit resets (#3260): the compact card sits above the
 * invite card and the account menu, reads the usage answer the capacity
 * banner asks for (no request of its own), and its "Use" opens the shared
 * confirmation outside the mobile drawer.
 */
import {
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

const mockGetMine = vi.hoisted(() => vi.fn());
vi.mock("@/lib/api/beta-invites", () => ({
  getMyBetaInvites: (...a: unknown[]) => mockGetMine(...a),
  createBetaInvite: vi.fn(),
  revokeBetaInvite: vi.fn(),
}));

vi.mock("@/components/ui/dropdown-menu", () => {
  const Pass = ({ children }: { children?: React.ReactNode }) => (
    <>{children}</>
  );
  return {
    DropdownMenu: Pass,
    DropdownMenuTrigger: Pass,
    DropdownMenuContent: ({ children }: { children?: React.ReactNode }) => (
      <div role="menu">{children}</div>
    ),
    DropdownMenuItem: ({
      children,
      onClick,
    }: {
      children?: React.ReactNode;
      onClick?: () => void;
    }) => (
      <div role="menuitem" onClick={onClick}>
        {children}
      </div>
    ),
    DropdownMenuLabel: Pass,
    DropdownMenuSeparator: () => <hr />,
    DropdownMenuSub: Pass,
    DropdownMenuSubTrigger: Pass,
    DropdownMenuSubContent: Pass,
  };
});

vi.mock("next-intl", () => ({
  useLocale: () => "en",
  useTranslations: () => (key: string, vars?: Record<string, unknown>) =>
    vars && Object.keys(vars).length > 0
      ? `${key}:${JSON.stringify(vars)}`
      : key,
}));

vi.mock("next/navigation", () => ({
  useRouter: () => ({ push: vi.fn() }),
  usePathname: () => "/workspace/dashboard",
  useSearchParams: () => new URLSearchParams(),
}));

const mockUser = {
  id: "u1",
  name: "Test User",
  email: "test@example.com",
  picture: "",
  role: "user" as "user" | "admin",
};
vi.mock("@/contexts/AuthContext", () => ({
  useAuth: () => ({ user: mockUser, logout: vi.fn(), isAuthenticated: true }),
}));

const mockRole = vi.hoisted(() => ({ value: "owner" }));
vi.mock("@/contexts/WorkspaceContext", () => ({
  useWorkspace: () => ({
    currentWorkspace: {
      id: "w1",
      name: "Test WS",
      current_user_role: mockRole.value,
      member_count: 1,
    },
    currentWorkspaceId: "w1",
  }),
}));

vi.mock("@/hooks/usePlanFeatures", () => ({
  usePlanFeatures: () => ({
    resources: true,
    connectors: true,
    public_contexts: true,
  }),
}));

vi.mock("@/lib/api/contexts", () => ({
  getContexts: vi.fn().mockResolvedValue({ contexts: [{ id: "c1" }] }),
}));

const mockGetUsage = vi.hoisted(() => vi.fn());
const mockPost = vi.hoisted(() => vi.fn());
vi.mock("@/lib/api/workspaces", () => ({
  checkOpenAIKeyStatus: vi.fn().mockResolvedValue({ has_key: true }),
  getWorkspaceUsageCurrent: (...a: unknown[]) => mockGetUsage(...a),
  postDailyLimitReset: (...a: unknown[]) => mockPost(...a),
}));
vi.mock("@/hooks/use-toast", () => ({ useToast: () => ({ toast: vi.fn() }) }));

vi.mock("@/lib/api/base", async () => ({
  ...(await vi.importActual<typeof import("@/lib/api/base")>("@/lib/api/base")),
  apiClient: { get: vi.fn().mockResolvedValue({ version: "9.9.9" }) },
}));

vi.mock("@/components/workspaces/WorkspaceSwitcher", () => ({
  WorkspaceSwitcher: () => <div data-testid="workspace-switcher" />,
}));

vi.mock("@/components/icons/KaguraLogo", () => ({
  KaguraLogo: () => <svg data-testid="kagura-logo" />,
}));

let mockFeatures: Record<string, boolean> | null = { beta_invites: true };
vi.mock("@/hooks/useSystemFeatures", () => ({
  useSystemFeatures: () => mockFeatures,
}));

import { CapacityLockBanner } from "@/components/common/CapacityLockBanner";
import { resetUsageCurrentStore } from "@/lib/usageCurrentStore";
import { Sidebar } from "./Sidebar";

const RESETS = {
  resets_left: 3,
  resets_total: 3,
  amount: 20,
  expires_at: "2026-09-25T12:00:00Z",
  extra_today: 0,
  can_use: true,
};
function usage(daily?: typeof RESETS) {
  return {
    plan: { memory_limit: 100 },
    usage: {
      memory_count: 10,
      workspaces: { used: 1, limit: 1, remaining: 0 },
    },
    capacity_lock: null,
    daily_limit_resets: daily,
  };
}
const card = () => screen.queryByTestId("daily-limit-resets-sidebar");
const inviteCard = () => screen.queryByRole("button", { name: /card\.title/ });

beforeEach(() => {
  vi.clearAllMocks();
  resetUsageCurrentStore();
  window.localStorage.clear();
  mockFeatures = { beta_invites: true };
  mockRole.value = "owner";
  mockGetMine.mockResolvedValue({
    quota: 4,
    used: 1,
    remaining: 3,
    invites: [],
  });
});

describe("Sidebar daily limit resets", () => {
  it("renders nothing without resets, and nothing while the usage is unknown", async () => {
    mockGetUsage.mockResolvedValue(usage(undefined));
    render(<Sidebar />);
    await waitFor(() => expect(inviteCard()).not.toBeNull());
    expect(card()).toBeNull();
    expect(mockGetUsage).toHaveBeenCalledTimes(1);
  });

  it("shares the banner's read: one usage request for both", async () => {
    mockGetUsage.mockResolvedValue(usage(RESETS));
    render(
      <>
        <CapacityLockBanner />
        <Sidebar />
      </>,
    );
    await waitFor(() => expect(card()).not.toBeNull());
    expect(mockGetUsage).toHaveBeenCalledTimes(1);
  });

  it("sits above the invite card and the account menu", async () => {
    mockGetUsage.mockResolvedValue(usage(RESETS));
    render(<Sidebar />);
    await waitFor(() => expect(card()).not.toBeNull());
    await waitFor(() => expect(inviteCard()).not.toBeNull());
    expect(
      card()!.compareDocumentPosition(inviteCard()!) &
        Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();
    expect(
      card()!.compareDocumentPosition(screen.getByText("Test User")) &
        Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();
  });

  it("opens the shared confirmation from the card", async () => {
    mockGetUsage.mockResolvedValue(usage(RESETS));
    render(<Sidebar />);
    await waitFor(() => expect(card()).not.toBeNull());
    fireEvent.click(within(card()!).getByRole("button", { name: "useButton" }));
    const dialog = await screen.findByRole("alertdialog");
    expect(within(dialog).getByText("confirmTitle")).toBeTruthy();
  });

  it("shows a member the count without a button", async () => {
    mockRole.value = "member";
    mockGetUsage.mockResolvedValue(usage(RESETS));
    render(<Sidebar />);
    await waitFor(() => expect(card()).not.toBeNull());
    expect(within(card()!).queryByRole("button")).toBeNull();
  });

  it("closes the mobile drawer and keeps the confirmation open", async () => {
    const original = window.matchMedia;
    window.matchMedia = (q: string) => ({
      ...original.call(window, q),
      matches: true,
      addEventListener: vi.fn(),
      removeEventListener: vi.fn(),
    });
    try {
      mockGetUsage.mockResolvedValue(usage(RESETS));
      render(<Sidebar />);
      fireEvent.click(screen.getByRole("button", { name: "toggleMenu" }));
      const drawer = await screen.findByRole("dialog");
      const button = await within(drawer).findByRole("button", {
        name: "useButton",
      });
      button.focus();
      expect(button).toHaveFocus();
      fireEvent.click(button);
      await screen.findByRole("alertdialog");
      await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
      expect(screen.getByRole("alertdialog")).toBeInTheDocument();
    } finally {
      window.matchMedia = original;
    }
  });
});
