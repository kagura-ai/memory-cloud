"use client";

/**
 * ContextUseChoice (#3326): what a context is for, as one radio group with
 * the values the choice sets. Used by onboarding and the advanced create
 * dialog; the caller owns the value and applies it (lib/contextUses.ts).
 *
 * A use the member may not create stays listed, disabled, with the reason:
 * private contexts take the workspace owner, shared ones the plan
 * (`shared_contexts`). While the plan is still unknown the shared use is
 * inert and silent, as in ContextPrivacyChoice. The reason is one line: the
 * create dialog's privacy choice carries the full notice and its upgrade link.
 */

import { useId, type ReactNode } from "react";
import { useTranslations } from "next-intl";

import { featureGateText } from "@/components/common/FeatureGateNotice";
import { Badge } from "@/components/ui/badge";
import { Label } from "@/components/ui/label";
import { Switch } from "@/components/ui/switch";
import {
  CONTEXT_USE_PRESETS,
  CONTEXT_USES,
  type ContextUse,
} from "@/lib/contextUses";
import { isBlocked, type FeatureGate } from "@/lib/gates/featureGates";
import { cn } from "@/lib/utils/cn";

/** The texts of a use, in the person's language. */
export function useContextUseText() {
  const t = useTranslations("contexts");
  // Literal keys: the message-orphan scan cannot follow a computed key.
  return {
    label: (use: ContextUse) => {
      switch (use) {
        case "personal":
          return t("use.personal");
        case "work":
          return t("use.work");
        case "team":
          return t("use.team");
      }
    },
    description: (use: ContextUse) => {
      switch (use) {
        case "personal":
          return t("use.personalDescription");
        case "work":
          return t("use.workDescription");
        case "team":
          return t("use.teamDescription");
      }
    },
    guide: (use: ContextUse) => {
      switch (use) {
        case "personal":
          return t("use.personalGuide");
        case "work":
          return t("use.workGuide");
        case "team":
          return t("use.teamGuide");
      }
    },
  };
}

/** May this member create a context for `use`? Unknown counts as no. */
export function contextUseAllowed(
  use: ContextUse,
  mayCreatePrivate: boolean,
  shared: FeatureGate,
): boolean {
  return CONTEXT_USE_PRESETS[use].is_private
    ? mayCreatePrivate
    : shared.state === "allowed";
}

export interface ContextUseChoiceProps {
  question: string;
  value: ContextUse | null;
  onChange: (use: ContextUse | null) => void;
  /** Personal use: the switch for memories about the user. */
  aboutYou: boolean;
  onAboutYouChange: (on: boolean) => void;
  /** The member is the workspace owner. */
  mayCreatePrivate: boolean;
  /** `useFeatureGate("shared_contexts")`. */
  shared: FeatureGate;
  /** List "no choice" as an option (the create form). */
  withNone?: boolean;
  /** Show the usage guide text; off where the form has it in a field. */
  showGuide?: boolean;
  /**
   * What the choice did to the form's own guide field ("" for nothing);
   * announced to screen readers. Left out where the form has no such field.
   */
  guideNote?: string;
  disabled?: boolean;
}

export function ContextUseChoice({
  question,
  value,
  onChange,
  aboutYou,
  onAboutYouChange,
  mayCreatePrivate,
  shared,
  withNone,
  showGuide,
  guideNote,
  disabled,
}: ContextUseChoiceProps) {
  const t = useTranslations("contexts");
  const tGate = useTranslations("gate");
  const text = useContextUseText();
  const id = useId();

  const card = (
    option: ContextUse | null,
    title: string,
    description: string | null,
    refusal: ReactNode = null,
    allowed = true,
    planBadge: string | null = null,
  ) => {
    const key = option ?? "none";
    return (
      <label
        key={key}
        className={cn(
          "flex items-start gap-3 rounded-md border-2 p-3",
          value === option && allowed
            ? "border-primary bg-primary/5"
            : "border-border",
          allowed && !disabled ? "cursor-pointer" : "cursor-not-allowed",
        )}
      >
        <input
          type="radio"
          name={`${id}-use`}
          value={key}
          checked={value === option}
          onChange={() => onChange(option)}
          disabled={disabled || !allowed}
          aria-labelledby={`${id}-${key}-title`}
          aria-describedby={
            [
              description ? `${id}-${key}-description` : null,
              refusal || planBadge ? `${id}-${key}-refusal` : null,
            ]
              .filter(Boolean)
              .join(" ") || undefined
          }
          className="mt-1 shrink-0"
        />
        <div className="min-w-0 flex-1 space-y-1">
          <div className="flex flex-wrap items-center gap-2">
            <span
              id={`${id}-${key}-title`}
              className={cn("text-sm font-medium", !allowed && "opacity-60")}
            >
              {title}
            </span>
            {planBadge && (
              <Badge
                id={`${id}-${key}-refusal`}
                variant="outline"
                className="text-xs"
              >
                {planBadge}
              </Badge>
            )}
          </div>
          {description && (
            <span
              id={`${id}-${key}-description`}
              className="block text-xs text-muted-foreground"
            >
              {description}
            </span>
          )}
          {refusal}
        </div>
      </label>
    );
  };

  /** The plan the choice starts from, next to its name. */
  const planBadgeOf = (use: ContextUse): string | null =>
    !CONTEXT_USE_PRESETS[use].is_private &&
    shared.state === "plan" &&
    shared.planLabel
      ? t("use.planFrom", { plan: shared.planLabel })
      : null;

  const refusalOf = (use: ContextUse): ReactNode => {
    if (CONTEXT_USE_PRESETS[use].is_private) {
      return mayCreatePrivate ? null : (
        <div id={`${id}-${use}-refusal`} className="text-xs">
          <Badge variant="outline" className="mr-1 text-xs">
            {t("ownerOnly")}
          </Badge>
          {t("onlyOwnersCanCreatePrivate")}
        </div>
      );
    }
    return isBlocked(shared) && !planBadgeOf(use) ? (
      <p id={`${id}-${use}-refusal`} className="text-xs">
        {featureGateText(shared, tGate)?.hint}
      </p>
    ) : null;
  };

  const shown =
    value && contextUseAllowed(value, mayCreatePrivate, shared) ? value : null;
  const preset = shown ? CONTEXT_USE_PRESETS[shown] : null;

  return (
    <div className="space-y-3">
      <fieldset
        className="min-w-0 space-y-2"
        aria-describedby={`${id}-note`}
      >
        <legend className="mb-1 text-sm font-medium">{question}</legend>
        <p id={`${id}-note`} className="text-xs text-muted-foreground">
          {t("use.note")}
        </p>
        {withNone && card(null, t("use.none"), null)}
        {CONTEXT_USES.map((use) =>
          card(
            use,
            text.label(use),
            text.description(use),
            refusalOf(use),
            contextUseAllowed(use, mayCreatePrivate, shared),
            planBadgeOf(use),
          ),
        )}
      </fieldset>
      {shown && preset && (
        <div
          role="group"
          aria-labelledby={`${id}-sets`}
          className="space-y-3 rounded-md border bg-muted/30 p-3 text-sm"
        >
          <p id={`${id}-sets`} className="font-medium">
            {t("use.sets")}
          </p>
          <p>
            {t("privacy")}:{" "}
            {preset.is_private ? t("privateOption") : t("sharedOption")}
          </p>
          {preset.offers_about_you ? (
            <div className="flex items-start justify-between gap-3">
              <div className="min-w-0 space-y-1">
                <Label htmlFor={`${id}-about-you`}>{t("use.aboutYou")}</Label>
                <p
                  id={`${id}-about-you-help`}
                  className="text-xs text-muted-foreground"
                >
                  {t("use.aboutYouDescription")}
                </p>
              </div>
              <Switch
                id={`${id}-about-you`}
                checked={aboutYou}
                onCheckedChange={onAboutYouChange}
                disabled={disabled}
                aria-describedby={`${id}-about-you-help`}
              />
            </div>
          ) : (
            <p>
              {t("use.aboutYou")}: {t("use.off")}
            </p>
          )}
          {showGuide && (
            <div className="space-y-1">
              <p>{t("use.guideLabel")}</p>
              <p className="whitespace-pre-line text-xs text-muted-foreground">
                {text.guide(shown)}
              </p>
            </div>
          )}
        </div>
      )}
      {/* Always rendered: a live region must exist before its text changes. */}
      {guideNote !== undefined && (
        <p
          aria-live="polite"
          className={guideNote ? "text-xs text-muted-foreground" : "sr-only"}
        >
          {guideNote}
        </p>
      )}
    </div>
  );
}
