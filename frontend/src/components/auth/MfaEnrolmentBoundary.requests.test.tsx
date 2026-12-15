/**
 * The set-up page asks the server only for what a held session may reach
 * (#3162): the allow-list of `ENROLMENT_ROUTES` plus the public
 * `/auth/config` and `/system/info`. Anything else would answer 403
 * `AUTH-311` at the gate. The real cards, account switcher and API client;
 * `fetch` records every path.
 */
import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { AuthContext, type AuthContextType } from "@/contexts/AuthContext";
import type { User } from "@/lib/auth/auth";
import { MfaEnrolmentBoundary } from "./MfaEnrolmentBoundary";

vi.mock("next/navigation", () => ({ usePathname: () => "/dashboard", useRouter: () => ({ push: vi.fn() }) }));
vi.mock("next-intl", () => ({ useTranslations: () => (key: string) => key }));
vi.mock("sonner", () => ({ toast: { info: vi.fn() } }));
vi.mock("@/hooks/use-toast", () => ({ useToast: () => ({ toast: vi.fn() }) }));

// The backend's ENROLMENT_ROUTES (backend/src/auth/sign_in_policy.py).
const ALLOWED = new Set([
  "GET /api/v1/auth/me",
  "GET /api/v1/auth/accounts",
  "POST /api/v1/auth/accounts/switch",
  "POST /api/v1/auth/mfa/setup",
  "POST /api/v1/auth/mfa/enable",
  "GET /api/v1/auth/passkeys",
  "POST /api/v1/auth/passkeys/register/options",
  "POST /api/v1/auth/passkeys/register/verify",
  "DELETE /api/v1/me/password",
  // Public.
  "GET /api/v1/auth/config",
  "GET /api/v1/system/info",
]);

const requested: string[] = [];

function answer(method: string, path: string): unknown {
  if (path === "/api/v1/auth/accounts") {
    return {
      accounts: [
        { user_id: "u-held", email: "h@example.test", name: "H", picture: null, is_active: true },
        { user_id: "u-other", email: "o@example.test", name: "O", picture: null, is_active: false },
      ],
    };
  }
  if (path === "/api/v1/auth/config") {
    return { password_login_enabled: true, google_oauth_enabled: true, github_oauth_enabled: false };
  }
  if (path === "/api/v1/auth/passkeys") return { keys: [], limit: 10 };
  if (path === "/api/v1/auth/mfa/setup") {
    return { secret: "JBSWY3DPEHPK3PXP", provisioning_uri: "otpauth://totp/x?secret=JBSWY3DPEHPK3PXP" };
  }
  if (path === "/api/v1/auth/mfa/enable") return { recovery_codes: ["a-b-c-d"] };
  if (path === "/api/v1/auth/passkeys/register/options") {
    return { challenge: "AAAA", user: { id: "AAAA", name: "h", displayName: "H" }, rp: { name: "x" }, pubKeyCredParams: [] };
  }
  if (method === "DELETE") return null;
  return {};
}

const HELD: User = {
  id: "u-held",
  email: "h@example.test",
  name: "H",
  has_password: true,
  auth_provider: "google",
  mfa_enrolment_required: true,
  mfa_enforced: true,
  mfa_password_removal_allowed: true,
};

beforeEach(() => {
  requested.length = 0;
  vi.stubGlobal("PublicKeyCredential", { isConditionalMediationAvailable: () => Promise.resolve(true) });
  Object.defineProperty(navigator, "credentials", {
    configurable: true,
    value: { create: vi.fn(async () => Promise.reject(new DOMException("closed", "NotAllowedError"))) },
  });
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string, init?: RequestInit) => {
      const method = init?.method ?? "GET";
      const path = new URL(url).pathname;
      requested.push(`${method} ${path}`);
      const body = answer(method, path);
      return body === null
        ? new Response(null, { status: 204 })
        : new Response(JSON.stringify(body), { status: 200, headers: { "content-type": "application/json" } });
    }),
  );
});
afterEach(() => vi.unstubAllGlobals());

describe("the set-up page's requests", () => {
  it("stay on the allow-list through mount, TOTP set-up, a passkey attempt and the password removal", async () => {
    const auth: AuthContextType = {
      user: HELD,
      isLoading: false,
      isAuthenticated: true,
      logout: vi.fn(async () => {}),
      refetchUser: vi.fn(async () => HELD),
      signInAgain: vi.fn(async () => {}),
      holdSignInAgain: vi.fn(() => () => {}),
    };
    render(
      <AuthContext.Provider value={auth}>
        <MfaEnrolmentBoundary>
          <p>the page</p>
        </MfaEnrolmentBoundary>
      </AuthContext.Provider>,
    );
    await waitFor(() => expect(requested).toContain("GET /api/v1/auth/passkeys"));
    await waitFor(() => expect(requested).toContain("GET /api/v1/auth/accounts"));

    // TOTP set-up.
    fireEvent.click(screen.getByRole("button", { name: "setup" }));
    const dialog = within(screen.getByRole("dialog"));
    fireEvent.change(dialog.getByLabelText("password"), { target: { value: "pw" } });
    await act(async () => fireEvent.click(dialog.getByRole("button", { name: "setup" })));
    fireEvent.change(await dialog.findByLabelText("code"), { target: { value: "123456" } });
    await act(async () => fireEvent.click(dialog.getByRole("button", { name: "enable" })));
    await dialog.findByText("a-b-c-d");
    fireEvent.click(dialog.getByRole("button", { name: "saved" }));

    // A passkey attempt, cancelled at the authenticator.
    await act(async () => fireEvent.click(screen.getByRole("button", { name: "add" })));
    await waitFor(() => expect(requested).toContain("POST /api/v1/auth/passkeys/register/options"));

    // The password removal.
    fireEvent.change(screen.getByLabelText("currentPassword"), { target: { value: "pw" } });
    await act(async () => fireEvent.click(screen.getByRole("button", { name: "removePassword" })));
    await waitFor(() => expect(requested).toContain("DELETE /api/v1/me/password"));

    expect(requested.filter((request) => !ALLOWED.has(request))).toEqual([]);
    expect(screen.queryByText("the page")).toBeNull();
  });
});
