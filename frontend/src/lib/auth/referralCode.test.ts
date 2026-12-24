import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import {
  REFERRAL_CLAIM_KEY,
  REFERRAL_CODE_STORAGE_KEY,
  dropKeptReferralCode,
  hasReferralCode,
  isReferralCode,
  parseReferralCodeInput,
  recordReferralRedeem,
  referralLink,
  rememberReferralCode,
  takeReferralCode,
} from "./referralCode";

const CODE = "-AbC_0123456789z";

beforeEach(() => {
  window.localStorage.clear();
});
afterEach(() => {
  vi.useRealTimers();
  vi.restoreAllMocks();
});

describe("referral code validation (#3310)", () => {
  it.each([CODE, "a", "x".repeat(24)])("accepts %s", (code) => {
    expect(isReferralCode(code)).toBe(true);
  });

  it.each([
    "",
    "x".repeat(25),
    "abc def",
    "abc!",
    "abc\n",
    "<b>",
    "紹介",
    null,
    undefined,
  ])("refuses %s", (code) => {
    expect(isReferralCode(code)).toBe(false);
  });

  it("reads a bare code or a whole referral link", () => {
    const link = referralLink("https://app.example.com", CODE);
    expect(link).toBe(`https://app.example.com/login?ref=${CODE}`);
    expect(parseReferralCodeInput(`  ${CODE}\n`)).toBe(CODE);
    expect(parseReferralCodeInput(link)).toBe(CODE);
  });

  it.each([
    `app.example.com/login?ref=${CODE}`,
    `app.example.com:8080/login/?utm=x&ref=${CODE}`,
    `localhost:3000/login?ref=${CODE}`,
    `/login?ref=${CODE}`,
    ` HTTPS://app.example.com/login?ref=${CODE}#top `,
  ])("reads the code out of %s", (value) => {
    expect(parseReferralCodeInput(value)).toBe(CODE);
  });

  it.each([
    "",
    "/login",
    "/login?ref=bad!code",
    `/login?ref=${"x".repeat(25)}`,
    `/join/x?ref=${CODE}`,
    "app.example.com/login?ref=bad!code",
    `app.example.com/other?ref=${CODE}`,
    `ftp://app.example.com/login?ref=${CODE}`,
    "https://app.example.com/login",
    "https://app.example.com/login?ref=bad!code",
    `https://app.example.com/join/${CODE}`,
    `javascript:alert(1)?ref=${CODE}`,
  ])("reads nothing out of %s", (value) => {
    expect(parseReferralCodeInput(value)).toBeNull();
  });
});

describe("the code kept across the sign-in (#3310)", () => {
  const MINUTE_MS = 60 * 1000;
  const DAY_MS = 24 * 60 * MINUTE_MS;
  const NOW = Date.parse("2030-01-01T00:00:00Z");
  const stored = () => window.localStorage.getItem(REFERRAL_CODE_STORAGE_KEY);
  const at = (ms: number) => new Date(ms).toISOString();
  /** Take the code for an account created right now. */
  const take = (id = "a") =>
    takeReferralCode({ id, created_at: at(Date.now()) });

  beforeEach(() => {
    vi.useFakeTimers({ now: NOW });
  });

  it("is taken once", () => {
    expect(rememberReferralCode(CODE)).toBe("kept");
    expect(hasReferralCode()).toBe(true);
    expect(take()).toBe(CODE);
    expect(hasReferralCode()).toBe(false);
    expect(take()).toBeNull();
    expect(take("b")).toBeNull();
  });

  it("lives for 24 hours and is then removed", () => {
    rememberReferralCode(CODE);
    vi.advanceTimersByTime(DAY_MS);
    expect(hasReferralCode()).toBe(true);
    vi.advanceTimersByTime(1);
    expect(hasReferralCode()).toBe(false);
    expect(stored()).toBeNull();
    rememberReferralCode(CODE);
    vi.advanceTimersByTime(DAY_MS + 1);
    expect(take()).toBeNull();
    expect(window.localStorage.length).toBe(0);
  });

  it("keeps its first time when the same code is entered again", () => {
    rememberReferralCode(CODE);
    const first = stored();
    vi.advanceTimersByTime(60 * MINUTE_MS);
    expect(rememberReferralCode(CODE)).toBe("held");
    expect(stored()).toBe(first);
    // Signed up between the two visits.
    expect(takeReferralCode({ id: "a", created_at: at(NOW + MINUTE_MS) })).toBe(
      CODE,
    );
  });

  it("starts anew for another code and for an expired one", () => {
    rememberReferralCode(CODE);
    expect(rememberReferralCode("other")).toBe("kept");
    vi.advanceTimersByTime(DAY_MS + 1);
    expect(rememberReferralCode("other")).toBe("kept");
    expect(hasReferralCode()).toBe(true);
  });

  it.each([
    ["after the code was entered", 60 * MINUTE_MS],
    ["at the same time", 0],
    ["5 minutes before, by another clock", -5 * MINUTE_MS],
  ])("goes to an account created %s", (_label, offset) => {
    rememberReferralCode(CODE);
    expect(takeReferralCode({ id: "a", created_at: at(NOW + offset) })).toBe(
      CODE,
    );
  });

  it("is removed, not taken, for an account created earlier", () => {
    rememberReferralCode(CODE);
    expect(
      takeReferralCode({ id: "a", created_at: at(NOW - 5 * MINUTE_MS - 1) }),
    ).toBeNull();
    expect(stored()).toBeNull();
  });

  it.each([undefined, null, "", "not a date"])(
    "stays when the account's creation time is %s",
    (created_at) => {
      rememberReferralCode(CODE);
      expect(takeReferralCode({ id: "a", created_at })).toBeNull();
      expect(hasReferralCode()).toBe(true);
    },
  );

  it("is never stored malformed", () => {
    expect(rememberReferralCode("bad code!")).toBeNull();
    expect(window.localStorage.length).toBe(0);
  });

  it.each([
    ["a malformed code", { code: "bad code!", keptAt: NOW }],
    ["no code", { keptAt: NOW }],
    ["no time", { code: CODE }],
    ["a time that is no number", { code: CODE, keptAt: String(NOW) }],
    ["a time in the future", { code: CODE, keptAt: NOW + DAY_MS }],
    ["null", null],
    ["a bare string", CODE],
  ])("is refused and removed when storage holds %s", (_label, value) => {
    for (const read of [hasReferralCode, take]) {
      window.localStorage.setItem(
        REFERRAL_CODE_STORAGE_KEY,
        JSON.stringify(value),
      );
      expect(read()).toBeFalsy();
      expect(stored()).toBeNull();
    }
    window.localStorage.setItem(REFERRAL_CODE_STORAGE_KEY, "{not json");
    expect(take()).toBeNull();
    window.localStorage.setItem(
      REFERRAL_CODE_STORAGE_KEY,
      JSON.stringify(value),
    );
    expect(rememberReferralCode(CODE)).toBe("kept");
  });

  it("is not taken by a user whose redeem of it was answered", () => {
    recordReferralRedeem("a", CODE, "answered");
    rememberReferralCode(CODE);
    expect(take("a")).toBeNull();
    expect(hasReferralCode()).toBe(false);
    rememberReferralCode("other");
    expect(take("a")).toBe("other");
    rememberReferralCode(CODE);
    expect(take("b")).toBe(CODE);
  });

  it("is taken again while no answer was recorded", () => {
    rememberReferralCode(CODE);
    expect(take()).toBe(CODE);
    rememberReferralCode(CODE);
    expect(take()).toBe(CODE);
  });

  it("goes to the older account of a failed redeem, and to no other", () => {
    const old = at(NOW - DAY_MS);
    recordReferralRedeem("a", CODE, "failed");
    rememberReferralCode(CODE);
    expect(takeReferralCode({ id: "b", created_at: old })).toBeNull();
    rememberReferralCode("other");
    expect(takeReferralCode({ id: "a", created_at: old })).toBeNull();
    rememberReferralCode(CODE);
    expect(takeReferralCode({ id: "a", created_at: old })).toBe(CODE);
  });

  it("can be dropped without forgetting who redeemed it", () => {
    recordReferralRedeem("a", CODE, "answered");
    rememberReferralCode(CODE);
    dropKeptReferralCode();
    expect(hasReferralCode()).toBe(false);
    expect(window.localStorage.getItem(REFERRAL_CLAIM_KEY)).toBe(
      `a ${CODE} answered`,
    );
  });

  it("reports blocked storage instead of throwing", () => {
    vi.spyOn(window, "localStorage", "get").mockImplementation(() => {
      throw new Error("blocked");
    });
    expect(rememberReferralCode(CODE)).toBeNull();
    expect(hasReferralCode()).toBe(false);
    expect(take()).toBeNull();
    expect(() => dropKeptReferralCode()).not.toThrow();
    expect(() => recordReferralRedeem("a", CODE, "failed")).not.toThrow();
  });

  it("is not sent when it cannot be removed first", () => {
    rememberReferralCode(CODE);
    vi.spyOn(window.localStorage, "removeItem").mockImplementation(() => {
      throw new Error("blocked");
    });
    expect(take()).toBeNull();
  });
});
