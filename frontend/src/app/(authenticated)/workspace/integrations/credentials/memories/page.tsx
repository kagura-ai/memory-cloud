/**
 * The signed-in user's own memories that carry one connected app's
 * `source_ref` (#3365), linked from the connected apps list.
 *
 * Read only, over `GET /api/v1/memory/list` without a context: the user's own
 * memories in every context they reach. A reference belongs to one workspace,
 * so the list never spans two.
 */

"use client";

import { useEffect, useState } from "react";
import Link from "next/link";
import { useSearchParams } from "next/navigation";
import { useLocale, useTranslations } from "next-intl";
import { ArrowLeft, FileText } from "lucide-react";
import { ErrorBanner } from "@/components/common/ErrorBanner";
import { TableLoadingState } from "@/components/common/LoadingState";
import { PageContainer } from "@/components/common/PageContainer";
import { Section } from "@/components/common/Section";
import { WorkspacePageHeader } from "@/components/dashboard/WorkspacePageHeader";
import { Button } from "@/components/ui/button";
import { EmptyState } from "@/components/ui/empty-state";
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table";
import { getMemories } from "@/lib/api/memory";
import { listOAuthGrants } from "@/lib/api/oauth-grants";
import type { MemoryListItem, MemoryListResponse } from "@/lib/types/memory";
import { formatRelativeTime } from "@/lib/utils/datetime";

const PAGE_SIZE = 50;
const SOURCE_REF = /^msrc_[0-9A-Za-z]{22}$/;

export default function ConnectedAppMemoriesPage() {
  const navigation = useTranslations("sectionNavigation");
  const t = useTranslations("connectedApps.memories");
  const sourceRef = useSearchParams().get("source_ref") ?? "";

  return (
    <PageContainer>
      <WorkspacePageHeader title={navigation("integrations")} />
      <Link
        href="/workspace/integrations/credentials?tab=connected-apps"
        className="mb-4 inline-flex items-center gap-1 text-sm text-primary hover:underline"
      >
        <ArrowLeft className="h-4 w-4" aria-hidden="true" />
        {t("back")}
      </Link>
      {SOURCE_REF.test(sourceRef) ? (
        <SourceMemories key={sourceRef} sourceRef={sourceRef} />
      ) : (
        <EmptyState
          icon={FileText}
          title={t("invalidTitle")}
          description={t("invalidDescription")}
        />
      )}
    </PageContainer>
  );
}

// What the request for `offset` answered.
interface Settled {
  offset: number;
  response: MemoryListResponse<MemoryListItem> | null;
  // The server's message, "" for none usable; null when it succeeded.
  error: string | null;
}

function SourceMemories({ sourceRef }: { sourceRef: string }) {
  const locale = useLocale();
  const t = useTranslations("connectedApps.memories");
  const table = useTranslations("contextDetail.memoriesTable");
  const [offset, setOffset] = useState(0);
  const [settled, setSettled] = useState<Settled | null>(null);
  const [appName, setAppName] = useState<string | null>(null);

  useEffect(() => {
    let cancelled = false;
    // Turns included: the app's memories may be nothing else.
    getMemories({ sourceRef, includeTurns: true, limit: PAGE_SIZE, offset })
      .then((response) => {
        if (!cancelled) setSettled({ offset, response, error: null });
      })
      .catch((err: unknown) => {
        if (cancelled) return;
        const error = err instanceof Error ? err.message.trim() : "";
        setSettled({ offset, response: null, error });
      });
    return () => {
      cancelled = true;
    };
  }, [sourceRef, offset]);

  useEffect(() => {
    let cancelled = false;
    listOAuthGrants()
      .then((grants) => {
        const app = grants.find((grant) =>
          grant.sources.some((source) => source.source_ref === sourceRef),
        );
        if (!cancelled && app) setAppName(app.client_name);
      })
      .catch(() => {
        // The title without a name.
      });
    return () => {
      cancelled = true;
    };
  }, [sourceRef]);

  const loading = settled?.offset !== offset;
  const response = settled?.response ?? null;

  return (
    <Section
      title={appName ? t("titleFor", { name: appName }) : t("title")}
      description={t("description")}
    >
      {loading ? (
        <TableLoadingState rows={5} />
      ) : response === null ? (
        <ErrorBanner error={settled?.error || t("loadError")} />
      ) : response.memories.length === 0 ? (
        <EmptyState
          icon={FileText}
          title={t("emptyTitle")}
          description={t("emptyDescription")}
        />
      ) : (
        <div className="rounded-lg border">
          <Table>
            <TableHeader>
              <TableRow>
                <TableHead>{table("columnSummary")}</TableHead>
                <TableHead>{table("columnType")}</TableHead>
                <TableHead>{table("columnUpdated")}</TableHead>
              </TableRow>
            </TableHeader>
            <TableBody>
              {response.memories.map((memory) => (
                <TableRow key={memory.id}>
                  <TableCell className="font-medium break-words">
                    {memory.summary}
                  </TableCell>
                  <TableCell className="text-sm text-muted-foreground">
                    {memory.type}
                  </TableCell>
                  <TableCell className="text-sm text-muted-foreground whitespace-nowrap">
                    {formatRelativeTime(memory.updated_at, locale)}
                  </TableCell>
                </TableRow>
              ))}
            </TableBody>
          </Table>
        </div>
      )}
      {(offset > 0 || response?.has_more) && (
        <div className="mt-4 flex items-center justify-end gap-2">
          <Button
            variant="outline"
            size="sm"
            onClick={() => setOffset(offset - PAGE_SIZE)}
            disabled={loading || offset === 0}
          >
            {table("paginationPrevious")}
          </Button>
          <Button
            variant="outline"
            size="sm"
            onClick={() => setOffset(offset + PAGE_SIZE)}
            disabled={loading || !response?.has_more}
          >
            {table("paginationNext")}
          </Button>
        </div>
      )}
    </Section>
  );
}
