"use client";

/**
 * The topic bundles Sleep built from the person's memories here (#3245),
 * listed whether or not the job is on now. Each bundle opens to its members
 * (date, summary head, type); "Current" or "Stale" is said in text (a stale
 * bundle is not served until the next Sleep run rebuilds it).
 */

import { useCallback, useState } from "react";
import { useLocale, useTranslations } from "next-intl";
import { ChevronRight } from "lucide-react";
import { useAuth } from "@/contexts/AuthContext";
import { useToast } from "@/hooks/use-toast";
import { InlineSpinner } from "@/components/common/LoadingState";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { EmptyState } from "@/components/ui/empty-state";
import {
  listTopicBundles,
  type TopicBundleListItem,
  type TopicBundlesPage,
} from "@/lib/api/sleepJobs";
import { formatDateTime } from "@/lib/utils/datetime";
import { ListError, ListLoading } from "./ListStates";
import { errorText, useSleepList } from "./useSleepJobLists";

/** Bundles per page. */
export const BUNDLES_PAGE = 20;

interface TopicBundlesPanelProps {
  contextId: string;
  /** Changes after each save, revert or answer: the list is read again. */
  reloadKey: string;
}

interface MorePages {
  /** The first page these follow; stale once the first page is read again. */
  base: TopicBundlesPage;
  bundles: TopicBundleListItem[];
  cursor: string | null;
}

export function TopicBundlesPanel({
  contextId,
  reloadKey,
}: TopicBundlesPanelProps) {
  const t = useTranslations("sleepJobs");
  const tCommon = useTranslations("common");
  const locale = useLocale();
  const { user } = useAuth();
  const { toast } = useToast();
  const fetcher = useCallback(
    () => listTopicBundles(contextId, { limit: BUNDLES_PAGE }),
    [contextId],
  );
  const first = useSleepList(fetcher, reloadKey);
  const [more, setMore] = useState<MorePages | null>(null);
  const [loadingMore, setLoadingMore] = useState(false);

  const page = first.data;
  const extra = page && more?.base === page ? more : null;
  const bundles = page ? [...page.bundles, ...(extra?.bundles ?? [])] : [];
  const cursor = extra ? extra.cursor : (page?.next_cursor ?? null);

  const loadMore = async () => {
    if (!page || !cursor) return;
    setLoadingMore(true);
    try {
      const next = await listTopicBundles(contextId, {
        limit: BUNDLES_PAGE,
        cursor,
      });
      setMore({
        base: page,
        bundles: [...(extra?.bundles ?? []), ...next.bundles],
        cursor: next.next_cursor,
      });
    } catch (err: unknown) {
      toast({
        title: tCommon("error"),
        description: errorText(err, t("loadFailed", { reason: "" }).trim()),
        variant: "destructive",
      });
    } finally {
      setLoadingMore(false);
    }
  };

  const range = (bundle: TopicBundleListItem) => {
    const from = bundle.items[0]?.date;
    const to = bundle.items[bundle.items.length - 1]?.date;
    if (!from || !to) return null;
    return from === to ? from : t("bundlesList.range", { from, to });
  };

  return (
    <section aria-labelledby="sleep-bundles-title" className="space-y-3">
      <h3 id="sleep-bundles-title" className="text-sm font-semibold">
        {t("bundlesList.title")}
      </h3>
      {first.error !== null ? (
        <ListError error={first.error} onRetry={() => void first.reload()} />
      ) : page === null ? (
        <ListLoading />
      ) : bundles.length === 0 ? (
        <EmptyState
          compact
          title={t("bundlesList.emptyTitle")}
          description={t("bundlesList.empty")}
        />
      ) : (
        <>
          <ul className="space-y-2">
            {bundles.map((bundle) => (
              <li key={bundle.bundle_id} className="rounded-md border">
                <details className="group">
                  <summary className="flex cursor-pointer list-none flex-wrap items-center gap-2 rounded-md px-3 py-2 text-sm focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring">
                    <ChevronRight
                      aria-hidden="true"
                      className="h-4 w-4 shrink-0 text-muted-foreground transition-transform group-open:rotate-90"
                    />
                    <span className="font-medium">
                      {range(bundle) ?? bundle.bundle_id}
                    </span>
                    <span className="text-muted-foreground">
                      {t("bundlesList.items", { count: bundle.total_items })}
                    </span>
                    {bundle.current ? (
                      <Badge variant="success">
                        {t("bundlesList.current")}
                      </Badge>
                    ) : (
                      <Badge variant="warning">{t("bundlesList.stale")}</Badge>
                    )}
                    {bundle.built_at && (
                      <span className="text-xs text-muted-foreground">
                        {t("bundlesList.builtAt", {
                          date: formatDateTime(
                            bundle.built_at,
                            user?.timezone,
                            locale,
                          ),
                        })}
                      </span>
                    )}
                  </summary>
                  <div className="space-y-2 border-t px-3 py-2">
                    {!bundle.current && (
                      <p className="text-xs text-muted-foreground">
                        {t("bundlesList.staleHint")}
                      </p>
                    )}
                    <ol className="space-y-1">
                      {bundle.items.map((item) => (
                        <li key={item.memory_id} className="text-sm">
                          <span className="tabular-nums text-muted-foreground">
                            {item.date}
                          </span>{" "}
                          {item.summary}{" "}
                          <span className="text-xs text-muted-foreground">
                            ({item.type})
                          </span>
                        </li>
                      ))}
                    </ol>
                  </div>
                </details>
              </li>
            ))}
          </ul>
          {cursor && (
            <Button
              type="button"
              variant="outline"
              size="sm"
              onClick={() => void loadMore()}
              disabled={loadingMore}
            >
              {loadingMore && <InlineSpinner className="mr-2" />}
              {t("bundlesList.loadMore")}
            </Button>
          )}
        </>
      )}
    </section>
  );
}
