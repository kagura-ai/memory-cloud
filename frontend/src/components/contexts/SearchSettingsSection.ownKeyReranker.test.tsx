/**
 * SearchSettingsSection — reranking with the workspace's own API key (#3393).
 *
 * The card works on a deployment without a reranker of its own, says what is
 * sent to the provider of a key, and names the external reranker in use. A
 * member who cannot read the key list learns the provider from the config.
 */

import { describe, it, expect, beforeEach, afterEach, vi } from "vitest";
import {
  render,
  screen,
  waitFor,
  cleanup,
  fireEvent,
  within,
} from "@testing-library/react";
import type { PlanTierFeature } from "@/lib/api/workspaces";

vi.mock("next-intl", () => ({
  useTranslations: () => {
    const t = ((k: string, values?: Record<string, unknown>) =>
      values
        ? `${k}(${Object.entries(values)
            .map(([name, v]) => `${name}=${String(v)}`)
            .join(",")})`
        : k) as ((k: string, values?: Record<string, unknown>) => string) & {
      rich: (
        k: string,
        values?: Record<string, (chunks: string) => unknown>,
      ) => unknown;
    };
    t.rich = (k, values) => (values?.link ? values.link(k) : k);
    return t;
  },
  useFormatter: () => ({
    list: (items: Iterable<string>) => Array.from(items).join(", "),
  }),
  useLocale: () => "en",
}));
vi.mock("@/hooks/use-toast", () => ({ useToast: () => ({ toast: vi.fn() }) }));
vi.mock("next/navigation", () => ({ useRouter: () => ({ push: vi.fn() }) }));

let role = "owner";
let plan = "basic";
vi.mock("@/contexts/WorkspaceContext", () => ({
  useWorkspace: () => ({
    currentWorkspace: { id: "ws-1", plan_name: plan, current_user_role: role },
    currentWorkspaceId: "ws-1",
  }),
}));

let features: Record<string, boolean> = {};
let defaults = {
  use_rerank: false,
  reranker_provider: "voyage",
  reranker_model: "rerank-3-lite",
};
vi.mock("@/hooks/useSystemFeatures", () => ({
  isSystemInfoUnavailable: () => false,
  useSystemFeatures: () => features,
  useSystemInfo: () => ({ features, search_defaults: defaults }),
}));
vi.mock("@/hooks/usePlanFeatures", () => ({
  usePlanTierMatrix: () =>
    [
      { name: "free", display_name: "S", reranking: false },
      { name: "basic", display_name: "M", reranking: true },
    ] as unknown as PlanTierFeature[],
}));

const api = vi.hoisted(() => ({
  getConfig: vi.fn(),
  update: vi.fn(),
  listKeys: vi.fn(),
  get: vi.fn(),
}));
vi.mock("@/lib/api/contexts", async (importOriginal) => ({
  ...((await importOriginal()) as Record<string, unknown>),
  getContextSearchConfig: (...a: unknown[]) => api.getConfig(...a),
  updateContextSearchConfig: (...a: unknown[]) => api.update(...a),
}));
vi.mock("@/lib/api/external-keys", () => ({
  listExternalAPIKeys: (...a: unknown[]) => api.listKeys(...a),
}));
vi.mock("@/lib/api/base", () => ({
  apiClient: { get: (...a: unknown[]) => api.get(...a) },
  ApiError: class ApiError extends Error {},
}));

import { SearchSettingsSection } from "./SearchSettingsSection";

const config = (overrides: Record<string, unknown> = {}) => ({
  context_id: "ctx-1",
  semantic_weight: 0.6,
  bm25_weight: 0.4,
  fetch_factor: 3,
  use_rerank: false,
  reranker_provider: "voyage",
  reranker_model: "rerank-3-lite",
  external_reranker_provider: null,
  reranker_key_provider: null,
  created_at: "2026-01-01T00:00:00Z",
  updated_at: "2026-01-01T00:00:00Z",
  ...overrides,
});
const key = (provider: string) => ({ provider, enabled: true });
const IN_USE = "externalRerankerInUse(provider=Voyage AI)";

beforeEach(() => {
  vi.clearAllMocks();
  role = "owner";
  plan = "basic";
  features = {
    byok: true,
    reranking: true,
    platform_reranker: false,
    reranker_keys: true,
  };
  defaults = {
    use_rerank: false,
    reranker_provider: "voyage",
    reranker_model: "rerank-3-lite",
  };
  api.getConfig.mockResolvedValue(config());
  api.listKeys.mockResolvedValue([]);
  api.get.mockResolvedValue({ services: {} });
});
afterEach(() => cleanup());

describe("without a reranker of the deployment (#3393)", () => {
  beforeEach(() => {
    features.reranking = false;
    defaults = {
      use_rerank: false,
      reranker_provider: "self_hosted",
      reranker_model: "served-model",
    };
    api.getConfig.mockResolvedValue(
      config({ use_rerank: true, reranker_provider: "self_hosted" }),
    );
  });

  it("shows the card and leads the owner to the key page", async () => {
    render(<SearchSettingsSection contextId="ctx-1" />);
    expect(await screen.findByText("rerankerConfig")).toBeInTheDocument();
    expect(screen.getByText("rerankerDataSent")).toBeInTheDocument();
    // The default cannot run here, so it is not presented as one.
    expect(screen.getByText("rerankerConfigDescPlain")).toBeInTheDocument();
    expect(
      (await screen.findAllByRole("link", { name: "configureRerankerKeys" }))[0],
    ).toHaveAttribute("href", "/workspace/integrations/external-keys");
  });

  it("lets the owner choose the provider of a stored key", async () => {
    api.listKeys.mockResolvedValue([key("voyage")]);
    api.getConfig.mockResolvedValue(
      config({
        use_rerank: true,
        reranker_provider: "self_hosted",
        reranker_key_provider: "voyage",
      }),
    );
    api.update.mockResolvedValue(config());
    render(<SearchSettingsSection contextId="ctx-1" />);
    expect(await screen.findByText("noPlatformReranker")).toBeInTheDocument();
    const provider = screen.getByLabelText("provider");
    expect(provider).not.toBeDisabled();
    fireEvent.keyDown(provider, { key: "Enter" });
    fireEvent.click(await screen.findByRole("option", { name: /Voyage AI/ }));
    fireEvent.click(await screen.findByRole("button", { name: "saveChanges" }));
    await waitFor(() => expect(api.update).toHaveBeenCalled());
    expect(api.update.mock.calls[0][1]).toMatchObject({
      use_rerank: true,
      reranker_provider: "voyage",
      reranker_model: "rerank-3-lite",
    });
  });

  it("does not offer the backend of the embeddings as a reranker", async () => {
    api.get.mockResolvedValue({ services: { self_hosted: { status: "ok" } } });
    api.listKeys.mockResolvedValue([key("voyage")]);
    render(<SearchSettingsSection contextId="ctx-1" />);
    expect(await screen.findByText("noPlatformReranker")).toBeInTheDocument();
    fireEvent.keyDown(screen.getByLabelText("provider"), { key: "Enter" });
    expect(
      await screen.findByRole("option", { name: /selfHostedLocal/ }),
    ).toHaveAttribute("aria-disabled", "true");
  });

  describe("a context that stores its provider, no key stored", () => {
    const editFetchFactor = () =>
      fireEvent.change(screen.getByLabelText("fetchFactorLabel"), {
        target: { value: "4" },
      });
    const save = () =>
      within(screen.getByTestId("search-settings-save-bar")).findByRole(
        "button",
        { name: "saveChanges" },
      );

    beforeEach(() => {
      api.get.mockResolvedValue({
        services: { self_hosted: { status: "ok" } },
      });
      api.update.mockResolvedValue(config());
    });

    it("keeps its other settings editable", async () => {
      render(<SearchSettingsSection contextId="ctx-1" />);
      expect(await screen.findByText("noRerankerKeys")).toBeInTheDocument();
      editFetchFactor();
      expect(await save()).toBeEnabled();
      expect(screen.queryByText("providerUnavailableCannotSave")).toBeNull();
      fireEvent.click(await save());
      await waitFor(() => expect(api.update).toHaveBeenCalled());
      expect(api.update.mock.calls[0][1]).toMatchObject({
        fetch_factor: 4,
        use_rerank: true,
        reranker_provider: "self_hosted",
      });
    });

    it("lets the owner turn reranking off, and back on before saving", async () => {
      render(<SearchSettingsSection contextId="ctx-1" />);
      expect(await screen.findByText("noRerankerKeys")).toBeInTheDocument();
      const toggle = screen.getByRole("switch", { name: "enableReranking" });
      expect(toggle).toBeEnabled();
      expect(toggle.closest(".pointer-events-none")).toBeNull();
      // Nothing to choose without a key.
      expect(screen.getByLabelText("provider")).toBeDisabled();
      expect(screen.getByLabelText("model")).toBeDisabled();
      fireEvent.click(toggle);
      expect(toggle).not.toBeChecked();
      expect(toggle).toBeEnabled();
      fireEvent.click(toggle);
      expect(toggle).toBeChecked();
      fireEvent.click(toggle);
      fireEvent.click(await save());
      await waitFor(() => expect(api.update).toHaveBeenCalled());
      expect(api.update.mock.calls[0][1]).toMatchObject({ use_rerank: false });
    });

    it("cannot be turned on again once it is stored off", async () => {
      api.getConfig.mockResolvedValue(
        config({ use_rerank: false, reranker_provider: "self_hosted" }),
      );
      render(<SearchSettingsSection contextId="ctx-1" />);
      expect(await screen.findByText("noRerankerKeys")).toBeInTheDocument();
      expect(
        screen.getByRole("switch", { name: "enableReranking" }),
      ).toBeDisabled();
    });

    it("does not save another model for the missing reranker", async () => {
      api.listKeys.mockResolvedValue([key("voyage")]);
      render(<SearchSettingsSection contextId="ctx-1" />);
      expect(await screen.findByText("noPlatformReranker")).toBeInTheDocument();
      const model = screen.getByLabelText("model");
      await waitFor(() => expect(model).toBeEnabled());
      fireEvent.keyDown(model, { key: "Enter" });
      fireEvent.click((await screen.findAllByRole("option"))[0]);
      expect(
        await screen.findByText("providerUnavailableCannotSave"),
      ).toBeInTheDocument();
      expect(await save()).toBeDisabled();
    });

    it("still waits for a configured reranker that cannot be reached", async () => {
      features.platform_reranker = true;
      features.reranking = true;
      api.get.mockResolvedValue({ services: {} });
      render(<SearchSettingsSection contextId="ctx-1" />);
      expect(await screen.findByText("noRerankerKeys")).toBeInTheDocument();
      editFetchFactor();
      expect(await save()).toBeDisabled();
    });
  });

  it("stays hidden where keys are not accepted either", async () => {
    features.reranker_keys = false;
    render(<SearchSettingsSection contextId="ctx-1" />);
    expect(await screen.findByText("embeddingConfig")).toBeInTheDocument();
    expect(screen.queryByText("rerankerConfig")).toBeNull();
    expect(api.listKeys).not.toHaveBeenCalled();
  });
});

describe("the wording of the card (#3393)", () => {
  it("does not present the feature as key-only where the deployment reranks", async () => {
    features.platform_reranker = true;
    render(<SearchSettingsSection contextId="ctx-1" />);
    expect(
      await screen.findByText("rerankerConfigPlatform"),
    ).toBeInTheDocument();
    expect(screen.queryByText("rerankerConfig")).toBeNull();
    expect(screen.getByText("rerankerDataSent")).toBeInTheDocument();
  });

  it("names the own key in the plan notice", async () => {
    plan = "free";
    render(<SearchSettingsSection contextId="ctx-1" />);
    expect(
      await screen.findByText(/^plan\.title\(.*feature=rerankingOwnKeyNoun/),
    ).toBeInTheDocument();
  });

  it("offers no way to add a key where reranker keys are not accepted", async () => {
    features.reranker_keys = false;
    render(<SearchSettingsSection contextId="ctx-1" />);
    expect(await screen.findByText("noRerankerKeys")).toBeInTheDocument();
    expect(
      screen.queryByRole("link", { name: "configureRerankerKeys" }),
    ).toBeNull();
    expect(api.listKeys).not.toHaveBeenCalled();
  });
});

describe("the external reranker in use (#3393)", () => {
  const inUse = config({
    use_rerank: true,
    external_reranker_provider: "voyage",
    reranker_key_provider: "voyage",
  });

  it("names the provider to a member who cannot read the keys", async () => {
    role = "admin";
    api.listKeys.mockRejectedValue(new Error("403"));
    api.getConfig.mockResolvedValue(inUse);
    render(<SearchSettingsSection contextId="ctx-1" />);
    expect(await screen.findByText(IN_USE)).toBeInTheDocument();
    expect(
      screen.getByText("externalRerankerInUseDesc(provider=Voyage AI)"),
    ).toBeInTheDocument();
    // The stored key makes its provider selectable, without the key list.
    fireEvent.keyDown(screen.getByLabelText("provider"), { key: "Enter" });
    expect(
      await screen.findByRole("option", { name: /Voyage AI/ }),
    ).not.toHaveAttribute("aria-disabled", "true");
  });

  it("says nothing when no external reranker is in use", async () => {
    api.getConfig.mockResolvedValue(config({ reranker_key_provider: "voyage" }));
    render(<SearchSettingsSection contextId="ctx-1" />);
    expect(await screen.findByText("rerankerConfig")).toBeInTheDocument();
    expect(screen.queryByText(/^externalRerankerInUse/)).toBeNull();
  });

  it("is shown although the card is hidden on this deployment", async () => {
    features = { byok: false, reranking: false, reranker_keys: false };
    api.getConfig.mockResolvedValue(inUse);
    render(<SearchSettingsSection contextId="ctx-1" />);
    expect(await screen.findByText(IN_USE)).toBeInTheDocument();
    expect(screen.queryByText("rerankerConfig")).toBeNull();
  });
});
