/**
 * Tests for the onboarding connection screen (ChatStep, #3247, #3256): the
 * per-client steps with the deployment's plain MCP URL where a tab needs it
 * (never `?context=`), its copy button and "do this later".
 */

import {
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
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
let mockSystemInfo: {
  chatgpt_app_url?: string | null;
  claude_directory_url?: string | null;
} | null = null;
vi.mock("@/hooks/useSystemFeatures", () => ({
  useSystemInfo: () => mockSystemInfo,
}));

import { ChatStep } from "./IntroSteps";

const URL = "https://memory.example.test/mcp";

function renderStep() {
  const handlers = { onNext: vi.fn(), onLater: vi.fn() };
  const view = render(<ChatStep {...handlers} />);
  return { ...handlers, container: view.container };
}

beforeEach(() => {
  vi.clearAllMocks();
  mockCopied = false;
  mockCopy.mockResolvedValue(undefined);
  mockSystemInfo = null;
});

describe("ChatStep — the connection screen after onboarding creates a context (#3247, #3256)", () => {
  it("is the per-client tabs, with no URL block of its own and no ?context= URL", () => {
    const { container } = renderStep();
    expect(
      screen.getByRole("tablist", { name: "clients.label" }),
    ).toBeInTheDocument();
    expect(screen.queryByText("quickStart.title")).toBeNull();
    for (const name of ["Claude", "ChatGPT", "Muse"]) {
      fireEvent.mouseDown(screen.getByRole("tab", { name }));
      expect(container.textContent).not.toContain("?context=");
    }
  });

  it("shows the deployment's plain MCP URL inside the tab whose steps need it", () => {
    renderStep();
    const panel = screen.getByRole("tabpanel");
    expect(within(panel).getByText(URL)).toBeInTheDocument();
    expect(within(panel).getByText("noSecret")).toBeInTheDocument();
  });

  it("copies that URL with the connection card's words", async () => {
    renderStep();
    fireEvent.click(screen.getByRole("button", { name: "copyUrl" }));
    await waitFor(() =>
      expect(mockCopy).toHaveBeenCalledWith(URL, "client-steps-mcp-url"),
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

  it("shows the Muse request in the Muse tab", () => {
    renderStep();
    fireEvent.mouseDown(screen.getByRole("tab", { name: "Muse" }));
    const panel = screen.getByRole("tabpanel");
    expect(panel).toHaveTextContent("clients.muse.request");
    expect(panel).toHaveTextContent("clients.muse.step1");
    expect(
      within(panel).getByRole("button", { name: "clients.muse.copyRequest" }),
    ).toBeInTheDocument();
  });

  it("shows the ChatGPT URL steps when the deployment configures no app", () => {
    renderStep();
    fireEvent.mouseDown(screen.getByRole("tab", { name: "ChatGPT" }));
    const panel = screen.getByRole("tabpanel");
    expect(
      within(panel)
        .queryAllByRole("link")
        .filter((a) => a.getAttribute("href") === "https://example.com/app"),
    ).toHaveLength(0);
    expect(within(panel).getByText(URL)).toBeInTheDocument();
    expect(panel).toHaveTextContent("clients.chatgpt.step1");
  });

  it("leads to the ChatGPT app listing, with no URL, when configured", () => {
    mockSystemInfo = { chatgpt_app_url: "https://example.com/app" };
    renderStep();
    fireEvent.mouseDown(screen.getByRole("tab", { name: "ChatGPT" }));
    const panel = screen.getByRole("tabpanel");
    expect(
      within(panel)
        .getAllByRole("link")
        .filter((a) => a.getAttribute("href") === "https://example.com/app"),
    ).toHaveLength(1);
    expect(within(panel).queryByText(URL)).toBeNull();
    expect(panel).toHaveTextContent("clients.chatgpt.listed.step1");
  });

  it("leads to the Claude directory listing, with no URL, when configured", () => {
    mockSystemInfo = { claude_directory_url: "https://example.com/claude" };
    renderStep();
    const panel = screen.getByRole("tabpanel");
    expect(
      within(panel)
        .getAllByRole("link")
        .filter((a) => a.getAttribute("href") === "https://example.com/claude"),
    ).toHaveLength(1);
    expect(within(panel).queryByText(URL)).toBeNull();
    expect(screen.queryByRole("button", { name: "copyUrl" })).toBeNull();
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
