/**
 * Tests for the per-client connection steps (#3247), shared by the onboarding
 * connection screen and the Integrations connection card.
 */

import {
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { readFileSync } from "node:fs";
import { join } from "node:path";
import { beforeEach, describe, expect, it, vi } from "vitest";

import en from "@/messages/en.json";

import {
  ClientConnectionSteps,
  MCP_CLIENTS_DOCS_URL,
} from "./ClientConnectionSteps";

vi.mock("next-intl", () => ({
  useTranslations: () => (key: string) => key,
}));

let mockSystemInfo: { chatgpt_app_url?: string | null } | null = null;
vi.mock("@/hooks/useSystemFeatures", () => ({
  useSystemInfo: () => mockSystemInfo,
}));

const LISTING = "https://example.com/chatgpt-app";

beforeEach(() => {
  mockSystemInfo = null;
});

function activePanel() {
  return screen.getByRole("tabpanel");
}

describe("ClientConnectionSteps", () => {
  it("offers Claude, ChatGPT and Muse as labelled tabs, Claude first", () => {
    render(<ClientConnectionSteps />);
    const list = screen.getByRole("tablist", { name: "clients.label" });
    expect(
      within(list)
        .getAllByRole("tab")
        .map((tab) => tab.textContent),
    ).toEqual(["Claude", "ChatGPT", "Muse"]);
    expect(screen.getByRole("tab", { name: "Claude" })).toHaveAttribute(
      "aria-selected",
      "true",
    );
    expect(
      within(activePanel())
        .getAllByRole("listitem")
        .map((li) => li.textContent),
    ).toEqual([
      "clients.claude.step1",
      "clients.claude.step2",
      "clients.claude.step3",
    ]);
  });

  it.each([
    ["Claude", "#claude-desktop--claude-chat-web", "clients.claude.step1"],
    ["ChatGPT", "#chatgpt-desktop", "clients.chatgpt.step1"],
    ["Muse", "#muse", "clients.muse.step1"],
  ])(
    "switches to %s with its steps and its section of the full guide",
    (name, anchor, firstStep) => {
      render(<ClientConnectionSteps />);
      fireEvent.mouseDown(screen.getByRole("tab", { name }));
      expect(screen.getByRole("tab", { name })).toHaveAttribute(
        "aria-selected",
        "true",
      );
      const panel = activePanel();
      expect(within(panel).getAllByRole("listitem")).toHaveLength(3);
      expect(within(panel).getAllByRole("listitem")[0]).toHaveTextContent(
        firstStep,
      );
      const guide = within(panel).getByRole("link", {
        name: "clients.guide clients.newTab",
      });
      expect(guide).toHaveAttribute("href", MCP_CLIENTS_DOCS_URL + anchor);
      expect(guide).toHaveAttribute("target", "_blank");
      expect(guide).toHaveAttribute("rel", "noopener noreferrer");
    },
  );

  it("moves between tabs with the arrow keys", async () => {
    render(<ClientConnectionSteps />);
    const claude = screen.getByRole("tab", { name: "Claude" });
    claude.focus();
    fireEvent.keyDown(claude, { key: "ArrowRight" });
    // Radix moves focus on the next tick and selects the focused tab.
    await waitFor(() =>
      expect(screen.getByRole("tab", { name: "ChatGPT" })).toHaveFocus(),
    );
    expect(screen.getByRole("tab", { name: "ChatGPT" })).toHaveAttribute(
      "aria-selected",
      "true",
    );
  });

  it.each([
    ["sets none", null],
    ["sets a non-https value", "javascript:alert(1)"],
  ])(
    "shows only the URL steps for ChatGPT when the deployment %s",
    (_label, url) => {
      mockSystemInfo = { chatgpt_app_url: url };
      render(<ClientConnectionSteps />);
      fireEvent.mouseDown(screen.getByRole("tab", { name: "ChatGPT" }));
      const panel = activePanel();
      expect(within(panel).queryByRole("link", { name: /^label/ })).toBeNull();
      expect(within(panel).queryByText("clients.orUrl")).toBeNull();
      expect(within(panel).getAllByRole("listitem")).toHaveLength(3);
    },
  );

  it("puts the deployment's ChatGPT app first, then the URL way", () => {
    mockSystemInfo = { chatgpt_app_url: LISTING };
    render(<ClientConnectionSteps />);
    // Not on the other tabs.
    expect(screen.queryByRole("link", { name: "label newTab" })).toBeNull();
    fireEvent.mouseDown(screen.getByRole("tab", { name: "ChatGPT" }));
    const panel = activePanel();
    const app = within(panel).getByRole("link", { name: "label newTab" });
    expect(app).toHaveAttribute("href", LISTING);
    const orUrl = within(panel).getByText("clients.orUrl");
    const steps = within(panel).getByRole("list");
    expect(
      app.compareDocumentPosition(orUrl) & Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();
    expect(
      orUrl.compareDocumentPosition(steps) & Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();
  });
});

describe("ClientConnectionSteps and the full guide agree (#3247)", () => {
  // Vitest runs from frontend/; the guide is the repo's docs/mcp-clients.md.
  const guide = readFileSync(join(process.cwd(), "../docs/mcp-clients.md"), "utf8");
  /** GitHub's heading anchor: lower-case, punctuation dropped, spaces to "-". */
  const slug = (heading: string) =>
    "#" + heading.trim().toLowerCase().replace(/[^\p{L}\p{N}\s_-]/gu, "").replace(/\s/g, "-");
  const section = (anchor: string) => {
    const lines = guide.split("\n");
    const start = lines.findIndex((line) => /^#{2,3} /.test(line) && slug(line.replace(/^#+ /, "")) === anchor);
    if (start === -1) return null;
    const end = lines.findIndex((line, i) => i > start && /^## /.test(line));
    return lines.slice(start, end === -1 ? undefined : end).join("\n");
  };

  it.each([
    ["Claude", "#claude-desktop--claude-chat-web"],
    ["ChatGPT", "#chatgpt-desktop"],
    ["Muse", "#muse"],
  ])("links %s to a heading the guide has", (name, anchor) => {
    render(<ClientConnectionSteps />);
    fireEvent.mouseDown(screen.getByRole("tab", { name }));
    const href = within(activePanel())
      .getByRole("link", { name: "clients.guide clients.newTab" })
      .getAttribute("href")!;
    expect(href.slice(MCP_CLIENTS_DOCS_URL.length)).toBe(anchor);
    expect(section(anchor)).not.toBeNull();
  });

  it("the Claude section gives the same custom-connector way as the tab's steps", () => {
    expect(en.mcpConnection.clients.claude.step1).toMatch(/custom connector/i);
    const claude = section("#claude-desktop--claude-chat-web")!;
    expect(claude).toMatch(/Claude Desktop/);
    expect(claude).toMatch(/add a custom connector/i);
    expect(claude).not.toMatch(/Settings > Integrations|Add Integration/);
  });
});
