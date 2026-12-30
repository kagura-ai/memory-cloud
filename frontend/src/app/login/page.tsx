"use client";

/**
 * Login Page
 *
 * Supports password + MFA login and optional Google/GitHub OAuth.
 * Issue #51: Password + MFA login for initial admin.
 * Issue #223: i18n support.
 * Issue #315: GitHub OAuth2.
 * Issue #360: Provider discovery.
 * Issue #1594: a visitor who already holds a session is forwarded, not shown
 * the form.
 * Issue #1655: "I have an invite link" hands an invite holder to
 * /join/<token>, keeping the validated return_to beside it.
 * Issue #1665: when the deployment reports a `terms_version`, the ticked
 * checkbox is sent as `accepted_terms` with every sign-in so the backend can
 * record it; without one the requests are unchanged.
 * Issue #1678: the login ID field also takes the verified email of an account
 * with a password; "Forgot password?" leads to the self-service reset.
 * Issue #1734: "Create an account with email" when the deployment has email
 * sign-up on and registration open (`features.email_signup` and
 * `features.open_registration`); the `email_in_use` copy names no method.
 * Issue #3310: `?ref=<code>` or "Have a referral code?" keeps a referral code
 * in this browser, for up to 24 hours, for after the sign-in, where the
 * referral program is on.
 * Issue #2786: where the deployment can mail a provider link confirmation
 * (`features.provider_link_confirmation`), the `email_in_use` hint says a
 * confirmation link may have been emailed.
 */

import Link from "next/link";
import { useEffect, useRef, useState, Suspense } from "react";
import { useTranslations } from "next-intl";
import { useRouter, useSearchParams } from "next/navigation";
import { Button } from "@/components/ui/button";
import { Card, CardContent } from "@/components/ui/card";
import { Alert, AlertDescription } from "@/components/ui/alert";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import {
  getAuthUrl,
  getGitHubAuthUrl,
  getAuthConfig,
  loginWithPassword,
  verifyMfa,
  type AuthConfig,
  type MfaMethod,
} from "@/lib/auth/auth";
import {
  MfaPasskeyError,
  mfaPasskeyStepEnded,
  verifyMfaWithPasskey,
  type MfaPasskeyFailure,
} from "@/lib/auth/passkeys";
import { ApiError } from "@/lib/api/base";
import { safeReturnTo } from "@/lib/auth/safeReturnTo";
import { buildOAuthRedirect } from "@/lib/auth/buildOAuthRedirect";
import { resolveForwardTarget } from "@/lib/auth/resolveForwardTarget";
import { parseBetaInviteInput } from "@/lib/auth/betaInviteToken";
import {
  REFERRAL_PARAM,
  dropKeptReferralCode,
  hasReferralCode,
  isReferralCode,
  rememberReferralCode,
} from "@/lib/auth/referralCode";
import { useSystemFeatures, useSystemInfo } from "@/hooks/useSystemFeatures";
import { useAuth } from "@/contexts/AuthContext";
import {
  ArrowRight,
  Gift,
  Info,
  KeyRound,
  MailPlus,
  Sparkles,
  Shield,
  UserPlus,
  Zap,
} from "lucide-react";
import { ErrorBanner } from "@/components/common/ErrorBanner";
import { KaguraLogo } from "@/components/icons/KaguraLogo";
import { LanguageSelector } from "@/components/LanguageSelector";
import { MfaCodeInput } from "@/components/auth/MfaCodeInput";
import { isCompleteMfaCode, normalizeMfaCode } from "@/lib/auth/mfaCode";
import PasskeyLogin from "@/components/auth/PasskeyLogin";
import { TermsAgreement } from "@/components/auth/TermsAgreement";
import { AnnouncementEmailsOptIn } from "@/components/auth/AnnouncementEmailsOptIn";
import { ReferralLoginEntry } from "@/components/referrals/ReferralLoginEntry";
import { EmailSignupForm } from "@/components/auth/EmailSignupForm";
import {
  TURNSTILE_ERROR_CODE,
  TurnstileWidget,
  type TurnstileHandle,
} from "@/components/auth/TurnstileWidget";

// #1594: how long the form waits for the session check before rendering
// anyway. A slow or broken /auth/me must never lock anyone out of /login.
const SESSION_CHECK_TIMEOUT_MS = 3_000;

// #3391: the API's code for "this account may not use this host profile".
const PROFILE_REFUSED_ERROR_CODE = "AUTH-315";

function LoginContent() {
  const t = useTranslations("login");
  const tTurnstile = useTranslations("turnstile");
  const tReferral = useTranslations("referrals");
  const router = useRouter();
  const searchParams = useSearchParams();
  // #1594: the session comes from the AuthProvider (root layout — one
  // GET /auth/me per page load), NOT from a second probe of our own. The
  // (authenticated) layout guard trusts this same state, so the two can never
  // disagree; an independent check here could answer "signed in" while the
  // guard still holds `user === null` (failed sign-out, transient error on the
  // provider's first fetch) and the two would bounce the visitor forever.
  const { user, isLoading: authLoading } = useAuth();
  const features = useSystemFeatures();
  // #1665: the terms version the checkbox refers to, or undefined when the
  // deployment does not record acceptance. The sign-in buttons wait for the
  // first /system/info answer so a quick click cannot go out without the
  // version; a failed fetch resolves (to no version), so this never locks
  // anyone out.
  const systemInfo = useSystemInfo();
  const systemInfoPending = systemInfo === null;
  const termsVersion = systemInfo?.terms_version ?? undefined;
  // #2761: the announcement-email consent wording, or undefined when the
  // deployment does not offer the emails (no checkbox, nothing sent).
  const announcementVersion =
    systemInfo?.announcement_consent_version ?? undefined;

  const [loadingAction, setLoadingAction] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  // Issue #727: neutral notice for a cancelled IdP sign-in (?cancelled=1).
  // Kept separate from `error` — a cancellation is informational, not a
  // failure, so it must NOT use the destructive red banner.
  const [notice, setNotice] = useState<string | null>(null);
  // Issue #517 / #2786: `email_in_use&link_hint=true`. Kept as a flag, not
  // text, because the wording depends on /system/info, which may answer
  // after the URL was read.
  const [linkHint, setLinkHint] = useState(false);
  const [agreedToTerms, setAgreedToTerms] = useState(false);
  // #2761: unchecked by default; never gates the sign-in buttons.
  const [announcementOptIn, setAnnouncementOptIn] = useState(false);
  const [authConfig, setAuthConfig] = useState<AuthConfig | null>(null);
  const [showPasswordLogin, setShowPasswordLogin] = useState<boolean | null>(
    null,
  );

  // Password login state
  const [loginId, setLoginId] = useState("");
  const [password, setPassword] = useState("");
  // #3243: with a site key the password sign-in needs the widget's token.
  const turnstileSiteKey = authConfig?.turnstile_site_key || null;
  const turnstileRef = useRef<TurnstileHandle>(null);
  const [turnstileToken, setTurnstileToken] = useState<string | null>(null);

  // #1655: "I have an invite link" entry. The pasted value holds a credential:
  // it lives in component state only — never logged, never stored.
  const [inviteEntryOpen, setInviteEntryOpen] = useState(false);
  const [inviteInput, setInviteInput] = useState("");
  const [inviteInputInvalid, setInviteInputInvalid] = useState(false);
  // #1734: "Create an account with email" entry.
  const [emailSignupOpen, setEmailSignupOpen] = useState(false);

  // MFA state
  const [mfaRequired, setMfaRequired] = useState(false);
  const [mfaSessionToken, setMfaSessionToken] = useState("");
  const [totpCode, setTotpCode] = useState("");
  // #3162: the factors that finish the pending step. A server that does not
  // name them offers TOTP only.
  const [mfaMethods, setMfaMethods] = useState<MfaMethod[]>(["totp"]);
  // Synchronous guard: setLoadingAction is batched, so rapid Enter key
  // auto-repeat could fire submitMfa() multiple times before the state
  // re-renders. A ref flag is set/read atomically within the same tick.
  const submittingMfaRef = useRef(false);

  const returnTo = safeReturnTo(
    searchParams.get("return_to"),
    typeof window !== "undefined" ? window.location.origin : "",
  );

  // #2786: mention the confirmation mail only where the deployment can send
  // one (a deployment-level flag, never per account); until /system/info
  // answers, and wherever it cannot, the hint is today's "sign in, then
  // connect this method in Profile".
  const linkHintNotice = linkHint
    ? features?.provider_link_confirmation === true
      ? t("linkHintConfirmation")
      : t("linkHint")
    : null;
  const shownNotice = notice ?? linkHintNotice;

  const isMockAuth =
    process.env.NODE_ENV === "development" &&
    process.env.NEXT_PUBLIC_ENABLE_MOCK_AUTH === "true";

  // #1594: forward a live session instead of offering a second sign-in, which
  // would invalidate the session the visitor already holds (#114).
  //
  // Skipped exactly when the mount effect below has a banner to show — the
  // same two conditions it tests. An `email_in_use` error can arrive while
  // ANOTHER account's session is live, and the banner must win. Mock auth keeps
  // its own redirect.
  const hasBanner =
    Boolean(searchParams.get("error")) || searchParams.get("cancelled") === "1";
  const skipForward = hasBanner || isMockAuth;
  const shouldForward = !skipForward && !authLoading && user !== null;
  const [sessionCheckTimedOut, setSessionCheckTimedOut] = useState(false);
  // #3310: this page introduced a referral code before the session check
  // answered (not one that was waiting already).
  const referralKeptUnchecked = useRef(false);

  useEffect(() => {
    if (!shouldForward) return;
    // #3310: the late answer is "signed in": the code came with an established
    // account, not with a sign-up. A code kept while signed out stays, for a
    // visitor who signed up in another tab.
    if (referralKeptUnchecked.current) {
      referralKeptUnchecked.current = false;
      dropKeptReferralCode();
    }
    // The sanitized value only — never the raw parameter — and re-resolved
    // same-origin on top of that. replace, not push: Back must not land on a
    // page that bounces forward again.
    router.replace(resolveForwardTarget(returnTo, window.location.origin));
  }, [shouldForward, returnTo, router]);

  useEffect(() => {
    if (skipForward || !authLoading) return;
    // Fail open. Cleared when the check settles and on unmount, so it never
    // sets state on an unmounted page.
    const timer = setTimeout(
      () => setSessionCheckTimedOut(true),
      SESSION_CHECK_TIMEOUT_MS,
    );
    return () => clearTimeout(timer);
  }, [skipForward, authLoading]);

  // #3310: keep the code of `/login?ref=<code>`. Waits for the flag, and for
  // the session check: a visitor who is signed in already is forwarded, and
  // may enter a code in the account settings instead. Once kept, the code
  // leaves the address bar. The line depends on the kept code, not on the
  // parameter, so it stays then, and is still there after a cancelled provider
  // sign-in came back without it.
  const referralsEnabled = features?.referrals === true;
  const signedOut = user === null && (!authLoading || sessionCheckTimedOut);
  const referralParam = searchParams.get(REFERRAL_PARAM);
  const [referralKept, setReferralKept] = useState(false);
  useEffect(() => {
    if (!referralsEnabled || !signedOut) return;
    if (!authLoading) referralKeptUnchecked.current = false;
    const outcome = isReferralCode(referralParam)
      ? rememberReferralCode(referralParam)
      : null;
    if (outcome) {
      if (outcome === "kept") referralKeptUnchecked.current = authLoading;
      const rest = new URLSearchParams(searchParams.toString());
      rest.delete(REFERRAL_PARAM);
      // Not `rest.size`: older browsers (Safari 16) do not have it.
      const query = rest.toString();
      router.replace(query ? `/login?${query}` : "/login", { scroll: false });
    }
    setReferralKept(hasReferralCode());
  }, [
    referralsEnabled,
    signedOut,
    authLoading,
    referralParam,
    searchParams,
    router,
  ]);

  useEffect(() => {
    const errorParam = searchParams.get("error");
    if (errorParam === "registration_disabled") {
      setError(
        t("registrationDisabled", {
          default:
            "Registration is disabled. Please ask an admin for an invitation.",
        }),
      );
    } else if (errorParam === "email_in_use") {
      // Issue #481: the address of this sign-in already belongs to another
      // account. #1734: that account may sign in with a provider or with an
      // email address and password, so the copy names no method. #2786: an
      // account created by email sign-up may also have been mailed a link to
      // connect this sign-in; the answer is the same either way, so the page
      // cannot tell and says "if" (`linkHintNotice`).
      setError(
        t("emailInUse", {
          default:
            "This email address already belongs to an account that signs in another way.",
        }),
      );
      // Issue #517: the backend appends &link_hint=true to signal that an
      // account with this email already exists — nudge the user to sign in
      // the way they did before, then link this one from their profile, or
      // (#2786) to open the confirmation link if one was mailed.
      if (searchParams.get("link_hint") === "true") {
        setLinkHint(true);
      }
    } else if (errorParam === "oauth_failed") {
      // #1381: the OAuth callback redirects non-cancel failures here with a
      // well-known token (never raw IdP text) — map it to an i18n'd banner.
      setError(t("oauthFailed"));
    } else if (errorParam === "oauth_expired") {
      // #1381: expired/replayed sign-in link — retryable, so say so.
      setError(t("oauthExpired"));
    } else if (errorParam === "oauth_other_browser") {
      // #2791: a Google/GitHub sign-in finishes only in the browser that
      // started it; this one did not (or did not keep its cookie). Nothing
      // was created.
      setError(t("oauthOtherBrowser"));
    } else if (errorParam === "provider_unlinked") {
      // The identity used is no longer a sign-in method of its account
      // (removed from Settings), so no session was opened for it.
      setError(t("providerUnlinked"));
    } else if (errorParam === "terms_required") {
      // #1665: a sign-up reached the callback without the current terms
      // version (a stale page, or a direct link) — no account was created.
      setError(t("termsRequired"));
    } else if (errorParam === "profile_not_allowed") {
      // #3391: the account of this sign-in may not use this host. A fixed
      // text: it names no account and does not say whether one exists.
      setError(t("profileNotAllowed"));
    } else if (errorParam) {
      setError(decodeURIComponent(errorParam));
    }

    // Issue #727: the OAuth callback redirects a cancelled IdP sign-in here
    // with ?cancelled=1 instead of surfacing a raw 422. Show a friendly,
    // non-destructive notice (the `reason`/`provider` params are advisory).
    if (searchParams.get("cancelled") === "1") {
      setNotice(t("signinCancelled"));
    }

    if (isMockAuth) router.push("/workspace/contexts");
  }, [searchParams, isMockAuth, router, t]);

  // Its own effect: a changed address (#3310 takes `ref` out of it) must not
  // read the config again and close a password form the visitor opened.
  const passwordRequested = searchParams.get("method") === "password";
  useEffect(() => {
    if (isMockAuth) return;
    getAuthConfig()
      .then((config) => {
        setAuthConfig(config);
        // Auto-show the password form if no OAuth providers are configured,
        // or when the link asked for it (`?method=password`, e.g. the
        // invitation page's "Sign in with email and password").
        const hasOAuth =
          config.google_oauth_enabled || config.github_oauth_enabled;
        if ((!hasOAuth || passwordRequested) && config.password_login_enabled) {
          setShowPasswordLogin(true);
        } else {
          setShowPasswordLogin(false);
        }
      })
      .catch(() => {
        setAuthConfig({
          password_login_enabled: true,
          google_oauth_enabled: false,
          github_oauth_enabled: false,
        });
        setShowPasswordLogin(true);
      });
  }, [isMockAuth, passwordRequested]);

  const handlePasswordLogin = async (e: React.FormEvent) => {
    e.preventDefault();
    setLoadingAction("password");
    setError(null);

    try {
      const result = await loginWithPassword(
        loginId,
        password,
        returnTo,
        termsVersion,
        turnstileToken ?? undefined,
      );

      if (result.mfa_required && result.mfa_session_token) {
        setMfaRequired(true);
        setMfaSessionToken(result.mfa_session_token);
        setMfaMethods(
          result.mfa_methods && result.mfa_methods.length > 0
            ? result.mfa_methods
            : ["totp"],
        );
        setLoadingAction(null);
        return;
      }

      if (result.redirect_url) {
        window.location.href = result.redirect_url;
      } else {
        router.push("/workspace/dashboard");
      }
    } catch (err) {
      setLoadingAction(null);
      const refused =
        err instanceof ApiError && err.error === TURNSTILE_ERROR_CODE;
      // #3391: the password was right, so "invalid credentials" would send
      // the person to retry or reset it.
      const notAllowed =
        err instanceof ApiError && err.error === PROFILE_REFUSED_ERROR_CODE;
      setError(
        refused
          ? tTurnstile("verificationFailed")
          : t(notAllowed ? "profileNotAllowed" : "invalidCredentials"),
      );
      // Refused without a widget on the form: the config read failed (the
      // fallback above has no site key). Read it again so the widget appears
      // and the retry can work; the form shown stays as it is.
      if (refused && !turnstileSiteKey) {
        getAuthConfig()
          .then(setAuthConfig)
          .catch(() => {});
      }
    } finally {
      // A token is single-use, whatever the answer was.
      turnstileRef.current?.reset();
    }
  };

  // #3162: the pending step ended (expired, refused, or did not finish):
  // back to the password form, which starts a new one.
  const backToPasswordForm = () => {
    setMfaRequired(false);
    setMfaSessionToken("");
    setTotpCode("");
    setMfaMethods(["totp"]);
    setPassword("");
  };

  const normalizedCode = normalizeMfaCode(totpCode);
  const codeComplete = isCompleteMfaCode(normalizedCode, true);
  const submitMfa = async () => {
    if (submittingMfaRef.current) return;
    submittingMfaRef.current = true;
    setLoadingAction("mfa");
    setError(null);

    try {
      const result = await verifyMfa(mfaSessionToken, normalizedCode, returnTo);

      if (result.redirect_url) {
        window.location.href = result.redirect_url;
      } else {
        router.push("/workspace/dashboard");
      }
    } catch (err) {
      setLoadingAction(null);
      submittingMfaRef.current = false;
      const status = err instanceof ApiError ? err.status : undefined;
      // #3162: a 401 means the server already ended the step (the code was
      // refused, or the step expired): every later code would be refused too.
      // A 5xx may come after the step was taken (the session write failed),
      // as on the passkey path. A 429 consumed nothing, so the step stays.
      // #3391: an account that may not use this host is refused for every
      // later code too. The step may be used up or left to expire: a new
      // sign-in starts at the password form either way.
      if (err instanceof ApiError && err.error === PROFILE_REFUSED_ERROR_CODE) {
        backToPasswordForm();
        setError(t("profileNotAllowed"));
      } else if (status === 401) {
        backToPasswordForm();
        setError(t("mfaCodeRejected"));
      } else if (status !== undefined && status >= 500) {
        backToPasswordForm();
        setError(t("mfaPasskeyIncomplete"));
      } else {
        setError(
          t(status === 429 ? "mfaTooManyAttempts" : "invalidCredentials"),
        );
      }
    }
  };

  const passkeyStepMessage: Record<MfaPasskeyFailure, string> = {
    cancelled: t("mfaPasskeyCancelled"),
    unavailable: t("mfaPasskeyUnavailable"),
    expired: t("mfaStepExpired"),
    rejected: t("mfaPasskeyRejected"),
    rateLimited: t("mfaTooManyAttempts"),
    incomplete: t("mfaPasskeyIncomplete"),
  };

  // Started only from the button: a passkey prompt the person did not ask
  // for would be dismissed, and a dismissal is not a failed check.
  const submitPasskeyStep = async () => {
    if (submittingMfaRef.current) return;
    submittingMfaRef.current = true;
    setLoadingAction("mfaPasskey");
    setError(null);

    try {
      const target = await verifyMfaWithPasskey(mfaSessionToken, returnTo);
      if (target) {
        window.location.href = target;
      } else {
        router.push("/workspace/dashboard");
      }
    } catch (err) {
      const reason: MfaPasskeyFailure =
        err instanceof MfaPasskeyError ? err.reason : "unavailable";
      setLoadingAction(null);
      submittingMfaRef.current = false;
      if (mfaPasskeyStepEnded(reason)) backToPasswordForm();
      setError(passkeyStepMessage[reason]);
    }
  };

  const offersTotp = mfaMethods.includes("totp");
  const offersPasskey = mfaMethods.includes("passkey");
  // Read only once the step is shown, which never happens on the server
  // render, so the markup cannot differ at hydration.
  const webAuthnSupported =
    mfaRequired && typeof PublicKeyCredential !== "undefined";

  const handleMfaVerify = (e: React.FormEvent) => {
    e.preventDefault();
    if (!codeComplete || loadingAction !== null) {
      return;
    }
    void submitMfa();
  };

  // #1655: the invite travels as the /join/<token> path segment, return_to as
  // its own parameter — the sanitized value only, and only when there is one.
  // /join validates it again. Nothing reads a token out of return_to.
  const handleInviteSubmit = (e: React.FormEvent) => {
    e.preventDefault();
    const token = parseBetaInviteInput(inviteInput);
    if (!token) {
      setInviteInputInvalid(true);
      return;
    }
    const query = returnTo ? `?return_to=${encodeURIComponent(returnTo)}` : "";
    router.push(`/join/${token}${query}`);
  };

  // #2761: the opt-in answer, sent only when the checkbox was on screen (the
  // OAuth area shows it while the password form is hidden). Otherwise nothing
  // is sent and the request is exactly what it was before.
  const announcementAnswer =
    announcementVersion !== undefined && !showPasswordLogin
      ? { value: announcementOptIn, version: announcementVersion }
      : undefined;

  const handleGoogleLogin = async () => {
    setLoadingAction("google");
    setError(null);
    if (returnTo) {
      window.location.href = buildOAuthRedirect("google", returnTo, {
        acceptedTerms: termsVersion,
        announcementEmails: announcementAnswer,
      });
      return;
    }
    try {
      // #1665: the argument only when there is a version, so a deployment
      // without TERMS_VERSION makes exactly the call it made before.
      const authUrl = await (announcementAnswer
        ? getAuthUrl(termsVersion, announcementAnswer)
        : termsVersion
          ? getAuthUrl(termsVersion)
          : getAuthUrl());
      window.location.href = authUrl;
    } catch (err) {
      setLoadingAction(null);
      setError(err instanceof Error ? err.message : t("failedToLogin"));
    }
  };

  const handleGitHubLogin = async () => {
    setLoadingAction("github");
    setError(null);
    if (returnTo) {
      window.location.href = buildOAuthRedirect("github", returnTo, {
        acceptedTerms: termsVersion,
        announcementEmails: announcementAnswer,
      });
      return;
    }
    try {
      const authUrl = await (announcementAnswer
        ? getGitHubAuthUrl(termsVersion, announcementAnswer)
        : termsVersion
          ? getGitHubAuthUrl(termsVersion)
          : getGitHubAuthUrl());
      window.location.href = authUrl;
    } catch (err) {
      setLoadingAction(null);
      setError(err instanceof Error ? err.message : t("failedToLogin"));
    }
  };

  const hasOAuth =
    authConfig?.google_oauth_enabled || authConfig?.github_oauth_enabled;

  if (isMockAuth) {
    return (
      <div className="flex min-h-screen items-center justify-center bg-white">
        <div className="text-center">
          <div className="relative mx-auto mb-4">
            <div className="h-16 w-16 animate-spin rounded-full border-4 border-[#e6f0ec] border-t-kagura-accent" />
          </div>
          <p className="text-lg font-semibold text-gray-700">
            {t("mockAuthEnabled")}
          </p>
          <p className="text-sm text-gray-500 mt-2">
            {t("redirectingToDashboard")}
          </p>
        </div>
      </div>
    );
  }

  // #1594: nothing but the neutral placeholder until the session check settles
  // (or times out), and from then on while a forward is in flight — a
  // signed-in visitor never sees the form.
  if (
    !skipForward &&
    (shouldForward || (authLoading && !sessionCheckTimedOut))
  ) {
    return <SessionCheckPlaceholder />;
  }

  return (
    <div className="surface-light relative flex min-h-screen items-start justify-center overflow-hidden bg-white pt-[16vh]">
      {/* Background */}
      <div className="absolute inset-0 -z-10 bg-[linear-gradient(to_right,#8080800a_1px,transparent_1px),linear-gradient(to_bottom,#8080800a_1px,transparent_1px)] bg-[size:14px_24px]" />
      <div className="absolute inset-0 -z-10 bg-gradient-to-b from-white via-gray-50/50 to-white" />
      <div className="pointer-events-none absolute -left-1/4 -top-1/4 h-96 w-96 rounded-full bg-[#00664b]/10 blur-3xl" />
      <div className="pointer-events-none absolute -right-1/4 -bottom-1/4 h-96 w-96 rounded-full bg-[#faa916]/10 blur-3xl" />

      <div className="absolute top-4 right-4 z-10">
        <LanguageSelector
          className="!bg-white/90 backdrop-blur-sm border border-gray-300 shadow-sm hover:!bg-white !text-gray-700 hover:!text-gray-900"
          showLabel
        />
      </div>

      <div className="relative w-full max-w-md px-4">
        <div className="mb-8 flex justify-center">
          <KaguraLogo className="h-20 w-auto" variant="image" />
        </div>

        <Card className="overflow-hidden border-gray-200 bg-white/80 shadow-2xl backdrop-blur-xl">
          <CardContent className="p-8">
            {/* Badge */}
            <div className="mb-6 flex justify-center">
              <div className="inline-flex items-center gap-2 rounded-full bg-[#e6f0ec] px-4 py-1.5 text-sm font-semibold text-kagura-tokiwa">
                <Sparkles className="h-4 w-4" />
                <span>{t("welcomeToKagura")}</span>
              </div>
            </div>

            {/* Title */}
            <div className="mb-8 text-center">
              <h1 className="mb-2 text-3xl font-bold text-gray-900">
                {mfaRequired ? t("mfaRequired") : t("signInToAccount")}
              </h1>
              <p className="text-gray-600">
                {mfaRequired
                  ? offersTotp
                    ? t("enterTotpCode")
                    : t("mfaConfirmWithPasskey")
                  : t("accessPlatform")}
              </p>
            </div>

            {/* #3310: a live region from the start, so a code entered below is
                announced when the line appears */}
            {referralsEnabled && !mfaRequired && (
              <div role="status">
                {referralKept && (
                  <p className="mb-6 flex items-start gap-2 rounded-lg bg-[#e6f0ec] px-4 py-3 text-sm text-[#174f40]">
                    <Gift
                      className="mt-0.5 h-4 w-4 shrink-0"
                      aria-hidden="true"
                    />
                    {tReferral("login.notice")}
                  </p>
                )}
              </div>
            )}

            {/* Cancellation notice (Issue #727) and the email_in_use link
                hint (#517, #2786) — neutral, not an error */}
            {shownNotice && (
              <Alert className="mb-6 border-blue-200 bg-blue-50 text-blue-800">
                <Info className="h-4 w-4" />
                <AlertDescription>{shownNotice}</AlertDescription>
              </Alert>
            )}

            {/* Error — auth card is always-light (#1029), so pin the light red
                ramp; the theme-adaptive default would render faint red-300 text
                on the white card in dark mode. */}
            <ErrorBanner error={error} lightSurface />

            {mfaRequired ? (
              /* MFA step (#3162: a code, a passkey, or both) */
              <div className="space-y-4">
                {offersTotp && (
                  <form onSubmit={handleMfaVerify} className="space-y-4">
                    <div className="space-y-2">
                      <Label htmlFor="totpCode" className="text-gray-700">
                        {t("totpCode")}
                      </Label>
                      <MfaCodeInput
                        id="totpCode"
                        allowRecovery
                        value={totpCode}
                        onChange={(e) => setTotpCode(e.target.value)}
                        onKeyDown={(e) => {
                          // Implicit form submit can be suppressed when the submit
                          // button is disabled at the keypress moment; handle Enter
                          // explicitly once the TOTP code is complete.
                          if (
                            e.key === "Enter" &&
                            !e.nativeEvent.isComposing && e.nativeEvent.keyCode !== 229 &&
                            codeComplete &&
                            loadingAction === null
                          ) {
                            e.preventDefault();
                            void submitMfa();
                          }
                        }}
                        placeholder="000000"
                        className="bg-white text-gray-900 text-center text-2xl tracking-widest"
                        autoFocus
                      />
                    </div>
                    <Button
                      type="submit"
                      disabled={loadingAction !== null || !codeComplete}
                      className="h-12 w-full rounded-full text-base font-semibold"
                    >
                      {loadingAction === "mfa" ? t("verifying") : t("verify")}
                    </Button>
                  </form>
                )}
                {offersPasskey && webAuthnSupported && (
                  <>
                    {offersTotp && (
                      <p className="text-center text-sm text-gray-500">
                        {t("mfaOr")}
                      </p>
                    )}
                    <Button
                      type="button"
                      variant="outline"
                      className="h-12 w-full rounded-full border-[#9abcb1] bg-[#e6f0ec] text-base font-semibold text-[#174f40] shadow-none hover:bg-[#d5e7df] hover:text-[#123e32] focus-visible:ring-kagura-tokiwa disabled:opacity-70"
                      disabled={loadingAction !== null}
                      onClick={() => void submitPasskeyStep()}
                    >
                      <KeyRound aria-hidden="true" />
                      {loadingAction === "mfaPasskey"
                        ? t("mfaWaitingForPasskey")
                        : t("mfaUsePasskey")}
                    </Button>
                  </>
                )}
                {offersPasskey && !webAuthnSupported && !offersTotp && (
                  <p role="status" className="text-sm text-gray-700">
                    {t("mfaPasskeyUnsupported")}{" "}
                    <Link
                      href="/password/forgot"
                      className="text-gray-600 underline hover:text-gray-900"
                    >
                      {t("forgotPassword")}
                    </Link>
                  </p>
                )}
                <p className="text-center text-sm">
                  <button
                    type="button"
                    className="text-gray-600 underline hover:text-gray-900 disabled:opacity-70"
                    disabled={loadingAction !== null}
                    onClick={() => {
                      backToPasswordForm();
                      setError(null);
                    }}
                  >
                    {t("mfaBackToSignIn")}
                  </button>
                </p>
              </div>
            ) : (
              <>
                {/* Password sign-in form (hidden by default when OAuth is on) */}
                {showPasswordLogin && authConfig?.password_login_enabled && (
                  <form onSubmit={handlePasswordLogin} className="space-y-4">
                    <div className="space-y-2">
                      <Label htmlFor="loginId" className="text-gray-700">
                        {t("loginId")}
                      </Label>
                      <Input
                        id="loginId"
                        type="text"
                        value={loginId}
                        onChange={(e) => setLoginId(e.target.value)}
                        autoFocus
                        autoComplete="username webauthn"
                        className="bg-white text-gray-900"
                      />
                    </div>
                    <div className="space-y-2">
                      <Label htmlFor="password" className="text-gray-700">
                        {t("password")}
                      </Label>
                      <Input
                        id="password"
                        type="password"
                        value={password}
                        onChange={(e) => setPassword(e.target.value)}
                        autoComplete="current-password"
                        className="bg-white text-gray-900"
                      />
                    </div>

                    {/* Terms */}
                    <div>
                      <TermsAgreement
                        checked={agreedToTerms}
                        onCheckedChange={setAgreedToTerms}
                      />
                    </div>

                    {turnstileSiteKey && (
                      <TurnstileWidget
                        ref={turnstileRef}
                        siteKey={turnstileSiteKey}
                        action="login"
                        onToken={setTurnstileToken}
                        theme="light"
                      />
                    )}

                    <Button
                      type="submit"
                      disabled={
                        loadingAction !== null ||
                        !agreedToTerms ||
                        systemInfoPending ||
                        !loginId ||
                        !password ||
                        (turnstileSiteKey !== null && !turnstileToken)
                      }
                      className="h-12 w-full rounded-full text-base font-semibold"
                    >
                      {loadingAction === "password"
                        ? t("signingIn")
                        : t("signIn")}
                    </Button>
                  </form>
                )}

                <PasskeyLogin
                  enabled={!systemInfoPending && agreedToTerms && loadingAction === null}
                  conditional={Boolean(showPasswordLogin)}
                  returnTo={returnTo ?? "/workspace/dashboard"}
                  terms={termsVersion}
                />

                {showPasswordLogin && authConfig?.password_login_enabled && (
                  <>
                    {/* #1678: self-service reset for accounts that sign in
                        with a verified email + password. */}
                    <p className="mt-3 text-center text-sm">
                      <Link
                        href="/password/forgot"
                        className="text-gray-600 underline hover:text-gray-900"
                      >
                        {t("forgotPassword")}
                      </Link>
                    </p>

                    {/* Divider between admin form and OAuth */}
                    {hasOAuth && (
                      <div className="my-6 flex items-center gap-3">
                        <div className="h-px flex-1 bg-gray-200" />
                        <span className="text-sm text-gray-500">
                          {t("orContinueWith")}
                        </span>
                        <div className="h-px flex-1 bg-gray-200" />
                      </div>
                    )}
                  </>
                )}

                {/* Google */}
                {authConfig?.google_oauth_enabled && (
                  <Button
                    onClick={handleGoogleLogin}
                    disabled={
                      loadingAction !== null ||
                      !agreedToTerms ||
                      systemInfoPending
                    }
                    size="lg"
                    variant={showPasswordLogin ? "outline" : "default"}
                    className={`group relative h-14 w-full overflow-hidden text-base font-semibold transition-all hover:scale-[1.02] disabled:opacity-50 disabled:hover:scale-100 ${
                      !showPasswordLogin
                        ? "rounded-full shadow-md"
                        : "shadow-md hover:shadow-lg"
                    }`}
                  >
                    {loadingAction === "google" ? (
                      <span className="flex items-center justify-center gap-2">
                        <div className="h-5 w-5 animate-spin rounded-full border-2 border-current border-t-transparent" />
                        {t("redirectingToGoogle")}
                      </span>
                    ) : (
                      <span className="flex items-center justify-center gap-2">
                        <svg className="h-5 w-5" viewBox="0 0 24 24">
                          <path
                            fill="#4285F4"
                            d="M22.56 12.25c0-.78-.07-1.53-.2-2.25H12v4.26h5.92c-.26 1.37-1.04 2.53-2.21 3.31v2.77h3.57c2.08-1.92 3.28-4.74 3.28-8.09z"
                          />
                          <path
                            fill="#34A853"
                            d="M12 23c2.97 0 5.46-.98 7.28-2.66l-3.57-2.77c-.98.66-2.23 1.06-3.71 1.06-2.86 0-5.29-1.93-6.16-4.53H2.18v2.84C3.99 20.53 7.7 23 12 23z"
                          />
                          <path
                            fill="#FBBC05"
                            d="M5.84 14.09c-.22-.66-.35-1.36-.35-2.09s.13-1.43.35-2.09V7.07H2.18C1.43 8.55 1 10.22 1 12s.43 3.45 1.18 4.93l2.85-2.22.81-.62z"
                          />
                          <path
                            fill="#EA4335"
                            d="M12 5.38c1.62 0 3.06.56 4.21 1.64l3.15-3.15C17.45 2.09 14.97 1 12 1 7.7 1 3.99 3.47 2.18 7.07l3.66 2.84c.87-2.6 3.3-4.53 6.16-4.53z"
                          />
                        </svg>
                        {t("continueWithGoogle")}
                        <ArrowRight className="ml-1 h-5 w-5 transition-transform group-hover:translate-x-1" />
                      </span>
                    )}
                  </Button>
                )}

                {/* GitHub */}
                {authConfig?.github_oauth_enabled && (
                  <>
                    {authConfig.google_oauth_enabled && !showPasswordLogin && (
                      <div className="relative my-2">
                        <div className="absolute inset-0 flex items-center">
                          <span className="w-full border-t border-gray-300" />
                        </div>
                        <div className="relative flex justify-center text-xs uppercase">
                          <span className="bg-white px-2 text-gray-500">
                            or
                          </span>
                        </div>
                      </div>
                    )}
                    <Button
                      onClick={handleGitHubLogin}
                      disabled={
                        loadingAction !== null ||
                        !agreedToTerms ||
                        systemInfoPending
                      }
                      size="lg"
                      variant="outline"
                      className="group relative mt-2 h-14 w-full overflow-hidden text-base font-semibold shadow-md transition-all hover:scale-[1.02] hover:shadow-lg disabled:opacity-50 disabled:hover:scale-100"
                    >
                      {loadingAction === "github" ? (
                        <span className="flex items-center justify-center gap-2">
                          <div className="h-5 w-5 animate-spin rounded-full border-2 border-gray-400 border-t-transparent" />
                          {t("redirecting", { default: "Redirecting..." })}
                        </span>
                      ) : (
                        <span className="flex items-center justify-center gap-2">
                          <svg
                            className="h-5 w-5"
                            viewBox="0 0 24 24"
                            fill="currentColor"
                          >
                            <path d="M12 0C5.37 0 0 5.37 0 12c0 5.31 3.435 9.795 8.205 11.385.6.105.825-.255.825-.57 0-.285-.015-1.23-.015-2.235-3.015.555-3.795-.735-4.035-1.41-.135-.345-.72-1.41-1.23-1.695-.42-.225-1.02-.78-.015-.795.945-.015 1.62.87 1.845 1.23 1.08 1.815 2.805 1.305 3.495.99.105-.78.42-1.305.765-1.605-2.67-.3-5.46-1.335-5.46-5.925 0-1.305.465-2.385 1.23-3.225-.12-.3-.54-1.53.12-3.18 0 0 1.005-.315 3.3 1.23.96-.27 1.98-.405 3-.405s2.04.135 3 .405c2.295-1.56 3.3-1.23 3.3-1.23.66 1.65.24 2.88.12 3.18.765.84 1.23 1.905 1.23 3.225 0 4.605-2.805 5.625-5.475 5.925.435.375.81 1.095.81 2.22 0 1.605-.015 2.895-.015 3.3 0 .315.225.69.825.57A12.02 12.02 0 0024 12c0-6.63-5.37-12-12-12z" />
                          </svg>
                          {t("continueWithGitHub", {
                            default: "Continue with GitHub",
                          })}
                          <ArrowRight className="ml-1 h-5 w-5 transition-transform group-hover:translate-x-1" />
                        </span>
                      )}
                    </Button>
                  </>
                )}

                {/* Terms (shown here when admin form is hidden) */}
                {!showPasswordLogin && (
                  <div className="mt-6">
                    <TermsAgreement
                      checked={agreedToTerms}
                      onCheckedChange={setAgreedToTerms}
                    />
                    {announcementVersion !== undefined && (
                      <div className="mt-3">
                        <AnnouncementEmailsOptIn
                          checked={announcementOptIn}
                          onCheckedChange={setAnnouncementOptIn}
                          testId="login-announcement-optin"
                        />
                      </div>
                    )}
                  </div>
                )}

                {/* #1655: invite holders go through /join/<token> */}
                {features?.beta_invites === true && (
                  <div className="mt-6 border-t border-gray-200 pt-4">
                    {!inviteEntryOpen ? (
                      <button
                        type="button"
                        onClick={() => setInviteEntryOpen(true)}
                        className="inline-flex items-center gap-2 text-sm font-medium text-kagura-link hover:underline"
                      >
                        <MailPlus className="h-4 w-4" />
                        {t("inviteEntry.toggle")}
                      </button>
                    ) : (
                      <form
                        onSubmit={handleInviteSubmit}
                        className="space-y-2"
                        noValidate
                      >
                        <Label htmlFor="inviteLink" className="text-gray-700">
                          {t("inviteEntry.label")}
                        </Label>
                        <div className="flex gap-2">
                          <Input
                            id="inviteLink"
                            type="text"
                            value={inviteInput}
                            onChange={(e) => {
                              setInviteInput(e.target.value);
                              setInviteInputInvalid(false);
                            }}
                            placeholder={t("inviteEntry.placeholder")}
                            autoComplete="off"
                            spellCheck={false}
                            autoFocus
                            aria-invalid={inviteInputInvalid}
                            aria-describedby={
                              inviteInputInvalid ? "inviteLinkError" : undefined
                            }
                            className="bg-white text-gray-900"
                          />
                          <Button
                            type="submit"
                            variant="outline"
                            className="shrink-0"
                          >
                            {t("inviteEntry.submit")}
                          </Button>
                        </div>
                        {inviteInputInvalid && (
                          <p
                            id="inviteLinkError"
                            role="alert"
                            className="text-sm text-red-700"
                          >
                            {t("inviteEntry.invalid")}
                          </p>
                        )}
                      </form>
                    )}
                  </div>
                )}

                {/* #3310: beside the invite entry, in the same form */}
                {referralsEnabled && (
                  <div className="mt-4 border-t border-gray-200 pt-4">
                    <ReferralLoginEntry
                      onKept={(introduced) => {
                        if (introduced) {
                          referralKeptUnchecked.current = authLoading;
                        }
                        setReferralKept(true);
                      }}
                    />
                  </div>
                )}

                {/* #1734: open registration also takes an email address. */}
                {features?.email_signup === true &&
                  features?.open_registration === true && (
                    <div className="mt-4 border-t border-gray-200 pt-4">
                      {!emailSignupOpen ? (
                        <button
                          type="button"
                          onClick={() => setEmailSignupOpen(true)}
                          className="inline-flex items-center gap-2 text-sm font-medium text-kagura-link hover:underline"
                        >
                          <UserPlus className="h-4 w-4" />
                          {t("signUpWithEmail")}
                        </button>
                      ) : (
                        // The toggle unmounts on click: the form takes focus.
                        <EmailSignupForm
                          defaultOpen
                          autoFocus
                          returnTo={returnTo}
                        />
                      )}
                    </div>
                  )}
              </>
            )}

            {/* Features */}
            {!mfaRequired && (
              <div className="mt-8 space-y-3">
                {[
                  { icon: Shield, text: t("secureOAuth") },
                  { icon: Zap, text: t("instantAccess") },
                  { icon: Sparkles, text: t("freeForever") },
                ].map((feature) => {
                  const Icon = feature.icon;
                  return (
                    <div
                      key={feature.text}
                      className="flex items-center gap-3 text-sm text-gray-700"
                    >
                      <div className="flex-shrink-0 rounded-lg bg-[#e6f0ec] p-2 text-kagura-tokiwa">
                        <Icon className="h-4 w-4" />
                      </div>
                      <span>{feature.text}</span>
                    </div>
                  );
                })}
              </div>
            )}
          </CardContent>
        </Card>

        <div className="mt-6 flex items-center justify-between">
          <a
            href="https://www.kagura-ai.com"
            className="text-sm font-medium text-gray-500 transition-colors hover:text-kagura-link"
          >
            {t("backToHome")}
          </a>
          {authConfig &&
            (() => {
              const hasOAuth =
                authConfig.google_oauth_enabled ||
                authConfig.github_oauth_enabled;
              // #3162: no toggle while password sign-in is switched off.
              if (
                !hasOAuth ||
                showPasswordLogin ||
                !authConfig.password_login_enabled
              )
                return null;
              return (
                <button
                  onClick={() => setShowPasswordLogin(true)}
                  className="inline-flex items-center gap-2 rounded-lg border border-gray-200 bg-white/60 px-4 py-2 text-sm font-medium text-gray-600 backdrop-blur-sm transition-colors hover:bg-white hover:text-kagura-link"
                >
                  <KeyRound className="h-4 w-4" />
                  {t("passwordLogin")}
                </button>
              );
            })()}
        </div>
      </div>
    </div>
  );
}

/**
 * #1594: the neutral full-page placeholder. Used twice — as the Suspense
 * fallback (what a full page load paints first: the page is prerendered and
 * useSearchParams() suspends until hydration) and by LoginContent while the
 * session check is pending or a forward is in flight. One component, so both
 * announce themselves (`role="status"` + translated label) and swapping one
 * for the other is not a visual step.
 *
 * Fixed-light colours like the rest of /login, which is why this is not the
 * theme-aware SpinnerLoading. Deliberately no h1 / form / main: the e2e
 * `gotoAndWaitStable` helper waits on those landmarks and must keep waiting
 * for the real form, not settle on this.
 */
function SessionCheckPlaceholder() {
  const t = useTranslations("login");
  return (
    <div
      role="status"
      className="flex min-h-screen items-center justify-center bg-white"
    >
      <div className="relative">
        <div className="h-16 w-16 animate-spin rounded-full border-4 border-[#e6f0ec] border-t-kagura-accent" />
        <div className="absolute inset-0 h-16 w-16 animate-ping rounded-full border-4 border-kagura-accent opacity-20" />
      </div>
      <span className="sr-only">{t("checkingSession")}</span>
    </div>
  );
}

export default function LoginPage() {
  return (
    <Suspense fallback={<SessionCheckPlaceholder />}>
      <LoginContent />
    </Suspense>
  );
}
