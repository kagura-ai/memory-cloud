"use client";

/**
 * Manual referral code entry in the account settings (#3310), for a user who
 * signed up in another browser than the one that opened the link, more than 24
 * hours later, or before getting the code.
 *
 * The page mounts it only while `features.referrals` is on. It shows only
 * while the server says the user can still redeem, and hides itself after a
 * redeem and when the window closes. A failed read shows nothing: most
 * accounts have nothing to enter here.
 */

import { useCallback, useEffect, useId, useState } from "react";
import { useLocale, useTranslations } from "next-intl";
import { Gift } from "lucide-react";

import { Button } from "@/components/ui/button";
import {
  Card,
  CardContent,
  CardDescription,
  CardHeader,
  CardTitle,
} from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { InlineSpinner } from "@/components/common/LoadingState";
import { useAuth } from "@/contexts/AuthContext";
import { useWorkspace } from "@/contexts/WorkspaceContext";
import { useToast } from "@/hooks/use-toast";
import {
  getMyReferral,
  redeemReferral,
  type ReferralSummary,
} from "@/lib/api/referrals";
import {
  dropKeptReferralCode,
  parseReferralCodeInput,
} from "@/lib/auth/referralCode";
import { loadUsageCurrent } from "@/lib/usageCurrentStore";
import { formatDateTime } from "@/lib/utils/datetime";
import { useReferralRedeemMessages } from "./useReferralRedeemMessages";

// The longest delay setTimeout keeps (2^31 - 1 ms, about 24.8 days).
const MAX_TIMER_MS = 2_147_483_647;

export function ReferralCodeSettings({
  onVisibilityChange,
}: {
  /** Told whether the card shows, so the page can list it in its navigation. */
  onVisibilityChange: (visible: boolean) => void;
}) {
  const t = useTranslations("referrals");
  const locale = useLocale();
  const { user } = useAuth();
  const { currentWorkspaceId } = useWorkspace();
  const { toast } = useToast();
  const messages = useReferralRedeemMessages("here");
  const inputId = useId();
  const [summary, setSummary] = useState<ReferralSummary | null>(null);
  const [windowClosed, setWindowClosed] = useState(false);
  const [value, setValue] = useState("");
  const [invalid, setInvalid] = useState(false);
  const [saving, setSaving] = useState(false);

  const load = useCallback(
    () => getMyReferral().then(setSummary, () => {}),
    [],
  );
  useEffect(() => {
    void load();
  }, [load]);

  const endsAt = summary?.redeem_window_ends_at ?? null;
  useEffect(() => {
    if (!endsAt) return;
    const left = Date.parse(endsAt) - Date.now();
    // Already past here while the server says open: this clock is wrong.
    if (!(left > 0) || left > MAX_TIMER_MS) return;
    const timer = setTimeout(() => setWindowClosed(true), left);
    return () => clearTimeout(timer);
  }, [endsAt]);

  const visible = summary?.can_redeem === true && !windowClosed;
  useEffect(() => {
    onVisibilityChange(visible);
  }, [visible, onVisibilityChange]);

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    if (saving) return;
    const code = parseReferralCodeInput(value);
    if (!code) {
      setInvalid(true);
      return;
    }
    setSaving(true);
    try {
      toast(messages.success(await redeemReferral(code)));
      // One that waits for another automatic attempt would only be refused.
      dropKeptReferralCode();
      setSummary((prev) => prev && { ...prev, can_redeem: false });
      if (currentWorkspaceId) {
        // The memory limit on screen is out of date.
        loadUsageCurrent(currentWorkspaceId, { force: true }).catch(() => {});
      }
    } catch (error) {
      toast({ ...messages.refusal(error), variant: "destructive" });
      // Already redeemed or too late by now: the re-read hides the card.
      await load();
    } finally {
      setSaving(false);
    }
  };

  if (!visible) return null;

  const errorId = `${inputId}-error`;
  return (
    <Card data-testid="referral-code-settings">
      <CardHeader>
        <CardTitle className="flex items-center gap-2">
          <Gift className="h-5 w-5" />
          {t("settings.title")}
        </CardTitle>
        <CardDescription>{t("settings.description")}</CardDescription>
      </CardHeader>
      <CardContent className="max-w-xl">
        <form
          onSubmit={(e) => void handleSubmit(e)}
          className="space-y-2"
          noValidate
        >
          <Label htmlFor={inputId}>{t("settings.label")}</Label>
          <div className="flex gap-2">
            <Input
              id={inputId}
              value={value}
              onChange={(e) => {
                setValue(e.target.value);
                setInvalid(false);
              }}
              placeholder={t("settings.placeholder")}
              autoComplete="off"
              autoCapitalize="none"
              spellCheck={false}
              aria-invalid={invalid}
              aria-describedby={invalid ? errorId : undefined}
            />
            <Button type="submit" disabled={saving} className="shrink-0">
              {saving && <InlineSpinner className="mr-2" />}
              {t("settings.submit")}
            </Button>
          </div>
          {invalid && (
            <p
              id={errorId}
              role="alert"
              className="text-sm text-red-700 dark:text-red-400"
            >
              {t("login.invalid")}
            </p>
          )}
          {endsAt && (
            <p className="text-sm text-slate-500 dark:text-slate-400">
              {t("settings.until", {
                date: formatDateTime(endsAt, user?.timezone || "UTC", locale),
              })}
            </p>
          )}
        </form>
      </CardContent>
    </Card>
  );
}
