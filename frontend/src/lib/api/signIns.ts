/**
 * The signed-in person's own recent sign-ins (#3164).
 *
 *   GET /api/v1/me/sign-ins?limit=&before_id=   (session only)
 *
 * Newest first, the last 30 days: successful sign-ins, failed attempts (one
 * entry per 15-minute window with a count) and lockouts.
 */

import { apiClient } from "./base";

export type SignInOutcome = "succeeded" | "failed" | "locked";

export interface SignInEntry {
  id: number;
  created_at: string;
  outcome: SignInOutcome;
  /** password, password_totp, password_recovery_code, password_passkey, passkey, google, github, device_flow, email_signup */
  method: string | null;
  /** Why the attempts failed (failed entries). */
  reason: string | null;
  /** Failed entries: attempts counted in the window. */
  count: number | null;
  /** Failed entries: the window's last counted attempt. */
  last_at: string | null;
  /** The session was held at the second-step set-up page. */
  held: boolean;
  ip_address: string | null;
  user_agent: string | null;
}

export interface SignInPage {
  entries: SignInEntry[];
  next_before_id: number | null;
}

export function getSignIns(beforeId?: number | null, limit = 20): Promise<SignInPage> {
  const params = new URLSearchParams({ limit: String(limit) });
  if (beforeId) params.set("before_id", String(beforeId));
  return apiClient.get<SignInPage>(`/api/v1/me/sign-ins?${params.toString()}`);
}
