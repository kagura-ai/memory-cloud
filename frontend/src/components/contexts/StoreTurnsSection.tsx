/**
 * StoreTurnsSection (#3091)
 *
 * The context's `store_turns` setting: whether connected clients may send
 * whole conversation turns to it. Rendered in the Settings tab below the
 * protection section; the page owns the status (`GET .../store-turns`) so the
 * memory list and the search settings read the same answer.
 *
 * - Hidden while the deployment does not store turns and the setting is off.
 * - Turning on shows the notice and a consent checkbox, then sends
 *   the notice version the server gave as `ack`. This build ships a translated
 *   copy of version `STORE_TURNS_NOTICE_VERSION`; a server with another version
 *   has its own text shown instead.
 * - Version 2 of the notice (#3098) names the hold for turns the judge model
 *   has not judged yet when the deployment keeps them (`unjudged_hold_days`).
 * - Version 3 (#3104) says what is stored and kept exactly, links the privacy
 *   policy, and its checkbox is the user's consent. A 409
 *   `store_turns_notice_required` (the server's notice changed meanwhile)
 *   reads the status again and shows the new notice, unchecked.
 * - Turning off stays open to the person whose private context it is
 *   (`can_turn_off`), whatever their workspace role.
 * - The number of stored turns not judged yet, when above 0.
 * - Turning off asks once and deletes nothing.
 * - The retention period: 1 to 365 days, empty for the deployment default.
 *
 * The server decides every change again under its locks; `can_change` and
 * `disabled_reason` only say what it would answer now.
 */

"use client";

import { useEffect, useId, useState } from "react";
import { useFormatter, useTranslations } from "next-intl";
import { MessageSquareText } from "lucide-react";
import { Alert, AlertDescription } from "@/components/ui/alert";
import {
  AlertDialog,
  AlertDialogAction,
  AlertDialogCancel,
  AlertDialogContent,
  AlertDialogDescription,
  AlertDialogFooter,
  AlertDialogHeader,
  AlertDialogTitle,
} from "@/components/ui/alert-dialog";
import { Button } from "@/components/ui/button";
import {
  Card,
  CardContent,
  CardDescription,
  CardHeader,
  CardTitle,
} from "@/components/ui/card";
import { Checkbox } from "@/components/ui/checkbox";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Switch } from "@/components/ui/switch";
import { ErrorBanner } from "@/components/common/ErrorBanner";
import { InlineSpinner, LoadingState } from "@/components/common/LoadingState";
import { PRIVACY_URL } from "@/components/auth/TermsAgreement";
import { useToast } from "@/hooks/use-toast";
import { ApiError } from "@/lib/api/base";
import { getStoreTurns, updateStoreTurns } from "@/lib/api/contexts";
import type { StoreTurns, StoreTurnsUpdate } from "@/lib/types/context";

/** The notice version this build carries a translated copy of. */
export const STORE_TURNS_NOTICE_VERSION = "3";

const NOTICE_PARAGRAPHS = ["p1", "p2", "p3", "p4", "p5", "p6", "p7"] as const;
const NOTICE_REQUIRED = "store_turns_notice_required";

/** The server's notice changed since this page read it (#3104). */
function isNoticeRequired(err: unknown): boolean {
  if (!(err instanceof ApiError) || err.status !== 409) return false;
  return (err.details as { reason?: unknown } | undefined)?.reason === NOTICE_REQUIRED;
}

const RETENTION_MIN = 1;
const RETENTION_MAX = 365;

/** The field's value as days: `null` for empty (the default), `undefined` when invalid. */
function parseRetention(value: string): number | null | undefined {
  const trimmed = value.trim();
  if (trimmed === "") return null;
  if (!/^\d+$/.test(trimmed)) return undefined;
  const days = Number(trimmed);
  return days >= RETENTION_MIN && days <= RETENTION_MAX ? days : undefined;
}

/** Nothing to offer: the deployment does not store turns and the setting is off. */
export function storeTurnsSectionHidden(status: StoreTurns | null): boolean {
  return (
    status !== null && !status.enabled && status.disabled_reason === "deployment"
  );
}

interface StoreTurnsSectionProps {
  contextId: string;
  status: StoreTurns | null;
  loading: boolean;
  error: string | null;
  /** Called with the server's answer after every change. */
  onChanged: (status: StoreTurns) => void;
}

export function StoreTurnsSection({
  contextId,
  status,
  loading,
  error,
  onChanged,
}: StoreTurnsSectionProps) {
  const t = useTranslations("contexts.storeTurns");
  const tCommon = useTranslations("common");
  const format = useFormatter();
  const { toast } = useToast();
  const switchId = useId();
  const retentionId = useId();
  const retentionHelpId = useId();
  const ackId = useId();

  const [noticeOpen, setNoticeOpen] = useState(false);
  const [acknowledged, setAcknowledged] = useState(false);
  const [noticeError, setNoticeError] = useState<string | null>(null);
  const [noticeChanged, setNoticeChanged] = useState(false);
  const [turnOffOpen, setTurnOffOpen] = useState(false);
  const [saving, setSaving] = useState(false);
  const storedRetention = status?.turn_retention_days ?? null;
  const [retentionInput, setRetentionInput] = useState(
    storedRetention === null ? "" : String(storedRetention),
  );

  // Follow the stored value after a save or a reload.
  useEffect(() => {
    setRetentionInput(storedRetention === null ? "" : String(storedRetention));
  }, [storedRetention]);

  if (loading) {
    return (
      <Card>
        <CardHeader>
          <CardTitle>{t("title")}</CardTitle>
        </CardHeader>
        <CardContent>
          <LoadingState lines={3} />
        </CardContent>
      </Card>
    );
  }
  if (error) return <ErrorBanner error={error} />;
  if (!status || storeTurnsSectionHidden(status)) return null;

  const noPermission = status.disabled_reason === "permission";
  // #3104: turning off stays open to whoever the server says may withdraw
  // (an older backend without `can_turn_off`: the owner role, as before).
  const canTurnOff = status.can_turn_off ?? !noPermission;
  const switchDisabled =
    saving ||
    (status.enabled ? !canTurnOff : noPermission || !status.can_change);
  const disabledText =
    status.disabled_reason !== null &&
    (!status.enabled || (noPermission && !canTurnOff))
      ? t(`disabled.${status.disabled_reason}`)
      : null;
  const paused =
    status.enabled && !status.send && status.reason !== null && status.reason !== "off"
      ? status.reason
      : null;

  const parsedRetention = parseRetention(retentionInput);
  const retentionInvalid = parsedRetention === undefined;
  const retentionChanged = !retentionInvalid && parsedRetention !== storedRetention;

  const send = async (body: StoreTurnsUpdate): Promise<StoreTurns> => {
    setSaving(true);
    try {
      const next = await updateStoreTurns(contextId, body);
      onChanged(next);
      return next;
    } finally {
      setSaving(false);
    }
  };

  const failureToast = (err: unknown) =>
    toast({
      title: t("saveFailed"),
      description: err instanceof Error ? err.message : undefined,
      variant: "destructive",
      duration: 6000,
    });

  const handleSwitch = (checked: boolean) => {
    if (checked) {
      setAcknowledged(false);
      setNoticeError(null);
      setNoticeChanged(false);
      setNoticeOpen(true);
    } else {
      setTurnOffOpen(true);
    }
  };

  const confirmTurnOn = async () => {
    setNoticeError(null);
    try {
      const next = await send({ enabled: true, ack: status.notice_version });
      setNoticeOpen(false);
      toast({
        title: t("enabledToast"),
        description: next.also_changed.includes("user_facts_lane")
          ? t("alsoChangedLane")
          : undefined,
      });
    } catch (err: unknown) {
      if (isNoticeRequired(err)) {
        // The notice changed since this page read it: read the status again
        // and show the new notice, which has to be agreed to anew.
        try {
          onChanged(await getStoreTurns(contextId));
          setAcknowledged(false);
          setNoticeChanged(true);
        } catch (readErr: unknown) {
          setNoticeError(readErr instanceof Error ? readErr.message : t("saveFailed"));
        }
        return;
      }
      setNoticeError(err instanceof Error ? err.message : t("saveFailed"));
    }
  };

  const confirmTurnOff = async () => {
    setTurnOffOpen(false);
    try {
      await send({ enabled: false });
      toast({ title: t("disabledToast") });
    } catch (err: unknown) {
      failureToast(err);
    }
  };

  const saveRetention = async () => {
    if (retentionInvalid || !retentionChanged) return;
    try {
      await send({ turn_retention_days: parsedRetention });
      toast({ title: t("retentionSavedToast") });
    } catch (err: unknown) {
      failureToast(err);
    }
  };

  const noticeLines =
    status.notice_version === STORE_TURNS_NOTICE_VERSION
      ? NOTICE_PARAGRAPHS.map((p) =>
          p === "p5" && status.unjudged_hold_days > 0
            ? t("notice.p5Hold", {
                retentionDays: status.retention_days,
                holdDays: status.unjudged_hold_days,
                graceDays: status.tombstone_grace_days,
              })
            : t(`notice.${p}`, {
                retentionDays: status.retention_days,
                graceDays: status.tombstone_grace_days,
              }),
        )
      : status.notice.split("\n").filter((line) => line.trim() !== "");

  return (
    <>
      <Card>
        <CardHeader>
          <CardTitle className="flex items-center gap-2">
            <MessageSquareText className="h-5 w-5" />
            {t("title")}
          </CardTitle>
          <CardDescription>{t("description")}</CardDescription>
        </CardHeader>
        <CardContent className="space-y-4">
          <div className="flex items-start justify-between gap-4 rounded-lg border p-4">
            <div className="space-y-1">
              <Label htmlFor={switchId}>{t("switchLabel")}</Label>
              {disabledText && (
                <p className="text-sm text-muted-foreground">{disabledText}</p>
              )}
              {paused && (
                <p className="text-sm text-amber-700 dark:text-amber-400">
                  {t("paused", { reason: t(`pausedReason.${paused}`) })}
                </p>
              )}
            </div>
            <div className="flex items-center gap-2">
              {saving && <InlineSpinner size="sm" />}
              <Switch
                id={switchId}
                checked={status.enabled}
                onCheckedChange={handleSwitch}
                disabled={switchDisabled}
              />
            </div>
          </div>

          <div className="space-y-1 text-sm text-muted-foreground">
            <p>{t("turnCount", { count: status.turn_count })}</p>
            {status.unjudged_count > 0 && (
              <p>{t("unjudgedCount", { count: status.unjudged_count })}</p>
            )}
            {status.changed_at && (
              <p>
                {t("lastChanged", {
                  date: format.dateTime(new Date(status.changed_at), {
                    dateStyle: "medium",
                    timeStyle: "short",
                  }),
                })}
              </p>
            )}
          </div>

          <div className="space-y-2">
            <Label htmlFor={retentionId}>{t("retentionLabel")}</Label>
            <div className="flex flex-wrap items-center gap-2">
              <Input
                id={retentionId}
                type="number"
                inputMode="numeric"
                min={RETENTION_MIN}
                max={RETENTION_MAX}
                step={1}
                value={retentionInput}
                placeholder={String(status.retention_default_days)}
                onChange={(e) => setRetentionInput(e.target.value)}
                disabled={noPermission || saving}
                aria-invalid={retentionInvalid}
                aria-describedby={retentionHelpId}
                className="w-32"
              />
              <Button
                variant="outline"
                size="sm"
                onClick={saveRetention}
                disabled={
                  noPermission || saving || retentionInvalid || !retentionChanged
                }
              >
                {t("retentionSave")}
              </Button>
            </div>
            {retentionInvalid && (
              <p className="text-sm text-red-600 dark:text-red-400">
                {t("retentionInvalid")}
              </p>
            )}
            <p id={retentionHelpId} className="text-sm text-muted-foreground">
              {t("retentionHelp", { days: status.retention_default_days })}
            </p>
          </div>
        </CardContent>
      </Card>

      <Dialog
        open={noticeOpen}
        onOpenChange={(open) => {
          if (!saving) setNoticeOpen(open);
        }}
      >
        <DialogContent className="max-w-lg">
          <DialogHeader>
            <DialogTitle>{t("notice.title")}</DialogTitle>
            <DialogDescription className="sr-only">
              {t("description")}
            </DialogDescription>
          </DialogHeader>
          {noticeChanged && (
            <Alert>
              <AlertDescription>{t("notice.changed")}</AlertDescription>
            </Alert>
          )}
          <div className="space-y-3 text-sm">
            {noticeLines.map((line, i) => (
              <p key={i}>{line}</p>
            ))}
            <p>
              <a
                href={PRIVACY_URL}
                target="_blank"
                rel="noopener noreferrer"
                className="underline underline-offset-2"
              >
                {t("notice.privacyLink")}
              </a>
            </p>
          </div>
          <div className="flex items-start gap-3">
            <Checkbox
              id={ackId}
              className="mt-0.5"
              checked={acknowledged}
              onCheckedChange={(checked) => setAcknowledged(checked === true)}
            />
            <Label htmlFor={ackId} className="leading-snug">
              {t("confirmCheckbox")}
            </Label>
          </div>
          {noticeError && (
            <Alert variant="destructive">
              <AlertDescription>{noticeError}</AlertDescription>
            </Alert>
          )}
          <DialogFooter>
            <Button
              variant="outline"
              onClick={() => setNoticeOpen(false)}
              disabled={saving}
            >
              {tCommon("cancel")}
            </Button>
            <Button onClick={confirmTurnOn} disabled={!acknowledged || saving}>
              {saving && <InlineSpinner size="sm" className="mr-2" />}
              {t("confirm")}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      <AlertDialog open={turnOffOpen} onOpenChange={setTurnOffOpen}>
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>{t("turnOffTitle")}</AlertDialogTitle>
            <AlertDialogDescription>{t("turnOffConfirm")}</AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel>{tCommon("cancel")}</AlertDialogCancel>
            <AlertDialogAction onClick={confirmTurnOff}>
              {t("turnOff")}
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
    </>
  );
}
