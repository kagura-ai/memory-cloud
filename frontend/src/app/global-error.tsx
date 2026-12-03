"use client";

/**
 * Root error boundary (#3084).
 *
 * Rendered in place of the root layout when an error reaches it, so it brings
 * its own `<html>` and `<body>` and the global styles, and it cannot use the
 * providers the root layout mounts (i18n, auth). Its copy comes from the
 * message catalogs through a translator of its own, in the locale the app
 * stored in this browser, and in English when none can be read.
 */

import "./globals.css";
import { useSyncExternalStore } from "react";
import { createTranslator } from "next-intl";
import { ClientErrorFallback } from "@/components/common/ClientErrorFallback";
import { defaultLocale, getStoredLocale, type Locale } from "@/i18n/config";
import enMessages from "@/messages/en.json";
import jaMessages from "@/messages/ja.json";

const CATALOGS = { en: enMessages, ja: jaMessages } as const;

// The stored locale does not change while this page is shown.
const subscribe = () => () => {};

function storedLocale(): Locale {
  try {
    return getStoredLocale();
  } catch {
    return defaultLocale;
  }
}

export default function GlobalError({
  error,
  reset,
  retry,
}: {
  error: unknown;
  reset: () => void;
  /** Refreshes the router, then resets (absent in older framework versions). */
  retry?: () => void;
}) {
  // The server render and the first client render use the default locale;
  // the stored one follows without a hydration mismatch.
  const locale = useSyncExternalStore(
    subscribe,
    storedLocale,
    () => defaultLocale,
  );
  const t = createTranslator({
    locale,
    messages: CATALOGS[locale],
    namespace: "errors.boundary",
  });

  return (
    <html lang={locale}>
      <body className="bg-slate-50 px-6">
        <title>{t("title")}</title>
        <ClientErrorFallback
          error={error}
          reset={retry ?? reset}
          boundary="global"
          copy={{
            title: t("title"),
            description: t("description"),
            retry: t("retry"),
            reference: (digest) => t("reference", { digest }),
          }}
          extraAction={
            // A full page load: the router may be what failed.
            // eslint-disable-next-line @next/next/no-html-link-for-pages
            <a
              href="/"
              className="text-sm text-gray-700 underline underline-offset-2"
            >
              {t("home")}
            </a>
          }
        />
      </body>
    </html>
  );
}
