import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import {
  REFERRAL_CLAIM_KEY,
  REFERRAL_CODE_STORAGE_KEY,
  claimReferralCode,
  clearReferralCode,
  dropKeptReferralCode,
  hasReferralCode,
  isReferralCode,
  parseReferralCodeInput,
  referralLink,
  rememberReferralCode,
} from "./referralCode";

const CODE = "-AbC_0123456789z";

beforeEach(() => {
  window.sessionStorage.clear();
  window.localStorage.clear();
});
afterEach(() => {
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
  it("is taken once", () => {
    expect(rememberReferralCode(CODE)).toBe(true);
    expect(hasReferralCode()).toBe(true);
    expect(claimReferralCode()).toBe(CODE);
    expect(hasReferralCode()).toBe(false);
    expect(claimReferralCode()).toBeNull();
  });

  it("never stores a malformed code, nor hands out a tampered one", () => {
    expect(rememberReferralCode("bad code!")).toBe(false);
    expect(window.sessionStorage.length).toBe(0);
    window.sessionStorage.setItem(REFERRAL_CODE_STORAGE_KEY, "bad code!");
    expect(hasReferralCode()).toBe(false);
    expect(claimReferralCode()).toBeNull();
    expect(window.sessionStorage.length).toBe(0);
  });

  it("is not taken a second time by a duplicated tab", () => {
    rememberReferralCode(CODE);
    expect(claimReferralCode()).toBe(CODE);
    // The copy of the tab brought its own sessionStorage, sharing localStorage.
    rememberReferralCode(CODE);
    expect(claimReferralCode()).toBeNull();
    expect(hasReferralCode()).toBe(false);
    // Another code is a new attempt.
    rememberReferralCode("other");
    expect(claimReferralCode()).toBe("other");
  });

  it("can be dropped without forgetting that it was claimed", () => {
    rememberReferralCode(CODE);
    claimReferralCode();
    rememberReferralCode(CODE);
    dropKeptReferralCode();
    expect(hasReferralCode()).toBe(false);
    expect(window.localStorage.getItem(REFERRAL_CLAIM_KEY)).toBe(CODE);
  });

  it("is forgotten with its claim on an identity change", () => {
    rememberReferralCode(CODE);
    claimReferralCode();
    rememberReferralCode(CODE);
    clearReferralCode();
    expect(hasReferralCode()).toBe(false);
    rememberReferralCode(CODE);
    expect(claimReferralCode()).toBe(CODE);
  });

  it("reports blocked storage instead of throwing", () => {
    vi.spyOn(window, "sessionStorage", "get").mockImplementation(() => {
      throw new Error("blocked");
    });
    expect(rememberReferralCode(CODE)).toBe(false);
    expect(hasReferralCode()).toBe(false);
    expect(claimReferralCode()).toBeNull();
    expect(() => clearReferralCode()).not.toThrow();
    expect(() => dropKeptReferralCode()).not.toThrow();
  });
});
