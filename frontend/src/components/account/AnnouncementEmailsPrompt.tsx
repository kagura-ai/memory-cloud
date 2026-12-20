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
 * - A 409 for changed wording leaves only a reload: the sentence on screen is
 *   the old one, so neither answer may be sent with the new version.
 *
 * Not shown while another step holds the account (updated terms, second-step
 * set-up, a pending workspace choice), on account settings (the same setting
 * is on that page), on an arrival that opens its own dialog, or while another
 * first-run dialog holds it closed (`announcementPromptHold`).
 */

import { useEffect, useRef, useState } from "react";
import { usePathname, useSearchParams } from "next/navigation";
import { useTranslations } from "next-intl";

import { Alert, AlertDescription } from "@/components/ui/alert";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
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
        setStale(true);
        setError(t("prompt.stale"));
        // The deployment may have stopped offering them: the refetched user
        // then carries no version and the prompt closes.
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
      <DialogContent
        ref={contentRef}
        tabIndex={-1}
        data-testid="announcement-emails-prompt"
        onOpenAutoFocus={(event) => {
          // Focus the dialog itself, so Enter on arrival picks no answer.
          event.preventDefault();
          contentRef.current?.focus();
        }}
      >
        <DialogHeader>
          <DialogTitle>{t("prompt.title")}</DialogTitle>
          {/* Both sentences describe the dialog: what closing it does is
              read out on open with the question. */}
          <DialogDescription asChild>
            <div className="space-y-2">
              <p>{t("optIn")}</p>
              <p>{t("prompt.closeNote")}</p>
            </div>
          </DialogDescription>
        </DialogHeader>
        {error && (
          <Alert variant="destructive">
            <AlertDescription>{error}</AlertDescription>
          </Alert>
        )}
        <DialogFooter className="gap-2 sm:gap-0">
          {stale ? (
            <Button
              ref={reloadRef}
              type="button"
              onClick={() => window.location.reload()}
              data-testid="announcement-emails-prompt-reload"
            >
              {t("prompt.reload")}
            </Button>
          ) : (
            <>
              <Button
                type="button"
                variant="outline"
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
                disabled={submitting !== null}
                aria-busy={submitting === "yes"}
                onClick={() => void answer("yes")}
                data-testid="announcement-emails-prompt-yes"
              >
                {t("prompt.yes")}
              </Button>
            </>
          )}
        </DialogFooter>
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
