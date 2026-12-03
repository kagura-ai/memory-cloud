/**
 * The signed-in area's error boundary (#3084).
 *
 * Rendered by the framework's own segment error boundary, as in the app: a
 * child that throws while rendering shows this page, retry clears the error
 * and renders the child again, the digest is shown when there is one, and
 * the thrown value's message never reaches the page (it goes to the console,
 * once per error).
 */

import { StrictMode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { NextIntlClientProvider } from "next-intl";
import { ErrorBoundary } from "next/dist/client/components/error-boundary";

import AuthenticatedError from "./error";
import en from "@/messages/en.json";
import { CLIENT_ERROR_LOG_PREFIX } from "@/lib/utils/clientError";

const SECRET = "detail that must stay off the page";

let shouldThrow = true;
let thrown: unknown = new Error(SECRET);

function Child() {
  if (shouldThrow) throw thrown;
  return <p>page content</p>;
}

function renderBoundary() {
  return render(
    <NextIntlClientProvider locale="en" messages={en} timeZone="UTC">
      <ErrorBoundary errorComponent={AuthenticatedError}>
        <Child />
      </ErrorBoundary>
    </NextIntlClientProvider>,
  );
}

let consoleError: ReturnType<typeof vi.spyOn>;

function records(): unknown[] {
  return consoleError.mock.calls
    .filter((call: unknown[]) => call[0] === CLIENT_ERROR_LOG_PREFIX)
    .map((call: unknown[]) => call[1]);
}

beforeEach(() => {
  shouldThrow = true;
  thrown = new Error(SECRET);
  window.history.replaceState(null, "", "/workspace/contexts?q=private-term");
  // React reports caught errors on the console too; keep the output quiet.
  consoleError = vi.spyOn(console, "error").mockImplementation(() => {});
});

afterEach(() => {
  cleanup();
  consoleError.mockRestore();
  window.history.replaceState(null, "", "/");
});

describe("(authenticated)/error.tsx", () => {
  it("renders the boundary when a child throws", () => {
    renderBoundary();
    expect(screen.queryByText("page content")).toBeNull();
    expect(
      screen.getByRole("heading", { level: 1, name: en.errors.boundary.title }),
    ).toBeInTheDocument();
    expect(screen.getByRole("alert")).toHaveTextContent(
      en.errors.boundary.description,
    );
  });

  it("moves the keyboard focus to the heading", () => {
    renderBoundary();
    expect(
      screen.getByRole("heading", { level: 1, name: en.errors.boundary.title }),
    ).toHaveFocus();
  });

  it("try again uses retry (refetch, then reset) when the framework passes it", () => {
    const retry = vi.fn();
    const reset = vi.fn();
    render(
      <NextIntlClientProvider locale="en" messages={en} timeZone="UTC">
        <AuthenticatedError error={new Error(SECRET)} reset={reset} retry={retry} />
      </NextIntlClientProvider>,
    );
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
    expect(screen.getByText("page content")).toBeInTheDocument();
    expect(screen.queryByTestId("client-error-fallback")).toBeNull();
  });

  it("shows the digest when the error has one", () => {
    thrown = Object.assign(new Error(SECRET), { digest: "2468013579" });
    renderBoundary();
    expect(screen.getByTestId("client-error-digest")).toHaveTextContent(
      "Reference: 2468013579",
    );
  });

  it("shows no reference line without a digest", () => {
    renderBoundary();
    expect(screen.queryByTestId("client-error-digest")).toBeNull();
  });

  it("never renders the raw message or stack", () => {
    renderBoundary();
    const page = document.body.textContent ?? "";
    expect(page.includes(SECRET)).toBe(false);
    expect(page.includes("at Child")).toBe(false);
  });

  it("records the error to the console once, with the pathname only", () => {
    thrown = Object.assign(new Error(SECRET), { digest: "d1" });
    // Strict mode runs the boundary's effect twice for one error.
    render(
      <StrictMode>
        <NextIntlClientProvider locale="en" messages={en} timeZone="UTC">
          <ErrorBoundary errorComponent={AuthenticatedError}>
            <Child />
          </ErrorBoundary>
        </NextIntlClientProvider>
      </StrictMode>,
    );
    const logged = records();
    expect(logged).toHaveLength(1);
    expect(logged[0]).toMatchObject({
      boundary: "segment",
      message: SECRET,
      digest: "d1",
      path: "/workspace/contexts",
    });
    expect(JSON.stringify(logged[0]).includes("private-term")).toBe(false);
  });

  it("records a thrown non-Error value by its kind only", () => {
    thrown = { note: "user text" };
    renderBoundary();
    expect(records()).toEqual([
      expect.objectContaining({ message: "non-Error value (object)" }),
    ]);
    expect(JSON.stringify(records()).includes("user text")).toBe(false);
  });
});
