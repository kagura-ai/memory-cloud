"use client";

/**
 * SearchDiagnosisCard (#3101)
 *
 * What a context holds, as counts, to help choose its search settings: its
 * memories by origin, the most common types, the memories not in the search
 * index yet, and a sample of the newest memories written by clients or
 * stored as conversation turns (kana or kanji, code-like tokens). Counts and
 * shares only; it changes no setting.
 *
 * Loads on demand: the read is two passes over the context's memories, so it
 * runs when the button is clicked, not on every Settings visit. The button
 * stays after a load and fetches again.
 */

import { useCallback, useRef, useState } from "react";
import { useFormatter, useLocale, useTranslations } from "next-intl";
import { ErrorBanner } from "@/components/common/ErrorBanner";
import { CardLoadingState } from "@/components/common/LoadingState";
import { Button } from "@/components/ui/button";
import {
  Card,
  CardContent,
  CardDescription,
  CardHeader,
  CardTitle,
} from "@/components/ui/card";
import { useAuth } from "@/contexts/AuthContext";
import {
  getSearchDiagnosis,
  type SearchDiagnosis,
} from "@/lib/api/search-diagnosis";
import { formatDateTime } from "@/lib/utils/datetime";

interface SearchDiagnosisCardProps {
  contextId: string;
}

interface Loaded {
  data: SearchDiagnosis;
  /** Fetch time, the card's "As of". */
  at: string;
}

function CountRow({ label, value }: { label: string; value: string }) {
  return (
    <li className="flex items-baseline justify-between gap-4 text-sm">
      <span className="min-w-0 break-words">{label}</span>
      <span className="shrink-0 tabular-nums text-muted-foreground">{value}</span>
    </li>
  );
}

export function SearchDiagnosisCard({ contextId }: SearchDiagnosisCardProps) {
  const t = useTranslations("searchDiagnosis");
  const format = useFormatter();
  const locale = useLocale();
  const { user } = useAuth();
  const [loaded, setLoaded] = useState<Loaded | null>(null);
  const [loading, setLoading] = useState(false);
  const [failed, setFailed] = useState(false);
  // A response lands only if no newer request superseded it.
  const requestSeq = useRef(0);

  const load = useCallback(async () => {
    const seq = ++requestSeq.current;
    setLoading(true);
    setFailed(false);
    try {
      const data = await getSearchDiagnosis(contextId);
      if (seq === requestSeq.current) {
        setLoaded({ data, at: new Date().toISOString() });
      }
    } catch {
      if (seq === requestSeq.current) {
        setLoaded(null);
        setFailed(true);
      }
    } finally {
      if (seq === requestSeq.current) setLoading(false);
    }
  }, [contextId]);

  const share = (count: number, total: number) =>
    t("share", {
      count,
      percent: format.number(total > 0 ? count / total : 0, {
        style: "percent",
        maximumFractionDigits: 0,
      }),
    });

  const data = loaded?.data;
  const origins = data
    ? [
        { key: "remembered", label: t("origins.remembered"), count: data.origins.remembered },
        { key: "resource", label: t("origins.resource"), count: data.origins.resource },
        { key: "turn", label: t("origins.turn"), count: data.origins.turn },
      ].filter((o) => o.key === "remembered" || o.count > 0)
    : [];
  const sample = data?.text_sample;

  return (
    <Card data-testid="search-diagnosis-card">
      <CardHeader>
        <CardTitle>{t("title")}</CardTitle>
        <CardDescription>{t("description")}</CardDescription>
      </CardHeader>
      <CardContent className="space-y-6">
        <Button
          type="button"
          variant="outline"
          size="sm"
          onClick={() => void load()}
          disabled={loading}
        >
          {t("show")}
        </Button>

        {failed && (
          <div className="space-y-2">
            <ErrorBanner error={t("error")} />
            <Button type="button" variant="outline" size="sm" onClick={() => void load()}>
              {t("retry")}
            </Button>
          </div>
        )}

        {loading && !data && <CardLoadingState count={1} />}

        {data && (
          <div className="space-y-6" data-testid="search-diagnosis-result">
            {data.memories === 0 ? (
              <p className="text-sm text-muted-foreground">{t("empty")}</p>
            ) : (
              <>
                <section className="space-y-4 rounded-lg border p-4">
                  <p className="font-medium">{t("total", { count: data.memories })}</p>
                  <div className="space-y-1">
                    <h4 className="text-sm font-semibold">{t("originsTitle")}</h4>
                    <ul className="space-y-1">
                      {origins.map((o) => (
                        <CountRow
                          key={o.key}
                          label={o.label}
                          value={share(o.count, data.memories)}
                        />
                      ))}
                    </ul>
                  </div>
                  <div className="space-y-1">
                    <h4 className="text-sm font-semibold">{t("typesTitle")}</h4>
                    <ul className="space-y-1">
                      {data.types.map((type) => (
                        <CountRow
                          key={type.type}
                          label={type.type}
                          value={share(type.count, data.memories)}
                        />
                      ))}
                    </ul>
                    {data.other_types.types > 0 && (
                      <p className="text-sm text-muted-foreground">
                        {t("typesOther", {
                          types: data.other_types.types,
                          count: data.other_types.count,
                        })}
                      </p>
                    )}
                  </div>
                  {data.not_embedded > 0 && (
                    <p className="text-sm text-muted-foreground">
                      {t("notEmbedded", { count: data.not_embedded })}
                    </p>
                  )}
                </section>

                {sample && sample.rows > 0 && (
                  <section className="space-y-2 rounded-lg border p-4">
                    <h4 className="text-sm font-semibold">
                      {t("sampleTitle", { rows: sample.rows })}
                    </h4>
                    <ul className="space-y-1">
                      <CountRow label={t("sampleCjk")} value={share(sample.cjk, sample.rows)} />
                      <CountRow
                        label={t("sampleCodeLike")}
                        value={share(sample.code_like, sample.rows)}
                      />
                    </ul>
                  </section>
                )}
              </>
            )}
          </div>
        )}

        <div className="space-y-1 text-xs text-muted-foreground">
          <p>{t("notRecorded")}</p>
          {loaded && (
            <p>{t("asOf", { time: formatDateTime(loaded.at, user?.timezone, locale) })}</p>
          )}
        </div>
      </CardContent>
    </Card>
  );
}
