"use client";

import { Brain, BrainCircuit, BrainCog } from "lucide-react";
import { useTranslations } from "next-intl";
import type { SleepMode } from "@/lib/types/context";

interface SleepModeBadgeProps {
  mode: SleepMode;
}

const MODE_CONFIG: Record<
  SleepMode,
  {
    Icon: typeof Brain;
    /** Icon colour only; the label stays on a text token for AA contrast. */
    iconColor: string;
    textColor: string;
    shortKey:
      "sleepModeShortFull" | "sleepModeShortEdgesOnly" | "sleepModeShortSkip";
    labelKey:
      "sleepModeBadgeFull" | "sleepModeBadgeEdgesOnly" | "sleepModeBadgeSkip";
    descKey:
      "sleepModeFullDesc" | "sleepModeEdgesOnlyDesc" | "sleepModeSkipDesc";
  }
> = {
  full: {
    Icon: Brain,
    iconColor: "text-emerald-600 dark:text-emerald-400",
    textColor: "text-foreground",
    shortKey: "sleepModeShortFull",
    labelKey: "sleepModeBadgeFull",
    descKey: "sleepModeFullDesc",
  },
  edges_only: {
    Icon: BrainCircuit,
    iconColor: "text-amber-600 dark:text-amber-400",
    textColor: "text-foreground",
    shortKey: "sleepModeShortEdgesOnly",
    labelKey: "sleepModeBadgeEdgesOnly",
    descKey: "sleepModeEdgesOnlyDesc",
  },
  skip: {
    Icon: BrainCog,
    iconColor: "text-muted-foreground",
    textColor: "text-muted-foreground",
    shortKey: "sleepModeShortSkip",
    labelKey: "sleepModeBadgeSkip",
    descKey: "sleepModeSkipDesc",
  },
};

export function SleepModeBadge({ mode }: SleepModeBadgeProps) {
  const t = useTranslations("contexts");
  const tSettings = useTranslations("contextSettings");
  const { Icon, iconColor, textColor, shortKey, labelKey, descKey } =
    MODE_CONFIG[mode];

  return (
    <span
      className={`inline-flex items-center gap-1 text-xs ${textColor}`}
      title={tSettings(descKey)}
      aria-label={t(labelKey)}
    >
      <Icon className={`h-3 w-3 ${iconColor}`} aria-hidden="true" />
      {/* The column header already says "Sleep"; the cell shows the mode. */}
      {t(shortKey)}
    </span>
  );
}
