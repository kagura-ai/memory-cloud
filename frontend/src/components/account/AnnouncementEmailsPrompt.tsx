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
 * - "Yes" / "No" record the answer (source `prompt`).
 * - Closing it without choosing (the close button, Escape, a click outside)
 *   records no answer.
 * - Either way the server marks the prompt as seen for the account, so it is
 *   not shown again, in this browser or another.
 *
 * Not shown while another step holds the account (updated terms, second-step
 * set-up, a pending workspace choice), on account settings (the same setting
 * is on that page), or on an arrival that opens its own dialog.
 */

import { useRef, useState } from "react";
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

/** Account settings hold the same setting. */
const PROFILE_PATH = "/profile";
/** Returning from a Slack install opens a dialog on this page. */
const CONNECTORS_PATH = "/workspace/integrations/connectors";

type Answer = "yes" | "no";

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
  const inFlight = useRef(false);
  const contentRef = useRef<HTMLDivElement>(null);

  const version = user?.announcement_prompt_version ?? null;
  const otherArrival =
    isApplicationReturnArrival(pathname, searchParams) ||
    (pathname === CONNECTORS_PATH && searchParams?.has("slack_install") === true);
  const open =
    !!user &&
    !!version &&
    closedFor !== user.id &&
    !user.terms_acceptance_required &&
    !user.mfa_enrolment_required &&
    !user.workspace_selection_required &&
    pathname !== PROFILE_PATH &&
    !otherArrival;

  if (!user || !version) return null;

  const dismiss = () => {
    if (inFlight.current) return;
    setClosedFor(user.id);
    setError(null);
    // Closing never waits and never fails visibly: no answer is recorded
    // either way, and if this request is lost the prompt may show once more.
    void closeAnnouncementPrompt("dismissed", null)
      .then(() => refetchUser())
      .catch(() => undefined);
  };

  const answer = async (choice: Answer) => {
    if (inFlight.current) return;
    inFlight.current = true;
    setSubmitting(choice);
    setError(null);
    try {
      await closeAnnouncementPrompt(choice, version);
      setClosedFor(user.id);
      toast({
        title: choice === "yes" ? tSettings("saved") : t("prompt.savedNo"),
      });
      void refetchUser();
    } catch (err) {
      if (err instanceof ApiError && err.status === 409) {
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
          <DialogDescription>{t("optIn")}</DialogDescription>
        </DialogHeader>
        {error && (
          <Alert variant="destructive">
            <AlertDescription>{error}</AlertDescription>
          </Alert>
        )}
        <p className="text-sm text-muted-foreground">{t("prompt.closeNote")}</p>
        <DialogFooter className="gap-2 sm:gap-0">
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
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
