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
  reranker_model: "rerank-3",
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
import { ExternalRerankerIndicator } from "./ExternalRerankerNotice";

const config = (overrides: Record<string, unknown> = {}) => ({
  context_id: "ctx-1",
  semantic_weight: 0.6,
  bm25_weight: 0.4,
  fetch_factor: 3,
  use_rerank: false,
  reranker_provider: "voyage",
  reranker_model: "rerank-3",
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
    reranker_model: "rerank-3",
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
      reranker_model: "rerank-3",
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

  it("stands alone for a member without the settings", async () => {
    api.getConfig.mockResolvedValue(inUse);
    render(<ExternalRerankerIndicator contextId="ctx-1" />);
    expect(await screen.findByText(IN_USE)).toBeInTheDocument();
  });

  it("stays silent when the config cannot be read", async () => {
    api.getConfig.mockRejectedValue(new Error("403"));
    const { container } = render(
      <ExternalRerankerIndicator contextId="ctx-1" />,
    );
    await waitFor(() => expect(api.getConfig).toHaveBeenCalled());
    expect(container).toBeEmptyDOMElement();
  });
});
