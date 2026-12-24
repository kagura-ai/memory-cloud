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
 * Only an account created after the code was first entered redeems it; for an
 * older one the code is dropped without a word, and the account settings still
 * take a code typed in.
 *
 * The code leaves storage before the first call, so strict mode's second effect
 * and a second tab find none. A failure that decided nothing (a busy workspace,
 * a server or network error) is tried again here, three times in all; then the
 * code goes back into storage and the next page load tries again, within the
 * code's 24 hours. One mount runs one series and shows one result.
 *
 * Unmounting ends the series while it waits: the code goes back, and the next
 * mount goes on (the layout changes while a new user is sent to workspace
 * creation). The answer to a call already sent is still shown; the toaster
 * lives in the root layout.
 */

import { useEffect, useRef } from "react";

import { useAuth } from "@/contexts/AuthContext";
import { useSystemFeatures } from "@/hooks/useSystemFeatures";
import { useToast } from "@/hooks/use-toast";
import { ApiError } from "@/lib/api/base";
import { redeemReferral, type ReferralGrant } from "@/lib/api/referrals";
import {
  putBackReferralCode,
  recordReferralRedeem,
  takeReferralCode,
  type TakenCode,
} from "@/lib/auth/referralCode";
import { loadUsageCurrent } from "@/lib/usageCurrentStore";
import { useReferralRedeemMessages } from "./useReferralRedeemMessages";

/** The waits before the second and the third attempt. */
const RETRY_DELAYS_MS = [1_000, 3_000];

type Failure =
  /** The server decided: asking again would get the same refusal. */
  | "refused"
  /** Nothing was decided; the next attempt may go through. */
  | "passing"
  /** Not in this session, or not now; the code stays good. */
  | "later"
  | "other";

function failureOf(error: unknown): Failure {
  // Not an answer of the API at all.
  if (!(error instanceof ApiError)) return "passing";
  if (/^REFERRAL-00[1-4]$/.test(error.error ?? "")) return "refused";
  const { status } = error;
  // 0: the request did not reach the server, or its answer got lost.
  if (status === 0 || status === 409 || status >= 500) return "passing";
  return [401, 403, 429].includes(status) ? "later" : "other";
}

/** Wait; when aborted first, run `onAbort` at once and answer false. */
function pause(
  ms: number,
  signal: AbortSignal,
  onAbort: () => void,
): Promise<boolean> {
  return new Promise((resolve) => {
    const abort = () => {
      clearTimeout(timer);
      onAbort();
      resolve(false);
    };
    const timer = setTimeout(() => {
      signal.removeEventListener("abort", abort);
      resolve(true);
    }, ms);
    signal.addEventListener("abort", abort, { once: true });
  });
}

type RedeemResult =
  | { grant: ReferralGrant }
  | { error: unknown }
  /** Nothing to tell the user. */
  | { settled: boolean };

/** One series of redeem calls for a taken code. */
async function redeemTaken(
  { kept, record, failedBefore }: TakenCode,
  signal: AbortSignal,
): Promise<RedeemResult> {
  let undecided = failedBefore;
  for (let attempt = 0; ; attempt += 1) {
    try {
      const grant = await redeemReferral(kept.code);
      recordReferralRedeem(record, "answered");
      return { grant };
    } catch (error) {
      const failure = failureOf(error);
      recordReferralRedeem(
        record,
        failure === "refused" ? "answered" : "failed",
      );
      if (failure === "refused") {
        // An earlier call went through and its answer got lost: the user has
        // the bonus, and "already used" would read like a refusal.
        const paidBefore =
          undecided && (error as ApiError).error === "REFERRAL-003";
        return paidBefore ? { settled: true } : { error };
      }
      undecided = true;
      if (
        failure !== "passing" ||
        signal.aborted ||
        attempt >= RETRY_DELAYS_MS.length
      ) {
        if (failure !== "other") putBackReferralCode(kept);
        return { error };
      }
      const goOn = await pause(RETRY_DELAYS_MS[attempt], signal, () =>
        putBackReferralCode(kept),
      );
      if (!goOn) return { settled: false };
    }
  }
}

export function ReferralRedeemer() {
  const enabled = useSystemFeatures()?.referrals === true;
  const { user } = useAuth();
  const userId = user && !user.terms_acceptance_required ? user.id : null;
  const createdAtLocal = user?.createdAtLocal;
  // Its value moves a little with every read of the user: not an effect input.
  const ageKnown = createdAtLocal !== undefined;
  // From the user, not the WorkspaceProvider: the device page has none.
  const currentWorkspaceId = user?.current_workspace_id ?? null;
  const { toast } = useToast();
  const messages = useReferralRedeemMessages("settings");

  // Read when the answer lands: the language and the workspace may settle
  // after the call started, and neither may start it again.
  const latest = useRef({ messages, toast, currentWorkspaceId, createdAtLocal });
  useEffect(() => {
    latest.current = { messages, toast, currentWorkspaceId, createdAtLocal };
  });
  // The user this mount ran its series for.
  const doneFor = useRef<string | null>(null);

  useEffect(() => {
    if (!enabled || !userId || !ageKnown || doneFor.current === userId) return;
    const controller = new AbortController();
    const { signal } = controller;
    const stop = () => controller.abort();
    // Closing or reloading the page runs no cleanup.
    window.addEventListener("pagehide", stop, { signal });

    const run = async () => {
      const taken = await takeReferralCode(
        { id: userId, createdAtLocal: latest.current.createdAtLocal },
        signal,
      );
      if (!taken) return;
      doneFor.current = userId;
      const result = await redeemTaken(taken, signal);
      const now = latest.current;
      if ("error" in result) {
        now.toast({
          ...now.messages.refusal(result.error),
          variant: "destructive",
        });
        return;
      }
      if ("grant" in result) now.toast(now.messages.success(result.grant));
      else if (!result.settled) return;
      if (now.currentWorkspaceId) {
        // The memory limit on screen is out of date.
        loadUsageCurrent(now.currentWorkspaceId, { force: true }).catch(
          () => {},
        );
      }
    };
    void run();
    return stop;
  }, [enabled, userId, ageKnown]);

  return null;
}
