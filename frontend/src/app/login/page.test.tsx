/**
 * Tests for LoginPage MFA Enter-key submit (Issue #484).
 *
 * The MFA TOTP form is a single-input form with a conditionally-disabled
 * submit button — browsers may suppress implicit form submission on Enter
 * when the button is disabled at keypress time. The component handles
 * Enter explicitly via onKeyDown; these tests guard that handler.
 */

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";

import { AuthProvider } from "@/contexts/AuthContext";
import { ApiError } from "@/lib/api/base";
import en from "@/messages/en.json";
import ja from "@/messages/ja.json";
import { rememberReferralCode } from "@/lib/auth/referralCode";
import LoginPage from "./page";

// ---------- Mocks ------------------------------------------------------------

const mockGetAuthConfig = vi.fn();
const mockLoginWithPassword = vi.fn();
const mockVerifyMfa = vi.fn();
const mockGetAuthUrl = vi.fn();
const mockGetGitHubAuthUrl = vi.fn();
// #1594: the session check. The real AuthProvider (mounted in the root layout,
// so it wraps /login in the app) calls this once on mount — GET /auth/me.
const mockGetCurrentUser = vi.fn();

vi.mock("@/lib/auth/auth", () => ({
  getAuthUrl: (...args: unknown[]) => mockGetAuthUrl(...args),
  getGitHubAuthUrl: (...args: unknown[]) => mockGetGitHubAuthUrl(...args),
  getAuthConfig: (...args: unknown[]) => mockGetAuthConfig(...args),
  loginWithPassword: (...args: unknown[]) => mockLoginWithPassword(...args),
  verifyMfa: (...args: unknown[]) => mockVerifyMfa(...args),
  getCurrentUser: (...args: unknown[]) => mockGetCurrentUser(...args),
  logout: vi.fn(),
}));

// #1594: the real guard, unless a test flips `enabled` to simulate a guard that
// lets a hostile value through — that is how the forward's own same-origin
// resolution gets exercised. Reset in beforeEach.
const safeReturnToBypass = { enabled: false };
vi.mock("@/lib/auth/safeReturnTo", async (importOriginal) => {
  const actual =
    await importOriginal<typeof import("@/lib/auth/safeReturnTo")>();
  return {
    safeReturnTo: (value: string | null | undefined, origin: string) =>
      safeReturnToBypass.enabled
        ? (value ?? undefined)
        : actual.safeReturnTo(value, origin),
  };
});

// Stable like the real useTranslations(): the auth-config effect lists `t` in
// its dependency array, so a fresh function per render would re-run it and
// reset the password-form toggle right after a click (#1677).
const mockT = (k: string) => k;
vi.mock("next-intl", () => ({
  useTranslations: () => mockT,
}));

const mockPush = vi.fn();
const mockReplace = vi.fn();
// Stable router object, like the real useRouter(): the #1594 forward effect
// lists `router` in its dependency array, so a fresh object per render would
// re-run it and make the replace() call counts below meaningless.
const mockRouter = { push: mockPush, replace: mockReplace };
// Stable URLSearchParams instance — LoginPage's useEffect lists `searchParams`
// in its dependency array, so a fresh instance per render would re-run the
// effect (and getAuthConfig() / state updates) unnecessarily during tests.
const mockSearchParams = new URLSearchParams();
// #1594: lets a test hold useSearchParams() suspended — as it is while the
// prerendered page hydrates — so the Suspense fallback stays on screen.
const searchParamsSuspense = { pending: null as Promise<never> | null };
vi.mock("next/navigation", () => ({
  useRouter: () => mockRouter,
  useSearchParams: () => {
    if (searchParamsSuspense.pending) throw searchParamsSuspense.pending;
    return mockSearchParams;
  },
}));

// #1655: the invite entry shows only when the deployment reports
// `features.beta_invites`. Reset in beforeEach.
let mockFeatures: Record<string, boolean> | null = null;
// #1665: the terms version /system/info reports; null = not recorded.
let mockTermsVersion: string | null = null;
// #1665: true = /system/info has not answered yet (the hook returns null).
let mockSystemInfoPending = false;
vi.mock("@/hooks/useSystemFeatures", () => ({
  useSystemFeatures: () => mockFeatures,
  useSystemInfo: () =>
    mockSystemInfoPending
      ? null
      : { features: mockFeatures ?? {}, terms_version: mockTermsVersion },
}));

vi.mock("@/components/LanguageSelector", () => ({
  LanguageSelector: () => null,
}));

// ---------- Helpers ----------------------------------------------------------

const SESSION_TOKEN = "mfa-session-token-stub";

const SIGNED_IN_USER = {
  id: "user-1",
  email: "user@example.com",
  name: "Signed-in User",
};

/**
 * Render /login the way the app does: inside the real AuthProvider, which the
 * root layout mounts around every page. The page reads the session from that
 * provider (#1594), so every test goes through this helper.
 */
function renderLogin() {
  return render(
    <AuthProvider>
      <LoginPage />
    </AuthProvider>,
  );
}

beforeEach(() => {
  mockGetAuthConfig.mockReset();
  mockLoginWithPassword.mockReset();
  mockVerifyMfa.mockReset();
  mockGetAuthUrl.mockReset();
  mockGetGitHubAuthUrl.mockReset();
  mockGetCurrentUser.mockReset();
  mockPush.mockReset();
  mockReplace.mockReset();
  safeReturnToBypass.enabled = false;
  mockFeatures = null;
  mockTermsVersion = null;
  mockSystemInfoPending = false;
  searchParamsSuspense.pending = null;
  // Clear URL params between tests so return_to from one test doesn't bleed
  for (const key of [...mockSearchParams.keys()]) {
    mockSearchParams.delete(key);
  }

  // Signed out by default (#1594): GET /auth/me answers 401, which
  // getCurrentUser() reports as null — the ordinary /login visitor. Shared
  // here so the pre-#1594 tests below reach the form without each one
  // restating it; the "live session" block overrides it per test.
  mockGetCurrentUser.mockResolvedValue(null);

  mockGetAuthConfig.mockResolvedValue({
    password_login_enabled: true,
    google_oauth_enabled: false,
    github_oauth_enabled: false,
  });
  mockLoginWithPassword.mockResolvedValue({
    mfa_required: true,
    mfa_session_token: SESSION_TOKEN,
  });
});

afterEach(() => {
  cleanup();
  // The session-check timeout test (#1594) installs fake timers.
  vi.useRealTimers();
  vi.restoreAllMocks();
});

/** Drive password → MFA-required transition and return the totp Input. */
async function reachMfaForm(): Promise<HTMLInputElement> {
  renderLogin();

  // Wait for auth config to resolve and admin password form to render.
  const loginIdInput = (await screen.findByLabelText(
    "loginId",
  )) as HTMLInputElement;
  const passwordInput = (await screen.findByLabelText(
    "password",
  )) as HTMLInputElement;

  fireEvent.change(loginIdInput, { target: { value: "admin@example.com" } });
  fireEvent.change(passwordInput, { target: { value: "hunter2" } });

  // Tick the terms checkbox (sign-in button is gated on it).
  // Use name-scoped query to survive future renders that add a second checkbox
  // (e.g. the OAuth-path terms checkbox in the same component tree).
  const termsCheckbox = screen.getByRole("checkbox", {
    name: /agreeToTerms/i,
  }) as HTMLInputElement;
  fireEvent.click(termsCheckbox);

  // Submit password form.
  const signInButton = screen.getByRole("button", { name: "signIn" });
  fireEvent.click(signInButton);

  // Wait for MFA form to appear.
  return (await screen.findByLabelText("totpCode")) as HTMLInputElement;
}

// ---------- Tests ------------------------------------------------------------

describe("LoginPage MFA form — Enter key submit (#484)", () => {
  it("submits MFA verify when Enter is pressed after a 6-digit TOTP entry", async () => {
    mockVerifyMfa.mockResolvedValue({ redirect_url: null });

    const totpInput = await reachMfaForm();
    fireEvent.change(totpInput, { target: { value: "123456" } });
    fireEvent.keyDown(totpInput, { key: "Enter" });

    await waitFor(() => {
      expect(mockVerifyMfa).toHaveBeenCalledTimes(1);
    });
    expect(mockVerifyMfa).toHaveBeenCalledWith(
      SESSION_TOKEN,
      "123456",
      undefined,
    );
  });

  it("waits for IME confirmation and submits pasted full-width digits as ASCII", async () => {
    mockVerifyMfa.mockResolvedValue({ redirect_url: null });
    const input = await reachMfaForm();
    expect(input).toHaveAttribute("inputmode", "numeric");
    expect(input).not.toHaveAttribute("maxlength");
    fireEvent.compositionStart(input);
    fireEvent.change(input, { target: { value: "　１２３ ４５６　" } });
    fireEvent.keyDown(input, { key: "Enter", isComposing: true, keyCode: 229 });
    expect(mockVerifyMfa).not.toHaveBeenCalled();
    fireEvent.compositionEnd(input);
    fireEvent.keyDown(input, { key: "Enter" });
    await waitFor(() => expect(mockVerifyMfa).toHaveBeenCalledWith(SESSION_TOKEN, "123456", undefined));
  });

  it("accepts a full single-use recovery code on the MFA form", async () => {
    mockVerifyMfa.mockResolvedValue({ redirect_url: null });
    const input = await reachMfaForm();
    const code = "deadbeef-cafebabe-12345678-a0123456";
    fireEvent.click(screen.getByRole("button", { name: "useRecoveryCode" }));
    expect(input).toHaveAttribute("inputmode", "text");
    fireEvent.change(input, { target: { value: " " + code + " " } });
    fireEvent.keyDown(input, { key: "Enter" });
    await waitFor(() => expect(mockVerifyMfa).toHaveBeenCalledWith(SESSION_TOKEN, code, undefined));
  });

  it("does NOT submit when Enter is pressed with fewer than 6 digits", async () => {
    mockVerifyMfa.mockResolvedValue({ redirect_url: null });

    const totpInput = await reachMfaForm();
    fireEvent.change(totpInput, { target: { value: "12345" } });
    fireEvent.keyDown(totpInput, { key: "Enter" });

    expect(mockVerifyMfa).not.toHaveBeenCalled();
  });

  it("does NOT re-submit when Enter is pressed while verify is in flight", async () => {
    // verifyMfa returns a pending promise so loadingAction stays "mfa".
    let resolveVerify!: (v: { redirect_url: string | null }) => void;
    mockVerifyMfa.mockImplementation(
      () =>
        new Promise((resolve) => {
          resolveVerify = resolve;
        }),
    );

    const totpInput = await reachMfaForm();
    fireEvent.change(totpInput, { target: { value: "123456" } });
    fireEvent.keyDown(totpInput, { key: "Enter" });

    await waitFor(() => {
      expect(mockVerifyMfa).toHaveBeenCalledTimes(1);
    });

    fireEvent.keyDown(totpInput, { key: "Enter" });
    expect(mockVerifyMfa).toHaveBeenCalledTimes(1);

    resolveVerify({ redirect_url: null });
  });
});

// ---------- return_to integration — safeReturnTo validation (#772) -----------

/**
 * Drive the password login form to submission and return the call args passed
 * to mockLoginWithPassword. The caller is responsible for setting up
 * mockSearchParams and mockLoginWithPassword before calling this helper.
 */
async function submitPasswordLogin(): Promise<unknown[]> {
  renderLogin();

  const loginIdInput = (await screen.findByLabelText(
    "loginId",
  )) as HTMLInputElement;
  const passwordInput = (await screen.findByLabelText(
    "password",
  )) as HTMLInputElement;

  fireEvent.change(loginIdInput, { target: { value: "user@example.com" } });
  fireEvent.change(passwordInput, { target: { value: "password123" } });

  // Use name-scoped query for resilience against multiple checkboxes.
  const termsCheckbox = screen.getByRole("checkbox", {
    name: /agreeToTerms/i,
  }) as HTMLInputElement;
  fireEvent.click(termsCheckbox);

  const signInButton = screen.getByRole("button", { name: "signIn" });
  fireEvent.click(signInButton);

  await waitFor(() => {
    expect(mockLoginWithPassword).toHaveBeenCalledTimes(1);
  });

  return mockLoginWithPassword.mock.calls[0];
}

describe("LoginPage forced-light surface (#3137)", () => {
  it("pins light tokens around the primary buttons", async () => {
    // The page paints white in every theme; `.surface-light` keeps the
    // primary and ring on the light values when <html> carries `.dark`.
    renderLogin();
    const signIn = await screen.findByRole("button", { name: "signIn" });
    expect(signIn.closest(".surface-light")).not.toBeNull();
  });
});

describe("LoginPage return_to sanitisation via safeReturnTo (#772)", () => {
  it("strips a cross-origin return_to before passing to loginWithPassword", async () => {
    // safeReturnTo should reject the cross-origin URL; loginWithPassword receives undefined.
    mockSearchParams.set("return_to", "https://evil.com/x");
    mockLoginWithPassword.mockResolvedValue({ mfa_required: false });

    const args = await submitPasswordLogin();
    // args: [loginId, password, returnTo]
    expect(args[2]).toBeUndefined();
  });

  it("passes a safe relative return_to through to loginWithPassword", async () => {
    mockSearchParams.set("return_to", "/device?user_code=ABC");
    mockLoginWithPassword.mockResolvedValue({ mfa_required: false });

    const args = await submitPasswordLogin();
    expect(args[2]).toBe("/device?user_code=ABC");
  });

  it("forwards a safe return_to through the MFA path to verifyMfa", async () => {
    mockSearchParams.set("return_to", "/device?user_code=ABC");
    mockVerifyMfa.mockResolvedValue({ redirect_url: null });

    const totpInput = await reachMfaForm();
    fireEvent.change(totpInput, { target: { value: "123456" } });
    fireEvent.keyDown(totpInput, { key: "Enter" });

    await waitFor(() => {
      expect(mockVerifyMfa).toHaveBeenCalledTimes(1);
    });
    expect(mockVerifyMfa).toHaveBeenCalledWith(
      SESSION_TOKEN,
      "123456",
      "/device?user_code=ABC",
    );
    expect(mockLoginWithPassword.mock.calls[0][2]).toBe(
      "/device?user_code=ABC",
    );
  });
});

// ---------- OAuth return_to forwarding (#774) -------------------------------

/**
 * Render LoginPage, tick the terms checkbox, click the OAuth provider button.
 * Caller asserts on mockGetAuthUrl / mockGetGitHubAuthUrl + window.location.href
 * after the click. Caller sets up mockSearchParams + mocks beforehand.
 */
async function clickOAuthButton(provider: "google" | "github"): Promise<void> {
  mockGetAuthConfig.mockResolvedValue({
    password_login_enabled: true,
    google_oauth_enabled: provider === "google",
    github_oauth_enabled: provider === "github",
  });

  renderLogin();

  const buttonName =
    provider === "google" ? /continueWithGoogle/i : /continueWithGitHub/i;
  const button = await screen.findByRole("button", { name: buttonName });

  const termsCheckbox = screen.getByRole("checkbox", {
    name: /agreeToTerms/i,
  }) as HTMLInputElement;
  fireEvent.click(termsCheckbox);

  fireEvent.click(button);
}

describe("LoginPage sign-in refused for its host profile (#3391)", () => {
  const refusal = () =>
    new ApiError({ error: "AUTH-315", message: "server text", status: 403 });

  it("shows the fixed text when the password sign-in answers AUTH-315", async () => {
    mockLoginWithPassword.mockRejectedValue(refusal());
    renderLogin();
    const loginId = await screen.findByLabelText("loginId");
    fireEvent.change(loginId, { target: { value: "admin@example.com" } });
    fireEvent.change(await screen.findByLabelText("password"), {
      target: { value: "hunter2" },
    });
    fireEvent.click(screen.getByRole("checkbox", { name: /agreeToTerms/i }));
    fireEvent.click(screen.getByRole("button", { name: "signIn" }));

    expect(await screen.findByText("profileNotAllowed")).toBeTruthy();
    expect(screen.queryByText("invalidCredentials")).toBeNull();
    expect(screen.queryByText(/server text/)).toBeNull();
  });

  it("goes back to the password form when the code step answers AUTH-315", async () => {
    mockVerifyMfa.mockRejectedValue(refusal());
    const code = await reachMfaForm();
    fireEvent.change(code, { target: { value: "123456" } });
    fireEvent.keyDown(code, { key: "Enter" });

    expect(await screen.findByText("profileNotAllowed")).toBeTruthy();
    expect(screen.queryByLabelText("totpCode")).toBeNull();
    expect(screen.getByLabelText("password")).toHaveValue("");
    expect(screen.queryByText("invalidCredentials")).toBeNull();
    expect(screen.queryByText(/server text/)).toBeNull();
  });

  it("has the fixed text in both catalogues", () => {
    expect(en.login.profileNotAllowed).toBe(
      "This sign-in is not available here.",
    );
    expect(ja.login.profileNotAllowed.length).toBeGreaterThan(0);
    for (const text of [
      en.login.profileNotAllowed,
      ja.login.profileNotAllowed,
    ]) {
      expect(text).not.toMatch(/@|http|\{/);
    }
  });
});

describe("LoginPage OAuth failure banners (#1381)", () => {
  // The backend redirects non-cancel callback failures here with a
  // well-known error token — the page must map it to an i18n'd banner,
  // never render the raw token, and keep the cancel notice separate.
  it("shows the failed banner for ?error=oauth_failed", async () => {
    mockSearchParams.set("error", "oauth_failed");
    renderLogin();

    expect(await screen.findByText("oauthFailed")).toBeTruthy();
    // The raw token itself is not rendered as banner text.
    expect(screen.queryByText("oauth_failed")).toBeNull();
  });

  it("shows the expired banner for ?error=oauth_expired", async () => {
    mockSearchParams.set("error", "oauth_expired");
    renderLogin();

    expect(await screen.findByText("oauthExpired")).toBeTruthy();
    expect(screen.queryByText("oauth_expired")).toBeNull();
  });

  it("shows the start-again banner for ?error=oauth_other_browser", async () => {
    // #2791: the sign-in was finished in another browser than the one that
    // started it; the backend created nothing and sent this browser here.
    mockSearchParams.set("error", "oauth_other_browser");
    mockSearchParams.set("provider", "github");
    renderLogin();

    expect(await screen.findByText("oauthOtherBrowser")).toBeTruthy();
    expect(screen.queryByText("oauth_other_browser")).toBeNull();
  });

  it("shows the removed-method banner for ?error=provider_unlinked", async () => {
    // The identity is no longer a sign-in method of its account; the backend
    // opened no session and sent the browser here.
    mockSearchParams.set("error", "provider_unlinked");
    mockSearchParams.set("provider", "google");
    renderLogin();

    expect(await screen.findByText("providerUnlinked")).toBeTruthy();
    expect(screen.queryByText("provider_unlinked")).toBeNull();
  });

  it("shows the fixed text for ?error=profile_not_allowed", async () => {
    // #3391: the account of the sign-in may not use this host.
    mockSearchParams.set("error", "profile_not_allowed");
    mockSearchParams.set("provider", "google");
    renderLogin();

    expect(await screen.findByText("profileNotAllowed")).toBeTruthy();
    expect(screen.queryByText("profile_not_allowed")).toBeNull();
  });

  it("keeps the cancelled notice separate from the failure banner", async () => {
    mockSearchParams.set("cancelled", "1");
    renderLogin();

    expect(await screen.findByText("signinCancelled")).toBeTruthy();
    expect(screen.queryByText("oauthFailed")).toBeNull();
  });
});

describe("LoginPage OAuth return_to forwarding (#774)", () => {
  // Capture window.location.href assignments. Backend switches /api/v1/auth/
  // {provider}/login between JSON (no return_to) and 303 redirect (with
  // return_to), so the frontend must NOT route the redirect mode through
  // apiClient.get() — it goes through direct browser navigation instead.
  let hrefAssignments: string[];
  const originalLocation = window.location;
  const originalOrigin = window.location.origin;

  beforeEach(() => {
    hrefAssignments = [];
    Object.defineProperty(window, "location", {
      configurable: true,
      value: {
        get origin() {
          return originalOrigin;
        },
        get href() {
          return hrefAssignments[hrefAssignments.length - 1] || "";
        },
        set href(val: string) {
          hrefAssignments.push(val);
        },
      },
    });
  });

  afterEach(() => {
    Object.defineProperty(window, "location", {
      configurable: true,
      value: originalLocation,
    });
    vi.unstubAllEnvs();
  });

  it("with safe relative return_to, navigates directly to backend with absolute same-origin return_to (Google)", async () => {
    mockSearchParams.set("return_to", "/device?user_code=ABC");
    await clickOAuthButton("google");

    // Direct browser navigation — apiClient JSON path bypassed.
    // return_to is sent as an absolute same-origin URL (not the raw relative path)
    // so backend's verbatim RedirectResponse resolves against the frontend origin,
    // not the API origin. See buildOAuthRedirect JSDoc in page.tsx for the trap.
    await waitFor(() => {
      expect(hrefAssignments.length).toBeGreaterThan(0);
    });
    const expectedReturnTo = encodeURIComponent(
      new URL("/device?user_code=ABC", originalOrigin).toString(),
    );
    // #2700: the sign-in page's language follows return_to.
    expect(hrefAssignments[0]).toMatch(
      new RegExp(
        `/api/v1/auth/google/login\\?return_to=${expectedReturnTo}&locale=`,
      ),
    );
    // Guard against the /api/v1 double-prefix trap — verify the URL has
    // exactly one /api/v1/ segment, not two.
    expect(hrefAssignments[0]).not.toMatch(/\/api\/v1\/api\/v1\//);
    expect(mockGetAuthUrl).not.toHaveBeenCalled();
  });

  it("with safe relative return_to, navigates directly to backend with absolute same-origin return_to (GitHub)", async () => {
    mockSearchParams.set("return_to", "/device?user_code=ABC");
    await clickOAuthButton("github");

    await waitFor(() => {
      expect(hrefAssignments.length).toBeGreaterThan(0);
    });
    const expectedReturnTo = encodeURIComponent(
      new URL("/device?user_code=ABC", originalOrigin).toString(),
    );
    expect(hrefAssignments[0]).toMatch(
      new RegExp(
        `/api/v1/auth/github/login\\?return_to=${expectedReturnTo}&locale=`,
      ),
    );
    expect(hrefAssignments[0]).not.toMatch(/\/api\/v1\/api\/v1\//);
    expect(mockGetGitHubAuthUrl).not.toHaveBeenCalled();
  });

  it("normalizes NEXT_PUBLIC_API_URL when it includes a trailing /api/v1 suffix", async () => {
    // Some deployments bake the version suffix into the env var. The helper
    // must strip it so the result is .../api/v1/auth/... not .../api/v1/api/v1/auth/...
    vi.stubEnv("NEXT_PUBLIC_API_URL", "https://api.example.com/api/v1");
    mockSearchParams.set("return_to", "/device?user_code=ABC");
    await clickOAuthButton("google");

    await waitFor(() => {
      expect(hrefAssignments.length).toBeGreaterThan(0);
    });
    expect(hrefAssignments[0]).toMatch(
      /^https:\/\/api\.example\.com\/api\/v1\/auth\/google\/login\?return_to=/,
    );
    expect(hrefAssignments[0]).not.toMatch(/\/api\/v1\/api\/v1\//);
  });

  it("normalizes NEXT_PUBLIC_API_URL with a trailing slash", async () => {
    vi.stubEnv("NEXT_PUBLIC_API_URL", "https://api.example.com/");
    mockSearchParams.set("return_to", "/device?user_code=ABC");
    await clickOAuthButton("google");

    await waitFor(() => {
      expect(hrefAssignments.length).toBeGreaterThan(0);
    });
    expect(hrefAssignments[0]).toMatch(
      /^https:\/\/api\.example\.com\/api\/v1\/auth\/google\/login\?return_to=/,
    );
    expect(hrefAssignments[0]).not.toMatch(/\/\/api\/v1/);
  });

  it("with cross-origin return_to, sanitizes to undefined and uses JSON path (Google)", async () => {
    // safeReturnTo strips the cross-origin URL → returnTo is undefined →
    // we take the JSON path with no args (existing behavior).
    mockSearchParams.set("return_to", "https://evil.com/x");
    mockGetAuthUrl.mockResolvedValue("https://accounts.google.com/oauth/auth");
    await clickOAuthButton("google");

    await waitFor(() => {
      expect(mockGetAuthUrl).toHaveBeenCalledTimes(1);
    });
    expect(mockGetAuthUrl).toHaveBeenCalledWith();
  });

  it("with no return_to, uses JSON path with no args (Google)", async () => {
    mockGetAuthUrl.mockResolvedValue("https://accounts.google.com/oauth/auth");
    await clickOAuthButton("google");

    await waitFor(() => {
      expect(mockGetAuthUrl).toHaveBeenCalledTimes(1);
    });
    expect(mockGetAuthUrl).toHaveBeenCalledWith();
  });
});

// ---------- A live session is forwarded away from /login (#1594) -------------

/**
 * A signed-in visitor must never see the login form: signing in a second time
 * invalidates the session they already hold (#114). The session comes from the
 * AuthProvider — the same source the (authenticated) layout guard trusts — so
 * /login and that guard cannot disagree and bounce a visitor between them.
 */
describe("LoginPage forwards a live session (#1594)", () => {
  /** True once the login form (not the session-check placeholder) is on screen. */
  const formIsRendered = () =>
    screen.queryByRole("heading", { name: "signInToAccount" }) !== null;

  it("replaces to the dashboard without ever rendering the form", async () => {
    mockGetCurrentUser.mockResolvedValue(SIGNED_IN_USER);
    const sawForm: boolean[] = [];
    const observer = new MutationObserver(() => sawForm.push(formIsRendered()));
    observer.observe(document.body, { childList: true, subtree: true });

    renderLogin();
    sawForm.push(formIsRendered());

    await waitFor(() => {
      expect(mockReplace).toHaveBeenCalledWith("/workspace/dashboard");
    });
    observer.disconnect();

    expect(mockReplace).toHaveBeenCalledTimes(1);
    // replace, not push: Back must not return to a page that bounces forward.
    expect(mockPush).not.toHaveBeenCalled();
    // Not before the check settled, not while the navigation is in flight.
    expect(sawForm).not.toContain(true);
    expect(formIsRendered()).toBe(false);
    expect(screen.getByRole("status")).toHaveTextContent("checkingSession");
  });

  it("replaces to a safe return_to instead of the default", async () => {
    mockGetCurrentUser.mockResolvedValue(SIGNED_IN_USER);
    mockSearchParams.set("return_to", "/device?user_code=ABC");
    renderLogin();

    await waitFor(() => {
      expect(mockReplace).toHaveBeenCalledWith("/device?user_code=ABC");
    });
    expect(mockReplace).toHaveBeenCalledTimes(1);
  });

  /**
   * The property that matters at the sink: whatever reached replace() stays on
   * this origin once a URL parser has had its way with it. Next's router
   * resolves the href exactly like this and hard-navigates when it is external.
   */
  const expectSameOriginForward = () => {
    const target = mockReplace.mock.calls[0][0] as string;
    expect(new URL(target, window.location.href).origin).toBe(
      window.location.origin,
    );
  };

  it.each([
    ["protocol-relative", "//evil.example"],
    ["cross-origin absolute", "https://evil.example/x"],
    ["javascript: scheme", "javascript:alert(1)"],
    // Single leading `/`, so a prefix check alone lets these through — but a
    // URL parser reads `\` as `/` and drops TAB/LF/CR: all four are //evil.
    ["backslash", "/\\evil.example"],
    ["backslash-slash", "/\\/evil.example"],
    ["embedded TAB", "/\t/evil.example"],
    ["embedded LF", "/\n/evil.example"],
    ["embedded CR", "/\r/evil.example"],
  ])(
    "falls back to the dashboard for a hostile return_to (%s)",
    async (_label, hostile) => {
      mockGetCurrentUser.mockResolvedValue(SIGNED_IN_USER);
      mockSearchParams.set("return_to", hostile);
      renderLogin();

      await waitFor(() => {
        expect(mockReplace).toHaveBeenCalledTimes(1);
      });
      // Only ever the sanitized value — the raw parameter never reaches replace().
      expect(mockReplace).toHaveBeenCalledWith("/workspace/dashboard");
      expectSameOriginForward();
    },
  );

  it("forwards a same-origin absolute return_to as a path", async () => {
    mockGetCurrentUser.mockResolvedValue(SIGNED_IN_USER);
    mockSearchParams.set(
      "return_to",
      `${window.location.origin}/device?user_code=ABC#step`,
    );
    renderLogin();

    await waitFor(() => {
      expect(mockReplace).toHaveBeenCalledWith("/device?user_code=ABC#step");
    });
    expect(mockReplace).toHaveBeenCalledTimes(1);
    expectSameOriginForward();
  });

  it("falls back when a same-origin URL carries a //host pathname", async () => {
    // safeReturnTo accepts this one — its origin really is ours — but reduced
    // to a path it reads "//evil.example", i.e. protocol-relative.
    mockGetCurrentUser.mockResolvedValue(SIGNED_IN_USER);
    mockSearchParams.set(
      "return_to",
      `${window.location.origin}//evil.example/x`,
    );
    renderLogin();

    await waitFor(() => {
      expect(mockReplace).toHaveBeenCalledTimes(1);
    });
    expect(mockReplace).toHaveBeenCalledWith("/workspace/dashboard");
    expectSameOriginForward();
  });

  it.each([
    ["backslash", "/\\evil.example"],
    ["embedded TAB", "/\t/evil.example"],
    ["protocol-relative", "//evil.example"],
    ["cross-origin absolute", "https://evil.example/x"],
  ])(
    "resolves the target same-origin even if safeReturnTo lets %s through",
    async (_label, hostile) => {
      // Defence in depth: the forward is the one place the frontend navigates
      // to return_to by itself, so it must not rest on the guard alone.
      safeReturnToBypass.enabled = true;
      mockGetCurrentUser.mockResolvedValue(SIGNED_IN_USER);
      mockSearchParams.set("return_to", hostile);
      renderLogin();

      await waitFor(() => {
        expect(mockReplace).toHaveBeenCalledTimes(1);
      });
      expect(mockReplace).toHaveBeenCalledWith("/workspace/dashboard");
      expectSameOriginForward();
    },
  );

  it.each([
    ["error=email_in_use", { error: "email_in_use" }, "emailInUse"],
    ["error=oauth_failed", { error: "oauth_failed" }, "oauthFailed"],
    [
      "error=profile_not_allowed",
      { error: "profile_not_allowed" },
      "profileNotAllowed",
    ],
    ["an unknown error value", { error: "something_new" }, "something_new"],
    ["cancelled=1", { cancelled: "1" }, "signinCancelled"],
  ])(
    "with %s the banner wins: no forward, form rendered at once",
    async (_label, params, bannerText) => {
      // e.g. email_in_use arrives while ANOTHER account's session is live.
      mockGetCurrentUser.mockResolvedValue(SIGNED_IN_USER);
      for (const [key, value] of Object.entries(params)) {
        mockSearchParams.set(key, value);
      }
      renderLogin();

      // Rendered on the first pass — not held back behind the session check.
      expect(formIsRendered()).toBe(true);
      expect(screen.queryByRole("status")).toBeNull();
      expect(await screen.findByText(bannerText)).toBeTruthy();

      // Let the session check settle as signed-in: still no navigation.
      await waitFor(() => expect(mockGetCurrentUser).toHaveBeenCalled());
      await act(async () => {});
      expect(mockReplace).not.toHaveBeenCalled();
      expect(mockPush).not.toHaveBeenCalled();
      expect(formIsRendered()).toBe(true);
    },
  );

  it("shows an accessible placeholder, then the form, for a signed-out visitor (401)", async () => {
    // beforeEach default: getCurrentUser() → null, i.e. /auth/me said 401.
    renderLogin();

    const status = screen.getByRole("status");
    expect(status).toHaveTextContent("checkingSession");
    expect(formIsRendered()).toBe(false);
    // frontend/e2e/fixtures.ts gotoAndWaitStable() waits on "h1, form, main
    // button, main" before running axe. If the placeholder matched that, the
    // hermetic /login contrast spec would audit a spinner and pass vacuously.
    expect(document.querySelector("h1, form, main")).toBeNull();

    expect(
      await screen.findByRole("heading", { name: "signInToAccount" }),
    ).toBeTruthy();
    expect(screen.queryByRole("status")).toBeNull();
    expect(mockReplace).not.toHaveBeenCalled();
    // One /auth/me per page view — the AuthProvider's. No second probe.
    expect(mockGetCurrentUser).toHaveBeenCalledTimes(1);
  });

  it("labels the Suspense fallback exactly like the placeholder", async () => {
    // /login is prerendered and useSearchParams() suspends, so the fallback
    // is what a full page load paints first — before LoginContent can show
    // its own placeholder. It has to announce itself too, and swapping one for
    // the other must not be a visual step.
    searchParamsSuspense.pending = new Promise<never>(() => {});
    const suspended = renderLogin();

    const fallback = screen.getByRole("status");
    expect(fallback).toHaveTextContent("checkingSession");
    expect(document.querySelector("h1, form, main")).toBeNull();
    expect(formIsRendered()).toBe(false);
    const fallbackMarkup = fallback.outerHTML;
    suspended.unmount();

    // Not suspended, session check still pending: LoginContent's placeholder.
    searchParamsSuspense.pending = null;
    mockGetCurrentUser.mockReturnValue(new Promise(() => {}));
    renderLogin();
    expect(screen.getByRole("status").outerHTML).toBe(fallbackMarkup);
  });

  it("fails open to the form when the session check rejects (5xx / network)", async () => {
    vi.spyOn(console, "error").mockImplementation(() => {});
    mockGetCurrentUser.mockRejectedValue(
      Object.assign(new Error("Service Unavailable"), { status: 503 }),
    );
    renderLogin();

    expect(
      await screen.findByRole("heading", { name: "signInToAccount" }),
    ).toBeTruthy();
    expect(mockReplace).not.toHaveBeenCalled();
  });

  it("fails open to the form when the session check never settles", async () => {
    vi.useFakeTimers();
    let settleCheck!: (user: typeof SIGNED_IN_USER | null) => void;
    mockGetCurrentUser.mockImplementation(
      () =>
        new Promise((resolve) => {
          settleCheck = resolve;
        }),
    );
    renderLogin();

    await act(async () => {
      await vi.advanceTimersByTimeAsync(2_900);
    });
    expect(formIsRendered()).toBe(false);
    expect(screen.getByRole("status")).toBeTruthy();

    await act(async () => {
      await vi.advanceTimersByTimeAsync(200);
    });
    // A broken /auth/me must never lock anyone out of the login page.
    expect(formIsRendered()).toBe(true);
    expect(screen.queryByRole("status")).toBeNull();
    expect(mockReplace).not.toHaveBeenCalled();

    // The slow answer finally says "signed in": forward after all — leaving
    // the form up would let them sign in again and lose that session.
    await act(async () => {
      settleCheck(SIGNED_IN_USER);
    });
    expect(mockReplace).toHaveBeenCalledTimes(1);
    expect(mockReplace).toHaveBeenCalledWith("/workspace/dashboard");
    expect(formIsRendered()).toBe(false);
  });

  it("clears the timeout when the check settles, and on unmount", async () => {
    vi.useFakeTimers();

    // Settled (signed out): nothing left ticking behind the form.
    const settled = renderLogin();
    await act(async () => {
      await vi.advanceTimersByTimeAsync(0);
    });
    expect(formIsRendered()).toBe(true);
    expect(vi.getTimerCount()).toBe(0);
    settled.unmount();

    // Unmounted mid-check: the pending timer goes with the page.
    mockGetCurrentUser.mockImplementation(() => new Promise(() => {}));
    const pending = renderLogin();
    expect(vi.getTimerCount()).toBe(1);
    pending.unmount();
    expect(vi.getTimerCount()).toBe(0);
  });

  it("leaves the password path's own post-login navigation alone", async () => {
    // Signed out → form → password login succeeds with no redirect_url. The
    // page's existing router.push owns this hop; the forward effect must not
    // also fire (the AuthProvider is not refetched by a password login).
    mockLoginWithPassword.mockResolvedValue({ mfa_required: false });
    await submitPasswordLogin();

    await waitFor(() => {
      expect(mockPush).toHaveBeenCalledWith("/workspace/dashboard");
    });
    expect(mockReplace).not.toHaveBeenCalled();
  });

  it("keeps the dev mock-auth redirect as it was", async () => {
    // In mock mode the AuthProvider hands out a mock user. Unguarded, the
    // forward would replace() to the dashboard on top of the existing push.
    vi.spyOn(console, "warn").mockImplementation(() => {});
    vi.stubEnv("NODE_ENV", "development");
    vi.stubEnv("NEXT_PUBLIC_ENABLE_MOCK_AUTH", "true");
    try {
      renderLogin();

      await waitFor(() => {
        expect(mockPush).toHaveBeenCalledWith("/workspace/contexts");
      });
      await act(async () => {});
      expect(mockReplace).not.toHaveBeenCalled();
      expect(screen.getByText("mockAuthEnabled")).toBeTruthy();
    } finally {
      vi.unstubAllEnvs();
    }
  });

  it("has the placeholder label in both catalogs", () => {
    // Component tests mock useTranslations, so a missing key would not show.
    expect(en.login.checkingSession).toBeTruthy();
    expect(ja.login.checkingSession).toBeTruthy();
  });
});

// ---------- #1677: "Sign in with password" entry -----------------------------

describe("LoginPage password sign-in entry (#1677)", () => {
  beforeEach(() => {
    mockGetAuthConfig.mockResolvedValue({
      password_login_enabled: true,
      google_oauth_enabled: true,
      github_oauth_enabled: false,
    });
  });

  it("offers the password form behind a sign-in-method toggle", async () => {
    renderLogin();
    await screen.findByRole("button", { name: /continueWithGoogle/ });
    expect(screen.queryByLabelText("loginId")).toBeNull();

    fireEvent.click(screen.getByRole("button", { name: "passwordLogin" }));

    // #1678: the field takes a login ID or a verified email.
    await waitFor(() =>
      expect(screen.getByLabelText("loginId")).toBeInTheDocument(),
    );
    expect(screen.queryByRole("button", { name: "passwordLogin" })).toBeNull();
  });

  it("opens the password form at once for ?method=password", async () => {
    mockSearchParams.set("method", "password");
    mockSearchParams.set("return_to", "/invite/abc");
    renderLogin();

    expect(await screen.findByLabelText("loginId")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "passwordLogin" })).toBeNull();
  });

  it("ignores ?method=password where password sign-in is off", async () => {
    mockGetAuthConfig.mockResolvedValue({
      password_login_enabled: false,
      google_oauth_enabled: true,
      github_oauth_enabled: false,
    });
    mockSearchParams.set("method", "password");
    renderLogin();

    await screen.findByRole("button", { name: /continueWithGoogle/ });
    expect(screen.queryByLabelText("loginId")).toBeNull();
  });

  it("hides the toggle while password sign-in is switched off (#3162)", async () => {
    mockGetAuthConfig.mockResolvedValue({
      password_login_enabled: false,
      google_oauth_enabled: true,
      github_oauth_enabled: false,
    });
    renderLogin();

    await screen.findByRole("button", { name: /continueWithGoogle/ });
    expect(screen.queryByRole("button", { name: "passwordLogin" })).toBeNull();
    expect(screen.queryByLabelText("loginId")).toBeNull();
  });

  it("names the entry by sign-in method in both catalogs", () => {
    expect(en.login.passwordLogin).toBe("Sign in with password");
    expect(ja.login.passwordLogin).toBe("パスワードでログイン");
    expect(en.login).not.toHaveProperty("adminLogin");
    expect(ja.login).not.toHaveProperty("adminLogin");
  });
});

// ---------- #1678: email sign-in + forgot password -------------------------

describe("LoginPage email + password sign-in (#1678)", () => {
  beforeEach(() => {
    mockGetAuthConfig.mockResolvedValue({
      password_login_enabled: true,
      google_oauth_enabled: false,
      github_oauth_enabled: false,
    });
  });

  it("links to the forgot-password page under the password form", async () => {
    renderLogin();
    const link = await screen.findByRole("link", { name: "forgotPassword" });
    expect(link.getAttribute("href")).toBe("/password/forgot");
  });

  it("labels the identifier as a login ID or email in both catalogs", () => {
    expect(en.login.loginId).toBe("Login ID or email");
    expect(ja.login.loginId).toBe("ログインIDまたはメールアドレス");
    expect(en.login.invalidCredentials).toBe(
      "Invalid login ID/email or password",
    );
    expect(en.login.forgotPassword).toBeTruthy();
    expect(ja.login.forgotPassword).toBeTruthy();
  });
});

// ---------- #1655: "I have an invite link" ----------------------------------

describe("LoginPage invite entry (#1655)", () => {
  const TOKEN = "tok_SECRET-login-0123456789";

  const consoleSpies = () =>
    (["log", "info", "warn", "error", "debug"] as const).map((level) =>
      vi.spyOn(console, level),
    );

  async function openEntry() {
    renderLogin();
    fireEvent.click(
      await screen.findByRole("button", { name: "inviteEntry.toggle" }),
    );
    return screen.getByLabelText("inviteEntry.label") as HTMLInputElement;
  }

  async function submitInvite(value: string) {
    const input = await openEntry();
    fireEvent.change(input, { target: { value } });
    fireEvent.click(screen.getByRole("button", { name: "inviteEntry.submit" }));
  }

  beforeEach(() => {
    mockFeatures = { beta_invites: true };
  });

  it.each([
    ["the flag is off", { beta_invites: false }],
    ["the flag is missing", {}],
    ["the flags are not known yet", null],
  ])("is hidden when %s", async (_label, features) => {
    mockFeatures = features;
    renderLogin();
    await screen.findByRole("heading", { name: "signInToAccount" });
    expect(
      screen.queryByRole("button", { name: "inviteEntry.toggle" }),
    ).toBeNull();
  });

  it("shows when features.beta_invites is on, collapsed until opened", async () => {
    renderLogin();
    expect(
      await screen.findByRole("button", { name: "inviteEntry.toggle" }),
    ).toBeVisible();
    expect(screen.queryByLabelText("inviteEntry.label")).toBeNull();
  });

  it.each([
    ["a pasted link", `https://app.example/join/${TOKEN}`],
    ["a relative link", `/join/${TOKEN}`],
    ["a bare token", TOKEN],
  ])(
    "navigates %s to /join/<token> with the validated return_to",
    async (_label, value) => {
      mockSearchParams.set("return_to", "/device?user_code=ABCD1234");
      await submitInvite(value);
      expect(mockPush).toHaveBeenCalledTimes(1);
      expect(mockPush).toHaveBeenCalledWith(
        `/join/${TOKEN}?return_to=${encodeURIComponent("/device?user_code=ABCD1234")}`,
      );
    },
  );

  it("keeps a same-origin absolute return_to (an MCP authorize request)", async () => {
    const authorize = `${window.location.origin}/api/v1/oauth/authorize?client_id=c&state=s`;
    mockSearchParams.set("return_to", authorize);
    await submitInvite(TOKEN);
    expect(mockPush).toHaveBeenCalledWith(
      `/join/${TOKEN}?return_to=${encodeURIComponent(authorize)}`,
    );
  });

  it("navigates to /join/<token> alone when there is no return_to", async () => {
    await submitInvite(TOKEN);
    expect(mockPush).toHaveBeenCalledWith(`/join/${TOKEN}`);
  });

  it.each([
    ["a cross-origin URL", "https://evil.example/device"],
    ["a protocol-relative URL", "//evil.example"],
    ["a backslash", "/\\evil.example"],
    ["a TAB", "/\t/evil.example"],
    ["javascript:", "javascript:alert(1)"],
  ])("does not forward an unsafe return_to (%s)", async (_label, value) => {
    mockSearchParams.set("return_to", value);
    await submitInvite(TOKEN);
    expect(mockPush).toHaveBeenCalledWith(`/join/${TOKEN}`);
  });

  it.each([
    ["empty", ""],
    ["too short", "abc"],
    ["another page", `https://app.example/invite/${TOKEN}`],
    ["a bad character", `${TOKEN}!`],
  ])("does not navigate on a malformed value (%s)", async (_label, value) => {
    await submitInvite(value);
    expect(await screen.findByText("inviteEntry.invalid")).toBeVisible();
    expect(mockPush).not.toHaveBeenCalled();
    expect(mockReplace).not.toHaveBeenCalled();
  });

  it("clears the error once the value changes", async () => {
    await submitInvite("abc");
    expect(await screen.findByText("inviteEntry.invalid")).toBeVisible();
    fireEvent.change(screen.getByLabelText("inviteEntry.label"), {
      target: { value: TOKEN },
    });
    expect(screen.queryByText("inviteEntry.invalid")).toBeNull();
  });

  it("never logs or stores the token", async () => {
    const spies = consoleSpies();
    window.localStorage.clear();
    window.sessionStorage.clear();
    await submitInvite(`https://app.example/join/${TOKEN}`);
    expect(mockPush).toHaveBeenCalledTimes(1);
    for (const spy of spies) {
      expect(JSON.stringify(spy.mock.calls)).not.toContain("tok_SECRET");
    }
    expect(
      JSON.stringify([
        { ...window.localStorage },
        { ...window.sessionStorage },
      ]),
    ).not.toContain("tok_SECRET");
  });

  it("has the entry strings in both catalogs", () => {
    for (const messages of [en, ja]) {
      const entry = messages.login.inviteEntry;
      for (const value of [
        entry.toggle,
        entry.label,
        entry.placeholder,
        entry.submit,
        entry.invalid,
      ]) {
        expect(value).toBeTruthy();
      }
    }
  });
});

// ---------- #3310: referral codes ---------------------------------------------

describe("LoginPage referral code (#3310)", () => {
  const CODE = "Friend_Code-0001";
  const kept = (): string | null =>
    JSON.parse(window.localStorage.getItem("kagura:referral-code") ?? "null")
      ?.code ?? null;
  const keptAt = (): unknown =>
    JSON.parse(window.localStorage.getItem("kagura:referral-code") ?? "null")
      ?.keptAt;
  const heading = () => screen.findByRole("heading", { name: "signInToAccount" });

  async function submitCode(value: string) {
    renderLogin();
    fireEvent.click(await screen.findByRole("button", { name: "login.toggle" }));
    const input = screen.getByLabelText("login.label");
    expect(input).toHaveFocus();
    fireEvent.change(input, { target: { value } });
    fireEvent.click(screen.getByRole("button", { name: "login.submit" }));
  }

  beforeEach(() => {
    window.localStorage.clear();
    mockFeatures = { referrals: true };
  });

  it.each([
    ["the flag is off", { referrals: false }],
    ["the flag is missing", {}],
    ["the flags are not known yet", null],
  ])("shows and keeps nothing when %s", async (_label, features) => {
    mockFeatures = features;
    mockSearchParams.set("ref", CODE);
    renderLogin();
    await heading();
    expect(screen.queryByText("login.notice")).toBeNull();
    expect(screen.queryByRole("button", { name: "login.toggle" })).toBeNull();
    expect(kept()).toBeNull();
  });

  it("keeps ?ref= and says the sign-up carries the bonus", async () => {
    mockSearchParams.set("ref", CODE);
    renderLogin();
    expect(await screen.findByText("login.notice")).toBeVisible();
    expect(kept()).toBe(CODE);
  });

  it("says so again after a cancelled provider sign-in came back without ref", async () => {
    rememberReferralCode(CODE);
    mockSearchParams.set("cancelled", "1");
    renderLogin();
    expect(await screen.findByText("login.notice")).toBeVisible();
  });

  it.each(["", "x".repeat(25), "bad code", "<script>", "a/b"])(
    "ignores a malformed ref (%s)",
    async (value) => {
      mockSearchParams.set("ref", value);
      renderLogin();
      await heading();
      await screen.findByRole("button", { name: "login.toggle" });
      expect(screen.queryByText("login.notice")).toBeNull();
      expect(kept()).toBeNull();
    },
  );

  it("keeps nothing for a visitor who is signed in already", async () => {
    mockGetCurrentUser.mockResolvedValue(SIGNED_IN_USER);
    mockSearchParams.set("ref", CODE);
    renderLogin();
    await waitFor(() => expect(mockReplace).toHaveBeenCalled());
    expect(kept()).toBeNull();
  });

  describe("while the session check takes longer than its timeout", () => {
    /** Render, let the timeout pass; returns what answers the check. */
    async function timedOut() {
      let answer!: (user: unknown) => void;
      mockGetCurrentUser.mockReturnValue(new Promise((r) => (answer = r)));
      vi.useFakeTimers();
      renderLogin();
      await act(async () => {
        await vi.advanceTimersByTimeAsync(3_000);
      });
      return async (user: unknown) => {
        await act(async () => {
          answer(user);
          await vi.advanceTimersByTimeAsync(0);
        });
      };
    }

    it("drops the code when the visitor turns out to be signed in", async () => {
      window.localStorage.setItem("kagura:referral-claim", `u ${CODE}`);
      mockSearchParams.set("ref", CODE);
      const answer = await timedOut();
      expect(kept()).toBe(CODE);
      mockSearchParams.delete("ref"); // what the replace does
      await answer(SIGNED_IN_USER);
      expect(mockReplace).toHaveBeenLastCalledWith("/workspace/dashboard");
      expect(kept()).toBeNull();
      expect(window.localStorage.getItem("kagura:referral-claim")).toBe(
        `u ${CODE}`,
      );
    });

    it("drops a typed code as well", async () => {
      const answer = await timedOut();
      fireEvent.click(screen.getByRole("button", { name: "login.toggle" }));
      fireEvent.change(screen.getByLabelText("login.label"), {
        target: { value: CODE },
      });
      fireEvent.click(screen.getByRole("button", { name: "login.submit" }));
      expect(kept()).toBe(CODE);
      await answer(SIGNED_IN_USER);
      expect(kept()).toBeNull();
    });

    it.each(["link", "typed"])(
      "keeps a code that was waiting already, with its time (%s)",
      async (how) => {
        // Entered while signed out; the sign-up finished in another tab.
        rememberReferralCode(CODE);
        const firstTime = keptAt();
        expect(firstTime).toEqual(expect.any(Number));
        if (how === "link") mockSearchParams.set("ref", CODE);
        const answer = await timedOut();
        if (how === "typed") {
          fireEvent.click(screen.getByRole("button", { name: "login.toggle" }));
          fireEvent.change(screen.getByLabelText("login.label"), {
            target: { value: CODE },
          });
          fireEvent.click(screen.getByRole("button", { name: "login.submit" }));
        }
        expect(screen.getByText("login.notice")).toBeVisible();
        mockSearchParams.delete("ref");
        await answer(SIGNED_IN_USER);
        expect(mockReplace).toHaveBeenLastCalledWith("/workspace/dashboard");
        expect(kept()).toBe(CODE);
        expect(keptAt()).toBe(firstTime);
      },
    );

    it("keeps the code when the visitor is signed out", async () => {
      mockSearchParams.set("ref", CODE);
      const answer = await timedOut();
      mockSearchParams.delete("ref");
      await answer(null);
      expect(kept()).toBe(CODE);
      expect(screen.getByText("login.notice")).toBeVisible();
    });
  });

  it("leaves a code kept before the sign-in for the redeem", async () => {
    // Signed up in another tab, then came back to this one.
    rememberReferralCode(CODE);
    mockGetCurrentUser.mockResolvedValue(SIGNED_IN_USER);
    renderLogin();
    await waitFor(() => expect(mockReplace).toHaveBeenCalled());
    expect(kept()).toBe(CODE);
  });

  it("takes ref out of the address bar and keeps the rest and the notice", async () => {
    mockSearchParams.set("return_to", "/device?user_code=ABC");
    mockSearchParams.set("ref", CODE);
    mockSearchParams.set("method", "password");
    const view = renderLogin();
    await screen.findByText("login.notice");
    expect(mockReplace).toHaveBeenCalledTimes(1);
    expect(mockReplace).toHaveBeenCalledWith(
      "/login?return_to=%2Fdevice%3Fuser_code%3DABC&method=password",
      { scroll: false },
    );
    mockSearchParams.delete("ref");
    view.rerender(
      <AuthProvider>
        <LoginPage />
      </AuthProvider>,
    );
    expect(screen.getByText("login.notice")).toBeVisible();
    expect(mockReplace).toHaveBeenCalledTimes(1);
    expect(mockGetAuthConfig).toHaveBeenCalledTimes(1);
  });

  it("keeps the rest in a browser without URLSearchParams.size", async () => {
    vi.spyOn(URLSearchParams.prototype, "size", "get").mockReturnValue(
      undefined as unknown as number,
    );
    mockSearchParams.set("ref", CODE);
    mockSearchParams.set("return_to", "/device");
    renderLogin();
    await screen.findByText("login.notice");
    expect(mockReplace).toHaveBeenCalledWith("/login?return_to=%2Fdevice", {
      scroll: false,
    });
  });

  it("leaves no question mark when ref was the only parameter", async () => {
    mockSearchParams.set("ref", CODE);
    renderLogin();
    await screen.findByText("login.notice");
    expect(mockReplace).toHaveBeenCalledWith("/login", { scroll: false });
  });

  it("keeps a code typed in, says so and gives the focus back", async () => {
    await submitCode(` ${CODE} `);
    expect(kept()).toBe(CODE);
    expect(screen.getByRole("status")).toHaveTextContent("login.notice");
    expect(screen.queryByLabelText("login.label")).toBeNull();
    expect(screen.getByRole("button", { name: "login.toggle" })).toHaveFocus();
    expect(mockPush).not.toHaveBeenCalled();
  });

  it("refuses a malformed code beside the field", async () => {
    await submitCode("not a code!");
    const input = screen.getByLabelText("login.label");
    expect(input).toHaveAttribute("aria-invalid", "true");
    expect(input).toHaveAccessibleDescription("login.invalid");
    expect(kept()).toBeNull();
    fireEvent.change(input, { target: { value: "ok" } });
    expect(screen.queryByRole("alert")).toBeNull();
  });

  it("says when the browser cannot keep the code", async () => {
    vi.spyOn(window, "localStorage", "get").mockImplementation(() => {
      throw new Error("blocked");
    });
    await submitCode(CODE);
    expect(screen.getByRole("alert")).toHaveTextContent("login.notKept");
    expect(screen.queryByText("login.notice")).toBeNull();
  });

  it("puts the code in no sign-in request", async () => {
    mockGetAuthConfig.mockResolvedValue({
      password_login_enabled: true,
      google_oauth_enabled: true,
      github_oauth_enabled: false,
    });
    mockGetAuthUrl.mockReturnValue(new Promise(() => {}));
    mockSearchParams.set("ref", CODE);
    renderLogin();
    await screen.findByText("login.notice");
    fireEvent.click(await screen.findByRole("checkbox", { name: /agreeToTerms/i }));
    fireEvent.click(screen.getByRole("button", { name: /continueWithGoogle/ }));
    await waitFor(() => expect(mockGetAuthUrl).toHaveBeenCalledTimes(1));
    expect(JSON.stringify(mockGetAuthUrl.mock.calls)).not.toContain(CODE);
  });
});

// ---------- Server-side terms acceptance (#1665) -----------------------------

describe("LoginPage sends the accepted terms version (#1665)", () => {
  let hrefAssignments: string[];
  const originalLocation = window.location;
  const originalOrigin = window.location.origin;

  beforeEach(() => {
    hrefAssignments = [];
    Object.defineProperty(window, "location", {
      configurable: true,
      value: {
        get origin() {
          return originalOrigin;
        },
        get href() {
          return hrefAssignments[hrefAssignments.length - 1] || "";
        },
        set href(val: string) {
          hrefAssignments.push(val);
        },
      },
    });
  });

  afterEach(() => {
    Object.defineProperty(window, "location", {
      configurable: true,
      value: originalLocation,
    });
    vi.unstubAllEnvs();
  });

  it.each(["google", "github"] as const)(
    "adds accepted_terms to the %s redirect URL when a version is set",
    async (provider) => {
      mockTermsVersion = "2026-09";
      mockSearchParams.set("return_to", "/device?user_code=ABC");
      await clickOAuthButton(provider);

      await waitFor(() => expect(hrefAssignments.length).toBeGreaterThan(0));
      const url = new URL(hrefAssignments[0]);
      expect(url.pathname).toBe(`/api/v1/auth/${provider}/login`);
      expect(url.searchParams.get("accepted_terms")).toBe("2026-09");
      expect(url.searchParams.get("return_to")).toBe(
        new URL("/device?user_code=ABC", originalOrigin).toString(),
      );
    },
  );

  it("passes the version to the JSON-mode Google login", async () => {
    mockTermsVersion = "2026-09";
    mockGetAuthUrl.mockResolvedValue("https://accounts.google.com/oauth/auth");
    await clickOAuthButton("google");

    await waitFor(() => expect(mockGetAuthUrl).toHaveBeenCalledTimes(1));
    expect(mockGetAuthUrl).toHaveBeenCalledWith("2026-09");
  });

  it("passes the version to the JSON-mode GitHub login", async () => {
    mockTermsVersion = "2026-09";
    mockGetGitHubAuthUrl.mockResolvedValue("https://github.com/login/oauth");
    await clickOAuthButton("github");

    await waitFor(() => expect(mockGetGitHubAuthUrl).toHaveBeenCalledTimes(1));
    expect(mockGetGitHubAuthUrl).toHaveBeenCalledWith("2026-09");
  });

  it("leaves the redirect URL unchanged when no version is set", async () => {
    mockTermsVersion = null;
    mockSearchParams.set("return_to", "/device?user_code=ABC");
    await clickOAuthButton("google");

    await waitFor(() => expect(hrefAssignments.length).toBeGreaterThan(0));
    expect(hrefAssignments[0]).not.toContain("accepted_terms");
  });

  it("sends the version with the password login", async () => {
    mockTermsVersion = "2026-09";
    await reachMfaForm();

    expect(mockLoginWithPassword).toHaveBeenCalledTimes(1);
    expect(mockLoginWithPassword.mock.calls[0][3]).toBe("2026-09");
  });

  it("sends no version with the password login when none is set", async () => {
    mockTermsVersion = null;
    await reachMfaForm();

    expect(mockLoginWithPassword.mock.calls[0][3]).toBeUndefined();
  });

  it("maps ?error=terms_required to its banner", async () => {
    mockSearchParams.set("error", "terms_required");
    renderLogin();

    expect(await screen.findByText("termsRequired")).toBeTruthy();
    expect(screen.queryByText("terms_required")).toBeNull();
  });
});

describe("LoginPage carries the sign-in page language into the OAuth login (#2700)", () => {
  // A new account starts in the language this page shows; without it the
  // backend creates the row as `en` and the app flips to English after
  // sign-up.
  let hrefAssignments: string[];
  const originalLocation = window.location;
  const originalOrigin = window.location.origin;

  beforeEach(() => {
    hrefAssignments = [];
    Object.defineProperty(window, "location", {
      configurable: true,
      value: {
        get origin() {
          return originalOrigin;
        },
        get href() {
          return hrefAssignments[hrefAssignments.length - 1] || "";
        },
        set href(val: string) {
          hrefAssignments.push(val);
        },
      },
    });
    localStorage.setItem("kagura_locale", "ja");
  });

  afterEach(() => {
    Object.defineProperty(window, "location", {
      configurable: true,
      value: originalLocation,
    });
    localStorage.clear();
  });

  it.each(["google", "github"] as const)(
    "adds locale to the %s redirect URL",
    async (provider) => {
      mockSearchParams.set("return_to", "/device?user_code=ABC");
      await clickOAuthButton(provider);

      await waitFor(() => expect(hrefAssignments.length).toBeGreaterThan(0));
      const url = new URL(hrefAssignments[0]);
      expect(url.pathname).toBe(`/api/v1/auth/${provider}/login`);
      expect(url.searchParams.get("locale")).toBe("ja");
    },
  );

  it.each(["google", "github"] as const)(
    "adds locale to the JSON-mode %s login (no return_to)",
    async (provider) => {
      // The real URL builders behind the page's mocks, over a stubbed fetch.
      const actual =
        await vi.importActual<typeof import("@/lib/auth/auth")>(
          "@/lib/auth/auth",
        );
      const { apiClient } = await import("@/lib/api/base");
      const get = vi
        .spyOn(apiClient, "get")
        .mockResolvedValue({ authorization_url: "https://idp.example.test/" });
      mockGetAuthUrl.mockImplementation(actual.getAuthUrl);
      mockGetGitHubAuthUrl.mockImplementation(actual.getGitHubAuthUrl);

      await clickOAuthButton(provider);

      await waitFor(() => expect(get).toHaveBeenCalledTimes(1));
      const url = new URL(get.mock.calls[0][0] as string, "http://api.test");
      expect(url.pathname).toBe(`/api/v1/auth/${provider}/login`);
      expect(url.searchParams.get("locale")).toBe("ja");
      expect(url.searchParams.has("return_to")).toBe(false);
      await waitFor(() =>
        expect(hrefAssignments).toEqual(["https://idp.example.test/"]),
      );
    },
  );
});

describe("LoginPage waits for /system/info before signing in (#1665)", () => {
  it("keeps the OAuth and password buttons disabled until it answers", async () => {
    mockSystemInfoPending = true;
    mockGetAuthConfig.mockResolvedValue({
      password_login_enabled: true,
      google_oauth_enabled: true,
      github_oauth_enabled: true,
    });
    const view = renderLogin();

    const google = await screen.findByRole("button", {
      name: /continueWithGoogle/i,
    });
    fireEvent.click(screen.getByRole("checkbox", { name: /agreeToTerms/i }));
    expect(google).toBeDisabled();
    expect(
      screen.getByRole("button", { name: /continueWithGitHub/i }),
    ).toBeDisabled();

    // /system/info answers (here: no terms version) — the buttons unlock.
    mockSystemInfoPending = false;
    view.rerender(
      <AuthProvider>
        <LoginPage />
      </AuthProvider>,
    );
    await waitFor(() => expect(google).not.toBeDisabled());
  });
});

describe("start-again copy (#2791)", () => {
  it("names the entry points with the catalog's own terms", () => {
    expect(en.login.oauthOtherBrowser).toMatch(/invite link/);
    expect(en.login.oauthOtherBrowser).toMatch(/device authorization/);
    expect(en.login.oauthOtherBrowser).not.toMatch(/device link/);
    expect(ja.login.oauthOtherBrowser).toMatch(/招待リンク/);
    expect(ja.login.oauthOtherBrowser).toMatch(/デバイス認証/);
    expect(ja.login.oauthOtherBrowser).not.toMatch(/デバイスのリンク/);
  });
});
