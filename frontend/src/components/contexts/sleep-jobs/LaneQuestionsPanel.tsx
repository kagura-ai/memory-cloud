"use client";

/**
 * Sleep's open questions (#3245): each with the server's question, the head
 * of the memory's summary, until when it is open, and Yes / No.
 *
 * The person answers here at the keyboard, so the call is confirmed by the
 * user (the server records a browser session as `web`, a firm answer). Each
 * answer status gets its own message; `busy` and `no_room` leave the
 * question open to answer again.
 *
 * While a call runs the buttons are aria-disabled, not disabled, so the
 * pressed one keeps the focus. When the answered question leaves the list,
 * the focus moves to the question in its place (else the last one, else the
 * heading), so a keyboard user carries on from here.
 */

import { useEffect, useRef, useState } from "react";
import { useLocale, useTranslations } from "next-intl";
import { useAuth } from "@/contexts/AuthContext";
import { useToast } from "@/hooks/use-toast";
import { InlineSpinner } from "@/components/common/LoadingState";
import { Button } from "@/components/ui/button";
import { EmptyState } from "@/components/ui/empty-state";
import {
  answerLaneQuestion,
  type LaneAnswer,
  type LaneQuestion,
} from "@/lib/api/sleepJobs";
import { formatDateTime } from "@/lib/utils/datetime";
import { ListError, ListLoading } from "./ListStates";
import { errorText, type SleepList } from "./useSleepJobLists";

/** Not recorded, and the question stays open: answer again later. */
const KEEP_OPEN = new Set(["busy", "no_room"]);
/** Not recorded, and the list has changed: read it again. */
const RELOAD = new Set([
  "not_open",
  "binding_type_filter",
  "not_private",
  "not_writable",
]);
/** Not recorded because the context changed: its jobs' state is read too. */
const STATE_STALE = new Set(["not_private", "not_writable"]);

/** A button marked unavailable (aria-disabled) while an answer is sent. */
const UNAVAILABLE = "aria-disabled:cursor-not-allowed aria-disabled:opacity-50";

interface LaneQuestionsPanelProps {
  contextId: string;
  questions: SleepList<LaneQuestion[]>;
  /** Re-read the questions and the ledger. */
  onAnswered: () => Promise<void>;
  /** Re-read the jobs' state (after `not_private` / `not_writable`). */
  onStateStale?: () => Promise<void>;
}

export function LaneQuestionsPanel({
  contextId,
  questions,
  onAnswered,
  onStateStale,
}: LaneQuestionsPanelProps) {
  const t = useTranslations("sleepJobs");
  const tCommon = useTranslations("common");
  const locale = useLocale();
  const { user } = useAuth();
  const { toast } = useToast();
  const [pending, setPending] = useState<string | null>(null);
  const sectionRef = useRef<HTMLElement>(null);
  const headingRef = useRef<HTMLHeadingElement>(null);
  const yesButtons = useRef(new Map<string, HTMLButtonElement>());
  /** The question last answered and its place, until its call ended. */
  const answered = useRef<{ memoryId: string; index: number } | null>(null);

  const answer = async (
    question: LaneQuestion,
    index: number,
    value: LaneAnswer,
  ) => {
    if (pending !== null) return;
    answered.current = { memoryId: question.memory_id, index };
    setPending(question.memory_id);
    try {
      const status = await answerLaneQuestion(
        contextId,
        question.memory_id,
        value,
      );
      if (status === "recorded") {
        toast({
          title: tCommon("success"),
          description: t("answer.recorded"),
        });
        await onAnswered();
      } else if (KEEP_OPEN.has(status) || RELOAD.has(status)) {
        toast({
          title: t("answer.notRecorded"),
          description: t(`answer.${status}`),
        });
        if (RELOAD.has(status)) await onAnswered();
        if (STATE_STALE.has(status)) await onStateStale?.();
      } else {
        // failed, unconfirmed (never sent by this UI) or unknown.
        toast({
          title: tCommon("error"),
          description: t("answer.failed"),
          variant: "destructive",
        });
      }
    } catch (err: unknown) {
      toast({
        title: tCommon("error"),
        description: errorText(err, t("answer.failed")),
        variant: "destructive",
      });
    } finally {
      setPending(null);
    }
  };

  const list = questions.data;

  useEffect(() => {
    // After the call ended (and the list it re-read is in).
    const target = answered.current;
    if (pending !== null || target === null) return;
    answered.current = null;
    if (list === null || list.some((q) => q.memory_id === target.memoryId))
      return;
    // Only when the focus is still here (or was dropped with the row).
    const active = document.activeElement;
    if (
      active !== null &&
      active !== document.body &&
      !sectionRef.current?.contains(active)
    )
      return;
    const next = list[Math.min(target.index, list.length - 1)];
    (next
      ? yesButtons.current.get(next.memory_id)
      : headingRef.current
    )?.focus();
  }, [pending, list]);

  return (
    <section
      ref={sectionRef}
      aria-labelledby="sleep-questions-title"
      className="space-y-3"
    >
      <h3
        ref={headingRef}
        id="sleep-questions-title"
        tabIndex={-1}
        className="text-sm font-semibold focus:outline-none"
      >
        {t("ask.title")}
      </h3>
      {questions.error !== null ? (
        <ListError
          error={questions.error}
          onRetry={() => void questions.reload()}
        />
      ) : list === null ? (
        <ListLoading />
      ) : list.length === 0 ? (
        <EmptyState
          compact
          title={t("ask.emptyTitle")}
          description={t("ask.empty")}
        />
      ) : (
        <ul className="divide-y">
          {list.map((q, index) => {
            const busy = pending === q.memory_id;
            return (
              <li key={q.memory_id} className="space-y-2 py-3">
                <p className="text-sm font-medium">{q.question}</p>
                <blockquote className="border-l-2 pl-3 text-sm text-muted-foreground">
                  {q.about}
                </blockquote>
                {q.expires_at && (
                  <p className="text-xs text-muted-foreground">
                    {t("ask.openUntil", {
                      date: formatDateTime(
                        q.expires_at,
                        user?.timezone,
                        locale,
                      ),
                    })}
                  </p>
                )}
                <div className="flex items-center gap-2">
                  <Button
                    ref={(el) => {
                      if (el) yesButtons.current.set(q.memory_id, el);
                      else yesButtons.current.delete(q.memory_id);
                    }}
                    type="button"
                    size="sm"
                    aria-disabled={pending !== null || undefined}
                    className={UNAVAILABLE}
                    aria-label={t("ask.yesFor", { about: q.about })}
                    onClick={() => void answer(q, index, "yes")}
                  >
                    {t("ask.yes")}
                  </Button>
                  <Button
                    type="button"
                    size="sm"
                    variant="outline"
                    aria-disabled={pending !== null || undefined}
                    className={UNAVAILABLE}
                    aria-label={t("ask.noFor", { about: q.about })}
                    onClick={() => void answer(q, index, "no")}
                  >
                    {t("ask.no")}
                  </Button>
                  {busy && <InlineSpinner />}
                </div>
              </li>
            );
          })}
        </ul>
      )}
    </section>
  );
}
