/**
 * SearchSettingsSection — the user facts lane switch (#3014).
 *
 * A switch in the weights card with a one-sentence helper. A staged change
 * rides the save bar and is sent only when it differs from the stored value;
 * a backend that predates the field omits it, and the switch is then not shown
 * and nothing is sent. The search purposes neither set it nor follow it.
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
import en from "@/messages/en.json";
import ja from "@/messages/ja.json";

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

const mockInfo = { features: { byok: false } };
vi.mock("@/hooks/useSystemFeatures", () => ({
  isSystemInfoUnavailable: () => false,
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

const ON = {
  ...BASE,
  fusion: "auto",
  fusion_effective: "rrf",
  user_facts_lane: true,
};
const OFF = { ...ON, user_facts_lane: false };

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

function purposeSelect(): HTMLSelectElement {
  const found = (
    screen.queryAllByRole("combobox") as HTMLSelectElement[]
  ).filter((s) =>
    Array.from(s.options).some((o) => o.value === "conversation"),
  );
  expect(found).toHaveLength(1);
  return found[0];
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
});

afterEach(() => cleanup());

describe("user facts lane switch", () => {
  it("shows the stored value with its helper", async () => {
    await renderWith(ON);
    expect(laneSwitch().getAttribute("aria-checked")).toBe("true");
    expect(screen.getByText("userFactsLane.description")).toBeTruthy();
  });

  it("is off when stored off", async () => {
    await renderWith(OFF);
    expect(laneSwitch().getAttribute("aria-checked")).toBe("false");
  });

  it("is not shown by a backend that predates the field", async () => {
    await renderWith({ ...BASE, fusion: "auto", fusion_effective: "rrf" });
    expect(screen.queryByText("userFactsLane.label")).toBeNull();
    expect(
      screen.queryByRole("switch", { name: "userFactsLane.label" }),
    ).toBeNull();
  });

  it("stages a change on the save bar and sends it with the staged fields", async () => {
    await renderWith(OFF);
    fireEvent.click(laneSwitch());
    expect(
      await screen.findByText("unsavedFields(fields=unsavedFieldUserFacts)"),
    ).toBeTruthy();
    expect(mockUpdateConfig).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "saveChanges" }));
    await waitFor(() => expect(mockUpdateConfig).toHaveBeenCalledTimes(1));
    expect(mockUpdateConfig.mock.calls[0][1]).toEqual({
      ...STORED_FIELDS,
      user_facts_lane: true,
    });
  });

  it("switching back to the stored value clears the bar", async () => {
    await renderWith(ON);
    fireEvent.click(laneSwitch());
    expect(saveBar()).not.toBeNull();
    fireEvent.click(laneSwitch());
    await waitFor(() => expect(saveBar()).toBeNull());
  });

  it("an unchanged switch stays out of a save of other fields", async () => {
    await renderWith(ON);
    fireEvent.change(screen.getByLabelText("fetchFactorLabel"), {
      target: { value: "5" },
    });
    fireEvent.click(await screen.findByRole("button", { name: "saveChanges" }));
    await waitFor(() => expect(mockUpdateConfig).toHaveBeenCalledTimes(1));
    expect(mockUpdateConfig.mock.calls[0][1]).not.toHaveProperty(
      "user_facts_lane",
    );
  });

  it("does not change which purpose is shown", async () => {
    await renderWith(OFF);
    expect(purposeSelect().value).toBe("conversation");
    fireEvent.click(laneSwitch());
    expect(purposeSelect().value).toBe("conversation");
  });

  it("a purpose does not set the switch", async () => {
    await renderWith(OFF);
    fireEvent.change(purposeSelect(), { target: { value: "documents" } });
    expect(laneSwitch().getAttribute("aria-checked")).toBe("false");
    fireEvent.click(await screen.findByRole("button", { name: "saveChanges" }));
    await waitFor(() => expect(mockUpdateConfig).toHaveBeenCalledTimes(1));
    expect(mockUpdateConfig.mock.calls[0][1]).not.toHaveProperty(
      "user_facts_lane",
    );
  });
});

describe("user-fact mark plan note (#3076)", () => {
  const NOTE = "userFactsLane.markNotInPlan";

  it.each([
    ["on", ON],
    ["off", OFF],
  ])(
    "shows the note for state plan with the switch %s",
    async (_label, config) => {
      await renderWith({ ...config, user_fact_mark_state: "plan" });
      expect(screen.getByText(NOTE)).toBeTruthy();
      // The switch still works: nothing is disabled.
      expect(laneSwitch().hasAttribute("disabled")).toBe(false);
    },
  );

  it.each([["on"], ["off"], [null]])(
    "shows no note for state %s",
    async (state) => {
      await renderWith({ ...ON, user_fact_mark_state: state });
      expect(screen.queryByText(NOTE)).toBeNull();
    },
  );

  it("shows no note for a backend that omits the field", async () => {
    await renderWith(ON);
    expect(screen.queryByText(NOTE)).toBeNull();
  });
});

describe("user-fact mark checkbox (#3095)", () => {
  const LABEL = "userFactsLane.markLabel";

  function markBox(): HTMLElement {
    return screen.getByRole("checkbox", { name: LABEL });
  }

  // (guard) offered only where the mark is available.
  it("is not shown by a backend that omits the field", async () => {
    await renderWith({ ...ON, user_fact_mark_state: "on" });
    expect(screen.queryByRole("checkbox", { name: LABEL })).toBeNull();
  });

  it.each([["off"], ["plan"], [null]])(
    "is not shown for state %s",
    async (state) => {
      await renderWith({
        ...ON,
        user_fact_mark: "auto",
        user_fact_mark_state: state,
      });
      expect(screen.queryByRole("checkbox", { name: LABEL })).toBeNull();
      expect(screen.queryByText(LABEL)).toBeNull();
      if (state === "plan") {
        expect(screen.getByText("userFactsLane.markNotInPlan")).toBeTruthy();
      }
    },
  );

  it.each([
    ["auto", "on", "true"],
    ["off", "context_off", "false"],
  ])(
    "is shown for %s / %s with checked=%s",
    async (stored, state, checked) => {
      await renderWith({
        ...ON,
        user_fact_mark: stored,
        user_fact_mark_state: state,
      });
      expect(markBox().getAttribute("aria-checked")).toBe(checked);
      expect(screen.getByText("userFactsLane.markDescription")).toBeTruthy();
    },
  );

  // #3100: nothing is judged or sent while the lane is off, so a box there
  // (checked, disabled) would read as in effect when it is not.
  it.each([
    ["auto", "on"],
    ["off", "context_off"],
  ])(
    "is hidden while the lane is off (%s / %s); the lane description stays",
    async (stored, state) => {
      await renderWith({
        ...OFF,
        user_fact_mark: stored,
        user_fact_mark_state: state,
      });
      expect(screen.queryByRole("checkbox", { name: LABEL })).toBeNull();
      expect(screen.queryByText(LABEL)).toBeNull();
      expect(screen.queryByText("userFactsLane.markDescription")).toBeNull();
      expect(screen.getByText("userFactsLane.description")).toBeTruthy();
    },
  );

  it.each([
    ["auto", "on", "true"],
    ["off", "context_off", "false"],
  ])(
    "turning the lane on in the form shows it (stored %s / %s, checked=%s), enabled",
    async (stored, state, checked) => {
      await renderWith({
        ...OFF,
        user_fact_mark: stored,
        user_fact_mark_state: state,
      });
      fireEvent.click(laneSwitch());
      expect(markBox().getAttribute("aria-checked")).toBe(checked);
      expect(markBox().hasAttribute("disabled")).toBe(false);
      // Hiding it again changes nothing that is sent.
      fireEvent.click(laneSwitch());
      expect(screen.queryByRole("checkbox", { name: LABEL })).toBeNull();
      expect(saveBar()).toBeNull();
    },
  );

  it("turning the lane on and unchecking sends one PUT with both", async () => {
    mockUpdateConfig.mockResolvedValue({
      ...ON,
      user_fact_mark: "off",
      user_fact_mark_state: "context_off",
    });
    await renderWith({
      ...OFF,
      user_fact_mark: "auto",
      user_fact_mark_state: "on",
    });
    fireEvent.click(laneSwitch());
    expect(markBox().getAttribute("aria-checked")).toBe("true");
    fireEvent.click(markBox());
    expect(markBox().getAttribute("aria-checked")).toBe("false");
    expect(
      await screen.findByText(
        "unsavedFields(fields=unsavedFieldUserFacts, unsavedFieldUserFactMark)",
      ),
    ).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "saveChanges" }));
    await waitFor(() => expect(mockUpdateConfig).toHaveBeenCalledTimes(1));
    expect(mockUpdateConfig.mock.calls[0][1]).toEqual({
      ...STORED_FIELDS,
      user_facts_lane: true,
      user_fact_mark: "off",
    });
  });

  it("checking back to the stored value clears the bar; an unchanged box is not sent", async () => {
    await renderWith({
      ...ON,
      user_fact_mark: "auto",
      user_fact_mark_state: "on",
    });
    fireEvent.click(markBox());
    expect(saveBar()).not.toBeNull();
    fireEvent.click(markBox());
    await waitFor(() => expect(saveBar()).toBeNull());
    fireEvent.change(screen.getByLabelText("fetchFactorLabel"), {
      target: { value: "5" },
    });
    fireEvent.click(await screen.findByRole("button", { name: "saveChanges" }));
    await waitFor(() => expect(mockUpdateConfig).toHaveBeenCalledTimes(1));
    expect(mockUpdateConfig.mock.calls[0][1]).not.toHaveProperty(
      "user_fact_mark",
    );
  });

  it("turning the lane off in the form drops a staged change", async () => {
    await renderWith({
      ...ON,
      user_fact_mark: "auto",
      user_fact_mark_state: "on",
    });
    fireEvent.click(markBox());
    expect(markBox().getAttribute("aria-checked")).toBe("false");
    fireEvent.click(laneSwitch());
    expect(screen.queryByRole("checkbox", { name: LABEL })).toBeNull();
    expect(
      await screen.findByText("unsavedFields(fields=unsavedFieldUserFacts)"),
    ).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "saveChanges" }));
    await waitFor(() => expect(mockUpdateConfig).toHaveBeenCalledTimes(1));
    expect(mockUpdateConfig.mock.calls[0][1]).toEqual({
      ...STORED_FIELDS,
      user_facts_lane: false,
    });
  });

  it("hiding it keeps the stored value: turned on again it shows the stored value", async () => {
    await renderWith({
      ...ON,
      user_fact_mark: "auto",
      user_fact_mark_state: "on",
    });
    fireEvent.click(markBox());
    fireEvent.click(laneSwitch());
    fireEvent.click(laneSwitch());
    expect(markBox().getAttribute("aria-checked")).toBe("true");
    await waitFor(() => expect(saveBar()).toBeNull());
  });

  it.each([
    ["an answer without the field", {}],
    ["an answer with another value", { user_fact_mark: "auto" }],
  ])(
    "a save that sent the field and got %s says it was not stored",
    async (_label, answer) => {
      mockUpdateConfig.mockResolvedValue({ ...ON, ...answer });
      await renderWith({
        ...ON,
        user_fact_mark: "auto",
        user_fact_mark_state: "on",
      });
      fireEvent.click(markBox());
      fireEvent.click(
        await screen.findByRole("button", { name: "saveChanges" }),
      );
      await waitFor(() => expect(mockUpdateConfig).toHaveBeenCalledTimes(1));
      await waitFor(() => expect(mockToast).toHaveBeenCalledTimes(1));
      expect(mockToast).toHaveBeenCalledWith({
        title: "error",
        description: "userFactsLane.markNotStored",
        variant: "destructive",
      });
      // The config is loaded again.
      await waitFor(() => expect(mockGetConfig).toHaveBeenCalledTimes(2));
    },
  );

  it("a save whose answer carries the sent value says saved", async () => {
    mockUpdateConfig.mockResolvedValue({
      ...ON,
      user_fact_mark: "off",
      user_fact_mark_state: "context_off",
    });
    await renderWith({
      ...ON,
      user_fact_mark: "auto",
      user_fact_mark_state: "on",
    });
    fireEvent.click(markBox());
    fireEvent.click(await screen.findByRole("button", { name: "saveChanges" }));
    await waitFor(() => expect(mockToast).toHaveBeenCalledTimes(1));
    expect(mockToast).toHaveBeenCalledWith({
      title: "success",
      description: "configSaved",
    });
  });

  it("a save that did not send the field is not checked", async () => {
    // The default answer carries no user_fact_mark.
    await renderWith({
      ...ON,
      user_fact_mark: "auto",
      user_fact_mark_state: "on",
    });
    fireEvent.change(screen.getByLabelText("fetchFactorLabel"), {
      target: { value: "5" },
    });
    fireEvent.click(await screen.findByRole("button", { name: "saveChanges" }));
    await waitFor(() => expect(mockToast).toHaveBeenCalledTimes(1));
    expect(mockToast).toHaveBeenCalledWith({
      title: "success",
      description: "configSaved",
    });
  });
});

describe("user-fact mark catalog copy (#3100)", () => {
  it.each([
    ["en", en],
    ["ja", ja],
  ])("%s has no lane-off note for the checkbox", (_locale, catalog) => {
    expect(catalog.searchSettings.userFactsLane).not.toHaveProperty(
      "markNeedsLane",
    );
  });

  it("the texts about sending name the text and the check (#3323)", () => {
    for (const key of ["markSendsText", "markDescription"] as const) {
      expect(en.searchSettings.userFactsLane[key]).toContain(
        "the text of this context's memories is sent to the AI",
      );
      expect(ja.searchSettings.userFactsLane[key]).toContain(
        "このコンテキストの記憶の本文を判定用の AI に送ります",
      );
    }
  });

  it.each([
    ["en", en, /user facts lane|user-fact mark/i],
    ["ja", ja, /ユーザー事実/],
  ])("%s has no message with the former name (#3323)", (_l, catalog, former) => {
    expect(JSON.stringify(catalog)).not.toMatch(former);
  });
});

describe("the note about sending text before the switch is on (#3323)", () => {
  const SENDS = "userFactsLane.markSendsText";

  it("is shown while the switch is off and saving it on would send text", async () => {
    await renderWith({
      ...OFF,
      user_fact_mark: "auto",
      user_fact_mark_state: "on",
    });
    expect(screen.getByText(SENDS)).toBeTruthy();
    fireEvent.click(laneSwitch());
    expect(screen.queryByText(SENDS)).toBeNull();
    expect(screen.getByText("userFactsLane.markDescription")).toBeTruthy();
  });

  it.each([
    ["off", "context_off"],
    ["auto", "plan"],
    ["auto", "off"],
    ["auto", null],
  ])("is not shown for %s / %s", async (stored, state) => {
    await renderWith({
      ...OFF,
      user_fact_mark: stored,
      user_fact_mark_state: state,
    });
    expect(screen.getByText("userFactsLane.example")).toBeTruthy();
    expect(screen.queryByText(SENDS)).toBeNull();
  });

  it.each([
    ["auto", null, true],
    ["off", null, false],
    ["auto", "off", false],
    ["auto", undefined, false],
  ])("says it cannot tell for %s / %s: %s", async (stored, state, shown) => {
    await renderWith({
      ...OFF,
      user_fact_mark: stored,
      user_fact_mark_state: state,
    });
    expect(screen.queryByText("userFactsLane.markStateUnknown") !== null).toBe(
      shown,
    );
  });
});

describe("store_turns locks the lane and the mark (#3091)", () => {
  async function renderStoring(
    config: Record<string, unknown>,
    storeTurnsEnabled: boolean,
  ) {
    mockGetConfig.mockResolvedValue(config);
    const view = render(
      <SearchSettingsSection
        contextId="ctx-1"
        storeTurnsEnabled={storeTurnsEnabled}
      />,
    );
    await waitFor(() =>
      expect(screen.getByText("hybridSearchWeights")).toBeTruthy(),
    );
    return view;
  }

  const MARKED = { ...ON, user_fact_mark: "auto", user_fact_mark_state: "on" };

  function markBox(): HTMLElement {
    return screen.getByRole("checkbox", { name: "userFactsLane.markLabel" });
  }

  it("disables the lane switch and the mark checkbox with the hint", async () => {
    await renderStoring(MARKED, true);
    expect(laneSwitch()).toBeDisabled();
    expect(markBox()).toBeDisabled();
    expect(screen.getByText("laneLocked")).toBeTruthy();
  });

  it("leaves both enabled while the context does not store turns", async () => {
    await renderStoring(MARKED, false);
    expect(laneSwitch()).not.toBeDisabled();
    expect(markBox()).not.toBeDisabled();
    expect(screen.queryByText("laneLocked")).toBeNull();
  });

  it("reads the config again when store_turns is turned on (it turns the lane on)", async () => {
    const view = await renderStoring(OFF, false);
    expect(mockGetConfig).toHaveBeenCalledTimes(1);
    mockGetConfig.mockResolvedValue(ON);
    view.rerender(
      <SearchSettingsSection contextId="ctx-1" storeTurnsEnabled />,
    );
    await waitFor(() => expect(mockGetConfig).toHaveBeenCalledTimes(2));
    await waitFor(() =>
      expect(laneSwitch().getAttribute("aria-checked")).toBe("true"),
    );
  });
});
