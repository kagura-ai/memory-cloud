/**
 * Sidebar × referral program (#3310): its card takes the place of the
 * beta-invite card, and nothing is asked before the dialog opens. A separate
 * file for the pass-through dropdown, as Sidebar.betaInvites.test.tsx.
 */
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

const mockGetReferral = vi.hoisted(() => vi.fn());
const mockGetInvites = vi.hoisted(() => vi.fn());
vi.mock("@/lib/api/referrals", () => ({
  getMyReferral: () => mockGetReferral(),
}));
vi.mock("@/lib/api/beta-invites", () => ({
  getMyBetaInvites: () => mockGetInvites(),
  createBetaInvite: vi.fn(),
  revokeBetaInvite: vi.fn(),
  reissueBetaInvite: vi.fn(),
}));

vi.mock("@/components/ui/dropdown-menu", () => {
  const Pass = ({ children }: { children?: React.ReactNode }) => (
    <>{children}</>
  );
  return {
    DropdownMenu: Pass,
    DropdownMenuTrigger: Pass,
    DropdownMenuContent: Pass,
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

// Keys with their namespace: the two features share key names.
vi.mock("next-intl", () => ({
  useLocale: () => "en",
  useTranslations: (ns: string) => (key: string) => `${ns}.${key}`,
}));
vi.mock("next/navigation", () => ({
  useRouter: () => ({ push: vi.fn() }),
  usePathname: () => "/workspace/dashboard",
  useSearchParams: () => new URLSearchParams(),
}));
vi.mock("@/contexts/AuthContext", () => ({
  useAuth: () => ({
    user: { id: "u1", name: "Test User", email: "t@example.com", role: "user" },
    logout: vi.fn(),
    isAuthenticated: true,
  }),
}));
let mockPlan = "free";
vi.mock("@/contexts/WorkspaceContext", () => ({
  useWorkspace: () => ({
    currentWorkspace: {
      id: "w1",
      name: "WS",
      current_user_role: "member",
      member_count: 1,
      plan_name: mockPlan,
    },
    currentWorkspaceId: "w1",
  }),
}));
vi.mock("@/hooks/usePlanFeatures", () => ({ usePlanFeatures: () => ({}) }));
vi.mock("@/lib/api/contexts", () => ({
  getContexts: vi.fn().mockResolvedValue({ contexts: [] }),
}));
vi.mock("@/lib/api/workspaces", () => ({
  checkOpenAIKeyStatus: vi.fn().mockResolvedValue({ has_key: true }),
}));
vi.mock("@/lib/api/base", async () => ({
  ...(await vi.importActual<typeof import("@/lib/api/base")>("@/lib/api/base")),
  apiClient: { get: vi.fn().mockResolvedValue({ version: "9.9.9" }) },
}));
vi.mock("@/components/workspaces/WorkspaceSwitcher", () => ({
  WorkspaceSwitcher: () => null,
}));
vi.mock("@/components/icons/KaguraLogo", () => ({ KaguraLogo: () => null }));

let mockFeatures: Record<string, boolean> | null;
vi.mock("@/hooks/useSystemFeatures", () => ({
  useSystemFeatures: () => mockFeatures,
  useSystemInfo: () => ({ features: mockFeatures ?? {} }),
}));

import { REFERRAL_CARD_DISMISS_KEY } from "@/components/referrals/ReferralCard";
import { Sidebar } from "./Sidebar";

const referralCard = () =>
  screen.queryByRole("button", { name: /referrals\.card\.title/ });
const inviteCard = () =>
  screen.queryByRole("button", { name: /betaInvites\.card\.title/ });
const entry = (ns: string) =>
  screen.queryByRole("menuitem", { name: new RegExp(`^${ns}\\.menuEntry`) });

beforeEach(() => {
  vi.clearAllMocks();
  window.localStorage.clear();
  mockPlan = "free";
  mockGetReferral.mockReturnValue(new Promise(() => {}));
  mockGetInvites.mockResolvedValue({
    quota: 4,
    used: 1,
    remaining: 3,
    invites: [],
  });
});

describe("Sidebar referral card (#3310)", () => {
  it.each([
    ["off", { referrals: false }],
    ["not sent by an older backend", { byok: true }],
    ["still loading", null],
  ])("shows and asks nothing while the flag is %s", async (_l, features) => {
    mockFeatures = features;
    render(<Sidebar />);
    await screen.findByText("Test User");
    expect(referralCard()).toBeNull();
    expect(entry("referrals")).toBeNull();
    expect(mockGetReferral).not.toHaveBeenCalled();
  });

  it.each(["free", "basic", "pro", "promax"])(
    "shows the card on the %s plan and reads the summary on open only",
    async (plan) => {
      mockPlan = plan;
      mockFeatures = { referrals: true };
      render(<Sidebar />);
      await waitFor(() => expect(referralCard()).not.toBeNull());
      expect(mockGetReferral).not.toHaveBeenCalled();
      fireEvent.click(referralCard()!);
      expect(
        await screen.findByRole("dialog", { name: "referrals.dialog.title" }),
      ).toBeVisible();
      expect(mockGetReferral).toHaveBeenCalledTimes(1);
    },
  );

  it("replaces the beta-invite card, whose menu entry stays", async () => {
    mockFeatures = { referrals: true, beta_invites: true };
    render(<Sidebar />);
    await waitFor(() => expect(mockGetInvites).toHaveBeenCalled());
    await waitFor(() => expect(referralCard()).not.toBeNull());
    expect(inviteCard()).toBeNull();
    expect(entry("betaInvites")).not.toBeNull();
  });

  it("leaves the beta-invite card alone while the program is off", async () => {
    mockFeatures = { referrals: false, beta_invites: true };
    render(<Sidebar />);
    await waitFor(() => expect(inviteCard()).not.toBeNull());
    expect(referralCard()).toBeNull();
  });

  it("keeps the dialog reachable from the account menu after ×", async () => {
    window.localStorage.setItem(REFERRAL_CARD_DISMISS_KEY, "true");
    mockFeatures = { referrals: true };
    render(<Sidebar />);
    await screen.findByText("Test User");
    expect(referralCard()).toBeNull();
    fireEvent.click(entry("referrals")!);
    expect(
      await screen.findByRole("dialog", { name: "referrals.dialog.title" }),
    ).toBeVisible();
  });
});
