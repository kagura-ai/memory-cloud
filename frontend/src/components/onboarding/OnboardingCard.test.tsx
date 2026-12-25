/**
 * Tests for the first-run onboarding card (Issue #952).
 *
 * Covers the trigger gating (the part with real logic) and the in-app
 * create→save→recall happy path that delivers the "value moment"; and that
 * the guide holds the announcement-email question closed while it is open or
 * deciding (#3264).
 */

import { describe, it, expect, beforeEach, afterEach, vi } from "vitest";
import {
  render,
  screen,
  waitFor,
  fireEvent,
  cleanup,
  within,
} from "@testing-library/react";

let mockUserId = "u1";
const mockRefetchUser = vi.fn();
const mockUpdateProfile = vi.fn();
const mockSetLocale = vi.fn();
const mockCopy = vi.fn();
let mockProfile = { timezone: "UTC", locale: "en" };
vi.mock("@/contexts/AuthContext", () => ({
  useAuth: () => ({ user: { id: mockUserId, ...mockProfile }, refetchUser: mockRefetchUser }),
}));
vi.mock("@/i18n", () => ({
  defaultLocale: "en",
  locales: ["en", "ja"],
  localeNames: { en: "English", ja: "日本語" },
  useLocale: () => ({ locale: "en", setLocale: mockSetLocale }),
}));
vi.mock("@/lib/api/base", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/api/base")>()),
  updateUserProfile: (...a: unknown[]) => mockUpdateProfile(...a),
}));
let mockCopied = false;
vi.mock("@/hooks/useCopyFeedback", () => ({
  useCopyFeedback: () => ({ isCopied: () => mockCopied, copyToTarget: (...a: unknown[]) => mockCopy(...a) }),
}));
const mockPush = vi.fn();
const mockToast = vi.fn();
const mockGetContexts = vi.fn();
const mockCreateContext = vi.fn();
const mockGetConfig = vi.fn();
const mockUpdateConfig = vi.fn();
const mockRemember = vi.fn();
const mockRecall = vi.fn();
const mockCheckKey = vi.fn();
const mockUseWorkspace = vi.fn();

vi.mock("next/navigation", () => ({
  useRouter: () => ({ push: mockPush }),
}));

// Identity translator: returns the key so assertions can match on keys.
vi.mock("next-intl", () => ({
  useTranslations: () => (k: string) => k,
  useLocale: () => "en",
}));

vi.mock("@/contexts/WorkspaceContext", () => ({
  useWorkspace: () => mockUseWorkspace(),
}));

vi.mock("@/hooks/use-toast", () => ({
  useToast: () => ({ toast: mockToast }),
}));

vi.mock("@/lib/api/contexts", () => ({
  getContexts: (...a: unknown[]) => mockGetContexts(...a),
  createContext: (...a: unknown[]) => mockCreateContext(...a),
  getContextSearchConfig: (...a: unknown[]) => mockGetConfig(...a),
  updateContextSearchConfig: (...a: unknown[]) => mockUpdateConfig(...a),
}));
// #3326: the plan decides on shared contexts and on inviting members.
let mockTiers: Record<string, unknown>[] | null = null;
vi.mock("@/hooks/usePlanFeatures", () => ({ usePlanTierMatrix: () => mockTiers }));

vi.mock("@/lib/api/memory", () => ({
  rememberMemory: (...a: unknown[]) => mockRemember(...a),
  recallMemories: (...a: unknown[]) => mockRecall(...a),
}));

vi.mock("@/lib/api/workspaces", () => ({
  checkOpenAIKeyStatus: (...a: unknown[]) => mockCheckKey(...a),
}));

// #1167: the key probe is gated on features.byok; default on, flip per-test.
let mockFeatures: Record<string, boolean> | null = { byok: true };
// #2760: the chat screen's ChatGPT app link reads /system/info; unset by default.
let mockSystemInfo: { chatgpt_app_url?: string | null; claude_directory_url?: string | null } | null = null;
vi.mock("@/hooks/useSystemFeatures", () => ({
  useSystemFeatures: () => mockFeatures,
  useSystemInfo: () => mockSystemInfo,
}));

import { OnboardingCard } from "./OnboardingCard";
import { useAnnouncementPromptHeld } from "@/components/account/announcementPromptHold";
import { ApiError } from "@/lib/api/base";
import { normalizeGate } from "@/lib/gates/featureGates";
import en from "@/messages/en.json";
import ja from "@/messages/ja.json";

const STORED_CONFIG = {
  context_id: "ctx-1", semantic_weight: 0.6, bm25_weight: 0.4, fetch_factor: 3, use_rerank: false,
  reranker_provider: "voyage", reranker_model: "rerank-2", user_facts_lane: false, user_fact_mark: "auto",
};

function setWorkspace(role: string = "owner") {
  mockUseWorkspace.mockReturnValue({
    currentWorkspace: { id: "ws-1", current_user_role: role, plan_name: "pro" },
    currentWorkspaceId: "ws-1",
    loading: false,
  });
}

beforeEach(() => {
  vi.clearAllMocks();
  Object.defineProperty(navigator, "locks", { configurable: true, value: { request: async (_key: string, run: () => boolean) => run() } });
  window.localStorage.clear();
  // The practice tests start past the first screens (#2701 has its own block).
  window.localStorage.setItem("onboarding:u1:intro", "done");
  mockProfile = { timezone: "UTC", locale: "en" };
  mockRefetchUser.mockResolvedValue({ id: "u1" });
  mockUpdateProfile.mockResolvedValue({});
  mockCopy.mockResolvedValue(undefined);
  mockCopied = false;
  mockUserId = "u1";
  setWorkspace("owner");
  mockFeatures = { byok: true };
  mockSystemInfo = null;
  mockTiers = [{ name: "pro", display_name: "L", shared_contexts: true, team_invitations: true }];
  mockGetConfig.mockResolvedValue(STORED_CONFIG);
  mockUpdateConfig.mockResolvedValue(STORED_CONFIG);
  mockGetContexts.mockResolvedValue({ contexts: [], total: 0 });
  mockCheckKey.mockResolvedValue({
    has_key: true,
    can_configure: true,
    external_keys_url: "/workspace/settings/keys",
  });
});

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  Reflect.deleteProperty(navigator, "languages");
});

function HoldProbe() {
  return <span data-testid="prompt-hold">{useAnnouncementPromptHeld() ? "held" : "free"}</span>;
}

const holdState = () => screen.getByTestId("prompt-hold").textContent;

describe("OnboardingCard and the announcement-email question (#3264)", () => {
  it("holds it while deciding and while open, and releases it on close", async () => {
    let resolveContexts: (value: unknown) => void = () => undefined;
    mockGetContexts.mockReturnValueOnce(new Promise(resolve => (resolveContexts = resolve)));
    render(<><OnboardingCard /><HoldProbe /></>);

    expect(holdState()).toBe("held");
    resolveContexts({ contexts: [], total: 0 });
    expect(await screen.findByRole("dialog")).toBeInTheDocument();
    expect(holdState()).toBe("held");

    fireEvent.click(screen.getByRole("button", { name: "dismiss" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).not.toBeInTheDocument());
    expect(holdState()).toBe("free");
  });

  it("releases it when the guide decides not to open", async () => {
    mockGetContexts.mockResolvedValue({ contexts: [{ id: "existing" }], total: 1 });
    render(<><OnboardingCard /><HoldProbe /></>);

    await waitFor(() => expect(mockGetContexts).toHaveBeenCalledOnce());
    await waitFor(() => expect(holdState()).toBe("free"));
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
  });

  it("holds it while the workspace loads", () => {
    mockUseWorkspace.mockReturnValue({ currentWorkspace: null, currentWorkspaceId: null, loading: true });
    render(<><OnboardingCard /><HoldProbe /></>);

    expect(holdState()).toBe("held");
  });

  it("does not hold it for a member who never gets the guide", () => {
    setWorkspace("member");
    render(<><OnboardingCard /><HoldProbe /></>);

    expect(holdState()).toBe("free");
  });

  it("releases it on unmount", () => {
    const view = render(<><OnboardingCard /><HoldProbe /></>);
    expect(holdState()).toBe("held");

    view.rerender(<HoldProbe />);

    expect(holdState()).toBe("free");
  });
});

describe("OnboardingCard trigger gating", () => {
  it("keeps a failed context lookup retryable from the practice launcher", async () => {
    mockGetContexts.mockRejectedValueOnce(new Error("offline"));
    render(<OnboardingCard replay />);
    expect(await screen.findByText("errors.loadFailed")).toBeVisible();
    fireEvent.click(screen.getByRole("button", { name: "retryLoad" }));
    expect(await screen.findByText("context.createButton")).toBeVisible();
    expect(mockGetContexts).toHaveBeenCalledTimes(2);
  });

  it("closes practice when a retry discovers existing non-practice contexts", async () => {
    mockGetContexts.mockRejectedValueOnce(new Error("offline"))
      .mockResolvedValueOnce({ contexts: [{ id: "existing" }] });
    const onClose = vi.fn();
    render(<OnboardingCard replay onClose={onClose} />);
    fireEvent.click(await screen.findByRole("button", { name: "retryLoad" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).not.toBeInTheDocument());
    expect(onClose).toHaveBeenCalledOnce();
    expect(mockCreateContext).not.toHaveBeenCalled();
  });

  it("keeps the dashboard card hidden when the context lookup fails", async () => {
    mockGetContexts.mockRejectedValueOnce(new Error("offline"));
    render(<OnboardingCard />);
    await waitFor(() => expect(mockGetContexts).toHaveBeenCalledOnce());
    // Let the rejected probe settle; the dialog renders in a portal, so look at the screen.
    await new Promise(resolve => setTimeout(resolve, 0));
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(screen.queryByText("errors.loadFailed")).not.toBeInTheDocument();
    expect(window.localStorage.getItem("onboarding:u1:ws-1:wizard")).toBeNull();
  });

  it("closes a load error without recording a dismissal", async () => {
    mockGetContexts.mockRejectedValueOnce(new Error("offline"));
    const onClose = vi.fn();
    render(<OnboardingCard replay onClose={onClose} />);
    await screen.findByText("errors.loadFailed");
    fireEvent.keyDown(screen.getByRole("dialog"), { key: "Escape" });
    await waitFor(() => expect(screen.queryByRole("dialog")).not.toBeInTheDocument());
    expect(onClose).toHaveBeenCalledOnce();
    expect(window.localStorage.getItem("onboarding:u1:ws-1:wizard")).toBeNull();
  });

  it("does not probe again when the parent re-renders with a new onClose", async () => {
    const { rerender } = render(<OnboardingCard replay onClose={() => {}} />);
    await screen.findByText("context.createButton");
    rerender(<OnboardingCard replay onClose={() => {}} />);
    await screen.findByText("context.createButton");
    expect(mockGetContexts).toHaveBeenCalledOnce();
  });

  it.each(["create", "save"])("ends a definite %s conflict without uncertain-write recovery", async operation => {
    const conflict = new ApiError({ status: 409, error: "RES-002", message: "English server prose", details: { reason: "workspace_changed" } });
    if (operation === "save") {
      window.localStorage.setItem("onboarding:u1:ws-1:wizard", JSON.stringify({ step: "memory", contextId: "c1" }));
      mockGetContexts.mockResolvedValue({ contexts: [{ id: "c1", workspace_id: "ws-1", is_private: true, created_by: "u1" }] });
      mockRemember.mockRejectedValueOnce(conflict);
    } else {
      mockCreateContext.mockRejectedValueOnce(conflict);
    }
    render(<OnboardingCard replay />);
    fireEvent.click(await screen.findByText(operation === "create" ? "use.skip" : "memory.saveButton"));
    expect(await screen.findByText("errors.workspaceChanged")).toBeVisible();
    expect(screen.queryByText("recovery")).not.toBeInTheDocument();
    expect(screen.queryByText("English server prose")).not.toBeInTheDocument();
    expect(JSON.parse(localStorage.getItem("onboarding:u1:ws-1:wizard")!).step).toBe("ended");
  });

  it.each([
    [["cleanup"], "basic", { current: 1000, limit: 1000 }, "errors.memoryLimit errors.memoryLimitUpgrade"],
    [["cleanup", "admin"], "basic", { current: 1000, limit: 1000 }, "errors.memoryLimit errors.memoryLimitAdmin"],
    [["cleanup"], null, {}, "errors.memoryLimitNoCounts"],
  ])("names the workspace memory limit and its remedies (#3022): %j", async (remedies, requiredPlan, counts, text) => {
    const refusal = new ApiError({
      status: 429,
      error: "QUOTA-001",
      message: "English server prose",
      details: { gate: "quota", quota_type: "memories", remedies, required_plan: requiredPlan },
      gate: { state: "quota", quotaType: "memories", ...counts },
    });
    window.localStorage.setItem("onboarding:u1:ws-1:wizard", JSON.stringify({ step: "memory", contextId: "c1" }));
    mockGetContexts.mockResolvedValue({ contexts: [{ id: "c1", workspace_id: "ws-1", is_private: true, created_by: "u1" }] });
    mockRemember.mockRejectedValueOnce(refusal);
    render(<OnboardingCard replay />);
    fireEvent.click(await screen.findByText("memory.saveButton"));
    expect(await screen.findByText(text)).toBeVisible();
    expect(screen.queryByText("errors.saveFailed")).not.toBeInTheDocument();
    expect(screen.queryByText("English server prose")).not.toBeInTheDocument();
  });

  it.each([
    ["en", en, "(1,000 of 1,000)"],
    ["ja", ja, "（1,000 / 1,000 件）"],
  ])("formats the memory limit counts for the locale (%s)", async (locale, messages, counts) => {
    const { createTranslator } = await vi.importActual<typeof import("next-intl")>("next-intl");
    const t = createTranslator({ locale, messages, namespace: "onboarding" });
    expect(t("errors.memoryLimit", { current: 1000, limit: 1000 })).toContain(counts);
  });

  it("keeps the generic save failure for another quota refusal", async () => {
    const refusal = new ApiError({
      status: 429,
      error: "QUOTA-001",
      message: "English server prose",
      details: { gate: "quota", quota_type: "memories_per_day" },
      gate: { state: "quota", quotaType: "memories_per_day", current: 100, limit: 100 },
    });
    window.localStorage.setItem("onboarding:u1:ws-1:wizard", JSON.stringify({ step: "memory", contextId: "c1" }));
    mockGetContexts.mockResolvedValue({ contexts: [{ id: "c1", workspace_id: "ws-1", is_private: true, created_by: "u1" }] });
    mockRemember.mockRejectedValueOnce(refusal);
    render(<OnboardingCard replay />);
    fireEvent.click(await screen.findByText("memory.saveButton"));
    expect(await screen.findByText("errors.saveFailed")).toBeVisible();
  });

  it("keeps completed practice terminal after its context is deleted", async () => {
    window.localStorage.setItem("onboarding:u1:ws-1:wizard", JSON.stringify({ step: "recall", contextId: "c1" }));
    mockGetContexts.mockResolvedValue({ contexts: [{ id: "c1", workspace_id: "ws-1", is_private: true, created_by: "u1" }] });
    mockRecall.mockResolvedValueOnce({ results: [] });
    const first = render(<OnboardingCard replay />);
    fireEvent.click(await screen.findByText("recall.searchButton"));
    await screen.findByText("done.title");
    first.unmount();
    mockGetContexts.mockClear().mockResolvedValue({ contexts: [] });
    const second = render(<OnboardingCard replay />);
    await waitFor(() => expect(second.container).toBeEmptyDOMElement());
    expect(mockGetContexts).not.toHaveBeenCalled();
    expect(mockCreateContext).not.toHaveBeenCalled();
  });
  it("shows the create-context step for an owner with zero contexts + a key", async () => {
    render(<OnboardingCard />);
    await waitFor(() =>
      expect(screen.getByText("context.createButton")).toBeInTheDocument(),
    );
  });

  it("renders nothing when the user already has contexts", async () => {
    mockGetContexts.mockResolvedValue({
      contexts: [{ id: "c1" }],
      total: 1,
    });
    const { container } = render(<OnboardingCard />);
    await waitFor(() => expect(mockGetContexts).toHaveBeenCalled());
    expect(container).toBeEmptyDOMElement();
  });

  it("renders nothing for a member (cannot create contexts)", async () => {
    setWorkspace("member");
    const { container } = render(<OnboardingCard />);
    // role gate short-circuits before any contexts fetch
    await waitFor(() => expect(container).toBeEmptyDOMElement());
    expect(mockGetContexts).not.toHaveBeenCalled();
  });

  it("renders nothing when previously dismissed", async () => {
    window.localStorage.setItem("onboarding:u1:ws-1:wizard", JSON.stringify({ step: "context", dismissed: true }));
    const { container } = render(<OnboardingCard />);
    await waitFor(() => expect(container).toBeEmptyDOMElement());
    expect(mockGetContexts).not.toHaveBeenCalled();
  });

  it("lets the platform-supplied embedding credential power the sample", async () => {
    mockCheckKey.mockResolvedValue({ has_key: false, embedding_available: true });
    render(<OnboardingCard />);
    expect(await screen.findByText("context.createButton")).toBeInTheDocument();
  });

  it("does not block an older server that knows only whether the workspace has a key", async () => {
    mockCheckKey.mockResolvedValue({ has_key: false });
    render(<OnboardingCard />); expect(await screen.findByText("context.createButton")).toBeInTheDocument();
  });
  it("withholds the save step when a create response belongs to another workspace", async () => {
    mockCreateContext.mockResolvedValue({ id: "other", workspace_id: "ws-B", created_by: "u1", is_private: true });
    render(<OnboardingCard />); fireEvent.click(await screen.findByText("use.skip"));
    expect(await screen.findByText("recovery")).toBeInTheDocument();
    expect(mockRemember).not.toHaveBeenCalled();
  });

  it("resumes Recall only for a still-visible practice context without saving a sample twice", async () => {
    window.localStorage.setItem("onboarding:u1:ws-1:wizard", JSON.stringify({ step: "recall", contextId: "c1" }));
    mockGetContexts.mockResolvedValue({ contexts: [{ id: "c1", workspace_id: "ws-1", is_private: true, created_by: "u1" }] });
    render(<OnboardingCard />);
    expect(await screen.findByText("recall.searchButton")).toBeInTheDocument();
    expect(mockCreateContext).not.toHaveBeenCalled(); expect(mockRemember).not.toHaveBeenCalled();
  });

  it("shows a recovery path for a lost write response without repeating the write", async () => {
    window.localStorage.setItem("onboarding:u1:ws-1:wizard", JSON.stringify({ step: "saving", contextId: "c1" }));
    mockGetContexts.mockResolvedValue({ contexts: [{ id: "c1", workspace_id: "ws-1", is_private: true, created_by: "u1" }] });
    render(<OnboardingCard />);
    expect(await screen.findByText("recovery")).toBeInTheDocument();
    expect(screen.queryByText("memory.saveButton")).toBeNull();
    expect(mockRemember).not.toHaveBeenCalled();
  });

  it("ends an uncertain practice and keeps manual replay read-only", async () => {
    window.localStorage.setItem("onboarding:u1:ws-1:wizard", JSON.stringify({ step: "creating" }));
    const first = render(<OnboardingCard replay />);
    fireEvent.click(await screen.findByText("endPractice"));
    first.unmount();
    const again = render(<OnboardingCard replay />);
    await waitFor(() => expect(again.container).toBeEmptyDOMElement());
    expect(JSON.parse(localStorage.getItem("onboarding:u1:ws-1:wizard")!).step).toBe("ended");
    expect(mockCreateContext).not.toHaveBeenCalled(); expect(mockRemember).not.toHaveBeenCalled();
  });

  it("does not resume a sample after access is removed or owner is demoted", async () => {
    window.localStorage.setItem("onboarding:u1:ws-1:wizard", JSON.stringify({ step: "memory", contextId: "gone" }));
    const page = render(<OnboardingCard replay />);
    expect(await screen.findByText("recovery")).toBeInTheDocument();
    expect(screen.queryByText("memory.saveButton")).toBeNull();
    setWorkspace("admin"); page.rerender(<OnboardingCard replay />);
    expect(page.container).toBeEmptyDOMElement(); expect(mockRemember).not.toHaveBeenCalled();
  });

  it("two resumed forms can claim the same sample write only once", async () => {
    window.localStorage.setItem("onboarding:u1:ws-1:wizard", JSON.stringify({ step: "memory", contextId: "c1" }));
    mockGetContexts.mockResolvedValue({ contexts: [{ id: "c1", workspace_id: "ws-1", is_private: true, created_by: "u1" }] });
    mockRemember.mockResolvedValue({ status: "success" });
    render(<><OnboardingCard /><OnboardingCard /></>);
    const [first, second] = await screen.findAllByText("memory.saveButton");
    fireEvent.click(first); fireEvent.click(second);
    expect(await screen.findByText("recall.searchButton")).toBeInTheDocument();
    expect(await screen.findByText("recovery")).toBeInTheDocument();
    expect(mockRemember).toHaveBeenCalledTimes(1);
    expect(mockRemember).toHaveBeenCalledWith(expect.objectContaining({ private_workspace_id: "ws-1" }));
  });

  it("skips the key probe and shows the normal flow when byok is off (#1167)", async () => {
    mockFeatures = { byok: false };
    render(<OnboardingCard />);
    await waitFor(() =>
      expect(screen.getByText("context.createButton")).toBeInTheDocument(),
    );
    // Probe never fired — the API 404s in a BYOK-off deployment and env
    // keys serve embeddings, so no needsKey notice either.
    expect(mockCheckKey).not.toHaveBeenCalled();
    expect(screen.queryByText("needsKey.title")).toBeNull();
  });

  it("shows the embedding-key notice (not the flow) when no key is configured, and its CTA uses the real /workspace route (not the backend value)", async () => {
    mockCheckKey.mockResolvedValue({
      has_key: false,
      embedding_available: false,
      can_configure: true,
      // The backend returns this prefix-less (404-ing) value; the card must NOT use it.
      external_keys_url: "/integrations/external-keys",
    });
    render(<OnboardingCard />);
    await waitFor(() =>
      expect(screen.getByText("needsKey.title")).toBeInTheDocument(),
    );
    expect(screen.queryByText("context.createButton")).not.toBeInTheDocument();
    // MCP writes need the same embedding key, so the key comes first.
    expect(screen.queryByRole("link", { name: "mcp.link" })).not.toBeInTheDocument();

    fireEvent.click(screen.getByText("needsKey.button"));
    expect(mockPush).toHaveBeenCalledWith(
      "/workspace/integrations/external-keys",
    );
  });
});

describe("OnboardingCard value-moment happy path", () => {
  it("closes a recovery replay before opening the contexts list", async () => {
    window.localStorage.setItem("onboarding:u1:ws-1:wizard", JSON.stringify({ step: "creating" }));
    const onClose = vi.fn();
    render(<OnboardingCard replay onClose={onClose} />);
    fireEvent.click(await screen.findByText("openContexts"));
    await waitFor(() => expect(screen.queryByRole("dialog")).not.toBeInTheDocument());
    expect(onClose).toHaveBeenCalledOnce();
    expect(mockPush).toHaveBeenCalledWith("/workspace/contexts");
    expect(mockCreateContext).not.toHaveBeenCalled();
    expect(mockRemember).not.toHaveBeenCalled();
  });

  it("walks create → save → recall and shows the recalled hit", async () => {
    mockCreateContext.mockResolvedValue({ id: "ctx-1", name: "x", workspace_id: "ws-1", is_private: true, created_by: "u1" });
    mockRemember.mockResolvedValue({
      status: "success",
      memory_id: "m1",
      scope: "persistent",
    });
    mockRecall.mockResolvedValue({
      results: [
        {
          memory_id: "m1",
          summary: "the saved sample memory",
          context_summary: null,
          type: "note",
          importance: 0.7,
          scope: "persistent",
          created_at: "2026-06-13T00:00:00Z",
          client: "web",
          tags: [],
          context: null,
          score: 0.92,
        },
      ],
      related_tags: [],
    });

    render(<OnboardingCard />);

    // Step 1: create the default context without entering a name
    await waitFor(() =>
      expect(screen.getByText("context.createButton")).toBeInTheDocument(),
    );
    expect(screen.getByRole("dialog")).toBeVisible();
    expect(screen.queryByLabelText("context.nameLabel")).not.toBeInTheDocument();
    expect(screen.getByText("context.lead")).toBeInTheDocument();
    fireEvent.click(screen.getByText("use.skip"));

    // #3247: the connection screen for the new context comes first, also
    // when the first screens were seen already; "later" moves on.
    expect(await screen.findByText("chat.title")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "chat.later" }));
    expect(localStorage.getItem("onboarding:u1:intro")).toBe("done");

    // Step 2: save memory
    await waitFor(() =>
      expect(screen.getByText("memory.saveButton")).toBeInTheDocument(),
    );
    expect(mockCreateContext).toHaveBeenCalledWith({
      name: expect.stringMatching(/^my-first-context-[0-9a-f-]{36}$/),
      display_name: "My First Context",
      is_private: true,
      expected_workspace_id: "ws-1",
    });
    fireEvent.click(screen.getByText("memory.saveButton"));

    // Step 3: recall
    await waitFor(() =>
      expect(screen.getByText("recall.searchButton")).toBeInTheDocument(),
    );
    expect(mockRemember).toHaveBeenCalledWith(
      expect.objectContaining({
        type: "note",
        context: { context_id: "ctx-1" },
      }),
    );
    fireEvent.click(screen.getByText("recall.searchButton"));

    // Done: the recalled hit is shown (the value moment)
    await waitFor(() =>
      expect(screen.getByText("the saved sample memory")).toBeInTheDocument(),
    );
    expect(mockRecall).toHaveBeenCalledWith(
      expect.objectContaining({ filters: { context_id: "ctx-1" } }),
    );
    expect(screen.getByText("done.title")).toBeInTheDocument();

    // The MCP pointer opens the connection card on the Integrations entry,
    // not the API keys tab: clients register over OAuth (#2698).
    const links = screen.getAllByRole("link", { name: "mcp.link" });
    expect(links).toHaveLength(1);
    expect(links[0]).toHaveAttribute("href", "/workspace/integrations#mcp-connection");
  });

  it("shows a fallback (not a blank screen) when recall returns no results", async () => {
    mockCreateContext.mockResolvedValue({ id: "ctx-1", name: "x", workspace_id: "ws-1", is_private: true, created_by: "u1" });
    mockRemember.mockResolvedValue({
      status: "success",
      memory_id: "m1",
      scope: "persistent",
    });
    mockRecall.mockResolvedValue({ results: [], related_tags: [] });

    render(<OnboardingCard />);
    await waitFor(() =>
      expect(screen.getByText("context.createButton")).toBeInTheDocument(),
    );
    fireEvent.click(screen.getByText("use.skip"));
    fireEvent.click(await screen.findByRole("button", { name: "chat.next" }));
    await waitFor(() =>
      expect(screen.getByText("memory.saveButton")).toBeInTheDocument(),
    );
    fireEvent.click(screen.getByText("memory.saveButton"));
    await waitFor(() =>
      expect(screen.getByText("recall.searchButton")).toBeInTheDocument(),
    );
    fireEvent.click(screen.getByText("recall.searchButton"));

    await waitFor(() =>
      expect(screen.getByText("recall.noResults")).toBeInTheDocument(),
    );
    expect(screen.getByText("done.title")).toBeInTheDocument();
  });

  it("shows a failed creation inside the dialog", async () => {
    mockCreateContext.mockRejectedValueOnce(new Error("offline"));
    render(<OnboardingCard />);
    fireEvent.click(await screen.findByText("use.skip"));
    expect(await screen.findByText("errors.createFailed")).toBeVisible();
    expect(screen.getByRole("dialog")).toContainElement(screen.getByText("errors.createFailed"));
    expect(mockToast).not.toHaveBeenCalled();
  });

  it("lets a pending Recall be dismissed", async () => {
    window.localStorage.setItem("onboarding:u1:ws-1:wizard", JSON.stringify({ step: "recall", contextId: "c1" }));
    mockGetContexts.mockResolvedValue({ contexts: [{ id: "c1", workspace_id: "ws-1", is_private: true, created_by: "u1" }] });
    mockRecall.mockReturnValue(new Promise(() => {}));
    render(<OnboardingCard />);
    fireEvent.click(await screen.findByText("recall.searchButton"));
    expect(mockRecall).toHaveBeenCalledOnce();
    fireEvent.click(screen.getByRole("button", { name: "dismiss" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).not.toBeInTheDocument());
  });

  it("keeps the guide open while a create is pending", async () => {
    mockCreateContext.mockReturnValue(new Promise(() => {}));
    render(<OnboardingCard />);
    fireEvent.click(await screen.findByText("use.skip"));
    await waitFor(() => expect(screen.getByRole("button", { name: "dismiss" })).toBeDisabled());
    fireEvent.keyDown(screen.getByRole("dialog"), { key: "Escape" });
    expect(screen.getByRole("dialog")).toBeInTheDocument();
  });

  it("queues a dismissal behind another tab's claim so neither is lost", async () => {
    let tail: Promise<unknown> = Promise.resolve();
    Object.defineProperty(navigator, "locks", {
      configurable: true,
      value: { request: (_name: string, run: () => unknown) => { const result = tail.then(run); tail = result.catch(() => undefined); return result; } },
    });
    render(<OnboardingCard />);
    await screen.findByText("context.createButton");
    // Another tab is inside its claim: it read "context" and is about to write "creating".
    let claim: (() => void) | undefined;
    void navigator.locks.request("onboarding:u1:ws-1", () => new Promise<void>(resolve => {
      claim = () => { localStorage.setItem("onboarding:u1:ws-1:wizard", JSON.stringify({ step: "creating" })); resolve(); };
    }));
    fireEvent.click(screen.getByRole("button", { name: "dismiss" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).not.toBeInTheDocument());
    await waitFor(() => expect(claim).toBeDefined());
    claim!();
    await waitFor(() => expect(JSON.parse(localStorage.getItem("onboarding:u1:ws-1:wizard")!)).toEqual({ step: "creating", dismissed: true }));
  });

  it("runs the practice without Web Locks or crypto.randomUUID (plain-HTTP self-hosting)", async () => {
    Object.defineProperty(navigator, "locks", { configurable: true, value: undefined });
    const randomUUID = Object.getOwnPropertyDescriptor(crypto, "randomUUID");
    Object.defineProperty(crypto, "randomUUID", { configurable: true, value: undefined });
    try {
      mockCreateContext.mockResolvedValue({ id: "ctx-1", workspace_id: "ws-1", is_private: true, created_by: "u1" });
      render(<OnboardingCard />);
      fireEvent.click(await screen.findByText("use.skip"));
      fireEvent.click(await screen.findByRole("button", { name: "chat.later" }));
      expect(await screen.findByText("memory.saveButton")).toBeInTheDocument();
      expect(mockCreateContext).toHaveBeenCalledWith(expect.objectContaining({
        name: expect.stringMatching(/^my-first-context-[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/),
      }));
      expect(JSON.parse(localStorage.getItem("onboarding:u1:ws-1:wizard")!)).toEqual({ step: "memory", contextId: "ctx-1" });
    } finally {
      if (randomUUID) Object.defineProperty(crypto, "randomUUID", randomUUID);
      else Reflect.deleteProperty(crypto, "randomUUID");
    }
  });

  it("a reload before the connection screen is left shows it again; leaving it clears the mark (#3247)", async () => {
    const wizard = () => JSON.parse(localStorage.getItem("onboarding:u1:ws-1:wizard")!);
    mockCreateContext.mockResolvedValue({ id: "ctx-1", workspace_id: "ws-1", is_private: true, created_by: "u1" });
    const first = render(<OnboardingCard />);
    fireEvent.click(await screen.findByText("use.skip"));
    expect(await screen.findByText("chat.title")).toBeInTheDocument();
    expect(wizard()).toEqual({ step: "memory", contextId: "ctx-1", connect: true });
    first.unmount();

    mockGetContexts.mockResolvedValue({ contexts: [{ id: "ctx-1", workspace_id: "ws-1", is_private: true, created_by: "u1" }] });
    const second = render(<OnboardingCard />);
    expect(await screen.findByText("chat.title")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "chat.later" }));
    expect(await screen.findByText("memory.saveButton")).toBeInTheDocument();
    await waitFor(() => expect(wizard()).toEqual({ step: "memory", contextId: "ctx-1" }));
    second.unmount();

    render(<OnboardingCard />);
    expect(await screen.findByText("memory.saveButton")).toBeInTheDocument();
    expect(screen.queryByText("chat.title")).not.toBeInTheDocument();
  });

  it("following the link to the Integrations card keeps the connection screen for the next visit, until Next or Later (#3247)", async () => {
    const wizard = () => JSON.parse(localStorage.getItem("onboarding:u1:ws-1:wizard")!);
    mockCreateContext.mockResolvedValue({ id: "ctx-1", workspace_id: "ws-1", is_private: true, created_by: "u1" });
    const first = render(<OnboardingCard />);
    fireEvent.click(await screen.findByText("use.skip"));
    fireEvent.click(await screen.findByRole("link", { name: "chat.guide" }));
    // Following the link leaves nothing done, so the screen stays due.
    expect(wizard()).toEqual({ step: "memory", contextId: "ctx-1", connect: true });
    expect(localStorage.getItem("onboarding:u1:intro")).toBe("done");
    first.unmount();

    mockGetContexts.mockResolvedValue({ contexts: [{ id: "ctx-1", workspace_id: "ws-1", is_private: true, created_by: "u1" }] });
    const second = render(<OnboardingCard />);
    expect(await screen.findByText("chat.title")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("link", { name: "chat.guide" }));
    expect(wizard()).toEqual({ step: "memory", contextId: "ctx-1", connect: true });
    second.unmount();

    const third = render(<OnboardingCard />);
    expect(await screen.findByText("chat.title")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "chat.next" }));
    await waitFor(() => expect(wizard()).toEqual({ step: "memory", contextId: "ctx-1" }));
    third.unmount();

    render(<OnboardingCard />);
    expect(await screen.findByText("memory.saveButton")).toBeInTheDocument();
    expect(screen.queryByText("chat.title")).not.toBeInTheDocument();
  });

  it("dismiss persists to localStorage and hides the card", async () => {
    render(<OnboardingCard />);
    await waitFor(() =>
      expect(screen.getByRole("button", { name: "dismiss" })).toBeInTheDocument(),
    );
    fireEvent.click(screen.getByRole("button", { name: "dismiss" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).not.toBeInTheDocument());
    expect(JSON.parse(window.localStorage.getItem("onboarding:u1:ws-1:wizard")!).dismissed).toBe(true);
  });
});

describe("OnboardingCard first screens (#2701)", () => {
  beforeEach(() => {
    window.localStorage.removeItem("onboarding:u1:intro");
  });

  function browserIn(languages: string[], timeZone: string) {
    Object.defineProperty(navigator, "languages", { configurable: true, value: languages });
    vi.spyOn(Intl, "DateTimeFormat").mockImplementation(
      (() => ({ resolvedOptions: () => ({ timeZone }) })) as unknown as typeof Intl.DateTimeFormat,
    );
  }

  /** The first context exists: the practice resumes at "save a memory". */
  function withPracticeContext() {
    window.localStorage.setItem("onboarding:u1:ws-1:wizard", JSON.stringify({ step: "memory", contextId: "c1" }));
    mockGetContexts.mockResolvedValue({ contexts: [{ id: "c1", workspace_id: "ws-1", is_private: true, created_by: "u1" }] });
  }

  it("asks for the language and timezone first, prefilled from the browser, and saves them before switching the language", async () => {
    browserIn(["ja-JP", "en-US"], "Asia/Tokyo");
    render(<OnboardingCard />);
    expect(await screen.findByText("prefs.title")).toBeInTheDocument();
    expect(screen.getByText("prefs.detected")).toBeInTheDocument();
    expect(screen.queryByText("context.createButton")).not.toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "prefs.save" }));

    expect(await screen.findByText("context.createButton")).toBeInTheDocument();
    expect(mockUpdateProfile).toHaveBeenCalledWith({ locale: "ja", timezone: "Asia/Tokyo" });
    // The layout re-applies the saved user locale, so the refresh comes first.
    expect(mockRefetchUser.mock.invocationCallOrder[0]).toBeLessThan(mockSetLocale.mock.invocationCallOrder[0]);
    expect(mockSetLocale).toHaveBeenCalledWith("ja");
    expect(localStorage.getItem("onboarding:u1:intro")).toBe("chat");
  });

  it("uses the browser timezone even off the common list, and keeps a language the browser does not offer", async () => {
    browserIn(["fr-FR"], "Europe/Berlin");
    render(<OnboardingCard />);
    fireEvent.click(await screen.findByRole("button", { name: "prefs.save" }));
    await screen.findByText("context.createButton");
    expect(mockUpdateProfile).toHaveBeenCalledWith({ locale: "en", timezone: "Europe/Berlin" });
  });

  it("keeps values the user already chose instead of the browser's", async () => {
    mockProfile = { timezone: "Asia/Kolkata", locale: "ja" };
    browserIn(["en-US"], "America/New_York");
    render(<OnboardingCard />);
    expect(await screen.findByText("prefs.title")).toBeInTheDocument();
    expect(screen.queryByText("prefs.detected")).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "prefs.save" }));
    await screen.findByText("context.createButton");
    expect(mockUpdateProfile).toHaveBeenCalledWith({ locale: "ja", timezone: "Asia/Kolkata" });
  });

  it("asks once per user, not again for another workspace", async () => {
    window.localStorage.setItem("onboarding:u1:intro", "done");
    mockUseWorkspace.mockReturnValue({
      currentWorkspace: { id: "ws-2", current_user_role: "owner" },
      currentWorkspaceId: "ws-2",
      loading: false,
    });
    render(<OnboardingCard />);
    expect(await screen.findByText("context.createButton")).toBeInTheDocument();
    expect(screen.queryByText("prefs.title")).not.toBeInTheDocument();
  });

  it("stays on the screen with the error inside the dialog when the save fails", async () => {
    mockUpdateProfile.mockRejectedValueOnce(new Error("offline"));
    render(<OnboardingCard />);
    fireEvent.click(await screen.findByRole("button", { name: "prefs.save" }));
    expect(await screen.findByText("prefs.saveFailed")).toBeVisible();
    expect(screen.getByRole("dialog")).toContainElement(screen.getByText("prefs.saveFailed"));
    expect(screen.getByText("prefs.title")).toBeInTheDocument();
    expect(mockSetLocale).not.toHaveBeenCalled();
    expect(localStorage.getItem("onboarding:u1:intro")).toBeNull();
  });

  it("treats a failed refresh after the save as a failed save, so the language is not switched back", async () => {
    mockRefetchUser.mockResolvedValueOnce(undefined);
    render(<OnboardingCard />);
    fireEvent.click(await screen.findByRole("button", { name: "prefs.save" }));
    expect(await screen.findByText("prefs.saveFailed")).toBeVisible();
    expect(mockSetLocale).not.toHaveBeenCalled();
    expect(localStorage.getItem("onboarding:u1:intro")).toBeNull();
  });

  it("cannot be closed while the save is in flight", async () => {
    mockUpdateProfile.mockReturnValueOnce(new Promise(() => {}));
    render(<OnboardingCard />);
    fireEvent.click(await screen.findByRole("button", { name: "prefs.save" }));
    await waitFor(() => expect(screen.getByRole("button", { name: "dismiss" })).toBeDisabled());
    fireEvent.keyDown(screen.getByRole("dialog"), { key: "Escape" });
    expect(screen.getByRole("dialog")).toBeInTheDocument();
  });

  it("skip saves nothing and moves on to creating the first context", async () => {
    render(<OnboardingCard />);
    fireEvent.click(await screen.findByRole("button", { name: "prefs.skip" }));
    expect(await screen.findByText("context.createButton")).toBeInTheDocument();
    expect(mockUpdateProfile).not.toHaveBeenCalled();
    expect(mockSetLocale).not.toHaveBeenCalled();
  });

  it("shows the chat screen right after the first context is created, then the optional practice", async () => {
    window.localStorage.setItem("onboarding:u1:intro", "chat");
    mockCreateContext.mockResolvedValue({ id: "ctx-1", workspace_id: "ws-1", is_private: true, created_by: "u1" });
    render(<OnboardingCard />);
    expect(await screen.findByText("context.createButton")).toBeInTheDocument();
    expect(screen.queryByText("chat.title")).not.toBeInTheDocument();

    fireEvent.click(screen.getByText("use.skip"));

    expect(await screen.findByText("chat.title")).toBeInTheDocument();
    expect(screen.queryByText("memory.saveButton")).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "chat.next" }));
    expect(await screen.findByText("memory.saveButton")).toBeInTheDocument();
    expect(screen.getByText("memory.optional")).toBeInTheDocument();
    expect(localStorage.getItem("onboarding:u1:intro")).toBe("done");
  });

  it("shows the per-client steps with the plain MCP URL in the tab that needs it, never ?context= (#3256)", async () => {
    window.localStorage.setItem("onboarding:u1:intro", "chat");
    withPracticeContext();
    render(<OnboardingCard />);
    expect(await screen.findByText("chat.title")).toBeInTheDocument();
    expect(screen.getByRole("tablist", { name: "clients.label" })).toBeInTheDocument();
    // No URL block above the tabs; the Claude tab shows the deployment's URL.
    expect(screen.queryByText("quickStart.title")).not.toBeInTheDocument();
    const panel = screen.getByRole("tabpanel");
    const url = within(panel).getByText(/\/mcp$/);
    expect(within(panel).getByText("noSecret")).toBeInTheDocument();
    fireEvent.click(within(panel).getByRole("button", { name: "copyUrl" }));
    expect(mockCopy).toHaveBeenCalledWith(url.textContent, expect.any(String));
    expect(screen.getByRole("dialog").textContent).not.toContain("?context=");
    expect(screen.getByRole("link", { name: "chat.guide" })).toHaveAttribute(
      "href",
      "/workspace/integrations#mcp-connection",
    );
  });

  it("announces a successful copy to screen readers", async () => {
    window.localStorage.setItem("onboarding:u1:intro", "chat");
    withPracticeContext();
    mockCopied = true;
    render(<OnboardingCard />);
    await screen.findByText("chat.title");
    const status = screen.getAllByText("quickStart.copied").find((el) => el.getAttribute("aria-live"))!;
    expect(status).toHaveAttribute("aria-live", "polite");
  });

  it("keeps a failed copy inside the dialog with the copy-by-hand hint", async () => {
    window.localStorage.setItem("onboarding:u1:intro", "chat");
    withPracticeContext();
    mockCopy.mockRejectedValueOnce(new Error("denied"));
    render(<OnboardingCard />);
    fireEvent.click(await screen.findByRole("button", { name: "copyUrl" }));
    expect(await screen.findByText("copyFailedManualHint")).toBeVisible();
    expect(screen.getByRole("dialog")).toContainElement(screen.getByText("copyFailedManualHint"));
    expect(mockToast).not.toHaveBeenCalled();
  });

  it("opens optional plugin instructions without completing the chat screen", async () => {
    window.localStorage.setItem("onboarding:u1:intro", "chat");
    withPracticeContext();
    render(<OnboardingCard />);
    const link = await screen.findByRole("link", { name: "label newTab" });
    expect(link).toHaveAttribute("href", "https://www.kagura-ai.com/help/guide/#plugins");
    fireEvent.click(link);
    expect(localStorage.getItem("onboarding:u1:intro")).toBe("chat");
    expect(screen.getByText("chat.title")).toBeInTheDocument();
  });

  it.each([
    ["sets none", { chatgpt_app_url: null }],
    ["returns a non-https value", { chatgpt_app_url: "javascript:alert(1)" }],
  ])("shows no ChatGPT app link on the chat screen when the deployment %s", async (_label, info) => {
    window.localStorage.setItem("onboarding:u1:intro", "chat");
    withPracticeContext();
    mockSystemInfo = info;
    render(<OnboardingCard />);
    expect(await screen.findByText("chat.title")).toBeInTheDocument();
    expect(screen.getAllByRole("link", { name: "label newTab" })).toHaveLength(1);
    expect(screen.getAllByText("description")).toHaveLength(1);
  });

  it("opens the deployment's ChatGPT app without completing the chat screen", async () => {
    window.localStorage.setItem("onboarding:u1:intro", "chat");
    withPracticeContext();
    mockSystemInfo = { chatgpt_app_url: "https://example.com/chatgpt-app" };
    render(<OnboardingCard />);
    expect(await screen.findByText("chat.title")).toBeInTheDocument();
    // #3247: the listing leads the ChatGPT tab of the per-client steps.
    fireEvent.mouseDown(screen.getByRole("tab", { name: "ChatGPT" }));
    const link = screen.getAllByRole("link").find((a) => a.getAttribute("href") === "https://example.com/chatgpt-app");
    expect(link).toHaveAttribute("target", "_blank");
    expect(link).toHaveAttribute("rel", "noopener noreferrer");
    fireEvent.click(link!);
    expect(localStorage.getItem("onboarding:u1:intro")).toBe("chat");
    expect(screen.getByText("chat.title")).toBeInTheDocument();
  });

  it("shows the chat screen again after the user leaves for the per-client steps, until Next (#3247)", async () => {
    window.localStorage.setItem("onboarding:u1:intro", "chat");
    withPracticeContext();
    const first = render(<OnboardingCard />);
    fireEvent.click(await screen.findByRole("link", { name: "chat.guide" }));
    expect(localStorage.getItem("onboarding:u1:intro")).toBe("chat");
    first.unmount();

    const second = render(<OnboardingCard />);
    expect(await screen.findByText("chat.title")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "chat.next" }));
    expect(await screen.findByText("memory.saveButton")).toBeInTheDocument();
    expect(localStorage.getItem("onboarding:u1:intro")).toBe("done");
    second.unmount();

    render(<OnboardingCard />);
    expect(await screen.findByText("memory.saveButton")).toBeInTheDocument();
    expect(screen.queryByText("chat.title")).not.toBeInTheDocument();
  });

  it("shows the embedding-key notice before the chat screen", async () => {
    window.localStorage.setItem("onboarding:u1:intro", "chat");
    withPracticeContext();
    mockCheckKey.mockResolvedValue({ has_key: false, embedding_available: false });
    render(<OnboardingCard />);
    expect(await screen.findByText("needsKey.title")).toBeInTheDocument();
    expect(screen.queryByText("chat.title")).not.toBeInTheDocument();
  });

  it("ignores a browser timezone the platform does not know", async () => {
    browserIn(["en-US"], "Etc/Unknown");
    render(<OnboardingCard />);
    fireEvent.click(await screen.findByRole("button", { name: "prefs.save" }));
    await screen.findByText("context.createButton");
    expect(mockUpdateProfile).toHaveBeenCalledWith({ locale: "en", timezone: "UTC" });
  });

  it("keeps the chat screen when the per-client steps open in a new tab", async () => {
    window.localStorage.setItem("onboarding:u1:intro", "chat");
    withPracticeContext();
    render(<OnboardingCard />);
    fireEvent.click(await screen.findByRole("link", { name: "chat.guide" }), { ctrlKey: true });
    expect(localStorage.getItem("onboarding:u1:intro")).toBe("chat");
    expect(screen.getByText("chat.title")).toBeInTheDocument();
  });

  it("a replay that creates a context shows its connection screen, and leaving it keeps the stored first screens (#3247)", async () => {
    mockCreateContext.mockResolvedValue({ id: "ctx-9", workspace_id: "ws-1", is_private: true, created_by: "u1" });
    render(<OnboardingCard replay />);
    fireEvent.click(await screen.findByText("use.skip"));
    expect(await screen.findByText("chat.title")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "chat.later" }));
    expect(await screen.findByText("memory.saveButton")).toBeInTheDocument();
    expect(screen.queryByText("chat.title")).not.toBeInTheDocument();
    // The replay never showed the language screen, so it is still due.
    expect(localStorage.getItem("onboarding:u1:intro")).toBeNull();
  });

  it("a replay's \"do this later\" completes a stored chat stage, so the dashboard does not show the screen again (#3247)", async () => {
    // First run: language saved (stored "chat"), dismissed at the context step.
    window.localStorage.setItem("onboarding:u1:intro", "chat");
    window.localStorage.setItem("onboarding:u1:ws-1:wizard", JSON.stringify({ step: "context", dismissed: true }));
    mockCreateContext.mockResolvedValue({ id: "ctx-9", workspace_id: "ws-1", is_private: true, created_by: "u1" });
    const replay = render(<OnboardingCard replay />);
    fireEvent.click(await screen.findByText("use.skip"));
    expect(await screen.findByText("chat.title")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "chat.later" }));
    expect(await screen.findByText("memory.saveButton")).toBeInTheDocument();
    expect(localStorage.getItem("onboarding:u1:intro")).toBe("done");
    replay.unmount();

    mockGetContexts.mockResolvedValue({ contexts: [{ id: "ctx-9", workspace_id: "ws-1", is_private: true, created_by: "u1" }] });
    render(<OnboardingCard />);
    expect(await screen.findByText("memory.saveButton")).toBeInTheDocument();
    expect(screen.queryByText("chat.title")).not.toBeInTheDocument();
  });

  it("\"do this later\" completes a resumed connection screen (#3247)", async () => {
    window.localStorage.setItem("onboarding:u1:intro", "chat");
    withPracticeContext();
    render(<OnboardingCard />);
    fireEvent.click(await screen.findByRole("button", { name: "chat.later" }));
    expect(await screen.findByText("memory.saveButton")).toBeInTheDocument();
    expect(localStorage.getItem("onboarding:u1:intro")).toBe("done");
  });

  it("a replay from Getting started goes straight to the practice", async () => {
    render(<OnboardingCard replay />);
    expect(await screen.findByText("context.createButton")).toBeInTheDocument();
    expect(screen.queryByText("prefs.title")).not.toBeInTheDocument();
  });
});

describe("OnboardingCard: what the first context is for (#3326)", () => {
  const wizard = () => JSON.parse(localStorage.getItem("onboarding:u1:ws-1:wizard")!);
  const store = (progress: object) => localStorage.setItem("onboarding:u1:ws-1:wizard", JSON.stringify(progress));
  const created = (over: object = {}) => ({ id: "ctx-1", workspace_id: "ws-1", is_private: true, created_by: "u1", ...over });
  const choose = async (use: string) => fireEvent.click(await screen.findByRole("radio", { name: use }));
  const create = () => fireEvent.click(screen.getByRole("button", { name: "context.createButton" }));

  beforeEach(() => {
    mockCreateContext.mockImplementation(async (body: { name: string; is_private: boolean }) => created({ name: body.name, is_private: body.is_private }));
  });

  it("personal use: private, its guide, and the lane with the mark off in one update", async () => {
    render(<OnboardingCard />);
    await choose("use.personal");
    // What the choice sets is on the screen before anything is created.
    expect(screen.getByRole("switch", { name: "use.aboutYou" })).toHaveAttribute("aria-checked", "true");
    expect(screen.getByText("use.personalGuide")).toBeInTheDocument();
    expect(mockCreateContext).not.toHaveBeenCalled();
    create();
    expect(await screen.findByText("chat.title")).toBeInTheDocument();
    expect(mockCreateContext).toHaveBeenCalledWith({
      name: expect.stringMatching(/^my-first-context-/), display_name: "My First Context",
      is_private: true, usage_guide: "use.personalGuide", expected_workspace_id: "ws-1",
    });
    expect(mockUpdateConfig).toHaveBeenCalledTimes(1);
    expect(mockUpdateConfig).toHaveBeenCalledWith("ctx-1", expect.objectContaining({ user_facts_lane: true, user_fact_mark: "off", semantic_weight: 0.6 }));
    await waitFor(() => expect(wizard()).toEqual({ step: "memory", contextId: "ctx-1", connect: true, use: "personal", dismissed: false }));
  });

  it("personal use with the switch turned off still turns the mark off", async () => {
    render(<OnboardingCard />);
    await choose("use.personal");
    fireEvent.click(screen.getByRole("switch", { name: "use.aboutYou" }));
    create();
    await waitFor(() => expect(mockUpdateConfig).toHaveBeenCalledWith("ctx-1", expect.objectContaining({ user_facts_lane: false, user_fact_mark: "off" })));
  });

  it("work alone: private with its guide and no settings update", async () => {
    render(<OnboardingCard />);
    await choose("use.work");
    expect(screen.queryByRole("switch")).toBeNull();
    create();
    expect(await screen.findByText("chat.title")).toBeInTheDocument();
    expect(mockCreateContext).toHaveBeenCalledWith(expect.objectContaining({ is_private: true, usage_guide: "use.workGuide" }));
    expect(mockUpdateConfig).not.toHaveBeenCalled();
  });

  it("team: shared, saves the sample without the private-only guard, and ends with the link to invite members", async () => {
    mockRemember.mockResolvedValue({ status: "success" });
    mockRecall.mockResolvedValue({ results: [], related_tags: [] });
    render(<OnboardingCard />);
    await choose("use.team");
    create();
    fireEvent.click(await screen.findByRole("button", { name: "chat.later" }));
    expect(mockCreateContext).toHaveBeenCalledWith(expect.objectContaining({ is_private: false, usage_guide: "use.teamGuide" }));
    expect(await screen.findByText("memory.shared")).toBeInTheDocument();
    fireEvent.click(screen.getByText("memory.saveButton"));
    fireEvent.click(await screen.findByText("recall.searchButton"));
    expect(mockRemember.mock.calls[0][0]).not.toHaveProperty("private_workspace_id");
    expect(await screen.findByRole("link", { name: "invite.link" })).toHaveAttribute("href", "/workspace/members");
    expect(mockUpdateConfig).not.toHaveBeenCalled();
  });

  it("skipping creates the context as before, also after a choice", async () => {
    render(<OnboardingCard />);
    expect(await screen.findByRole("button", { name: "context.createButton" })).toBeDisabled();
    await choose("use.team");
    fireEvent.click(screen.getByText("use.skip"));
    expect(await screen.findByText("chat.title")).toBeInTheDocument();
    expect(mockCreateContext).toHaveBeenCalledWith({
      name: expect.any(String), display_name: "My First Context", is_private: true, expected_workspace_id: "ws-1",
    });
    expect(mockUpdateConfig).not.toHaveBeenCalled();
    expect(wizard()).toEqual({ step: "memory", contextId: "ctx-1", connect: true });
  });

  it("a plan without shared contexts says why and leaves the other uses", async () => {
    mockTiers = [
      { name: "pro", display_name: "S", shared_contexts: false, team_invitations: false },
      { name: "team", display_name: "L", shared_contexts: true, team_invitations: true },
    ];
    render(<OnboardingCard />);
    const team = await screen.findByRole("radio", { name: "use.team" });
    expect(team).toBeDisabled();
    const reason = team.getAttribute("aria-describedby")!.split(" ").map(id => document.getElementById(id)?.textContent);
    expect(reason).toEqual(["use.teamDescription", expect.stringMatching(/^use\.planFrom/)]);
    await choose("use.work");
    expect(screen.getByRole("button", { name: "context.createButton" })).toBeEnabled();
  });

  it("failed settings keep the context and say so; a reload applies them once", async () => {
    mockUpdateConfig.mockRejectedValueOnce(new Error("offline"));
    const first = render(<OnboardingCard />);
    await choose("use.personal");
    create();
    expect(await screen.findByText("use.created use.aboutYouNotApplied")).toBeInTheDocument();
    expect(screen.getByText("chat.title")).toBeInTheDocument();
    expect(wizard()).toMatchObject({ step: "memory", contextId: "ctx-1", use: "personal", apply: true });
    first.unmount();

    mockGetContexts.mockResolvedValue({ contexts: [created()] });
    render(<OnboardingCard />);
    await waitFor(() => expect(mockUpdateConfig).toHaveBeenCalledTimes(2));
    await waitFor(() => expect(wizard().apply).toBeUndefined());
    expect(screen.queryByText("use.created use.aboutYouNotApplied")).toBeNull();
    expect(mockCreateContext).toHaveBeenCalledTimes(1);
  });

  it("a reload before the create keeps the choice", async () => {
    const first = render(<OnboardingCard />);
    await choose("use.personal");
    fireEvent.click(screen.getByRole("switch", { name: "use.aboutYou" }));
    await waitFor(() => expect(wizard()).toMatchObject({ step: "context", use: "personal", aboutYouOff: true }));
    first.unmount();
    render(<OnboardingCard />);
    expect(await screen.findByRole("radio", { name: "use.personal" })).toBeChecked();
    expect(screen.getByRole("switch", { name: "use.aboutYou" })).toHaveAttribute("aria-checked", "false");
  });

  it("a reload during the create goes on with the created context and applies its settings", async () => {
    store({ step: "creating", name: "my-first-context-x", use: "personal", apply: true });
    mockGetContexts.mockResolvedValue({ contexts: [created({ name: "my-first-context-x" })] });
    render(<OnboardingCard />);
    expect(await screen.findByText("chat.title")).toBeInTheDocument();
    await waitFor(() => expect(mockUpdateConfig).toHaveBeenCalledWith("ctx-1", expect.objectContaining({ user_facts_lane: true, user_fact_mark: "off" })));
    await waitFor(() => expect(wizard()).toEqual({ step: "memory", contextId: "ctx-1", connect: true, use: "personal", dismissed: false }));
    expect(mockCreateContext).not.toHaveBeenCalled();
  });

  it("a reload during a create that cannot be found names the choice and creates nothing", async () => {
    store({ step: "creating", name: "my-first-context-x", use: "personal", apply: true });
    render(<OnboardingCard />);
    expect(await screen.findByText("recovery")).toBeInTheDocument();
    expect(screen.getByText("recoveryUse")).toBeInTheDocument();
    expect(screen.getByText("use.aboutYouNotApplied")).toBeInTheDocument();
    expect(mockCreateContext).not.toHaveBeenCalled();
  });

  it("resumes a team context, which is shared", async () => {
    store({ step: "memory", contextId: "ctx-1", use: "team" });
    mockGetContexts.mockResolvedValue({ contexts: [created({ is_private: false })] });
    render(<OnboardingCard />);
    expect(await screen.findByText("memory.shared")).toBeInTheDocument();
  });

  it("a refused create keeps the choice for another try", async () => {
    mockCreateContext.mockRejectedValueOnce(new ApiError({ status: 400, error: "VAL-001", message: "no", details: {} }));
    render(<OnboardingCard />);
    await choose("use.personal");
    create();
    expect(await screen.findByText("errors.createFailed")).toBeInTheDocument();
    expect(wizard()).toEqual({ step: "context", use: "personal" });
    expect(screen.getByRole("radio", { name: "use.personal" })).toBeChecked();
  });

  it("a reload during the sample save does not question the context or its settings", async () => {
    store({ step: "saving", contextId: "ctx-1", use: "personal" });
    mockGetContexts.mockResolvedValue({ contexts: [created()] });
    render(<OnboardingCard />);
    expect(await screen.findByText("recovery")).toBeInTheDocument();
    expect(screen.queryByText("recoveryUse")).toBeNull();
    expect(screen.queryByText("use.aboutYouNotApplied")).toBeNull();
  });

  it("a reload during the sample save still names settings that were never applied", async () => {
    store({ step: "saving", contextId: "ctx-1", use: "personal", apply: true });
    mockGetContexts.mockResolvedValue({ contexts: [created()] });
    render(<OnboardingCard />);
    expect(await screen.findByText("use.aboutYouNotApplied")).toBeInTheDocument();
    expect(screen.queryByText("recoveryUse")).toBeNull();
  });

  it("a practice context that is gone does not bring the choice back", async () => {
    store({ step: "memory", contextId: "gone", use: "personal" });
    render(<OnboardingCard />);
    expect(await screen.findByText("recovery")).toBeInTheDocument();
    expect(screen.queryByText("recoveryUse")).toBeNull();
    expect(screen.queryByText("use.aboutYouNotApplied")).toBeNull();
  });

  it("leaving the connection screen while the settings are sent goes on, not back", async () => {
    mockUpdateConfig.mockReturnValue(new Promise(() => {}));
    render(<OnboardingCard />);
    await choose("use.personal");
    create();
    fireEvent.click(await screen.findByRole("button", { name: "chat.next" }));
    expect(await screen.findByText("memory.title")).toBeInTheDocument();
    expect(screen.queryByText("context.title")).toBeNull();
    expect(screen.getByRole("button", { name: "dismiss" })).toBeDisabled();
  });

  it.each([
    ["plan", 403, "FEAT-001", { gate: "plan", feature: "shared_contexts", required_plan: "team", required_plan_display: "L" }, "plan.title"],
    ["quota", 429, "QUOTA-001", { gate: "quota", quota_type: "contexts", current: 3, limit: 3 }, "quota.title"],
  ])("a %s refusal of the create shows the gate notice", async (_label, status, error, details, title) => {
    mockCreateContext.mockRejectedValueOnce(new ApiError({ status, error, message: "no", details, gate: normalizeGate(status, error, details) }));
    render(<OnboardingCard />);
    await choose("use.team");
    create();
    expect(await screen.findByText(title)).toBeInTheDocument();
    expect(screen.queryByText("errors.createFailed")).toBeNull();
  });

  it.each([
    ["the lane is on already", { user_facts_lane: true, user_fact_mark: "auto" }],
    ["the mark was changed", { user_facts_lane: false, user_fact_mark: "off" }],
  ])("the repeat after a reload writes nothing when %s", async (_label, config) => {
    store({ step: "memory", contextId: "ctx-1", use: "personal", apply: true });
    mockGetContexts.mockResolvedValue({ contexts: [created()] });
    mockGetConfig.mockResolvedValue({ ...STORED_CONFIG, ...config });
    render(<OnboardingCard />);
    await waitFor(() => expect(wizard().apply).toBeUndefined());
    expect(mockUpdateConfig).not.toHaveBeenCalled();
  });

  it("goes on when another tab found the created context first", async () => {
    mockCreateContext.mockImplementation(async (body: { name: string }) => {
      store({ step: "memory", contextId: "ctx-1", connect: true, use: "work" });
      return created({ name: body.name });
    });
    render(<OnboardingCard />);
    await choose("use.work");
    create();
    expect(await screen.findByText("chat.title")).toBeInTheDocument();
    expect(screen.queryByText("recovery")).toBeNull();
  });

  it("shows no invite link where the plan has no invitations", async () => {
    mockTiers = [{ name: "pro", display_name: "L", shared_contexts: true, team_invitations: false }];
    store({ step: "recall", contextId: "ctx-1", use: "team" });
    mockGetContexts.mockResolvedValue({ contexts: [created({ is_private: false })] });
    mockRecall.mockResolvedValue({ results: [], related_tags: [] });
    render(<OnboardingCard />);
    fireEvent.click(await screen.findByText("recall.searchButton"));
    expect(await screen.findByText("done.title")).toBeInTheDocument();
    expect(screen.queryByRole("link", { name: "invite.link" })).toBeNull();
  });

  it("a stored team choice cannot be created on a plan without shared contexts", async () => {
    mockTiers = [{ name: "pro", display_name: "S", shared_contexts: false, team_invitations: false }];
    store({ step: "context", use: "team" });
    render(<OnboardingCard />);
    expect(await screen.findByRole("radio", { name: "use.team" })).toBeChecked();
    expect(screen.getByRole("button", { name: "context.createButton" })).toBeDisabled();
  });
});
