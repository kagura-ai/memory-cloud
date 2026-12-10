/**
 * Memories Table Component
 *
 * Displays memories in a table with pagination
 */

import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table";
import { Eye, FileText, Pencil, Trash2 } from "lucide-react";
import type { MemoryListItem } from "@/lib/types/memory";
import { formatRelativeTime } from "@/lib/utils/datetime";
import { SpinnerLoading } from "@/components/common/LoadingState";
import { EmptyState } from "@/components/ui/empty-state";
import { useLocale, useTranslations } from "next-intl";
import { importanceBadgeProps, importanceLevel } from "./importance";

interface MemoriesTableProps {
  memories: MemoryListItem[];
  loading: boolean;
  onView: (memory: MemoryListItem) => void;
  // Optional: omit to hide the Edit icon. Same convention as MemoryDetailDialog
  // — passing nothing keeps the dialog honest (no ghost button).
  onEdit?: (memory: MemoryListItem) => void;
  onDelete?: (memory: MemoryListItem) => void;
  page: number;
  pageSize: number;
  total: number;
  onPageChange: (page: number) => void;
}

export function MemoriesTable({
  memories,
  loading,
  onView,
  onEdit,
  onDelete,
  page,
  pageSize,
  total,
  onPageChange,
}: MemoriesTableProps) {
  const locale = useLocale();
  const t = useTranslations("contextDetail.memoriesTable");
  const totalPages = Math.ceil(total / pageSize);

  const importanceLabel = {
    high: t("importanceHigh"),
    medium: t("importanceMedium"),
    low: t("importanceLow"),
  } as const;

  const getImportanceBadge = (importance: number) => {
    const level = importanceLevel(importance);
    return (
      <Badge {...importanceBadgeProps(level)}>{importanceLabel[level]}</Badge>
    );
  };

  if (loading && memories.length === 0) {
    return (
      <div className="flex items-center justify-center h-64">
        <SpinnerLoading size="md" message={t("loading")} />
      </div>
    );
  }

  if (!loading && memories.length === 0) {
    return (
      <EmptyState
        icon={FileText}
        title={t("emptyTitle")}
        description={t("emptyDesc")}
      />
    );
  }

  return (
    <div className="space-y-4">
      <div className="rounded-lg border">
        <Table>
          <TableHeader>
            <TableRow>
              <TableHead>{t("columnSummary")}</TableHead>
              <TableHead>{t("columnType")}</TableHead>
              <TableHead>{t("columnImportance")}</TableHead>
              <TableHead>{t("columnUpdated")}</TableHead>
              <TableHead className="text-right">{t("columnActions")}</TableHead>
            </TableRow>
          </TableHeader>
          <TableBody>
            {memories.map((memory) => (
              <TableRow key={memory.id}>
                <TableCell className="font-medium max-w-xs truncate">
                  {memory.summary}
                </TableCell>
                <TableCell>
                  {memory.type ? (
                    <span className="text-sm text-muted-foreground">
                      {memory.type}
                    </span>
                  ) : (
                    <span className="text-sm text-muted-foreground">—</span>
                  )}
                </TableCell>
                <TableCell>{getImportanceBadge(memory.importance)}</TableCell>
                <TableCell className="text-sm text-muted-foreground">
                  {formatRelativeTime(memory.updated_at, locale)}
                </TableCell>
                <TableCell className="text-right">
                  <div className="flex items-center justify-end gap-1">
                    <Button
                      variant="ghost"
                      size="icon"
                      onClick={() => onView(memory)}
                      title={t("actionView")}
                      aria-label={t("actionView")}
                      className="text-muted-foreground hover:text-foreground"
                    >
                      <Eye className="h-4 w-4" />
                    </Button>
                    {onEdit && (
                      <Button
                        variant="ghost"
                        size="icon"
                        onClick={() => onEdit(memory)}
                        title={t("actionEdit")}
                        aria-label={t("actionEdit")}
                        className="text-muted-foreground hover:text-foreground"
                      >
                        <Pencil className="h-4 w-4" />
                      </Button>
                    )}
                    <Button
                      variant="ghost"
                      size="icon"
                      onClick={() => onDelete?.(memory)}
                      disabled={!onDelete}
                      title={t("actionDelete")}
                      aria-label={t("actionDelete")}
                      className="text-muted-foreground hover:bg-destructive/10 hover:text-destructive"
                    >
                      <Trash2 className="h-4 w-4" />
                    </Button>
                  </div>
                </TableCell>
              </TableRow>
            ))}
          </TableBody>
        </Table>
      </div>

      {/* Pagination */}
      {totalPages > 1 && (
        <div className="flex items-center justify-between">
          <p className="text-sm text-slate-500 dark:text-slate-400">
            {t("paginationShowing", {
              start: (page - 1) * pageSize + 1,
              end: Math.min(page * pageSize, total),
              total,
            })}
          </p>
          <div className="flex items-center gap-2">
            <Button
              variant="outline"
              size="sm"
              onClick={() => onPageChange(page - 1)}
              disabled={page === 1 || loading}
            >
              {t("paginationPrevious")}
            </Button>
            <span className="text-sm text-slate-700 dark:text-slate-300">
              {t("paginationPage", { page, totalPages })}
            </span>
            <Button
              variant="outline"
              size="sm"
              onClick={() => onPageChange(page + 1)}
              disabled={page === totalPages || loading}
            >
              {t("paginationNext")}
            </Button>
          </div>
        </div>
      )}
    </div>
  );
}
