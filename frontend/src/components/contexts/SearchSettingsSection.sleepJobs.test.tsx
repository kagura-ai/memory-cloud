/**
 * SearchSettingsSection — the experimental Sleep job switches (#3245).
 *
 * The card is rendered where the config reports the fields and either
 * /system/info reports the jobs or a switch is stored on (reading
 * `deployment_off` once the deployment switch is off). A switch change rides the same save bar as the
 * search settings and is sent only when it changed; an unrelated save sends
 * no job field, and a stored `qa` is never sent back.
 *
 * The Radix select is swapped for a native one (jsdom has no pointer events).
 */

import type { ReactNode } from "react";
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

const mockToast = vi.fn();
vi.mock("@/hooks/use-toast", () => ({
  useToast: () => ({ toast: mockToast }),
}));

vi.mock("next/navigation", () => ({
  useRouter: () => ({ push: vi.fn() }),
}));

vi.mock("@/contexts/WorkspaceContext", () => ({
  useWorkspace: () => ({
    currentWorkspace: { id: "ws-1", plan_name: "basic" },
  }),
}));

const mockInfo: { features: Record<string, boolean> } = {
  features: { byok: false },
};
vi.mock("@/hooks/useSystemFeatures", () => ({
  useSystemFeatures: () => mockInfo.features,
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

vi.mock("@/lib/api/sleepJobs", () => ({
  listLaneDecisions: vi
    .fn()
    .mockResolvedValue({ decisions: [], next_cursor: null }),
  listLaneQuestions: vi.fn().mockResolvedValue({ questions: [], count: 0 }),
  listTopicBundles: vi
    .fn()
    .mockResolvedValue({ bundles: [], next_cursor: null }),
  revertLaneDecisions: vi.fn(),
  answerLaneQuestion: vi.fn(),
}));

vi.mock("@/contexts/AuthContext", () => ({
  useAuth: () => ({ user: { timezone: "UTC" } }),
}));

vi.mock("@/lib/api/external-keys", () => ({
  listExternalAPIKeys: vi.fn().mockResolvedValue([]),
}));

vi.mock("@/lib/api/base", () => ({
  apiClient: { get: vi.fn().mockResolvedValue({ services: {} }) },
  ApiError: class ApiError extends Error {},
}));

import { listLaneDecisions } from "@/lib/api/sleepJobs";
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

const ON = {
  ...BASE,
  fusion: "auto",
  fusion_effective: "rrf",
  user_facts_lane: true,
};

const STORED_FIELDS = {
  semantic_weight: 0.6,
  bm25_weight: 0.4,
  fetch_factor: 3,
  use_rerank: false,
  reranker_provider: "voyage",
  reranker_model: "rerank-2",
};

function laneSwitch(): HTMLElement {
  return screen.getByRole("switch", { name: "userFactsLane.label" });
}

function saveBar() {
  return screen.queryByTestId("search-settings-save-bar");
}

async function renderWith(config: Record<string, unknown>) {
  mockGetConfig.mockResolvedValue(config);
  render(<SearchSettingsSection contextId="ctx-1" />);
  await waitFor(() =>
    expect(screen.getByText("hybridSearchWeights")).toBeTruthy(),
  );
}

beforeEach(() => {
  vi.clearAllMocks();
  mockUpdateConfig.mockResolvedValue({});
  mockInfo.features = { byok: false, sleep_experimental_jobs: true };
});

afterEach(() => cleanup());

const JOBS = {
  ...ON,
  user_facts_lane_rows: null,
  user_facts_lane_chars: null,
  sleep_lane_picker: false,
  sleep_lane_questions: false,
  sleep_topic_bundles: "off",
  sleep_jobs_state: {
    sleep_lane_picker: "off",
    sleep_lane_questions: "off",
    sleep_topic_bundles: "off",
  },
};

function card() {
  return screen.queryByText("title");
}

function picker() {
  return screen.getByRole("switch", { name: "picker.label" });
}

async function save() {
  fireEvent.click(await screen.findByRole("button", { name: "saveChanges" }));
  await waitFor(() => expect(mockUpdateConfig).toHaveBeenCalledTimes(1));
  return mockUpdateConfig.mock.calls[0][1] as Record<string, unknown>;
}

function bundlesSelect(): HTMLSelectElement {
  const found = (
    screen.queryAllByRole("combobox") as HTMLSelectElement[]
  ).filter((s) => Array.from(s.options).some((o) => o.value === "timeline"));
  expect(found).toHaveLength(1);
  return found[0];
}

describe("Sleep jobs card", () => {
  it("is shown when the deployment runs the jobs and the config reports them", async () => {
    await renderWith(JOBS);
    expect(card()).toBeTruthy();
    expect(picker()).toBeTruthy();
  });

  it.each([[false], [undefined]])(
    "is hidden when /system/info reports the jobs as %s",
    async (flag) => {
      mockInfo.features = { byok: false };
      if (flag !== undefined) mockInfo.features.sleep_experimental_jobs = flag;
      await renderWith(JOBS);
      expect(card()).toBeNull();
      expect(screen.queryByText("picker.label")).toBeNull();
    },
  );

  it.each([[false], [undefined]])(
    "reads no lane list when /system/info reports the jobs as %s and every switch is off",
    async (flag) => {
      mockInfo.features = { byok: false };
      if (flag !== undefined) mockInfo.features.sleep_experimental_jobs = flag;
      await renderWith(JOBS);
      expect(listLaneDecisions).not.toHaveBeenCalled();
    },
  );

  // Picks made while the deployment ran the jobs stay reversible: the lane
  // routes work whatever the deployment switch says, and a switch stored on
  // reads `deployment_off`.
  describe("with the deployment switch off and a switch stored on", () => {
    const STORED_ON = {
      ...JOBS,
      sleep_lane_picker: true,
      sleep_jobs_state: {
        sleep_lane_picker: "deployment_off",
        sleep_lane_questions: "off",
        sleep_topic_bundles: "off",
      },
    };

    beforeEach(() => {
      mockInfo.features = { byok: false, sleep_experimental_jobs: false };
    });

    it("is shown with the state line and Revert all", async () => {
      await renderWith(STORED_ON);
      expect(card()).toBeTruthy();
      expect(
        document.getElementById("sleep_lane_picker-state")?.textContent,
      ).toBe("state.deployment_off");
      await waitFor(() => expect(listLaneDecisions).toHaveBeenCalled());
      expect(
        screen.getByRole("button", { name: "revert.button" }),
      ).toBeTruthy();
    });

    it("the other switches cannot be turned on, the stored-on one can be turned off", async () => {
      await renderWith(STORED_ON);
      expect(
        screen
          .getByRole("switch", { name: "questions.label" })
          .hasAttribute("disabled"),
      ).toBe(true);
      expect(bundlesSelect().disabled).toBe(true);
      expect(picker().hasAttribute("disabled")).toBe(false);
      fireEvent.click(picker());
      const body = await save();
      expect(body).toEqual({ ...STORED_FIELDS, sleep_lane_picker: false });
    });

    it("is shown for the bundles stored on too", async () => {
      await renderWith({
        ...JOBS,
        sleep_topic_bundles: "timeline",
        sleep_jobs_state: {
          sleep_lane_picker: "off",
          sleep_lane_questions: "off",
          sleep_topic_bundles: "deployment_off",
        },
      });
      expect(card()).toBeTruthy();
      expect(picker().hasAttribute("disabled")).toBe(true);
      expect(bundlesSelect().disabled).toBe(false);
    });
  });

  it("is hidden for a backend that does not report the fields", async () => {
    await renderWith(ON);
    expect(card()).toBeNull();
  });

  it("a switch change opens the save bar and sends only that job field", async () => {
    await renderWith(JOBS);
    fireEvent.click(picker());
    expect(
      await screen.findByText("unsavedFields(fields=unsaved.picker)"),
    ).toBeTruthy();
    const body = await save();
    expect(body).toEqual({ ...STORED_FIELDS, sleep_lane_picker: true });
  });

  it("the bundles setting is sent when changed", async () => {
    await renderWith(JOBS);
    fireEvent.change(bundlesSelect(), { target: { value: "timeline" } });
    expect(
      await screen.findByText("unsavedFields(fields=unsaved.bundles)"),
    ).toBeTruthy();
    const body = await save();
    expect(body).toEqual({ ...STORED_FIELDS, sleep_topic_bundles: "timeline" });
  });

  it("an unrelated save sends no job field, and a stored qa is not sent back", async () => {
    await renderWith({
      ...JOBS,
      sleep_lane_questions: true,
      sleep_topic_bundles: "qa",
      sleep_jobs_state: {
        sleep_lane_picker: "off",
        sleep_lane_questions: "on",
        sleep_topic_bundles: "on",
      },
    });
    fireEvent.change(screen.getByLabelText("fetchFactorLabel"), {
      target: { value: "5" },
    });
    const body = await save();
    expect(body).toEqual({ ...STORED_FIELDS, fetch_factor: 5 });
  });

  it("turning the lane off drops a staged lane job turned on", async () => {
    await renderWith(JOBS);
    fireEvent.click(picker());
    fireEvent.click(laneSwitch());
    expect(picker().getAttribute("aria-checked")).toBe("false");
    expect(picker().hasAttribute("disabled")).toBe(true);
    const body = await save();
    expect(body).toEqual({ ...STORED_FIELDS, user_facts_lane: false });
  });

  it("switching back to the stored value clears the bar", async () => {
    await renderWith(JOBS);
    fireEvent.click(picker());
    expect(saveBar()).not.toBeNull();
    fireEvent.click(picker());
    await waitFor(() => expect(saveBar()).toBeNull());
  });
});
