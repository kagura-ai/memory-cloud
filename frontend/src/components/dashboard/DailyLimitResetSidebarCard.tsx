"use client";

/**
 * Daily limit resets, compact, in the sidebar above the account menu (#3260).
 *
 * Same family as the "Invite a friend" card (#1582), but it cannot be
 * dismissed. Renders nothing while the usage is unknown and whenever the
 * workspace has no resets: no skeleton, no layout shift. States:
 * - quiet: the resets left and until when;
 * - at today's limit, usable, owner or admin: highlighted, says the limit is
 *   reached and what one reset adds, with a "Use" button that opens the
 *   shared confirmation (`useDailyLimitResetAction`, owned by the sidebar);
 * - none left: says so, with a link to the plan screen where there is one;
 * - at the total memory limit: the short explanation, no button.
 * Other roles see the quiet count without a button.
 *
 * The title is a link to the dashboard's Usage tab (#3284), stretched over
 * the whole card; the "Use" button and the plan link sit above it and keep
 * their own action. On the dashboard itself the tab is switched through the
 * hash, which the page listens to, so nothing reloads.
 */

import { useId, type MouseEvent } from "react";
import Link from "next/link";
import { usePathname } from "next/navigation";
import { useLocale, useTranslations } from "next-intl";
import { RotateCcw } from "lucide-react";

import { useAuth } from "@/contexts/AuthContext";
import { useCanUpgrade } from "@/hooks/useCanUpgrade";
import type { DailyLimitResets } from "@/lib/api/usage";
import { formatDate } from "@/lib/utils/datetime";
import { PLAN_PAGE_PATH } from "@/components/common/CapacityLockBanner";
import { InlineSpinner } from "@/components/common/LoadingState";
import { Button } from "@/components/ui/button";
import { cn, colors, typography } from "@/styles/design-tokens";

/** The dashboard and its Usage tab, the card's target (#3284). */
export const DASHBOARD_PATH = "/workspace/dashboard";
export const USAGE_TAB_HASH = "dashboard-usage";
export const USAGE_TAB_HREF = `${DASHBOARD_PATH}#${USAGE_TAB_HASH}`;

export interface DailyLimitResetSidebarCardProps {
  /** `null` while unknown and whenever the workspace has no resets. */
  resets: DailyLimitResets | null;
  atMemoryLimit: boolean;
  /** The viewer is a workspace owner or admin. */
  canManage: boolean;
  busy: boolean;
  onUse: () => void;
  /** Called when the card's link is followed (the sidebar closes on mobile). */
  onNavigate?: () => void;
}

export function DailyLimitResetSidebarCard(
  props: DailyLimitResetSidebarCardProps,
) {
  // Nothing (and no hook work) while unknown or without resets.
  if (!props.resets) return null;
  return <ResetCard {...props} resets={props.resets} />;
}

function ResetCard({
  resets,
  atMemoryLimit,
  canManage,
  busy,
  onUse,
  onNavigate,
}: DailyLimitResetSidebarCardProps & { resets: DailyLimitResets }) {
  const t = useTranslations("usageStats.dailyLimitResets");
  const tSidebar = useTranslations("sidebar");
  const locale = useLocale();
  const { user } = useAuth();
  const canUpgrade = useCanUpgrade();
  const titleId = useId();
  const pathname = usePathname();

  const openUsageTab = (event: MouseEvent<HTMLAnchorElement>) => {
    onNavigate?.();
    // Already on the dashboard: Next's same-page navigation does not fire
    // `hashchange`, which is what the page selects its tab from.
    if (pathname === DASHBOARD_PATH) {
      event.preventDefault();
      window.location.hash = USAGE_TAB_HASH;
    }
  };

  const noneLeft = resets.resets_left <= 0;
  const memoryLimit = !noneLeft && !resets.can_use && atMemoryLimit;
  const atLimit = !noneLeft && resets.can_use && canManage;

  return (
    <div className="px-4 pb-3">
      <section
        aria-labelledby={titleId}
        data-testid="daily-limit-resets-sidebar"
        data-state={
          noneLeft
            ? "none-left"
            : memoryLimit
              ? "memory-limit"
              : atLimit
                ? "at-limit"
                : "quiet"
        }
        className={cn(
          "relative rounded-lg border p-3 transition-colors",
          atLimit
            ? "border-brand-green-500 bg-brand-green-50 dark:border-brand-green-400 dark:bg-brand-green-900/20"
            : cn(colors.border.default, "hover:bg-muted/50"),
        )}
      >
        <h2
          id={titleId}
          className={cn(
            "flex items-center gap-2 text-sm font-semibold",
            colors.text.primary,
          )}
        >
          <RotateCcw
            className={cn("h-4 w-4 shrink-0", colors.text.accent)}
            aria-hidden="true"
          />
          <Link
            href={USAGE_TAB_HREF}
            onClick={openUsageTab}
            className="rounded-sm after:absolute after:inset-0 after:rounded-lg after:content-[''] focus-visible:outline-none focus-visible:after:ring-2 focus-visible:after:ring-ring"
          >
            {t("title")}
          </Link>
        </h2>
        {noneLeft ? (
          <p className={cn("mt-1", typography.caption)}>
            {t("noneLeft")}
            {canUpgrade === true && (
              <>
                {" "}
                <Link
                  href={PLAN_PAGE_PATH}
                  onClick={onNavigate}
                  className={cn(
                    "relative z-10 font-medium underline underline-offset-2",
                    colors.text.accent,
                  )}
                >
                  {tSidebar("plan")}
                </Link>
              </>
            )}
          </p>
        ) : memoryLimit ? (
          <p className={cn("mt-1", typography.caption)}>
            {t("memoryLimitReached")}
          </p>
        ) : atLimit ? (
          <>
            {/* The sentence carries the state; the highlight only repeats it. */}
            <p className={cn("mt-1 text-xs font-medium", colors.text.primary)}>
              {t("sidebarAtLimit", { amount: resets.amount })}
            </p>
            <div className="mt-2 flex items-center justify-between gap-2">
              <span className={typography.caption}>
                {t("sidebarLeftShort", { left: resets.resets_left })}
              </span>
              <Button
                type="button"
                size="sm"
                className="relative z-10 h-7 px-3"
                disabled={busy}
                onClick={onUse}
                aria-label={t("useButton")}
              >
                {busy && <InlineSpinner className="mr-2" />}
                {t("sidebarUse")}
              </Button>
            </div>
          </>
        ) : (
          <p className={cn("mt-1", typography.caption)}>
            {t("sidebarLeft", {
              left: resets.resets_left,
              date: formatDate(
                resets.expires_at,
                user?.timezone || "UTC",
                locale,
              ),
            })}
          </p>
        )}
      </section>
    </div>
  );
}

export default DailyLimitResetSidebarCard;
