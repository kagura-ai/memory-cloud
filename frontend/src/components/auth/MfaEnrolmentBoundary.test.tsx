/**
 * The second-step set-up page of REQUIRE_MFA_FOR_PASSWORD (#3162).
 *
 * The boundary is rendered under a real `AuthContext.Provider` with a value
 * the test controls; the two cards are probes that read `useAuth()` (so the
 * nested provider is what they see) and expose the passkey card's report.
 */
import { readdirSync, statSync } from "node:fs";
import { join, relative, sep } from "node:path";

import { act, fireEvent, render, screen } from "@testing-library/react";
import { useState, type ReactNode } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { AuthContext, useAuth, type AuthContextType } from "@/contexts/AuthContext";
import type { User } from "@/lib/auth/auth";
import { MFA_GATE_EXEMPT_PATHS, MfaEnrolmentBoundary } from "./MfaEnrolmentBoundary";

const { pathname, accounts, switchTo, removePassword, toastInfo, reportPasskeys } = vi.hoisted(
  () => ({
    pathname: { value: "/dashboard" },
    accounts: { value: [] as { user_id: string; email: string; name: string; is_active: boolean }[] },
    switchTo: vi.fn(),
    removePassword: vi.fn(),
    toastInfo: vi.fn(),
    reportPasskeys: { current: null as ((has: boolean) => void) | null },
  }),
);

vi.mock("next/navigation", () => ({ usePathname: () => pathname.value }));
vi.mock("next-intl", () => ({ useTranslations: () => (key: string) => key }));
vi.mock("sonner", () => ({ toast: { info: toastInfo } }));
vi.mock("@/hooks/use-toast", () => ({ useToast: () => ({ toast: vi.fn() }) }));
vi.mock("@/hooks/useAccountSwitcher", () => ({
  useAccountSwitcher: () => ({
    accounts: accounts.value,
    addableProviders: [],
    switchingTo: null,
    refresh: refreshAccounts,
    switchTo,
    addAccount: vi.fn(),
  }),
}));
const refreshAccounts = vi.fn(async () => {});
vi.mock("@/lib/auth/auth", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/auth/auth")>()),
  removePassword: (...args: unknown[]) => removePassword(...args),
}));
vi.mock("./MfaSettings", () => ({
  MfaSettings: () => {
    const { user } = useAuth();
    return <div data-testid="totp-card">{user ? `totp:${user.id}` : "totp:none"}</div>;
  },
}));
vi.mock("./PasskeySettings", () => ({
  default: ({ onAvailabilityChange }: { onAvailabilityChange: (has: boolean) => void }) => {
    reportPasskeys.current = onAvailabilityChange;
    return <div data-testid="passkey-card" />;
  },
}));

const HELD: User = {
  id: "u-held",
  email: "held@example.test",
  name: "Held",
  has_password: true,
  mfa_enrolment_required: true,
  mfa_enforced: true,
  mfa_password_removal_allowed: false,
};

interface Harness {
  setUser: (user: User | null) => void;
  auth: AuthContextType;
}

function renderGate(initial: User | null, overrides: Partial<AuthContextType> = {}) {
  const harness = {} as Harness;
  const auth: AuthContextType = {
    user: initial,
    isLoading: false,
    isAuthenticated: initial !== null,
    logout: vi.fn(async () => {}),
    refetchUser: vi.fn(async () => harness.auth.user),
    signInAgain: vi.fn(async () => {}),
    holdSignInAgain: vi.fn(() => vi.fn()),
    ...overrides,
  };
  harness.auth = auth;
  function Provider({ children }: { children: ReactNode }) {
    const [user, setUser] = useState<User | null>(initial);
    harness.setUser = (next) => act(() => setUser(next));
    harness.auth.user = user;
    return (
      <AuthContext.Provider value={{ ...auth, user, isAuthenticated: user !== null }}>
        {children}
      </AuthContext.Provider>
    );
  }
  render(
    <Provider>
      <MfaEnrolmentBoundary>
        <p>the page</p>
      </MfaEnrolmentBoundary>
    </Provider>,
  );
  return harness;
}

beforeEach(() => {
  pathname.value = "/dashboard";
  accounts.value = [];
  switchTo.mockReset();
  removePassword.mockReset();
  toastInfo.mockReset();
  refreshAccounts.mockClear();
  reportPasskeys.current = null;
  window.sessionStorage.clear();
});

describe("MfaEnrolmentBoundary", () => {
  it("does not mount the page while the session is held", () => {
    renderGate(HELD);
    expect(screen.queryByText("the page")).toBeNull();
    expect(screen.getByText("title")).toBeInTheDocument();
    expect(screen.getByTestId("totp-card")).toHaveTextContent("totp:u-held");
  });

  it("mounts the page when the flag is false", () => {
    renderGate({ ...HELD, mfa_enrolment_required: false });
    expect(screen.getByText("the page")).toBeInTheDocument();
  });

  it("stays until Continue, which a re-read user without the flag enables", () => {
    const harness = renderGate(HELD);
    const next = screen.getByRole("button", { name: "continue" });
    expect(next).toBeDisabled();
    harness.setUser({ ...HELD, mfa_enrolment_required: false });
    // Latched: the page does not mount by itself.
    expect(screen.queryByText("the page")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "continue" }));
    expect(screen.getByText("the page")).toBeInTheDocument();
  });

  it("re-reads the user once a passkey is registered, not on the card's first report", () => {
    const harness = renderGate(HELD);
    act(() => reportPasskeys.current?.(false));
    expect(harness.auth.refetchUser).not.toHaveBeenCalled();
    act(() => reportPasskeys.current?.(true));
    expect(harness.auth.refetchUser).toHaveBeenCalledTimes(1);
    act(() => reportPasskeys.current?.(true));
    expect(harness.auth.refetchUser).toHaveBeenCalledTimes(1);
  });

  it("keeps the cards (and the recovery codes) when a re-read answers sign in again", () => {
    const harness = renderGate(HELD);
    harness.setUser(null);
    // The nested provider still gives the cards the last user.
    expect(screen.getByTestId("totp-card")).toHaveTextContent("totp:u-held");
    expect(screen.getByRole("status")).toHaveTextContent("setUpSignInAgain");
    fireEvent.click(screen.getByRole("button", { name: "signInAgain" }));
    expect(harness.auth.signInAgain).toHaveBeenCalledTimes(1);
  });

  it("holds the sign-in-again answer while shown, and releases it after Continue", () => {
    const release = vi.fn();
    const hold = vi.fn(() => release);
    const harness = renderGate(HELD, { holdSignInAgain: hold });
    expect(hold).toHaveBeenCalledTimes(1);
    expect(release).not.toHaveBeenCalled();
    harness.setUser({ ...HELD, mfa_enrolment_required: false });
    fireEvent.click(screen.getByRole("button", { name: "continue" }));
    expect(release).toHaveBeenCalledTimes(1);
  });

  it.each([
    ["no other account", []],
    [
      "another account",
      [
        { user_id: "u-held", email: "held@example.test", name: "Held", is_active: true },
        { user_id: "u-other", email: "o@example.test", name: "Other", is_active: false },
      ],
    ],
  ])("signs out of the held account only (%s)", (_label, list) => {
    // The list is empty until it loads, and when it failed to: the backend
    // ends the session when the active account is the last one.
    accounts.value = list;
    const harness = renderGate(HELD);
    fireEvent.click(screen.getByRole("button", { name: "signOut" }));
    expect(harness.auth.logout).toHaveBeenCalledWith("current");
  });

  it("lets /login render after Sign out removed the last account", async () => {
    const harness: Harness = renderGate(HELD, {
      // As AuthProvider.logout: the user turns null, then /login is pushed.
      logout: vi.fn(async () => {
        harness.setUser(null);
        pathname.value = "/login";
      }),
    });
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "signOut" }));
    });
    expect(screen.getByText("the page")).toBeInTheDocument();
    expect(screen.queryByText("title")).toBeNull();
  });

  it("lets /login render after Sign in again", async () => {
    let finish: () => void = () => {};
    const harness: Harness = renderGate(HELD, {
      signInAgain: vi.fn(
        () =>
          new Promise<void>((resolve) => {
            finish = () => {
              pathname.value = "/login";
              resolve();
            };
          }),
      ),
    });
    harness.setUser(null);
    fireEvent.click(screen.getByRole("button", { name: "signInAgain" }));
    // Still held while it runs (the recovery codes may be on screen), and
    // neither exit can be pressed twice.
    expect(screen.getByTestId("totp-card")).toHaveTextContent("totp:u-held");
    expect(screen.getByRole("button", { name: "signInAgain" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "signOut" })).toBeDisabled();
    await act(async () => finish());
    expect(screen.getByText("the page")).toBeInTheDocument();
  });

  it("stays latched when a sign-out leaves the held account signed in", async () => {
    // session_ended false reloads the document; until then the user is unchanged.
    renderGate(HELD);
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "signOut" }));
    });
    expect(screen.queryByText("the page")).toBeNull();
  });

  it("offers the other accounts of the browser session", () => {
    accounts.value = [
      { user_id: "u-held", email: "held@example.test", name: "Held", is_active: true },
      { user_id: "u-other", email: "o@example.test", name: "Other", is_active: false },
    ];
    renderGate(HELD);
    expect(refreshAccounts).toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "switchTo" }));
    expect(switchTo).toHaveBeenCalledWith("u-other");
  });

  it("without removal allowed: the provider line and no form", () => {
    renderGate(HELD);
    expect(screen.getByText("providerHint")).toBeInTheDocument();
    expect(screen.queryByText("removePasswordTitle")).toBeNull();
  });

  it("with removal allowed: the form, then a re-read", async () => {
    removePassword.mockResolvedValue(undefined);
    const harness = renderGate({ ...HELD, mfa_password_removal_allowed: true });
    expect(screen.queryByText("providerHint")).toBeNull();
    fireEvent.change(screen.getByLabelText("currentPassword"), { target: { value: "pw" } });
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "removePassword" }));
    });
    expect(removePassword).toHaveBeenCalledWith("pw");
    expect(harness.auth.refetchUser).toHaveBeenCalledTimes(1);
  });

  it.each(MFA_GATE_EXEMPT_PATHS)("never holds %s", (path) => {
    pathname.value = path;
    renderGate(HELD);
    expect(screen.getByText("the page")).toBeInTheDocument();
  });

  it("says once why the previous account was signed out", () => {
    window.sessionStorage.setItem("kagura.heldAccountSignedOut", "1");
    renderGate({ ...HELD, mfa_enrolment_required: false });
    expect(toastInfo).toHaveBeenCalledWith("heldAccountSignedOut");
    expect(window.sessionStorage.getItem("kagura.heldAccountSignedOut")).toBeNull();
  });
});

// Every page outside the authenticated group, classified (#3162). A new page
// fails here until someone decides whether a held session may see it.
const NOT_EXEMPT = ["/", "/account/erasure/confirm", "/device", "/invite/[token]", "/join/[token]", "/login"];

function pages(dir: string): string[] {
  return readdirSync(dir).flatMap((name) => {
    const path = join(dir, name);
    if (statSync(path).isDirectory()) return name === "(authenticated)" ? [] : pages(path);
    return name === "page.tsx" ? [path] : [];
  });
}

describe("exempt pages", () => {
  it("classifies every page outside the authenticated group", () => {
    const app = join(__dirname, "..", "..", "app");
    const routes = pages(app).map((file) => {
      const route = relative(app, file).split(sep).slice(0, -1).join("/");
      return route ? `/${route}` : "/";
    });
    const classified = [...MFA_GATE_EXEMPT_PATHS, ...NOT_EXEMPT];
    expect(routes.filter((route) => !classified.includes(route))).toEqual([]);
    expect(classified.filter((route) => !routes.includes(route))).toEqual([]);
    expect(MFA_GATE_EXEMPT_PATHS.filter((route) => NOT_EXEMPT.includes(route))).toEqual([]);
  });
});
