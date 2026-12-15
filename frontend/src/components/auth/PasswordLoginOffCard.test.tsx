/**
 * #3162: with password sign-in switched off (`features.password_login ===
 * false`) the forgot-password page and the emailed reset / set-up links show
 * "not available on this deployment" instead of a form the server refuses.
 * An absent flag (an older backend, a failed fetch) keeps the forms.
 */

import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen } from "@testing-library/react";

const mockT = (key: string) => key;
vi.mock("next-intl", () => ({ useTranslations: () => mockT }));
vi.mock("next/navigation", () => ({
  useSearchParams: () => ({ get: () => "tok-1" }),
  useRouter: () => ({ replace: vi.fn() }),
  usePathname: () => "/password/reset",
}));
vi.mock("@/contexts/AuthContext", () => ({
  useAuth: () => ({ refetchUser: vi.fn() }),
}));
vi.mock("@/hooks/use-toast", () => ({ useToast: () => ({ toast: vi.fn() }) }));
vi.mock("@/lib/auth/auth", () => ({
  requestPasswordReset: vi.fn(),
  resetPassword: vi.fn(),
  setupPassword: vi.fn(),
}));
vi.mock("@/lib/api/base", () => ({ ApiError: class extends Error {} }));

let mockFeatures: Record<string, boolean> | null = null;
vi.mock("@/hooks/useSystemFeatures", () => ({
  usePasswordLoginOff: () => mockFeatures?.password_login === false,
}));

import ForgotPasswordPage from "@/app/password/forgot/page";
import { PasswordLinkPage } from "./PasswordLinkPage";

const PAGES = [
  ["the forgot-password page", () => <ForgotPasswordPage />],
  ["the reset link", () => <PasswordLinkPage mode="reset" />],
  ["the set-up link", () => <PasswordLinkPage mode="setup" />],
] as const;

beforeEach(() => {
  mockFeatures = null;
});

describe("password pages with password sign-in off", () => {
  it.each(PAGES)("%s says it is not available", (_name, page) => {
    mockFeatures = { password_login: false };
    render(page());
    expect(screen.getByText("loginOff.title")).toBeTruthy();
    expect(screen.getByText("loginOff.body")).toBeTruthy();
    expect(screen.getByRole("link", { name: "backToLogin" })).toHaveAttribute(
      "href",
      "/login",
    );
    expect(screen.queryByRole("button")).toBeNull();
  });

  it.each(PAGES)(
    "%s keeps its form while the flag is absent or true",
    (_n, page) => {
      const cases: (Record<string, boolean> | null)[] = [
        null,
        {},
        { password_login: true },
      ];
      for (const features of cases) {
        mockFeatures = features;
        const view = render(page());
        expect(screen.queryByText("loginOff.title")).toBeNull();
        expect(screen.getByRole("button")).toBeTruthy();
        view.unmount();
      }
    },
  );
});
