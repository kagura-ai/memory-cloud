"use client";

/**
 * Redeems the referral code kept across the sign-in, once (#3310).
 *
 * Renders nothing, and waits for a signed-in user who has accepted the terms.
 * Mounted by the authenticated layout (the full one and the workspace creation
 * one: a new user without a workspace is credited when they create one) and by
 * the device page, where a sign-up started from a CLI ends. A sign-up that
 * ends elsewhere is redeemed on the next such page within the code's 24 hours.
 *
 * Only an account created after the code was first entered redeems it; for an older
 * one the code is dropped without a word, and the account settings still take
 * a code typed in.
 *
 * The code leaves storage before the call, so strict mode's second effect, a
 * second tab, a reload or a remount finds none and nothing is retried. After a
 * failure that decided nothing (a busy workspace, a server or network error)
 * the same user can open the link again.
 * The answer is shown even if this instance is gone by then (the layout
 * changes while a new user is sent to workspace creation); the toaster lives
 * in the root layout.
 */

import { useEffect, useRef } from "react";

import { useAuth } from "@/contexts/AuthContext";
import { useSystemFeatures } from "@/hooks/useSystemFeatures";
import { useToast } from "@/hooks/use-toast";
import { ApiError } from "@/lib/api/base";
import { redeemReferral } from "@/lib/api/referrals";
import { recordReferralRedeem, takeReferralCode } from "@/lib/auth/referralCode";
import { loadUsageCurrent } from "@/lib/usageCurrentStore";
import { useReferralRedeemMessages } from "./useReferralRedeemMessages";

/** Whether the server decided: asking again would get the same refusal. */
function isDefiniteRefusal(error: unknown): boolean {
  return (
    error instanceof ApiError && /^REFERRAL-00[1-4]$/.test(error.error ?? "")
  );
}

export function ReferralRedeemer() {
  const enabled = useSystemFeatures()?.referrals === true;
  const { user } = useAuth();
  const userId = user && !user.terms_acceptance_required ? user.id : null;
  const createdAtLocal = user?.createdAtLocal;
  // From the user, not the WorkspaceProvider: the device page has none.
  const currentWorkspaceId = user?.current_workspace_id ?? null;
  const { toast } = useToast();
  const messages = useReferralRedeemMessages("settings");

  // Read when the answer lands: the language and the workspace may settle
  // after the call started, and neither may start it again.
  const latest = useRef({ messages, toast, currentWorkspaceId });
  useEffect(() => {
    latest.current = { messages, toast, currentWorkspaceId };
  });

  useEffect(() => {
    if (!enabled || !userId) return;
    const code = takeReferralCode({ id: userId, createdAtLocal });
    if (!code) return;
    redeemReferral(code).then(
      (grant) => {
        recordReferralRedeem(userId, code, "answered");
        const now = latest.current;
        now.toast(now.messages.success(grant));
        if (now.currentWorkspaceId) {
          // The memory limit on screen is out of date.
          loadUsageCurrent(now.currentWorkspaceId, { force: true }).catch(
            () => {},
          );
        }
      },
      (error: unknown) => {
        recordReferralRedeem(
          userId,
          code,
          isDefiniteRefusal(error) ? "answered" : "failed",
        );
        const now = latest.current;
        now.toast({ ...now.messages.refusal(error), variant: "destructive" });
      },
    );
  }, [enabled, userId, createdAtLocal]);

  return null;
}
