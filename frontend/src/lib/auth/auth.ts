/**
 * Authentication Utilities
 *
 * Handles OAuth2 authentication flows, user information retrieval, and session management.
 */

import { apiClient } from "../api/base";
import {
  announcementEmailsParams,
  type AnnouncementEmailsAnswer,
} from "./buildOAuthRedirect";
import { signupPrefs, type SignupPrefs } from "./signupPrefs";

/**
 * Build the query string for the JSON-mode OAuth login: `accepted_terms`
 * (#1665) when a terms version is in play, then the sign-in page's `locale`
 * and, when known, the browser's `timezone` (#2700), which an account created
 * by this sign-in starts with, then the announcement-email opt-in answer
 * (#2761) when the page showed the checkbox.
 */
function oauthLoginQuery(
  acceptedTerms?: string,
  prefs: SignupPrefs = signupPrefs(),
  announcement?: AnnouncementEmailsAnswer,
): string {
  const params = new URLSearchParams();
  if (acceptedTerms) params.set("accepted_terms", acceptedTerms);
  params.set("locale", prefs.locale);
  if (prefs.timezone) params.set("timezone", prefs.timezone);
  for (const [key, value] of announcementEmailsParams(announcement)) {
    params.set(key, value);
  }
  return `?${params.toString()}`;
}

/** Build a `?return_to=<encoded>` query string, or "" when returnTo is absent. */
function returnToParam(returnTo?: string): string {
  return returnTo ? `?return_to=${encodeURIComponent(returnTo)}` : "";
}

export interface User {
  id: string;
  email: string;
  name: string;
  picture?: string;
  role?: string;
  timezone?: string; // Issue #175: User timezone
  locale?: string; // Issue #221: User locale
  // Issue #3310: when the account was created, and the server's time of this
  // answer (ISO 8601, UTC). Absent on an older backend.
  created_at?: string | null;
  server_time?: string;
  // Not from the server: see `createdAtLocal()`.
  createdAtLocal?: number;
  current_workspace_id?: string | null;
  current_context_id?: string;
  // Issue #514: sign-in method display
  auth_method?: "password" | "oauth";
  auth_provider?: "google" | "github" | null;
  // Issue #1678: whether the account can sign in with a password now.
  // `auth_method` stays the ORIGINAL sign-in method.
  has_password?: boolean;
  mfa_enabled?: boolean;
  mfa_recovery_codes_remaining?: number;
  // Issue #953: protected initial administrator — cannot self-delete
  // (backend blocks erasure with ERASURE-004 / 403). Hides the danger zone.
  is_initial_admin?: boolean;
  // Issue #1665: the deployment's TERMS_VERSION changed (or was set) since this
  // user last accepted. The authenticated layout blocks until they accept.
  terms_acceptance_required?: boolean;
  // Issue #1665: the version to accept (null while the deployment records no
  // acceptance). Comes with the user so the re-acceptance step never depends
  // on a separate /system/info fetch.
  terms_version?: string | null;
  // Issue #1784: the OTHER accounts linked to this one as the same person.
  // Absent on an older backend — treat as none.
  linked_user_ids?: string[];
  // Issue #2918: owned workspaces were suspended without a saved choice; the
  // layout sends the owner to Workspace management once per browser session.
  workspace_selection_required?: boolean;
  // Issue #3162 (REQUIRE_MFA_FOR_PASSWORD): the session is held at the
  // second-step set-up page; the deployment requires a second step of this
  // account; the set-up page may offer "Remove password". All false (or
  // absent on an older backend) while the requirement is off.
  mfa_enrolment_required?: boolean;
  mfa_enforced?: boolean;
  mfa_password_removal_allowed?: boolean;
  // Issue #3264: non-null when this account is to be asked once about
  // announcement emails (the deployment offers them, the account never
  // answered and has not closed the prompt); the version to send back with
  // the answer. Absent on an older backend: no prompt.
  announcement_prompt_version?: string | null;
  // Issue #3324: non-null when this account is to be asked once about notices
  // in AI tools (they are offered and the current wording has no answer); the
  // current wording version. Absent on an older backend: no question.
  mcp_notice_prompt_version?: string | null;
}

/**
 * #1678: whether the account can sign in with a password. `has_password` is
 * authoritative (an OAuth user may have added one); an older backend only
 * sends `auth_method`, where "password" implied one.
 */
export function hasPasswordSignIn(
  user: Pick<User, "auth_method" | "has_password"> | null | undefined,
): boolean {
  return user?.has_password ?? user?.auth_method === "password";
}

export interface AuthResponse {
  user: User;
  token?: string;
}

/**
 * Get the Google OAuth2 authorization URL (JSON-mode, API-client path).
 *
 * **Important**: this function MUST be called WITHOUT `return_to`. The backend
 * endpoint switches modes on that param: without it, returns JSON
 * `{authorization_url}`; with it, returns a 303 RedirectResponse to Google.
 * `apiClient.get()` cannot handle the redirect mode (CORS + non-JSON), so the
 * `return_to` flow goes through direct browser navigation instead — see the
 * `if (returnTo)` branch in `handleGoogleLogin` / `handleGitHubLogin` of
 * `/app/login/page.tsx` for the canonical pattern.
 *
 * The request must carry credentials (`apiClient` sends them): the response
 * sets the sign-in cookie, and the sign-in finishes only in the browser that
 * holds it (#2791).
 */
export async function getAuthUrl(
  acceptedTerms?: string,
  announcement?: AnnouncementEmailsAnswer,
): Promise<string> {
  try {
    const response = await apiClient.get<{ authorization_url: string }>(
      `/api/v1/auth/google/login${oauthLoginQuery(acceptedTerms, undefined, announcement)}`,
    );
    return response.authorization_url;
  } catch (error) {
    console.error("Failed to get auth URL:", error);
    throw error;
  }
}

/**
 * Get the GitHub OAuth2 authorization URL (JSON-mode, API-client path).
 * Issue #315: GitHub OAuth2 Authentication.
 * See `getAuthUrl` for the `return_to` mode-switch contract.
 */
export async function getGitHubAuthUrl(
  acceptedTerms?: string,
  announcement?: AnnouncementEmailsAnswer,
): Promise<string> {
  try {
    const response = await apiClient.get<{ authorization_url: string }>(
      `/api/v1/auth/github/login${oauthLoginQuery(acceptedTerms, undefined, announcement)}`,
    );
    return response.authorization_url;
  } catch (error) {
    console.error("Failed to get GitHub auth URL:", error);
    throw error;
  }
}

/**
 * Handle Google OAuth2 callback
 * Exchange authorization code for session token
 */
export async function handleAuthCallback(
  code: string,
  state: string,
): Promise<AuthResponse> {
  try {
    const response = await apiClient.get<{ user: User; token?: string }>(
      `/api/v1/auth/google/callback?code=${encodeURIComponent(code)}&state=${encodeURIComponent(state)}`,
    );
    return {
      user: response.user,
      token: response.token,
    };
  } catch (error) {
    console.error("OAuth2 callback failed:", error);
    throw error;
  }
}

/**
 * When the account was created, on this browser's clock (`Date.now()` ms), for
 * an answer that has just arrived (#3310). The age is the server's own
 * (`server_time - created_at`), so a wrong clock here does not change it, and a
 * moment in time stays right however long the answer is kept. Undefined when
 * either time is missing or unreadable.
 */
function createdAtLocal(
  user: Pick<User, "created_at" | "server_time"> | null | undefined,
): number | undefined {
  const age =
    Date.parse(user?.server_time ?? "") - Date.parse(user?.created_at ?? "");
  return Number.isNaN(age) ? undefined : Date.now() - age;
}

/**
 * Get current authenticated user information.
 *
 * Public contract (depended on by `AuthContext.refetchUser`, issue #678):
 * - 200 → returns the User
 * - 401 → returns null (caller treats null as "session ended, go to /login")
 * - 401 `AUTH-313` (#3162: the active account must sign in again with its
 *   second step) → throws the error, status kept: the caller signs only that
 *   account out of the browser session instead of ending it
 * - other errors (5xx, network) → throws (caller preserves current user state)
 *
 * The 401-returns-null branch is the primary in-session logout path. As of
 * issue #683, `AuthContext.refetchUser` ALSO branches on `status === 401` in
 * its catch, so a future change that makes this throw on 401 (with the status
 * preserved on the error) would still clear the session correctly rather than
 * silently leaving a logged-out session displayed as logged-in. Other thrown
 * errors (5xx, network) are still treated as transient and preserve the user.
 */
export async function getCurrentUser(): Promise<User | null> {
  try {
    const response = await apiClient.get<{ user: User }>("/api/v1/auth/me");
    const { user } = response;
    const createdAt = createdAtLocal(user);
    return createdAt === undefined
      ? user
      : { ...user, createdAtLocal: createdAt };
  } catch (error) {
    if ((error as { status?: number }).status === 401) {
      if (isSignInAgainRequired(error)) throw error;
      return null;
    }
    console.error("Failed to get current user:", error);
    throw error;
  }
}

/** #3162: the active account must sign in again with its second step (401 `AUTH-313`). */
export function isSignInAgainRequired(error: unknown): boolean {
  return (error as { error?: unknown } | null | undefined)?.error === "AUTH-313";
}

/**
 * Which sign-out the user asked for (#1488 Phase 4).
 *
 * - `all` — end the browser session; every signed-in account goes.
 * - `current` — sign out only the active account, leaving the others.
 */
export type LogoutScope = "current" | "all";

export interface LogoutResult {
  /**
   * False means another account is now active and the page must be reloaded
   * as them; true means there is no session left, so go to /login.
   *
   * Absent on a backend that predates #1488 Phase 4 — `logout()` fills in
   * `true`, which is what that backend always did.
   */
  session_ended: boolean;
  active_user_id?: string | null;
}

/**
 * Sign out of the active account, or of the whole session.
 *
 * Defaults to `all`, so callers written before multi-account existed keep
 * their exact previous behaviour without being touched.
 *
 * The scope rides as a query param because `apiClient.post()` sends no body
 * when called without one; see the route's docstring for the full reasoning.
 */
export async function logout(
  scope: LogoutScope = "all",
): Promise<LogoutResult> {
  try {
    const res = await apiClient.post<Partial<LogoutResult>>(
      `/api/v1/auth/logout?scope=${scope}`,
    );
    // An older backend answers `{success: true}` with no `session_ended`. It
    // only ever performed a full sign-out, so reading a missing field as
    // `true` describes what actually happened rather than defaulting blindly.
    return {
      session_ended: res?.session_ended ?? true,
      active_user_id: res?.active_user_id ?? null,
    };
  } catch (error) {
    console.error("Logout failed:", error);
    throw error;
  }
}

/**
 * Check if user is authenticated
 * Returns true if session is valid
 */
export async function isAuthenticated(): Promise<boolean> {
  try {
    const user = await getCurrentUser();
    return user !== null;
  } catch {
    return false;
  }
}

// ============================================================================
// Password + MFA Authentication (Issue #51)
// ============================================================================

export interface AuthConfig {
  password_login_enabled: boolean;
  google_oauth_enabled: boolean;
  github_oauth_enabled: boolean;
  /**
   * #3243: the Turnstile site key; null (or absent, from an older server)
   * while Turnstile is off. With a key, the password sign-in, password reset
   * request and email sign-up forms render the widget and send its token.
   */
  turnstile_site_key?: string | null;
}

/** A factor that finishes a password sign-in's pending second step (#3162). */
export type MfaMethod = "totp" | "passkey";

export interface PasswordLoginResult {
  success: boolean;
  mfa_required: boolean;
  mfa_session_token?: string;
  redirect_url?: string;
  /** #3162: set with `mfa_required`; a server without it means `["totp"]`. */
  mfa_methods?: MfaMethod[];
}

/**
 * Get authentication configuration (which login methods are available)
 */
export async function getAuthConfig(): Promise<AuthConfig> {
  return apiClient.get<AuthConfig>("/api/v1/auth/config");
}

/**
 * Login with username and password.
 *
 * `acceptedTerms` (#1665) is the terms version the checkbox referred to; the
 * backend records it on success (after MFA, when MFA is on). Omitted from the
 * body when absent, so a deployment without `TERMS_VERSION` sends the same
 * request as before. `turnstileToken` (#3243) likewise: sent only when the
 * form rendered the Turnstile widget.
 */
export async function loginWithPassword(
  loginId: string,
  password: string,
  returnTo?: string,
  acceptedTerms?: string,
  turnstileToken?: string,
): Promise<PasswordLoginResult> {
  return apiClient.post<PasswordLoginResult>(
    `/api/v1/auth/login${returnToParam(returnTo)}`,
    {
      login_id: loginId,
      password,
      ...(acceptedTerms ? { accepted_terms: acceptedTerms } : {}),
      ...(turnstileToken ? { turnstile_token: turnstileToken } : {}),
    },
  );
}

export interface TermsAcceptanceResult {
  version: string;
  recorded: boolean;
  terms_acceptance_required: boolean;
}

/**
 * Accept the current terms version as the signed-in user (#1665).
 *
 * 409 means the version changed since the page loaded; 404 means the
 * deployment does not enforce terms acceptance. Both throw an `ApiError`.
 */
export async function acceptTerms(
  version: string,
): Promise<TermsAcceptanceResult> {
  return apiClient.post<TermsAcceptanceResult>("/api/v1/me/terms-acceptance", {
    version,
  });
}

/**
 * Verify MFA TOTP code
 */
export async function verifyMfa(
  mfaSessionToken: string,
  totpCode: string,
  returnTo?: string,
): Promise<PasswordLoginResult> {
  return apiClient.post<PasswordLoginResult>(
    `/api/v1/auth/mfa/verify${returnToParam(returnTo)}`,
    { mfa_session_token: mfaSessionToken, totp_code: totpCode },
  );
}

// ============================================================================
// Email + password sign-in: reset / set up / change / remove (Issue #1678)
// ============================================================================

/**
 * Ask for a password-reset link. The backend answers the same way whether or
 * not an account exists, so the caller shows one neutral message either way.
 * `turnstileToken` (#3243) is sent only when the form rendered the widget.
 */
export async function requestPasswordReset(
  email: string,
  turnstileToken?: string,
): Promise<void> {
  await apiClient.post("/api/v1/auth/password/reset-request", {
    email,
    ...(turnstileToken ? { turnstile_token: turnstileToken } : {}),
  });
}

/**
 * Set a new password from a reset link. Every browser session of the account
 * is signed out (OAuth / MCP tokens and API keys are not revoked); the person
 * signs in again. 400 = invalid or expired link, 422 = policy.
 */
export async function resetPassword(
  token: string,
  newPassword: string,
): Promise<void> {
  await apiClient.post("/api/v1/auth/password/reset", {
    token,
    new_password: newPassword,
  });
}

/**
 * Set the first password from a set-up link (also verifies the email).
 * 400 = invalid or expired link, 422 = policy.
 */
export async function setupPassword(
  token: string,
  newPassword: string,
): Promise<void> {
  await apiClient.post("/api/v1/auth/password/setup", {
    token,
    new_password: newPassword,
  });
}

/** Email a set-a-password link to the signed-in account's address. */
export async function requestPasswordSetup(): Promise<void> {
  await apiClient.post("/api/v1/me/password/setup-request");
}

/**
 * Change the signed-in account's password. Other sessions end.
 * 403 = wrong current password, 422 = policy.
 */
export async function changePassword(
  currentPassword: string,
  newPassword: string,
): Promise<void> {
  await apiClient.post("/api/v1/me/password/change", {
    current_password: currentPassword,
    new_password: newPassword,
  });
}

/**
 * Remove the signed-in account's password.
 * 403 = wrong current password, 409 = it is the last sign-in method.
 */
export async function removePassword(currentPassword: string): Promise<void> {
  await apiClient.delete("/api/v1/me/password", {
    body: JSON.stringify({ current_password: currentPassword }),
  });
}

// ============================================================================
// Device Authorization Grant (RFC 8628 — Issue #536)
// ============================================================================

export interface DeviceVerifyResponse {
  user_code: string;
  client_name: string;
  scope: string | null;
  expires_at: string;
  is_authorized: boolean;
  is_expired: boolean;
}

export interface DeviceConfirmResponse {
  status: "approved" | "denied";
  user_code: string;
}

/**
 * Verify a device user code and get client info for consent screen.
 */
export async function verifyDeviceCode(
  userCode: string,
): Promise<DeviceVerifyResponse> {
  return apiClient.post<DeviceVerifyResponse>("/api/v1/oauth/device/verify", {
    user_code: userCode,
  });
}

/**
 * Confirm (approve or deny) a device authorization request.
 */
export async function confirmDevice(
  userCode: string,
  approve: boolean,
): Promise<DeviceConfirmResponse> {
  return apiClient.post<DeviceConfirmResponse>("/api/v1/oauth/device/confirm", {
    user_code: userCode,
    approve,
  });
}
