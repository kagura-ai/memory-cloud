"use client";

/**
 * One experimental Sleep job control (#3245): its label, the Experimental
 * badge, an unsaved badge while staged, one helper line, and a state line
 * that says whether it runs (an icon AND text, never colour alone). The
 * control is passed in and gets `aria-describedby` for the two lines. A
 * switch sits beside the label; a `stacked` control (a select) goes under
 * it, as the search settings' fusion select does, so it never squeezes the
 * helper into a narrow column on a phone.
 */

import type { ReactNode } from "react";
import { useTranslations } from "next-intl";
import { Ban, CheckCircle2, HelpCircle, Info } from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Label } from "@/components/ui/label";
import { ExperimentalBadge } from "./ExperimentalBadge";
import type { StateLine } from "./jobState";

interface SleepJobControlProps {
  /** The control's id (the switch field name). */
  id: string;
  label: string;
  helper: string;
  line: StateLine | null;
  dirty: boolean;
  control: (describedBy: string) => ReactNode;
  /** The control goes under the label instead of beside it. */
  stacked?: boolean;
}

function LineIcon({ line }: { line: StateLine }) {
  const className = "mt-0.5 h-3.5 w-3.5 shrink-0";
  if (line === "on")
    return (
      <CheckCircle2
        aria-hidden="true"
        className={`${className} text-emerald-600 dark:text-emerald-400`}
      />
    );
  if (line === "afterSave")
    return <Info aria-hidden="true" className={className} />;
  if (line === "unknown")
    return <HelpCircle aria-hidden="true" className={className} />;
  return (
    <Ban
      aria-hidden="true"
      className={`${className} text-amber-600 dark:text-amber-400`}
    />
  );
}

export function SleepJobControl({
  id,
  label,
  helper,
  line,
  dirty,
  control,
  stacked = false,
}: SleepJobControlProps) {
  const t = useTranslations("sleepJobs");
  const helperId = `${id}-helper`;
  const stateId = `${id}-state`;
  const describedBy = line ? `${helperId} ${stateId}` : helperId;
  const labelRow = (
    <div className="flex flex-wrap items-center gap-2">
      <Label htmlFor={id}>{label}</Label>
      <ExperimentalBadge />
      {dirty && (
        <Badge
          variant="outline"
          className="border-amber-500 text-amber-700 dark:text-amber-400"
        >
          {t("unsavedBadge")}
        </Badge>
      )}
    </div>
  );
  const helperLine = (
    <p id={helperId} className="text-sm text-muted-foreground">
      {helper}
    </p>
  );
  return (
    <div className="space-y-2">
      {stacked ? (
        <>
          {labelRow}
          {control(describedBy)}
          {helperLine}
        </>
      ) : (
        <div className="flex items-start justify-between gap-4">
          <div className="min-w-0 space-y-1">
            {labelRow}
            {helperLine}
          </div>
          <div className="shrink-0">{control(describedBy)}</div>
        </div>
      )}
      {/* Mounted while empty, so a change of state is announced. Visually
          hidden while empty, not display:none: a hidden live region is out
          of the accessibility tree and its first text would not be read. */}
      <p
        id={stateId}
        role="status"
        className="flex items-start gap-1.5 text-xs text-muted-foreground empty:sr-only"
      >
        {line && (
          <>
            <LineIcon line={line} />
            <span>{t(`state.${line}`)}</span>
          </>
        )}
      </p>
    </div>
  );
}
