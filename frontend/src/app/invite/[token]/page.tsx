"use client";

/**
 * Accept Invitation Page
 *
 * Issue #165: Team Collaboration Features - Workspace Invitation System
 * UX Improvements: Better auth flow and error messaging
 *
 * Flow:
 * 1. Load invitation info (public)
 * 2. Check authentication status
 * 3. Show appropriate screen:
 *    - Not authenticated → Login prompt
 *    - Authenticated + email mismatch → Logout prompt
 *    - Authenticated + email match → Auto-accept
 *
 * Issue #1665: a workspace invitation can be someone's first sign-in, so when
 * the deployment records terms acceptance (`system/info.terms_version`) the
 * login prompt asks for it like /login does and sends it as `accepted_terms`.
 * Without a version the prompt is unchanged.
 *
 * Issue #1734: the login prompt also offers "Sign in with email and password"
 * (back here afterwards) and, where the preview says the addressee can sign up
 * by email (`email_signup_available`), the email sign-up form. The form keeps
 * this page as the destination in this browser, so the new account comes back
 * here to accept.
 *
 * Next.js 15: params is now a Promise and must be unwrapped with React.use()
 */

import { use, useEffect, useState } from "react";
import Link from "next/link";
import { useRouter } from "next/navigation";
import { useTranslations } from "next-intl";
import {
  acceptInvitation,
  getInvitationInfo,
  AcceptInvitationResponse,
  InvitationInfo,
} from "@/lib/api/invitations";
import { apiClient, ApiError } from "@/lib/api/base";
import {
  buildOAuthRedirect,
  type OAuthProvider,
} from "@/lib/auth/buildOAuthRedirect";
import { useSystemInfo } from "@/hooks/useSystemFeatures";
import { Button } from "@/components/ui/button";
import { TermsAgreement } from "@/components/auth/TermsAgreement";
import { AnnouncementEmailsOptIn } from "@/components/auth/AnnouncementEmailsOptIn";
import { INVITE_HANDOFF_TEST_IDS } from "@/components/auth/invite-handoff.testids";
import { EmailSignupForm } from "@/components/auth/EmailSignupForm";
import { TermsReacceptanceDialog } from "@/components/auth/TermsReacceptanceDialog";
import { SpinnerLoading } from "@/components/common/LoadingState";
import { LanguageSelector } from "@/components/LanguageSelector";
import { Check, AlertCircle, Github, LogIn, Mail } from "lucide-react";

type PageState =
  | "loading"
  | "login_required"
  | "email_mismatch"
  | "address_unverified"
  | "accepting"
  | "terms_required"
  | "plan_blocked"
  | "success"
  | "error";

// #2785: part of the accept refusal for an addressed invitation when the
// account's address is not verified (backend UNVERIFIED_ADDRESS_ACCEPT_MSG,
// pinned by backend/tests/services/test_invitation_unverified_message.py).
const UNVERIFIED_ADDRESS_MARKER = "account whose email address is verified";

interface CurrentUser {
  user_id: string;
  email: string;
  name: string;
}

/**
 * The part of the `/auth/me` payload the #1665 gate reads. The endpoint wraps
 * the user as `{user: {...}}`.
 */
interface TermsFields {
  user?: {
    terms_acceptance_required?: boolean;
    terms_version?: string | null;
  };
}

export default function AcceptInvitationPage({
  params,
}: {
  params: Promise<{ token: string }>;
}) {
  const router = useRouter();
  const { token } = use(params);
  const t = useTranslations("invitation");
  const tEmail = useTranslations("emailSignup");

  const [state, setState] = useState<PageState>("loading");
  const [invitationInfo, setInvitationInfo] = useState<InvitationInfo | null>(
    null,
  );
  const [currentUser, setCurrentUser] = useState<CurrentUser | null>(null);
  const [result, setResult] = useState<AcceptInvitationResponse | null>(null);
  const [error, setError] = useState<string | null>(null);
  // #1665: this page is outside the (authenticated) layout, so it runs the
  // re-acceptance step itself before accepting on the user's behalf.
  const [reacceptVersion, setReacceptVersion] = useState<string | undefined>();
  // #1665: only asked when the deployment names a terms version. Until the
  // first /system/info answer the buttons wait; a failed fetch resolves to
  // "no version", so that never locks anyone out.
  const systemInfo = useSystemInfo();
  // #3162: no password link while password sign-in is switched off.
  const passwordLoginOff = systemInfo?.features?.password_login === false;
  const termsVersion = systemInfo?.terms_version ?? undefined;
  const [agreedToTerms, setAgreedToTerms] = useState(false);
  // #2761: the announcement-email consent wording, when offered. The box is
  // unchecked by default and never gates the sign-in buttons.
  const announcementVersion =
    systemInfo?.announcement_consent_version ?? undefined;
  const [announcementOptIn, setAnnouncementOptIn] = useState(false);
  const termsPending =
    systemInfo === null || (termsVersion !== undefined && !agreedToTerms);

  useEffect(() => {
    initializeAcceptanceFlow();
  }, [token]);

  const initializeAcceptanceFlow = async () => {
    try {
      setState("loading");

      // Step 1: Load invitation info (public endpoint)
      const info = await getInvitationInfo(token);
      setInvitationInfo(info);
      if (info.plan_blocked) {
        setState("plan_blocked");
        return;
      }

      // Step 2: Check authentication
      const user = await checkAuthentication();

      if (!user) {
        // Not authenticated → Show login prompt
        setState("login_required");
        return;
      }

      setCurrentUser(user);

      // #1665: a signed-in user who still has to accept updated terms does
      // that first; the invitation is accepted from the dialog's success.
      const me = (user as unknown as TermsFields).user;
      if (me?.terms_acceptance_required) {
        setReacceptVersion(me.terms_version ?? undefined);
        setState("terms_required");
        return;
      }

      // Step 3: Check email match (if invitation has email restriction)
      if (info.email_restricted) {
        // Note: Backend will validate, but we check here for better UX
        // We don't have the actual email in invitationInfo for privacy,
        // so we'll attempt accept and handle error
      }

      // Step 4: Attempt to accept invitation
      await attemptAcceptInvitation(user);
    } catch (err: unknown) {
      console.error("Initialization error:", err);

      let errorMessage = "Failed to load invitation";
      if (err instanceof ApiError) {
        if (err.status === 404) {
          errorMessage = "Invitation not found or invalid";
        } else if (err.status === 410) {
          errorMessage =
            err.details?.detail ||
            err.message ||
            "This invitation has expired or been accepted";
        } else if (err.details?.detail) {
          errorMessage = err.details.detail;
        } else {
          errorMessage = err.message;
        }
      } else if (err instanceof Error) {
        errorMessage = err.message;
      }

      setError(errorMessage);
      setState("error");
    }
  };

  const checkAuthentication = async (): Promise<CurrentUser | null> => {
    try {
      const user = await apiClient.get<CurrentUser>("/api/v1/auth/me");
      return user;
    } catch {
      return null; // Not authenticated
    }
  };

  const attemptAcceptInvitation = async (user: CurrentUser) => {
    try {
      setState("accepting");
      const response = await acceptInvitation(token);
      setResult(response);
      setState("success");

      // Redirect after 3 seconds
      setTimeout(() => {
        router.push("/workspace/members");
      }, 3000);
    } catch (err: unknown) {
      console.error("[INVITE] ❌ Acceptance failed:", err);

      const apiError = err instanceof ApiError ? err : null;
      // Only the team-invitations gate means the workspace cannot take members.
      if (apiError?.error === "FEAT-001" && apiError.gate?.feature === "team_invitations") {
        setState("plan_blocked");
        return;
      }
      const errorMessage =
        apiError?.details?.detail ||
        (err instanceof Error ? err.message : "Failed to accept invitation");

      // Check if it's an email mismatch error
      if (
        errorMessage.includes("restricted to") &&
        errorMessage.includes("logged in as")
      ) {
        setState("email_mismatch");
        setError(errorMessage);
      } else if (errorMessage.includes("already a member")) {
        // Already a member - treat as success
        router.push("/workspace/members");
      } else if (errorMessage.includes(UNVERIFIED_ADDRESS_MARKER)) {
        setState("address_unverified");
      } else {
        setState("error");
        setError(errorMessage);
      }
    }
  };

  const startOAuthLogin = (provider: OAuthProvider) => {
    if (termsPending) return;
    const returnTo = window.location.pathname + window.location.search;
    window.location.href = buildOAuthRedirect(provider, returnTo, {
      acceptedTerms: termsVersion,
      // #2761: sent (ticked or not) only when the checkbox was shown.
      announcementEmails:
        announcementVersion !== undefined
          ? { value: announcementOptIn, version: announcementVersion }
          : undefined,
    });
  };

  const handleLogout = async () => {
    try {
      // Call logout API (POST)
      await apiClient.post("/api/v1/auth/logout", {});
      // Reload page to re-check auth status
      window.location.reload();
    } catch (err) {
      console.error("Logout failed:", err);
      // Force reload anyway
      window.location.reload();
    }
  };

  const maskEmail = (email: string): string => {
    if (!email || !email.includes("@")) return email;

    const [localPart, domain] = email.split("@");

    // Mask local part: show first 2 chars + *** + last char
    let maskedLocal = localPart;
    if (localPart.length > 3) {
      maskedLocal =
        localPart.substring(0, 2) +
        "***" +
        localPart.substring(localPart.length - 1);
    } else if (localPart.length > 1) {
      maskedLocal = localPart[0] + "***";
    }

    // Mask domain: show first char + *** + TLD
    const domainParts = domain.split(".");
    if (domainParts.length > 1) {
      const baseDomain = domainParts[0];
      const tld = domainParts.slice(1).join(".");
      const maskedDomain = baseDomain[0] + "***." + tld;
      return `${maskedLocal}@${maskedDomain}`;
    }

    return `${maskedLocal}@${domain}`;
  };

  // Loading State
  // #1665: blocking re-acceptance, then the invitation continues.
  if (state === "terms_required" && currentUser) {
    return (
      <div className="min-h-screen bg-gray-50 dark:bg-gray-900">
        <TermsReacceptanceDialog
          termsVersion={reacceptVersion}
          onAccepted={() => attemptAcceptInvitation(currentUser)}
          onSignOut={handleLogout}
        />
      </div>
    );
  }

  if (state === "loading" || state === "accepting") {
    return (
      <div className="min-h-screen flex items-center justify-center bg-gray-50 dark:bg-gray-900">
        <div className="absolute top-4 right-4">
          <LanguageSelector />
        </div>
        <div className="text-center">
          <SpinnerLoading
            message={
              state === "loading" ? t("status.loading") : t("status.accepting")
            }
          />
        </div>
      </div>
    );
  }

  if (state === "plan_blocked") {
    return (
      <div className="min-h-screen flex items-center justify-center p-4">
        <div className="max-w-md space-y-4 text-center">
          <LanguageSelector />
          <h1 className="text-xl font-semibold">{t("planBlocked.title")}</h1>
          <p>{t("planBlocked.message", { workspace: invitationInfo?.workspace_name ?? "" })}</p>
          <Button variant="outline" onClick={() => void initializeAcceptanceFlow()}>
            {t("planBlocked.retry")}
          </Button>
        </div>
      </div>
    );
  }

  // Login Required State
  if (state === "login_required") {
    // #1734: where an email sign-up or a password sign-in comes back to.
    const invitePath = `/invite/${encodeURIComponent(token)}`;
    return (
      <div className="min-h-screen flex items-center justify-center bg-gray-50 dark:bg-gray-900 p-4">
        <div className="absolute top-4 right-4">
          <LanguageSelector />
        </div>
        <div className="max-w-md w-full">
          <div className="bg-white dark:bg-gray-800 rounded-lg shadow-lg p-8">
            <div className="flex items-center justify-center w-16 h-16 bg-blue-100 dark:bg-blue-900/20 rounded-full mx-auto mb-4">
              <LogIn className="w-8 h-8 text-blue-600 dark:text-blue-400" />
            </div>

            <h2 className="text-2xl font-bold text-center text-gray-900 dark:text-gray-100 mb-2">
              {t("loginRequired.title")}
            </h2>

            <p className="text-center text-gray-600 dark:text-gray-400 mb-6">
              {t("loginRequired.message")}
              {invitationInfo && (
                <>
                  {" "}
                  {t("loginRequired.messageTo")}{" "}
                  <strong className="text-gray-900 dark:text-gray-100">
                    {invitationInfo.workspace_name}
                  </strong>
                </>
              )}
            </p>

            {termsVersion !== undefined && (
              <div className="mb-4">
                <TermsAgreement
                  checked={agreedToTerms}
                  onCheckedChange={setAgreedToTerms}
                  themed
                />
              </div>
            )}

            {announcementVersion !== undefined && (
              <div className="mb-4">
                <AnnouncementEmailsOptIn
                  checked={announcementOptIn}
                  onCheckedChange={setAnnouncementOptIn}
                  themed
                  testId={INVITE_HANDOFF_TEST_IDS.inviteAnnouncementOptIn}
                />
              </div>
            )}

            <Button
              onClick={() => startOAuthLogin("google")}
              disabled={termsPending}
              size="lg"
              className="w-full mb-3 text-base [&_svg]:size-5"
            >
              <LogIn />
              {t("loginRequired.loginButton")}
            </Button>

            <Button
              onClick={() => startOAuthLogin("github")}
              disabled={termsPending}
              variant="outline"
              size="lg"
              className="w-full mb-4 text-base [&_svg]:size-5"
            >
              <Github />
              {t("loginRequired.continueWithGitHub")}
            </Button>

            <p className="text-xs text-center text-gray-500 dark:text-gray-400">
              {t("loginRequired.noAccount")}
            </p>

            {invitationInfo?.email_signup_available === true && (
              <>
                <div className="my-4 flex items-center gap-3">
                  <div className="h-px flex-1 bg-gray-200 dark:bg-gray-700" />
                  <span className="text-sm text-gray-500 dark:text-gray-400">
                    {tEmail("request.divider")}
                  </span>
                  <div className="h-px flex-1 bg-gray-200 dark:bg-gray-700" />
                </div>
                <EmailSignupForm returnTo={invitePath} themed />
              </>
            )}

            {!passwordLoginOff && (
              <p className="mt-4 text-center text-sm">
                <Link
                  href={`/login?method=password&return_to=${encodeURIComponent(invitePath)}`}
                  className="font-medium text-kagura-link hover:underline dark:text-blue-400"
                >
                  {t("loginRequired.passwordSignIn")}
                </Link>
              </p>
            )}
          </div>
        </div>
      </div>
    );
  }

  // Email Mismatch State
  if (state === "email_mismatch") {
    // Extract emails from error message (capture full email with @domain)
    const restrictedMatch = error?.match(
      /restricted to ([^\s]+@[^\s.]+\.[^\s]+)/,
    );
    const loggedInMatch = error?.match(/logged in as ([^\s]+@[^\s.]+\.[^\s]+)/);
    const requiredEmail = restrictedMatch?.[1] || "the invited email";
    const userEmail = loggedInMatch?.[1] || currentUser?.email || "unknown";

    // Mask emails for privacy
    const maskedRequired = maskEmail(requiredEmail);
    const maskedCurrent = maskEmail(userEmail);

    return (
      <div className="min-h-screen flex items-center justify-center bg-gray-50 dark:bg-gray-900 p-4">
        <div className="absolute top-4 right-4">
          <LanguageSelector />
        </div>
        <div className="max-w-md w-full">
          <div className="bg-white dark:bg-gray-800 rounded-lg shadow-lg p-8">
            <div className="flex items-center justify-center w-16 h-16 bg-amber-100 dark:bg-amber-900/20 rounded-full mx-auto mb-4">
              <AlertCircle className="w-8 h-8 text-amber-600 dark:text-amber-400" />
            </div>

            <h2 className="text-2xl font-bold text-center text-gray-900 dark:text-gray-100 mb-2">
              {t("emailMismatch.title")}
            </h2>

            <div className="space-y-4 mb-6">
              <div className="bg-blue-50 dark:bg-blue-900/20 border border-blue-200 dark:border-blue-800 rounded-lg p-4">
                <p className="text-sm text-blue-900 dark:text-blue-100 mb-2 font-medium">
                  {t("emailMismatch.required")}
                </p>
                <div className="flex items-center gap-2 text-blue-700 dark:text-blue-300">
                  <Mail className="w-4 h-4" />
                  <span className="font-mono font-semibold">
                    {maskedRequired}
                  </span>
                </div>
              </div>

              <div className="bg-gray-50 dark:bg-gray-900 border border-gray-200 dark:border-gray-700 rounded-lg p-4">
                <p className="text-sm text-gray-700 dark:text-gray-300 mb-2">
                  {t("emailMismatch.currentlyLoggedIn")}
                </p>
                <div className="flex items-center gap-2 text-gray-600 dark:text-gray-400">
                  <Mail className="w-4 h-4" />
                  <span className="font-mono">{maskedCurrent}</span>
                </div>
              </div>
            </div>

            <Button
              onClick={handleLogout}
              size="lg"
              className="w-full mb-4 text-base [&_svg]:size-5"
            >
              <LogIn />
              {t("emailMismatch.logoutButton")}
            </Button>

            <p className="text-xs text-center text-gray-500 dark:text-gray-400">
              {t("emailMismatch.returnNote")}
            </p>
          </div>
        </div>
      </div>
    );
  }

  // #2785: an addressed invitation, an account without a verified address
  if (state === "address_unverified") {
    return (
      <div className="min-h-screen flex items-center justify-center bg-gray-50 dark:bg-gray-900 p-4">
        <div className="absolute top-4 right-4">
          <LanguageSelector />
        </div>
        <div className="max-w-md w-full">
          <div className="bg-white dark:bg-gray-800 rounded-lg shadow-lg p-8">
            <div className="flex items-center justify-center w-16 h-16 bg-amber-100 dark:bg-amber-900/20 rounded-full mx-auto mb-4">
              <AlertCircle className="w-8 h-8 text-amber-600 dark:text-amber-400" />
            </div>

            <h2 className="text-2xl font-bold text-center text-gray-900 dark:text-gray-100 mb-2">
              {t("addressUnverified.title")}
            </h2>

            <p className="text-center text-gray-600 dark:text-gray-400 mb-6">
              {t("addressUnverified.message")}
            </p>

            <Button
              onClick={handleLogout}
              size="lg"
              className="w-full mb-4 text-base [&_svg]:size-5"
            >
              <LogIn />
              {t("addressUnverified.logoutButton")}
            </Button>

            <Button
              onClick={() => router.push("/workspace/dashboard")}
              variant="secondary"
              className="w-full"
            >
              {t("error.goToDashboard")}
            </Button>
          </div>
        </div>
      </div>
    );
  }

  // Success State
  if (state === "success" && result) {
    return (
      <div className="min-h-screen flex items-center justify-center bg-gray-50 dark:bg-gray-900 p-4">
        <div className="absolute top-4 right-4">
          <LanguageSelector />
        </div>
        <div className="max-w-md w-full">
          <div className="bg-white dark:bg-gray-800 rounded-lg shadow-lg p-8">
            <div className="flex items-center justify-center w-16 h-16 bg-green-100 dark:bg-green-900/20 rounded-full mx-auto mb-4">
              <Check className="w-8 h-8 text-green-600 dark:text-green-400" />
            </div>

            <h2 className="text-2xl font-bold text-center text-gray-900 dark:text-gray-100 mb-2">
              {t("success.title", { workspaceName: result.workspace.name })}
            </h2>

            <p className="text-center text-gray-600 dark:text-gray-400 mb-6">
              {t("success.message")}{" "}
              <strong className="text-blue-600 dark:text-blue-400">
                {t(`roles.${result.member.role.toLowerCase()}`)}
              </strong>
            </p>

            <div className="bg-blue-50 dark:bg-blue-900/20 border border-blue-200 dark:border-blue-800 rounded-lg p-4 mb-6">
              <p className="text-sm text-blue-800 dark:text-blue-200">
                {t("success.accessNote")}
              </p>
            </div>

            <div className="text-center">
              <p className="text-sm text-gray-500 dark:text-gray-400 mb-4">
                {t("success.redirecting")}
              </p>

              <Button
                onClick={() => router.push("/workspace/members")}
                className="w-full"
              >
                {t("success.goToWorkspace")}
              </Button>
            </div>
          </div>
        </div>
      </div>
    );
  }

  // Error State
  if (state === "error") {
    return (
      <div className="min-h-screen flex items-center justify-center bg-gray-50 dark:bg-gray-900 p-4">
        <div className="absolute top-4 right-4">
          <LanguageSelector />
        </div>
        <div className="max-w-md w-full">
          <div className="bg-white dark:bg-gray-800 rounded-lg shadow-lg p-8">
            <div className="flex items-center justify-center w-16 h-16 bg-red-100 dark:bg-red-900/20 rounded-full mx-auto mb-4">
              <AlertCircle className="w-8 h-8 text-red-600 dark:text-red-400" />
            </div>

            <h2 className="text-2xl font-bold text-center text-gray-900 dark:text-gray-100 mb-2">
              {t("error.title")}
            </h2>

            <p className="text-center text-red-600 dark:text-red-400 mb-6">
              {error}
            </p>

            <div className="space-y-2 text-sm text-gray-600 dark:text-gray-400 mb-6">
              <p>{t("error.mayHave")}</p>
              <ul className="list-disc list-inside space-y-1 ml-4">
                <li>{t("error.alreadyAccepted")}</li>
                <li>{t("error.expired")}</li>
                <li>{t("error.revoked")}</li>
                <li>{t("error.invalidToken")}</li>
              </ul>
            </div>

            <Button
              onClick={() => router.push("/workspace/dashboard")}
              variant="secondary"
              className="w-full"
            >
              {t("error.goToDashboard")}
            </Button>
          </div>
        </div>
      </div>
    );
  }

  return null;
}
