/**
 * Daily limit reset copy (#3260) with the real translator: the time back to
 * the normal limit reads naturally in both locales, with no "0 h".
 */
import { describe, expect, it } from "vitest";
import { createTranslator } from "next-intl";
import en from "./en.json";
import ja from "./ja.json";

const tr = (locale: "en" | "ja") =>
  createTranslator({
    locale,
    messages: locale === "en" ? en : ja,
    namespace: "usageStats.dailyLimitResets",
  });

describe("daily limit reset copy", () => {
  it("names the time back to the normal limit as a duration", () => {
    expect(tr("en")("timeLeft", { hours: 5, minutes: 12 })).toBe(
      "Back to the normal limit in 5 h 12 min.",
    );
    expect(tr("ja")("timeLeft", { hours: 5, minutes: 12 })).toBe(
      "あと 5 時間 12 分で通常の上限に戻ります。",
    );
    expect(tr("en")("timeLeft", { hours: 0, minutes: 10 })).toBe(
      "Back to the normal limit in 10 min.",
    );
    expect(tr("ja")("timeLeft", { hours: 0, minutes: 10 })).toBe(
      "あと 10 分で通常の上限に戻ります。",
    );
  });

  it("words the sidebar states in both locales", () => {
    expect(tr("en")("sidebarLeft", { left: 2, date: "09/25/2026" })).toBe(
      "2 left (until 09/25/2026)",
    );
    expect(tr("ja")("sidebarLeft", { left: 2, date: "2026/09/25" })).toBe(
      "残り 2 回(2026/09/25 まで)",
    );
    expect(tr("en")("sidebarAtLimit", { amount: 20 })).toBe(
      "Today's daily limit is reached. One reset adds 20 more.",
    );
    expect(tr("ja")("sidebarAtLimit", { amount: 20 })).toBe(
      "今日の 1 日の上限に達しました。リセット 1 回で 20 件増やせます。",
    );
  });
});
