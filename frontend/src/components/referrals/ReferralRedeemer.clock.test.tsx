/**
 * Which accounts redeem a kept code when this browser's clock is wrong (#3310):
 * the account's age comes from the server's clock alone, the code's age from
 * the browser's alone. Real AuthProvider and client; `/auth/me` is the mock.
 */
import { act, cleanup, render } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { AuthProvider } from "@/contexts/AuthContext";
import { hasReferralCode, rememberReferralCode } from "@/lib/auth/referralCode";
import { stubInstantDigest } from "@/test/instantDigest";
import { ReferralRedeemer } from "./ReferralRedeemer";

const { get, redeem, features } = vi.hoisted(() => ({
  get: vi.fn(),
  redeem: vi.fn(),
  features: { current: null as Record<string, boolean> | null },
}));
vi.mock("next/navigation", () => ({ useRouter: () => ({ push: vi.fn() }) }));
vi.mock("next-intl", () => ({
  useTranslations: () => (key: string) => key,
  useLocale: () => "en",
}));
vi.mock("@/lib/api/base", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/api/base")>()),
  apiClient: { get },
}));
vi.mock("@/lib/api/referrals", () => ({ redeemReferral: redeem }));
vi.mock("@/hooks/useSystemFeatures", () => ({
  useSystemFeatures: () => features.current,
}));

const MINUTE_MS = 60 * 1000;
const DAY_MS = 24 * 60 * MINUTE_MS;
/** The server's clock when the code is entered. */
const ENTERED = Date.parse("2030-01-01T00:00:00Z");
const iso = (ms: number) => new Date(ms).toISOString();

const tree = () => (
  <AuthProvider>
    <ReferralRedeemer />
  </AuthProvider>
);
/** The code is entered; `/auth/me` answers 3 minutes later. */
async function visit(clockError: number, user: Record<string, unknown>) {
  vi.setSystemTime(ENTERED + clockError);
  rememberReferralCode("Friend_1");
  vi.setSystemTime(ENTERED + 3 * MINUTE_MS + clockError);
  get.mockResolvedValue({
    user: { id: "a", server_time: iso(ENTERED + 3 * MINUTE_MS), ...user },
  });
  let view!: ReturnType<typeof render>;
  await act(async () => {
    view = render(tree());
  });
  return view;
}

beforeEach(() => {
  vi.clearAllMocks();
  stubInstantDigest();
  vi.useFakeTimers({ toFake: ["Date"] });
  window.localStorage.clear();
  features.current = { referrals: true };
  redeem.mockReturnValue(new Promise(() => {}));
});
afterEach(() => {
  cleanup();
  vi.useRealTimers();
});

describe.each([
  ["right", 0],
  ["10 minutes fast", 10 * MINUTE_MS],
  ["10 minutes slow", -10 * MINUTE_MS],
  ["3 days fast", 3 * DAY_MS],
  ["3 days slow", -3 * DAY_MS],
])("with a browser clock that is %s", (_label, clockError) => {
  it("redeems for an account created after the code was entered", async () => {
    await visit(clockError, { created_at: iso(ENTERED + 2 * MINUTE_MS) });
    expect(redeem).toHaveBeenCalledExactlyOnceWith("Friend_1");
  });

  it("does not for an account two days old", async () => {
    await visit(clockError, { created_at: iso(ENTERED - 2 * DAY_MS) });
    expect(redeem).not.toHaveBeenCalled();
    expect(hasReferralCode()).toBe(false);
  });
});

it("counts the time since the answer arrived", async () => {
  // 10 minutes old when the code is entered; the flags come an hour later.
  features.current = null;
  const view = await visit(0, { created_at: iso(ENTERED - 10 * MINUTE_MS) });
  vi.setSystemTime(ENTERED + 60 * MINUTE_MS);
  features.current = { referrals: true };
  await act(async () => view.rerender(tree()));
  expect(get).toHaveBeenCalledTimes(1);
  expect(hasReferralCode()).toBe(false);
  expect(redeem).not.toHaveBeenCalled();
});

it.each([
  ["no server time", { server_time: undefined }],
  ["an unreadable server time", { server_time: "soon" }],
  ["no creation time", { created_at: null }],
  ["an unreadable creation time", { created_at: "" }],
])("sends and removes nothing with %s", async (_label, override) => {
  await visit(0, { created_at: iso(ENTERED + MINUTE_MS), ...override });
  expect(redeem).not.toHaveBeenCalled();
  expect(hasReferralCode()).toBe(true);
});
