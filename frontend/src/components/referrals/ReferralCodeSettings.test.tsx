/** The manual entry in the account settings (#3310), with the real catalogue. */
import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { NextIntlClientProvider } from "next-intl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { ApiError } from "@/lib/api/base";
import type { ReferralSummary } from "@/lib/api/referrals";
import { hasReferralCode, rememberReferralCode } from "@/lib/auth/referralCode";
import en from "@/messages/en.json";

const mockGetMine = vi.fn();
const mockRedeem = vi.fn();
vi.mock("@/lib/api/referrals", () => ({
  getMyReferral: () => mockGetMine(),
  redeemReferral: (...a: unknown[]) => mockRedeem(...a),
}));
const mockToast = vi.fn();
vi.mock("@/hooks/use-toast", () => ({
  useToast: () => ({ toast: mockToast }),
}));
vi.mock("@/contexts/AuthContext", () => ({
  useAuth: () => ({ user: { id: "u1", timezone: "UTC" } }),
}));
let mockWorkspaceId: string | null;
vi.mock("@/contexts/WorkspaceContext", () => ({
  useWorkspace: () => ({ currentWorkspaceId: mockWorkspaceId }),
}));
const mockLoadUsage = vi.fn();
vi.mock("@/lib/usageCurrentStore", () => ({
  loadUsageCurrent: (...a: unknown[]) => mockLoadUsage(...a),
}));

import { ReferralCodeSettings } from "./ReferralCodeSettings";

const NOW = new Date("2030-01-01T00:00:00Z");
const summary = (override: Partial<ReferralSummary> = {}): ReferralSummary => ({
  code: "Mine",
  max_grants: 3,
  used_grants: 0,
  remaining_grants: 3,
  referee_reward_memories: 500,
  referrer_reward_memories: 500,
  earned_memories: 0,
  can_redeem: true,
  redeem_window_ends_at: "2030-01-02T00:00:00Z",
  ...override,
});
const onVisibilityChange = vi.fn();
async function show() {
  await act(async () => {
    render(
      <NextIntlClientProvider locale="en" messages={en}>
        <ReferralCodeSettings onVisibilityChange={onVisibilityChange} />
      </NextIntlClientProvider>,
    );
  });
}
const field = () => screen.queryByLabelText(en.referrals.settings.label);
async function submit(value: string) {
  fireEvent.change(field()!, { target: { value } });
  await act(async () => {
    fireEvent.click(
      screen.getByRole("button", { name: en.referrals.settings.submit }),
    );
  });
}

beforeEach(() => {
  vi.clearAllMocks();
  vi.useFakeTimers({ now: NOW });
  mockWorkspaceId = "ws-1";
  mockLoadUsage.mockResolvedValue({});
  mockGetMine.mockResolvedValue(summary());
  mockRedeem.mockResolvedValue({ referred_bonus_memories: 500 });
});
afterEach(() => {
  cleanup();
  vi.useRealTimers();
});

describe("ReferralCodeSettings (#3310)", () => {
  it("shows a labelled entry with its end while the user can redeem", async () => {
    await show();
    expect(field()).toBeVisible();
    expect(screen.getByText(/You can enter a code until .*2030/)).toBeVisible();
    expect(onVisibilityChange).toHaveBeenLastCalledWith(true);
  });

  it.each([
    ["the server says no", summary({ can_redeem: false })],
    ["an older backend does not say", summary({ can_redeem: undefined })],
  ])("shows nothing when %s", async (_label, value) => {
    mockGetMine.mockResolvedValue(value);
    await show();
    expect(field()).toBeNull();
    expect(onVisibilityChange).toHaveBeenLastCalledWith(false);
  });

  it("shows nothing when the read fails", async () => {
    mockGetMine.mockRejectedValue(new Error("down"));
    await show();
    expect(field()).toBeNull();
    expect(onVisibilityChange).not.toHaveBeenCalledWith(true);
  });

  it("redeems, says the bonus and disappears", async () => {
    await show();
    await submit("  Friend_1 ");
    expect(mockRedeem).toHaveBeenCalledTimes(1);
    expect(mockRedeem).toHaveBeenCalledWith("Friend_1");
    expect(mockToast).toHaveBeenCalledWith({
      title: en.referrals.redeem.successTitle,
      description: "Referral bonus: +500 to your memory limit.",
    });
    expect(field()).toBeNull();
    expect(onVisibilityChange).toHaveBeenLastCalledWith(false);
  });

  it("drops a code still waiting for another automatic attempt", async () => {
    window.localStorage.clear();
    await show();
    rememberReferralCode("Waiting_1");
    mockRedeem.mockRejectedValueOnce(
      new ApiError({ error: "REFERRAL-001", status: 400, message: "x" }),
    );
    await submit("Wrong");
    expect(hasReferralCode()).toBe(true);
    await submit("Friend_1");
    expect(hasReferralCode()).toBe(false);
  });

  it("re-reads the usage after a redeem, even when that read fails", async () => {
    mockLoadUsage.mockRejectedValue(new Error("down"));
    await show();
    await submit("Friend_1");
    expect(mockLoadUsage).toHaveBeenCalledTimes(1);
    expect(mockLoadUsage).toHaveBeenCalledWith("ws-1", { force: true });
    expect(mockToast).toHaveBeenCalledTimes(1);
    expect(mockToast.mock.lastCall![0].variant).toBeUndefined();
  });

  it("re-reads no usage without a workspace or after a refusal", async () => {
    await show();
    mockRedeem.mockRejectedValueOnce(
      new ApiError({ error: "REFERRAL-001", status: 400, message: "x" }),
    );
    await submit("Wrong");
    cleanup();
    mockWorkspaceId = null;
    await show();
    await submit("Friend_1");
    expect(mockRedeem).toHaveBeenCalledTimes(2);
    expect(mockLoadUsage).not.toHaveBeenCalled();
  });

  it("refuses a malformed code beside the field without a request", async () => {
    await show();
    await submit("not a code!");
    expect(mockRedeem).not.toHaveBeenCalled();
    expect(field()).toHaveAttribute("aria-invalid", "true");
    expect(field()).toHaveAccessibleDescription(en.referrals.login.invalid);
    fireEvent.change(field()!, { target: { value: "ok" } });
    expect(screen.queryByRole("alert")).toBeNull();
  });

  it("keeps the entry after a wrong code and hides it once too late", async () => {
    await show();
    mockRedeem.mockRejectedValue(
      new ApiError({ error: "REFERRAL-001", status: 400, message: "x" }),
    );
    await submit("Wrong");
    expect(mockToast.mock.lastCall![0]).toMatchObject({
      description: en.referrals.redeem.invalid,
      variant: "destructive",
    });
    expect(field()).toBeVisible();

    mockRedeem.mockRejectedValue(
      new ApiError({ error: "REFERRAL-004", status: 400, message: "x" }),
    );
    mockGetMine.mockResolvedValue(summary({ can_redeem: false }));
    await submit("Friend_1");
    expect(mockToast.mock.lastCall![0].description).toBe(
      en.referrals.redeem.windowClosed,
    );
    expect(field()).toBeNull();
  });

  it("asks to try again here when the workspace was busy", async () => {
    mockRedeem.mockRejectedValue(
      new ApiError({ error: "RES-002", status: 409, message: "x" }),
    );
    await show();
    await submit("Friend_1");
    expect(mockToast.mock.lastCall![0].description).toBe(
      en.referrals.redeem.tryAgain,
    );
    expect(field()).toBeVisible();
  });

  it("disappears when the window closes", async () => {
    await show();
    await act(async () => {
      vi.advanceTimersByTime(24 * 60 * 60 * 1000 - 1000);
    });
    expect(field()).toBeVisible();
    await act(async () => {
      vi.advanceTimersByTime(1000);
    });
    expect(field()).toBeNull();
  });

  it("does not close early for a window longer than a timer can hold", async () => {
    mockGetMine.mockResolvedValue(
      summary({ redeem_window_ends_at: "2030-01-30T00:00:00Z" }),
    );
    await show();
    await act(async () => {
      vi.advanceTimersByTime(60_000);
    });
    expect(field()).toBeVisible();
  });
});
