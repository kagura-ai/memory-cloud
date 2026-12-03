"use client";

/**
 * Error boundary of the signed-in area (#3084).
 *
 * An exception thrown while a page of this area renders ends here instead of
 * on the framework's built-in page: the layout around it (sidebar, banners)
 * stays, the page offers a retry, and the error is recorded to the browser
 * console. The boundary does not cover the (authenticated) layout itself; an
 * error there reaches `app/global-error.tsx`.
 */

import { useTranslations } from "next-intl";
import { ClientErrorFallback } from "@/components/common/ClientErrorFallback";

export default function AuthenticatedError({
  error,
  reset,
  retry,
}: {
  error: unknown;
  reset: () => void;
  /** Refetches the segment, then resets (absent in older framework versions). */
  retry?: () => void;
}) {
  const t = useTranslations("errors.boundary");
  return (
    <ClientErrorFallback
      error={error}
      reset={retry ?? reset}
      boundary="segment"
      copy={{
        title: t("title"),
        description: t("description"),
        retry: t("retry"),
        reference: (digest) => t("reference", { digest }),
      }}
    />
  );
}
