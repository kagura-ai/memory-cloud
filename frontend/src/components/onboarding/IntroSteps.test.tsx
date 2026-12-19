/**
 * Tests for the onboarding connection screen (ChatStep, #3247): the MCP URL
 * of the context onboarding just created, its copy button, the per-client
 * steps and "do this later".
 */

import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

let mockCopied = false;
const mockCopy = vi.fn();
vi.mock("@/hooks/useCopyFeedback", () => ({
  useCopyFeedback: () => ({
    isCopied: () => mockCopied,
    copyToTarget: (...a: unknown[]) => mockCopy(...a),
  }),
}));
vi.mock("next-intl", () => ({
  useTranslations: () => (key: string) => key,
}));
vi.mock("@/i18n", () => ({
  defaultLocale: "en",
  locales: ["en", "ja"],
  localeNames: { en: "English", ja: "日本語" },
  useLocale: () => ({ locale: "en", setLocale: vi.fn() }),
}));
vi.mock("@/contexts/AuthContext", () => ({
  useAuth: () => ({ user: { id: "u1" }, refetchUser: vi.fn() }),
}));
vi.mock("@/lib/api/base", () => ({
  API_BASE_URL: "https://memory.example.test/api/v1",
}));
vi.mock("@/lib/auth/saveUserPreferences", () => ({
  saveUserPreferences: vi.fn(),
}));
let mockSystemInfo: { chatgpt_app_url?: string | null } | null = null;
vi.mock("@/hooks/useSystemFeatures", () => ({
  useSystemInfo: () => mockSystemInfo,
}));

import { ChatStep } from "./IntroSteps";

const CONTEXT_ID = "0b6c7d1e-1111-4222-8333-444455556666";
const URL = `https://memory.example.test/mcp?context=${CONTEXT_ID}`;

function renderStep() {
  const handlers = { onNext: vi.fn(), onLater: vi.fn() };
  render(<ChatStep contextId={CONTEXT_ID} {...handlers} />);
  return handlers;
}

beforeEach(() => {
  vi.clearAllMocks();
  mockCopied = false;
  mockCopy.mockResolvedValue(undefined);
  mockSystemInfo = null;
});

describe("ChatStep — the connection screen after onboarding creates a context (#3247)", () => {
  it("shows the deployment's MCP URL scoped to that context, and that it holds no secret", () => {
    renderStep();
    expect(screen.getByText("quickStart.title")).toBeInTheDocument();
    expect(screen.getByText(URL)).toBeInTheDocument();
    expect(screen.getByText("noSecret")).toBeInTheDocument();
  });

  it("copies that URL with the connection card's words", async () => {
    renderStep();
    fireEvent.click(screen.getByRole("button", { name: "copyUrl" }));
    await waitFor(() =>
      expect(mockCopy).toHaveBeenCalledWith(URL, "onboarding-mcp-url"),
    );
  });

  it("announces the copy in a live region and relabels the button", () => {
    mockCopied = true;
    renderStep();
    expect(
      screen.getByRole("button", { name: "quickStart.copied" }),
    ).toBeInTheDocument();
    const live = screen
      .getAllByText("quickStart.copied")
      .find((el) => el.getAttribute("aria-live") === "polite");
    expect(live).toBeDefined();
  });

  it("keeps a failed copy in the step with the copy-by-hand hint", async () => {
    mockCopy.mockRejectedValueOnce(new Error("denied"));
    renderStep();
    fireEvent.click(screen.getByRole("button", { name: "copyUrl" }));
    expect(await screen.findByText("copyFailedManualHint")).toBeVisible();
  });

  it("shows the per-client steps and switches tabs", () => {
    renderStep();
    expect(
      screen.getByRole("tablist", { name: "clients.label" }),
    ).toBeInTheDocument();
    fireEvent.mouseDown(screen.getByRole("tab", { name: "Muse" }));
    expect(screen.getByRole("tabpanel")).toHaveTextContent(
      "clients.muse.step1",
    );
  });

  it("shows the ChatGPT app first only when the deployment configures one", () => {
    renderStep();
    fireEvent.mouseDown(screen.getByRole("tab", { name: "ChatGPT" }));
    expect(screen.queryByText("clients.orUrl")).toBeNull();
    expect(
      screen
        .queryAllByRole("link")
        .filter((a) => a.getAttribute("href") === "https://example.com/app"),
    ).toHaveLength(0);
  });

  it("links the ChatGPT app listing when configured", () => {
    mockSystemInfo = { chatgpt_app_url: "https://example.com/app" };
    renderStep();
    fireEvent.mouseDown(screen.getByRole("tab", { name: "ChatGPT" }));
    expect(
      screen
        .getAllByRole("link")
        .filter((a) => a.getAttribute("href") === "https://example.com/app"),
    ).toHaveLength(1);
    expect(screen.getByText("clients.orUrl")).toBeInTheDocument();
  });

  it('"do this later" and "next" each complete the step once', () => {
    const handlers = renderStep();
    fireEvent.click(screen.getByRole("button", { name: "chat.later" }));
    expect(handlers.onLater).toHaveBeenCalledOnce();
    expect(handlers.onNext).not.toHaveBeenCalled();
    expect(screen.getByText("chat.laterHint")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "chat.next" }));
    expect(handlers.onNext).toHaveBeenCalledOnce();
  });

  it("links the Integrations connection card, where the same steps stay", () => {
    const handlers = renderStep();
    const link = screen.getByRole("link", { name: "chat.guide" });
    expect(link).toHaveAttribute(
      "href",
      "/workspace/integrations#mcp-connection",
    );
    // Following it neither moves on nor completes the screen (#3247).
    fireEvent.click(link);
    expect(handlers.onNext).not.toHaveBeenCalled();
    expect(handlers.onLater).not.toHaveBeenCalled();
  });
});
