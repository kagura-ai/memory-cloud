"use client";

/**
 * Says that recalls of a context send to an external reranker, and which one
 * (#3393). The answer is the server's (`external_reranker_provider`): provider
 * names only, never key material.
 */

import { useTranslations } from "next-intl";
import { Info } from "lucide-react";
import { Alert, AlertDescription } from "@/components/ui/alert";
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
