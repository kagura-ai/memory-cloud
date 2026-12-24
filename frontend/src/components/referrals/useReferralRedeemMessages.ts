"use client";

import { useCallback } from "react";
import { useLocale, useTranslations } from "next-intl";

import { ApiError } from "@/lib/api/base";
import type { ReferralGrant } from "@/lib/api/referrals";

interface ToastText {
  title: string;
  description: string;
}

/**
 * What a redeem tells the user, shared by the automatic redeem and the manual
 * entry (#3310). An answer that is not a refusal (a busy workspace, a server
 * or network error) paid nothing; `retryIn` says where to try again.
 */
export function useReferralRedeemMessages(retryIn: "here" | "settings") {
  const t = useTranslations("referrals");
  const locale = useLocale();

  const success = useCallback(
    (grant: ReferralGrant): ToastText => ({
      title: t("redeem.successTitle"),
      // The reward is a deployment setting and may be 0.
      description:
        grant.referred_bonus_memories > 0
          ? t("redeem.successBody", {
              amount: grant.referred_bonus_memories.toLocaleString(locale),
            })
          : t("redeem.successNoBonus"),
    }),
    [t, locale],
  );

  const refusal = useCallback(
    (error: unknown): ToastText => {
      const describe = () => {
        switch (error instanceof ApiError ? error.error : undefined) {
          case "REFERRAL-001":
            // After a sign-up the user has not typed the code just now: the
            // message names it and says what follows (#3315).
            return retryIn === "settings"
              ? t("redeem.invalidAfterSignUp")
              : t("redeem.invalid");
          case "REFERRAL-002":
            return t("redeem.ownCode");
          case "REFERRAL-003":
            return t("redeem.alreadyRedeemed");
          case "REFERRAL-004":
            return t("redeem.windowClosed");
          default:
            return retryIn === "settings"
              ? t("redeem.tryInSettings")
              : t("redeem.tryAgain");
        }
      };
      return { title: t("redeem.refusedTitle"), description: describe() };
    },
    [t, retryIn],
  );

  return { success, refusal };
}
