/**
 * /login password form with Turnstile (#3243): no widget and the request as
 * before while `/auth/config` reports no site key; with one, the sign-in
 * button waits for a token, the token rides the request, and the widget is
 * reset after every attempt.
 */
import { beforeEach, describe, expect, it, vi } from "vitest";
import {
  act,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";

const { mockGetAuthConfig, mockLogin, FakeApiError } = vi.hoisted(() => {
  class FakeApiError extends Error {
    readonly status: number;
    readonly error?: string;
    constructor(status: number, error?: string) {
      super("fake");
      this.status = status;
      this.error = error;
    }
  }
  return { mockGetAuthConfig: vi.fn(), mockLogin: vi.fn(), FakeApiError };
});
vi.mock("@/lib/auth/auth", () => ({
  getAuthUrl: vi.fn(),
  getGitHubAuthUrl: vi.fn(),
  getAuthConfig: (...args: unknown[]) => mockGetAuthConfig(...args),
  loginWithPassword: (...args: unknown[]) => mockLogin(...args),
  verifyMfa: vi.fn(),
}));
vi.mock("@/lib/api/base", () => ({ ApiError: FakeApiError }));

vi.mock("@/contexts/AuthContext", () => ({
  useAuth: () => ({ user: null, isLoading: false }),
}));

const mockT = (k: string) => k;
vi.mock("next-intl", () => ({ useTranslations: () => mockT }));

const mockSearchParams = new URLSearchParams();
const mockRouter = { push: vi.fn(), replace: vi.fn() };
vi.mock("next/navigation", () => ({
  useRouter: () => mockRouter,
  useSearchParams: () => mockSearchParams,
}));

vi.mock("@/hooks/useSystemFeatures", () => ({
  useSystemFeatures: () => ({}),
  useSystemInfo: () => ({ features: {}, terms_version: null }),
}));

vi.mock("@/components/LanguageSelector", () => ({
  LanguageSelector: () => null,
}));
vi.mock("@/components/auth/PasskeyLogin", () => ({ default: () => null }));
vi.mock("@/components/auth/EmailSignupForm", () => ({
  EmailSignupForm: () => null,
}));
vi.mock(
  "@/components/auth/TurnstileWidget",
  () => import("@/test/fakeTurnstileWidget"),
);

import { resetTurnstileSpy, turnstileSpy } from "@/test/fakeTurnstileWidget";
import LoginPage from "./page";

// Cloudflare's documented dummy site key ("always passes").
const SITE_KEY = "1x00000000000000000000AA";
const CONFIG = {
  password_login_enabled: true,
  google_oauth_enabled: false,
  github_oauth_enabled: false,
};

/** Fill the password form and tick the terms; the button is the last step. */
async function fillForm() {
  render(<LoginPage />);
  fireEvent.change(await screen.findByLabelText("loginId"), {
    target: { value: "user@example.com" },
  });
  fireEvent.change(screen.getByLabelText("password"), {
    target: { value: "password123" },
  });
  fireEvent.click(screen.getByRole("checkbox", { name: /agreeToTerms/i }));
}
const signInButton = () => screen.getByRole("button", { name: "signIn" });

beforeEach(() => {
  mockGetAuthConfig.mockReset();
  mockLogin.mockReset();
  mockRouter.push.mockReset();
  resetTurnstileSpy();
});

describe("/login without a site key", () => {
  it.each([
    ["absent (an older server)", CONFIG],
    ["null", { ...CONFIG, turnstile_site_key: null }],
  ])(
    "shows no widget and sends no token when the key is %s",
    async (_n, config) => {
      mockGetAuthConfig.mockResolvedValue(config);
      mockLogin.mockResolvedValue({ success: true, mfa_required: false });
      await fillForm();

      expect(screen.queryByTestId("turnstile-widget")).toBeNull();
      expect(signInButton()).toBeEnabled();
      fireEvent.click(signInButton());

      await waitFor(() => expect(mockLogin).toHaveBeenCalledTimes(1));
      expect(mockLogin.mock.calls[0]).toEqual([
        "user@example.com",
        "password123",
        undefined,
        undefined,
        undefined,
      ]);
    },
  );

  it("keeps the wrong-credentials message for a failed sign-in", async () => {
    mockGetAuthConfig.mockResolvedValue(CONFIG);
    mockLogin.mockRejectedValue(new FakeApiError(401, "AUTH-001"));
    await fillForm();
    fireEvent.click(signInButton());

    expect(await screen.findByText("invalidCredentials")).toBeTruthy();
    expect(mockGetAuthConfig).toHaveBeenCalledTimes(1);
  });

  it("reads the config again when a sign-in is refused for a missing token", async () => {
    // The first read fails: the fallback config has no site key.
    mockGetAuthConfig.mockRejectedValueOnce(new Error("down"));
    mockGetAuthConfig.mockResolvedValue({
      ...CONFIG,
      turnstile_site_key: SITE_KEY,
    });
    mockLogin.mockRejectedValueOnce(new FakeApiError(403, "AUTH-314"));
    mockLogin.mockResolvedValue({ success: true, mfa_required: false });
    await fillForm();
    expect(screen.queryByTestId("turnstile-widget")).toBeNull();
    fireEvent.click(signInButton());

    expect(await screen.findByText("verificationFailed")).toBeTruthy();
    // The widget appears, the button waits for it, and the retry has a token.
    const widget = await screen.findByTestId("turnstile-widget");
    expect(mockGetAuthConfig).toHaveBeenCalledTimes(2);
    expect(signInButton()).toBeDisabled();
    fireEvent.click(widget);
    fireEvent.click(signInButton());
    await waitFor(() => expect(mockLogin).toHaveBeenCalledTimes(2));
    expect(mockLogin.mock.calls[1][4]).toBe("token-1");
  });

  it("stays as it is when that second read fails too", async () => {
    mockGetAuthConfig.mockRejectedValue(new Error("down"));
    mockLogin.mockRejectedValue(new FakeApiError(403, "AUTH-314"));
    await fillForm();
    fireEvent.click(signInButton());

    expect(await screen.findByText("verificationFailed")).toBeTruthy();
    await waitFor(() => expect(mockGetAuthConfig).toHaveBeenCalledTimes(2));
    expect(screen.queryByTestId("turnstile-widget")).toBeNull();
    expect(signInButton()).toBeEnabled();
  });
});

describe("/login with a site key", () => {
  beforeEach(() => {
    mockGetAuthConfig.mockResolvedValue({
      ...CONFIG,
      turnstile_site_key: SITE_KEY,
    });
  });

  it("renders the light widget for the login action", async () => {
    await fillForm();
    const widget = screen.getByTestId("turnstile-widget");
    expect(widget.dataset.siteKey).toBe(SITE_KEY);
    expect(widget.dataset.action).toBe("login");
    expect(widget.dataset.theme).toBe("light");
  });

  it("keeps sign-in disabled until the widget gives a token", async () => {
    await fillForm();
    expect(signInButton()).toBeDisabled();

    fireEvent.click(screen.getByTestId("turnstile-widget"));
    expect(signInButton()).toBeEnabled();
  });

  it("sends the token and resets the widget after a success", async () => {
    mockLogin.mockResolvedValue({ success: true, mfa_required: false });
    await fillForm();
    fireEvent.click(screen.getByTestId("turnstile-widget"));
    fireEvent.click(signInButton());

    await waitFor(() => expect(mockRouter.push).toHaveBeenCalled());
    expect(mockLogin.mock.calls[0][4]).toBe("token-1");
    expect(turnstileSpy.resets).toBe(1);
  });

  it("resets after wrong credentials and needs a new token", async () => {
    mockLogin.mockRejectedValueOnce(new FakeApiError(401, "AUTH-001"));
    mockLogin.mockResolvedValueOnce({ success: true, mfa_required: false });
    await fillForm();
    fireEvent.click(screen.getByTestId("turnstile-widget"));
    fireEvent.click(signInButton());

    expect(await screen.findByText("invalidCredentials")).toBeTruthy();
    expect(turnstileSpy.resets).toBe(1);
    expect(signInButton()).toBeDisabled();

    fireEvent.click(screen.getByTestId("turnstile-widget"));
    fireEvent.click(signInButton());
    await waitFor(() => expect(mockLogin).toHaveBeenCalledTimes(2));
    expect(mockLogin.mock.calls[1][4]).toBe("token-2");
    await waitFor(() => expect(turnstileSpy.resets).toBe(2));
  });

  it("shows the verification message when the token is refused", async () => {
    mockLogin.mockRejectedValue(new FakeApiError(403, "AUTH-314"));
    await fillForm();
    fireEvent.click(screen.getByTestId("turnstile-widget"));
    fireEvent.click(signInButton());

    expect(await screen.findByText("verificationFailed")).toBeTruthy();
    expect(screen.queryByText("invalidCredentials")).toBeNull();
    expect(turnstileSpy.resets).toBe(1);
    // The key is known: the config is not read again.
    expect(mockGetAuthConfig).toHaveBeenCalledTimes(1);
  });

  it("resets when the sign-in stops at the second step", async () => {
    mockLogin.mockResolvedValue({
      success: true,
      mfa_required: true,
      mfa_session_token: "mfa-token",
      mfa_methods: ["totp"],
    });
    await fillForm();
    fireEvent.click(screen.getByTestId("turnstile-widget"));
    fireEvent.click(signInButton());

    await waitFor(() => expect(turnstileSpy.resets).toBe(1));
    expect(screen.queryByTestId("turnstile-widget")).toBeNull();
  });
});

describe("/login while /auth/config has not answered", () => {
  // The page reads the config itself and renders the password form only once
  // it has it: there is no form to submit before the site key is known.
  it("renders no password form, and with the key the button waits for a token", async () => {
    let answer: (config: unknown) => void = () => {};
    mockGetAuthConfig.mockReturnValue(
      new Promise((resolve) => {
        answer = resolve;
      }),
    );
    render(<LoginPage />);
    await act(async () => {});

    expect(screen.queryByLabelText("loginId")).toBeNull();
    expect(screen.queryByRole("button", { name: "signIn" })).toBeNull();

    await act(async () => answer({ ...CONFIG, turnstile_site_key: SITE_KEY }));

    expect(screen.getByLabelText("loginId")).toBeTruthy();
    expect(screen.getByTestId("turnstile-widget")).toBeTruthy();
    expect(signInButton()).toBeDisabled();
    expect(mockLogin).not.toHaveBeenCalled();
  });
});
