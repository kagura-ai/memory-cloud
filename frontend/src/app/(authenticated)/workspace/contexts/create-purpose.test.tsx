/**
 * The advanced create dialog's search purpose (#2983).
 *
 * The default (conversation and work history) is today's create request and
 * nothing else. Documents and manuals sends its weights and fusion through
 * the existing search-config update once the context exists; if that update
 * fails the context stays, and a toast says the purpose was not applied.
 *
 * The Radix select is swapped for a native one (jsdom has no pointer events).
 */

import type { ReactNode } from "react";
import { describe, it, expect, beforeEach, vi, afterEach } from "vitest";
import type { PlanTierFeature } from "@/lib/api/workspaces";
import {
  act,
  render,
  screen,
  cleanup,
  fireEvent,
  waitFor,
  within,
} from "@testing-library/react";

import ContextsPage from "./page";

const mockGetContexts = vi.fn();
const mockCreateContext = vi.fn();
const mockGetConfig = vi.fn();
const mockUpdateConfig = vi.fn();
const mockGetEmbeddingModels = vi.fn();

vi.mock("@/lib/api/contexts", () => ({
  getContexts: (...a: unknown[]) => mockGetContexts(...a),
  createContext: (...a: unknown[]) => mockCreateContext(...a),
  getContextStats: vi.fn(),
  getContextSearchConfig: (...a: unknown[]) => mockGetConfig(...a),
  updateContextSearchConfig: (...a: unknown[]) => mockUpdateConfig(...a),
  getEmbeddingModels: (...a: unknown[]) => mockGetEmbeddingModels(...a),
}));

vi.mock("@/lib/api/memory-health", () => ({
  UNATTRIBUTED_SCOPE: "unattributed",
  getMemoryHealthBreakdown: () => new Promise(() => {}),
}));

vi.mock("@/lib/api/workspaces", () => ({
  checkOpenAIKeyStatus: () =>
    Promise.resolve({ has_key: true, embedding_available: true }),
}));

vi.mock("@/lib/api/external-keys", () => ({
  createExternalAPIKey: vi.fn(),
}));

vi.mock("next/navigation", () => ({
  useRouter: () => ({ push: vi.fn(), replace: vi.fn() }),
  useSearchParams: () => new URLSearchParams(),
  usePathname: () => "/workspace/contexts",
}));

vi.mock("next-intl", () => ({
  useTranslations: () => (k: string, params?: Record<string, unknown>) =>
    params ? `${k} ${JSON.stringify(params)}` : k,
  useLocale: () => "en",
}));

vi.mock("@/components/ui/select", () => ({
  Select: ({
    value,
    onValueChange,
    disabled,
    children,
  }: {
    value: string;
    onValueChange?: (v: string) => void;
    disabled?: boolean;
    children: ReactNode;
  }) => (
    <select
      value={value}
      disabled={disabled}
      onChange={(e) => onValueChange?.(e.target.value)}
    >
      {children}
    </select>
  ),
  SelectTrigger: ({ children }: { children?: ReactNode }) => <>{children}</>,
  SelectValue: () => null,
  SelectContent: ({ children }: { children?: ReactNode }) => <>{children}</>,
  SelectItem: ({ value, children }: { value: string; children: ReactNode }) => (
    <option value={value}>{children}</option>
  ),
}));

vi.mock("@/contexts/AuthContext", () => ({
  useAuth: () => ({
    user: { current_workspace_id: "ws-1" },
    refetchUser: vi.fn(),
  }),
}));

let mockRole = "owner";
vi.mock("@/contexts/WorkspaceContext", () => ({
  useWorkspace: () => ({
    currentWorkspace: {
      id: "ws-1",
      plan_name: "pro",
      current_user_role: mockRole,
    },
  }),
}));

vi.mock("@/contexts/MemoryContextContext", () => ({
  useMemoryContext: () => ({
    currentContext: null,
    contextId: null,
    contextName: null,
    isLoading: false,
    error: null,
    refresh: vi.fn(),
  }),
}));

const mockToast = vi.fn();
vi.mock("@/hooks/use-toast", () => ({
  useToast: () => ({ toast: mockToast }),
}));

vi.mock("@/hooks/useSystemFeatures", () => ({
  useSystemFeatures: () => ({ byok: true }),
}));

const TIERS = [
  { name: "pro", display_name: "L", max_contexts: 20, shared_contexts: true },
] as unknown as PlanTierFeature[];
vi.mock("@/hooks/usePlanFeatures", () => ({
  usePlanTierMatrix: () => TIERS,
}));

/** What the create request carries today (the advanced dialog, name only). */
const TODAYS_REQUEST = {
  expected_workspace_id: "ws-1",
  name: "my-docs",
  display_name: undefined,
  description: undefined,
  summary: undefined,
  usage_guide: undefined,
  embedding_model: undefined,
  is_private: true,
};

const STORED = {
  context_id: "new-ctx",
  semantic_weight: 0.6,
  bm25_weight: 0.4,
  fetch_factor: 3,
  use_rerank: false,
  reranker_provider: "voyage",
  reranker_model: "rerank-2",
  fusion: "auto",
  fusion_effective: "rrf",
  user_facts_lane: false,
  user_fact_mark: "auto",
  created_at: "2026-01-01T00:00:00Z",
  updated_at: "2026-01-01T00:00:00Z",
};

async function openDialog(): Promise<HTMLElement> {
  render(<ContextsPage />);
  fireEvent.click(
    await screen.findByRole("button", { name: /^advancedCreate$/i }),
  );
  fireEvent.change(
    await screen.findByPlaceholderText("contextNamePlaceholder"),
    { target: { value: "my-docs" } },
  );
  return screen.findByRole("dialog");
}

function purposeSelect(dialog: HTMLElement): HTMLSelectElement {
  const found = (
    within(dialog).getAllByRole("combobox") as HTMLSelectElement[]
  ).filter((s) => Array.from(s.options).some((o) => o.value === "documents"));
  expect(found).toHaveLength(1);
  return found[0];
}

async function submit(dialog: HTMLElement) {
  const button = within(dialog)
    .getAllByRole("button")
    .find((b) => b.textContent === "create");
  if (!button) throw new Error("no submit button");
  await act(async () => {
    fireEvent.click(button);
  });
}

beforeEach(() => {
  vi.clearAllMocks();
  mockRole = "owner";
  mockGetContexts.mockResolvedValue({ contexts: [] });
  mockCreateContext.mockResolvedValue({ id: "new-ctx", name: "my-docs" });
  mockGetConfig.mockResolvedValue(STORED);
  mockUpdateConfig.mockResolvedValue(STORED);
  mockGetEmbeddingModels.mockResolvedValue({
    models: [],
    default_model: "small",
  });
});

afterEach(() => cleanup());

describe("create dialog — search purpose", () => {
  it("offers the two purposes that carry values, conversation by default, with guidance", async () => {
    const dialog = await openDialog();
    const select = purposeSelect(dialog);
    expect(select.value).toBe("conversation");
    expect(Array.from(select.options).map((o) => o.value)).toEqual([
      "conversation",
      "documents",
    ]);
    expect(within(dialog).getByText("purpose.label")).toBeTruthy();
    expect(within(dialog).getByText("searchPurposeHint")).toBeTruthy();
  });

  it("the default sends today's create request and nothing else", async () => {
    const dialog = await openDialog();
    await submit(dialog);
    await waitFor(() => expect(mockCreateContext).toHaveBeenCalledTimes(1));
    expect(mockCreateContext.mock.calls[0][0]).toEqual(TODAYS_REQUEST);
    expect(Object.keys(mockCreateContext.mock.calls[0][0]).sort()).toEqual(
      Object.keys(TODAYS_REQUEST).sort(),
    );
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(mockGetConfig).not.toHaveBeenCalled();
    expect(mockUpdateConfig).not.toHaveBeenCalled();
    expect(mockToast).not.toHaveBeenCalled();
  });

  it("documents sends its values through the search-config update after the create", async () => {
    const dialog = await openDialog();
    fireEvent.change(purposeSelect(dialog), { target: { value: "documents" } });
    await submit(dialog);
    await waitFor(() => expect(mockUpdateConfig).toHaveBeenCalledTimes(1));
    // The create request itself is unchanged.
    expect(mockCreateContext.mock.calls[0][0]).toEqual(TODAYS_REQUEST);
    expect(mockUpdateConfig.mock.calls[0][0]).toBe("new-ctx");
    expect(mockUpdateConfig.mock.calls[0][1]).toEqual({
      semantic_weight: 0.8,
      bm25_weight: 0.2,
      fetch_factor: 3,
      use_rerank: false,
      reranker_provider: "voyage",
      reranker_model: "rerank-2",
      fusion: "auto",
    });
    expect(mockCreateContext.mock.invocationCallOrder[0]).toBeLessThan(
      mockUpdateConfig.mock.invocationCallOrder[0],
    );
    expect(mockToast).not.toHaveBeenCalled();
  });

  it("documents on a server that predates the fusion setting sends the weights only", async () => {
    const older: Record<string, unknown> = { ...STORED };
    delete older.fusion;
    delete older.fusion_effective;
    mockGetConfig.mockResolvedValue(older);
    const dialog = await openDialog();
    fireEvent.change(purposeSelect(dialog), { target: { value: "documents" } });
    await submit(dialog);
    await waitFor(() => expect(mockUpdateConfig).toHaveBeenCalledTimes(1));
    expect(mockUpdateConfig.mock.calls[0][1]).not.toHaveProperty("fusion");
    expect(mockUpdateConfig.mock.calls[0][1]).toMatchObject({
      semantic_weight: 0.8,
      bm25_weight: 0.2,
    });
  });

  it("a failed update keeps the context and says the purpose was not applied", async () => {
    mockUpdateConfig.mockRejectedValue(new Error("boom"));
    const dialog = await openDialog();
    fireEvent.change(purposeSelect(dialog), { target: { value: "documents" } });
    await submit(dialog);
    await waitFor(() => expect(mockToast).toHaveBeenCalledTimes(1));
    // The server's message says why.
    expect(mockToast.mock.calls[0][0]).toMatchObject({
      description: 'searchPurposeNotAppliedReason {"reason":"boom"}',
      variant: "destructive",
    });
    // No rollback: the dialog closed as on any successful create, the list
    // was refreshed, and nothing was deleted.
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(mockCreateContext).toHaveBeenCalledTimes(1);
    expect(mockGetContexts.mock.calls.length).toBeGreaterThanOrEqual(2);
  });

  it("a failure without a message still says the purpose was not applied", async () => {
    mockGetConfig.mockRejectedValue("offline");
    const dialog = await openDialog();
    fireEvent.change(purposeSelect(dialog), { target: { value: "documents" } });
    await submit(dialog);
    await waitFor(() => expect(mockToast).toHaveBeenCalledTimes(1));
    expect(mockToast.mock.calls[0][0]).toMatchObject({
      description: "searchPurposeNotApplied",
      variant: "destructive",
    });
    expect(mockUpdateConfig).not.toHaveBeenCalled();
  });

  it("the follow-up does not keep the create busy", async () => {
    // The read behind the purpose never answers.
    mockGetConfig.mockReturnValue(new Promise(() => {}));
    const dialog = await openDialog();
    fireEvent.change(purposeSelect(dialog), { target: { value: "documents" } });
    await submit(dialog);
    await waitFor(() => expect(mockGetConfig).toHaveBeenCalledTimes(1));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    fireEvent.click(
      await screen.findByRole("button", { name: /^advancedCreate$/i }),
    );
    const again = await screen.findByRole("dialog");
    const button = within(again)
      .getAllByRole("button")
      .find((b) => b.textContent === "create");
    expect(button).toBeTruthy();
    expect((button as HTMLButtonElement).disabled).toBe(false);
  });

  it("a successful create resets the embedding model for the next context", async () => {
    mockGetEmbeddingModels.mockResolvedValue({
      models: [
        { name: "small", dimensions: 1536, provider: "openai", available: true },
        { name: "large", dimensions: 3072, provider: "openai", available: true },
      ],
      default_model: "small",
    });
    const modelSelect = (dialog: HTMLElement) => {
      const found = (
        within(dialog).getAllByRole("combobox") as HTMLSelectElement[]
      ).filter((s) => Array.from(s.options).some((o) => o.value === "large"));
      expect(found).toHaveLength(1);
      return found[0];
    };
    let dialog = await openDialog();
    fireEvent.change(await waitFor(() => modelSelect(dialog)), {
      target: { value: "large" },
    });
    await submit(dialog);
    await waitFor(() => expect(mockCreateContext).toHaveBeenCalledTimes(1));
    expect(mockCreateContext.mock.calls[0][0]).toMatchObject({
      embedding_model: "large",
    });
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    fireEvent.click(
      await screen.findByRole("button", { name: /^advancedCreate$/i }),
    );
    dialog = await screen.findByRole("dialog");
    expect(modelSelect(dialog).value).toBe("");
  });

  it("a failed create sends no update", async () => {
    mockCreateContext.mockRejectedValue(new Error("nope"));
    const dialog = await openDialog();
    fireEvent.change(purposeSelect(dialog), { target: { value: "documents" } });
    await submit(dialog);
    await waitFor(() => expect(mockCreateContext).toHaveBeenCalledTimes(1));
    expect(mockUpdateConfig).not.toHaveBeenCalled();
    expect(screen.getByRole("dialog")).toBeTruthy();
  });

  it("the purpose resets to the default for the next context", async () => {
    let dialog = await openDialog();
    fireEvent.change(purposeSelect(dialog), { target: { value: "documents" } });
    await submit(dialog);
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    fireEvent.click(
      await screen.findByRole("button", { name: /^advancedCreate$/i }),
    );
    dialog = await screen.findByRole("dialog");
    expect(purposeSelect(dialog).value).toBe("conversation");
  });
});

describe("create dialog — what the context is for (#3326)", () => {
  const choose = (dialog: HTMLElement, use: string) =>
    fireEvent.click(within(dialog).getByRole("radio", { name: use }));
  const guide = (dialog: HTMLElement) =>
    within(dialog).getByPlaceholderText(
      "usageGuidePlaceholder",
    ) as HTMLTextAreaElement;
  const privacy = (dialog: HTMLElement, value: string) =>
    dialog.querySelector(`input[value="${value}"]`) as HTMLInputElement;

  it("personal use sends the purpose, the lane and the mark in one update", async () => {
    const dialog = await openDialog();
    choose(dialog, "use.personal");
    expect(guide(dialog).value).toBe("use.personalGuide");
    fireEvent.change(purposeSelect(dialog), { target: { value: "documents" } });
    await submit(dialog);
    await waitFor(() => expect(mockUpdateConfig).toHaveBeenCalledTimes(1));
    expect(mockCreateContext.mock.calls[0][0]).toEqual({
      ...TODAYS_REQUEST,
      usage_guide: "use.personalGuide",
    });
    expect(mockUpdateConfig.mock.calls[0][1]).toMatchObject({
      semantic_weight: 0.8,
      user_facts_lane: true,
      user_fact_mark: "off",
    });
  });

  it("team makes the context shared and needs no update", async () => {
    const dialog = await openDialog();
    choose(dialog, "use.team");
    expect(privacy(dialog, "shared").checked).toBe(true);
    await submit(dialog);
    await waitFor(() => expect(mockCreateContext).toHaveBeenCalledTimes(1));
    expect(mockCreateContext.mock.calls[0][0]).toMatchObject({
      is_private: false,
      usage_guide: "use.teamGuide",
    });
    expect(mockUpdateConfig).not.toHaveBeenCalled();
  });

  it("replaces an unedited preset text, never text the person wrote", async () => {
    const dialog = await openDialog();
    choose(dialog, "use.personal");
    choose(dialog, "use.work");
    expect(guide(dialog).value).toBe("use.workGuide");
    choose(dialog, "use.none");
    expect(guide(dialog).value).toBe("");
    choose(dialog, "use.work");
    fireEvent.change(guide(dialog), { target: { value: "use.workGuide mine" } });
    choose(dialog, "use.team");
    choose(dialog, "use.none");
    expect(guide(dialog).value).toBe("use.workGuide mine");
  });

  it("a visibility the use does not set ends the choice, and the lane is not sent", async () => {
    const dialog = await openDialog();
    choose(dialog, "use.personal");
    fireEvent.click(privacy(dialog, "shared"));
    expect(
      within(dialog).getByRole("radio", { name: "use.none" }),
    ).toBeChecked();
    await submit(dialog);
    await waitFor(() => expect(mockCreateContext).toHaveBeenCalledTimes(1));
    expect(mockCreateContext.mock.calls[0][0]).toEqual({
      ...TODAYS_REQUEST,
      is_private: false,
    });
    expect(mockUpdateConfig).not.toHaveBeenCalled();
  });

  it("an admin sees why the private uses are refused and can pick the shared one", async () => {
    mockRole = "admin";
    const dialog = await openDialog();
    const personal = within(dialog).getByRole("radio", { name: "use.personal" });
    expect(personal).toBeDisabled();
    const ids = personal.getAttribute("aria-describedby")!.split(" ");
    expect(document.getElementById(ids[1])?.textContent).toContain(
      "onlyOwnersCanCreatePrivate",
    );
    choose(dialog, "use.team");
    await submit(dialog);
    await waitFor(() => expect(mockCreateContext).toHaveBeenCalledTimes(1));
  });

  it("a failed update keeps the context and names what was not applied", async () => {
    mockUpdateConfig.mockRejectedValue(new Error("boom"));
    const dialog = await openDialog();
    choose(dialog, "use.personal");
    await submit(dialog);
    await waitFor(() => expect(mockToast).toHaveBeenCalledTimes(1));
    expect(mockToast.mock.calls[0][0]).toMatchObject({
      description:
        'use.created use.aboutYouNotApplied use.reason {"reason":"boom"}',
      variant: "destructive",
      // Too long to read in the default five seconds.
      duration: Infinity,
    });
    expect(screen.queryByRole("dialog")).toBeNull();
  });

  const button = (root: HTMLElement, text: string) =>
    within(root)
      .getAllByRole("button")
      .find((b) => b.textContent === text) as HTMLButtonElement;
  const reopen = async () => {
    fireEvent.click(
      await screen.findByRole("button", { name: /^advancedCreate$/i }),
    );
    return screen.findByRole("dialog");
  };

  it.each([
    ["Cancel", (d: HTMLElement) => fireEvent.click(button(d, "cancel"))],
    ["Escape", (d: HTMLElement) => fireEvent.keyDown(d, { key: "Escape" })],
  ])(
    "a use left with %s reaches neither quick create nor the next form",
    async (_how, leave) => {
      let dialog = await openDialog();
      choose(dialog, "use.team");
      leave(dialog);
      await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());

      fireEvent.click(await screen.findByRole("button", { name: "create" }));
      const quick = await screen.findByRole("dialog");
      fireEvent.change(
        within(quick).getByPlaceholderText("contextNamePlaceholder"),
        { target: { value: "quick" } },
      );
      await submit(quick);
      await waitFor(() => expect(mockCreateContext).toHaveBeenCalledTimes(1));
      expect(mockCreateContext.mock.calls[0][0]).toMatchObject({
        is_private: true,
      });
      await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());

      dialog = await reopen();
      expect(
        within(dialog).getByRole("radio", { name: "use.none" }),
      ).toBeChecked();
      expect(guide(dialog).value).toBe("");
      expect(privacy(dialog, "private").checked).toBe(true);
    },
  );

  it("leaving the form keeps a guide the person wrote", async () => {
    let dialog = await openDialog();
    choose(dialog, "use.team");
    fireEvent.change(guide(dialog), { target: { value: "mine" } });
    fireEvent.click(button(dialog, "cancel"));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    dialog = await reopen();
    expect(guide(dialog).value).toBe("mine");
  });

  it("says, in a live region, whether the guide was filled in or kept", async () => {
    const dialog = await openDialog();
    // The region is there before the choice, so the change is announced.
    const live = dialog.querySelector('[aria-live="polite"]') as HTMLElement;
    expect(live).toHaveTextContent("");
    choose(dialog, "use.personal");
    expect(live).toHaveTextContent("use.guideFilled");
    fireEvent.change(guide(dialog), { target: { value: "mine" } });
    choose(dialog, "use.work");
    expect(live).toHaveTextContent("use.guideKept");
    choose(dialog, "use.none");
    expect(live).toHaveTextContent("");
  });
});
