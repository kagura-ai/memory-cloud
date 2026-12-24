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
import { stubInstantDigest } from "@/test/instantDigest";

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
let mockUser: Record<string, unknown> | null;
vi.mock("@/contexts/AuthContext", () => ({
  useAuth: () => ({ user: mockUser }),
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
/** An account that signs up right after the code is kept. */
const newUser = (override: Record<string, unknown> = {}) => ({
  id: "a",
  current_workspace_id: "ws-1",
  createdAtLocal: Date.now() + 1000,
  ...override,
});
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
  stubInstantDigest();
  window.sessionStorage.clear();
  window.localStorage.clear();
  mockFeatures = { referrals: true };
  mockUser = newUser();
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
    mockUser = newUser({ current_workspace_id: null });
    rememberReferralCode(CODE);
    await show();
    expect(mockToast.mock.calls[0][0].description).toBe(
      en.referrals.redeem.successNoBonus,
    );
    // A new user may own no workspace yet: the bonus waits for one.
    expect(mockLoadUsage).not.toHaveBeenCalled();
  });

  it.each([
    ["REFERRAL-001", 400, "invalidAfterSignUp"],
    ["REFERRAL-002", 400, "ownCode"],
    ["REFERRAL-003", 400, "alreadyRedeemed"],
    ["REFERRAL-004", 400, "windowClosed"],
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

  it("sends nothing for a user who redeemed the same code, however late", async () => {
    vi.useFakeTimers({ toFake: ["Date"] });
    try {
      rememberReferralCode(CODE);
      await show();
      cleanup();
      vi.setSystemTime(Date.now() + 48 * 60 * 60 * 1000);
      mockUser = newUser();
      rememberReferralCode(CODE);
      await show();
      expect(mockRedeem).toHaveBeenCalledTimes(1);
      expect(mockToast).toHaveBeenCalledTimes(1);
      expect(hasReferralCode()).toBe(false);
    } finally {
      vi.useRealTimers();
    }
  });

  describe.each([
    ["a busy workspace", refusal("RES-002", 409)],
    ["a server error", refusal(undefined, 503)],
    ["a network error", refusal(undefined, 0)],
  ])("after %s", (_label, error) => {
    const KEY = "kagura:referral-code";
    const RECORDS = "kagura:referral-claim";
    const outcomes = () =>
      Object.values(
        JSON.parse(window.localStorage.getItem(RECORDS) ?? "{}") as Record<
          string,
          { outcome: string }
        >,
      ).map((record) => record.outcome);
    const pass = (ms: number) =>
      act(async () => {
        await vi.advanceTimersByTimeAsync(ms);
      });

    beforeEach(() => {
      vi.useFakeTimers();
      mockUser = newUser();
    });
    afterEach(() => {
      cleanup();
      vi.useRealTimers();
    });

    it("tries again in place and tells the result once", async () => {
      mockRedeem.mockRejectedValueOnce(error).mockRejectedValueOnce(error);
      rememberReferralCode(CODE);
      await show();
      await pass(999);
      expect(mockRedeem).toHaveBeenCalledTimes(1);
      await pass(1);
      expect(mockRedeem).toHaveBeenCalledTimes(2);
      await pass(2_999);
      expect(mockRedeem).toHaveBeenCalledTimes(2);
      expect(mockToast).not.toHaveBeenCalled();
      await pass(1);
      expect(mockRedeem).toHaveBeenCalledTimes(3);
      expect(mockToast).toHaveBeenCalledTimes(1);
      expect(mockToast.mock.calls[0][0].variant).toBeUndefined();
      expect(outcomes()).toEqual(["answered"]);
      expect(hasReferralCode()).toBe(false);
    });

    it("puts the code back after three attempts, for the next page load", async () => {
      mockRedeem.mockRejectedValue(error);
      rememberReferralCode(CODE);
      const before = window.localStorage.getItem(KEY);
      const view = await show();
      await pass(4_000);
      expect(mockRedeem).toHaveBeenCalledTimes(3);
      expect(mockToast).toHaveBeenCalledExactlyOnceWith({
        title: en.referrals.redeem.refusedTitle,
        description: en.referrals.redeem.tryInSettings,
        variant: "destructive",
      });
      expect(window.localStorage.getItem(KEY)).toBe(before);
      expect(outcomes()).toEqual(["failed"]);

      // Nothing more from this mount, also when the user is read again.
      mockUser = newUser({ createdAtLocal: Date.now() });
      await act(async () => view.rerender(tree()));
      await pass(60_000);
      expect(mockRedeem).toHaveBeenCalledTimes(3);
      view.unmount();

      mockRedeem.mockResolvedValue(grant());
      await show();
      expect(mockRedeem).toHaveBeenCalledTimes(4);
      expect(mockToast).toHaveBeenCalledTimes(2);
      expect(outcomes()).toEqual(["answered"]);
      expect(hasReferralCode()).toBe(false);
    });

    it("tries for the same user when the link is opened a day later", async () => {
      mockRedeem.mockRejectedValue(error);
      rememberReferralCode(CODE);
      const view = await show();
      await pass(4_000);
      view.unmount();
      const { createdAtLocal } = mockUser as { createdAtLocal: number };
      // The code put back has expired: the account is older than this one.
      vi.setSystemTime(Date.now() + 25 * 60 * 60 * 1000);
      expect(rememberReferralCode(CODE)).toBe("kept");
      expect(createdAtLocal).toBeLessThan(Date.now() - 24 * 60 * 60 * 1000);
      mockRedeem.mockClear().mockResolvedValue(grant());
      await show();
      expect(mockRedeem).toHaveBeenCalledTimes(1);
    });

    it("stops when it unmounts while waiting; the next mount goes on", async () => {
      mockRedeem.mockRejectedValueOnce(error);
      rememberReferralCode(CODE);
      const before = window.localStorage.getItem(KEY);
      const view = await show();
      view.unmount();
      expect(window.localStorage.getItem(KEY)).toBe(before);
      await pass(10_000);
      expect(mockRedeem).toHaveBeenCalledTimes(1);
      expect(mockToast).not.toHaveBeenCalled();
      await show();
      expect(mockRedeem).toHaveBeenCalledTimes(2);
      expect(mockToast).toHaveBeenCalledTimes(1);
    });

    it("keeps the code when the page goes away while waiting", async () => {
      mockRedeem.mockRejectedValueOnce(error);
      rememberReferralCode(CODE);
      await show();
      expect(hasReferralCode()).toBe(false);
      window.dispatchEvent(new Event("pagehide"));
      expect(hasReferralCode()).toBe(true);
      await pass(10_000);
      expect(mockRedeem).toHaveBeenCalledTimes(1);
    });

    it("sends one series from two tabs", async () => {
      mockRedeem.mockRejectedValue(error);
      rememberReferralCode(CODE);
      await show(
        <>
          {tree()}
          {tree()}
        </>,
      );
      await pass(10_000);
      expect(mockRedeem).toHaveBeenCalledTimes(3);
      expect(mockToast).toHaveBeenCalledTimes(1);
    });

    it("does not call a redeem that went through refused", async () => {
      // The first call paid, but its answer was lost.
      mockRedeem
        .mockRejectedValueOnce(error)
        .mockRejectedValueOnce(refusal("REFERRAL-003"));
      rememberReferralCode(CODE);
      await show();
      await pass(1_000);
      expect(mockRedeem).toHaveBeenCalledTimes(2);
      expect(mockToast).not.toHaveBeenCalled();
      expect(mockLoadUsage).toHaveBeenCalledWith("ws-1", { force: true });
      expect(outcomes()).toEqual(["answered"]);
      expect(hasReferralCode()).toBe(false);
    });
  });

  it.each([401, 403, 429])(
    "keeps the code without another attempt after a %s",
    async (status) => {
      mockRedeem.mockRejectedValue(refusal(undefined, status));
      rememberReferralCode(CODE);
      await show();
      expect(mockRedeem).toHaveBeenCalledTimes(1);
      expect(mockToast).toHaveBeenCalledTimes(1);
      expect(hasReferralCode()).toBe(true);
    },
  );

  it("leaves neither the user id nor the code in storage", async () => {
    mockUser = newUser({ id: "user-1234" });
    rememberReferralCode(CODE);
    await show();
    const all = JSON.stringify({ ...window.localStorage });
    expect(all).toContain("answered");
    expect(all).not.toContain("user-1234");
    expect(all).not.toContain(CODE);
  });

  it.each(["REFERRAL-001", "REFERRAL-002", "REFERRAL-003", "REFERRAL-004"])(
    "does not ask again after %s",
    async (code) => {
      mockRedeem.mockRejectedValue(refusal(code));
      for (let visit = 0; visit < 2; visit += 1) {
        rememberReferralCode(CODE);
        await show();
        cleanup();
      }
      expect(mockRedeem).toHaveBeenCalledTimes(1);
      expect(mockToast).toHaveBeenCalledTimes(1);
      expect(hasReferralCode()).toBe(false);
    },
  );

  it("drops the code silently for an account older than it", async () => {
    // Somebody else opened the link in this browser and left.
    mockUser = newUser({
      createdAtLocal: Date.now() - 2 * 24 * 60 * 60 * 1000,
    });
    rememberReferralCode(CODE);
    await show();
    expect(mockRedeem).not.toHaveBeenCalled();
    expect(mockToast).not.toHaveBeenCalled();
    expect(hasReferralCode()).toBe(false);
  });

  it("sends nothing and keeps the code without a creation time", async () => {
    mockUser = newUser({ createdAtLocal: undefined }); // an older backend
    rememberReferralCode(CODE);
    await show();
    expect(mockRedeem).not.toHaveBeenCalled();
    expect(mockToast).not.toHaveBeenCalled();
    expect(hasReferralCode()).toBe(true);
  });

  it("redeems for the next user of the browser with the same code", async () => {
    rememberReferralCode(CODE);
    await show();
    cleanup(); // the session is lost without a sign-out
    mockUser = newUser({ id: "b", current_workspace_id: null });
    rememberReferralCode(CODE);
    await show();
    expect(mockRedeem).toHaveBeenCalledTimes(2);
    expect(mockRedeem).toHaveBeenLastCalledWith(CODE);
  });

  it("redeems in another tab than the one that kept the code", async () => {
    rememberReferralCode(CODE);
    window.sessionStorage.clear(); // a new tab has a session storage of its own
    await show();
    expect(mockRedeem).toHaveBeenCalledExactlyOnceWith(CODE);
  });

  it("calls once for two tabs open at the same time", async () => {
    rememberReferralCode(CODE);
    await show(
      <>
        {tree()}
        {tree()}
      </>,
    );
    expect(mockRedeem).toHaveBeenCalledTimes(1);
  });

  it("sends nothing for a code older than 24 hours", async () => {
    vi.useFakeTimers({ toFake: ["Date"] });
    try {
      rememberReferralCode(CODE);
      vi.setSystemTime(Date.now() + 24 * 60 * 60 * 1000 + 1);
      mockUser = newUser();
      await show();
      expect(mockRedeem).not.toHaveBeenCalled();
      expect(mockToast).not.toHaveBeenCalled();
    } finally {
      vi.useRealTimers();
    }
  });

  it.each([
    ["nobody is signed in", null],
    ["the terms step is open", newUser({ terms_acceptance_required: true })],
  ])("waits and keeps the code while %s", async (_label, user) => {
    mockUser = user;
    rememberReferralCode(CODE);
    const view = await show();
    expect(mockRedeem).not.toHaveBeenCalled();
    expect(hasReferralCode()).toBe(true);
    mockUser = newUser();
    await act(async () => view.rerender(tree()));
    expect(mockRedeem).toHaveBeenCalledTimes(1);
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
    const { localStorage } = window;
    const read = vi.spyOn(localStorage, "getItem");
    const write = vi.spyOn(localStorage, "setItem");
    const remove = vi.spyOn(localStorage, "removeItem");
    hasReferralCode(); // the spies do see a read
    expect(read).toHaveBeenCalledTimes(1);
    read.mockClear();
    await show();
    expect(mockRedeem).not.toHaveBeenCalled();
    expect(mockToast).not.toHaveBeenCalled();
    for (const spy of [read, write, remove]) {
      expect(spy.mock.calls.flat().join()).not.toContain("referral");
      spy.mockRestore();
    }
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
