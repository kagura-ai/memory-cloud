/**
 * SearchSettingsSection — no recall LLM selector card (#3077).
 *
 * The server no longer runs the selector and the card left the page. A
 * config that still carries the stored flag (every server of #3077 sends it)
 * renders no switch, and a save of another field never sends the flag.
 *
 * Under the echo translator a message renders as `key(a=1,b=2)`.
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
  useTranslations: (_ns?: string) => {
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

const mockToast = vi.fn();
vi.mock("@/hooks/use-toast", () => ({
  useToast: () => ({ toast: mockToast }),
}));

vi.mock("next/navigation", () => ({
  useRouter: () => ({ push: vi.fn() }),
}));

let mockPlan = "basic";
vi.mock("@/contexts/WorkspaceContext", () => ({
  useWorkspace: () => ({
    currentWorkspace: { id: "ws-1", plan_name: mockPlan },
  }),
}));

let mockInfo: { features: Record<string, boolean> } | null = {
  features: { byok: false },
};
vi.mock("@/hooks/useSystemFeatures", () => ({
  useSystemFeatures: () => mockInfo?.features ?? null,
  useSystemInfo: () => mockInfo,
}));

const TIERS = [
  { name: "free", display_name: "S", reranking: false },
  { name: "basic", display_name: "M", reranking: true },
] as unknown as PlanTierFeature[];
vi.mock("@/hooks/usePlanFeatures", () => ({
  usePlanTierMatrix: () => TIERS,
}));

const mockGetConfig = vi.fn();
const mockUpdateConfig = vi.fn();
vi.mock("@/lib/api/contexts", async (importOriginal) => {
  const actual = (await importOriginal()) as Record<string, unknown>;
  return {
    ...actual,
    getContextSearchConfig: (...a: unknown[]) => mockGetConfig(...a),
    updateContextSearchConfig: (...a: unknown[]) => mockUpdateConfig(...a),
  };
});

vi.mock("@/lib/api/external-keys", () => ({
  listExternalAPIKeys: vi.fn().mockResolvedValue([]),
}));

vi.mock("@/lib/api/base", () => ({
  apiClient: { get: vi.fn().mockResolvedValue({ services: {} }) },
  ApiError: class ApiError extends Error {},
}));

import { SearchSettingsSection } from "./SearchSettingsSection";

const BASE = {
  context_id: "ctx-1",
  semantic_weight: 0.6,
  bm25_weight: 0.4,
  fetch_factor: 3,
  use_rerank: false,
  reranker_provider: "voyage",
  reranker_model: "rerank-2",
  created_at: "2026-01-01T00:00:00Z",
  updated_at: "2026-01-01T00:00:00Z",
};

/** What a #3077 server sends for a context whose flag is stored on. The type
 * no longer has these fields, hence the plain record. */
const STORED_ON: Record<string, unknown> = {
  ...BASE,
  llm_selector_enabled: true,
  llm_selector_effective: false,
  llm_selector_limit: null,
  llm_selector_in_use: 0,
  llm_selector_disabled_reason: null,
  llm_selector_can_change: true,
};

async function renderWith(config: Record<string, unknown>) {
  mockGetConfig.mockResolvedValue(config);
  render(<SearchSettingsSection contextId="ctx-1" />);
  await waitFor(() =>
    expect(screen.getByText("hybridSearchWeights")).toBeTruthy(),
  );
}

beforeEach(() => {
  vi.clearAllMocks();
  mockInfo = { features: { byok: false } };
  mockPlan = "basic";
  mockUpdateConfig.mockResolvedValue({});
});

afterEach(() => cleanup());

describe("LLM selector (#3077): no card", () => {
  it("renders no switch or card for a stored-on flag", async () => {
    await renderWith(STORED_ON);
    expect(document.getElementById("llm_selector_enabled")).toBeNull();
    expect(screen.queryByText("llmSelector.title")).toBeNull();
  });

  it("does not send the flag when only another setting changed", async () => {
    await renderWith(STORED_ON);
    fireEvent.change(screen.getByLabelText("fetchFactorLabel"), {
      target: { value: "5" },
    });
    fireEvent.click(screen.getByText("saveChanges"));
    await waitFor(() => expect(mockUpdateConfig).toHaveBeenCalledTimes(1));
    expect(mockUpdateConfig.mock.calls[0][1]).not.toHaveProperty(
      "llm_selector_enabled",
    );
  });
});
