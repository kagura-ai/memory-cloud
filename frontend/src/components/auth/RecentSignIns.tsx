"use client";

/**
 * Recent sign-ins, in account settings (#3164).
 *
 * The person's own sign-ins of the last 30 days, newest first: each success
 * with its method, failed attempts per 15-minute window with their count, and
 * lockouts, with the client address and browser. Read-only; "Show more"
 * follows the server's cursor.
 */

import { useCallback, useEffect, useState } from "react";
import { useTranslations } from "next-intl";
import { History } from "lucide-react";

import {
  Card,
  CardContent,
  CardDescription,
  CardHeader,
  CardTitle,
} from "@/components/ui/card";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { EmptyState } from "@/components/ui/empty-state";
import { ErrorBanner } from "@/components/common/ErrorBanner";
import { InlineSpinner, LoadingState } from "@/components/common/LoadingState";
import { useAuth } from "@/contexts/AuthContext";
import { useLocale } from "@/i18n";
import { getSignIns, type SignInEntry } from "@/lib/api/signIns";
import { formatDateTime } from "@/lib/utils/datetime";

const METHODS = new Set([
  "password",
  "password_totp",
  "password_recovery_code",
  "password_passkey",
  "passkey",
  "google",
  "github",
  "device_flow",
  "email_signup",
  "provider_link_confirm",
]);

const REASONS = new Set([
  "invalid_credentials",
  "invalid_code",
  "invalid_passkey",
  "password_changed",
  "cancelled",
  "denied",
  "invalid_user_code",
  "profile_not_allowed",
]);

/** The server keeps failure counts exact up to this value, then a lower bound. */
const EXACT_COUNT_LIMIT = 16;

const OUTCOME_VARIANT = {
  succeeded: "secondary",
  failed: "outline",
  locked: "destructive",
} as const;

export function RecentSignIns() {
  const t = useTranslations("profile.recentSignIns");
  const { user } = useAuth();
  const { locale } = useLocale();
  const [entries, setEntries] = useState<SignInEntry[] | null>(null);
  const [next, setNext] = useState<number | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [loadingMore, setLoadingMore] = useState(false);

  useEffect(() => {
    let cancelled = false;
    getSignIns().then(
      (page) => {
        if (cancelled) return;
        setEntries(Array.isArray(page?.entries) ? page.entries : []);
        setNext(page?.next_before_id ?? null);
        setError(null);
      },
      () => {
        if (!cancelled) setError(t("loadFailed"));
      },
    );
    return () => {
      cancelled = true;
    };
  }, [t]);

  const loadMore = useCallback(async () => {
    if (next === null || loadingMore) return;
    setLoadingMore(true);
    try {
      const page = await getSignIns(next);
      setEntries((current) => [...(current ?? []), ...page.entries]);
      setNext(page.next_before_id);
      setError(null);
    } catch {
      setError(t("loadFailed"));
    } finally {
      setLoadingMore(false);
    }
  }, [next, loadingMore, t]);

  const when = (value: string) =>
    formatDateTime(value, user?.timezone || "UTC", locale);

  const method = (value: string | null) =>
    value && METHODS.has(value) ? t(`methods.${value}`) : t("methods.other");

  const summary = (entry: SignInEntry) => {
    if (entry.outcome === "succeeded") {
      return entry.held ? t("succeededHeld") : t("succeeded");
    }
    if (entry.outcome === "locked") return t("locked");
    const reason =
      entry.reason && REASONS.has(entry.reason)
        ? t(`reasons.${entry.reason}`)
        : t("reasons.other");
    // Counts above EXACT_COUNT_LIMIT are stored as a lower bound (#3164).
    const count = entry.count ?? 1;
    return count > EXACT_COUNT_LIMIT
      ? t("failedAtLeast", { count, reason })
      : t("failed", { count, reason });
  };

  return (
    <Card data-testid="recent-sign-ins">
      <CardHeader>
        <CardTitle className="flex items-center gap-2">
          <History className="h-5 w-5" />
          {t("title")}
        </CardTitle>
        <CardDescription>{t("description")}</CardDescription>
      </CardHeader>
      <CardContent className="space-y-3">
        <ErrorBanner error={error} />
        {entries === null && !error && <LoadingState lines={3} />}
        {entries !== null && entries.length === 0 && (
          <EmptyState compact icon={History} title={t("emptyTitle")} description={t("empty")} />
        )}
        {entries !== null && entries.length > 0 && (
          <ul className="divide-y divide-slate-200 dark:divide-slate-800">
            {entries.map((entry) => (
              <li key={entry.id} className="space-y-1 py-3">
                <div className="flex flex-wrap items-center gap-2">
                  <Badge variant={OUTCOME_VARIANT[entry.outcome] ?? "outline"}>
                    {t(`outcomes.${entry.outcome}`)}
                  </Badge>
                  <span className="font-medium">{method(entry.method)}</span>
                  <span className="text-sm text-slate-500 dark:text-slate-400">
                    {when(entry.created_at)}
                    {entry.last_at && entry.outcome === "failed"
                      ? ` – ${when(entry.last_at)}`
                      : ""}
                  </span>
                </div>
                <p className="text-sm">{summary(entry)}</p>
                <p className="break-all text-xs text-slate-500 dark:text-slate-400">
                  {t("from", {
                    ip: entry.ip_address ?? t("unknown"),
                    agent: entry.user_agent ?? t("unknown"),
                  })}
                </p>
              </li>
            ))}
          </ul>
        )}
        {next !== null && (
          <Button variant="outline" size="sm" onClick={() => void loadMore()} disabled={loadingMore}>
            {loadingMore && <InlineSpinner />}
            {t("showMore")}
          </Button>
        )}
      </CardContent>
    </Card>
  );
}
