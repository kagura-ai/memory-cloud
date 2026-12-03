/**
 * The root error boundary (#3084).
 *
 * It renders outside every provider, so its copy comes from the catalogs in
 * the locale stored in this browser, English when none can be read. Like the
 * segment boundary it offers retry, shows a digest, keeps the raw message off
 * the page and records the error once.
 */

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { ErrorBoundary } from "next/dist/client/components/error-boundary";

import GlobalError from "./global-error";
import en from "@/messages/en.json";
import ja from "@/messages/ja.json";
import { CLIENT_ERROR_LOG_PREFIX } from "@/lib/utils/clientError";

vi.mock("./globals.css", () => ({}));

const SECRET = "root detail that must stay off the page";

let shouldThrow = true;
let thrown: unknown = new Error(SECRET);

function Child() {
  if (shouldThrow) throw thrown;
  return <p>app content</p>;
}

function renderBoundary() {
  return render(
    <ErrorBoundary errorComponent={GlobalError}>
      <Child />
    </ErrorBoundary>,
  );
}

let consoleError: ReturnType<typeof vi.spyOn>;

beforeEach(() => {
  shouldThrow = true;
  thrown = new Error(SECRET);
  localStorage.clear();
  // React reports caught errors (and the nested <html> of this test render)
  // on the console; keep the output quiet.
  consoleError = vi.spyOn(console, "error").mockImplementation(() => {});
});

afterEach(() => {
  cleanup();
  consoleError.mockRestore();
  vi.restoreAllMocks();
  localStorage.clear();
});

describe("global-error.tsx", () => {
  it("renders the boundary in English by default", () => {
    renderBoundary();
    expect(screen.queryByText("app content")).toBeNull();
    expect(
      screen.getByRole("heading", { level: 1, name: en.errors.boundary.title }),
    ).toHaveFocus();
    expect(
      screen.getByRole("link", { name: en.errors.boundary.home }),
    ).toHaveAttribute("href", "/");
  });

  it("uses the locale stored in this browser", () => {
    localStorage.setItem("kagura_locale", "ja");
    renderBoundary();
    expect(
      screen.getByRole("heading", { level: 1, name: ja.errors.boundary.title }),
    ).toBeInTheDocument();
  });

  it("falls back to English when storage cannot be read", () => {
    vi.spyOn(Storage.prototype, "getItem").mockImplementation(() => {
      throw new Error("blocked");
    });
    renderBoundary();
    expect(
      screen.getByRole("heading", { level: 1, name: en.errors.boundary.title }),
    ).toHaveFocus();
  });

  it("try again uses retry (refresh, then reset) when the framework passes it", () => {
    const retry = vi.fn();
    const reset = vi.fn();
    render(<GlobalError error={new Error(SECRET)} reset={reset} retry={retry} />);
    fireEvent.click(
      screen.getByRole("button", { name: en.errors.boundary.retry }),
    );
    expect(retry).toHaveBeenCalledTimes(1);
    expect(reset).not.toHaveBeenCalled();
  });

  it("retry calls reset and renders the child again", () => {
    renderBoundary();
    shouldThrow = false;
    fireEvent.click(
      screen.getByRole("button", { name: en.errors.boundary.retry }),
    );
    expect(screen.getByText("app content")).toBeInTheDocument();
  });

  it("shows the digest and never the raw message", () => {
    thrown = Object.assign(new Error(SECRET), { digest: "1357924680" });
    renderBoundary();
    expect(screen.getByTestId("client-error-digest")).toHaveTextContent(
      "Reference: 1357924680",
    );
    expect((document.body.textContent ?? "").includes(SECRET)).toBe(false);
    const logged = consoleError.mock.calls.filter(
      (call: unknown[]) => call[0] === CLIENT_ERROR_LOG_PREFIX,
    );
    expect(logged).toHaveLength(1);
    expect(logged[0][1]).toMatchObject({
      boundary: "global",
      message: SECRET,
      digest: "1357924680",
    });
  });
});
