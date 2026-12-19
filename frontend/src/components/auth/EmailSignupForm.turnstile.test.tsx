/**
 * "Sign up with email" with Turnstile (#3243): no widget and the request as
 * before without a site key; with one, the submit waits for a token, the
 * token rides the request, and the widget is reset after every attempt.
 */
import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";

vi.mock("next-intl", () => ({
  useTranslations: () => (k: string) => k,
}));

const { mockRequest, mockSiteKey, mockRefresh, FakeApiError } = vi.hoisted(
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
      mockRequest: vi.fn(),
      mockSiteKey: vi.fn<(enabled?: boolean) => string | null>(),
      mockRefresh: vi.fn(),
      FakeApiError,
    };
  },
);
vi.mock("@/lib/auth/emailSignup", () => ({
  requestEmailSignup: (...a: unknown[]) => mockRequest(...a),
  rememberSignupReturnTo: vi.fn(),
}));
vi.mock("@/lib/api/base", () => ({ ApiError: FakeApiError }));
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
import { EmailSignupForm } from "./EmailSignupForm";

// Cloudflare's documented dummy site key ("always passes").
const SITE_KEY = "1x00000000000000000000AA";

function type(address: string) {
  fireEvent.change(screen.getByLabelText("request.emailLabel"), {
    target: { value: address },
  });
}
const submitButton = () =>
  screen.getByRole("button", { name: "request.submit" });

beforeEach(() => {
  mockRequest.mockReset();
  mockRequest.mockResolvedValue(undefined);
  mockSiteKey.mockReset();
  mockSiteKey.mockReturnValue(null);
  mockRefresh.mockReset();
  mockRefresh.mockResolvedValue(null);
  resetTurnstileSpy();
});

describe("EmailSignupForm without a site key", () => {
  it("shows no widget and sends the request as before", async () => {
    render(<EmailSignupForm defaultOpen invite="inv_tok" />);
    expect(screen.queryByTestId("turnstile-widget")).toBeNull();

    type("new@example.com");
    expect(submitButton()).toBeEnabled();
    fireEvent.click(submitButton());

    await screen.findByText("request.sentTitle");
    expect(mockRequest).toHaveBeenCalledTimes(1);
    expect(mockRequest.mock.calls[0]).toEqual([
      { email: "new@example.com", invite: "inv_tok" },
    ]);
    expect(Object.keys(mockRequest.mock.calls[0][0])).not.toContain(
      "turnstileToken",
    );
  });

  it("reads the site key again when the request is refused for a missing token", async () => {
    // The config read failed: no widget, yet Turnstile is on.
    mockRequest.mockRejectedValueOnce(new FakeApiError(403, "AUTH-314"));
    mockRefresh.mockImplementation(async () => {
      mockSiteKey.mockReturnValue(SITE_KEY);
      return SITE_KEY;
    });
    render(<EmailSignupForm defaultOpen />);
    type("new@example.com");
    fireEvent.click(submitButton());

    expect(await screen.findByText("verificationFailed")).toBeTruthy();
    expect(mockRefresh).toHaveBeenCalledTimes(1);
    // The widget is there now, and the retry carries its token.
    fireEvent.click(await screen.findByTestId("turnstile-widget"));
    fireEvent.click(submitButton());
    await screen.findByText("request.sentTitle");
    expect(mockRequest.mock.calls[1][0]).toMatchObject({
      turnstileToken: "token-1",
    });
  });

  it("does not read the site key again for another failure", async () => {
    mockRequest.mockRejectedValueOnce(new FakeApiError(429));
    render(<EmailSignupForm defaultOpen />);
    type("new@example.com");
    fireEvent.click(submitButton());

    expect(await screen.findByText("request.tooManyRequests")).toBeTruthy();
    expect(mockRefresh).not.toHaveBeenCalled();
  });

  it("does not read the site key until the form is open", () => {
    render(<EmailSignupForm />);
    expect(mockSiteKey).toHaveBeenLastCalledWith(false);
    fireEvent.click(screen.getByRole("button", { name: "request.toggle" }));
    expect(mockSiteKey).toHaveBeenLastCalledWith(true);
  });
});

describe("EmailSignupForm with a site key", () => {
  beforeEach(() => mockSiteKey.mockReturnValue(SITE_KEY));

  it("renders the widget for the sign-up action, light unless themed", () => {
    const { unmount } = render(<EmailSignupForm defaultOpen />);
    const widget = screen.getByTestId("turnstile-widget");
    expect(widget.dataset.siteKey).toBe(SITE_KEY);
    expect(widget.dataset.action).toBe("email_signup");
    expect(widget.dataset.theme).toBe("light");
    unmount();

    render(<EmailSignupForm defaultOpen themed />);
    expect(screen.getByTestId("turnstile-widget").dataset.theme).toBe("auto");
  });

  it("keeps the submit disabled until the widget gives a token", () => {
    render(<EmailSignupForm defaultOpen />);
    type("new@example.com");
    expect(submitButton()).toBeDisabled();

    fireEvent.click(screen.getByTestId("turnstile-widget"));
    expect(submitButton()).toBeEnabled();
  });

  it("sends the token and resets the widget after a success", async () => {
    render(<EmailSignupForm defaultOpen />);
    type("new@example.com");
    fireEvent.click(screen.getByTestId("turnstile-widget"));
    fireEvent.click(submitButton());

    await screen.findByText("request.sentTitle");
    expect(mockRequest.mock.calls[0]).toEqual([
      {
        email: "new@example.com",
        invite: undefined,
        turnstileToken: "token-1",
      },
    ]);
    expect(turnstileSpy.resets).toBe(1);
  });

  it("resets after a refusal, shows the verification message and needs a new token", async () => {
    mockRequest.mockRejectedValueOnce(new FakeApiError(403, "AUTH-314"));
    render(<EmailSignupForm defaultOpen />);
    type("new@example.com");
    fireEvent.click(screen.getByTestId("turnstile-widget"));
    fireEvent.click(submitButton());

    await waitFor(() =>
      expect(screen.getByRole("alert").textContent).toBe("verificationFailed"),
    );
    expect(turnstileSpy.resets).toBe(1);
    expect(submitButton()).toBeDisabled();

    fireEvent.click(screen.getByTestId("turnstile-widget"));
    fireEvent.click(submitButton());
    await screen.findByText("request.sentTitle");
    expect(mockRequest.mock.calls[1][0].turnstileToken).toBe("token-2");
    expect(turnstileSpy.resets).toBe(2);
  });

  it("resets after any other failure too, with that failure's message", async () => {
    mockRequest.mockRejectedValueOnce(new FakeApiError(429));
    render(<EmailSignupForm defaultOpen />);
    type("new@example.com");
    fireEvent.click(screen.getByTestId("turnstile-widget"));
    fireEvent.click(submitButton());

    await waitFor(() =>
      expect(screen.getByRole("alert").textContent).toBe(
        "request.tooManyRequests",
      ),
    );
    expect(turnstileSpy.resets).toBe(1);
    expect(submitButton()).toBeDisabled();
  });
});
