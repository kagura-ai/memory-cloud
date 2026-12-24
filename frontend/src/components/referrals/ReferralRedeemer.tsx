"use client";

/**
 * Redeems the referral code kept across the sign-in, once (#3310).
 *
 * Renders nothing. The authenticated layout mounts it after the terms step, in
 * the full layout and in the workspace creation layout: a new user without a
 * workspace is credited when they create one.
 *
 * The code leaves storage before the call, so strict mode's second effect, a
 * reload or a remount finds none and nothing is ever retried. The answer is
 * shown even if this instance is gone by then (the layout changes while a new
 * user is sent to workspace creation); the toaster lives in the root layout.
 */

import { useEffect, useRef } from "react";

import { useWorkspace } from "@/contexts/WorkspaceContext";
import { useSystemFeatures } from "@/hooks/useSystemFeatures";
import { useToast } from "@/hooks/use-toast";
import { redeemReferral } from "@/lib/api/referrals";
import { claimReferralCode } from "@/lib/auth/referralCode";
import { loadUsageCurrent } from "@/lib/usageCurrentStore";
import { useReferralRedeemMessages } from "./useReferralRedeemMessages";

export function ReferralRedeemer() {
  const enabled = useSystemFeatures()?.referrals === true;
  const { currentWorkspaceId } = useWorkspace();
  const { toast } = useToast();
  const messages = useReferralRedeemMessages("settings");

  // Read when the answer lands: the language and the workspace may settle
  // after the call started, and neither may start it again.
  const latest = useRef({ messages, toast, currentWorkspaceId });
  useEffect(() => {
    latest.current = { messages, toast, currentWorkspaceId };
  });

  useEffect(() => {
    if (!enabled) return;
    const code = claimReferralCode();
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
  }, [enabled]);

  return null;
}
