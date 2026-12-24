/** `referrals` messages (#3310): the agreed words, in the real catalogues. */
import { describe, expect, it } from "vitest";

import en from "./en.json";
import ja from "./ja.json";

const text = (node: unknown): string => JSON.stringify(node);
const ours = (m: typeof en | typeof ja) =>
  text([
    m.referrals,
    m.usageStats.quotaReferralBonus,
    m.profile.sections.referral,
  ]);

describe("referral copy", () => {
  it("says 紹介 and never 招待 in Japanese", () => {
    expect(ours(ja)).not.toContain("招待");
    expect(ja.referrals.card.title).toBe("友だちを紹介");
    expect(ja.referrals.dialog.linkLabel).toBe("紹介リンク");
    expect(ja.referrals.login.toggle).toBe("紹介コードをお持ちの方");
    expect(ja.referrals.dialog.rewardsHeading).toBe("紹介特典");
  });

  it("uses the agreed English terms", () => {
    expect(en.referrals.card.title).toBe("Refer a friend");
    expect(en.referrals.login.toggle).toBe("Have a referral code?");
    expect(ours(en)).not.toMatch(/invit/i);
  });

  it("calls the bonus memory limit, never money", () => {
    expect(ours(en)).not.toMatch(/discount|credit|coupon|price/i);
    expect(ours(ja)).not.toMatch(/割引|クレジット|クーポン|料金/);
  });

  it("says a success that also holds before the user has a workspace", () => {
    expect(en.referrals.redeem.successTitle).toBe("Referral code applied");
    expect(en.referrals.redeem.successBody).toBe(
      "Referral bonus: +{amount} to your memory limit.",
    );
    expect(ja.referrals.redeem.successTitle).toBe("紹介コードを適用しました");
    expect(ja.referrals.redeem.successBody).toBe(
      "紹介特典として、記憶の上限に {amount} 件が追加されます。",
    );
  });

  it.each([
    ["en", en],
    ["ja", ja],
  ] as const)("%s has a message of its own per refusal", (_l, m) => {
    const {
      invalid,
      invalidAfterSignUp,
      ownCode,
      alreadyRedeemed,
      windowClosed,
    } = m.referrals.redeem;
    const all = [
      invalid,
      invalidAfterSignUp,
      ownCode,
      alreadyRedeemed,
      windowClosed,
    ];
    expect(new Set(all).size).toBe(5);
  });

  it("promises no bonus before the sign-up (#3315)", () => {
    expect(en.referrals.login.notice).toBe(
      "Your referral code is applied after you sign up, if it can still be used.",
    );
    expect(ja.referrals.login.notice).toBe(
      "紹介コードは、まだ使える場合、登録後に適用されます。",
    );
    expect(en.referrals.login.notice).not.toMatch(/bonus|memory limit/i);
    expect(ja.referrals.login.notice).not.toMatch(/特典|上限/);
  });
});
