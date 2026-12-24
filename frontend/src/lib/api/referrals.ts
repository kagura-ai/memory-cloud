/**
 * Referral program API client (#1470, #3310).
 *
 * Both routes 404 while the deployment has the program off
 * (`features.referrals` in `GET /api/v1/system/info`), so callers gate on that
 * flag before asking.
 */

import { apiClient } from "./base";

export interface ReferralSummary {
  /** The caller's own code; the first read mints it. */
  code: string;
  max_grants: number;
  used_grants: number;
  remaining_grants: number;
  /** Added to the invited user's memory limit. */
  referee_reward_memories: number;
  /** Added to the inviter's memory limit, per referral. */
  referrer_reward_memories: number;
  earned_memories: number;
  /** The caller can still redeem somebody's code. Absent on an older backend. */
  can_redeem?: boolean;
  /** When that ends (ISO-8601 UTC); null when it does not. */
  redeem_window_ends_at?: string | null;
}

export interface ReferralGrant {
  id: string;
  granted_at: string;
  referrer_bonus_memories: number;
  referred_bonus_memories: number;
  revoked_at: string | null;
}

/** The caller's code, rewards and standing. */
export async function getMyReferral(): Promise<ReferralSummary> {
  return await apiClient.get<ReferralSummary>("/api/v1/referrals/me");
}

/**
 * Redeem somebody's code for the signed-in user. A refusal is a 400 `ApiError`
 * with `REFERRAL-001` (unknown code, or its owner has no referral left: the
 * API does not say which), `-002` (own code), `-003` (already redeemed) or
 * `-004` (the window after sign-up is over).
 */
export async function redeemReferral(code: string): Promise<ReferralGrant> {
  return await apiClient.post<ReferralGrant>("/api/v1/referrals/redeem", {
    code,
  });
}
