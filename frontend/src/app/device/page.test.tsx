/**
 * Tests for Device Authorization page (Issue #536).
 *
 * Covers: code input, auto-verify from URL param, consent approve/deny,
 * and terminal states (success, denied, error, expired).
 */

import {
  afterEach,
  beforeEach,
  describe,
  expect,
  it,
  onTestFinished,
  vi,
} from "vitest";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";

import { ApiError } from "@/lib/api";
import enMessages from "@/messages/en.json";
import jaMessages from "@/messages/ja.json";
import { hasReferralCode, rememberReferralCode } from "@/lib/auth/referralCode";
import DevicePage from "./page";

// ---------- Mocks ------------------------------------------------------------

const mockVerifyDeviceCode = vi.fn();
const mockConfirmDevice = vi.fn();

vi.mock("@/lib/auth/auth", () => ({
  getAuthUrl: vi.fn(),
  getGitHubAuthUrl: vi.fn(),
  getAuthConfig: vi.fn(),
  loginWithPassword: vi.fn(),
  verifyMfa: vi.fn(),
  verifyDeviceCode: (...args: unknown[]) => mockVerifyDeviceCode(...args),
  confirmDevice: (...args: unknown[]) => mockConfirmDevice(...args),
}));

// Keys are rendered as-is unless a test sets a locale's messages (#1878).
let activeMessages: Record<string, unknown> | null = null;

function lookupMessage(key: string): string {
  let node: unknown = activeMessages;
  for (const part of key.split(".")) {
    node = (node as Record<string, unknown> | undefined)?.[part];
  }
  return typeof node === "string" ? node : key;
}

vi.mock("next-intl", () => ({
  useTranslations: () => (k: string, params?: Record<string, string>) => {
    if (params?.scope) return k.replace("{scope}", params.scope);
    return activeMessages ? lookupMessage(k) : k;
  },
  useLocale: () => "en",
}));

let mockFeatures: Record<string, boolean> | null = null;
vi.mock("@/hooks/useSystemFeatures", () => ({
  useSystemFeatures: () => mockFeatures,
}));
const mockRedeemReferral = vi.fn();
vi.mock("@/lib/api/referrals", () => ({
  redeemReferral: (...args: unknown[]) => mockRedeemReferral(...args),
}));

const mockRouterReplace = vi.fn();
const mockSearchParams = new URLSearchParams();
vi.mock("next/navigation", () => ({
  useRouter: () => ({ replace: mockRouterReplace, push: vi.fn() }),
  useSearchParams: () => mockSearchParams,
}));

const mockUseAuth = vi.fn();
vi.mock("@/contexts/AuthContext", () => ({
  useAuth: () => mockUseAuth(),
}));

const mockApiClientPost = vi.fn();

vi.mock("@/lib/api/base", async () => {
  const actual =
    await vi.importActual<typeof import("@/lib/api/base")>("@/lib/api/base");
  return {
    ...actual,
    apiClient: {
      get: vi.fn(),
      post: (...args: unknown[]) => mockApiClientPost(...args),
    },
  };
});

// ---------- Helpers ----------------------------------------------------------

function typeCode(code: string) {
  const input = screen.getByLabelText("device.codeLabel");
  for (const char of code) {
    fireEvent.change(input, {
      target: { value: input.getAttribute("value") + char },
    });
  }
  return input;
}

beforeEach(() => {
  activeMessages = null;
  mockFeatures = null;
  mockVerifyDeviceCode.mockReset();
  mockConfirmDevice.mockReset();
  mockRouterReplace.mockReset();
  // Default: authenticated user. Override per-test with mockUseAuth.mockReturnValue({...}).
  mockUseAuth.mockReturnValue({
    user: {
      id: "u1",
      email: "test@example.com",
      name: "Test",
      picture: "",
      role: "user" as const,
    },
    isLoading: false,
    isAuthenticated: true,
    logout: vi.fn(),
    refetchUser: vi.fn(),
  });
  // Clear URL params between tests
  for (const key of [...mockSearchParams.keys()]) {
    mockSearchParams.delete(key);
  }
  mockApiClientPost.mockReset();
  mockApiClientPost.mockResolvedValue(undefined);
});

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

// ---------- Tests ------------------------------------------------------------

describe("DevicePage", () => {
  it("renders code input form", () => {
    render(<DevicePage />);
    expect(screen.getByText("device.title")).toBeDefined();
    expect(screen.getByText("device.description")).toBeDefined();
    expect(screen.getByLabelText("device.codeLabel")).toBeDefined();
  });

  it("pins light tokens on the forced-light card (#3137)", () => {
    render(<DevicePage />);
    expect(
      screen.getByLabelText("device.codeLabel").closest(".surface-light"),
    ).not.toBeNull();
  });

  it("shows verifying state while checking code", async () => {
    mockVerifyDeviceCode.mockImplementation(
      () => new Promise(() => {}), // never resolves
    );
    render(<DevicePage />);

    const input = screen.getByLabelText("device.codeLabel");
    fireEvent.change(input, { target: { value: "ABCD1234" } });
    fireEvent.keyDown(input, { key: "Enter" });

    await waitFor(() => {
      expect(screen.getByText("device.verifying")).toBeDefined();
    });
  });

  it("shows consent screen with client info", async () => {
    mockVerifyDeviceCode.mockResolvedValue({
      user_code: "ABCD1234",
      client_name: "Test CLI",
      scope: "memory:read memory:write",
      expires_at: "2026-01-01T00:00:00Z",
      is_authorized: false,
      is_expired: false,
    });
    render(<DevicePage />);

    const input = screen.getByLabelText("device.codeLabel");
    fireEvent.change(input, { target: { value: "ABCD1234" } });
    fireEvent.keyDown(input, { key: "Enter" });

    await waitFor(() => {
      expect(screen.getByText("device.consentTitle")).toBeDefined();
      expect(screen.getByText("Test CLI")).toBeDefined();
      expect(screen.getByText("device.approve")).toBeDefined();
      expect(screen.getByText("device.deny")).toBeDefined();
    });
  });

  it("shows success screen after approve", async () => {
    mockVerifyDeviceCode.mockResolvedValue({
      user_code: "ABCD1234",
      client_name: "Test CLI",
      scope: "memory:read",
      expires_at: "2026-01-01T00:00:00Z",
      is_authorized: false,
      is_expired: false,
    });
    mockConfirmDevice.mockResolvedValue({
      status: "approved",
      user_code: "ABCD1234",
    });
    render(<DevicePage />);

    const input = screen.getByLabelText("device.codeLabel");
    fireEvent.change(input, { target: { value: "ABCD1234" } });
    fireEvent.keyDown(input, { key: "Enter" });

    await waitFor(() => {
      expect(screen.getByText("device.approve")).toBeDefined();
    });
    fireEvent.click(screen.getByText("device.approve"));

    await waitFor(() => {
      expect(screen.getByText("device.successTitle")).toBeDefined();
      expect(screen.getByText("device.successMessage")).toBeDefined();
    });
  });

  it("shows denied screen after deny", async () => {
    mockVerifyDeviceCode.mockResolvedValue({
      user_code: "ABCD1234",
      client_name: "Test CLI",
      scope: "memory:read",
      expires_at: "2026-01-01T00:00:00Z",
      is_authorized: false,
      is_expired: false,
    });
    mockConfirmDevice.mockResolvedValue({
      status: "denied",
      user_code: "ABCD1234",
    });
    render(<DevicePage />);

    const input = screen.getByLabelText("device.codeLabel");
    fireEvent.change(input, { target: { value: "ABCD1234" } });
    fireEvent.keyDown(input, { key: "Enter" });

    await waitFor(() => {
      expect(screen.getByText("device.deny")).toBeDefined();
    });
    fireEvent.click(screen.getByText("device.deny"));

    await waitFor(() => {
      expect(screen.getByText("device.deniedTitle")).toBeDefined();
      expect(screen.getByText("device.deniedMessage")).toBeDefined();
    });
  });

  it("shows error when code is invalid", async () => {
    mockVerifyDeviceCode.mockRejectedValue(new Error("not found"));
    render(<DevicePage />);

    const input = screen.getByLabelText("device.codeLabel");
    fireEvent.change(input, { target: { value: "XXXXXXXX" } });
    fireEvent.keyDown(input, { key: "Enter" });

    await waitFor(() => {
      expect(screen.getByText("device.invalidCode")).toBeDefined();
    });
  });

  it("shows the rate-limit message, not invalidCode, on a 429 from verify (#1656)", async () => {
    mockVerifyDeviceCode.mockRejectedValue(
      new ApiError({
        message: "Too many attempts. Please try again later.",
        status: 429,
      }),
    );
    render(<DevicePage />);

    const input = screen.getByLabelText("device.codeLabel");
    fireEvent.change(input, { target: { value: "ABCD1234" } });
    fireEvent.keyDown(input, { key: "Enter" });

    await waitFor(() => {
      expect(screen.getByText("device.rateLimited")).toBeDefined();
    });
    expect(screen.queryByText("device.invalidCode")).toBeNull();
  });

  it("shows the rate-limit message when the race re-verify gets a 429 (#1656)", async () => {
    mockVerifyDeviceCode
      .mockResolvedValueOnce({
        user_code: "ABCD1234",
        client_name: "Test CLI",
        scope: "memory:read",
        expires_at: "2026-01-01T00:00:00Z",
        is_authorized: false,
        is_expired: false,
      })
      .mockRejectedValueOnce(
        new ApiError({
          message: "Too many attempts. Please try again later.",
          status: 429,
        }),
      );
    mockConfirmDevice.mockRejectedValue(
      new ApiError({
        message: "This code has already been processed",
        status: 409,
      }),
    );
    render(<DevicePage />);

    const input = screen.getByLabelText("device.codeLabel");
    fireEvent.change(input, { target: { value: "ABCD1234" } });
    fireEvent.keyDown(input, { key: "Enter" });

    await waitFor(() => {
      expect(screen.getByText("device.approve")).toBeDefined();
    });
    fireEvent.click(screen.getByText("device.approve"));

    // The error phase with device info renders the banner in both the code
    // input block and the consent-retry block, so match all of them.
    await waitFor(() => {
      expect(screen.getAllByText("device.rateLimited").length).toBeGreaterThan(0);
    });
    expect(
      screen.queryByText("This code has already been processed"),
    ).toBeNull();
  });

  it("auto-verifies from URL user_code param", async () => {
    mockSearchParams.set("user_code", "URL12345");
    mockVerifyDeviceCode.mockResolvedValue({
      user_code: "URL12345",
      client_name: "URL Client",
      scope: "memory:read",
      expires_at: "2026-01-01T00:00:00Z",
      is_authorized: false,
      is_expired: false,
    });
    render(<DevicePage />);

    await waitFor(() => {
      expect(screen.getByText("URL Client")).toBeDefined();
    });
  });

  it("shows success immediately for already-authorized code", async () => {
    mockVerifyDeviceCode.mockResolvedValue({
      user_code: "AUTH1234",
      client_name: "Test CLI",
      scope: "memory:read",
      expires_at: "2026-01-01T00:00:00Z",
      is_authorized: true,
      is_expired: false,
    });
    render(<DevicePage />);

    const input = screen.getByLabelText("device.codeLabel");
    fireEvent.change(input, { target: { value: "AUTH1234" } });
    fireEvent.keyDown(input, { key: "Enter" });

    await waitFor(() => {
      expect(screen.getByText("device.successTitle")).toBeDefined();
    });
  });

  it("transitions to success on 409 already-authorized during confirm", async () => {
    mockVerifyDeviceCode.mockResolvedValue({
      user_code: "ABCD1234",
      client_name: "Test CLI",
      scope: "memory:read",
      expires_at: "2026-01-01T00:00:00Z",
      is_authorized: false,
      is_expired: false,
    });
    mockConfirmDevice.mockRejectedValue(
      new ApiError({
        message: "This code has already been authorized",
        status: 409,
      }),
    );
    render(<DevicePage />);

    const input = screen.getByLabelText("device.codeLabel");
    fireEvent.change(input, { target: { value: "ABCD1234" } });
    fireEvent.keyDown(input, { key: "Enter" });

    await waitFor(() => {
      expect(screen.getByText("device.approve")).toBeDefined();
    });
    fireEvent.click(screen.getByText("device.approve"));

    await waitFor(() => {
      expect(screen.getByText("device.successTitle")).toBeDefined();
    });
  });

  // --- Refusals under the owner lock (#1878) ---

  describe("confirm refused under the owner lock (#1878)", () => {
    const pendingCode = {
      user_code: "ABCD1234",
      client_name: "Test CLI",
      scope: "memory:read",
      expires_at: "2026-01-01T00:00:00Z",
      is_authorized: false,
      is_expired: false,
    };

    async function approve(messages: typeof enMessages) {
      mockVerifyDeviceCode.mockResolvedValue(pendingCode);
      render(<DevicePage />);

      const input = screen.getByLabelText(messages.device.codeLabel);
      fireEvent.change(input, { target: { value: "ABCD1234" } });
      fireEvent.keyDown(input, { key: "Enter" });

      await waitFor(() => {
        expect(screen.getByText(messages.device.approve)).toBeDefined();
      });
      fireEvent.click(screen.getByText(messages.device.approve));
    }

    it.each([
      ["en", enMessages],
      ["ja", jaMessages as typeof enMessages],
    ])(
      "shows the localized account-busy message on a 503 (%s)",
      async (_locale, messages) => {
        activeMessages = messages;
        mockConfirmDevice.mockRejectedValue(
          new ApiError({
            message: "The account is being updated; please try again.",
            status: 503,
          }),
        );

        await approve(messages);

        // The banner renders in both the code-input and the consent-retry block.
        await waitFor(() => {
          expect(
            screen.getAllByText(messages.device.accountBusy).length,
          ).toBeGreaterThan(0);
        });
        expect(messages.device.accountBusy).not.toBe("device.accountBusy");
        expect(
          screen.queryByText("The account is being updated; please try again."),
        ).toBeNull();
        // Nothing was decided, so the user can try the same code again.
        expect(screen.getByText(messages.device.tryAgain)).toBeDefined();
        expect(mockRouterReplace).not.toHaveBeenCalled();
      },
    );

    it("has a distinct account-busy message per locale", () => {
      expect(jaMessages.device.accountBusy).not.toBe(
        enMessages.device.accountBusy,
      );
    });

    it("reloads into login with return_to when the session is gone (401)", async () => {
      // A full document navigation: AuthProvider still holds the stale user,
      // and /login forwards a signed-in visitor back to return_to (#1594).
      const assign = vi.fn();
      const realLocation = Object.getOwnPropertyDescriptor(window, "location")!;
      Object.defineProperty(window, "location", {
        configurable: true,
        value: { ...window.location, assign },
      });
      onTestFinished(() => {
        Object.defineProperty(window, "location", realLocation);
      });
      mockConfirmDevice.mockRejectedValue(
        new ApiError({ message: "Authentication required", status: 401 }),
      );
      mockVerifyDeviceCode.mockResolvedValue(pendingCode);
      render(<DevicePage />);

      // The code was typed, not taken from the URL: return_to still carries it.
      const input = screen.getByLabelText("device.codeLabel");
      fireEvent.change(input, { target: { value: "ABCD1234" } });
      fireEvent.keyDown(input, { key: "Enter" });
      await waitFor(() => {
        expect(screen.getByText("device.approve")).toBeDefined();
      });
      fireEvent.click(screen.getByText("device.approve"));

      await waitFor(() => {
        expect(assign).toHaveBeenCalledWith(
          "/login?return_to=%2Fdevice%3Fuser_code%3DABCD1234",
        );
      });
      expect(mockRouterReplace).not.toHaveBeenCalled();
      expect(screen.queryByText("Authentication required")).toBeNull();
    });
  });

  // --- Auth guard tests (#772) ---

  describe("auth guard", () => {
    it("(a) redirects to login with encoded return_to when unauthenticated and user_code is present", async () => {
      mockUseAuth.mockReturnValue({ user: null, isLoading: false });
      mockSearchParams.set("user_code", "ABC12345");

      render(<DevicePage />);

      await waitFor(() => {
        expect(mockRouterReplace).toHaveBeenCalledWith(
          "/login?return_to=%2Fdevice%3Fuser_code%3DABC12345",
        );
      });
      expect(mockVerifyDeviceCode).not.toHaveBeenCalled();
    });

    it("(b) redirects to login with bare /device return_to when unauthenticated and no user_code", async () => {
      mockUseAuth.mockReturnValue({ user: null, isLoading: false });
      // No user_code set in mockSearchParams (cleared in beforeEach)

      render(<DevicePage />);

      await waitFor(() => {
        expect(mockRouterReplace).toHaveBeenCalledWith(
          "/login?return_to=%2Fdevice",
        );
      });
      expect(mockVerifyDeviceCode).not.toHaveBeenCalled();
    });

    it("(c) shows spinner and does not redirect or verify while auth is resolving", async () => {
      mockUseAuth.mockReturnValue({ user: null, isLoading: true });

      const { container } = render(<DevicePage />);

      // SpinnerLoading renders a div with the `animate-spin` CSS class — assert
      // it is actually present so the test fails if the component returns null
      // instead of a spinner (negative assertion alone would not catch that).
      expect(container.querySelector('[class*="animate-spin"]')).not.toBeNull();
      // The code input form must be absent while auth is resolving.
      expect(screen.queryByLabelText("device.codeLabel")).toBeNull();
      expect(mockVerifyDeviceCode).not.toHaveBeenCalled();
      expect(mockRouterReplace).not.toHaveBeenCalled();
    });

    it("(d) authed user sees the code input form and verify works normally", async () => {
      // Default beforeEach already sets authenticated user — confirm behavior preserved.
      render(<DevicePage />);

      expect(screen.getByLabelText("device.codeLabel")).toBeDefined();
      expect(mockRouterReplace).not.toHaveBeenCalled();
    });
  });

  it("discloses identity fields shared with the client on consent screen (#640)", async () => {
    mockVerifyDeviceCode.mockResolvedValue({
      user_code: "ABCD1234",
      client_name: "Test CLI",
      scope: "memory:read memory:write",
      expires_at: "2026-01-01T00:00:00Z",
      is_authorized: false,
      is_expired: false,
    });
    render(<DevicePage />);

    const input = screen.getByLabelText("device.codeLabel");
    fireEvent.change(input, { target: { value: "ABCD1234" } });
    fireEvent.keyDown(input, { key: "Enter" });

    await waitFor(() => {
      expect(screen.getByText("device.identityShareLabel")).toBeDefined();
      expect(screen.getByText("device.identityEmail")).toBeDefined();
      expect(screen.getByText("device.identityWorkspace")).toBeDefined();
    });
  });

  it("transitions to denied on 409 already-denied during confirm", async () => {
    mockVerifyDeviceCode.mockResolvedValue({
      user_code: "ABCD1234",
      client_name: "Test CLI",
      scope: "memory:read",
      expires_at: "2026-01-01T00:00:00Z",
      is_authorized: false,
      is_expired: false,
    });
    mockConfirmDevice.mockRejectedValue(
      new ApiError({
        message: "This code has already been denied",
        status: 409,
      }),
    );
    render(<DevicePage />);

    const input = screen.getByLabelText("device.codeLabel");
    fireEvent.change(input, { target: { value: "ABCD1234" } });
    fireEvent.keyDown(input, { key: "Enter" });

    await waitFor(() => {
      expect(screen.getByText("device.deny")).toBeDefined();
    });
    fireEvent.click(screen.getByText("device.deny"));

    await waitFor(() => {
      expect(screen.getByText("device.deniedTitle")).toBeDefined();
    });
  });
});

describe("device page audit ping on unauth (#779)", () => {
  it("fires POST /api/v1/oauth/device/audit-unauth with prefix before redirecting unauth user", async () => {
    mockUseAuth.mockReturnValue({
      user: null,
      isLoading: false,
      isAuthenticated: false,
    });
    mockSearchParams.set("user_code", "ABCD1234");

    render(<DevicePage />);

    await waitFor(() => {
      expect(mockApiClientPost).toHaveBeenCalledWith(
        "/api/v1/oauth/device/audit-unauth",
        { user_code_prefix: "ABCD" },
      );
    });
    expect(mockRouterReplace).toHaveBeenCalledWith(
      "/login?return_to=%2Fdevice%3Fuser_code%3DABCD1234",
    );

    mockSearchParams.delete("user_code");
  });

  it("sends empty user_code_prefix when no code in URL", async () => {
    mockUseAuth.mockReturnValue({
      user: null,
      isLoading: false,
      isAuthenticated: false,
    });
    mockSearchParams.delete("user_code");

    render(<DevicePage />);

    await waitFor(() => {
      expect(mockApiClientPost).toHaveBeenCalledWith(
        "/api/v1/oauth/device/audit-unauth",
        { user_code_prefix: "" },
      );
    });
  });

  it("still redirects even if audit ping rejects (fire-and-forget)", async () => {
    mockUseAuth.mockReturnValue({
      user: null,
      isLoading: false,
      isAuthenticated: false,
    });
    mockApiClientPost.mockRejectedValueOnce(new Error("network down"));
    mockSearchParams.set("user_code", "WXYZ5678");

    render(<DevicePage />);

    await waitFor(() => {
      expect(mockRouterReplace).toHaveBeenCalledWith(
        "/login?return_to=%2Fdevice%3Fuser_code%3DWXYZ5678",
      );
    });

    mockSearchParams.delete("user_code");
  });

  it("normalizes user_code_prefix: uppercases and strips non-alphanumeric characters", async () => {
    // user_code is uppercase alphanumeric (RFC 8628). A malformed/attacker-supplied
    // URL like `/device?user_code=ab<cd&ef` must not write garbage to audit logs.
    mockUseAuth.mockReturnValue({
      user: null,
      isLoading: false,
      isAuthenticated: false,
    });
    mockSearchParams.set("user_code", "ab<cd&ef");

    render(<DevicePage />);

    await waitFor(() => {
      expect(mockApiClientPost).toHaveBeenCalledWith(
        "/api/v1/oauth/device/audit-unauth",
        { user_code_prefix: "ABCD" },
      );
    });

    mockSearchParams.delete("user_code");
  });
});

describe("DevicePage — referral code kept across the sign-up (#3310)", () => {
  const signedInAs = (user: Record<string, unknown> | null) =>
    mockUseAuth.mockReturnValue({ user, isLoading: false });

  beforeEach(() => {
    window.localStorage.clear();
    mockFeatures = { referrals: true };
    mockRedeemReferral.mockReset().mockReturnValue(new Promise(() => {}));
    signedInAs({ id: "u1", created_at: new Date().toISOString() });
    rememberReferralCode("Friend_1");
  });

  it("is redeemed once, across the steps of the page", async () => {
    mockVerifyDeviceCode.mockResolvedValue({
      user_code: "ABCD1234",
      client_name: "Test CLI",
      scope: "memory:read",
      expires_at: "2026-01-01T00:00:00Z",
      is_authorized: false,
      is_expired: false,
    });
    mockSearchParams.set("user_code", "ABCD1234");
    render(<DevicePage />);
    await screen.findByText("Test CLI");
    expect(mockRedeemReferral).toHaveBeenCalledExactlyOnceWith("Friend_1");
    expect(hasReferralCode()).toBe(false);
  });

  it.each([
    ["nobody is signed in", null],
    [
      "the terms are not accepted",
      {
        id: "u1",
        created_at: new Date().toISOString(),
        terms_acceptance_required: true,
      },
    ],
  ])("stays kept while %s", async (_label, user) => {
    signedInAs(user);
    render(<DevicePage />);
    await waitFor(() => expect(mockUseAuth).toHaveBeenCalled());
    expect(mockRedeemReferral).not.toHaveBeenCalled();
    expect(hasReferralCode()).toBe(true);
  });
});
