"use client";

/**
 * The shared states of a Sleep job list (#3245): a fixed-height placeholder
 * while the first read runs (so the card does not jump), an inline error
 * with a retry button, and an empty state.
 */

import { useTranslations } from "next-intl";
import { ErrorBanner } from "@/components/common/ErrorBanner";
import { LoadingState } from "@/components/common/LoadingState";
import { Button } from "@/components/ui/button";
import { errorText } from "./useSleepJobLists";

export function ListLoading() {
  return <LoadingState lines={2} />;
}

export function ListError({
  error,
  onRetry,
}: {
  error: unknown;
  onRetry: () => void;
}) {
  const t = useTranslations("sleepJobs");
  return (
    <div className="space-y-2">
      <ErrorBanner
        className="mb-0"
        error={t("loadFailed", { reason: errorText(error, "") }).trim()}
      />
      <Button type="button" variant="outline" size="sm" onClick={onRetry}>
        {t("retry")}
      </Button>
    </div>
  );
}
