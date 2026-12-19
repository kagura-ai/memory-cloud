"use client";

/**
 * The welcome dialog's first two screens (#2701), shown before the optional
 * in-app practice in OnboardingCard: the user's language and timezone, then
 * connecting an AI chat client over MCP — how the product is actually used.
 * The connection screen is the per-client steps the Integrations card shows
 * (#3247); a tab shows the deployment's plain MCP URL only where its steps
 * need it, never a `?context=` URL (#3256).
 */

import Link from "next/link";
import { PluginGuideLink } from "@/components/common/PluginGuideLink";
import { ClientConnectionSteps } from "@/components/credentials/ClientConnectionSteps";
import { useId, useState } from "react";
import { useTranslations } from "next-intl";
import { ArrowRight } from "lucide-react";
import { useAuth } from "@/contexts/AuthContext";
import {
  defaultLocale,
  localeNames,
  locales,
  useLocale,
  type Locale,
} from "@/i18n";
import { saveUserPreferences } from "@/lib/auth/saveUserPreferences";
import { browserTimezone, timezoneOptions } from "@/lib/utils/datetime";
import { Alert, AlertDescription } from "@/components/ui/alert";
import { Button } from "@/components/ui/button";
import { Label } from "@/components/ui/label";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import { InlineSpinner } from "@/components/common/LoadingState";

/** The connection card on the Integrations entry, with the per-client steps. */
export const MCP_CONNECTION_HREF = "/workspace/integrations#mcp-connection";

/** The timezone a new account starts with (backend column default). */
const DEFAULT_TIMEZONE = "UTC";

/** The first of the browser's preferred languages the app offers, else null. */
export function browserLocale(): Locale | null {
  try {
    const preferred = navigator.languages?.length
      ? navigator.languages
      : [navigator.language];
    for (const tag of preferred) {
      const match = locales.find(
        (locale) => locale === tag?.toLowerCase().split("-")[0],
      );
      if (match) return match;
    }
  } catch {
    // No navigator (SSR): nothing detected.
  }
  return null;
}

/**
 * The values the screen starts with. A value the user already chose (anything
 * but the account defaults) wins over the browser, so saving never overwrites
 * it; the browser fills in only what was never set.
 */
function initialPreferences(
  saved: { locale?: string | null; timezone?: string | null } | null,
  uiLocale: Locale,
) {
  const browserLanguage = browserLocale();
  const browserZone = browserTimezone();
  const savedLanguage = locales.find((locale) => locale === saved?.locale);
  const savedZone = saved?.timezone || null;
  const keepLanguage =
    savedLanguage !== undefined && savedLanguage !== defaultLocale;
  const keepZone = savedZone !== null && savedZone !== DEFAULT_TIMEZONE;
  return {
    language: keepLanguage
      ? savedLanguage
      : (browserLanguage ?? savedLanguage ?? uiLocale),
    timezone: keepZone
      ? savedZone
      : (browserZone ?? savedZone ?? DEFAULT_TIMEZONE),
    detected:
      (!keepLanguage && browserLanguage !== null) ||
      (!keepZone && browserZone !== null),
  };
}

export function PreferencesStep({
  onDone,
  onBusyChange,
}: {
  onDone: () => void;
  /** True while the save is in flight, so the dialog cannot close under it. */
  onBusyChange?: (busy: boolean) => void;
}) {
  const t = useTranslations("onboarding");
  const { user, refetchUser } = useAuth();
  const { locale: uiLocale, setLocale } = useLocale();
  const languageId = useId();
  const timezoneId = useId();
  const [initial] = useState(() => initialPreferences(user, uiLocale));
  const [language, setLanguage] = useState<Locale>(initial.language);
  const [timezone, setTimezone] = useState(initial.timezone);
  const [busy, setBusy] = useState(false);
  const [failed, setFailed] = useState(false);
  // The common list, plus the starting zone when it is not on it (a saved or
  // detected zone such as Europe/Berlin), so it is never swapped for UTC.
  const [zones] = useState(() => timezoneOptions(initial.timezone));

  const save = async () => {
    setBusy(true);
    setFailed(false);
    onBusyChange?.(true);
    try {
      await saveUserPreferences({ locale: language, timezone }, refetchUser, setLocale);
      onDone();
    } catch {
      setFailed(true);
      setBusy(false);
    } finally {
      onBusyChange?.(false);
    }
  };

  return (
    <div className="space-y-4">
      <div>
        <h3 className="font-semibold">{t("prefs.title")}</h3>
        <p className="text-sm text-muted-foreground">{t("prefs.body")}</p>
      </div>
      {failed && (
        <Alert variant="destructive">
          <AlertDescription>{t("prefs.saveFailed")}</AlertDescription>
        </Alert>
      )}
      <div className="space-y-2">
        <Label htmlFor={languageId}>{t("prefs.language")}</Label>
        <Select
          value={language}
          onValueChange={(value) => setLanguage(value as Locale)}
        >
          <SelectTrigger id={languageId} className="w-full sm:max-w-sm">
            <SelectValue />
          </SelectTrigger>
          <SelectContent>
            {locales.map((locale) => (
              <SelectItem key={locale} value={locale}>
                {localeNames[locale]}
              </SelectItem>
            ))}
          </SelectContent>
        </Select>
      </div>
      <div className="space-y-2">
        <Label htmlFor={timezoneId}>{t("prefs.timezone")}</Label>
        <Select value={timezone} onValueChange={setTimezone}>
          <SelectTrigger id={timezoneId} className="w-full sm:max-w-sm">
            <SelectValue />
          </SelectTrigger>
          <SelectContent>
            {zones.map((tz) => (
              <SelectItem key={tz.value} value={tz.value}>
                {tz.label}
              </SelectItem>
            ))}
          </SelectContent>
        </Select>
      </div>
      {initial.detected && (
        <p className="text-xs text-muted-foreground">{t("prefs.detected")}</p>
      )}
      <div className="flex flex-wrap gap-2">
        <Button onClick={save} disabled={busy}>
          {busy && <InlineSpinner />}
          {t("prefs.save")}
          <ArrowRight className="ml-2 h-4 w-4" />
        </Button>
        <Button variant="outline" onClick={onDone} disabled={busy}>
          {t("prefs.skip")}
        </Button>
      </div>
    </div>
  );
}

export function ChatStep({
  onNext,
  onLater,
}: {
  onNext: () => void;
  /** "Do this later": the step counts as done; the steps stay on Integrations. */
  onLater: () => void;
}) {
  const t = useTranslations("onboarding");

  return (
    <div className="space-y-4">
      <div>
        <h3 className="font-semibold">{t("chat.title")}</h3>
        <p className="text-sm text-muted-foreground">{t("chat.body")}</p>
      </div>
      {/* #3256: no URL box of its own; a tab shows the plain MCP URL where its
          steps need one, and a failed copy stays in the dialog. */}
      <ClientConnectionSteps showUrl />
      {/* Following it leaves the screen due: onboarding shows it again on the
          next visit until "Next" or "Do this later". */}
      <Link
        href={MCP_CONNECTION_HREF}
        className="inline-block text-sm text-primary underline"
      >
        {t("chat.guide")}
      </Link>
      <PluginGuideLink />
      <div className="space-y-2">
        <div className="flex flex-wrap gap-2">
          <Button onClick={onNext}>
            {t("chat.next")}
            <ArrowRight className="ml-2 h-4 w-4" />
          </Button>
          <Button variant="outline" onClick={onLater}>
            {t("chat.later")}
          </Button>
        </div>
        <p className="text-xs text-muted-foreground">{t("chat.laterHint")}</p>
      </div>
    </div>
  );
}
