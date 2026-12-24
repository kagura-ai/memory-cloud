/**
 * A new account that must sign in again before its first authenticated page
 * (`AUTH-313`) keeps its referral code (#3310): the real AuthProvider signs it
 * out and clears the identity-scoped state, the next sign-in redeems.
 */
import { cleanup, render, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import { ApiError } from "@/lib/api/base";
import { AuthProvider } from "@/contexts/AuthContext";
import { hasReferralCode, rememberReferralCode } from "@/lib/auth/referralCode";
import { ReferralRedeemer } from "./ReferralRedeemer";

const { push, getCurrentUser, logout, redeem } = vi.hoisted(() => ({
  push: vi.fn(),
  getCurrentUser: vi.fn(),
  logout: vi.fn(),
  redeem: vi.fn(),
}));
vi.mock("next/navigation", () => ({ useRouter: () => ({ push }) }));
vi.mock("next-intl", () => ({
  useTranslations: () => (key: string) => key,
  useLocale: () => "en",
}));
vi.mock("@/lib/auth/auth", () => ({ getCurrentUser, logout }));
vi.mock("@/lib/api/referrals", () => ({ redeemReferral: redeem }));
vi.mock("@/hooks/useSystemFeatures", () => ({
  useSystemFeatures: () => ({ referrals: true }),
}));

const show = () =>
  render(
    <AuthProvider>
      <ReferralRedeemer />
    </AuthProvider>,
  );

beforeEach(() => {
  window.localStorage.clear();
  redeem.mockReturnValue(new Promise(() => {}));
  logout.mockResolvedValue({ session_ended: true, active_user_id: null });
});
afterEach(cleanup);

it("redeems after the second sign-in", async () => {
  rememberReferralCode("Friend_1");
  getCurrentUser.mockRejectedValue(
    new ApiError({ error: "AUTH-313", message: "m", status: 401 }),
  );
  const first = show();
  await waitFor(() => expect(push).toHaveBeenCalledWith("/login"));
  expect(redeem).not.toHaveBeenCalled();
  expect(hasReferralCode()).toBe(true);
  first.unmount();

  getCurrentUser.mockResolvedValue({
    id: "alice",
    email: "a@example.test",
    name: "A",
    created_at: new Date().toISOString(),
  });
  show();
  await waitFor(() => expect(redeem).toHaveBeenCalledExactlyOnceWith("Friend_1"));
});
