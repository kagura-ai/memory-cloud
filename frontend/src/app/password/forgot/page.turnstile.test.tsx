/**
 * Forgot-password page with Turnstile (#3243): no widget and the request as
 * before without a site key; with one, the submit waits for a token, the
 * token rides the request, and the widget is reset after every attempt.
 */
import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";

const mockT = (key: string) => key;
vi.mock("next-intl", () => ({ useTranslations: () => mockT }));

const mockToast = vi.fn();
vi.mock("@/hooks/use-toast", () => ({
  useToast: () => ({ toast: mockToast }),
}));

const { mockRequestReset, mockSiteKey, mockRefresh, FakeApiError } = vi.hoisted(
  () => {
    class FakeApiError extends Error {
      readonly status: number;
      readonly error?: string;
      constructor(status: number, error?: string) {
        super("fake");
        this.status = status;
        this.error = error;
      }
    }
    return {
      mockRequestReset: vi.fn(),
      mockSiteKey: vi.fn<(enabled?: boolean) => string | null>(),
      mockRefresh: vi.fn(),
      FakeApiError,
    };
  },
);
vi.mock("@/lib/auth/auth", () => ({
  requestPasswordReset: (...a: unknown[]) => mockRequestReset(...a),
}));
vi.mock("@/lib/api/base", () => ({ ApiError: FakeApiError }));
vi.mock("@/hooks/useSystemFeatures", () => ({
  usePasswordLoginOff: () => false,
}));
vi.mock("@/hooks/useTurnstileSiteKey", () => ({
  useTurnstileSiteKey: (enabled?: boolean) => ({
    siteKey: mockSiteKey(enabled),
    loading: false,
  }),
  refreshTurnstileSiteKey: () => mockRefresh(),
}));
vi.mock(
  "@/components/auth/TurnstileWidget",
  () => import("@/test/fakeTurnstileWidget"),
);

import { resetTurnstileSpy, turnstileSpy } from "@/test/fakeTurnstileWidget";
import ForgotPasswordPage from "./page";

// Cloudflare's documented dummy site key ("always passes").
const SITE_KEY = "1x00000000000000000000AA";

function type(email: string) {
  fireEvent.change(screen.getByLabelText("forgot.emailLabel"), {
    target: { value: email },
  });
}
const submitButton = () =>
  screen.getByRole("button", { name: "forgot.submit" });

beforeEach(() => {
  mockRequestReset.mockReset();
  mockRequestReset.mockResolvedValue(undefined);
  mockToast.mockReset();
  mockSiteKey.mockReset();
  mockSiteKey.mockReturnValue(null);
  mockRefresh.mockReset();
  mockRefresh.mockResolvedValue(null);
  resetTurnstileSpy();
});

describe("ForgotPasswordPage without a site key", () => {
  it("shows no widget and sends the address alone", async () => {
    render(<ForgotPasswordPage />);
    expect(screen.queryByTestId("turnstile-widget")).toBeNull();

    type(" person@example.com ");
    expect(submitButton()).toBeEnabled();
    fireEvent.click(submitButton());

    await screen.findByText("forgot.sent");
    expect(mockRequestReset.mock.calls).toEqual([["person@example.com"]]);
    expect(mockRefresh).not.toHaveBeenCalled();
  });

  it("reads the site key again when the request is refused for a missing token", async () => {
    // The config read failed: no widget, yet Turnstile is on.
    mockRequestReset.mockRejectedValueOnce(new FakeApiError(403, "AUTH-314"));
    // The re-read hands the key to the hook.
    mockRefresh.mockImplementation(async () => {
      mockSiteKey.mockReturnValue(SITE_KEY);
      return SITE_KEY;
    });
    render(<ForgotPasswordPage />);
    type("person@example.com");
    fireEvent.click(submitButton());

    await waitFor(() => expect(mockRefresh).toHaveBeenCalledTimes(1));
    expect(mockToast.mock.calls[0][0]).toMatchObject({
      description: "verificationFailed",
    });
    // The widget is there now, and the retry carries its token.
    fireEvent.click(await screen.findByTestId("turnstile-widget"));
    fireEvent.click(submitButton());
    await screen.findByText("forgot.sent");
    expect(mockRequestReset.mock.calls[1]).toEqual([
      "person@example.com",
      "token-1",
    ]);
  });

  it("does not read the site key again for another failure", async () => {
    mockRequestReset.mockRejectedValueOnce(new FakeApiError(429));
    render(<ForgotPasswordPage />);
    type("person@example.com");
    fireEvent.click(submitButton());

    await waitFor(() => expect(mockToast).toHaveBeenCalledTimes(1));
    expect(mockRefresh).not.toHaveBeenCalled();
  });
});

describe("ForgotPasswordPage with a site key", () => {
  beforeEach(() => mockSiteKey.mockReturnValue(SITE_KEY));

  it("renders the widget for the reset action", () => {
    render(<ForgotPasswordPage />);
    const widget = screen.getByTestId("turnstile-widget");
    expect(widget.dataset.siteKey).toBe(SITE_KEY);
    expect(widget.dataset.action).toBe("password_reset");
  });

  it("keeps the submit disabled until the widget gives a token", () => {
    render(<ForgotPasswordPage />);
    type("person@example.com");
    expect(submitButton()).toBeDisabled();

    fireEvent.click(screen.getByTestId("turnstile-widget"));
    expect(submitButton()).toBeEnabled();
  });

  it("sends the token and resets the widget after a success", async () => {
    render(<ForgotPasswordPage />);
    type("person@example.com");
    fireEvent.click(screen.getByTestId("turnstile-widget"));
    fireEvent.click(submitButton());

    await screen.findByText("forgot.sent");
    expect(mockRequestReset.mock.calls).toEqual([
      ["person@example.com", "token-1"],
    ]);
    expect(turnstileSpy.resets).toBe(1);
  });

  it("resets after a refusal, says so and needs a new token", async () => {
    mockRequestReset.mockRejectedValueOnce(new FakeApiError(403, "AUTH-314"));
    render(<ForgotPasswordPage />);
    type("person@example.com");
    fireEvent.click(screen.getByTestId("turnstile-widget"));
    fireEvent.click(submitButton());

    await waitFor(() => expect(mockToast).toHaveBeenCalledTimes(1));
    expect(mockToast.mock.calls[0][0]).toMatchObject({
      description: "verificationFailed",
      variant: "destructive",
    });
    expect(turnstileSpy.resets).toBe(1);
    expect(submitButton()).toBeDisabled();
    // The key is known: nothing to read again.
    expect(mockRefresh).not.toHaveBeenCalled();

    fireEvent.click(screen.getByTestId("turnstile-widget"));
    fireEvent.click(submitButton());
    await screen.findByText("forgot.sent");
    expect(mockRequestReset.mock.calls[1]).toEqual([
      "person@example.com",
      "token-2",
    ]);
    expect(turnstileSpy.resets).toBe(2);
  });

  it("resets after a rate limit too, with the rate-limit message", async () => {
    mockRequestReset.mockRejectedValueOnce(new FakeApiError(429));
    render(<ForgotPasswordPage />);
    type("person@example.com");
    fireEvent.click(screen.getByTestId("turnstile-widget"));
    fireEvent.click(submitButton());

    await waitFor(() => expect(mockToast).toHaveBeenCalledTimes(1));
    expect(mockToast.mock.calls[0][0]).toMatchObject({
      description: "tooManyRequests",
    });
    expect(turnstileSpy.resets).toBe(1);
  });
});
