/**
 * Forgot-password page while the Turnstile site key is being read (#3243),
 * with the real `useTurnstileSiteKey`: the submit is disabled until
 * `/auth/config` has answered, so no request goes out without the token the
 * server is about to ask for. A failed read leaves the form usable.
 */
import { beforeEach, describe, expect, it, vi } from "vitest";
import {
  act,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";

const mockT = (key: string) => key;
vi.mock("next-intl", () => ({ useTranslations: () => mockT }));

vi.mock("@/hooks/use-toast", () => ({ useToast: () => ({ toast: vi.fn() }) }));

const { mockRequestReset, mockGetAuthConfig } = vi.hoisted(() => ({
  mockRequestReset: vi.fn(),
  mockGetAuthConfig: vi.fn(),
}));
vi.mock("@/lib/auth/auth", () => ({
  requestPasswordReset: (...a: unknown[]) => mockRequestReset(...a),
  getAuthConfig: () => mockGetAuthConfig(),
}));
vi.mock("@/hooks/useSystemFeatures", () => ({
  usePasswordLoginOff: () => false,
}));
vi.mock(
  "@/components/auth/TurnstileWidget",
  () => import("@/test/fakeTurnstileWidget"),
);

import { __resetTurnstileSiteKey } from "@/hooks/useTurnstileSiteKey";
import { resetTurnstileSpy } from "@/test/fakeTurnstileWidget";
import ForgotPasswordPage from "./page";

// Cloudflare's documented dummy site key ("always passes").
const SITE_KEY = "1x00000000000000000000AA";
const CONFIG = {
  password_login_enabled: true,
  google_oauth_enabled: false,
  github_oauth_enabled: false,
};

const submitButton = () =>
  screen.getByRole("button", { name: "forgot.submit" });
function type(email: string) {
  fireEvent.change(screen.getByLabelText("forgot.emailLabel"), {
    target: { value: email },
  });
}

/** A config read the test answers when it chooses. */
function pendingConfig() {
  let resolve: (config: unknown) => void = () => {};
  let reject: (error: Error) => void = () => {};
  mockGetAuthConfig.mockReturnValue(
    new Promise((res, rej) => {
      resolve = res;
      reject = rej;
    }),
  );
  return {
    answer: (config: unknown) => act(async () => resolve(config)),
    fail: () => act(async () => reject(new Error("down"))),
  };
}

beforeEach(() => {
  __resetTurnstileSiteKey();
  mockGetAuthConfig.mockReset();
  mockRequestReset.mockReset();
  mockRequestReset.mockResolvedValue(undefined);
  resetTurnstileSpy();
});

describe("ForgotPasswordPage while the site key is being read", () => {
  it("keeps the submit disabled, and a submitted form sends nothing", async () => {
    pendingConfig();
    render(<ForgotPasswordPage />);
    type("person@example.com");

    expect(submitButton()).toBeDisabled();
    fireEvent.submit(submitButton().closest("form")!);
    await Promise.resolve();
    expect(mockRequestReset).not.toHaveBeenCalled();
  });

  it("enables the submit once the read says Turnstile is off", async () => {
    const config = pendingConfig();
    render(<ForgotPasswordPage />);
    type("person@example.com");
    expect(submitButton()).toBeDisabled();

    await config.answer(CONFIG);

    expect(screen.queryByTestId("turnstile-widget")).toBeNull();
    expect(submitButton()).toBeEnabled();
    fireEvent.click(submitButton());
    await screen.findByText("forgot.sent");
    expect(mockRequestReset.mock.calls).toEqual([["person@example.com"]]);
  });

  it("shows the widget and waits for its token once the read gives a key", async () => {
    const config = pendingConfig();
    render(<ForgotPasswordPage />);
    type("person@example.com");

    await config.answer({ ...CONFIG, turnstile_site_key: SITE_KEY });

    const widget = screen.getByTestId("turnstile-widget");
    expect(submitButton()).toBeDisabled();
    fireEvent.click(widget);
    expect(submitButton()).toBeEnabled();
    fireEvent.click(submitButton());
    await screen.findByText("forgot.sent");
    expect(mockRequestReset.mock.calls).toEqual([
      ["person@example.com", "token-1"],
    ]);
  });

  it("enables the submit when the read fails", async () => {
    const config = pendingConfig();
    render(<ForgotPasswordPage />);
    type("person@example.com");
    expect(submitButton()).toBeDisabled();

    await config.fail();

    expect(screen.queryByTestId("turnstile-widget")).toBeNull();
    expect(submitButton()).toBeEnabled();
  });

  it("is enabled from the first render when the answer is cached", async () => {
    mockGetAuthConfig.mockResolvedValue(CONFIG);
    const first = render(<ForgotPasswordPage />);
    type("person@example.com");
    await waitFor(() => expect(submitButton()).toBeEnabled());
    first.unmount();

    render(<ForgotPasswordPage />);
    type("person@example.com");
    expect(submitButton()).toBeEnabled();
    expect(mockGetAuthConfig).toHaveBeenCalledTimes(1);
  });
});
