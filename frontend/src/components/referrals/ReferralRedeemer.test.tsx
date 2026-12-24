/**
 * The automatic redeem after a sign-in (#3310): one call per kept code,
 * whatever the answer. Real catalogues, so each refusal is checked as the text
 * the user reads.
 */
import { StrictMode } from "react";
import { act, cleanup, render } from "@testing-library/react";
import { NextIntlClientProvider } from "next-intl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { ApiError } from "@/lib/api/base";
import {
  hasReferralCode,
  rememberReferralCode,
} from "@/lib/auth/referralCode";
import en from "@/messages/en.json";
import ja from "@/messages/ja.json";

const mockRedeem = vi.fn();
vi.mock("@/lib/api/referrals", () => ({
  redeemReferral: (...a: unknown[]) => mockRedeem(...a),
}));
const mockToast = vi.fn();
vi.mock("@/hooks/use-toast", () => ({
  useToast: () => ({ toast: mockToast }),
}));
let mockFeatures: Record<string, boolean> | null;
vi.mock("@/hooks/useSystemFeatures", () => ({
  useSystemFeatures: () => mockFeatures,
}));
let mockWorkspaceId: string | null;
vi.mock("@/contexts/WorkspaceContext", () => ({
  useWorkspace: () => ({ currentWorkspaceId: mockWorkspaceId }),
}));
const mockLoadUsage = vi.fn();
vi.mock("@/lib/usageCurrentStore", () => ({
  loadUsageCurrent: (...a: unknown[]) => mockLoadUsage(...a),
}));

import { ReferralRedeemer } from "./ReferralRedeemer";

const CODE = "FriendCode_1-ab";
const grant = (bonus = 500) => ({
  id: "g1",
  granted_at: "2030-01-01T00:00:00Z",
  referrer_bonus_memories: 500,
  referred_bonus_memories: bonus,
  revoked_at: null,
});
const refusal = (error: string | undefined, status = 400) =>
  new ApiError({ error, status, message: "server text" });

const tree = (locale: "en" | "ja" = "en") => (
  <NextIntlClientProvider locale={locale} messages={locale === "en" ? en : ja}>
    <ReferralRedeemer />
  </NextIntlClientProvider>
);
/** Render and let the answer land. */
async function show(ui = tree()) {
  let view!: ReturnType<typeof render>;
  await act(async () => {
    view = render(ui);
  });
  return view;
}

beforeEach(() => {
  vi.clearAllMocks();
  window.sessionStorage.clear();
  window.localStorage.clear();
  mockFeatures = { referrals: true };
  mockWorkspaceId = "ws-1";
  mockLoadUsage.mockResolvedValue({});
  mockRedeem.mockResolvedValue(grant());
});
afterEach(cleanup);

describe("ReferralRedeemer (#3310)", () => {
  it("redeems the kept code, says the bonus and re-reads the usage", async () => {
    rememberReferralCode(CODE);
    await show();
    expect(mockRedeem).toHaveBeenCalledTimes(1);
    expect(mockRedeem).toHaveBeenCalledWith(CODE);
    expect(mockToast).toHaveBeenCalledTimes(1);
    expect(mockToast).toHaveBeenCalledWith({
      title: en.referrals.redeem.successTitle,
      description: "Referral bonus: +500 to your memory limit.",
    });
    expect(mockLoadUsage).toHaveBeenCalledWith("ws-1", { force: true });
    expect(hasReferralCode()).toBe(false);
  });

  it("names no amount when the deployment gives the new user none", async () => {
    mockRedeem.mockResolvedValue(grant(0));
    mockWorkspaceId = null;
    rememberReferralCode(CODE);
    await show();
    expect(mockToast.mock.calls[0][0].description).toBe(
      en.referrals.redeem.successNoBonus,
    );
    // A new user may own no workspace yet: the bonus waits for one.
    expect(mockLoadUsage).not.toHaveBeenCalled();
  });

  it.each([
    ["REFERRAL-001", 400, "invalid"],
    ["REFERRAL-002", 400, "ownCode"],
    ["REFERRAL-003", 400, "alreadyRedeemed"],
    ["REFERRAL-004", 400, "windowClosed"],
    ["RES-002", 409, "tryInSettings"],
    [undefined, 500, "tryInSettings"],
  ] as const)(
    "shows the message for %s (%s) once and does not retry",
    async (code, status, key) => {
      for (const [locale, messages] of [
        ["en", en],
        ["ja", ja],
      ] as const) {
        window.localStorage.clear();
        mockRedeem.mockReset().mockRejectedValue(refusal(code, status));
        mockToast.mockReset();
        rememberReferralCode(CODE);
        const view = await show(tree(locale));
        await act(async () => view.rerender(tree(locale)));
        view.unmount();
        await show(tree(locale)); // a reload
        expect(mockRedeem).toHaveBeenCalledTimes(1);
        expect(mockToast).toHaveBeenCalledTimes(1);
        expect(mockToast).toHaveBeenCalledWith({
          title: messages.referrals.redeem.refusedTitle,
          description: messages.referrals.redeem[key],
          variant: "destructive",
        });
        expect(hasReferralCode()).toBe(false);
        cleanup();
      }
    },
  );

  it("calls once and still answers under strict mode's double effect", async () => {
    rememberReferralCode(CODE);
    await show(<StrictMode>{tree()}</StrictMode>);
    expect(mockRedeem).toHaveBeenCalledTimes(1);
    expect(mockToast).toHaveBeenCalledTimes(1);
  });

  it("shows the answer that lands after the layout changed", async () => {
    let answer!: (g: unknown) => void;
    mockRedeem.mockReturnValue(new Promise((r) => (answer = r)));
    rememberReferralCode(CODE);
    const view = await show();
    // The code is gone before the answer: a reload now would not send it.
    expect(hasReferralCode()).toBe(false);
    view.unmount();
    await show();
    await act(async () => answer(grant()));
    expect(mockRedeem).toHaveBeenCalledTimes(1);
    expect(mockToast).toHaveBeenCalledTimes(1);
  });

  it("sends nothing from a second tab with the same code, however late", async () => {
    vi.useFakeTimers({ toFake: ["Date"] });
    try {
      rememberReferralCode(CODE);
      await show();
      cleanup();
      vi.setSystemTime(Date.now() + 24 * 60 * 60 * 1000);
      // The other tab: its own sessionStorage, the same localStorage.
      rememberReferralCode(CODE);
      await show();
      expect(mockRedeem).toHaveBeenCalledTimes(1);
      expect(mockToast).toHaveBeenCalledTimes(1);
      expect(hasReferralCode()).toBe(false);
    } finally {
      vi.useRealTimers();
    }
  });

  it("does nothing without a kept code", async () => {
    await show();
    expect(mockRedeem).not.toHaveBeenCalled();
    expect(mockToast).not.toHaveBeenCalled();
  });

  it.each([
    ["off", { referrals: false }],
    ["not sent by an older backend", {}],
    ["still loading", null],
  ])("sends nothing while the flag is %s", async (_label, features) => {
    mockFeatures = features;
    rememberReferralCode(CODE);
    await show();
    expect(mockRedeem).not.toHaveBeenCalled();
    expect(mockToast).not.toHaveBeenCalled();
  });

  it("redeems once the flags arrive", async () => {
    mockFeatures = null;
    rememberReferralCode(CODE);
    const view = await show();
    mockFeatures = { referrals: true };
    await act(async () => view.rerender(tree()));
    expect(mockRedeem).toHaveBeenCalledTimes(1);
  });
});
