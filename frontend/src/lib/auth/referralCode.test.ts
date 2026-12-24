import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import {
  REFERRAL_CLAIM_KEY,
  REFERRAL_CODE_STORAGE_KEY,
  claimReferralCode,
  dropKeptReferralCode,
  hasReferralCode,
  isReferralCode,
  parseReferralCodeInput,
  referralLink,
  rememberReferralCode,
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
  const DAY_MS = 24 * 60 * 60 * 1000;
  const stored = () => window.localStorage.getItem(REFERRAL_CODE_STORAGE_KEY);

  it("is taken once", () => {
    expect(rememberReferralCode(CODE)).toBe(true);
    expect(hasReferralCode()).toBe(true);
    expect(claimReferralCode("a")).toBe(CODE);
    expect(hasReferralCode()).toBe(false);
    expect(claimReferralCode("a")).toBeNull();
    expect(claimReferralCode("b")).toBeNull();
  });

  it("lives for 24 hours and is then removed", () => {
    vi.useFakeTimers();
    rememberReferralCode(CODE);
    vi.advanceTimersByTime(DAY_MS);
    expect(hasReferralCode()).toBe(true);
    vi.advanceTimersByTime(1);
    expect(hasReferralCode()).toBe(false);
    expect(stored()).toBeNull();
    rememberReferralCode(CODE);
    vi.advanceTimersByTime(DAY_MS + 1);
    expect(claimReferralCode("a")).toBeNull();
    // Nothing was claimed either.
    expect(window.localStorage.length).toBe(0);
  });

  it("is never stored malformed", () => {
    expect(rememberReferralCode("bad code!")).toBe(false);
    expect(window.localStorage.length).toBe(0);
  });

  it.each([
    ["a malformed code", { code: "bad code!", expiresAt: Date.now() + 1000 }],
    ["no code", { expiresAt: Date.now() + 1000 }],
    ["no expiry", { code: CODE }],
    ["an expiry that is no number", { code: CODE, expiresAt: "9999999999999" }],
    ["an expiry too far ahead", { code: CODE, expiresAt: Date.now() * 2 }],
    ["null", null],
    ["a bare string", CODE],
  ])("is refused and removed when storage holds %s", (_label, value) => {
    for (const read of [hasReferralCode, () => claimReferralCode("a")]) {
      window.localStorage.setItem(
        REFERRAL_CODE_STORAGE_KEY,
        JSON.stringify(value),
      );
      expect(read()).toBeFalsy();
      expect(stored()).toBeNull();
    }
    window.localStorage.setItem(REFERRAL_CODE_STORAGE_KEY, "{not json");
    expect(claimReferralCode("a")).toBeNull();
  });

  it("is taken once per user", () => {
    rememberReferralCode(CODE);
    expect(claimReferralCode("a")).toBe(CODE);
    rememberReferralCode(CODE);
    expect(claimReferralCode("a")).toBeNull();
    expect(hasReferralCode()).toBe(false);
    rememberReferralCode("other");
    expect(claimReferralCode("a")).toBe("other");
    rememberReferralCode("other");
    expect(claimReferralCode("b")).toBe("other");
  });

  it("can be dropped without forgetting who claimed it", () => {
    rememberReferralCode(CODE);
    claimReferralCode("a");
    rememberReferralCode(CODE);
    dropKeptReferralCode();
    expect(hasReferralCode()).toBe(false);
    expect(window.localStorage.getItem(REFERRAL_CLAIM_KEY)).toBe(`a ${CODE}`);
  });

  it("reports blocked storage instead of throwing", () => {
    vi.spyOn(window, "localStorage", "get").mockImplementation(() => {
      throw new Error("blocked");
    });
    expect(rememberReferralCode(CODE)).toBe(false);
    expect(hasReferralCode()).toBe(false);
    expect(claimReferralCode("a")).toBeNull();
    expect(() => dropKeptReferralCode()).not.toThrow();
  });

  it("is not sent when it cannot be removed first", () => {
    rememberReferralCode(CODE);
    vi.spyOn(window.localStorage, "removeItem").mockImplementation(() => {
      throw new Error("blocked");
    });
    expect(claimReferralCode("a")).toBeNull();
  });
});
