"use client";

/**
 * Sleep's open questions (#3245): each with the server's question, the head
 * of the memory's summary, until when it is open, and Yes / No.
 *
 * The person answers here at the keyboard, so the call is confirmed by the
 * user (the server records a browser session as `web`, a firm answer). Each
 * answer status gets its own message; `busy` and `no_room` leave the
 * question open to answer again.
 */

import { useState } from "react";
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

interface LaneQuestionsPanelProps {
  contextId: string;
  questions: SleepList<LaneQuestion[]>;
  /** Re-read the questions and the ledger. */
  onAnswered: () => Promise<void>;
}

export function LaneQuestionsPanel({
  contextId,
  questions,
  onAnswered,
}: LaneQuestionsPanelProps) {
  const t = useTranslations("sleepJobs");
  const tCommon = useTranslations("common");
  const locale = useLocale();
  const { user } = useAuth();
  const { toast } = useToast();
  const [pending, setPending] = useState<string | null>(null);

  const answer = async (question: LaneQuestion, value: LaneAnswer) => {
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

  return (
    <section aria-labelledby="sleep-questions-title" className="space-y-3">
      <h3 id="sleep-questions-title" className="text-sm font-semibold">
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
          {list.map((q) => {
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
                    type="button"
                    size="sm"
                    disabled={pending !== null}
                    aria-label={t("ask.yesFor", { about: q.about })}
                    onClick={() => void answer(q, "yes")}
                  >
                    {t("ask.yes")}
                  </Button>
                  <Button
                    type="button"
                    size="sm"
                    variant="outline"
                    disabled={pending !== null}
                    aria-label={t("ask.noFor", { about: q.about })}
                    onClick={() => void answer(q, "no")}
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
