"use client";

/**
 * Referral dialog (#3310): the user's referral link, what both sides get, how
 * many referrals are used and the bonus earned so far. Every number comes from
 * `GET /referrals/me`, read each time the dialog opens.
 */

import { useEffect, useId, useState } from "react";
import { useLocale, useTranslations } from "next-intl";
import { AlertCircle, Check, Copy, ExternalLink } from "lucide-react";

import { Alert, AlertDescription } from "@/components/ui/alert";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { LoadingState } from "@/components/common/LoadingState";
import { useSystemInfo } from "@/hooks/useSystemFeatures";
import { getMyReferral, type ReferralSummary } from "@/lib/api/referrals";
import { referralLink } from "@/lib/auth/referralCode";
import { copyText } from "@/lib/utils/clipboard";
import { httpsHref } from "@/lib/utils/httpsHref";
import { cn, colors, typography } from "@/styles/design-tokens";

interface ReferralDialogProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
}

function Figure({ label, value }: { label: string; value: string }) {
  return (
    <div className="flex items-baseline justify-between gap-4">
      <dt className={typography.caption}>{label}</dt>
      <dd className={cn("shrink-0 font-medium tabular-nums", colors.text.primary)}>
        {value}
      </dd>
    </div>
  );
}

export function ReferralDialog({ open, onOpenChange }: ReferralDialogProps) {
  const t = useTranslations("referrals");
  const locale = useLocale();
  const helpHref = httpsHref(useSystemInfo()?.referral_help_url);
  const linkId = useId();
  const [summary, setSummary] = useState<ReferralSummary | null>(null);
  const [failed, setFailed] = useState(false);
  const [copied, setCopied] = useState(false);
  const [copyFailed, setCopyFailed] = useState(false);

  useEffect(() => {
    if (!open) return;
    let cancelled = false;
    setFailed(false);
    setCopied(false);
    setCopyFailed(false);
    getMyReferral().then(
      (next) => {
        if (!cancelled) setSummary(next);
      },
      () => {
        if (!cancelled) setFailed(true);
      },
    );
    return () => {
      cancelled = true;
    };
  }, [open]);

  useEffect(() => {
    if (!copied) return;
    const timer = setTimeout(() => setCopied(false), 2000);
    return () => clearTimeout(timer);
  }, [copied]);

  const link = summary ? referralLink(window.location.origin, summary.code) : "";
  const added = (amount: number) => `+${amount.toLocaleString(locale)}`;

  const handleCopy = async () => {
    try {
      await copyText(link);
      setCopied(true);
      setCopyFailed(false);
    } catch {
      setCopyFailed(true);
    }
  };

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent className="sm:max-w-[520px]">
        <DialogHeader>
          <DialogTitle>{t("dialog.title")}</DialogTitle>
          <DialogDescription>{t("dialog.description")}</DialogDescription>
        </DialogHeader>

        {summary ? (
          <div className="space-y-5">
            <div className="space-y-2">
              <Label htmlFor={linkId}>{t("dialog.linkLabel")}</Label>
              <div className="flex gap-2">
                <Input
                  id={linkId}
                  value={link}
                  readOnly
                  className="font-mono text-sm"
                  onFocus={(e) => e.currentTarget.select()}
                />
                <Button
                  onClick={() => void handleCopy()}
                  variant="outline"
                  className="shrink-0"
                >
                  {copied ? (
                    <Check className="mr-1 h-4 w-4" aria-hidden="true" />
                  ) : (
                    <Copy className="mr-1 h-4 w-4" aria-hidden="true" />
                  )}
                  {copied ? t("dialog.copied") : t("dialog.copy")}
                </Button>
              </div>
              {copyFailed && (
                <Alert variant="destructive">
                  <AlertCircle className="h-4 w-4" />
                  <AlertDescription>{t("dialog.copyFailed")}</AlertDescription>
                </Alert>
              )}
              {summary.remaining_grants <= 0 && (
                <p className={typography.caption}>{t("dialog.capReached")}</p>
              )}
            </div>

            {/* A deployment may reward one side only. */}
            {(summary.referee_reward_memories > 0 ||
              summary.referrer_reward_memories > 0) && (
              <section className="space-y-2">
                <h3 className={typography.label}>
                  {t("dialog.rewardsHeading")}
                </h3>
                <dl className="space-y-1">
                  {summary.referee_reward_memories > 0 && (
                    <Figure
                      label={t("dialog.rewardFriend")}
                      value={added(summary.referee_reward_memories)}
                    />
                  )}
                  {summary.referrer_reward_memories > 0 && (
                    <Figure
                      label={t("dialog.rewardYou")}
                      value={added(summary.referrer_reward_memories)}
                    />
                  )}
                </dl>
              </section>
            )}

            <section className="space-y-2">
              <h3 className={typography.label}>
                {t("dialog.standingHeading")}
              </h3>
              <dl className="space-y-1">
                <Figure
                  label={t("dialog.used")}
                  value={t("dialog.usedValue", {
                    used: summary.used_grants,
                    max: summary.max_grants,
                  })}
                />
                <Figure
                  label={t("dialog.earned")}
                  value={added(summary.earned_memories)}
                />
              </dl>
            </section>
          </div>
        ) : failed ? (
          <Alert variant="destructive">
            <AlertCircle className="h-4 w-4" />
            <AlertDescription>{t("dialog.loadFailed")}</AlertDescription>
          </Alert>
        ) : (
          <div data-testid="referral-loading">
            <LoadingState lines={3} />
          </div>
        )}

        {helpHref && (
          <a
            href={helpHref}
            target="_blank"
            rel="noopener noreferrer"
            className={cn(
              "inline-flex items-center gap-1 text-sm underline",
              colors.text.accent,
            )}
          >
            {t("dialog.learnMore")}
            <ExternalLink className="h-3 w-3" aria-hidden="true" />
          </a>
        )}
      </DialogContent>
    </Dialog>
  );
}
