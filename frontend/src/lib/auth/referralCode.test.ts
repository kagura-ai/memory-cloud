import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import {
  REFERRAL_CLAIM_KEY,
  REFERRAL_CODE_STORAGE_KEY,
  dropKeptReferralCode,
  hasReferralCode,
  isReferralCode,
  parseReferralCodeInput,
  putBackReferralCode,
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
  /** Take the code for an account created right now. */
  const take = (id = "a") => takeFor({ id, createdAtLocal: Date.now() });
  const takeFor = async (account: { id: string; createdAtLocal?: number }) =>
    (await takeReferralCode(account))?.kept.code ?? null;
  /** A redeem of `id` that ended with `outcome`; nothing is waiting then. */
  const redeem = async (
    id: string,
    code: string,
    outcome: "answered" | "failed",
  ) => {
    rememberReferralCode(code);
    const taken = await takeReferralCode({ id, createdAtLocal: Date.now() });
    recordReferralRedeem(taken!.record, outcome);
  };
  const records = (): Record<string, { outcome: string; at: number }> =>
    JSON.parse(window.localStorage.getItem(REFERRAL_CLAIM_KEY) ?? "{}");

  beforeEach(() => {
    vi.useFakeTimers({ now: NOW });
  });

  it("is taken once", async () => {
    expect(rememberReferralCode(CODE)).toBe("kept");
    expect(hasReferralCode()).toBe(true);
    expect(await take()).toBe(CODE);
    expect(hasReferralCode()).toBe(false);
    expect(await take()).toBeNull();
    expect(await take("b")).toBeNull();
  });

  it("lives for 24 hours and is then removed", async () => {
    rememberReferralCode(CODE);
    vi.advanceTimersByTime(DAY_MS);
    expect(hasReferralCode()).toBe(true);
    vi.advanceTimersByTime(1);
    expect(hasReferralCode()).toBe(false);
    expect(stored()).toBeNull();
    rememberReferralCode(CODE);
    vi.advanceTimersByTime(DAY_MS + 1);
    expect(await take()).toBeNull();
    expect(window.localStorage.length).toBe(0);
  });

  it("keeps its first time and lives on when entered again", async () => {
    // Monday 10:00, Tuesday 09:00, sign-up on Tuesday at 10:30.
    rememberReferralCode(CODE);
    vi.advanceTimersByTime(23 * 60 * MINUTE_MS);
    expect(rememberReferralCode(CODE)).toBe("held");
    expect(JSON.parse(stored()!)).toEqual({
      code: CODE,
      keptAt: NOW,
      seenAt: Date.now(),
    });
    vi.advanceTimersByTime(90 * MINUTE_MS);
    expect(hasReferralCode()).toBe(true);
    expect(await take()).toBe(CODE);
  });

  it("goes to an account created between two visits", async () => {
    rememberReferralCode(CODE);
    vi.advanceTimersByTime(60 * MINUTE_MS);
    rememberReferralCode(CODE);
    expect(await takeFor({ id: "a", createdAtLocal: NOW + MINUTE_MS })).toBe(CODE);
  });

  it("starts anew for another code and for an expired one", async () => {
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
  ])("goes to an account created %s", async (_label, offset) => {
    rememberReferralCode(CODE);
    expect(await takeFor({ id: "a", createdAtLocal: NOW + offset })).toBe(
      CODE,
    );
  });

  it("is removed, not taken, for an account created earlier", async () => {
    rememberReferralCode(CODE);
    expect(await takeFor({ id: "a", createdAtLocal: NOW - 5 * MINUTE_MS - 1 })).toBeNull();
    expect(stored()).toBeNull();
  });

  it.each([undefined, Number.NaN])(
    "stays when the account's creation time is %s",
    async (createdAtLocal) => {
      rememberReferralCode(CODE);
      expect(await takeFor({ id: "a", createdAtLocal })).toBeNull();
      expect(hasReferralCode()).toBe(true);
    },
  );

  it("is never stored malformed", async () => {
    expect(rememberReferralCode("bad code!")).toBeNull();
    expect(window.localStorage.length).toBe(0);
  });

  it.each([
    ["a malformed code", { code: "bad code!", keptAt: NOW, seenAt: NOW }],
    ["no code", { keptAt: NOW, seenAt: NOW }],
    ["no first time", { code: CODE, seenAt: NOW }],
    ["no last time", { code: CODE, keptAt: NOW }],
    ["a first time that is text", { code: CODE, keptAt: `${NOW}`, seenAt: NOW }],
    ["a last time that is text", { code: CODE, keptAt: NOW, seenAt: `${NOW}` }],
    ["a last time ahead", { code: CODE, keptAt: NOW, seenAt: NOW + DAY_MS }],
    ["a first time after the last", { code: CODE, keptAt: NOW + 1, seenAt: NOW }],
    ["an old last time", { code: CODE, keptAt: 0, seenAt: NOW - DAY_MS - 1 }],
    ["null", null],
    ["a bare string", CODE],
  ])("is refused and removed when storage holds %s", async (_label, value) => {
    for (const read of [hasReferralCode, take]) {
      window.localStorage.setItem(
        REFERRAL_CODE_STORAGE_KEY,
        JSON.stringify(value),
      );
      expect(await read()).toBeFalsy();
      expect(stored()).toBeNull();
    }
    window.localStorage.setItem(REFERRAL_CODE_STORAGE_KEY, "{not json");
    expect(await take()).toBeNull();
    window.localStorage.setItem(
      REFERRAL_CODE_STORAGE_KEY,
      JSON.stringify(value),
    );
    expect(rememberReferralCode(CODE)).toBe("kept");
  });

  it("is not taken by a user whose redeem of it was answered", async () => {
    await redeem("a", CODE, "answered");
    rememberReferralCode(CODE);
    expect(await take("a")).toBeNull();
    expect(hasReferralCode()).toBe(false);
    rememberReferralCode("other");
    expect(await take("a")).toBe("other");
    rememberReferralCode(CODE);
    expect(await take("b")).toBe(CODE);
  });

  it("is taken again while no answer was recorded", async () => {
    rememberReferralCode(CODE);
    expect(await take()).toBe(CODE);
    rememberReferralCode(CODE);
    expect(await take()).toBe(CODE);
  });

  it("goes to the older account of a failed redeem, and to no other", async () => {
    const old = NOW - DAY_MS;
    await redeem("a", CODE, "failed");
    rememberReferralCode(CODE);
    expect(await takeFor({ id: "b", createdAtLocal: old })).toBeNull();
    rememberReferralCode("other");
    expect(await takeFor({ id: "a", createdAtLocal: old })).toBeNull();
    rememberReferralCode(CODE);
    expect(await takeFor({ id: "a", createdAtLocal: old })).toBe(CODE);
  });

  it("can be dropped without forgetting who redeemed it", async () => {
    await redeem("a", CODE, "answered");
    rememberReferralCode(CODE);
    dropKeptReferralCode();
    expect(hasReferralCode()).toBe(false);
    expect(Object.values(records())).toEqual([{ outcome: "answered", at: NOW }]);
  });

  it("reports blocked storage instead of throwing", async () => {
    vi.spyOn(window, "localStorage", "get").mockImplementation(() => {
      throw new Error("blocked");
    });
    expect(rememberReferralCode(CODE)).toBeNull();
    expect(hasReferralCode()).toBe(false);
    expect(await take()).toBeNull();
    expect(() => dropKeptReferralCode()).not.toThrow();
    expect(() => recordReferralRedeem("0".repeat(32), "failed")).not.toThrow();
  });

  it("is not sent when it cannot be removed first", async () => {
    rememberReferralCode(CODE);
    const raw = stored();
    // The getter: a method spied on the storage itself is not restored.
    vi.spyOn(window, "localStorage", "get").mockReturnValue({
      getItem: () => raw,
      removeItem: () => {
        throw new Error("blocked");
      },
    } as unknown as Storage);
    expect(await take()).toBeNull();
  });

  it("is given to one of two callers that ask at the same time", async () => {
    rememberReferralCode(CODE);
    const both = await Promise.all([take(), take()]);
    expect(both.filter(Boolean)).toEqual([CODE]);
  });

  it("stays when the caller is gone before it is taken", async () => {
    rememberReferralCode(CODE);
    const controller = new AbortController();
    const taken = takeReferralCode(
      { id: "a", createdAtLocal: NOW },
      controller.signal,
    );
    controller.abort();
    expect(await taken).toBeNull();
    expect(hasReferralCode()).toBe(true);
  });

  it("takes the code that is there when another one replaced it", async () => {
    rememberReferralCode(CODE);
    const taken = take();
    rememberReferralCode("other");
    expect(await taken).toBe("other");
  });

  it("goes back with its times, unless another one waits by then", async () => {
    rememberReferralCode(CODE);
    const before = stored();
    const taken = await takeReferralCode({ id: "a", createdAtLocal: NOW });
    vi.advanceTimersByTime(MINUTE_MS);
    putBackReferralCode(taken!.kept);
    expect(stored()).toBe(before);
    rememberReferralCode("other");
    const other = stored();
    putBackReferralCode(taken!.kept);
    expect(stored()).toBe(other);
  });

  describe("the record of a redeem", () => {
    it("names neither the user nor the code", async () => {
      await redeem("user-1234", CODE, "answered");
      const all = JSON.stringify({ ...window.localStorage });
      expect(Object.keys(records())).toEqual([
        expect.stringMatching(/^[0-9a-f]{32}$/),
      ]);
      expect(all).not.toContain("user-1234");
      expect(all).not.toContain(CODE);
    });

    it("of one user survives the redeem of another", async () => {
      await redeem("a", CODE, "failed");
      await redeem("b", CODE, "answered");
      const old = NOW - DAY_MS;
      rememberReferralCode(CODE);
      expect(await takeFor({ id: "a", createdAtLocal: old })).toBe(CODE);
    });

    it("is one of at most five, the oldest leaves", async () => {
      for (let n = 0; n < 7; n += 1) {
        await redeem(`u${n}`, CODE, "answered");
        vi.advanceTimersByTime(1000);
      }
      expect(Object.values(records()).map((r) => r.at - NOW)).toEqual(
        expect.arrayContaining([2000, 3000, 4000, 5000, 6000]),
      );
      expect(Object.keys(records())).toHaveLength(5);
      rememberReferralCode(CODE);
      expect(await take("u6")).toBeNull();
      rememberReferralCode(CODE);
      expect(await take("u0")).toBe(CODE);
    });

    it.each([
      ["no JSON", "{not json"],
      ["null", "null"],
      ["a list", '[{"outcome":"answered","at":1}]'],
      ["text", '"answered"'],
    ])("is ignored and replaced when storage holds %s", async (_l, raw) => {
      window.localStorage.setItem(REFERRAL_CLAIM_KEY, raw);
      rememberReferralCode(CODE);
      expect(await take()).toBe(CODE);
      await redeem("a", CODE, "answered");
      expect(Object.keys(records())).toHaveLength(1);
    });

    it.each([
      ["an unknown outcome", { outcome: "paid", at: NOW }],
      ["no time", { outcome: "answered" }],
      ["a time that is text", { outcome: "answered", at: `${NOW}` }],
      ["null", null],
    ])("is ignored with %s", async (_label, value) => {
      await redeem("a", CODE, "answered");
      const [key] = Object.keys(records());
      window.localStorage.setItem(
        REFERRAL_CLAIM_KEY,
        JSON.stringify({ [key]: value, "not-a-digest": value }),
      );
      rememberReferralCode(CODE);
      expect(await take()).toBe(CODE);
    });

    it("is not kept where the browser has no digest", async () => {
      vi.stubGlobal("crypto", {});
      try {
        await redeem("a", CODE, "answered");
        expect(window.localStorage.length).toBe(0);
        // The server answers a repeat (REFERRAL-003).
        rememberReferralCode(CODE);
        expect(await take()).toBe(CODE);
      } finally {
        vi.unstubAllGlobals();
      }
    });
  });
});
