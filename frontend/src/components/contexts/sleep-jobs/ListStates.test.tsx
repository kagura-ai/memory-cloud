/**
 * ListStates — the loading placeholder and the error of a Sleep job list
 * (#3245).
 *
 * The placeholder keeps the height of the compact empty state, the most
 * common first answer, so the card does not jump when a list loads. The
 * error banner drops its page margin (`!mb-0`: a plain `mb-0` loses to the
 * banner's own `mb-6`), so the retry button sits right under it.
 */

import { describe, it, expect, afterEach, vi } from "vitest";
import { render, screen, cleanup, fireEvent } from "@testing-library/react";

vi.mock("next-intl", () => ({
  useTranslations: () => (k: string, values?: Record<string, unknown>) =>
    values
      ? `${k}(${Object.entries(values)
          .map(([name, v]) => `${name}=${String(v)}`)
          .join(",")})`
      : k,
}));

import { ListError, ListLoading } from "./ListStates";

afterEach(() => cleanup());

describe("ListLoading", () => {
  it("reserves the compact empty state's height", () => {
    const { container } = render(<ListLoading />);
    expect((container.firstChild as HTMLElement).className).toContain(
      "min-h-[200px]",
    );
  });
});

describe("ListError", () => {
  it("shows the reason without the banner's page margin, and retries", () => {
    const onRetry = vi.fn();
    render(<ListError error={new Error("boom")} onRetry={onRetry} />);
    const alert = screen.getByRole("alert");
    expect(alert.textContent).toContain("loadFailed(reason=boom)");
    expect(alert.className).toContain("!mb-0");
    fireEvent.click(screen.getByRole("button", { name: "retry" }));
    expect(onRetry).toHaveBeenCalledTimes(1);
  });
});
