/**
 * /login — the second step of a password sign-in offers what the server
 * names in `mfa_methods` (#3162): a code, a passkey, or both.
 *
 * The passkey prompt starts only from the button. Its failures are told
 * apart by `MfaPasskeyError.reason` (where it stopped and the HTTP status,
 * never server text): a cancelled prompt and a 429 keep the step, a 401 from
 * either request and an unfinished verify end it and return to the password
 * form.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";

const mockGetAuthConfig = vi.fn();
const mockLoginWithPassword = vi.fn();
const mockVerifyMfa = vi.fn();
vi.mock("@/lib/auth/auth", () => ({
  getAuthUrl: vi.fn(),
  getGitHubAuthUrl: vi.fn(),
  getAuthConfig: (...args: unknown[]) => mockGetAuthConfig(...args),
  loginWithPassword: (...args: unknown[]) => mockLoginWithPassword(...args),
  verifyMfa: (...args: unknown[]) => mockVerifyMfa(...args),
}));

const mockVerifyMfaWithPasskey = vi.fn();
vi.mock("@/lib/auth/passkeys", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/auth/passkeys")>();
  return {
    ...actual,
    verifyMfaWithPasskey: (...args: unknown[]) =>
      mockVerifyMfaWithPasskey(...args),
  };
});

vi.mock("@/contexts/AuthContext", () => ({
  useAuth: () => ({ user: null, isLoading: false }),
}));

const mockT = (k: string) => k;
vi.mock("next-intl", () => ({ useTranslations: () => mockT }));

const mockSearchParams = new URLSearchParams();
const mockPush = vi.fn();
const mockRouter = { push: mockPush, replace: vi.fn() };
vi.mock("next/navigation", () => ({
  useRouter: () => mockRouter,
  useSearchParams: () => mockSearchParams,
}));

vi.mock("@/hooks/useSystemFeatures", () => ({
  useSystemFeatures: () => null,
  useSystemInfo: () => ({ features: {}, terms_version: null }),
}));
vi.mock("@/components/LanguageSelector", () => ({
  LanguageSelector: () => null,
}));
vi.mock("@/components/auth/PasskeyLogin", () => ({ default: () => null }));

import { ApiError } from "@/lib/api/base";
import { MfaPasskeyError } from "@/lib/auth/passkeys";
import LoginPage from "./page";

const TOKEN = "pending-token";

function withWebAuthn(on: boolean) {
  if (on) {
    vi.stubGlobal("PublicKeyCredential", function PublicKeyCredential() {});
  } else {
    vi.stubGlobal("PublicKeyCredential", undefined);
  }
}

async function reachSecondStep(methods?: string[]) {
  mockLoginWithPassword.mockResolvedValue({
    success: true,
    mfa_required: true,
    mfa_session_token: TOKEN,
    ...(methods ? { mfa_methods: methods } : {}),
  });
  render(<LoginPage />);
  fireEvent.change(await screen.findByLabelText("loginId"), {
    target: { value: "admin@example.com" },
  });
  fireEvent.change(screen.getByLabelText("password"), {
    target: { value: "hunter2" },
  });
  fireEvent.click(screen.getByRole("checkbox", { name: /agreeToTerms/i }));
  fireEvent.click(screen.getByRole("button", { name: "signIn" }));
  await screen.findByText("mfaBackToSignIn");
}

beforeEach(() => {
  mockGetAuthConfig.mockResolvedValue({
    password_login_enabled: true,
    google_oauth_enabled: false,
    github_oauth_enabled: false,
  });
  mockLoginWithPassword.mockReset();
  mockVerifyMfa.mockReset();
  mockVerifyMfaWithPasskey.mockReset();
  mockPush.mockReset();
  withWebAuthn(true);
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe("/login — second step methods (#3162)", () => {
  it("offers the code alone when the server names no methods", async () => {
    await reachSecondStep();
    expect(screen.getByLabelText("totpCode")).toBeTruthy();
    expect(screen.queryByRole("button", { name: /mfaUsePasskey/ })).toBeNull();
    expect(screen.getByText("enterTotpCode")).toBeTruthy();
  });

  it("offers the code and a passkey, and starts no prompt by itself", async () => {
    await reachSecondStep(["totp", "passkey"]);
    expect(screen.getByLabelText("totpCode")).toBeTruthy();
    expect(screen.getByRole("button", { name: /mfaUsePasskey/ })).toBeTruthy();
    expect(mockVerifyMfaWithPasskey).not.toHaveBeenCalled();
  });

  it("offers the code alone on a browser without WebAuthn", async () => {
    withWebAuthn(false);
    await reachSecondStep(["totp", "passkey"]);
    expect(screen.getByLabelText("totpCode")).toBeTruthy();
    expect(screen.queryByRole("button", { name: /mfaUsePasskey/ })).toBeNull();
    expect(screen.queryByText("mfaPasskeyUnsupported")).toBeNull();
  });

  it("tells a passkey-only step on a browser without WebAuthn what to do", async () => {
    withWebAuthn(false);
    await reachSecondStep(["passkey"]);
    expect(screen.queryByLabelText("totpCode")).toBeNull();
    expect(screen.getByText("mfaPasskeyUnsupported")).toBeTruthy();
    expect(
      screen.getByRole("link", { name: "forgotPassword" }).getAttribute("href"),
    ).toBe("/password/forgot");
    expect(screen.getByText("mfaConfirmWithPasskey")).toBeTruthy();
  });

  it("finishes with the passkey from the button", async () => {
    mockVerifyMfaWithPasskey.mockResolvedValue("");
    await reachSecondStep(["totp", "passkey"]);
    fireEvent.click(screen.getByRole("button", { name: /mfaUsePasskey/ }));

    await waitFor(() =>
      expect(mockPush).toHaveBeenCalledWith("/workspace/dashboard"),
    );
    expect(mockVerifyMfaWithPasskey).toHaveBeenCalledTimes(1);
    expect(mockVerifyMfaWithPasskey).toHaveBeenCalledWith(TOKEN, undefined);
    expect(mockVerifyMfa).not.toHaveBeenCalled();
  });

  it.each([
    ["cancelled", "mfaPasskeyCancelled"],
    ["unavailable", "mfaPasskeyUnavailable"],
    ["rateLimited", "mfaTooManyAttempts"],
  ])("keeps the step after %s", async (reason, message) => {
    mockVerifyMfaWithPasskey.mockRejectedValue(
      new MfaPasskeyError(reason as never),
    );
    await reachSecondStep(["totp", "passkey"]);
    fireEvent.click(screen.getByRole("button", { name: /mfaUsePasskey/ }));

    expect(await screen.findByText(message)).toBeTruthy();
    expect(screen.getByLabelText("totpCode")).toBeTruthy();
    // Still usable: the button works again.
    mockVerifyMfaWithPasskey.mockResolvedValue("");
    fireEvent.click(screen.getByRole("button", { name: /mfaUsePasskey/ }));
    await waitFor(() => expect(mockVerifyMfaWithPasskey).toHaveBeenCalledTimes(2));
  });

  it.each([
    ["expired", "mfaStepExpired"],
    ["rejected", "mfaPasskeyRejected"],
    ["incomplete", "mfaPasskeyIncomplete"],
  ])("returns to the password form after %s", async (reason, message) => {
    mockVerifyMfaWithPasskey.mockRejectedValue(
      new MfaPasskeyError(reason as never),
    );
    await reachSecondStep(["totp", "passkey"]);
    fireEvent.click(screen.getByRole("button", { name: /mfaUsePasskey/ }));

    expect(await screen.findByText(message)).toBeTruthy();
    expect(screen.queryByLabelText("totpCode")).toBeNull();
    expect(screen.getByLabelText("loginId")).toBeTruthy();
    expect((screen.getByLabelText("password") as HTMLInputElement).value).toBe("");
  });

  it("returns to the password form from the link", async () => {
    await reachSecondStep(["totp", "passkey"]);
    fireEvent.click(screen.getByText("mfaBackToSignIn"));

    expect(await screen.findByLabelText("loginId")).toBeTruthy();
    expect(screen.queryByLabelText("totpCode")).toBeNull();
  });
});

// The code branch of the same step: a 401 from `/auth/mfa/verify` means the
// server already ended the step (the single-use key was taken and the pending
// token deleted), so every later code would be refused too. A 5xx may come
// after the step was taken, so it ends there as well. A 429 consumes nothing:
// the step stays.
describe("/login — a refused code (#3162)", () => {
  async function submitCode(code: string) {
    fireEvent.change(screen.getByLabelText("totpCode"), {
      target: { value: code },
    });
    fireEvent.click(screen.getByRole("button", { name: "verify" }));
  }

  it("returns to the password form after a 401", async () => {
    mockVerifyMfa.mockRejectedValue(
      new ApiError({ message: "Invalid TOTP code", status: 401 }),
    );
    await reachSecondStep(["totp"]);
    await submitCode("123456");

    expect(await screen.findByText("mfaCodeRejected")).toBeTruthy();
    expect(screen.queryByLabelText("totpCode")).toBeNull();
    expect(screen.getByLabelText("loginId")).toBeTruthy();
    expect((screen.getByLabelText("password") as HTMLInputElement).value).toBe("");
  });

  it("returns to the password form after a 503", async () => {
    // The server may have taken the step before the session write failed.
    mockVerifyMfa.mockRejectedValue(
      new ApiError({ message: "Sign in again", status: 503 }),
    );
    await reachSecondStep(["totp"]);
    await submitCode("123456");

    expect(await screen.findByText("mfaPasskeyIncomplete")).toBeTruthy();
    expect(screen.queryByLabelText("totpCode")).toBeNull();
    expect(screen.getByLabelText("loginId")).toBeTruthy();
  });

  it("keeps the step after a 429", async () => {
    mockVerifyMfa.mockRejectedValueOnce(
      new ApiError({ message: "Too many", status: 429 }),
    );
    await reachSecondStep(["totp"]);
    await submitCode("123456");

    expect(await screen.findByText("mfaTooManyAttempts")).toBeTruthy();
    expect(screen.getByLabelText("totpCode")).toBeTruthy();
    mockVerifyMfa.mockResolvedValue({ success: true, redirect_url: "" });
    fireEvent.click(screen.getByRole("button", { name: "verify" }));
    await waitFor(() =>
      expect(mockPush).toHaveBeenCalledWith("/workspace/dashboard"),
    );
    expect(mockVerifyMfa).toHaveBeenCalledTimes(2);
  });
});
