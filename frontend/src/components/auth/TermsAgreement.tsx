"use client";

/**
 * The terms-of-service checkbox shared by /login, /join/[token] (#1655),
 * /invite/[token] and the re-acceptance dialog (#1665).
 *
 * One component so every entry point asks for the same acceptance with the
 * same copy and links. The checkbox itself is client-side; when the deployment
 * sets `TERMS_VERSION` the pages send that version with the sign-in and the
 * backend records it (#1665).
 *
 * `/login` is always light (#1029); `/join` follows the theme, so it passes
 * `themed` to add the dark-mode text colours.
 */

import { useTranslations } from "next-intl";

const TERMS_URL = "https://www.kagura-ai.com/terms";
/** The privacy policy; also linked from the stored-turns notice (#3104). */
export const PRIVACY_URL = "https://www.kagura-ai.com/privacy";

export function TermsAgreement({
  checked,
  onCheckedChange,
  themed = false,
  testId,
}: {
  checked: boolean;
  onCheckedChange: (checked: boolean) => void;
  themed?: boolean;
  testId?: string;
}) {
  const t = useTranslations("login");
  const textClass = themed
    ? "text-sm text-gray-700 dark:text-gray-300"
    : "text-sm text-gray-700";
  const linkClass = themed
    ? "font-medium text-kagura-link hover:underline dark:text-blue-400"
    : "font-medium text-kagura-link hover:underline";

  return (
    <label className="flex items-start gap-3 cursor-pointer">
      <input
        type="checkbox"
        checked={checked}
        onChange={(e) => onCheckedChange(e.target.checked)}
        data-testid={testId}
        className="mt-1 h-4 w-4 rounded border-gray-300 text-kagura-accent focus:ring-kagura-accent"
      />
      <span className={textClass}>
        {t("agreeToTerms")}{" "}
        <a
          href={TERMS_URL}
          target="_blank"
          rel="noopener noreferrer"
          className={linkClass}
        >
          {t("termsOfService")}
        </a>{" "}
        {t("termsAndPrivacy")}{" "}
        <a
          href={PRIVACY_URL}
          target="_blank"
          rel="noopener noreferrer"
          className={linkClass}
        >
          {t("privacyPolicy")}
        </a>
      </span>
    </label>
  );
}
