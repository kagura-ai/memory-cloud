"use client";

/**
 * The one-time questions after sign-in: announcement emails (#3264) and
 * notices in AI tools (#3324). One dialog asks whatever is due.
 *
 * Shown in the signed-in layout while `/auth/me` carries the question's
 * version: `announcement_prompt_version` (offered, never answered) or
 * `mcp_notice_prompt_version` (offered, no answer to the current wording).
 * The texts are the sign-up checkbox's own sentence
 * (`announcementEmails.optIn`) and the account setting's description
 * (`profile.mcpNotices.description`). Notices are asked about only when the
 * version is the one of this bundle's copy: an outdated page never asks.
 *
 * One question due: two buttons of equal weight and nothing selected. Both
 * due: a section each with its own radio group, and one save button. Each
 * question goes to its own endpoint, so a failed request leaves only its own
 * question on screen.
 *
 * - "Yes" / "No" record the answer (source `prompt`); the toast names the
 *   account's answer as the server reports it (after an answer given
 *   elsewhere, a "no" still withdraws a "yes"; a late "yes" changes nothing).
 * - Closing it (the close button, Escape, a click outside) records no answer,
 *   also not one picked but not saved, nor does saving with a question left
 *   unanswered.
 * - Either way the server marks the question as seen for the account, so it
 *   is not shown again, in this browser or another (notices: until the
 *   wording changes). A close is noted in this
 *   browser before it is sent and the note is dropped once the server has
 *   it: a close the server never got keeps the question closed here and is
 *   sent again on the next page load.
 * - A 409 for changed wording (`ANNOUNCE-002`, `MCPNOTICE-006`) leaves only a
 *   reload: the text on screen is the old one, so neither answer may be sent
 *   with the new version. A 409 because the deployment stopped offering it
 *   (`ANNOUNCE-001`, `MCPNOTICE-005`) closes the question: there is nothing
 *   left to answer.
 *
 * Not shown while another step holds the account (updated terms, second-step
 * set-up, a pending workspace choice), on account settings (the same settings
 * are on that page), on an arrival that opens its own dialog, or while another
 * first-run dialog holds it closed (`announcementPromptHold`).
 */

import { useEffect, useId, useMemo, useRef, useState } from "react";
import { usePathname, useSearchParams } from "next/navigation";
import { useLocale, useTranslations } from "next-intl";
import { Mail, Megaphone } from "lucide-react";

import { Alert, AlertDescription } from "@/components/ui/alert";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { useAuth } from "@/contexts/AuthContext";
import { useToast } from "@/hooks/use-toast";
import { ApiError } from "@/lib/api/base";
import { closeAnnouncementPrompt } from "@/lib/api/announcementEmails";
import {
  closeMcpNoticePrompt,
  MCP_NOTICES_WORDING_VERSION,
} from "@/lib/api/mcpNotices";
import { isApplicationReturnArrival } from "@/lib/navigation/applicationReturn";
import { cn } from "@/lib/utils/cn";
import { useAnnouncementPromptHeld } from "./announcementPromptHold";

/** Account settings hold the same settings. */
const PROFILE_PATH = "/profile";
/** Returning from a Slack install opens a dialog on this page. */
const CONNECTORS_PATH = "/workspace/integrations/connectors";

type Answer = "yes" | "no";
type Question = "email" | "notices";

/** The 409 a "yes" gets when the deployment does not offer it. */
const NOT_OFFERED: Record<Question, string> = {
  email: "ANNOUNCE-001",
  notices: "MCPNOTICE-005",
};

interface QuestionState {
  /** Answered or closed in this page load. */
  closed: boolean;
  /** The wording changed while the dialog was open: only a reload is offered. */
  stale: boolean;
  error: string | null;
  /** The radio picked while both questions are on screen. */
  choice: Answer | null;
}

const UNTOUCHED: QuestionState = {
  closed: false,
  stale: false,
  error: null,
  choice: null,
};

type AccountState = Partial<Record<Question, QuestionState>> & {
  /** What was on screen at the last close, kept while the dialog fades out. */
  last?: Question[];
};

/** A close this browser has not yet confirmed with the server. */
function closedKey(question: Question, userId: string) {
  const prefix =
    question === "email" ? "announcementPrompt" : "mcpNoticesPrompt";
  return `${prefix}:${encodeURIComponent(userId)}:closed`;
}

/** The notices note names the wording, so a later wording is asked again. */
const CLOSE_NOTE: Record<Question, string> = {
  email: "1",
  notices: MCP_NOTICES_WORDING_VERSION,
};

function closeNoted(question: Question, userId: string): boolean {
  try {
    const note = localStorage.getItem(closedKey(question, userId));
    return question === "email"
      ? note !== null
      : note === CLOSE_NOTE[question];
  } catch {
    return false;
  }
}

function noteClose(question: Question, userId: string) {
  try {
    localStorage.setItem(closedKey(question, userId), CLOSE_NOTE[question]);
  } catch {
    /* Storage unavailable: the request alone records the close. */
  }
}

function dropCloseNote(question: Question, userId: string) {
  try {
    localStorage.removeItem(closedKey(question, userId));
  } catch {
    /* Nothing to drop. */
  }
}

export function AnnouncementEmailsPrompt() {
  const { user, refetchUser } = useAuth();
  const pathname = usePathname();
  const searchParams = useSearchParams();
  const t = useTranslations("announcementEmails");
  const locale = useLocale();
  const tSettings = useTranslations("profile.announcementEmails");
  const tNotices = useTranslations("profile.mcpNotices");
  const { toast } = useToast();
  const id = useId();
  // Per account: another account signing in in the same tab gets its own.
  const [accounts, setAccounts] = useState<Record<string, AccountState>>({});
  const [submitting, setSubmitting] = useState<Answer | "save" | null>(null);
  const inFlight = useRef(false);
  // A save left something on screen: move focus once its controls are back.
  const refocus = useRef(false);
  const contentRef = useRef<HTMLDivElement>(null);
  const reloadRef = useRef<HTMLButtonElement>(null);
  const saveRef = useRef<HTMLButtonElement>(null);
  const held = useAnnouncementPromptHeld();

  const userId = user?.id ?? null;
  const account = (userId && accounts[userId]) || {};
  const stateOf = (question: Question) => account[question] ?? UNTOUCHED;

  // Read once per account: a note another tab writes later must not take a
  // question, and its picked answer, off this screen.
  const noted = useMemo(
    () =>
      userId
        ? (["email", "notices"] as const).filter((q) => closeNoted(q, userId))
        : [],
    [userId],
  );

  const emailVersion = user?.announcement_prompt_version ?? null;
  const noticesVersion = user?.mcp_notice_prompt_version ?? null;
  const asked: Question[] = [];
  if (emailVersion) asked.push("email");
  // Once changed wording is on screen the refetched user names a version this
  // bundle does not have; its reload stays.
  if (
    noticesVersion &&
    (noticesVersion === MCP_NOTICES_WORDING_VERSION || stateOf("notices").stale)
  ) {
    asked.push("notices");
  }
  // Closes from an earlier page load the server may not have received.
  const pending = asked.filter((q) => noted.includes(q));
  const emailPending = pending.includes("email");
  const noticesPending = pending.includes("notices");
  const due = asked.filter((q) => !stateOf(q).closed && !pending.includes(q));

  const otherArrival =
    isApplicationReturnArrival(pathname, searchParams) ||
    (pathname === CONNECTORS_PATH && searchParams?.has("slack_install") === true);
  const open =
    !!user &&
    due.length > 0 &&
    !held &&
    !user.terms_acceptance_required &&
    !user.mfa_enrolment_required &&
    !user.workspace_selection_required &&
    pathname !== PROFILE_PATH &&
    !otherArrival;

  const patch = (
    forUser: string,
    changes: Partial<Record<Question, Partial<QuestionState>>>,
    last?: Question[],
  ) =>
    setAccounts((prev) => {
      const next: AccountState = { ...prev[forUser] };
      for (const question of Object.keys(changes) as Question[]) {
        next[question] = {
          ...(next[question] ?? UNTOUCHED),
          ...changes[question],
        };
      }
      if (last) next.last = last;
      return { ...prev, [forUser]: next };
    });

  // Closes sent in this page load, so the effect below sends none twice.
  const sent = useRef(new Set<string>());

  /** Report closes; drop this browser's note of each the server has. */
  const sendCloses = async (forUser: string, questions: Question[]) => {
    const received = await Promise.all(
      questions.map(async (question) => {
        sent.current.add(closedKey(question, forUser));
        try {
          if (question === "email") {
            await closeAnnouncementPrompt("dismissed", null);
          } else {
            await closeMcpNoticePrompt("dismissed");
          }
        } catch {
          // Kept closed here by the note; sent again on the next page load.
          return false;
        }
        // Still closed here until the refetched user arrives.
        patch(forUser, { [question]: { closed: true } });
        dropCloseNote(question, forUser);
        return true;
      }),
    );
    if (received.includes(true)) await refetchUser().catch(() => undefined);
  };

  // Send a close the server has not confirmed again, once per account and
  // page load. The note stays until the server has it.
  useEffect(() => {
    if (!userId) return;
    const unsent: Question[] = [];
    if (emailPending) unsent.push("email");
    if (noticesPending) unsent.push("notices");
    const questions = unsent.filter(
      (q) => !sent.current.has(closedKey(q, userId)),
    );
    if (questions.length > 0) void sendCloses(userId, questions);
    // sendCloses reads refs and the arguments only.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [emailPending, noticesPending, userId]);

  // The answer buttons are gone: move focus to the reload that replaced them.
  const anyStale = due.some((q) => stateOf(q).stale);
  useEffect(() => {
    if (anyStale) reloadRef.current?.focus();
  }, [anyStale]);

  useEffect(() => {
    if (submitting !== null || !refocus.current) return;
    refocus.current = false;
    (reloadRef.current ?? saveRef.current ?? contentRef.current)?.focus();
  }, [submitting]);

  if (!user || asked.length === 0) return null;

  /** Close without an answer. Closing never waits: the note keeps the
   * question closed in this browser until the server has the close. */
  const close = (questions: Question[]) => {
    for (const question of questions) noteClose(question, user.id);
    void sendCloses(user.id, questions);
  };

  const dismiss = () => {
    if (inFlight.current) return;
    patch(
      user.id,
      Object.fromEntries(due.map((q) => [q, { closed: true, error: null }])),
      due,
    );
    close(due);
  };

  /** Send one answer: what becomes of its question, and what to tell. */
  const send = async (
    question: Question,
    choice: Answer,
  ): Promise<{ change: Partial<QuestionState>; message?: string }> => {
    try {
      // The account's answer as the server reports it: a late "yes" leaves
      // an answer given elsewhere in place, a "no" always takes effect.
      let message: string;
      if (question === "email") {
        const result = await closeAnnouncementPrompt(choice, emailVersion);
        message = result.announcement_emails
          ? tSettings("saved")
          : t("prompt.savedNo");
      } else {
        const result = await closeMcpNoticePrompt(choice);
        message = result.mcp_notices
          ? tNotices("saved")
          : tNotices("prompt.savedNo");
      }
      return { change: { closed: true }, message };
    } catch (err) {
      if (!(err instanceof ApiError && err.status === 409)) {
        return { change: { error: t("prompt.failed") } };
      }
      if (err.error === NOT_OFFERED[question]) {
        // Nothing left to answer; the refetched user carries no version.
        return {
          change: { closed: true },
          message:
            question === "email"
              ? t("prompt.notOffered")
              : tNotices("notOfferedNow"),
        };
      }
      return { change: { stale: true, error: t("prompt.stale") } };
    }
  };

  /** Send the answers and close the questions left unanswered. */
  const submit = async (
    answers: Partial<Record<Question, Answer>>,
    by: Answer | "save",
  ) => {
    if (inFlight.current) return;
    inFlight.current = true;
    setSubmitting(by);
    const answered = due.filter((q) => answers[q]);
    const unanswered = due.filter((q) => !answers[q] && !stateOf(q).stale);
    patch(
      user.id,
      Object.fromEntries(answered.map((q) => [q, { error: null }])),
    );
    const results = await Promise.all(
      answered.map((q) => send(q, answers[q] as Answer)),
    );
    const changes: Partial<Record<Question, Partial<QuestionState>>> = {};
    answered.forEach((q, i) => (changes[q] = results[i].change));
    for (const q of unanswered) changes[q] = { closed: true };
    refocus.current = by === "save" && due.some((q) => !changes[q]?.closed);
    patch(user.id, changes, due);
    close(unanswered);
    // One toast shows at a time: two results share it.
    const [title, description] = results.flatMap((r) => r.message ?? []);
    if (title) toast(description ? { title, description } : { title });
    if (results.some((r) => r.change.closed || r.change.stale)) {
      void refetchUser();
    }
    inFlight.current = false;
    setSubmitting(null);
  };

  const copy = {
    email: {
      Icon: Mail,
      question: t("prompt.question"),
      text: t("optIn"),
      yes: t("prompt.yes"),
      no: t("prompt.no"),
      closeNote: t("prompt.closeNote"),
    },
    notices: {
      Icon: Megaphone,
      question: tNotices("prompt.question"),
      text: tNotices("description"),
      yes: tNotices("prompt.yes"),
      no: tNotices("prompt.no"),
      closeNote: tNotices("prompt.closeNote"),
    },
  };

  // While the dialog fades out it keeps what it showed.
  const shown = due.length > 0 ? due : (account.last ?? asked);
  const both = shown.length > 1;
  const only = shown[0];
  const testId = both
    ? "account-questions-prompt"
    : only === "email"
      ? "announcement-emails-prompt"
      : "mcp-notices-prompt";
  const { Icon } = copy[only];
  const { error, stale } = stateOf(only);
  const answerable = shown.filter((q) => !stateOf(q).stale);
  const picked = Object.fromEntries(
    answerable.flatMap((q) => {
      const { choice } = stateOf(q);
      return choice ? [[q, choice]] : [];
    }),
  ) as Partial<Record<Question, Answer>>;

  const reloadButton = (
    <Button
      ref={reloadRef}
      type="button"
      size="lg"
      className="h-11 w-full sm:h-10"
      onClick={() => window.location.reload()}
      data-testid={`${testId}-reload`}
    >
      {t("prompt.reload")}
    </Button>
  );

  return (
    <Dialog
      open={open}
      onOpenChange={(next) => {
        if (!next) dismiss();
      }}
    >
      {/* The panel takes focus (so Enter picks nothing) but draws no ring:
          the buttons and the close button keep theirs. */}
      <DialogContent
        ref={contentRef}
        tabIndex={-1}
        data-testid={testId}
        // The page's lang may not follow the UI language: tagging the panel
        // lets Japanese wrap between phrases (auto-phrase) and be read in
        // the right voice.
        lang={locale}
        className="max-h-[calc(100dvh-2rem)] w-[calc(100%-2rem)] gap-6 overflow-y-auto rounded-lg p-6 [word-break:auto-phrase] focus:outline-none sm:max-w-md sm:p-8"
        onOpenAutoFocus={(event) => {
          // Focus the dialog itself, so Enter on arrival picks no answer.
          event.preventDefault();
          contentRef.current?.focus();
        }}
      >
        {both ? (
          <>
            <DialogHeader className="space-y-0 text-left">
              <DialogTitle className="pr-6 text-lg leading-snug sm:text-xl">
                {t("prompt.bothTitle")}
              </DialogTitle>
            </DialogHeader>
            {shown.map((question) => {
              const { Icon: SectionIcon, ...text } = copy[question];
              const state = stateOf(question);
              const base = `${id}-${question}`;
              return (
                <div
                  key={question}
                  className="space-y-3 border-t pt-4"
                  data-testid={`${testId}-${question}`}
                >
                  <h3
                    id={`${base}-title`}
                    className="flex items-start gap-2 text-base font-semibold leading-snug"
                  >
                    <SectionIcon
                      aria-hidden="true"
                      className="mt-0.5 h-5 w-5 shrink-0 text-brand-green-700 dark:text-brand-green-300"
                    />
                    {text.question}
                  </h3>
                  <p
                    id={`${base}-text`}
                    className="text-pretty text-sm leading-relaxed"
                  >
                    {text.text}
                  </p>
                  {!state.stale && (
                    // Two equal answers, neither preselected.
                    <div
                      role="radiogroup"
                      aria-labelledby={`${base}-title`}
                      aria-describedby={`${base}-text`}
                      className="grid gap-3 min-[360px]:grid-cols-2"
                    >
                      {(["no", "yes"] as const).map((choice) => (
                        <label
                          key={choice}
                          className={cn(
                            "flex min-h-11 cursor-pointer items-center gap-2 rounded-md border px-3 py-2 text-sm font-medium has-[:focus-visible]:ring-2 has-[:focus-visible]:ring-ring has-[:focus-visible]:ring-offset-2 has-[:focus-visible]:ring-offset-background",
                            state.choice === choice
                              ? "border-primary bg-accent"
                              : "border-input",
                          )}
                        >
                          <input
                            type="radio"
                            name={base}
                            value={choice}
                            checked={state.choice === choice}
                            disabled={submitting !== null}
                            onChange={() =>
                              patch(user.id, { [question]: { choice } })
                            }
                            className="h-4 w-4 shrink-0 accent-primary focus:outline-none"
                          />
                          {text[choice]}
                        </label>
                      ))}
                    </div>
                  )}
                  {state.error && (
                    <Alert variant="destructive">
                      <AlertDescription>{state.error}</AlertDescription>
                    </Alert>
                  )}
                </div>
              );
            })}
            <DialogDescription className="text-pretty border-t pt-4 text-xs leading-relaxed">
              {t("prompt.bothNote")}
            </DialogDescription>
            <div className="flex flex-col gap-3">
              {answerable.length > 0 && (
                <Button
                  ref={saveRef}
                  type="button"
                  size="lg"
                  className="h-11 w-full sm:h-10"
                  disabled={
                    submitting !== null || Object.keys(picked).length === 0
                  }
                  aria-busy={submitting === "save"}
                  onClick={() => void submit(picked, "save")}
                  data-testid={`${testId}-save`}
                >
                  {t("prompt.save")}
                </Button>
              )}
              {answerable.length < shown.length && reloadButton}
            </div>
          </>
        ) : (
          <>
            <DialogHeader className="items-start gap-3 space-y-0 text-left">
              <span
                aria-hidden="true"
                data-testid={`${testId}-icon`}
                className="flex h-12 w-12 shrink-0 items-center justify-center rounded-full bg-brand-green-100 text-brand-green-700 dark:bg-brand-green-500/15 dark:text-brand-green-300"
              >
                <Icon className="h-6 w-6" />
              </span>
              <DialogTitle className="text-lg leading-snug sm:text-xl">
                {copy[only].question}
              </DialogTitle>
              {/* Both sentences describe the dialog: what closing it does is
                  read out on open with the question. The sentence agreed to is
                  body text; the close note is the small print under a hairline. */}
              <DialogDescription asChild>
                <div className="w-full space-y-4">
                  <p className="text-pretty text-base leading-relaxed text-foreground">
                    {copy[only].text}
                  </p>
                  <p className="text-pretty border-t pt-4 text-xs leading-relaxed text-muted-foreground">
                    {copy[only].closeNote}
                  </p>
                </div>
              </DialogDescription>
            </DialogHeader>
            {error && (
              <Alert variant="destructive">
                <AlertDescription>{error}</AlertDescription>
              </Alert>
            )}
            {stale ? (
              reloadButton
            ) : (
              // Two equal answers: same variant and size, one row on wide
              // screens; stacked like other dialogs' footers on narrow ones.
              <div className="flex flex-col-reverse gap-3 sm:grid sm:grid-cols-2">
                <Button
                  type="button"
                  variant="outline"
                  size="lg"
                  className="h-11 w-full px-4 sm:h-10"
                  disabled={submitting !== null}
                  aria-busy={submitting === "no"}
                  onClick={() => void submit({ [only]: "no" }, "no")}
                  data-testid={`${testId}-no`}
                >
                  {copy[only].no}
                </Button>
                <Button
                  type="button"
                  variant="outline"
                  size="lg"
                  className="h-11 w-full px-4 sm:h-10"
                  disabled={submitting !== null}
                  aria-busy={submitting === "yes"}
                  onClick={() => void submit({ [only]: "yes" }, "yes")}
                  data-testid={`${testId}-yes`}
                >
                  {copy[only].yes}
                </Button>
              </div>
            )}
          </>
        )}
      </DialogContent>
    </Dialog>
  );
}
