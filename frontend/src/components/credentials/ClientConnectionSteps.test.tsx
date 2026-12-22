/**
 * Tests for the per-client connection steps (#3247, #3256), shared by the
 * onboarding connection screen and the Integrations connection card.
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
import ja from "@/messages/ja.json";

import {
  ClientConnectionSteps,
  MCP_CLIENTS_DOCS_URL,
  connectGuideHref,
} from "./ClientConnectionSteps";

// The key, then any values, so a test can see what a message was built from.
vi.mock("next-intl", () => ({
  useTranslations: () => (key: string, values?: Record<string, string>) =>
    values ? [key, ...Object.values(values)].join(" ") : key,
}));

type Info = {
  chatgpt_app_url?: string | null;
  claude_directory_url?: string | null;
  connect_help_url?: string | null;
};
let mockSystemInfo: Info | null = null;
vi.mock("@/hooks/useSystemFeatures", () => ({
  useSystemInfo: () => mockSystemInfo,
}));
vi.mock("@/lib/api/base", () => ({
  API_BASE_URL: "https://memory.example.test/api/v1",
}));
const mockCopyText = vi.fn();
vi.mock("@/lib/utils/clipboard", () => ({
  copyText: (...a: unknown[]) => mockCopyText(...a),
}));

const MCP_URL = "https://memory.example.test/mcp";
const CHATGPT_LISTING = "https://example.com/chatgpt-app";
const CLAUDE_LISTING = "https://example.com/claude-directory";
const HELP = "https://example.com/help/connect";

beforeEach(() => {
  mockSystemInfo = null;
  mockCopyText.mockReset();
  mockCopyText.mockResolvedValue(undefined);
});

function activePanel() {
  return screen.getByRole("tabpanel");
}

function open(name: string) {
  fireEvent.mouseDown(screen.getByRole("tab", { name }));
  return activePanel();
}

function stepTexts(panel: HTMLElement) {
  return within(panel)
    .getAllByRole("listitem")
    .map((li) => li.textContent);
}

function guideLink(panel: HTMLElement, client: string) {
  return within(panel).getByRole("link", {
    name: `clients.guide ${client} clients.newTab`,
  });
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
    expect(stepTexts(activePanel())).toEqual([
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
      const panel = open(name);
      expect(screen.getByRole("tab", { name })).toHaveAttribute(
        "aria-selected",
        "true",
      );
      expect(within(panel).getAllByRole("listitem")).toHaveLength(3);
      expect(within(panel).getAllByRole("listitem")[0]).toHaveTextContent(
        firstStep,
      );
      const guide = guideLink(panel, name);
      expect(guide).toHaveAttribute("href", MCP_CLIENTS_DOCS_URL + anchor);
      expect(guide).toHaveAttribute("target", "_blank");
      expect(guide).toHaveAttribute("rel", "noopener noreferrer");
    },
  );

  it.each([
    ["Claude", "#claude"],
    ["ChatGPT", "#chatgpt"],
    ["Muse", "#muse"],
  ])(
    "links %s to the deployment's help page with its anchor when CONNECT_HELP_URL is set",
    (name, anchor) => {
      mockSystemInfo = { connect_help_url: HELP };
      render(<ClientConnectionSteps />);
      expect(guideLink(open(name), name)).toHaveAttribute(
        "href",
        HELP + anchor,
      );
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

  it("never shows a ?context= URL in any tab", () => {
    const { container } = render(<ClientConnectionSteps showUrl />);
    for (const name of ["Claude", "ChatGPT", "Muse"]) {
      open(name);
      expect(container.textContent).not.toContain("?context=");
      expect(container.textContent).not.toContain("/mcp/w/");
    }
  });
});

describe("ClientConnectionSteps — Claude (#3256)", () => {
  it("leads to the deployment's Claude directory listing, with no custom-connector steps or URL", () => {
    mockSystemInfo = { claude_directory_url: CLAUDE_LISTING };
    render(<ClientConnectionSteps showUrl />);
    const panel = activePanel();
    const listing = within(panel).getByRole("link", {
      name: "clients.claude.listed.button clients.newTab",
    });
    expect(listing).toHaveAttribute("href", CLAUDE_LISTING);
    expect(listing).toHaveAttribute("target", "_blank");
    expect(listing).toHaveAttribute("rel", "noopener noreferrer");
    expect(stepTexts(panel)).toEqual([
      "clients.claude.listed.step1",
      "clients.claude.listed.step2",
      "clients.claude.listed.step3",
    ]);
    expect(panel.textContent).not.toContain(MCP_URL);
    expect(within(panel).queryByRole("button", { name: "copyUrl" })).toBeNull();
    // The listing belongs to the Claude tab only.
    open("ChatGPT");
    expect(
      screen.queryByRole("link", {
        name: "clients.claude.listed.button clients.newTab",
      }),
    ).toBeNull();
  });

  it.each([
    ["sets none", null],
    ["sets an http value", "http://example.com/claude-directory"],
    ["sets a script value", "javascript:alert(1)"],
  ])(
    "keeps the custom-connector steps when the deployment %s",
    (_label, url) => {
      mockSystemInfo = { claude_directory_url: url };
      render(<ClientConnectionSteps />);
      const panel = activePanel();
      expect(
        within(panel).queryByRole("link", { name: /listed\.button/ }),
      ).toBeNull();
      expect(stepTexts(panel)[0]).toBe("clients.claude.step1");
    },
  );

  it("shows the plain MCP URL with a copy button where the steps need it", async () => {
    render(<ClientConnectionSteps showUrl />);
    const panel = activePanel();
    expect(within(panel).getByText(MCP_URL)).toBeInTheDocument();
    expect(within(panel).getByText("noSecret")).toBeInTheDocument();
    fireEvent.click(within(panel).getByRole("button", { name: "copyUrl" }));
    await waitFor(() => expect(mockCopyText).toHaveBeenCalledWith(MCP_URL));
  });

  it("leaves the URL to the caller without showUrl (the connection card shows its own)", () => {
    render(<ClientConnectionSteps />);
    expect(activePanel().textContent).not.toContain(MCP_URL);
    expect(screen.queryByRole("button", { name: "copyUrl" })).toBeNull();
  });
});

describe("ClientConnectionSteps — ChatGPT", () => {
  it.each([
    ["sets none", null],
    ["sets a non-https value", "javascript:alert(1)"],
  ])(
    "shows only the URL steps for ChatGPT when the deployment %s",
    (_label, url) => {
      mockSystemInfo = { chatgpt_app_url: url };
      render(<ClientConnectionSteps showUrl />);
      const panel = open("ChatGPT");
      expect(
        within(panel).queryByRole("link", { name: /listed\.button/ }),
      ).toBeNull();
      expect(stepTexts(panel)).toEqual([
        "clients.chatgpt.step1",
        "clients.chatgpt.step2",
        "clients.chatgpt.step3",
      ]);
      expect(within(panel).getByText(MCP_URL)).toBeInTheDocument();
    },
  );

  it("leads to the deployment's ChatGPT app with its steps only, no URL way (#3256)", () => {
    mockSystemInfo = { chatgpt_app_url: CHATGPT_LISTING };
    render(<ClientConnectionSteps showUrl />);
    const name = "clients.chatgpt.listed.button clients.newTab";
    // Not on the other tabs.
    expect(screen.queryByRole("link", { name })).toBeNull();
    const panel = open("ChatGPT");
    const app = within(panel).getByRole("link", { name });
    expect(app).toHaveAttribute("href", CHATGPT_LISTING);
    expect(app).toHaveAttribute("target", "_blank");
    expect(app).toHaveAttribute("rel", "noopener noreferrer");
    expect(stepTexts(panel)).toEqual([
      "clients.chatgpt.listed.step1",
      "clients.chatgpt.listed.step2",
      "clients.chatgpt.listed.step3",
    ]);
    const steps = within(panel).getByRole("list");
    expect(
      app.compareDocumentPosition(steps) & Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();
    expect(panel.textContent).not.toContain(MCP_URL);
    expect(within(panel).queryByRole("button", { name: "copyUrl" })).toBeNull();
  });
});

describe("ClientConnectionSteps — Muse (#3256)", () => {
  const REQUEST = `clients.muse.request productName ${MCP_URL}`;

  it("explains why, then shows the request built from the plain MCP URL and the product name", () => {
    render(<ClientConnectionSteps />);
    const panel = open("Muse");
    expect(within(panel).getByText("clients.muse.intro")).toBeInTheDocument();
    // The label names the group holding the request and its copy button.
    const group = within(panel).getByRole("group", {
      name: "clients.muse.requestLabel",
    });
    const request = within(group).getByText(REQUEST);
    expect(request.tagName).toBe("PRE");
    expect(request).not.toHaveAttribute("aria-labelledby");
    expect(
      within(group).getByRole("button", { name: "clients.muse.copyRequest" }),
    ).toBeInTheDocument();
    expect(stepTexts(panel)).toEqual([
      "clients.muse.step1",
      "clients.muse.step2",
      "clients.muse.step3",
    ]);
  });

  it("copies the request and announces it", async () => {
    render(<ClientConnectionSteps />);
    const panel = open("Muse");
    fireEvent.click(
      within(panel).getByRole("button", { name: "clients.muse.copyRequest" }),
    );
    await waitFor(() => expect(mockCopyText).toHaveBeenCalledWith(REQUEST));
    expect(
      await within(panel).findByRole("button", { name: "quickStart.copied" }),
    ).toBeInTheDocument();
    const live = screen
      .getAllByText("quickStart.copied")
      .find((el) => el.getAttribute("aria-live") === "polite");
    expect(live).toBeDefined();
  });

  it("keeps a failed copy in place with the copy-by-hand hint", async () => {
    mockCopyText.mockRejectedValueOnce(new Error("denied"));
    render(<ClientConnectionSteps />);
    const panel = open("Muse");
    fireEvent.click(
      within(panel).getByRole("button", { name: "clients.muse.copyRequest" }),
    );
    expect(await screen.findByText("copyFailedManualHint")).toBeVisible();
  });

  it("hands a failed copy to the caller's channel when it has one", async () => {
    mockCopyText.mockRejectedValueOnce(new Error("denied"));
    const onCopyFailed = vi.fn();
    render(<ClientConnectionSteps onCopyFailed={onCopyFailed} />);
    const panel = open("Muse");
    fireEvent.click(
      within(panel).getByRole("button", { name: "clients.muse.copyRequest" }),
    );
    await waitFor(() => expect(onCopyFailed).toHaveBeenCalledOnce());
    expect(screen.queryByText("copyFailedManualHint")).toBeNull();
  });
});

describe("connectGuideHref (#3256)", () => {
  it("uses the docs without CONNECT_HELP_URL, the help page with it", () => {
    expect(connectGuideHref(null)).toBe(MCP_CLIENTS_DOCS_URL);
    expect(connectGuideHref({ connect_help_url: null }, "muse")).toBe(
      MCP_CLIENTS_DOCS_URL + "#muse",
    );
    expect(connectGuideHref({ connect_help_url: HELP })).toBe(HELP);
    expect(connectGuideHref({ connect_help_url: HELP }, "chatgpt")).toBe(
      HELP + "#chatgpt",
    );
  });

  it("replaces a fragment the help URL already has with the client's", () => {
    expect(
      connectGuideHref({ connect_help_url: HELP + "#top" }, "claude"),
    ).toBe(HELP + "#claude");
  });

  it.each(["http://example.com/help", "javascript:alert(1)", "/help"])(
    "ignores a non-https help URL (%s)",
    (url) => {
      expect(connectGuideHref({ connect_help_url: url }, "claude")).toBe(
        MCP_CLIENTS_DOCS_URL + "#claude-desktop--claude-chat-web",
      );
    },
  );
});

describe("the Muse request in both languages (#3256)", () => {
  it.each([
    ["en", en.mcpConnection.clients.muse.request],
    ["ja", ja.mcpConnection.clients.muse.request],
  ])(
    "%s names the URL, the connector name, streamable HTTP and OAuth",
    (_l, request) => {
      expect(request).toContain("{url}");
      expect(request).toContain("{name}");
      expect(request).toMatch(/streamable HTTP/i);
      expect(request).toContain("OAuth");
      expect(request).toMatch(/API key|APIキー/);
    },
  );
});

describe("ClientConnectionSteps and the full guide agree (#3247)", () => {
  // Vitest runs from frontend/; the guide is the repo's docs/mcp-clients.md.
  const guide = readFileSync(
    join(process.cwd(), "../docs/mcp-clients.md"),
    "utf8",
  );
  /** GitHub's heading anchor: lower-case, punctuation dropped, spaces to "-". */
  const slug = (heading: string) =>
    "#" +
    heading
      .trim()
      .toLowerCase()
      .replace(/[^\p{L}\p{N}\s_-]/gu, "")
      .replace(/\s/g, "-");
  const section = (anchor: string) => {
    const lines = guide.split("\n");
    const start = lines.findIndex(
      (line) =>
        /^#{2,3} /.test(line) && slug(line.replace(/^#+ /, "")) === anchor,
    );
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
    const href = guideLink(open(name), name).getAttribute("href")!;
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

  it.each([
    ["#claude-desktop--claude-chat-web", "CLAUDE_DIRECTORY_URL"],
    ["#chatgpt-desktop", "CHATGPT_APP_URL"],
  ])(
    "the %s section names the directory setting and CONNECT_HELP_URL",
    (anchor, setting) => {
      const text = section(anchor)!;
      expect(text).toContain(setting);
      expect(text).toContain("CONNECT_HELP_URL");
    },
  );

  it("the Muse section gives the tab's request word for word, with a placeholder URL", () => {
    const request = en.mcpConnection.clients.muse.request
      .replace("{name}", en.common.productName)
      .replace("{url}", "https://<your-host>/mcp");
    const muse = section("#muse")!;
    expect(muse).toContain(request);
    expect(muse).toMatch(/do not enter one/i);
    expect(muse).toMatch(/OAuth/);
    expect(muse).toMatch(/recent memories/i);
  });
});

describe("ClientConnectionSteps — directory entries look alike (#3286)", () => {
  it("renders the Claude and ChatGPT listings as the same primary button", () => {
    mockSystemInfo = {
      claude_directory_url: CLAUDE_LISTING,
      chatgpt_app_url: CHATGPT_LISTING,
    };
    render(<ClientConnectionSteps />);
    const claude = within(activePanel()).getByRole("link", {
      name: "clients.claude.listed.button clients.newTab",
    });
    const claudeClass = claude.className;
    const chatgpt = within(open("ChatGPT")).getByRole("link", {
      name: "clients.chatgpt.listed.button clients.newTab",
    });
    expect(chatgpt.className).toBe(claudeClass);
    expect(within(activePanel()).queryByText("description")).toBeNull();
  });
});
