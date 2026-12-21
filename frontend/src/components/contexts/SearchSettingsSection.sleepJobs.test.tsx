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
  act,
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

const mockInfo: { features: Record<string, boolean>; failed?: boolean } = {
  features: { byok: false },
};
vi.mock("@/hooks/useSystemFeatures", () => ({
  useSystemFeatures: () => mockInfo.features,
  useSystemInfo: () => mockInfo,
  // A failed /system/info read resolves to `features: {}`, marked failed.
  isSystemInfoUnavailable: (info: unknown) =>
    info === mockInfo && mockInfo.failed === true,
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

import {
  answerLaneQuestion,
  listLaneDecisions,
  listLaneQuestions,
} from "@/lib/api/sleepJobs";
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
  mockInfo.failed = false;
  vi.mocked(listLaneQuestions).mockResolvedValue({ questions: [], count: 0 });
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

function stateOf(field: string): string | null | undefined {
  return document.getElementById(`${field}-state`)?.textContent;
}

// #3245: the jobs' state reads the context's Sleep mode and privacy, which
// the context settings above the card save; the card reads the config again
// when they change (keeping the staged edits), and after an answer the
// server refused because the context left private or the person cannot
// write there any more.
describe("Sleep jobs state after a context change", () => {
  const PICKER_ON = {
    ...JOBS,
    sleep_lane_picker: true,
    sleep_jobs_state: {
      sleep_lane_picker: "sleep_off",
      sleep_lane_questions: "off",
      sleep_topic_bundles: "off",
    },
  };
  const PICKER_RUNS = {
    ...PICKER_ON,
    updated_at: PICKER_ON.updated_at,
    sleep_jobs_state: {
      sleep_lane_picker: "on",
      sleep_lane_questions: "off",
      sleep_topic_bundles: "off",
    },
  };

  type Access = {
    sleepMode?: "full" | "edges_only" | "skip";
    isPrivate?: boolean;
    isPublic?: boolean;
  };

  async function renderAccess(config: Record<string, unknown>, access: Access) {
    mockGetConfig.mockResolvedValue(config);
    const view = render(
      <SearchSettingsSection contextId="ctx-1" {...access} />,
    );
    await waitFor(() =>
      expect(screen.getByText("hybridSearchWeights")).toBeTruthy(),
    );
    return (next: Access) =>
      view.rerender(<SearchSettingsSection contextId="ctx-1" {...next} />);
  }

  it("reads the state again when the Sleep mode is saved, keeping staged edits", async () => {
    const access = {
      sleepMode: "skip",
      isPrivate: true,
      isPublic: false,
    } as const;
    const rerender = await renderAccess(PICKER_ON, access);
    expect(stateOf("sleep_lane_picker")).toBe("state.sleep_off");
    fireEvent.change(screen.getByLabelText("fetchFactorLabel"), {
      target: { value: "5" },
    });
    expect(saveBar()).not.toBeNull();

    mockGetConfig.mockResolvedValue(PICKER_RUNS);
    rerender({ ...access, sleepMode: "full" });
    await waitFor(() => expect(stateOf("sleep_lane_picker")).toBe("state.on"));
    expect(mockGetConfig).toHaveBeenCalledTimes(2);
    expect(
      (screen.getByLabelText("fetchFactorLabel") as HTMLInputElement).value,
    ).toBe("5");
    expect(saveBar()).not.toBeNull();
    const body = await save();
    expect(body).toEqual({ ...STORED_FIELDS, fetch_factor: 5 });
  });

  it("reads the state and the picks again when the context is shared", async () => {
    const access = {
      sleepMode: "full",
      isPrivate: true,
      isPublic: false,
    } as const;
    const rerender = await renderAccess(PICKER_RUNS, access);
    expect(stateOf("sleep_lane_picker")).toBe("state.on");
    await waitFor(() => expect(listLaneDecisions).toHaveBeenCalledTimes(3));

    mockGetConfig.mockResolvedValue({
      ...PICKER_RUNS,
      sleep_jobs_state: {
        sleep_lane_picker: "not_private",
        sleep_lane_questions: "off",
        sleep_topic_bundles: "off",
      },
    });
    rerender({ ...access, isPrivate: false });
    await waitFor(() =>
      expect(stateOf("sleep_lane_picker")).toBe("state.not_private"),
    );
    // Leaving private put the picks back: the ledger is read again.
    await waitFor(() => expect(listLaneDecisions).toHaveBeenCalledTimes(6));
    expect(mockGetConfig).toHaveBeenCalledTimes(2);
  });

  it("reads nothing again on a render that changes none of them", async () => {
    const access = {
      sleepMode: "full",
      isPrivate: true,
      isPublic: false,
    } as const;
    const rerender = await renderAccess(PICKER_RUNS, access);
    rerender({ ...access });
    rerender({ ...access });
    await waitFor(() => expect(listLaneDecisions).toHaveBeenCalled());
    expect(mockGetConfig).toHaveBeenCalledTimes(1);
  });

  it("reads nothing again where the card is not shown", async () => {
    mockInfo.features = { byok: false, sleep_experimental_jobs: false };
    const access = {
      sleepMode: "skip",
      isPrivate: true,
      isPublic: false,
    } as const;
    const rerender = await renderAccess(JOBS, access);
    expect(card()).toBeNull();
    rerender({ ...access, sleepMode: "full" });
    rerender({ ...access, sleepMode: "full", isPublic: true });
    await new Promise((r) => setTimeout(r, 0));
    expect(mockGetConfig).toHaveBeenCalledTimes(1);
  });

  it.each([["not_private"], ["not_writable"]])(
    "reads the state again after an answer refused as %s",
    async (status) => {
      const asking = {
        ...JOBS,
        sleep_lane_questions: true,
        sleep_jobs_state: {
          sleep_lane_picker: "off",
          sleep_lane_questions: "on",
          sleep_topic_bundles: "off",
        },
      };
      vi.mocked(listLaneQuestions).mockResolvedValue({
        questions: [
          {
            memory_id: "m-1",
            question: "Is this about you?",
            about: "Likes tea",
            asked_at: null,
            expires_at: null,
          },
        ],
        count: 1,
      });
      vi.mocked(answerLaneQuestion).mockResolvedValue(status);
      await renderWith(asking);
      expect(stateOf("sleep_lane_questions")).toBe("state.on");

      mockGetConfig.mockResolvedValue({
        ...asking,
        sleep_jobs_state: {
          sleep_lane_picker: "off",
          sleep_lane_questions: status,
          sleep_topic_bundles: "off",
        },
      });
      fireEvent.click(
        await screen.findByRole("button", {
          name: "ask.yesFor(about=Likes tea)",
        }),
      );
      await waitFor(() =>
        expect(stateOf("sleep_lane_questions")).toBe(`state.${status}`),
      );
      expect(mockGetConfig).toHaveBeenCalledTimes(2);
    },
  );
});

// #3245: on a deployment that does not run the jobs, the card shown for a
// switch stored on stays shown once the last one is saved off, so the picks
// Sleep made stay reversible from it until the person leaves the page.
describe("Sleep jobs card kept after the last switch is saved off", () => {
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

  it("keeps the lane panel and Revert all, and nothing can be turned on", async () => {
    mockGetConfig.mockResolvedValue(STORED_ON);
    render(<SearchSettingsSection contextId="ctx-1" />);
    await waitFor(() => expect(card()).toBeTruthy());

    mockGetConfig.mockResolvedValue({
      ...JOBS,
      updated_at: "2026-01-02T00:00:00Z",
    });
    mockUpdateConfig.mockResolvedValue({});
    fireEvent.click(picker());
    await save();
    await waitFor(() => expect(mockGetConfig).toHaveBeenCalledTimes(2));
    await waitFor(() => expect(saveBar()).toBeNull());

    expect(card()).toBeTruthy();
    expect(screen.getByRole("button", { name: "revert.button" })).toBeTruthy();
    expect(picker().getAttribute("aria-checked")).toBe("false");
    expect(picker().hasAttribute("disabled")).toBe(true);
    expect(
      screen
        .getByRole("switch", { name: "questions.label" })
        .hasAttribute("disabled"),
    ).toBe(true);
    expect(bundlesSelect().disabled).toBe(true);
    expect(stateOf("sleep_lane_picker")).toBe("state.deployment_off");
  });

  it("forgets it when the page moves to another context", async () => {
    mockGetConfig.mockResolvedValue(STORED_ON);
    const view = render(<SearchSettingsSection contextId="ctx-1" />);
    await waitFor(() => expect(card()).toBeTruthy());

    mockGetConfig.mockResolvedValue({ ...JOBS, context_id: "ctx-2" });
    view.rerender(<SearchSettingsSection contextId="ctx-2" />);
    await waitFor(() => expect(mockGetConfig).toHaveBeenCalledWith("ctx-2"));
    await waitFor(() =>
      expect(screen.getByText("hybridSearchWeights")).toBeTruthy(),
    );
    expect(card()).toBeNull();
  });
});

// #3245: only a /system/info that loaded and says the jobs do not run makes
// the switches stored off read `deployment_off`, and only while no state the
// server reports says the deployment runs them: a failed read (`{}`) or a
// stale cache must not block the siblings of a switch that runs.
describe("Sleep jobs deployment switch read from /system/info", () => {
  const PICKER_RUNS = {
    ...JOBS,
    sleep_lane_picker: true,
    sleep_jobs_state: {
      sleep_lane_picker: "on",
      sleep_lane_questions: "off",
      sleep_topic_bundles: "off",
    },
  };

  function questions(): HTMLElement {
    return screen.getByRole("switch", { name: "questions.label" });
  }

  it("a failed /system/info read blocks nothing", async () => {
    mockInfo.features = {};
    mockInfo.failed = true;
    await renderWith(PICKER_RUNS);
    expect(card()).toBeTruthy();
    expect(stateOf("sleep_lane_picker")).toBe("state.on");
    expect(stateOf("sleep_lane_questions")).not.toBe("state.deployment_off");
    expect(stateOf("sleep_topic_bundles")).not.toBe("state.deployment_off");
    expect(questions().hasAttribute("disabled")).toBe(false);
    expect(bundlesSelect().disabled).toBe(false);
  });

  it("a stale /system/info saying off yields to a server state on", async () => {
    mockInfo.features = { byok: false, sleep_experimental_jobs: false };
    await renderWith(PICKER_RUNS);
    expect(card()).toBeTruthy();
    expect(stateOf("sleep_lane_picker")).toBe("state.on");
    expect(stateOf("sleep_lane_questions")).not.toBe("state.deployment_off");
    expect(stateOf("sleep_topic_bundles")).not.toBe("state.deployment_off");
    expect(questions().hasAttribute("disabled")).toBe(false);
    expect(bundlesSelect().disabled).toBe(false);
  });

  it("a stale /system/info saying off yields to a server state sleep_off", async () => {
    mockInfo.features = { byok: false, sleep_experimental_jobs: false };
    await renderWith({
      ...PICKER_RUNS,
      sleep_jobs_state: {
        sleep_lane_picker: "sleep_off",
        sleep_lane_questions: "off",
        sleep_topic_bundles: "off",
      },
    });
    expect(stateOf("sleep_lane_picker")).toBe("state.sleep_off");
    expect(stateOf("sleep_lane_questions")).toBe("state.sleep_off");
    expect(stateOf("sleep_topic_bundles")).toBe("state.sleep_off");
  });
});

// #3245: the read a Sleep mode or privacy change starts (a reread) can answer
// after a later read or write of the config. Its answer is taken whole as the
// stored config (switches, state and weights of one row), keeping the staged
// edits, unless since it started the page moved to another context (even one
// it came back to), a newer reread started, or a save, a switch, a Discard or
// a load started: then it is dropped, so a row read before a save cannot put
// the pre-save values back into the form (the next save would send them).
describe("a config read that answers late", () => {
  const access = {
    sleepMode: "skip",
    isPrivate: true,
    isPublic: false,
  } as const;

  const CHUNKS = {
    ...JOBS,
    content_chunks_enabled: false,
    content_chunks_can_change: true,
    content_chunks_supported: true,
    embedding_provider: "openai",
    content_chunks_backfill_pending: 0,
    content_chunks_effective: false,
    content_chunks_limit: null,
    content_chunks_in_use: 0,
    content_chunks_disabled_reason: null,
  };

  const PICKER_ASLEEP = {
    ...JOBS,
    sleep_lane_picker: true,
    sleep_jobs_state: {
      sleep_lane_picker: "sleep_off",
      sleep_lane_questions: "off",
      sleep_topic_bundles: "off",
    },
  };

  const PICKER_RUNS = {
    ...JOBS,
    sleep_lane_picker: true,
    sleep_jobs_state: {
      sleep_lane_picker: "on",
      sleep_lane_questions: "off",
      sleep_topic_bundles: "off",
    },
  };

  function deferred<T>() {
    let resolve!: (value: T) => void;
    const promise = new Promise<T>((r) => {
      resolve = r;
    });
    return { promise, resolve };
  }

  function inputValue(label: string): string {
    return (screen.getByLabelText(label) as HTMLInputElement).value;
  }

  async function renderJobs(config: Record<string, unknown>) {
    mockGetConfig.mockResolvedValue(config);
    const view = render(
      <SearchSettingsSection contextId="ctx-1" {...access} />,
    );
    await waitFor(() => expect(card()).toBeTruthy());
    return view;
  }

  /** Saves a new Sleep mode; the reread it starts answers on `resolve`. */
  function changeSleepMode(
    view: ReturnType<typeof render>,
    sleepMode: "full" | "edges_only" = "full",
  ) {
    const late = deferred<Record<string, unknown>>();
    const reads = mockGetConfig.mock.calls.length;
    mockGetConfig.mockImplementationOnce(() => late.promise);
    view.rerender(
      <SearchSettingsSection
        contextId="ctx-1"
        {...access}
        sleepMode={sleepMode}
      />,
    );
    expect(mockGetConfig).toHaveBeenCalledTimes(reads + 1);
    return late;
  }

  async function answer(
    late: ReturnType<typeof changeSleepMode>,
    config: Record<string, unknown>,
  ) {
    await act(async () => {
      late.resolve(config);
      await late.promise;
    });
  }

  async function saveAgain(): Promise<Record<string, unknown>> {
    const calls = mockUpdateConfig.mock.calls.length;
    fireEvent.click(await screen.findByRole("button", { name: "saveChanges" }));
    await waitFor(() =>
      expect(mockUpdateConfig).toHaveBeenCalledTimes(calls + 1),
    );
    return mockUpdateConfig.mock.calls[calls][1] as Record<string, unknown>;
  }

  // ── started before a save, a switch or a Discard: dropped ──

  it("after a save, keeps the saved values and the next save sends them", async () => {
    const view = await renderJobs(JOBS);
    const late = changeSleepMode(view);

    fireEvent.change(screen.getByLabelText("semanticWeightLabel"), {
      target: { value: "0.8" },
    });
    fireEvent.change(screen.getByLabelText("fetchFactorLabel"), {
      target: { value: "5" },
    });
    const SAVED = {
      ...JOBS,
      semantic_weight: 0.8,
      bm25_weight: 0.2,
      fetch_factor: 5,
      updated_at: "2026-01-02T00:00:00Z",
    };
    mockUpdateConfig.mockResolvedValue(SAVED);
    mockGetConfig.mockResolvedValue(SAVED);
    expect(await save()).toEqual({
      ...STORED_FIELDS,
      semantic_weight: 0.8,
      bm25_weight: 0.2,
      fetch_factor: 5,
    });
    await waitFor(() => expect(mockGetConfig).toHaveBeenCalledTimes(3));
    await waitFor(() => expect(saveBar()).toBeNull());

    // The reread the Sleep mode started answers now, with the old row.
    await answer(late, JOBS);
    expect(inputValue("fetchFactorLabel")).toBe("5");
    expect(inputValue("semanticWeightLabel")).toBe("0.8");
    expect(saveBar()).toBeNull();

    fireEvent.click(picker());
    expect(await saveAgain()).toEqual({
      ...STORED_FIELDS,
      semantic_weight: 0.8,
      bm25_weight: 0.2,
      fetch_factor: 5,
      sleep_lane_picker: true,
    });
  });

  it("after a save of a switch, keeps the saved switch and its state", async () => {
    const view = await renderJobs(JOBS);
    const late = changeSleepMode(view);

    fireEvent.click(picker());
    const SAVED = {
      ...JOBS,
      sleep_lane_picker: true,
      updated_at: "2026-01-02T00:00:00Z",
      sleep_jobs_state: {
        sleep_lane_picker: "on",
        sleep_lane_questions: "off",
        sleep_topic_bundles: "off",
      },
    };
    mockUpdateConfig.mockResolvedValue(SAVED);
    mockGetConfig.mockResolvedValue(SAVED);
    expect(await save()).toEqual({
      ...STORED_FIELDS,
      sleep_lane_picker: true,
    });
    await waitFor(() => expect(stateOf("sleep_lane_picker")).toBe("state.on"));

    await answer(late, JOBS);
    expect(picker().getAttribute("aria-checked")).toBe("true");
    expect(stateOf("sleep_lane_picker")).toBe("state.on");
    expect(saveBar()).toBeNull();
  });

  it("after a switch saved at once, keeps the saved state and the next save sends it", async () => {
    const view = await renderJobs(CHUNKS);
    const late = changeSleepMode(view);

    // The switch reads the stored values first: changed elsewhere since.
    const NOW = { ...CHUNKS, semantic_weight: 0.8, bm25_weight: 0.2 };
    const TOGGLED = {
      ...NOW,
      content_chunks_enabled: true,
      content_chunks_effective: true,
    };
    mockGetConfig.mockResolvedValueOnce(NOW);
    mockGetConfig.mockResolvedValue(TOGGLED);
    mockUpdateConfig.mockResolvedValue(TOGGLED);
    const chunkSwitch = () =>
      screen.getByRole("switch", { name: "contentChunks.toggleLabel" });
    fireEvent.click(chunkSwitch());
    fireEvent.click(screen.getByText("contentChunks.confirmEnable"));
    await waitFor(() => expect(mockUpdateConfig).toHaveBeenCalledTimes(1));
    await waitFor(() =>
      expect(screen.getByText("contentChunks.activeBadge")).toBeTruthy(),
    );

    await answer(late, CHUNKS);
    expect(chunkSwitch().getAttribute("aria-checked")).toBe("true");
    expect(screen.getByText("contentChunks.activeBadge")).toBeTruthy();
    expect(inputValue("semanticWeightLabel")).toBe("0.8");

    fireEvent.change(screen.getByLabelText("fetchFactorLabel"), {
      target: { value: "5" },
    });
    expect(await saveAgain()).toEqual({
      ...STORED_FIELDS,
      semantic_weight: 0.8,
      bm25_weight: 0.2,
      fetch_factor: 5,
    });
  });

  it("started while a switch save is in flight, is dropped once the save answers", async () => {
    const view = await renderJobs(CHUNKS);

    // The switch reads the stored values, then its write is in flight.
    const put = deferred<Record<string, unknown>>();
    mockGetConfig.mockResolvedValueOnce(CHUNKS);
    mockUpdateConfig.mockImplementationOnce(() => put.promise);
    const chunkSwitch = () =>
      screen.getByRole("switch", { name: "contentChunks.toggleLabel" });
    fireEvent.click(chunkSwitch());
    fireEvent.click(screen.getByText("contentChunks.confirmEnable"));
    await waitFor(() => expect(mockUpdateConfig).toHaveBeenCalledTimes(1));

    // The reread starts now and reads the row from before the write.
    const late = changeSleepMode(view);
    const TOGGLED = {
      ...CHUNKS,
      content_chunks_enabled: true,
      content_chunks_effective: true,
    };
    mockGetConfig.mockResolvedValue(TOGGLED);
    await answer(put, TOGGLED);
    await waitFor(() =>
      expect(screen.getByText("contentChunks.activeBadge")).toBeTruthy(),
    );

    await answer(late, CHUNKS);
    expect(chunkSwitch().getAttribute("aria-checked")).toBe("true");
    expect(screen.getByText("contentChunks.activeBadge")).toBeTruthy();
  });

  it("after a Discard, keeps the values it read and the next save sends them", async () => {
    const view = await renderJobs(JOBS);
    const late = changeSleepMode(view);

    fireEvent.change(screen.getByLabelText("fetchFactorLabel"), {
      target: { value: "5" },
    });
    // Changed elsewhere since the page loaded.
    const NOW = { ...JOBS, semantic_weight: 0.8, bm25_weight: 0.2 };
    mockGetConfig.mockResolvedValue(NOW);
    fireEvent.click(screen.getByRole("button", { name: "discardChanges" }));
    await waitFor(() => expect(saveBar()).toBeNull());
    await waitFor(() => expect(inputValue("semanticWeightLabel")).toBe("0.8"));

    await answer(late, JOBS);
    expect(inputValue("semanticWeightLabel")).toBe("0.8");
    expect(inputValue("fetchFactorLabel")).toBe("3");
    expect(saveBar()).toBeNull();

    fireEvent.change(screen.getByLabelText("fetchFactorLabel"), {
      target: { value: "4" },
    });
    expect(await save()).toEqual({
      ...STORED_FIELDS,
      semantic_weight: 0.8,
      bm25_weight: 0.2,
      fetch_factor: 4,
    });
  });

  // ── nothing in between: the whole row is taken ──

  // Saved elsewhere (another tab, a client): newer weights, a switch and the
  // state computed for it.
  const ELSEWHERE = {
    ...PICKER_RUNS,
    semantic_weight: 0.8,
    bm25_weight: 0.2,
    fetch_factor: 7,
    sleep_topic_bundles: "timeline",
    sleep_jobs_state: {
      sleep_lane_picker: "sleep_off",
      sleep_lane_questions: "off",
      sleep_topic_bundles: "sleep_off",
    },
  };

  it("takes the whole row and keeps the staged edits", async () => {
    const view = await renderJobs(PICKER_RUNS);
    expect(stateOf("sleep_lane_picker")).toBe("state.on");
    const late = changeSleepMode(view);
    fireEvent.change(screen.getByLabelText("fetchFactorLabel"), {
      target: { value: "5" },
    });

    await answer(late, ELSEWHERE);
    expect(inputValue("semanticWeightLabel")).toBe("0.8");
    expect(bundlesSelect().value).toBe("timeline");
    expect(stateOf("sleep_lane_picker")).toBe("state.sleep_off");
    expect(stateOf("sleep_topic_bundles")).toBe("state.sleep_off");
    expect(inputValue("fetchFactorLabel")).toBe("5");
    expect(saveBar()).not.toBeNull();

    expect(await save()).toEqual({
      ...STORED_FIELDS,
      semantic_weight: 0.8,
      bm25_weight: 0.2,
      fetch_factor: 5,
    });
  });

  it("keeps a staged switch staged", async () => {
    const view = await renderJobs(JOBS);
    const late = changeSleepMode(view);
    fireEvent.click(picker());
    expect(saveBar()).not.toBeNull();

    await answer(late, {
      ...JOBS,
      semantic_weight: 0.8,
      bm25_weight: 0.2,
      sleep_jobs_state: {
        sleep_lane_picker: "off",
        sleep_lane_questions: "sleep_off",
        sleep_topic_bundles: "sleep_off",
      },
    });
    expect(inputValue("semanticWeightLabel")).toBe("0.8");
    expect(picker().getAttribute("aria-checked")).toBe("true");
    expect(saveBar()).not.toBeNull();
    expect(await save()).toEqual({
      ...STORED_FIELDS,
      semantic_weight: 0.8,
      bm25_weight: 0.2,
      sleep_lane_picker: true,
    });
  });

  // A switch stored elsewhere since: the row's switch and the state computed
  // for it are taken together.
  it.each([
    [
      "sleep_lane_picker",
      false,
      () => expect(picker().getAttribute("aria-checked")).toBe("false"),
    ],
    [
      "sleep_lane_questions",
      true,
      () =>
        expect(
          screen
            .getByRole("switch", { name: "questions.label" })
            .getAttribute("aria-checked"),
        ).toBe("true"),
    ],
    [
      "sleep_topic_bundles",
      "timeline",
      () => expect(bundlesSelect().value).toBe("timeline"),
    ],
    [
      "user_facts_lane",
      false,
      () => expect(laneSwitch().getAttribute("aria-checked")).toBe("false"),
    ],
  ])(
    "a reread whose row stores another %s is taken whole",
    async (field, value, shown) => {
      const view = await renderJobs(PICKER_RUNS);
      const late = changeSleepMode(view);

      await answer(late, {
        ...PICKER_RUNS,
        semantic_weight: 0.8,
        bm25_weight: 0.2,
        [field]: value,
        sleep_jobs_state: {
          sleep_lane_picker: "sleep_off",
          sleep_lane_questions: "sleep_off",
          sleep_topic_bundles: "sleep_off",
        },
      });
      shown();
      expect(stateOf("sleep_lane_picker")).toBe("state.sleep_off");
      expect(stateOf("sleep_lane_questions")).toBe("state.sleep_off");
      expect(stateOf("sleep_topic_bundles")).toBe("state.sleep_off");
      expect(inputValue("semanticWeightLabel")).toBe("0.8");
      expect(saveBar()).toBeNull();
    },
  );

  // ── another context, a newer reread: dropped ──

  it("ignores an answer that arrives after the page moved to another context", async () => {
    const view = await renderJobs(PICKER_ASLEEP);
    const late = changeSleepMode(view);

    const OTHER = {
      ...PICKER_ASLEEP,
      context_id: "ctx-2",
      fetch_factor: 4,
      sleep_jobs_state: {
        sleep_lane_picker: "not_private",
        sleep_lane_questions: "off",
        sleep_topic_bundles: "off",
      },
    };
    mockGetConfig.mockResolvedValue(OTHER);
    view.rerender(
      <SearchSettingsSection contextId="ctx-2" {...access} sleepMode="full" />,
    );
    await waitFor(() => expect(inputValue("fetchFactorLabel")).toBe("4"));
    expect(stateOf("sleep_lane_picker")).toBe("state.not_private");

    // The first context's reread answers now.
    await answer(late, {
      ...PICKER_ASLEEP,
      fetch_factor: 9,
      sleep_jobs_state: {
        sleep_lane_picker: "on",
        sleep_lane_questions: "off",
        sleep_topic_bundles: "off",
      },
    });
    expect(inputValue("fetchFactorLabel")).toBe("4");
    expect(stateOf("sleep_lane_picker")).toBe("state.not_private");
  });

  it("ignores an answer from an earlier visit after the page came back to its context", async () => {
    const view = await renderJobs(PICKER_ASLEEP);
    const late = changeSleepMode(view);

    mockGetConfig.mockResolvedValue({
      ...PICKER_ASLEEP,
      context_id: "ctx-2",
      fetch_factor: 4,
    });
    view.rerender(
      <SearchSettingsSection contextId="ctx-2" {...access} sleepMode="full" />,
    );
    await waitFor(() => expect(inputValue("fetchFactorLabel")).toBe("4"));

    // Back to the first context: its load answers first.
    mockGetConfig.mockResolvedValue({ ...PICKER_ASLEEP, fetch_factor: 6 });
    view.rerender(
      <SearchSettingsSection contextId="ctx-1" {...access} sleepMode="full" />,
    );
    await waitFor(() => expect(inputValue("fetchFactorLabel")).toBe("6"));
    expect(stateOf("sleep_lane_picker")).toBe("state.sleep_off");
    expect(mockGetConfig).toHaveBeenCalledTimes(4);

    // The reread started on the first visit answers now.
    await answer(late, {
      ...PICKER_ASLEEP,
      fetch_factor: 9,
      sleep_jobs_state: {
        sleep_lane_picker: "on",
        sleep_lane_questions: "off",
        sleep_topic_bundles: "off",
      },
    });
    expect(stateOf("sleep_lane_picker")).toBe("state.sleep_off");
    expect(inputValue("fetchFactorLabel")).toBe("6");
  });

  it("ignores an older reread answering after a newer one started", async () => {
    const view = await renderJobs(PICKER_ASLEEP);
    const first = changeSleepMode(view, "full");
    const second = changeSleepMode(view, "edges_only");

    // The older reread answers first, before the newer one has.
    await answer(first, {
      ...PICKER_ASLEEP,
      fetch_factor: 9,
      sleep_jobs_state: {
        sleep_lane_picker: "on",
        sleep_lane_questions: "off",
        sleep_topic_bundles: "off",
      },
    });
    expect(stateOf("sleep_lane_picker")).toBe("state.sleep_off");
    expect(inputValue("fetchFactorLabel")).toBe("3");

    await answer(second, {
      ...PICKER_ASLEEP,
      fetch_factor: 6,
      sleep_jobs_state: {
        sleep_lane_picker: "not_private",
        sleep_lane_questions: "off",
        sleep_topic_bundles: "off",
      },
    });
    expect(stateOf("sleep_lane_picker")).toBe("state.not_private");
    expect(inputValue("fetchFactorLabel")).toBe("6");
  });

  it("ignores an older reread answering after a newer one answered", async () => {
    const view = await renderJobs(PICKER_ASLEEP);
    const first = changeSleepMode(view, "full");
    const second = changeSleepMode(view, "edges_only");

    await answer(second, PICKER_RUNS);
    expect(stateOf("sleep_lane_picker")).toBe("state.on");

    await answer(first, { ...PICKER_ASLEEP, fetch_factor: 9 });
    expect(stateOf("sleep_lane_picker")).toBe("state.on");
    expect(inputValue("fetchFactorLabel")).toBe("3");
  });

  // ── a dropped reread is owed: read again once nothing else is in flight ──

  const ASLEEP_STATE = {
    sleep_lane_picker: "sleep_off",
    sleep_lane_questions: "sleep_off",
    sleep_topic_bundles: "sleep_off",
  };

  function deferredFailure() {
    let reject!: (reason: unknown) => void;
    const promise = new Promise<never>((_, r) => {
      reject = r;
    });
    return { promise, reject };
  }

  it("reads again after a refused save that dropped the reread", async () => {
    const view = await renderJobs(PICKER_RUNS);
    fireEvent.change(screen.getByLabelText("fetchFactorLabel"), {
      target: { value: "5" },
    });
    const late = changeSleepMode(view);
    const put = deferredFailure();
    mockUpdateConfig.mockImplementationOnce(() => put.promise);
    fireEvent.click(await screen.findByRole("button", { name: "saveChanges" }));
    await waitFor(() => expect(mockUpdateConfig).toHaveBeenCalledTimes(1));

    // The reread answers while the save is in flight: dropped, nothing read.
    const NOW = { ...PICKER_RUNS, sleep_jobs_state: ASLEEP_STATE };
    mockGetConfig.mockResolvedValue(NOW);
    await answer(late, NOW);
    expect(stateOf("sleep_lane_picker")).toBe("state.on");
    expect(mockGetConfig).toHaveBeenCalledTimes(2);

    // The save is refused (403): it read nothing, so the reread is retried.
    await act(async () => {
      put.reject(new Error("forbidden"));
      await put.promise.catch(() => undefined);
    });
    await waitFor(() =>
      expect(stateOf("sleep_lane_picker")).toBe("state.sleep_off"),
    );
    expect(mockGetConfig).toHaveBeenCalledTimes(3);
    expect(inputValue("fetchFactorLabel")).toBe("5");
  });

  it("reads again after a switch save whose answer predates the Sleep mode", async () => {
    const view = await renderJobs(CHUNKS);
    const put = deferred<Record<string, unknown>>();
    mockGetConfig.mockResolvedValueOnce(CHUNKS);
    mockUpdateConfig.mockImplementationOnce(() => put.promise);
    const chunkSwitch = () =>
      screen.getByRole("switch", { name: "contentChunks.toggleLabel" });
    fireEvent.click(chunkSwitch());
    fireEvent.click(screen.getByText("contentChunks.confirmEnable"));
    await waitFor(() => expect(mockUpdateConfig).toHaveBeenCalledTimes(1));

    const late = changeSleepMode(view);
    const TOGGLED = {
      ...CHUNKS,
      content_chunks_enabled: true,
      content_chunks_effective: true,
    };
    // The write answers with the state from before the Sleep mode change.
    await answer(put, TOGGLED);
    const NOW = { ...TOGGLED, sleep_jobs_state: ASLEEP_STATE };
    mockGetConfig.mockResolvedValue(NOW);
    await answer(late, NOW);

    await waitFor(() =>
      expect(stateOf("sleep_topic_bundles")).toBe("state.sleep_off"),
    );
    expect(mockGetConfig).toHaveBeenCalledTimes(4);
    expect(chunkSwitch().getAttribute("aria-checked")).toBe("true");
  });

  it("reads again after a Discard whose read failed", async () => {
    const view = await renderJobs(PICKER_RUNS);
    const late = changeSleepMode(view);
    fireEvent.change(screen.getByLabelText("fetchFactorLabel"), {
      target: { value: "5" },
    });
    mockGetConfig.mockRejectedValueOnce(new Error("offline"));
    fireEvent.click(screen.getByRole("button", { name: "discardChanges" }));
    await waitFor(() => expect(mockGetConfig).toHaveBeenCalledTimes(3));

    const NOW = { ...PICKER_RUNS, sleep_jobs_state: ASLEEP_STATE };
    mockGetConfig.mockResolvedValue(NOW);
    await answer(late, NOW);
    await waitFor(() =>
      expect(stateOf("sleep_lane_picker")).toBe("state.sleep_off"),
    );
    expect(mockGetConfig).toHaveBeenCalledTimes(4);
  });

  it("retries an owed reread once, and a failing reread does not retry itself", async () => {
    const view = await renderJobs(PICKER_RUNS);
    const late = changeSleepMode(view);
    mockGetConfig.mockRejectedValue(new Error("offline"));
    fireEvent.change(screen.getByLabelText("fetchFactorLabel"), {
      target: { value: "5" },
    });
    fireEvent.click(screen.getByRole("button", { name: "discardChanges" }));
    await waitFor(() => expect(mockGetConfig).toHaveBeenCalledTimes(3));

    await answer(late, { ...PICKER_RUNS, sleep_jobs_state: ASLEEP_STATE });
    await waitFor(() => expect(mockGetConfig).toHaveBeenCalledTimes(4));
    await act(async () => {
      await new Promise((r) => setTimeout(r, 20));
    });
    expect(mockGetConfig).toHaveBeenCalledTimes(4);
    expect(stateOf("sleep_lane_picker")).toBe("state.on");

    // A reread that fails on its own is not retried either.
    view.rerender(
      <SearchSettingsSection
        contextId="ctx-1"
        {...access}
        sleepMode="edges_only"
      />,
    );
    await act(async () => {
      await new Promise((r) => setTimeout(r, 20));
    });
    expect(mockGetConfig).toHaveBeenCalledTimes(5);
  });
});

// #3245: the lane caps and the Sleep job switches take the context owner or
// a workspace owner/admin. The server says whether the caller may change
// them (`lane_settings_can_change`); an editor sees them disabled with one
// hint line, and the rest of the form saves without them.
describe("lane settings the caller may not change", () => {
  const RUNNING = {
    ...JOBS,
    user_facts_lane_rows: 5,
    user_facts_lane_chars: 4000,
    sleep_lane_picker: true,
    sleep_lane_questions: true,
    sleep_topic_bundles: "timeline",
    sleep_jobs_state: {
      sleep_lane_picker: "on",
      sleep_lane_questions: "on",
      sleep_topic_bundles: "on",
    },
  };

  function capInput(id: string): HTMLInputElement {
    return document.getElementById(id) as HTMLInputElement;
  }

  function laneControls() {
    return [
      capInput("user_facts_lane_rows").disabled,
      capInput("user_facts_lane_chars").disabled,
      picker().hasAttribute("disabled"),
      screen
        .getByRole("switch", { name: "questions.label" })
        .hasAttribute("disabled"),
      bundlesSelect().disabled,
    ];
  }

  it("shows the caps and the job controls disabled, with one hint each", async () => {
    await renderWith({ ...RUNNING, lane_settings_can_change: false });
    expect(laneControls()).toEqual([true, true, true, true, true]);
    expect(screen.getAllByText("userFactsLane.capsOwnerOnly")).toHaveLength(1);
    expect(screen.getAllByText("ownerOnly")).toHaveLength(1);
    // The lane switch and the other search settings stay the editor's.
    expect(laneSwitch().hasAttribute("disabled")).toBe(false);
    expect(
      (screen.getByLabelText("fetchFactorLabel") as HTMLInputElement).disabled,
    ).toBe(false);
  });

  it.each([[true], [undefined]])(
    "keeps them enabled, with no hint, when the server says %s",
    async (flag) => {
      const config: Record<string, unknown> = { ...RUNNING };
      if (flag !== undefined) config.lane_settings_can_change = flag;
      await renderWith(config);
      expect(laneControls()).toEqual([false, false, false, false, false]);
      expect(screen.queryByText("userFactsLane.capsOwnerOnly")).toBeNull();
      expect(screen.queryByText("ownerOnly")).toBeNull();
    },
  );

  it("saves the editor's other changes without the lane settings", async () => {
    await renderWith({ ...RUNNING, lane_settings_can_change: false });
    fireEvent.change(screen.getByLabelText("fetchFactorLabel"), {
      target: { value: "5" },
    });
    const body = await save();
    expect(body).toEqual({ ...STORED_FIELDS, fetch_factor: 5 });
  });

  it("never sends a lane setting staged before the server said no", async () => {
    // Staged while allowed; a reread (the caller was demoted meanwhile) says no.
    mockGetConfig.mockResolvedValueOnce({
      ...RUNNING,
      lane_settings_can_change: true,
    });
    mockGetConfig.mockResolvedValue({
      ...RUNNING,
      lane_settings_can_change: false,
    });
    const page = render(
      <SearchSettingsSection contextId="ctx-1" sleepMode="full" />,
    );
    await waitFor(() => expect(card()).toBeTruthy());
    fireEvent.click(picker());
    fireEvent.change(capInput("user_facts_lane_rows"), {
      target: { value: "7" },
    });
    page.rerender(
      <SearchSettingsSection contextId="ctx-1" sleepMode="edges_only" />,
    );
    await waitFor(() => expect(laneControls()[0]).toBe(true));
    fireEvent.change(screen.getByLabelText("fetchFactorLabel"), {
      target: { value: "5" },
    });
    const body = await save();
    expect(body).toEqual({ ...STORED_FIELDS, fetch_factor: 5 });
  });

  it("keeps Revert all and the answers: an editor may use them", async () => {
    vi.mocked(listLaneQuestions).mockResolvedValue({
      questions: [
        {
          memory_id: "m-1",
          question: "Is this about you?",
          about: "Likes tea",
          asked_at: null,
          expires_at: null,
        },
      ],
      count: 1,
    });
    await renderWith({ ...RUNNING, lane_settings_can_change: false });
    expect(
      await screen.findByRole("button", { name: "revert.button" }),
    ).toBeTruthy();
    expect(
      await screen.findByRole("button", {
        name: "ask.yesFor(about=Likes tea)",
      }),
    ).toBeTruthy();
  });
});

// #3245: a viewer reads no search config (the GET needs the editor role,
// as Revert all and the answers do), so neither is offered to a viewer.
describe("a caller the search config refuses", () => {
  it("is offered no Sleep job card, no Revert all and no answers", async () => {
    mockGetConfig.mockRejectedValue(new Error("403"));
    render(<SearchSettingsSection contextId="ctx-1" />);
    await waitFor(() => expect(screen.getByText("403")).toBeTruthy());
    expect(card()).toBeNull();
    expect(screen.queryByRole("button", { name: "revert.button" })).toBeNull();
    expect(listLaneDecisions).not.toHaveBeenCalled();
    expect(listLaneQuestions).not.toHaveBeenCalled();
  });
});
