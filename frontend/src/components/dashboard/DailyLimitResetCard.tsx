"use client";

/**
 * Daily creation limit resets (#3260).
 *
 * Shown on the usage tab only while the workspace has resets
 * (`daily_limit_resets` in `/workspace/usage/current`). The resets and their
 * window are the workspace owner's account's, shared by every workspace the
 * owner owns; the card shows what is left of them. An owner or admin can
 * use one once today's creations have reached today's allowance; the server
 * applies the same rule (session only, owner or admin) and stays the
 * authority. A use adds the configured amount to the current UTC day only,
 * so the confirmation names the time left in that day.
 */

import { useState } from "react";
import { useLocale, useTranslations } from "next-intl";
import { RotateCcw } from "lucide-react";

import { useAuth } from "@/contexts/AuthContext";
import { useWorkspace } from "@/contexts/WorkspaceContext";
import { useToast } from "@/hooks/use-toast";
import { ApiError } from "@/lib/api/base";
import type { DailyLimitResets } from "@/lib/api/usage";
import { postDailyLimitReset } from "@/lib/api/workspaces";
import { hasWorkspaceRole, WorkspaceRole } from "@/lib/auth/rbac";
import { formatDateTime } from "@/lib/utils/datetime";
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
import { InlineSpinner } from "@/components/common/LoadingState";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";

export interface DailyLimitResetCardProps {
  resets: DailyLimitResets;
  /** Called after a successful use, to reload the usage numbers. */
  onUsed?: () => void | Promise<void>;
  /** The workspace is at its total memory limit, so a reset would not help. */
  atMemoryLimit?: boolean;
}

type RefusalReason =
  | "not_offered"
  | "window_ended"
  | "none_left"
  | "not_at_limit"
  | "over_limit"
  | "memory_limit_reached";

function refusalReason(err: unknown): RefusalReason | null {
  if (!(err instanceof ApiError) || err.error !== "RESET-001") return null;
  const reason = err.details?.reason;
  return reason === "not_offered" ||
    reason === "window_ended" ||
    reason === "none_left" ||
    reason === "not_at_limit" ||
    reason === "over_limit" ||
    reason === "memory_limit_reached"
    ? reason
    : null;
}

/** Whole minutes from `now` to the next midnight UTC (at least 0). */
export function minutesLeftInUtcDay(now: Date): number {
  const midnight = Date.UTC(
    now.getUTCFullYear(),
    now.getUTCMonth(),
    now.getUTCDate() + 1,
  );
  return Math.max(0, Math.floor((midnight - now.getTime()) / 60_000));
}

export function DailyLimitResetCard({
  resets,
  onUsed,
  atMemoryLimit = false,
}: DailyLimitResetCardProps) {
  const t = useTranslations("usageStats.dailyLimitResets");
  const tCommon = useTranslations("common");
  const locale = useLocale();
  const { user } = useAuth();
  const { currentWorkspace } = useWorkspace();
  const { toast } = useToast();
  const [confirmOpen, setConfirmOpen] = useState(false);
  const [busy, setBusy] = useState(false);
  // Read when the dialog opens: the extra creations last until midnight UTC.
  const [minutesLeft, setMinutesLeft] = useState(0);

  const timezone = user?.timezone || "UTC";
  const canManage = hasWorkspaceRole(currentWorkspace?.current_user_role, WorkspaceRole.Admin);
  const enabled = canManage && resets.can_use && !busy && Boolean(currentWorkspace?.id);

  const refusalText = (reason: RefusalReason | null): string => {
    switch (reason) {
      case "not_offered":
        return t("refusedNotOffered");
      case "window_ended":
        return t("refusedWindowEnded");
      case "none_left":
        return t("refusedNoneLeft");
      case "not_at_limit":
        return t("refusedNotAtLimit");
      case "over_limit":
        return t("refusedOverLimit");
      case "memory_limit_reached":
        return t("refusedMemoryLimit");
      default:
        return t("failed");
    }
  };

  const use = async () => {
    const workspaceId = currentWorkspace?.id;
    if (!workspaceId) return;
    setBusy(true);
    try {
      const result = await postDailyLimitReset(workspaceId);
      toast({
        title: t("usedTitle"),
        description: t("usedDescription", {
          amount: result.amount,
          limit: result.memories_per_day,
          left: result.resets_left,
        }),
      });
      await onUsed?.();
    } catch (err) {
      toast({
        title: t("failedTitle"),
        description: refusalText(refusalReason(err)),
        variant: "destructive",
      });
      await onUsed?.();
    } finally {
      setBusy(false);
    }
  };

  return (
    <Card data-testid="daily-limit-resets">
      <CardHeader className="pb-2">
        <CardTitle className="text-sm font-medium flex items-center gap-2">
          <RotateCcw className="h-4 w-4" aria-hidden="true" />
          {t("title")}
        </CardTitle>
      </CardHeader>
      <CardContent className="space-y-2">
        <div className="text-2xl font-bold">
          {t("left", { left: resets.resets_left, total: resets.resets_total })}
        </div>
        <p className="text-xs text-muted-foreground">
          {t("expires", {
            date: formatDateTime(resets.expires_at, timezone, locale),
          })}
        </p>
        <p className="text-xs text-muted-foreground">
          {t("description", { amount: resets.amount })}
        </p>
        {resets.extra_today > 0 && (
          <p className="text-xs text-muted-foreground">
            {t("extraToday", { amount: resets.extra_today })}
          </p>
        )}
        <Button
          type="button"
          size="sm"
          variant="outline"
          disabled={!enabled}
          onClick={() => {
            setMinutesLeft(minutesLeftInUtcDay(new Date()));
            setConfirmOpen(true);
          }}
        >
          {busy && <InlineSpinner className="mr-2" />}
          {t("useButton")}
        </Button>
        {!canManage ? (
          <p className="text-xs text-muted-foreground">{t("adminOnly")}</p>
        ) : resets.resets_left === 0 ? (
          <p className="text-xs text-muted-foreground">{t("noneLeft")}</p>
        ) : !resets.can_use && atMemoryLimit ? (
          <p className="text-xs text-muted-foreground">{t("memoryLimitReached")}</p>
        ) : !resets.can_use ? (
          <p className="text-xs text-muted-foreground">{t("notAtLimit")}</p>
        ) : null}
      </CardContent>
      <AlertDialog open={confirmOpen} onOpenChange={setConfirmOpen}>
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>{t("confirmTitle")}</AlertDialogTitle>
            <AlertDialogDescription>
              {t("confirmDescription", {
                amount: resets.amount,
                left: Math.max(0, resets.resets_left - 1),
              })}
            </AlertDialogDescription>
            <p className="text-sm text-muted-foreground">
              {t("timeLeft", {
                hours: Math.floor(minutesLeft / 60),
                minutes: minutesLeft % 60,
              })}
            </p>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel>{tCommon("cancel")}</AlertDialogCancel>
            <AlertDialogAction onClick={use}>{t("confirmAction")}</AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
    </Card>
  );
}
