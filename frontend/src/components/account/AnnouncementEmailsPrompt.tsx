"use client";

/**
 * The one-time question about announcement emails (#3264).
 *
 * Shown in the signed-in layout to an account that never answered (no
 * consent from sign-up, account settings or an unsubscribe link) while the
 * deployment offers announcement emails: `/auth/me` then carries
 * `announcement_prompt_version`. The question is the sign-up checkbox's own
 * sentence (`announcementEmails.optIn`), with two buttons of equal weight and
 * nothing selected.
 *
 * - "Yes" / "No" record the answer (source `prompt`); the toast names the
 *   account's answer as the server reports it (after an answer given
 *   elsewhere, a "no" still withdraws a "yes"; a late "yes" changes nothing).
 * - Closing it without choosing (the close button, Escape, a click outside)
 *   records no answer.
 * - Either way the server marks the prompt as seen for the account, so it is
 *   not shown again, in this browser or another. A close is noted in this
 *   browser before it is sent and the note is dropped once the server has
 *   it: a close the server never got keeps the prompt closed here and is
 *   sent again on the next page load.
 * - A 409 for changed wording (`ANNOUNCE-002`) leaves only a reload: the
 *   sentence on screen is the old one, so neither answer may be sent with the
 *   new version. A 409 because the deployment stopped offering the emails
 *   (`ANNOUNCE-001`) closes the prompt: there is nothing left to answer.
 *
 * Not shown while another step holds the account (updated terms, second-step
 * set-up, a pending workspace choice), on account settings (the same setting
 * is on that page), on an arrival that opens its own dialog, or while another
 * first-run dialog holds it closed (`announcementPromptHold`).
 */

import { useEffect, useRef, useState } from "react";
import { usePathname, useSearchParams } from "next/navigation";
import { useLocale, useTranslations } from "next-intl";
import { Mail } from "lucide-react";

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
import { isApplicationReturnArrival } from "@/lib/navigation/applicationReturn";
import { useAnnouncementPromptHeld } from "./announcementPromptHold";

/** Account settings hold the same setting. */
const PROFILE_PATH = "/profile";
/** Returning from a Slack install opens a dialog on this page. */
const CONNECTORS_PATH = "/workspace/integrations/connectors";

type Answer = "yes" | "no";

/** The 409 a "yes" gets when the deployment does not offer the emails. */
const NOT_OFFERED = "ANNOUNCE-001";

/** A close this browser has not yet confirmed with the server. */
function closedKey(userId: string) {
  return `announcementPrompt:${encodeURIComponent(userId)}:closed`;
}

function closeNoted(userId: string): boolean {
  try {
    return localStorage.getItem(closedKey(userId)) !== null;
  } catch {
    return false;
  }
}

function noteClose(userId: string) {
  try {
    localStorage.setItem(closedKey(userId), "1");
  } catch {
    /* Storage unavailable: the request alone records the close. */
  }
}

function dropCloseNote(userId: string) {
  try {
    localStorage.removeItem(closedKey(userId));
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
  const { toast } = useToast();
  // The account whose prompt was closed in this page load (another account
  // signing in in the same tab gets its own).
  const [closedFor, setClosedFor] = useState<string | null>(null);
  const [submitting, setSubmitting] = useState<Answer | null>(null);
  const [error, setError] = useState<string | null>(null);
  // The wording changed while the dialog was open: only a reload is offered.
  const [stale, setStale] = useState(false);
  const inFlight = useRef(false);
  const contentRef = useRef<HTMLDivElement>(null);
  const reloadRef = useRef<HTMLButtonElement>(null);
  const held = useAnnouncementPromptHeld();

  const version = user?.announcement_prompt_version ?? null;
  const userId = user?.id ?? null;
  // A close from an earlier page load the server may not have received.
  const closePending = !!userId && !!version && closeNoted(userId);
  const otherArrival =
    isApplicationReturnArrival(pathname, searchParams) ||
    (pathname === CONNECTORS_PATH && searchParams?.has("slack_install") === true);
  const open =
    !!user &&
    !!version &&
    closedFor !== user.id &&
    !closePending &&
    !held &&
    !user.terms_acceptance_required &&
    !user.mfa_enrolment_required &&
    !user.workspace_selection_required &&
    pathname !== PROFILE_PATH &&
    !otherArrival;

  // Send a close the server has not confirmed again, once per account and
  // page load. The note stays until the server has it.
  const resent = useRef<string | null>(null);
  useEffect(() => {
    if (!closePending || !userId || resent.current === userId) return;
    resent.current = userId;
    void sendClose(userId, refetchUser);
  }, [closePending, userId, refetchUser]);

  // The answer buttons are gone: move focus to the reload that replaced them.
  useEffect(() => {
    if (stale) reloadRef.current?.focus();
  }, [stale]);

  if (!user || !version) return null;

  const dismiss = () => {
    if (inFlight.current) return;
    setClosedFor(user.id);
    setError(null);
    // Closing never waits: no answer is recorded either way. The note keeps
    // the prompt closed in this browser until the server has the close.
    noteClose(user.id);
    resent.current = user.id;
    void sendClose(user.id, refetchUser);
  };

  const answer = async (choice: Answer) => {
    if (inFlight.current) return;
    inFlight.current = true;
    setSubmitting(choice);
    setError(null);
    try {
      const result = await closeAnnouncementPrompt(choice, version);
      setClosedFor(user.id);
      // The account's answer as the server reports it: a late "yes" leaves
      // an answer given elsewhere in place, a "no" always takes effect.
      toast({
        title: result.announcement_emails
          ? tSettings("saved")
          : t("prompt.savedNo"),
      });
      void refetchUser();
    } catch (err) {
      if (err instanceof ApiError && err.status === 409) {
        if (err.error === NOT_OFFERED) {
          // Nothing left to answer; the refetched user carries no version.
          setClosedFor(user.id);
          toast({ title: t("prompt.notOffered") });
        } else {
          setStale(true);
          setError(t("prompt.stale"));
        }
        void refetchUser();
      } else {
        setError(t("prompt.failed"));
      }
    } finally {
      inFlight.current = false;
      setSubmitting(null);
    }
  };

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
        data-testid="announcement-emails-prompt"
        // The page's lang may not follow the UI language: tagging the panel
        // lets Japanese wrap between phrases (auto-phrase) and be read in
        // the right voice.
        lang={locale}
        className="w-[calc(100%-2rem)] gap-6 rounded-lg p-6 [word-break:auto-phrase] focus:outline-none sm:max-w-md sm:p-8"
        onOpenAutoFocus={(event) => {
          // Focus the dialog itself, so Enter on arrival picks no answer.
          event.preventDefault();
          contentRef.current?.focus();
        }}
      >
        <DialogHeader className="items-start gap-3 space-y-0 text-left">
          <span
            aria-hidden="true"
            data-testid="announcement-emails-prompt-icon"
            className="flex h-12 w-12 shrink-0 items-center justify-center rounded-full bg-brand-green-100 text-brand-green-700 dark:bg-brand-green-500/15 dark:text-brand-green-300"
          >
            <Mail className="h-6 w-6" />
          </span>
          <DialogTitle className="text-lg leading-snug sm:text-xl">
            {t("prompt.question")}
          </DialogTitle>
          {/* Both sentences describe the dialog: what closing it does is
              read out on open with the question. The sentence agreed to is
              body text; the close note is the small print under a hairline. */}
          <DialogDescription asChild>
            <div className="w-full space-y-4">
              <p className="text-pretty text-base leading-relaxed text-foreground">
                {t("optIn")}
              </p>
              <p className="text-pretty border-t pt-4 text-xs leading-relaxed text-muted-foreground">
                {t("prompt.closeNote")}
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
          <Button
            ref={reloadRef}
            type="button"
            size="lg"
            className="h-11 w-full sm:h-10"
            onClick={() => window.location.reload()}
            data-testid="announcement-emails-prompt-reload"
          >
            {t("prompt.reload")}
          </Button>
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
              onClick={() => void answer("no")}
              data-testid="announcement-emails-prompt-no"
            >
              {t("prompt.no")}
            </Button>
            <Button
              type="button"
              variant="outline"
              size="lg"
              className="h-11 w-full px-4 sm:h-10"
              disabled={submitting !== null}
              aria-busy={submitting === "yes"}
              onClick={() => void answer("yes")}
              data-testid="announcement-emails-prompt-yes"
            >
              {t("prompt.yes")}
            </Button>
          </div>
        )}
      </DialogContent>
    </Dialog>
  );
}

/** Report a close; drop this browser's note once the server has it. */
async function sendClose(
  userId: string,
  refetchUser: () => Promise<unknown>,
): Promise<void> {
  try {
    await closeAnnouncementPrompt("dismissed", null);
  } catch {
    // Kept closed here by the note; sent again on the next page load.
    return;
  }
  dropCloseNote(userId);
  await refetchUser().catch(() => undefined);
}
