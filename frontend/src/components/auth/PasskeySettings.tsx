"use client";

import { useEffect, useState } from "react";
import { useTranslations } from "next-intl";
import { startAddAccount } from "@/hooks/useAccountSwitcher";
import { useAuth } from "@/contexts/AuthContext";
import { hasPasswordSignIn } from "@/lib/auth/auth";
import { usePasswordSetup, type PasswordSetup } from "@/hooks/usePasswordSetup";
import { useConfiguredSignInProviders } from "@/hooks/useConfiguredSignInProviders";
import { usePasswordLoginOff } from "@/hooks/useSystemFeatures";
import { apiClient, ApiError } from "@/lib/api/base";
import {
  listPasskeys,
  managementProof,
  passkeyPath,
  registerPasskey,
  type Passkey,
} from "@/lib/auth/passkeys";
import { Card, CardHeader, CardTitle, CardContent } from "@/components/ui/card";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { ErrorBanner } from "@/components/common/ErrorBanner";
import { InlineSpinner } from "@/components/common/LoadingState";
import { useToast } from "@/hooks/use-toast";

type Operation = "add" | "remove" | "rename";

export default function PasskeySettings({
  onAvailabilityChange,
  passwordSetup,
  linkedProviders = null,
}: {
  onAvailabilityChange: (hasPasskey: boolean) => void;
  passwordSetup?: PasswordSetup;
  /**
   * The linked OAuth providers (`/me/account/providers`), when the page has
   * read them. `null` = unknown: a provider is then no way back in (#3162).
   */
  linkedProviders?: readonly string[] | null;
}) {
  const t = useTranslations("passkeys");
  const tPassword = useTranslations("passwordSettings");
  const tCommon = useTranslations("common");
  const { user, refetchUser } = useAuth();
  const { toast } = useToast();
  const [supported, setSupported] = useState(false);
  const [keys, setKeys] = useState<Passkey[]>([]);
  const [limit, setLimit] = useState<number | null>(null);
  const [ready, setReady] = useState(false);
  const [password, setPassword] = useState("");
  const [editing, setEditing] = useState<string | null>(null);
  const [name, setName] = useState("");
  const [busy, setBusy] = useState(false);
  const [loadFailed, setLoadFailed] = useState(false);
  const localSetup = usePasswordSetup(user?.id);
  const setup = passwordSetup ?? localSetup;
  const setupEmail = setup.state;
  // #3162: with password sign-in switched off no set-up link is offered; the
  // card says to add another passkey instead.
  const passwordLoginOff = usePasswordLoginOff();
  useEffect(() => {
    if (typeof PublicKeyCredential === "undefined" || !user?.id) return;
    setSupported(true);
    let current = true;
    setReady(false);
    setLoadFailed(false);
    setLimit(null);
    setPassword("");
    setKeys([]);
    listPasskeys()
      .then((data) => {
        if (current) {
          setKeys(data.keys);
          setLimit(data.limit);
          setReady(true);
        }
      })
      .catch(() => {
        if (current) setLoadFailed(true);
      });
    return () => {
      current = false;
    };
  }, [user?.id]);
  useEffect(() => {
    onAvailabilityChange(ready && keys.length > 0);
  }, [keys.length, ready, onAvailabilityChange]);
  const hasPassword = hasPasswordSignIn(user);
  const canSetUpByEmail = Boolean(
    !passwordLoginOff &&
      user?.email &&
      !user.email.toLowerCase().endsWith("@local"),
  );
  // #3162: with password sign-in off a password is no way back in, but a
  // linked provider configured here is; the password still proves the
  // removal, as the backend allows.
  const offWithPassword = passwordLoginOff && hasPassword && keys.length === 1;
  const configured = useConfiguredSignInProviders(
    offWithPassword && Boolean(linkedProviders?.length),
  );
  const hasUsableProvider = Boolean(
    linkedProviders &&
      configured &&
      linkedProviders.some((p) =>
        (configured as readonly string[]).includes(p),
      ),
  );
  const needsRemovalMethod =
    keys.length === 1 &&
    (!hasPassword || (passwordLoginOff && !hasUsableProvider));
  if (!supported) return null;
  function showError(description: string) {
    toast({ title: tCommon("error"), description, variant: "destructive" });
  }
  // #2699: the card shows its own copy, never the server's prose (English, for
  // API clients) or the browser's. What a 403 or 409 means depends on what was
  // being done and with which proof, which only this card knows.
  function errorText(e: unknown, operation: Operation): string {
    if (!(e instanceof ApiError)) {
      // WebAuthn rejects with a DOMException: a closed or timed-out prompt is
      // NotAllowedError; a device that already holds a key for this account
      // refuses to create another with InvalidStateError. Both checks: jsdom's
      // DOMException is not an Error.
      const name =
        e instanceof DOMException || e instanceof Error ? e.name : "";
      if (name === "NotAllowedError") return t("errors.cancelled");
      if (name === "InvalidStateError") return t("errors.alreadyRegistered");
      return t("error");
    }
    if (e.status === 429) return t("errors.tooManyAttempts");
    if (e.status === 404) return t("errors.changed");
    if (operation === "rename") return t("error");
    // An assertion that did not verify, an expired challenge, or a session
    // that has ended.
    if (e.status === 401) return t("errors.verifyFailed");
    if (e.status === 403) {
      if (password) return t("errors.wrongPassword");
      // Removal never accepts a recent sign-in; adding does.
      if (operation === "remove") return t("errors.removeProof");
      return t(hasPassword ? "errors.passwordRequired" : "errors.signInAgain");
    }
    if (e.status === 409) {
      // The other 409s (no other passkey, already registered, only sign-in
      // method) mean the list on screen is out of date.
      return e.details?.reason === "passkey_limit"
        ? t("errors.limitReached")
        : t("errors.changed");
    }
    return t("error");
  }
  async function change(operation: Operation, run: () => Promise<void>) {
    setBusy(true);
    try {
      await run();
      setEditing(null);
    } catch (e) {
      if (e instanceof ApiError && (e.status === 404 || e.status === 409)) {
        try {
          const data = await listPasskeys();
          setKeys(data.keys);
          setLimit(data.limit);
          setReady(true);
        } catch {
          // The action error is shown once, below. Stop further stale writes.
          setReady(false);
        }
        setEditing(null);
      }
      showError(errorText(e, operation));
    } finally {
      setPassword("");
      setBusy(false);
    }
  }
  // The same request as the Password section's button, sent from here so the
  // link does something visible (#2699).
  async function sendSetupEmail() {
    try {
      await setup.request();
    } catch (e) {
      const status = e instanceof ApiError ? e.status : 0;
      if (status === 409) {
        // A password was set elsewhere: refresh, and the card offers it. A
        // refresh that failed resolves without a user, so say so.
        if (!(await refetchUser())) showError(t("errors.changed"));
      } else {
        showError(
          status === 429
            ? tPassword("tooManyRequests")
            : tPassword("setupError"),
        );
      }
    }
  }
  return (
    <Card id="profile-passkeys">
      <CardHeader>
        <CardTitle>{t("title")}</CardTitle>
      </CardHeader>
      <CardContent className="space-y-4">
        <ErrorBanner error={loadFailed ? t("errors.load") : null} />

        {keys.map((key) => (
          <div key={key.id} className="space-y-2 border-b pb-3">
            <p className="font-medium">{key.name}</p>
            <p className="text-sm text-muted-foreground">
              {t("created", {
                date: new Date(key.created_at + "Z").toLocaleDateString(),
              })}{" "}
              ·{" "}
              {key.last_used_at
                ? t("used", {
                    date: new Date(key.last_used_at + "Z").toLocaleDateString(),
                  })
                : t("unused")}
            </p>
            {editing === key.id ? (
              <form
                className="flex gap-2"
                onSubmit={(e) => {
                  e.preventDefault();
                  void change("rename", async () => {
                    const updated = await apiClient.patch<Passkey>(
                      passkeyPath + "/" + key.id,
                      { name },
                    );
                    setKeys((items) =>
                      items.map((item) =>
                        item.id === updated.id ? updated : item,
                      ),
                    );
                  });
                }}
              >
                <Input
                  aria-label={t("name")}
                  value={name}
                  maxLength={100}
                  onChange={(e) => setName(e.target.value)}
                />
                <Button disabled={busy || !name.trim()}>{t("save")}</Button>
                <Button
                  variant="outline"
                  type="button"
                  onClick={() => setEditing(null)}
                >
                  {t("cancel")}
                </Button>
              </form>
            ) : (
              <div className="flex gap-2">
                <Button
                  variant="outline"
                  disabled={!ready || busy}
                  onClick={() => {
                    setEditing(key.id);
                    setName(key.name);
                  }}
                >
                  {t("rename")}
                </Button>
                <Button
                  variant="outline"
                  disabled={!ready || busy || needsRemovalMethod}
                  aria-describedby={
                    needsRemovalMethod ? "passkey-removal-help" : undefined
                  }
                  onClick={() =>
                    void change("remove", async () => {
                      const proof = await managementProof(
                        password,
                        keys.length > 1,
                        key.id,
                      );
                      await apiClient.delete(passkeyPath + "/" + key.id, {
                        body: JSON.stringify(proof),
                      });
                      setKeys((items) =>
                        items.filter((item) => item.id !== key.id),
                      );
                      // #3162: with a second step required here, the last
                      // one removed brings the set-up page up at once; the
                      // re-read user carries the flag.
                      if (user?.mfa_enforced) void refetchUser();
                    })
                  }
                >
                  {t("remove")}
                </Button>
              </div>
            )}
          </div>
        ))}
        {user?.mfa_enforced && !user.mfa_enabled && keys.length === 1 && (
          <p className="text-sm">{t("enforcedLastKey")}</p>
        )}
        {needsRemovalMethod ? (
          <p id="passkey-removal-help" className="text-sm">
            {t(canSetUpByEmail ? "onlyKeyRemoval" : "onlyKeyAddAnother")}
          </p>
        ) : (
          <p className="text-sm">{t("proof")}</p>
        )}
        {!hasPassword && keys.length <= 1 && (
          <div className="flex flex-wrap items-center gap-3">
            {keys.length === 0 && user?.auth_provider === "google" && (
              <Button
                variant="outline"
                onClick={() =>
                  startAddAccount("google", {
                    returnTo: "/profile",
                    linkProof: true,
                  })
                }
              >
                {t("confirmGoogle")}
              </Button>
            )}
            {canSetUpByEmail &&
              (setupEmail === "sent" ? (
                <div className="space-y-2">
                <p role="status" className="text-sm">
                  {tPassword("setupSent", { email: user?.email ?? "" })}
                </p>
                <Button variant="link" onClick={() => void sendSetupEmail()}>
                  {tPassword("replaceSetupLink")}
                </Button>
                </div>
              ) : (
                <Button
                  variant="link"
                  className="h-auto p-0 underline"
                  disabled={setupEmail === "sending"}
                  onClick={() => void sendSetupEmail()}
                >
                  {setupEmail === "sending" && <InlineSpinner />}
                  {setupEmail === "sending"
                    ? tPassword("setupSending")
                    : t("setupPassword")}
                </Button>
              ))}
          </div>
        )}
        {hasPassword && (
          <div>
            <Label htmlFor="passkey-password">{t("password")}</Label>
            <Input
              id="passkey-password"
              type="password"
              autoComplete="current-password"
              value={password}
              onChange={(e) => setPassword(e.target.value)}
            />
          </div>
        )}
        {ready && limit !== null && keys.length >= limit && (
          <p className="text-sm">{t("errors.limitReached")}</p>
        )}
        <Button
          disabled={!ready || busy || limit === null || keys.length >= limit}
          onClick={() =>
            void change("add", async () => {
              const added = await registerPasskey(
                await managementProof(password, keys.length > 0),
              );
              setKeys((items) => [...items, added]);
            })
          }
        >
          {t("add")}
        </Button>
      </CardContent>
    </Card>
  );
}
