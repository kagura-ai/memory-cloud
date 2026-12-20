"use client";

/**
 * The user facts lane under Sleep's lane jobs (#3245): the lane's caps, the
 * memories Sleep picked (reason, old type, date), the confirmed ones (how
 * they were answered) and one "Revert all".
 *
 * The ledger carries no memory text, so rows show the memory id, linked to
 * the memory in the context's memories tab (the deep link the history view
 * uses). A revert
 * takes back every pick at once (the route has no per-row form) and
 * withdraws the open questions (the ledger's asked rows, whether or not the
 * questions job runs); a yes a client relayed is taken back only when the
 * person ticks it, and a firm yes (given here, or the person's own edit) is
 * never touched. A list cut at the page limit counts as "N+", and a cut
 * confirmed list offers the relayed box without a count, since unlisted
 * rows may be relayed.
 */

import { useRef, useState } from "react";
import Link from "next/link";
import { useLocale, useTranslations } from "next-intl";
import { Undo2 } from "lucide-react";
import { useAuth } from "@/contexts/AuthContext";
import { useToast } from "@/hooks/use-toast";
import { InlineSpinner } from "@/components/common/LoadingState";
import { Button } from "@/components/ui/button";
import { Checkbox } from "@/components/ui/checkbox";
import { EmptyState } from "@/components/ui/empty-state";
import { Label } from "@/components/ui/label";
import {
  AlertDialog,
  AlertDialogAction,
  AlertDialogCancel,
  AlertDialogContent,
  AlertDialogDescription,
  AlertDialogFooter,
  AlertDialogHeader,
  AlertDialogTitle,
} from "@/components/ui/alert-dialog";
import type { ContextSearchConfig } from "@/lib/api/contexts";
import { revertLaneDecisions, type LaneDecision } from "@/lib/api/sleepJobs";
import { formatDateTime } from "@/lib/utils/datetime";
import { ListError, ListLoading } from "./ListStates";
import {
  errorStatus,
  errorText,
  isRelayed,
  LANE_LIST_LIMIT,
  type LaneLists,
  type SleepList,
} from "./useSleepJobLists";

const REASONS = new Set([
  "constraint",
  "risk",
  "preference",
  "circumstance",
  "event_or_task",
  "temporary",
  "not_about_user",
  "unclear",
]);
const CHANNELS = new Set(["web", "mcp", "rest", "edit"]);
/** The lane's default row cap (a null cap). */
const DEFAULT_LANE_ROWS = 2;

interface LaneDecisionsPanelProps {
  contextId: string;
  /** The STORED config (the caps). */
  config: ContextSearchConfig;
  lane: SleepList<LaneLists>;
  /** Re-read the ledger and the questions. */
  onChanged: () => Promise<void>;
}

export function LaneDecisionsPanel({
  contextId,
  config,
  lane,
  onChanged,
}: LaneDecisionsPanelProps) {
  const t = useTranslations("sleepJobs");
  const tCommon = useTranslations("common");
  const locale = useLocale();
  const { user } = useAuth();
  const { toast } = useToast();
  const [dialogOpen, setDialogOpen] = useState(false);
  const [includeRelayed, setIncludeRelayed] = useState(false);
  const [reverting, setReverting] = useState(false);
  const headingRef = useRef<HTMLHeadingElement>(null);
  const triggerRef = useRef<HTMLButtonElement>(null);
  /** The dialog closed through its Revert button. */
  const confirmedRevert = useRef(false);

  const date = (at: string | null) =>
    at ? formatDateTime(at, user?.timezone, locale) : null;

  const picked = lane.data?.picked ?? [];
  const confirmed = lane.data?.confirmed ?? [];
  const asked = lane.data?.asked ?? [];
  const more = lane.data?.more;
  const relayed = confirmed.filter(isRelayed);
  // Unlisted confirmed rows may be relayed: the box is offered then too.
  const offerRelayed = relayed.length > 0 || more?.confirmed === true;
  const canRevert =
    picked.length > 0 ||
    asked.length > 0 ||
    more?.picked === true ||
    more?.asked === true ||
    offerRelayed;
  /** A count, with "+" when the list is cut. */
  const count = (rows: unknown[], cut: boolean | undefined) =>
    cut ? `${rows.length}+` : rows.length;

  const openDialog = () => {
    setIncludeRelayed(false);
    setDialogOpen(true);
  };

  const revert = async () => {
    confirmedRevert.current = true;
    setDialogOpen(false);
    setReverting(true);
    try {
      const result = await revertLaneDecisions(
        contextId,
        includeRelayed && offerRelayed,
      );
      // The route does not count the withdrawn questions; the ledger listed
      // some, and a revert withdraws every one.
      const parts = [t("revert.done", { reverted: result.reverted })];
      if (asked.length > 0) parts.push(t("revert.withdrawn"));
      if (result.kept > 0) parts.push(t("revert.kept", { kept: result.kept }));
      toast({ title: tCommon("success"), description: parts.join(" ") });
      await onChanged();
    } catch (err: unknown) {
      if (errorStatus(err) === 409) {
        // A Sleep run holds the context; nothing changed.
        toast({ description: t("revert.busy") });
      } else {
        toast({
          title: tCommon("error"),
          description: errorText(err, t("revert.failed")),
          variant: "destructive",
        });
        await onChanged();
      }
    } finally {
      setReverting(false);
    }
  };

  const rows =
    config.user_facts_lane_rows === undefined
      ? null
      : (config.user_facts_lane_rows ?? DEFAULT_LANE_ROWS);
  const chars = config.user_facts_lane_chars;
  const charsText =
    chars === undefined
      ? null
      : chars === null
        ? t("lane.noCharsCap")
        : t("lane.capsChars", { chars });

  const reasonLabel = (reason: string) =>
    REASONS.has(reason) ? t(`reasons.${reason}`) : reason;
  const channelLabel = (via: string | null) =>
    via && CHANNELS.has(via)
      ? t(`via.${via}`)
      : t("via.other", { via: via ?? "-" });

  /** The memory's id, linked to it in the memories tab. */
  const memoryLink = (memoryId: string) => (
    <Link
      href={`/workspace/contexts/${encodeURIComponent(contextId)}?tab=memories&memoryId=${encodeURIComponent(memoryId)}`}
      aria-label={t("openMemory", { id: memoryId.slice(0, 8) })}
      className="break-all rounded-sm font-mono text-xs underline underline-offset-2 hover:text-primary focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
    >
      {memoryId}
    </Link>
  );

  const pickedRow = (d: LaneDecision) => (
    <li key={d.decision_id} className="space-y-0.5 py-2 text-sm">
      {memoryLink(d.memory_id)}
      <p>
        {reasonLabel(d.reason)}
        {d.prior_type && (
          <span className="text-muted-foreground">
            {" · "}
            {t("picked.was", { type: d.prior_type })}
          </span>
        )}
      </p>
      {date(d.applied_at ?? d.judged_at) && (
        <p className="text-xs text-muted-foreground">
          {t("picked.at", { date: date(d.applied_at ?? d.judged_at) ?? "" })}
        </p>
      )}
    </li>
  );

  const confirmedRow = (d: LaneDecision) => (
    <li key={d.decision_id} className="space-y-0.5 py-2 text-sm">
      {memoryLink(d.memory_id)}
      <p>{channelLabel(d.answered_via)}</p>
      <p className="text-xs text-muted-foreground">
        {isRelayed(d) ? t("confirmed.relayed") : t("confirmed.firm")}
      </p>
    </li>
  );

  return (
    <section aria-labelledby="sleep-lane-title" className="space-y-3">
      <h3
        ref={headingRef}
        id="sleep-lane-title"
        tabIndex={-1}
        className="text-sm font-semibold focus:outline-none"
      >
        {t("lane.title")}
      </h3>
      {rows !== null && (
        <p className="text-sm text-muted-foreground">
          {/* One message joins the sentences: English puts a space between
              them, Japanese none after its "。". */}
          {charsText === null
            ? t("lane.caps", { rows })
            : t("lane.capsLine", {
                caps: t("lane.caps", { rows }),
                chars: charsText,
              })}
        </p>
      )}
      {lane.error !== null && lane.data === null ? (
        <ListError error={lane.error} onRetry={() => void lane.reload()} />
      ) : lane.data === null ? (
        <ListLoading />
      ) : (
        <>
          {lane.error !== null && (
            <ListError error={lane.error} onRetry={() => void lane.reload()} />
          )}
          <p className="text-sm">
            {t("lane.counts", {
              picked: count(picked, more?.picked),
              confirmed: count(confirmed, more?.confirmed),
              asked: count(asked, more?.asked),
            })}
          </p>
          {(more?.picked || more?.confirmed || more?.asked) && (
            <p className="text-xs text-muted-foreground">
              {t("lane.truncated", { count: LANE_LIST_LIMIT })}
            </p>
          )}
          {picked.length === 0 && confirmed.length === 0 ? (
            <EmptyState
              compact
              title={t("lane.emptyTitle")}
              description={t("lane.empty")}
            />
          ) : (
            <div className="grid gap-4 md:grid-cols-2">
              <div>
                <h4 className="text-sm font-medium">{t("picked.title")}</h4>
                {picked.length === 0 ? (
                  <p className="py-2 text-sm text-muted-foreground">
                    {t("picked.none")}
                  </p>
                ) : (
                  <ul className="divide-y">{picked.map(pickedRow)}</ul>
                )}
              </div>
              <div>
                <h4 className="text-sm font-medium">{t("confirmed.title")}</h4>
                {confirmed.length === 0 ? (
                  <p className="py-2 text-sm text-muted-foreground">
                    {t("confirmed.none")}
                  </p>
                ) : (
                  <ul className="divide-y">{confirmed.map(confirmedRow)}</ul>
                )}
              </div>
            </div>
          )}
        </>
      )}
      <div className="flex flex-wrap items-center gap-2">
        <Button
          ref={triggerRef}
          type="button"
          variant="outline"
          size="sm"
          onClick={openDialog}
          disabled={!canRevert || reverting || lane.data === null}
        >
          {reverting ? (
            <InlineSpinner className="mr-2" />
          ) : (
            <Undo2 className="mr-2 h-4 w-4" aria-hidden="true" />
          )}
          {t("revert.button")}
        </Button>
      </div>

      <AlertDialog open={dialogOpen} onOpenChange={setDialogOpen}>
        <AlertDialogContent
          onCloseAutoFocus={(event) => {
            // After a revert "Revert all" is disabled while it runs, and stays
            // so once nothing is left to revert: the focus goes to the lane
            // heading instead of being dropped. A cancel returns to the button.
            event.preventDefault();
            if (confirmedRevert.current) headingRef.current?.focus();
            else triggerRef.current?.focus();
            confirmedRevert.current = false;
          }}
        >
          <AlertDialogHeader>
            <AlertDialogTitle>{t("revert.title")}</AlertDialogTitle>
            <AlertDialogDescription>{t("revert.body")}</AlertDialogDescription>
          </AlertDialogHeader>
          {offerRelayed && (
            <div className="flex items-start gap-3">
              <Checkbox
                id="sleep-revert-relayed"
                className="mt-0.5"
                checked={includeRelayed}
                onCheckedChange={(checked) =>
                  setIncludeRelayed(checked === true)
                }
              />
              <Label htmlFor="sleep-revert-relayed" className="font-normal">
                {more?.confirmed
                  ? t("revert.includeRelayedUncounted")
                  : t("revert.includeRelayed", { count: relayed.length })}
              </Label>
            </div>
          )}
          <AlertDialogFooter>
            <AlertDialogCancel>{tCommon("cancel")}</AlertDialogCancel>
            <AlertDialogAction onClick={() => void revert()}>
              {t("revert.confirm")}
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
    </section>
  );
}
