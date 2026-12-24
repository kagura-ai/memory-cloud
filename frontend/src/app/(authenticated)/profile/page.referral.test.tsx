/**
 * Account settings offer the referral code entry (#3310) only where the
 * program is on, and only while the card says it shows. The card has its own
 * suite (ReferralCodeSettings.test.tsx).
 */

import { render, screen } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import ProfilePage from "./page";

vi.mock("next-intl", () => ({
  useTranslations: () => (key: string) => key,
  useLocale: () => "en",
}));
vi.mock("@/components/account/DeleteAccountSection", () => ({ DeleteAccountSection: () => null }));
vi.mock("@/components/auth/PasswordSettings", () => ({ default: () => null }));
vi.mock("@/components/auth/LinkedAccounts", () => ({ default: () => null }));
vi.mock("@/components/auth/ConnectedAccounts", () => ({ default: () => null }));

const mockCard = vi.fn();
let mockVisible = true;
vi.mock("@/components/referrals/ReferralCodeSettings", async () => {
  const { useEffect } = await vi.importActual<typeof import("react")>("react");
  return {
    ReferralCodeSettings: ({
      onVisibilityChange,
    }: {
      onVisibilityChange: (visible: boolean) => void;
    }) => {
      mockCard();
      useEffect(() => {
        onVisibilityChange(mockVisible);
      }, [onVisibilityChange]);
      return null;
    },
  };
});

vi.mock("@/contexts/AuthContext", () => ({
  useAuth: () => ({
    user: { id: "u-1", name: "Owner", email: "owner@example.test", auth_method: "password" },
    refetchUser: vi.fn(),
  }),
}));
vi.mock("@/hooks/use-toast", () => ({ useToast: () => ({ toast: vi.fn() }) }));

let mockFeatures: Record<string, boolean> | null = null;
vi.mock("@/hooks/useSystemFeatures", () => ({
  useSystemFeatures: () => mockFeatures,
  useSystemInfo: () => (mockFeatures ? { features: mockFeatures } : null),
  isSystemInfoUnavailable: () => false,
  usePasswordLoginOff: () => mockFeatures?.password_login === false,
}));

vi.mock("@/lib/api/base", () => {
  class ApiError extends Error {
    status = 500;
  }
  return {
    updateUserProfile: vi.fn(),
    apiClient: { get: vi.fn().mockRejectedValue(new ApiError()), post: vi.fn(), put: vi.fn() },
    ApiError,
  };
});
vi.mock("next/navigation", () => ({
  useRouter: () => ({ push: vi.fn(), replace: vi.fn() }),
  useSearchParams: () => ({ get: () => null }),
}));

describe("Referral code section on Account settings (#3310)", () => {
  beforeEach(() => {
    mockCard.mockClear();
    mockVisible = true;
  });

  it("is listed while the card shows", () => {
    mockFeatures = { referrals: true };
    render(<ProfilePage />);
    expect(screen.getByRole("link", { name: "sections.referral" })).toHaveAttribute(
      "href",
      "#profile-referral",
    );
    expect(screen.getByRole("region", { name: "sections.referral" })).toBeVisible();
  });

  it("leaves no link and no landmark once the user cannot redeem", () => {
    mockFeatures = { referrals: true };
    mockVisible = false;
    render(<ProfilePage />);
    expect(screen.queryByRole("link", { name: "sections.referral" })).toBeNull();
    expect(screen.queryByRole("region", { name: "sections.referral" })).toBeNull();
  });

  it.each([
    ["off", { referrals: false }],
    ["absent", {}],
    ["unknown", null],
  ])("does not mount the card when the flag is %s", (_label, features) => {
    mockFeatures = features;
    render(<ProfilePage />);
    expect(mockCard).not.toHaveBeenCalled();
    expect(document.getElementById("profile-referral")).toBeNull();
  });
});
