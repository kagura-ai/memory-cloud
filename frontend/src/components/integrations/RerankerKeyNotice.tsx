"use client";

/**
 * What a stored reranker key sends to its provider, with the confirmation the
 * server requires before the key is stored or enabled (#3393).
 *
 * The text belongs to `RERANKER_NOTICE_VERSIONS`: change both together.
 */

import { useId } from "react";
import { useTranslations } from "next-intl";
import { Info } from "lucide-react";
import { Alert, AlertDescription } from "@/components/ui/alert";
import { Checkbox } from "@/components/ui/checkbox";
import { Label } from "@/components/ui/label";
import {
  RERANKER_PROVIDER_LABELS,
  type RerankerKeyProvider,
} from "@/lib/rerankerKeys";

export function RerankerKeyNotice({
  provider,
  acknowledged,
  onAcknowledgedChange,
}: {
  provider: RerankerKeyProvider;
  acknowledged: boolean;
  onAcknowledgedChange: (acknowledged: boolean) => void;
}) {
  const t = useTranslations("externalKeys");
  const id = useId();
  const label = RERANKER_PROVIDER_LABELS[provider];
  return (
    <div className="space-y-3">
      <Alert>
        <Info className="h-4 w-4" />
        <AlertDescription id={`${id}-text`} className="space-y-1">
          <p className="font-medium">
            {t("rerankerNotice.title", { provider: label })}
          </p>
          <p className="text-sm">
            {provider === "voyage"
              ? t("rerankerNotice.voyage")
              : t("rerankerNotice.cohere")}
          </p>
          <p className="text-sm">{t("rerankerNotice.recorded")}</p>
        </AlertDescription>
      </Alert>
      <div className="flex items-start gap-2">
        <Checkbox
          id={`${id}-ack`}
          className="mt-0.5"
          checked={acknowledged}
          onCheckedChange={(checked) => onAcknowledgedChange(checked === true)}
          aria-required="true"
          aria-describedby={`${id}-text`}
        />
        <Label htmlFor={`${id}-ack`} className="leading-snug">
          {t("rerankerNotice.acknowledge", { provider: label })}
        </Label>
      </div>
    </div>
  );
}
