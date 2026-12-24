"use client";

/**
 * "Refer a friend" sidebar card (#3310), in the place of the beta-invite card.
 *
 * Needs no request: reading the summary mints the user's code, so it is read
 * when the dialog opens, not on every page load. The account menu keeps a
 * permanent entry to the same dialog, so the card can be dismissed for good.
 */

import { useEffect, useState } from "react";
import { useTranslations } from "next-intl";
import { Gift, X } from "lucide-react";

import { Button } from "@/components/ui/button";
import { cn, colors, transitions, typography } from "@/styles/design-tokens";

// Also listed in `lib/auth/clearClientState.ts`: one user's × must not hide
// the card for the next one in this browser.
export const REFERRAL_CARD_DISMISS_KEY = "kagura:referral-card-dismissed";

export function ReferralCard({ onOpen }: { onOpen: () => void }) {
  const t = useTranslations("referrals");
  // null = localStorage not read yet → render nothing (no flash-then-hide).
  const [dismissed, setDismissed] = useState<boolean | null>(null);

  useEffect(() => {
    try {
      setDismissed(
        window.localStorage.getItem(REFERRAL_CARD_DISMISS_KEY) === "true",
      );
    } catch {
      // Storage blocked: the card just cannot stay dismissed.
      setDismissed(false);
    }
  }, []);

  const dismiss = () => {
    try {
      window.localStorage.setItem(REFERRAL_CARD_DISMISS_KEY, "true");
    } catch {
      // Hidden for this mount only.
    }
    setDismissed(true);
  };

  if (dismissed !== false) return null;

  return (
    <div className="px-4 pb-3">
      <div
        className={cn(
          "relative rounded-lg border",
          colors.border.default,
          colors.bg.hover,
          transitions.default,
        )}
      >
        {/* The card body is the button; × is a sibling, so they never nest. */}
        <button
          type="button"
          onClick={onOpen}
          className="w-full rounded-lg p-3 pr-9 text-left focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring"
        >
          <span
            className={cn(
              "flex items-center gap-2 text-sm font-semibold",
              colors.text.primary,
            )}
          >
            <Gift
              className={cn("h-4 w-4 shrink-0", colors.text.accent)}
              aria-hidden="true"
            />
            {t("card.title")}
          </span>
          <span className={cn("mt-1 block", typography.caption)}>
            {t("card.body")}
          </span>
        </button>
        <Button
          variant="ghost"
          size="icon"
          className="absolute right-1 top-1 h-7 w-7"
          onClick={dismiss}
          aria-label={t("card.dismiss")}
        >
          <X className="h-4 w-4" />
        </Button>
      </div>
    </div>
  );
}
