"use client";

/**
 * Says that recalls of a context send to an external reranker, and which one
 * (#3393). The answer is the server's (`external_reranker_provider`): provider
 * names only, never key material.
 */

import { useEffect, useState } from "react";
import { useTranslations } from "next-intl";
import { Info } from "lucide-react";
import { Alert, AlertDescription } from "@/components/ui/alert";
import { getContextSearchConfig } from "@/lib/api/contexts";
import {
  RERANKER_PROVIDER_LABELS,
  type RerankerKeyProvider,
} from "@/lib/rerankerKeys";

export function ExternalRerankerNotice({
  provider,
}: {
  provider: RerankerKeyProvider;
}) {
  const t = useTranslations("searchSettings");
  const label = RERANKER_PROVIDER_LABELS[provider];
  return (
    <Alert>
      <Info className="h-4 w-4" />
      <AlertDescription>
        <p className="font-medium">
          {t("externalRerankerInUse", { provider: label })}
        </p>
        <p className="text-sm">
          {t("externalRerankerInUseDesc", { provider: label })}
        </p>
      </AlertDescription>
    </Alert>
  );
}

/**
 * The same notice for a member whose role does not open the search settings.
 * Renders nothing when no external reranker is in use, and when the member may
 * not read the search config (it takes the editor role in the context).
 */
export function ExternalRerankerIndicator({
  contextId,
}: {
  contextId: string;
}) {
  const [inUse, setInUse] = useState<{
    contextId: string;
    provider: RerankerKeyProvider;
  } | null>(null);

  useEffect(() => {
    let cancelled = false;
    getContextSearchConfig(contextId)
      .then((config) => {
        if (cancelled) return;
        const provider = config.external_reranker_provider ?? null;
        setInUse(provider === null ? null : { contextId, provider });
      })
      .catch(() => {
        if (!cancelled) setInUse(null);
      });
    return () => {
      cancelled = true;
    };
  }, [contextId]);

  return inUse?.contextId === contextId ? (
    <ExternalRerankerNotice provider={inUse.provider} />
  ) : null;
}
