/**
 * External API keys page — ENABLE_BYOK gate (#1167).
 *
 * The backend byok feature flag gates provisioning only: skeleton while flags
 * load, and with the flag off the page stays a management console for keys
 * stored earlier (list / disable / delete) with a provisioning-disabled notice
 * in place of the Add / Edit affordances. The key list fetches regardless of
 * the flag — the list route answers with BYOK off.
 *
 * #1613: the "Required" badge follows the API's `is_protected`, not the
 * provider — an OpenAI key nothing reads keeps its delete and disable controls.
 */

import { describe, it, expect, beforeEach, afterEach, vi } from "vitest";
import { render, screen, waitFor, cleanup, fireEvent, within } from "@testing-library/react";

vi.mock("next-intl", () => ({
  useTranslations: (_ns?: string) => (k: string) => k,
  useFormatter: () => ({
    list: (items: Iterable<string>) => Array.from(items).join(", "),
  }),
}));

const mockPush = vi.fn();
vi.mock("next/navigation", () => ({
  useRouter: () => ({ push: mockPush }),
}));

const mockToast = vi.fn();
vi.mock("@/hooks/use-toast", () => ({
  useToast: () => ({ toast: mockToast }),
}));

vi.mock("@/contexts/MemoryContextContext", () => ({
  useMemoryContext: () => ({ contextId: null }),
}));

const mockUseWorkspace = vi.fn();
vi.mock("@/contexts/WorkspaceContext", () => ({
  useWorkspace: () => mockUseWorkspace(),
}));

let mockFeatures: Record<string, boolean> | null = { byok: true };
vi.mock("@/hooks/useSystemFeatures", () => ({
  useSystemFeatures: () => mockFeatures,
}));

// The embedding-status probe is not under test; keep it off the network.
vi.mock("@/lib/api/workspaces", () => ({
  checkOpenAIKeyStatus: vi.fn().mockResolvedValue({}),
}));

// The keys the list route answers with, and the kinds it accepts (#3393;
// undefined: an older backend that does not send them).
const mockListKeys = vi.fn();
let mockAcceptedKinds: string[] | undefined;
const writes = vi.hoisted(() => ({
  create: vi.fn(),
  update: vi.fn(),
  remove: vi.fn(),
  toggle: vi.fn(),
}));
vi.mock("@/lib/api/external-keys", () => ({
  listExternalAPIKeys: (...a: unknown[]) => mockListKeys(...a),
  getExternalKeyList: async () => {
    const keys = await mockListKeys();
    return {
      keys,
      total: keys.length,
      accepted_key_kinds: mockAcceptedKinds,
    };
  },
  createExternalAPIKey: (...a: unknown[]) => writes.create(...a),
  updateExternalAPIKey: (...a: unknown[]) => writes.update(...a),
  deleteExternalAPIKey: (...a: unknown[]) => writes.remove(...a),
  toggleExternalAPIKey: (...a: unknown[]) => writes.toggle(...a),
}));

import ExternalKeysPage from "./page";
import { ApiError } from "@/lib/api/base";
import { RERANKER_NOTICE_VERSIONS } from "@/lib/rerankerKeys";
import { useExternalKeysEntry } from "@/hooks/useExternalKeysEntry";

/** The Integrations menus' entry, driven by the same hook they use. */
function MenuEntry() {
  return useExternalKeysEntry() ? <a href="/workspace/integrations/external-keys">menu-entry</a> : null;
}

beforeEach(() => {
  vi.clearAllMocks();
  mockFeatures = { byok: true };
  mockAcceptedKinds = undefined;
  mockUseWorkspace.mockReturnValue({
    currentWorkspace: { id: "ws-1", current_user_role: "owner" },
    currentWorkspaceId: "ws-1",
  });
  mockListKeys.mockResolvedValue([]);
});

afterEach(() => cleanup());

describe("ExternalKeysPage BYOK gate (#1167)", () => {
  it("fetches and renders the page when byok is enabled", async () => {
    render(<ExternalKeysPage />);
    await waitFor(() => expect(mockListKeys).toHaveBeenCalled());
    expect(screen.queryByText("provisioningDisabled")).toBeNull();
    expect(screen.queryByRole("button", { name: "refresh" })).toBeNull();
    const addButton = await screen.findByRole("button", { name: "addApiKey" });
    expect(screen.getAllByRole("button", { name: "addApiKey" })).toHaveLength(1);
    expect(addButton).toHaveClass("bg-primary");
    expect(screen.getByText("noKeysYet").compareDocumentPosition(addButton) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    expect(screen.getByRole("heading", { level: 1 }).compareDocumentPosition(addButton) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
  });

  it("answers as a feature that is off when byok is off and no key is stored (#2968)", async () => {
    mockFeatures = { byok: false };
    render(<ExternalKeysPage />);
    expect(await screen.findByText("currentlyUnavailable")).toBeInTheDocument();
    expect(screen.getByText("about.externalKeys")).toBeInTheDocument();
    expect(mockListKeys).toHaveBeenCalledTimes(1);
    // Nothing to manage and nothing to provision: no console at all.
    expect(screen.queryByText("provisioningDisabled")).toBeNull();
    expect(screen.queryByText("noKeysYet")).toBeNull();
    expect(screen.queryByRole("table")).toBeNull();
    expect(screen.queryByRole("button", { name: "addApiKey" })).toBeNull();
    expect(screen.queryByRole("switch")).toBeNull();
    for (const write of Object.values(writes)) expect(write).not.toHaveBeenCalled();
    // The EmptyState primitive carries the notice (frontend rules).
    expect(screen.getByRole("heading", { level: 3, name: "currentlyUnavailable" })).toBeInTheDocument();
  });

  it.each([{ byok: true }, { byok: false }])(
    "shows a failed list load as a page banner, without a toast (%j)",
    async (features) => {
      mockFeatures = features;
      mockListKeys.mockRejectedValue(new Error("down"));
      render(<ExternalKeysPage />);
      expect(await screen.findByText("errorLoadKeys")).toBeInTheDocument();
      expect(mockToast).not.toHaveBeenCalled();
      // A failed read is not "the feature is off".
      expect(screen.queryByText("currentlyUnavailable")).toBeNull();
    },
  );

  it("shows a loading skeleton (no notice) while feature flags load", () => {
    // v0.42 review #32: the key list (GET) is byok-independent, so it may fetch
    // during the flag-loading window; while systemFeatures is null the page
    // renders the skeleton and no provisioning notice.
    mockFeatures = null;
    render(<ExternalKeysPage />);
    expect(screen.queryByText("provisioningDisabled")).toBeNull();
  });
});

describe("ExternalKeysPage protection (#1613)", () => {
  const storedKey = (overrides: Record<string, unknown> = {}) => ({
    key_name: "OPENAI_API_KEY",
    provider: "openai",
    masked_value: "sk-...abcd",
    enabled: true,
    is_protected: false,
    created_at: "2026-01-01T00:00:00Z",
    updated_at: "2026-01-01T00:00:00Z",
    updated_by: null,
    ...overrides,
  });

  it("places the single add control before a populated key table", async () => {
    mockListKeys.mockResolvedValue([storedKey()]);
    render(<ExternalKeysPage />);
    const table = await screen.findByRole("table");
    const add = screen.getByRole("button", { name: "addApiKey" });
    expect(screen.getAllByRole("button", { name: "addApiKey" })).toHaveLength(1);
    expect(add.compareDocumentPosition(table) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    expect(screen.queryByText("noKeysYet")).toBeNull();
  });

  it("shows the Required badge and locks the controls only when is_protected", async () => {
    mockListKeys.mockResolvedValue([storedKey({ is_protected: true })]);
    render(<ExternalKeysPage />);

    expect(await screen.findByText("required")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "deleteApiKey" })).toBeNull();
    expect(screen.getByRole("switch")).toBeDisabled();
  });

  it("offers delete and disable for an OpenAI key that is not protected", async () => {
    mockListKeys.mockResolvedValue([storedKey()]);
    render(<ExternalKeysPage />);

    expect(
      await screen.findByRole("button", { name: "deleteApiKey" }),
    ).toBeInTheDocument();
    expect(screen.queryByText("required")).toBeNull();
    expect(screen.getByRole("switch")).not.toBeDisabled();
  });

  it("does not decide from the provider: a protected flag on any key is honoured", async () => {
    mockListKeys.mockResolvedValue([
      storedKey({
        key_name: "COHERE_API_KEY",
        provider: "cohere",
        is_protected: true,
      }),
    ]);
    render(<ExternalKeysPage />);

    expect(await screen.findByText("required")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "deleteApiKey" })).toBeNull();
  });

  it("shows the Edit control for every key when byok is on", async () => {
    mockListKeys.mockResolvedValue([storedKey(), storedKey({ key_name: "COHERE_API_KEY", provider: "cohere", enabled: false })]);
    render(<ExternalKeysPage />);
    await screen.findByRole("table");
    expect(screen.getAllByRole("button", { name: "updateApiKey" })).toHaveLength(2);
    expect(screen.getAllByRole("switch").every((s) => !s.hasAttribute("disabled"))).toBe(true);
    expect(screen.queryByText("currentlyUnavailable")).toBeNull();
  });

  it("keeps the delete control when byok is off (nothing is protected then)", async () => {
    mockFeatures = { byok: false };
    mockListKeys.mockResolvedValue([storedKey()]);
    render(<ExternalKeysPage />);

    expect(
      await screen.findByRole("button", { name: "deleteApiKey" }),
    ).toBeInTheDocument();
    expect(screen.queryByText("required")).toBeNull();
    expect(screen.getByText("provisioningDisabled")).toBeInTheDocument();
  });

  it("lets a protected key that is currently disabled be re-enabled", async () => {
    mockListKeys.mockResolvedValue([
      storedKey({ is_protected: true, enabled: false }),
    ]);
    render(<ExternalKeysPage />);

    expect(await screen.findByText("required")).toBeInTheDocument();
    expect(screen.getByRole("switch")).not.toBeDisabled();
  });
});

describe("ExternalKeysPage with BYOK off and stored keys (#2968)", () => {
  const stored = (overrides: Record<string, unknown> = {}) => ({
    key_name: "OPENAI_API_KEY",
    provider: "openai",
    masked_value: "sk-...abcd",
    enabled: true,
    is_protected: false,
    created_at: "2026-01-01T00:00:00Z",
    updated_at: "2026-01-01T00:00:00Z",
    updated_by: null,
    ...overrides,
  });

  beforeEach(() => {
    mockFeatures = { byok: false };
  });

  it("is a delete-only list: no add, no edit, no enable", async () => {
    mockListKeys.mockResolvedValue([
      stored(),
      stored({ key_name: "VOYAGE_API_KEY", provider: "voyage", enabled: false }),
    ]);
    render(<ExternalKeysPage />);
    const table = await screen.findByRole("table");
    expect(screen.getByText("provisioningDisabled")).toBeInTheDocument();
    expect(screen.queryByText("currentlyUnavailable")).toBeNull();
    expect(screen.queryByRole("button", { name: "addApiKey" })).toBeNull();
    expect(screen.queryByRole("button", { name: "updateApiKey" })).toBeNull();
    expect(within(table).getAllByRole("button", { name: "deleteApiKey" })).toHaveLength(2);
    const [openaiRow, voyageRow] = within(table).getAllByRole("row").slice(1);
    // Disabling an enabled key stays possible (the toggle route answers with
    // BYOK off); a disabled key cannot be turned back on.
    expect(within(openaiRow).getByRole("switch")).not.toBeDisabled();
    expect(within(voyageRow).getByRole("switch")).toBeDisabled();
    fireEvent.click(within(voyageRow).getByRole("switch"));
    expect(writes.toggle).not.toHaveBeenCalled();
  });

  it("disables an enabled key", async () => {
    mockListKeys.mockResolvedValue([stored()]);
    writes.toggle.mockResolvedValue({});
    render(<ExternalKeysPage />);
    fireEvent.click(await screen.findByRole("switch"));
    await waitFor(() => expect(writes.toggle).toHaveBeenCalledWith("OPENAI_API_KEY", false));
  });

  it("deletes a stored key, then answers as a feature that is off", async () => {
    mockListKeys.mockResolvedValueOnce([stored()]).mockResolvedValue([]);
    writes.remove.mockResolvedValue(undefined);
    render(<ExternalKeysPage />);
    fireEvent.click(await screen.findByRole("button", { name: "deleteApiKey" }));
    const dialog = await screen.findByRole("dialog");
    fireEvent.click(within(dialog).getByRole("button", { name: "delete" }));
    await waitFor(() => expect(writes.remove).toHaveBeenCalledWith("OPENAI_API_KEY"));
    expect(await screen.findByText("currentlyUnavailable")).toBeInTheDocument();
    expect(writes.create).not.toHaveBeenCalled();
    expect(writes.update).not.toHaveBeenCalled();
  });
});

describe("ExternalKeysPage delete-only list keeps working (#2968 review)", () => {
  const stored = (overrides: Record<string, unknown> = {}) => ({
    key_name: "OPENAI_API_KEY",
    provider: "openai",
    masked_value: "sk-...abcd",
    enabled: true,
    is_protected: false,
    created_at: "2026-01-01T00:00:00Z",
    updated_at: "2026-01-01T00:00:00Z",
    updated_by: null,
    ...overrides,
  });

  let rows: ReturnType<typeof stored>[] = [];

  beforeEach(() => {
    mockFeatures = { byok: false };
    rows = [];
    mockListKeys.mockImplementation(async () => rows.map((row) => ({ ...row })));
    writes.remove.mockImplementation(async (name: string) => {
      rows = rows.filter((row) => row.key_name !== name);
    });
  });

  async function deleteRow(name: string) {
    const row = (await screen.findByText(name)).closest("tr");
    if (!row) throw new Error(`no row for ${name}`);
    fireEvent.click(within(row).getByRole("button", { name: "deleteApiKey" }));
    const dialog = await screen.findByRole("dialog");
    fireEvent.click(within(dialog).getByRole("button", { name: "delete" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
  }

  it("deletes two stored keys one after the other", async () => {
    rows = [stored(), stored({ key_name: "VOYAGE_API_KEY", provider: "voyage" })];
    render(<ExternalKeysPage />);
    await deleteRow("OPENAI_API_KEY");
    await waitFor(() => expect(screen.queryByText("OPENAI_API_KEY")).toBeNull());
    await deleteRow("VOYAGE_API_KEY");
    expect(writes.remove).toHaveBeenCalledTimes(2);
    expect(writes.remove).toHaveBeenNthCalledWith(2, "VOYAGE_API_KEY");
    expect(await screen.findByText("currentlyUnavailable")).toBeInTheDocument();
  });

  it("lets a disabled protected key be enabled again (#1613), and no other", async () => {
    rows = [
      stored({ is_protected: true, enabled: false }),
      stored({ key_name: "VOYAGE_API_KEY", provider: "voyage", enabled: false }),
    ];
    writes.toggle.mockResolvedValue({});
    render(<ExternalKeysPage />);
    const table = await screen.findByRole("table");
    const [protectedRow, otherRow] = within(table).getAllByRole("row").slice(1);
    expect(within(otherRow).getByRole("switch")).toBeDisabled();
    const protectedSwitch = within(protectedRow).getByRole("switch");
    expect(protectedSwitch).not.toBeDisabled();
    fireEvent.click(protectedSwitch);
    await waitFor(() => expect(writes.toggle).toHaveBeenCalledWith("OPENAI_API_KEY", true));
    expect(writes.toggle).toHaveBeenCalledTimes(1);
  });

  it("drops the Integrations menu entry once the last key is deleted", async () => {
    mockUseWorkspace.mockReturnValue({
      currentWorkspace: { id: "ws-presence", current_user_role: "owner" },
      currentWorkspaceId: "ws-presence",
    });
    rows = [stored()];
    render(
      <>
        <MenuEntry />
        <ExternalKeysPage />
      </>,
    );
    expect(await screen.findByText("menu-entry")).toBeInTheDocument();
    await deleteRow("OPENAI_API_KEY");
    expect(await screen.findByText("currentlyUnavailable")).toBeInTheDocument();
    await waitFor(() => expect(screen.queryByText("menu-entry")).toBeNull());
  });
});

describe("ExternalKeysPage reranker key notice (#3393)", () => {
  const stored = (overrides: Record<string, unknown> = {}) => ({
    key_name: "VOYAGE_API_KEY",
    provider: "voyage",
    masked_value: "pa-...abcd",
    enabled: true,
    is_protected: false,
    created_at: "2026-01-01T00:00:00Z",
    updated_at: "2026-01-01T00:00:00Z",
    updated_by: null,
    ...overrides,
  });
  const refusal = (error: string, details: Record<string, unknown>) =>
    new ApiError({ error, message: "server text", status: 422, details });

  /** Open the create dialog for a provider through the Add menu. */
  async function openCreate(provider: string) {
    const add = await screen.findByRole("button", { name: "addApiKey" });
    fireEvent.keyDown(add, { key: "Enter" });
    fireEvent.click(await screen.findByText(`providers.${provider}`));
    return await screen.findByRole("dialog");
  }

  it.each(["voyage", "cohere"] as const)(
    "stores a %s key only after its notice is confirmed, and sends its version",
    async (provider) => {
      writes.create.mockResolvedValue({});
      render(<ExternalKeysPage />);
      const dialog = await openCreate(provider);
      expect(
        within(dialog).getByText(`rerankerNotice.${provider}`),
      ).toBeInTheDocument();
      fireEvent.change(within(dialog).getByLabelText("apiKeyValue"), {
        target: { value: "secret" },
      });
      const create = within(dialog).getByRole("button", { name: "create" });
      expect(create).toBeDisabled();
      const box = within(dialog).getByRole("checkbox", {
        name: "rerankerNotice.acknowledge",
      });
      expect(box).not.toBeChecked();
      fireEvent.click(box);
      expect(create).not.toBeDisabled();
      fireEvent.click(create);
      await waitFor(() =>
        expect(writes.create).toHaveBeenCalledWith({
          key_name: `${provider.toUpperCase()}_API_KEY`,
          provider,
          value: "secret",
          acknowledged_notice_version: RERANKER_NOTICE_VERSIONS[provider],
        }),
      );
    },
  );

  it("asks nothing for a key of another kind", async () => {
    writes.create.mockResolvedValue({});
    render(<ExternalKeysPage />);
    const dialog = await openCreate("anthropic");
    expect(within(dialog).queryByRole("checkbox")).toBeNull();
    fireEvent.click(within(dialog).getByRole("button", { name: "create" }));
    await waitFor(() => expect(writes.create).toHaveBeenCalled());
    expect(writes.create.mock.calls[0][0]).not.toHaveProperty(
      "acknowledged_notice_version",
    );
  });

  it("does not carry a confirmation over to the next dialog", async () => {
    render(<ExternalKeysPage />);
    const first = await openCreate("voyage");
    fireEvent.click(within(first).getByRole("checkbox"));
    fireEvent.click(within(first).getByRole("button", { name: "cancel" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    const second = await openCreate("cohere");
    expect(within(second).getByRole("checkbox")).not.toBeChecked();
  });

  it("asks at the next edit of a stored key", async () => {
    mockListKeys.mockResolvedValue([stored()]);
    writes.update.mockResolvedValue({});
    render(<ExternalKeysPage />);
    fireEvent.click(await screen.findByRole("button", { name: "updateApiKey" }));
    const dialog = await screen.findByRole("dialog");
    fireEvent.change(within(dialog).getByLabelText("newApiKeyValue"), {
      target: { value: "new" },
    });
    const update = within(dialog).getByRole("button", { name: "update" });
    expect(update).toBeDisabled();
    fireEvent.click(within(dialog).getByRole("checkbox"));
    fireEvent.click(update);
    await waitFor(() =>
      expect(writes.update).toHaveBeenCalledWith(
        "VOYAGE_API_KEY",
        "new",
        RERANKER_NOTICE_VERSIONS.voyage,
      ),
    );
  });

  it("asks before enabling, and not before disabling", async () => {
    mockListKeys.mockResolvedValue([stored({ enabled: false })]);
    writes.toggle.mockResolvedValue({});
    render(<ExternalKeysPage />);
    fireEvent.click(await screen.findByRole("switch"));
    const dialog = await screen.findByRole("dialog");
    expect(writes.toggle).not.toHaveBeenCalled();
    const enable = within(dialog).getByRole("button", { name: "enableKey" });
    expect(enable).toBeDisabled();
    fireEvent.click(within(dialog).getByRole("checkbox"));
    fireEvent.click(enable);
    await waitFor(() =>
      expect(writes.toggle).toHaveBeenCalledWith(
        "VOYAGE_API_KEY",
        true,
        RERANKER_NOTICE_VERSIONS.voyage,
      ),
    );
    cleanup();

    writes.toggle.mockClear();
    mockListKeys.mockResolvedValue([stored()]);
    render(<ExternalKeysPage />);
    fireEvent.click(await screen.findByRole("switch"));
    await waitFor(() =>
      expect(writes.toggle).toHaveBeenCalledWith("VOYAGE_API_KEY", false),
    );
    expect(screen.queryByRole("dialog")).toBeNull();
  });

  it.each([
    ["BYOK-001", { provider: "voyage" }, "kindNotAccepted"],
    ["BYOK-002", { reason: "missing" }, "noticeMissing"],
    ["BYOK-002", { reason: "outdated" }, "noticeOutdated"],
  ])("explains a %s refusal %j inside the dialog", async (code, details, text) => {
    writes.create.mockRejectedValue(refusal(code, details));
    render(<ExternalKeysPage />);
    const dialog = await openCreate("voyage");
    fireEvent.click(within(dialog).getByRole("checkbox"));
    fireEvent.click(within(dialog).getByRole("button", { name: "create" }));
    expect(await within(dialog).findByText(text)).toBeInTheDocument();
    expect(within(dialog).queryByText("server text")).toBeNull();
    expect(mockToast).not.toHaveBeenCalled();
    // What the server refused is confirmed again, not resent.
    expect(within(dialog).getByRole("checkbox")).not.toBeChecked();
  });

  it("shows the server's message when another reranker key is enabled", async () => {
    mockListKeys.mockResolvedValue([stored({ enabled: false })]);
    writes.toggle.mockRejectedValue(
      refusal("HTTP-409", {
        detail: { error: "reranker_provider_conflict", message: "only one" },
      }),
    );
    render(<ExternalKeysPage />);
    fireEvent.click(await screen.findByRole("switch"));
    const dialog = await screen.findByRole("dialog");
    fireEvent.click(within(dialog).getByRole("checkbox"));
    fireEvent.click(within(dialog).getByRole("button", { name: "enableKey" }));
    expect(await within(dialog).findByText("only one")).toBeInTheDocument();
  });

  it.each(["admin", "member", "viewer"])(
    "shows no form and no key to a workspace %s",
    async (role) => {
      mockUseWorkspace.mockReturnValue({
        currentWorkspace: { id: "ws-1", current_user_role: role },
        currentWorkspaceId: "ws-1",
      });
      mockListKeys.mockResolvedValue([stored()]);
      render(<ExternalKeysPage />);
      await waitFor(() =>
        expect(mockPush).toHaveBeenCalledWith("/workspace/dashboard"),
      );
      expect(mockListKeys).not.toHaveBeenCalled();
      expect(screen.queryByRole("button", { name: "addApiKey" })).toBeNull();
      expect(screen.queryByRole("switch")).toBeNull();
      expect(screen.queryByText("pa-...abcd")).toBeNull();
    },
  );
});

describe("ExternalKeysPage accepted key kinds (#3393)", () => {
  const stored = (overrides: Record<string, unknown> = {}) => ({
    key_name: "OPENAI_API_KEY",
    provider: "openai",
    masked_value: "sk-...abcd",
    enabled: false,
    is_protected: false,
    created_at: "2026-01-01T00:00:00Z",
    updated_at: "2026-01-01T00:00:00Z",
    updated_by: null,
    ...overrides,
  });

  it("offers only the providers the deployment accepts", async () => {
    mockAcceptedKinds = ["reranker"];
    render(<ExternalKeysPage />);
    expect(await screen.findByText("limitedKinds")).toBeInTheDocument();
    fireEvent.keyDown(screen.getByRole("button", { name: "addApiKey" }), {
      key: "Enter",
    });
    expect(await screen.findByText("providers.voyage")).toBeInTheDocument();
    expect(screen.getByText("providers.cohere")).toBeInTheDocument();
    for (const p of ["openai", "anthropic", "gemini", "self_hosted", "ollamaCloud"])
      expect(screen.queryByText(`providers.${p}`)).toBeNull();
  });

  it("lets a stored key of another kind be deleted, not enabled or edited", async () => {
    mockAcceptedKinds = ["reranker"];
    mockListKeys.mockResolvedValue([stored()]);
    render(<ExternalKeysPage />);
    expect(await screen.findByRole("switch")).toBeDisabled();
    expect(screen.queryByRole("button", { name: "updateApiKey" })).toBeNull();
    expect(
      screen.getByRole("button", { name: "deleteApiKey" }),
    ).toBeInTheDocument();
  });

  it.each([undefined, ["llm", "embedding", "reranker"]])(
    "restricts nothing for %j",
    async (kinds) => {
      mockAcceptedKinds = kinds;
      mockListKeys.mockResolvedValue([stored()]);
      render(<ExternalKeysPage />);
      expect(await screen.findByRole("switch")).not.toBeDisabled();
      expect(screen.queryByText("limitedKinds")).toBeNull();
    },
  );
});
