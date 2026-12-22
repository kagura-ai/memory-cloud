/**
 * i18n Configuration for Kagura Memory Cloud
 * Issue #221: Internationalization support
 */

export const locales = ['en', 'ja'] as const;
export type Locale = (typeof locales)[number];

export const defaultLocale: Locale = 'en';

export const localeNames: Record<Locale, string> = {
  en: 'English',
  ja: '日本語',
};

export const localeFlags: Record<Locale, string> = {
  en: '🇺🇸',
  ja: '🇯🇵',
};

const LOCALE_STORAGE_KEY = 'kagura_locale';

/**
 * Inline script for the root layout's <head>: sets <html lang> to the locale
 * getStoredLocale() will pick, before the page is painted (#3280). The server
 * cannot know the locale, and a browser that reads lang="en" on a Japanese page
 * offers to translate it, which moves text nodes React still holds.
 */
export const htmlLangScript = `
          try {
            var locales = ${JSON.stringify(locales)};
            var lang = null;
            try { lang = localStorage.getItem('${LOCALE_STORAGE_KEY}'); } catch (e) {}
            if (locales.indexOf(lang) < 0) { lang = navigator.language.split('-')[0]; }
            if (locales.indexOf(lang) >= 0) { document.documentElement.lang = lang; }
          } catch (e) {}
        `;

/**
 * Get locale from localStorage or browser settings
 */
export function getStoredLocale(): Locale {
  if (typeof window === 'undefined') {
    return defaultLocale;
  }

  // Check localStorage first
  const stored = localStorage.getItem(LOCALE_STORAGE_KEY);
  if (stored && locales.includes(stored as Locale)) {
    return stored as Locale;
  }

  // Check browser language
  const browserLang = navigator.language.split('-')[0];
  if (locales.includes(browserLang as Locale)) {
    return browserLang as Locale;
  }

  return defaultLocale;
}

/**
 * Save locale to localStorage
 */
export function setStoredLocale(locale: Locale): void {
  if (typeof window !== 'undefined') {
    localStorage.setItem(LOCALE_STORAGE_KEY, locale);
  }
}
