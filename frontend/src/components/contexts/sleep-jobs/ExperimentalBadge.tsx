"use client";

/**
 * The marker of an experimental setting (#3245): an outline badge with text,
 * so the state is never told by colour alone.
 */

import { useTranslations } from "next-intl";
import { Badge } from "@/components/ui/badge";

export function ExperimentalBadge() {
  const t = useTranslations("sleepJobs");
  return <Badge variant="outline">{t("experimentalBadge")}</Badge>;
}
