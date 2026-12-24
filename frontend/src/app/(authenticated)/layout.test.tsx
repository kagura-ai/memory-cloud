/**
 * The (authenticated) layout's terms re-acceptance gate (#1665).
 *
 * Pinned: while /auth/me reports `terms_acceptance_required`, the dialog is
 * shown INSTEAD of the app, and its version comes from /auth/me itself — so
 * accepting works even when /system/info never answers.
 */

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";

const mockRefetchUser = vi.fn();
const mockLogout = vi.fn();
let mockUser: Record<string, unknown> | null = null;
vi.mock("@/contexts/AuthContext", () => ({
  useAuth: () => ({
    user: mockUser,
    isLoading: false,
    refetchUser: mockRefetchUser,
    logout: mockLogout,
  }),
}));

const mockAcceptTerms = vi.fn();
vi.mock("@/lib/auth/auth", () => ({
  acceptTerms: (...args: unknown[]) => mockAcceptTerms(...args),
}));

// /system/info never answers: the gate must not need it. An admin route
// (#2767) needs it, so a test may set the answer.
let mockSystemInfo: { features: Record<string, boolean> } | null = null;
vi.mock("@/hooks/useSystemFeatures", () => ({
  useSystemInfo: () => mockSystemInfo,
  useSystemFeatures: () => mockSystemInfo?.features ?? null,
  isSystemInfoUnavailable: () => false,
}));

vi.mock("@/i18n", () => ({
  useLocale: () => ({ locale: "en", setLocale: vi.fn() }),
}));

vi.mock("next-intl", () => ({
  useTranslations: () => (k: string) => k,
  useLocale: () => "en",
}));

let mockPathname = "/workspace/dashboard";
// One stable object per test, as the real hook returns between renders.
let mockSearchParams = new URLSearchParams();
const mockPush = vi.fn();
const mockReplace = vi.fn();
vi.mock("next/navigation", () => ({
  useRouter: () => ({ push: mockPush, replace: mockReplace }),
  usePathname: () => mockPathname,
  useSearchParams: () => mockSearchParams,
}));

const mockSwitchWorkspace = vi.fn();
let mockHasSelection = true;
let mockWorkspaces: {
  id: string;
  name?: string;
  current_user_role?: string;
  slot_suspended?: boolean;
}[] = [];
// The app behind the gate — must not mount while the gate is up.
vi.mock("@/contexts/WorkspaceContext", () => ({
  WorkspaceProvider: ({ children }: { children: React.ReactNode }) => (
    <div data-testid="app">{children}</div>
  ),
  useWorkspace: () => ({
    workspaces: mockWorkspaces,
    currentWorkspace: mockHasSelection ? mockWorkspaces[0] ?? null : null,
    loading: false,
    switchWorkspace: mockSwitchWorkspace,
  }),
}));
vi.mock("@/contexts/MemoryContextContext", () => ({
  MemoryContextProvider: ({ children }: { children: React.ReactNode }) => (
    <>{children}</>
  ),
}));
vi.mock("@/components/dashboard/Sidebar", () => ({ Sidebar: () => null }));
// #3264: where the layout mounts the one-time question (its own conditions
// are pinned in AnnouncementEmailsPrompt.test.tsx).
vi.mock("@/components/account/AnnouncementEmailsPrompt", () => ({
  AnnouncementEmailsPrompt: () => <div data-testid="announcement-prompt" />,
}));

const mockRedeemReferral = vi.fn();
vi.mock("@/lib/api/referrals", () => ({
  redeemReferral: (...args: unknown[]) => mockRedeemReferral(...args),
}));

import DashboardLayout from "./layout";
import { rememberReferralCode } from "@/lib/auth/referralCode";
import { resetSelectionPromptFallback } from "@/lib/navigation/workspaceManagement";
import { APPLICATION_RETURN_LOGIN_PATH } from "@/lib/navigation/applicationReturn";

beforeEach(() => {
  mockRefetchUser.mockReset();
  mockLogout.mockReset();
  mockSwitchWorkspace.mockReset().mockResolvedValue(undefined);
  mockHasSelection = true;
  mockAcceptTerms.mockReset();
  mockPathname = "/workspace/dashboard";
  mockSearchParams = new URLSearchParams();
  mockSystemInfo = null;
  mockWorkspaces = [{ id: "w1", current_user_role: "member" }];
  mockPush.mockClear();
  mockReplace.mockClear();
  mockUser = null;
  window.sessionStorage.clear();
  resetSelectionPromptFallback();
});

afterEach(() => {
  cleanup();
});

describe("(authenticated) layout — referral code kept across the sign-in (#3310)", () => {
  const show = () =>
    render(<DashboardLayout><p>page</p></DashboardLayout>);

  beforeEach(() => {
    window.localStorage.clear();
    mockRedeemReferral.mockReset().mockReturnValue(new Promise(() => {}));
    mockSystemInfo = { features: { referrals: true } };
    mockUser = {
      id: "u1",
      email: "u@example.test",
      name: "U",
      created_at: new Date().toISOString(),
    };
    rememberReferralCode("Friend_1");
  });

  it("is redeemed in the full layout", async () => {
    show();
    await waitFor(() => expect(mockRedeemReferral).toHaveBeenCalledWith("Friend_1"));
  });

  it("is redeemed for a new user who has no workspace yet", async () => {
    mockWorkspaces = [];
    mockHasSelection = false;
    mockPathname = "/workspace/settings/general";
    mockSearchParams = new URLSearchParams("create=true");
    show();
    await waitFor(() => expect(mockRedeemReferral).toHaveBeenCalledTimes(1));
  });

  it("waits behind the terms step", async () => {
    mockUser = { ...mockUser, terms_acceptance_required: true, terms_version: "v" };
    show();
    await screen.findByRole("dialog");
    expect(mockRedeemReferral).not.toHaveBeenCalled();
  });
});

describe("(authenticated) layout — terms re-acceptance gate (#1665)", () => {
  it("shows the dialog instead of the app and accepts the /auth/me version", async () => {
    mockUser = {
      id: "u1",
      email: "u@example.test",
      name: "U",
      terms_acceptance_required: true,
      terms_version: "2026-09",
    };
    mockAcceptTerms.mockResolvedValue({
      version: "2026-09",
      recorded: true,
      terms_acceptance_required: false,
    });
    mockRefetchUser.mockResolvedValue(undefined);

    render(
      <DashboardLayout>
        <p>page</p>
      </DashboardLayout>,
    );

    expect(await screen.findByRole("dialog")).toBeInTheDocument();
    expect(screen.queryByTestId("app")).toBeNull();
    expect(screen.queryByText("page")).toBeNull();

    fireEvent.click(screen.getByRole("checkbox", { name: /agreeToTerms/i }));
    const accept = screen.getByRole("button", { name: "accept" });
    expect(accept).not.toBeDisabled();
    fireEvent.click(accept);

    await waitFor(() => expect(mockRefetchUser).toHaveBeenCalledTimes(1));
    expect(mockAcceptTerms).toHaveBeenCalledWith("2026-09");
  });

  it("confirms a sole membership automatically before rendering the page", async () => {
    mockUser = { id: "u1", current_workspace_id: null };
    mockHasSelection = false;
    render(<DashboardLayout><p>protected page</p></DashboardLayout>);
    await waitFor(() => expect(mockSwitchWorkspace).toHaveBeenCalledWith("w1"));
    expect(screen.queryByText("selectWorkspace")).toBeNull();
    expect(screen.queryByText("protected page")).toBeNull();
  });

  it("allows a system admin to open platform users without any workspace", async () => {
    mockUser = { id: "u1", role: "admin" };
    mockPathname = "/admin/users";
    mockSystemInfo = { features: { system_admin: true } };
    mockWorkspaces = [];
    render(<DashboardLayout><p>platform users</p></DashboardLayout>);
    expect(await screen.findByText("platform users")).toBeInTheDocument();
    expect(mockPush).not.toHaveBeenCalled();
  });

  it("renders the app when no re-acceptance is required", async () => {
    mockUser = {
      id: "u1",
      email: "u@example.test",
      name: "U",
      terms_acceptance_required: false,
      terms_version: null,
    };

    render(
      <DashboardLayout>
        <p>page</p>
      </DashboardLayout>,
    );

    expect(await screen.findByText("page")).toBeInTheDocument();
    expect(screen.queryByRole("dialog")).toBeNull();
  });
});

describe("(authenticated) layout — scroll root and page padding (#3138)", () => {
  it("makes main the positioned scroll root with a stable gutter and one padding layer", async () => {
    mockUser = { id: "u1", email: "u@example.test", name: "U", terms_acceptance_required: false };
    render(
      <DashboardLayout>
        <p>page</p>
      </DashboardLayout>,
    );
    const main = (await screen.findByText("page")).closest("main");
    expect(main).not.toBeNull();
    // relative: sr-only and other absolute descendants stay inside main
    // instead of growing the document (the second scrollbar on Settings).
    expect(main).toHaveClass("relative", "overflow-y-auto", "[scrollbar-gutter:stable]");
    const inner = main!.firstElementChild as HTMLElement;
    expect(inner).toHaveClass("px-4", "sm:px-6");
    expect(inner).not.toHaveClass("container", "p-6");
  });
});

describe("(authenticated) layout — viewer landing (#2630)", () => {
  const signedIn = { id: "u1", email: "u@example.test", name: "U", terms_acceptance_required: false };

  it("sends a viewer who signs in to contexts, and explains the dashboard on a later menu click", async () => {
    mockUser = signedIn;
    mockWorkspaces = [{ id: "w1", current_user_role: "viewer" }];
    const { rerender } = render(<DashboardLayout><p>dashboard stats</p></DashboardLayout>);
    await waitFor(() => expect(mockReplace).toHaveBeenCalledWith("/workspace/contexts"));
    expect(screen.queryByText("dashboard stats")).toBeNull();

    mockPathname = "/workspace/contexts";
    rerender(<DashboardLayout><p>contexts list</p></DashboardLayout>);
    expect(await screen.findByText("contexts list")).toBeInTheDocument();

    // The sidebar's Dashboard link is a navigation inside the app, not a landing.
    mockReplace.mockClear();
    mockPathname = "/workspace/dashboard";
    rerender(<DashboardLayout><p>dashboard stats</p></DashboardLayout>);
    expect(await screen.findByText("member")).toBeInTheDocument();
    expect(screen.queryByText("dashboard stats")).toBeNull();
    expect(mockReplace).not.toHaveBeenCalled();
  });

  it("keeps a member's sign-in landing on the dashboard", async () => {
    mockUser = signedIn;
    render(<DashboardLayout><p>dashboard stats</p></DashboardLayout>);
    expect(await screen.findByText("dashboard stats")).toBeInTheDocument();
    expect(mockReplace).not.toHaveBeenCalled();
  });
});

describe("(authenticated) layout — Workspace management (#2919)", () => {
  const owner = {
    id: "u1",
    email: "u@example.test",
    name: "U",
    terms_acceptance_required: false,
    current_workspace_id: "w1",
  };
  const twoOwned = [
    { id: "w1", name: "Personal", current_user_role: "owner", slot_suspended: true },
    { id: "w2", name: "Research", current_user_role: "owner" },
  ];

  it("exempts exactly /profile/workspaces from the selection screen", async () => {
    mockUser = owner;
    mockHasSelection = false;
    mockWorkspaces = twoOwned;
    mockPathname = "/profile/workspaces";
    const { rerender } = render(<DashboardLayout><p>management page</p></DashboardLayout>);
    expect(await screen.findByText("management page")).toBeInTheDocument();
    expect(screen.queryByText("selectWorkspace")).toBeNull();

    // /profile itself is not exempt.
    mockPathname = "/profile";
    rerender(<DashboardLayout><p>account settings</p></DashboardLayout>);
    expect(await screen.findByText("selectWorkspace")).toBeInTheDocument();
    expect(screen.queryByText("account settings")).toBeNull();
  });

  it("keeps the zero-workspace redirect on the management page", async () => {
    mockUser = owner;
    mockWorkspaces = [];
    mockPathname = "/profile/workspaces";
    render(<DashboardLayout><p>management page</p></DashboardLayout>);
    await waitFor(() =>
      expect(mockPush).toHaveBeenCalledWith("/workspace/settings/general?create=true"),
    );
  });

  it("auto-select skips a suspended sole membership and shows it disabled", async () => {
    mockUser = { ...owner, current_workspace_id: null };
    mockHasSelection = false;
    mockWorkspaces = [{ id: "w9", name: "Club", current_user_role: "member", slot_suspended: true }];
    render(<DashboardLayout><p>protected page</p></DashboardLayout>);
    expect(await screen.findByText("selectWorkspace")).toBeInTheDocument();
    expect(mockSwitchWorkspace).not.toHaveBeenCalled();
    expect(screen.getByRole("button", { name: /Club/ })).toBeDisabled();
    expect(screen.getByText("card.askOwner")).toBeInTheDocument();
  });

  it("the selection screen links an owner's suspended workspace to the page and keeps the others selectable", async () => {
    mockUser = owner;
    mockHasSelection = false;
    mockWorkspaces = twoOwned;
    render(<DashboardLayout><p>protected page</p></DashboardLayout>);
    expect(await screen.findByText("selectWorkspace")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /Personal/ })).toBeDisabled();
    expect(screen.getByRole("link", { name: "card.manage" })).toHaveAttribute(
      "href",
      "/profile/workspaces",
    );
    fireEvent.click(screen.getByRole("button", { name: /Personal/ }));
    expect(mockSwitchWorkspace).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: /Research/ }));
    await waitFor(() => expect(mockSwitchWorkspace).toHaveBeenCalledWith("w2"));
  });

  it("sends an owner who must choose to the page once per browser session", async () => {
    mockUser = { ...owner, workspace_selection_required: true };
    const first = render(<DashboardLayout><p>dashboard</p></DashboardLayout>);
    await waitFor(() => expect(mockPush).toHaveBeenCalledWith("/profile/workspaces"));
    expect(mockPush).toHaveBeenCalledTimes(1);
    first.unmount();

    // A later sign-in landing (same browser session) is not redirected again.
    mockPush.mockClear();
    render(<DashboardLayout><p>dashboard</p></DashboardLayout>);
    expect(await screen.findByText("dashboard")).toBeInTheDocument();
    expect(mockPush).not.toHaveBeenCalled();
  });

  it("does not redirect from platform administration", async () => {
    mockUser = { ...owner, role: "admin", workspace_selection_required: true };
    mockSystemInfo = { features: { system_admin: true } };
    mockPathname = "/admin/users";
    render(<DashboardLayout><p>platform users</p></DashboardLayout>);
    expect(await screen.findByText("platform users")).toBeInTheDocument();
    expect(mockPush).not.toHaveBeenCalledWith("/profile/workspaces");
  });

  it("redirects once the terms are accepted, not before", async () => {
    mockUser = { ...owner, terms_acceptance_required: true, terms_version: "2026-09", workspace_selection_required: true };
    const { rerender } = render(<DashboardLayout><p>dashboard</p></DashboardLayout>);
    expect(await screen.findByRole("dialog")).toBeInTheDocument();
    expect(mockPush).not.toHaveBeenCalled();

    // /auth/me after accepting.
    mockUser = { ...owner, terms_acceptance_required: false, workspace_selection_required: true };
    rerender(<DashboardLayout><p>dashboard</p></DashboardLayout>);
    await waitFor(() => expect(mockPush).toHaveBeenCalledWith("/profile/workspaces"));
    expect(mockPush).toHaveBeenCalledTimes(1);
  });

  it("prompts a second account signed in in the same tab too", async () => {
    mockUser = { ...owner, workspace_selection_required: true };
    const first = render(<DashboardLayout><p>dashboard</p></DashboardLayout>);
    await waitFor(() => expect(mockPush).toHaveBeenCalledWith("/profile/workspaces"));
    first.unmount();
    mockPush.mockClear();

    mockUser = { ...owner, id: "u2", workspace_selection_required: true };
    render(<DashboardLayout><p>dashboard</p></DashboardLayout>);
    await waitFor(() => expect(mockPush).toHaveBeenCalledWith("/profile/workspaces"));
    expect(mockPush).toHaveBeenCalledTimes(1);
  });

  it("the selection screen always offers signing out, so a member with only a suspended workspace is not stuck", async () => {
    mockUser = { ...owner, current_workspace_id: null };
    mockHasSelection = false;
    mockWorkspaces = [{ id: "w9", name: "Club", current_user_role: "member", slot_suspended: true }];
    mockLogout.mockResolvedValue(undefined);
    render(<DashboardLayout><p>protected page</p></DashboardLayout>);
    fireEvent.click(await screen.findByRole("button", { name: "logOut" }));
    await waitFor(() => expect(mockLogout).toHaveBeenCalledWith("all"));
  });

  it("on the page itself: no redirect, and it counts as this session's prompt", async () => {
    mockUser = { ...owner, workspace_selection_required: true };
    mockPathname = "/profile/workspaces";
    const first = render(<DashboardLayout><p>management page</p></DashboardLayout>);
    expect(await screen.findByText("management page")).toBeInTheDocument();
    first.unmount();
    mockPathname = "/workspace/dashboard";
    render(<DashboardLayout><p>dashboard</p></DashboardLayout>);
    expect(await screen.findByText("dashboard")).toBeInTheDocument();
    expect(mockPush).not.toHaveBeenCalled();
  });

  it("without sessionStorage it still redirects only once per page load", async () => {
    const getItem = vi
      .spyOn(Storage.prototype, "getItem")
      .mockImplementation(() => {
        throw new Error("blocked");
      });
    try {
      mockUser = { ...owner, workspace_selection_required: true };
      const first = render(<DashboardLayout><p>dashboard</p></DashboardLayout>);
      await waitFor(() => expect(mockPush).toHaveBeenCalledWith("/profile/workspaces"));
      first.unmount();
      mockPush.mockClear();
      render(<DashboardLayout><p>dashboard</p></DashboardLayout>);
      expect(await screen.findByText("dashboard")).toBeInTheDocument();
      expect(mockPush).not.toHaveBeenCalled();
    } finally {
      getItem.mockRestore();
    }
  });
});

describe("(authenticated) layout — signed-out arrival from the application (#2950)", () => {
  it("a signed-out arrival goes to the constant login path", async () => {
    mockUser = null;
    mockPathname = "/workspace/settings/plan";
    mockSearchParams = new URLSearchParams("return=kagura-public");
    render(<DashboardLayout><p>plan page</p></DashboardLayout>);
    await waitFor(() => expect(mockPush).toHaveBeenCalledWith(APPLICATION_RETURN_LOGIN_PATH));
    expect(APPLICATION_RETURN_LOGIN_PATH).toBe(
      "/login?return_to=%2Fworkspace%2Fsettings%2Fplan%3Freturn%3Dkagura-public",
    );
    expect(mockPush).toHaveBeenCalledTimes(1);
    expect(screen.queryByText("plan page")).toBeNull();
  });

  it("signing out on the arrival URL goes to /login", async () => {
    // The parameter stays in the address bar whenever the notice may not show
    // (no address set, not the canonical owner). Signing out there is not an
    // arrival: the next sign-in goes where it always went.
    mockUser = { id: "u1", email: "u@example.test", name: "U", terms_acceptance_required: false };
    mockPathname = "/workspace/settings/plan";
    mockSearchParams = new URLSearchParams("return=kagura-public");
    const { rerender } = render(<DashboardLayout><p>plan page</p></DashboardLayout>);
    expect(await screen.findByTestId("app")).toBeInTheDocument();
    expect(mockPush).not.toHaveBeenCalledWith("/login");
    expect(mockPush).not.toHaveBeenCalledWith(APPLICATION_RETURN_LOGIN_PATH);

    mockUser = null;
    rerender(<DashboardLayout><p>plan page</p></DashboardLayout>);
    await waitFor(() => expect(mockPush).toHaveBeenCalledWith("/login"));
    expect(mockPush).not.toHaveBeenCalledWith(APPLICATION_RETURN_LOGIN_PATH);
  });

  it.each([
    ["the plan page without the parameter", "/workspace/settings/plan", ""],
    ["another value", "/workspace/settings/plan", "return=other"],
    ["a repeated parameter", "/workspace/settings/plan", "return=kagura-public&return=kagura-public"],
    ["another page with the parameter", "/workspace/dashboard", "return=kagura-public"],
    ["a payment return", "/workspace/settings/plan", "session_id=cs_test_123&changed=1"],
  ])("any other signed-out path goes to /login (%s)", async (_label, path, query) => {
    mockUser = null;
    mockPathname = path;
    mockSearchParams = new URLSearchParams(query);
    render(<DashboardLayout><p>page</p></DashboardLayout>);
    await waitFor(() => expect(mockPush).toHaveBeenCalledWith("/login"));
    expect(mockPush).toHaveBeenCalledTimes(1);
  });
});

describe("(authenticated) layout — announcement email question (#3264)", () => {
  const asked = {
    id: "u1",
    email: "u@example.test",
    name: "U",
    terms_acceptance_required: false,
    current_workspace_id: "w1",
    announcement_prompt_version: "2026-11",
  };

  it("is mounted in the full layout", async () => {
    mockUser = asked;
    render(<DashboardLayout><p>dashboard</p></DashboardLayout>);
    expect(await screen.findByText("dashboard")).toBeInTheDocument();
    expect(screen.getByTestId("announcement-prompt")).toBeInTheDocument();
  });

  it("is not mounted behind the terms step, and is once the terms are accepted", async () => {
    mockUser = { ...asked, terms_acceptance_required: true, terms_version: "2026-09" };
    const { rerender } = render(<DashboardLayout><p>dashboard</p></DashboardLayout>);
    expect(await screen.findByRole("dialog")).toBeInTheDocument();
    expect(screen.queryByTestId("announcement-prompt")).toBeNull();

    mockUser = asked;
    rerender(<DashboardLayout><p>dashboard</p></DashboardLayout>);
    expect(await screen.findByTestId("announcement-prompt")).toBeInTheDocument();
  });

  it("is not mounted on the workspace creation form", async () => {
    mockUser = asked;
    mockWorkspaces = [];
    mockPathname = "/workspace/settings/general";
    mockSearchParams = new URLSearchParams("create=true");
    render(<DashboardLayout><p>create form</p></DashboardLayout>);
    expect(await screen.findByText("create form")).toBeInTheDocument();
    expect(screen.queryByTestId("announcement-prompt")).toBeNull();
  });

  it("is not mounted behind the workspace selection screen", async () => {
    mockUser = asked;
    mockHasSelection = false;
    mockWorkspaces = [
      { id: "w1", name: "Personal", current_user_role: "owner" },
      { id: "w2", name: "Research", current_user_role: "owner" },
    ];
    render(<DashboardLayout><p>dashboard</p></DashboardLayout>);
    expect(await screen.findByText("selectWorkspace")).toBeInTheDocument();
    expect(screen.queryByTestId("announcement-prompt")).toBeNull();
  });
});
