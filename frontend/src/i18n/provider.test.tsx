import { act, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { getStoredLocale, htmlLangScript } from "./config";
import { I18nProvider, useLocale } from "./provider";

function Switcher() {
  const { locale, setLocale } = useLocale();
  return (
    <button onClick={() => setLocale(locale === "ja" ? "en" : "ja")}>
      {locale}
    </button>
  );
}

const browserLanguage = (value: string) =>
  vi.spyOn(window.navigator, "language", "get").mockReturnValue(value);

// #3280: a page that says lang="en" while it shows Japanese is auto-translated.
describe("<html lang>", () => {
  beforeEach(() => {
    localStorage.clear();
    document.documentElement.lang = "en";
  });
  afterEach(() => {
    vi.restoreAllMocks();
    localStorage.clear();
    document.documentElement.lang = "en";
  });

  it.each([
    ["ja", "en-US", "ja"],
    ["en", "ja-JP", "en"],
    [null, "ja-JP", "ja"],
    [null, "fr-FR", "en"],
    ["xx", "ja", "ja"],
  ])(
    "the inline script picks what getStoredLocale picks (stored %s, browser %s)",
    (stored, browser, expected) => {
      if (stored) localStorage.setItem("kagura_locale", stored);
      browserLanguage(browser);
      new Function(htmlLangScript)();
      expect(document.documentElement.lang).toBe(expected);
      expect(getStoredLocale()).toBe(expected);
    },
  );

  it("the inline script falls back to the browser language when storage is blocked", () => {
    vi.spyOn(Storage.prototype, "getItem").mockImplementation(() => {
      throw new Error("blocked");
    });
    browserLanguage("ja-JP");
    new Function(htmlLangScript)();
    expect(document.documentElement.lang).toBe("ja");
  });

  it("follows the locale on screen, also after a switch", () => {
    localStorage.setItem("kagura_locale", "ja");
    render(
      <I18nProvider>
        <Switcher />
      </I18nProvider>,
    );
    expect(screen.getByRole("button").textContent).toBe("ja");
    expect(document.documentElement.lang).toBe("ja");
    act(() => screen.getByRole("button").click());
    expect(document.documentElement.lang).toBe("en");
  });
});
