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
 * The code leaves storage before the call, so strict mode's second effect, a
 * second tab, a reload or a remount finds none and nothing is ever retried.
 * The answer is shown even if this instance is gone by then (the layout
 * changes while a new user is sent to workspace creation); the toaster lives
 * in the root layout.
 */

import { useEffect, useRef } from "react";

import { useAuth } from "@/contexts/AuthContext";
import { useSystemFeatures } from "@/hooks/useSystemFeatures";
import { useToast } from "@/hooks/use-toast";
import { redeemReferral } from "@/lib/api/referrals";
import { claimReferralCode } from "@/lib/auth/referralCode";
import { loadUsageCurrent } from "@/lib/usageCurrentStore";
import { useReferralRedeemMessages } from "./useReferralRedeemMessages";

export function ReferralRedeemer() {
  const enabled = useSystemFeatures()?.referrals === true;
  const { user } = useAuth();
  const userId = user && !user.terms_acceptance_required ? user.id : null;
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
    const code = claimReferralCode(userId);
    if (!code) return;
    redeemReferral(code).then(
      (grant) => {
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
        const now = latest.current;
        now.toast({ ...now.messages.refusal(error), variant: "destructive" });
      },
    );
  }, [enabled, userId]);

  return null;
}
