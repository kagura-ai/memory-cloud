"use client";

/**
 * Using a daily creation limit reset (#3260): the confirmation dialog and the
 * call, shared by the usage tab card and the sidebar card.
 *
 * `useDailyLimitResetAction` returns the dialog element for the caller to
 * render where it suits it (the sidebar renders it outside the mobile drawer,
 * which closes when the dialog opens) and the state the caller's button needs.
 * Only an owner or admin can use a reset; the server applies the same rule
 * and stays the authority. The outcome is reported in a toast, then `onUsed`
 * re-reads the usage for every reader.
 */

import { useState, type ReactNode } from "react";
import { useTranslations } from "next-intl";

import { useWorkspace } from "@/contexts/WorkspaceContext";
import { useToast } from "@/hooks/use-toast";
import { ApiError } from "@/lib/api/base";
import type { DailyLimitResets } from "@/lib/api/usage";
import { postDailyLimitReset } from "@/lib/api/workspaces";
import { hasWorkspaceRole, WorkspaceRole } from "@/lib/auth/rbac";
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

/**
 * Whole minutes from `now` to the next midnight UTC (at least 0): when the
 * extra creations of a reset end and the daily limit is back to normal.
 */
export function minutesLeftInUtcDay(now: Date): number {
  const midnight = Date.UTC(
    now.getUTCFullYear(),
    now.getUTCMonth(),
    now.getUTCDate() + 1,
  );
  return Math.max(0, Math.floor((midnight - now.getTime()) / 60_000));
}

/** `{hours, minutes}` for the `timeLeft` message. */
export function timeLeftValues(now: Date): { hours: number; minutes: number } {
  const minutes = minutesLeftInUtcDay(now);
  return { hours: Math.floor(minutes / 60), minutes: minutes % 60 };
}

export interface DailyLimitResetAction {
  /** The viewer is a workspace owner or admin. */
  canManage: boolean;
  /** A use can be requested now. */
  enabled: boolean;
  busy: boolean;
  /** Opens the confirmation. */
  requestUse: () => void;
  /** The confirmation dialog; render it once. */
  dialog: ReactNode;
}

export function useDailyLimitResetAction(
  resets: DailyLimitResets | null,
  onUsed?: () => void | Promise<void>,
): DailyLimitResetAction {
  const t = useTranslations("usageStats.dailyLimitResets");
  const tCommon = useTranslations("common");
  const { currentWorkspace } = useWorkspace();
  const { toast } = useToast();
  const [open, setOpen] = useState(false);
  const [busy, setBusy] = useState(false);
  // Read when the dialog opens: the extra creations last until the day ends.
  const [timeLeft, setTimeLeft] = useState({ hours: 0, minutes: 0 });

  const canManage = hasWorkspaceRole(
    currentWorkspace?.current_user_role,
    WorkspaceRole.Admin,
  );
  const enabled =
    canManage &&
    Boolean(resets?.can_use) &&
    !busy &&
    Boolean(currentWorkspace?.id);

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

  const requestUse = () => {
    if (!enabled) return;
    setTimeLeft(timeLeftValues(new Date()));
    setOpen(true);
  };

  const dialog = resets ? (
    <AlertDialog open={open} onOpenChange={setOpen}>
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
            {t("timeLeft", timeLeft)}
          </p>
        </AlertDialogHeader>
        <AlertDialogFooter>
          <AlertDialogCancel>{tCommon("cancel")}</AlertDialogCancel>
          <AlertDialogAction onClick={use}>
            {t("confirmAction")}
          </AlertDialogAction>
        </AlertDialogFooter>
      </AlertDialogContent>
    </AlertDialog>
  ) : null;

  return { canManage, enabled, busy, requestUse, dialog };
}
