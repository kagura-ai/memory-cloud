"use client";

/**
 * Daily creation limit resets (#3260).
 *
 * Shown on the usage tab only while the workspace has resets
 * (`daily_limit_resets` in `/workspace/usage/current`). The resets and their
 * window are the workspace owner's account's, shared by every workspace the
 * owner owns; the card shows what is left of them. An owner or admin can
 * use one once today's creations have reached today's allowance; the
 * confirmation and the call are shared with the sidebar card
 * (`useDailyLimitResetAction`). A use adds the configured amount to the
 * current UTC day only, so the card says when the limit is back to normal.
 */

import Link from "next/link";
import { useLocale, useTranslations } from "next-intl";
import { RotateCcw } from "lucide-react";

import { useAuth } from "@/contexts/AuthContext";
import { useWorkspace } from "@/contexts/WorkspaceContext";
import { useCanUpgrade } from "@/hooks/useCanUpgrade";
import type { DailyLimitResets } from "@/lib/api/usage";
import { hasWorkspaceRole, WorkspaceRole } from "@/lib/auth/rbac";
import { formatDateTime } from "@/lib/utils/datetime";
import { PLAN_PAGE_PATH } from "@/components/common/CapacityLockBanner";
import { Button } from "@/components/ui/button";
import { InlineSpinner } from "@/components/common/LoadingState";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import {
  timeLeftValues,
  useDailyLimitResetAction,
} from "./DailyLimitResetDialog";

export { minutesLeftInUtcDay } from "./DailyLimitResetDialog";

export interface DailyLimitResetCardProps {
  resets: DailyLimitResets;
  /** Called after a use (or a refusal), to reload the usage numbers. */
  onUsed?: () => void | Promise<void>;
  /** The workspace is at its total memory limit, so a reset would not help. */
  atMemoryLimit?: boolean;
  /** Workspaces the signed-in user owns; `null` while unknown. */
  ownedWorkspaces?: number | null;
}

export function DailyLimitResetCard({
  resets,
  onUsed,
  atMemoryLimit = false,
  ownedWorkspaces = null,
}: DailyLimitResetCardProps) {
  const t = useTranslations("usageStats.dailyLimitResets");
  const tSidebar = useTranslations("sidebar");
  const locale = useLocale();
  const { user } = useAuth();
  const { currentWorkspace } = useWorkspace();
  const canUpgrade = useCanUpgrade();
  const action = useDailyLimitResetAction(resets, onUsed);

  const timezone = user?.timezone || "UTC";
  const isOwner = hasWorkspaceRole(
    currentWorkspace?.current_user_role,
    WorkspaceRole.Owner,
  );
  // The count is the owner's, across their workspaces: worth saying to anyone
  // but an owner of this one workspace only.
  const showSharedNote = !isOwner || (ownedWorkspaces ?? 0) > 1;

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
        {showSharedNote && (
          <p className="text-xs text-muted-foreground">{t("sharedNote")}</p>
        )}
        {resets.extra_today > 0 && (
          <p className="text-xs text-muted-foreground">
            {t("extraToday", { amount: resets.extra_today })}{" "}
            {t("timeLeft", timeLeftValues(new Date()))}
          </p>
        )}
        <Button
          type="button"
          size="sm"
          variant="outline"
          disabled={!action.enabled}
          onClick={action.requestUse}
        >
          {action.busy && <InlineSpinner className="mr-2" />}
          {t("useButton")}
        </Button>
        {!action.canManage ? (
          <p className="text-xs text-muted-foreground">{t("adminOnly")}</p>
        ) : resets.resets_left === 0 ? (
          <p className="text-xs text-muted-foreground">
            {t("noneLeft")}
            {canUpgrade === true && (
              <>
                {" "}
                <Link
                  href={PLAN_PAGE_PATH}
                  className="font-medium underline underline-offset-2"
                >
                  {tSidebar("plan")}
                </Link>
              </>
            )}
          </p>
        ) : !resets.can_use && atMemoryLimit ? (
          <p className="text-xs text-muted-foreground">
            {t("memoryLimitReached")}
          </p>
        ) : !resets.can_use ? (
          <p className="text-xs text-muted-foreground">{t("notAtLimit")}</p>
        ) : null}
      </CardContent>
      {action.dialog}
    </Card>
  );
}
