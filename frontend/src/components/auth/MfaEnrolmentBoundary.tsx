"use client";

/**
 * The second-step set-up page of `REQUIRE_MFA_FOR_PASSWORD` (#3162).
 *
 * While `/auth/me` says `mfa_enrolment_required`, this renders the set-up
 * page instead of the page (which does not mount), so nothing behind it
 * sends a request the server would refuse anyway. It wraps every page under
 * `AuthProvider`, so it also runs before the terms step and covers `/login`,
 * `/device`, `/invite` and `/join`. The pages that act on an emailed link and
 * need no session (`MFA_GATE_EXEMPT_PATHS`) are never held: a person asking
 * for a password reset from here must be able to finish it in this browser.
 *
 * Once shown it latches until Continue, which is enabled when a re-read user
 * no longer has the flag; the page then mounts with its original URL. The
 * explicit exits, Sign out and Sign in again, release it once they finish:
 * by then the user is gone and `/login` was pushed, so the form renders
 * (a sign-out that kept the account reloads the document instead). The
 * cards are rendered inside a nested provider whose user is the last one
 * seen: if the server then asks this session to sign in again (its upgrade
 * after the set-up could not be written), the live user turns null and
 * `MfaSettings` must not unmount with the one-time recovery codes. The page
 * then says the step is set up and offers to sign in again.
 */
import {
  useCallback,
  useEffect,
  useRef,
  useState,
  type FormEvent,
  type ReactNode,
} from "react";
import { usePathname } from "next/navigation";
import { useTranslations } from "next-intl";
import { toast } from "sonner";

import {
  AuthContext,
  HELD_ACCOUNT_SIGNED_OUT_KEY,
  useAuth,
  type AuthContextType,
} from "@/contexts/AuthContext";
import { useAccountSwitcher } from "@/hooks/useAccountSwitcher";
import { ApiError } from "@/lib/api/base";
import { removePassword, type User } from "@/lib/auth/auth";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { useToast } from "@/hooks/use-toast";
import { MfaSettings } from "./MfaSettings";
import PasskeySettings from "./PasskeySettings";

/** Pages that act on an emailed link and need no session: never held. */
export const MFA_GATE_EXEMPT_PATHS: readonly string[] = [
  "/password/forgot",
  "/password/reset",
  "/password/setup",
  "/email/unsubscribe",
  "/link/confirm",
  "/signup/verify",
  "/signup-blocked",
];

export function MfaEnrolmentBoundary({ children }: { children: ReactNode }) {
  const auth = useAuth();
  const t = useTranslations("mfaGate");
  const pathname = usePathname();
  const required = Boolean(auth.user?.mfa_enrolment_required);
  const [latched, setLatched] = useState(false);
  const [lastUser, setLastUser] = useState<User | null>(null);
  const exempt = pathname !== null && MFA_GATE_EXEMPT_PATHS.includes(pathname);
  const shown = !exempt && (latched || required);

  // Adjusted while rendering (React's "state from props" pattern), so the
  // page is held from the very render the flag first appears in.
  if (auth.user && auth.user !== lastUser) setLastUser(auth.user);
  if (required && !latched) setLatched(true);

  // While the page is shown, a "sign in again" answer must not leave it: the
  // recovery codes may be on screen.
  const holdRef = useRef(auth.holdSignInAgain);
  useEffect(() => {
    holdRef.current = auth.holdSignInAgain;
  });
  useEffect(() => {
    if (!shown) return;
    return holdRef.current();
  }, [shown]);

  // After the previous account of this browser session had to sign in again
  // and was signed out of it, the page reloaded as another account.
  useEffect(() => {
    try {
      if (window.sessionStorage.getItem(HELD_ACCOUNT_SIGNED_OUT_KEY)) {
        window.sessionStorage.removeItem(HELD_ACCOUNT_SIGNED_OUT_KEY);
        toast.info(t("heldAccountSignedOut"));
      }
    } catch {
      // Storage unavailable: no notice.
    }
  }, [t]);

  if (!shown) return <>{children}</>;
  return (
    <EnrolmentGate
      lastUser={auth.user ?? lastUser}
      onContinue={() => setLatched(false)}
      onLeave={() => setLatched(false)}
    />
  );
}

function EnrolmentGate({
  lastUser,
  onContinue,
  onLeave,
}: {
  lastUser: User | null;
  onContinue: () => void;
  /** Called once Sign out or Sign in again has finished. */
  onLeave: () => void;
}) {
  const t = useTranslations("mfaGate");
  const auth = useAuth();
  const { accounts, refresh, switchTo, switchingTo } = useAccountSwitcher();
  const live = auth.user;
  const cleared = live !== null && !live.mfa_enrolment_required;
  const nested: AuthContextType = {
    ...auth,
    user: live ?? lastUser,
    isAuthenticated: (live ?? lastUser) !== null,
  };
  const others = accounts.length > 1;
  const [leaving, setLeaving] = useState(false);

  // An explicit exit: one at a time, and the latch is released only after it
  // finished (the recovery codes stay on screen until then).
  async function leave(exit: () => Promise<void>) {
    if (leaving) return;
    setLeaving(true);
    try {
      await exit();
    } finally {
      setLeaving(false);
      onLeave();
    }
  }

  useEffect(() => {
    void refresh();
  }, [refresh]);

  // A passkey registered here is reported by the card; re-read the user so
  // the flag clears (the card only updates its own list).
  const refetchRef = useRef(auth.refetchUser);
  useEffect(() => {
    refetchRef.current = auth.refetchUser;
  });
  const hadPasskey = useRef(false);
  const onPasskeyAvailability = useCallback((has: boolean) => {
    if (has && !hadPasskey.current) void refetchRef.current();
    hadPasskey.current = has;
  }, []);

  return (
    <main className="mx-auto flex min-h-screen max-w-2xl flex-col gap-4 p-6">
      <h1 className="text-2xl font-semibold">{t("title")}</h1>
      {live === null ? (
        <Card>
          <CardContent className="space-y-3 pt-6">
            <p role="status">{t("setUpSignInAgain")}</p>
            <Button
              disabled={leaving}
              onClick={() => void leave(auth.signInAgain)}
            >
              {t("signInAgain")}
            </Button>
          </CardContent>
        </Card>
      ) : (
        <p>{t("explanation")}</p>
      )}
      <AuthContext.Provider value={nested}>
        <MfaSettings />
        <PasskeySettings onAvailabilityChange={onPasskeyAvailability} />
        {live !== null &&
          (live.mfa_password_removal_allowed ? (
            <RemovePasswordForm onRemoved={() => void auth.refetchUser()} />
          ) : (
            <p className="text-sm text-muted-foreground">{t("providerHint")}</p>
          ))}
      </AuthContext.Provider>
      {others && (
        <Card>
          <CardHeader>
            <CardTitle>{t("switchTitle")}</CardTitle>
          </CardHeader>
          <CardContent className="flex flex-col gap-2">
            {accounts
              .filter((account) => !account.is_active)
              .map((account) => (
                <Button
                  key={account.user_id}
                  variant="outline"
                  disabled={switchingTo !== null}
                  onClick={() => void switchTo(account.user_id)}
                >
                  {t("switchTo", {
                    account: account.name || account.email || account.user_id,
                  })}
                </Button>
              ))}
          </CardContent>
        </Card>
      )}
      <div className="flex flex-wrap items-center gap-3">
        <Button disabled={!cleared} onClick={onContinue}>
          {t("continue")}
        </Button>
        {/* Always this account only: the account list may be empty (loading
            or failed), and the backend ends the session with the last one. */}
        <Button
          variant="outline"
          disabled={leaving}
          onClick={() => void leave(() => auth.logout("current"))}
        >
          {t("signOut")}
        </Button>
      </div>
      {!cleared && live !== null && (
        <p className="text-sm text-muted-foreground">{t("continueHint")}</p>
      )}
    </main>
  );
}

function RemovePasswordForm({ onRemoved }: { onRemoved: () => void }) {
  const t = useTranslations("mfaGate");
  const tCommon = useTranslations("common");
  const { toast: showToast } = useToast();
  const [password, setPassword] = useState("");
  const [busy, setBusy] = useState(false);

  async function submit(event: FormEvent) {
    event.preventDefault();
    if (busy) return;
    setBusy(true);
    try {
      await removePassword(password);
      setPassword("");
      onRemoved();
    } catch (e) {
      showToast({
        title: tCommon("error"),
        description:
          e instanceof ApiError && e.status === 403
            ? t("removePasswordWrong")
            : t("removePasswordError"),
        variant: "destructive",
      });
    } finally {
      setBusy(false);
    }
  }

  return (
    <Card>
      <CardHeader>
        <CardTitle>{t("removePasswordTitle")}</CardTitle>
      </CardHeader>
      <CardContent>
        <form onSubmit={submit} className="space-y-3">
          <p className="text-sm">{t("removePasswordHint")}</p>
          <div>
            <Label htmlFor="mfa-gate-password">{t("currentPassword")}</Label>
            <Input
              id="mfa-gate-password"
              type="password"
              autoComplete="current-password"
              required
              value={password}
              onChange={(e) => setPassword(e.target.value)}
            />
          </div>
          <Button type="submit" variant="outline" disabled={busy || !password}>
            {t("removePassword")}
          </Button>
        </form>
      </CardContent>
    </Card>
  );
}
