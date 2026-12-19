/**
 * EmailSignupForm while the Turnstile site key is being read (#3243), with
 * the real `useTurnstileSiteKey`: the submit is disabled until `/auth/config`
 * has answered, so no request goes out without the token the server is about
 * to ask for. A failed read leaves the form usable.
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

const { mockRequest, mockGetAuthConfig } = vi.hoisted(() => ({
  mockRequest: vi.fn(),
  mockGetAuthConfig: vi.fn(),
}));
vi.mock("@/lib/auth/emailSignup", () => ({
  requestEmailSignup: (...a: unknown[]) => mockRequest(...a),
  rememberSignupReturnTo: vi.fn(),
}));
vi.mock("@/lib/auth/auth", () => ({
  getAuthConfig: () => mockGetAuthConfig(),
}));
vi.mock(
  "@/components/auth/TurnstileWidget",
  () => import("@/test/fakeTurnstileWidget"),
);

import { __resetTurnstileSiteKey } from "@/hooks/useTurnstileSiteKey";
import { resetTurnstileSpy } from "@/test/fakeTurnstileWidget";
import { EmailSignupForm } from "./EmailSignupForm";

// Cloudflare's documented dummy site key ("always passes").
const SITE_KEY = "1x00000000000000000000AA";
const CONFIG = {
  password_login_enabled: true,
  google_oauth_enabled: false,
  github_oauth_enabled: false,
};

const submitButton = () =>
  screen.getByRole("button", { name: "request.submit" });
function type(address: string) {
  fireEvent.change(screen.getByLabelText("request.emailLabel"), {
    target: { value: address },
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
  mockRequest.mockReset();
  mockRequest.mockResolvedValue(undefined);
  resetTurnstileSpy();
});

describe("EmailSignupForm while the site key is being read", () => {
  it("keeps the submit disabled, and a submitted form sends nothing", async () => {
    pendingConfig();
    render(<EmailSignupForm defaultOpen />);
    type("new@example.com");

    expect(submitButton()).toBeDisabled();
    fireEvent.submit(submitButton().closest("form")!);
    await Promise.resolve();
    expect(mockRequest).not.toHaveBeenCalled();
  });

  it("reads nothing and shows no disabled submit while closed", () => {
    pendingConfig();
    render(<EmailSignupForm />);

    expect(mockGetAuthConfig).not.toHaveBeenCalled();
    expect(
      screen.getByRole("button", { name: "request.toggle" }),
    ).toBeEnabled();
  });

  it("is disabled from the render that opens the form", () => {
    pendingConfig();
    render(<EmailSignupForm />);
    fireEvent.click(screen.getByRole("button", { name: "request.toggle" }));
    type("new@example.com");

    expect(submitButton()).toBeDisabled();
  });

  it("enables the submit once the read says Turnstile is off", async () => {
    const config = pendingConfig();
    render(<EmailSignupForm defaultOpen invite="inv" />);
    type("new@example.com");
    expect(submitButton()).toBeDisabled();

    await config.answer(CONFIG);

    expect(screen.queryByTestId("turnstile-widget")).toBeNull();
    expect(submitButton()).toBeEnabled();
    fireEvent.click(submitButton());
    await screen.findByRole("status");
    expect(mockRequest.mock.calls).toEqual([
      [{ email: "new@example.com", invite: "inv" }],
    ]);
  });

  it("shows the widget and waits for its token once the read gives a key", async () => {
    const config = pendingConfig();
    render(<EmailSignupForm defaultOpen />);
    type("new@example.com");

    await config.answer({ ...CONFIG, turnstile_site_key: SITE_KEY });

    const widget = screen.getByTestId("turnstile-widget");
    expect(submitButton()).toBeDisabled();
    fireEvent.click(widget);
    expect(submitButton()).toBeEnabled();
    fireEvent.click(submitButton());
    await screen.findByRole("status");
    expect(mockRequest.mock.calls[0][0]).toMatchObject({
      email: "new@example.com",
      turnstileToken: "token-1",
    });
  });

  it("enables the submit when the read fails", async () => {
    const config = pendingConfig();
    render(<EmailSignupForm defaultOpen />);
    type("new@example.com");
    expect(submitButton()).toBeDisabled();

    await config.fail();

    expect(screen.queryByTestId("turnstile-widget")).toBeNull();
    expect(submitButton()).toBeEnabled();
  });

  it("is enabled from the first render when the answer is cached", async () => {
    mockGetAuthConfig.mockResolvedValue(CONFIG);
    const first = render(<EmailSignupForm defaultOpen />);
    type("new@example.com");
    await waitFor(() => expect(submitButton()).toBeEnabled());
    first.unmount();

    render(<EmailSignupForm defaultOpen />);
    type("new@example.com");
    expect(submitButton()).toBeEnabled();
    expect(mockGetAuthConfig).toHaveBeenCalledTimes(1);
  });
});
