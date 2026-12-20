/**
 * SleepJobsSection — the experimental Sleep job switches (#3245).
 *
 * Each control carries the Experimental badge and one helper line, and a
 * state line from the server's `sleep_jobs_state` (or `lane_off` from the
 * form). A control that cannot take effect cannot be turned on; one stored on
 * while blocked can still be turned off. Changes go to `onChange` (the
 * search settings' save bar sends them).
 *
 * The Radix select is swapped for a native one (jsdom has no pointer events).
 */

import type { ReactNode } from "react";
import { describe, it, expect, beforeEach, afterEach, vi } from "vitest";
import {
  render,
  screen,
  cleanup,
  fireEvent,
  waitFor,
  within,
} from "@testing-library/react";
import type { ContextSearchConfig } from "@/lib/api/contexts";

vi.mock("next-intl", () => ({
  useTranslations: () => (k: string, values?: Record<string, unknown>) =>
    values
      ? `${k}(${Object.entries(values)
          .map(([name, v]) => `${name}=${String(v)}`)
          .join(",")})`
      : k,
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
      aria-label="bundles.label"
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
  SelectItem: ({
    value,
    disabled,
    children,
  }: {
    value: string;
    disabled?: boolean;
    children: ReactNode;
  }) => (
    <option value={value} disabled={disabled}>
      {children}
    </option>
  ),
}));

const mockListDecisions = vi.fn();
const mockListQuestions = vi.fn();
const mockListBundles = vi.fn();
const mockRevert = vi.fn();
const mockAnswer = vi.fn();
vi.mock("@/lib/api/sleepJobs", () => ({
  listLaneDecisions: (...a: unknown[]) => mockListDecisions(...a),
  listLaneQuestions: (...a: unknown[]) => mockListQuestions(...a),
  listTopicBundles: (...a: unknown[]) => mockListBundles(...a),
  revertLaneDecisions: (...a: unknown[]) => mockRevert(...a),
  answerLaneQuestion: (...a: unknown[]) => mockAnswer(...a),
}));

vi.mock("@/hooks/use-toast", () => ({
  useToast: () => ({ toast: vi.fn() }),
}));

vi.mock("@/contexts/AuthContext", () => ({
  useAuth: () => ({ user: { timezone: "UTC" } }),
}));

import { SleepJobsSection } from "./SleepJobsSection";

const STORED = {
  context_id: "ctx-1",
  user_facts_lane: true,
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
  updated_at: "2026-01-01T00:00:00Z",
} as unknown as ContextSearchConfig;

const onChange = vi.fn();

function renderWith(
  config: Partial<ContextSearchConfig>,
  options: {
    values?: Partial<ContextSearchConfig>;
    laneOn?: boolean;
    dirty?: Record<string, boolean>;
  } = {},
) {
  const stored = { ...STORED, ...config } as ContextSearchConfig;
  render(
    <SleepJobsSection
      contextId="ctx-1"
      config={stored}
      values={{
        sleep_lane_picker: stored.sleep_lane_picker,
        sleep_lane_questions: stored.sleep_lane_questions,
        sleep_topic_bundles: stored.sleep_topic_bundles,
        ...options.values,
      }}
      laneOn={options.laneOn ?? true}
      dirty={options.dirty ?? {}}
      saving={false}
      onChange={onChange}
    />,
  );
}

function picker() {
  return screen.getByRole("switch", { name: "picker.label" });
}
function questions() {
  return screen.getByRole("switch", { name: "questions.label" });
}
/** The text of one control's state line. */
function stateText(field: string) {
  return document.getElementById(`${field}-state`)?.textContent ?? null;
}
function bundles() {
  return screen.getByRole("combobox", {
    name: "bundles.label",
  }) as HTMLSelectElement;
}

beforeEach(() => {
  vi.clearAllMocks();
  mockListDecisions.mockResolvedValue({ decisions: [], next_cursor: null });
  mockListQuestions.mockResolvedValue({ questions: [], count: 0 });
  mockListBundles.mockResolvedValue({
    context_id: "ctx-1",
    bundles: [],
    next_cursor: null,
  });
});

afterEach(() => cleanup());

describe("job controls", () => {
  it("each control has the Experimental badge and its helper", () => {
    renderWith({});
    // The card title and the three controls.
    expect(screen.getAllByText("experimentalBadge")).toHaveLength(4);
    for (const key of ["picker", "questions", "bundles"]) {
      expect(screen.getByText(`${key}.label`)).toBeTruthy();
      expect(screen.getByText(`${key}.helper`)).toBeTruthy();
    }
    expect(picker().getAttribute("aria-describedby")).toContain(
      "sleep_lane_picker-helper",
    );
  });

  it("shows only the controls the backend reports", () => {
    renderWith({ sleep_lane_questions: undefined });
    expect(screen.queryByText("questions.label")).toBeNull();
    expect(screen.getByText("picker.label")).toBeTruthy();
  });

  it("stages a switch through onChange", () => {
    renderWith({});
    fireEvent.click(picker());
    expect(onChange).toHaveBeenCalledWith({ sleep_lane_picker: true });
    fireEvent.click(questions());
    expect(onChange).toHaveBeenCalledWith({ sleep_lane_questions: true });
  });

  it("stages the bundles setting through onChange", () => {
    renderWith({});
    fireEvent.change(bundles(), { target: { value: "timeline" } });
    expect(onChange).toHaveBeenCalledWith({ sleep_topic_bundles: "timeline" });
  });

  it("stacks the bundles select under its label, as the fusion select", () => {
    // Beside the helper it squeezed the helper into a narrow column on a
    // phone; the switches stay beside theirs.
    renderWith({});
    const helper = screen.getByText("bundles.helper");
    expect(
      bundles().compareDocumentPosition(helper) &
        Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();
    const pickerHelper = screen.getByText("picker.helper");
    expect(
      picker().compareDocumentPosition(pickerHelper) &
        Node.DOCUMENT_POSITION_PRECEDING,
    ).toBeTruthy();
  });

  it("shows a stored qa without offering it", () => {
    renderWith({
      sleep_topic_bundles: "qa",
      sleep_jobs_state: {
        sleep_lane_picker: "off",
        sleep_lane_questions: "off",
        sleep_topic_bundles: "on",
      },
    });
    expect(bundles().value).toBe("qa");
    const qa = within(bundles()).getByRole("option", { name: "bundles.qa" });
    expect((qa as HTMLOptionElement).disabled).toBe(true);
  });

  it("marks a staged control unsaved", () => {
    renderWith({}, { dirty: { sleep_lane_picker: true } });
    expect(screen.getAllByText("unsavedBadge")).toHaveLength(1);
  });

  it.each([
    ["deployment_off"],
    ["sleep_off"],
    ["not_private"],
    ["not_writable"],
  ])(
    "a switch stored on with state %s shows the reason and stays operable both ways until saved",
    (state) => {
      renderWith(
        {
          sleep_lane_picker: true,
          sleep_jobs_state: {
            sleep_lane_picker: state as "sleep_off",
            sleep_lane_questions: "off",
            sleep_topic_bundles: "off",
          },
        },
        {},
      );
      expect(stateText("sleep_lane_picker")).toBe(`state.${state}`);
      expect(picker().hasAttribute("disabled")).toBe(false);
      cleanup();
      renderWith(
        {
          sleep_lane_picker: true,
          sleep_jobs_state: {
            sleep_lane_picker: state as "sleep_off",
            sleep_lane_questions: "off",
            sleep_topic_bundles: "off",
          },
        },
        { values: { sleep_lane_picker: false } },
      );
      expect(stateText("sleep_lane_picker")).toBe(`state.${state}`);
      // Staged off by mistake: it can be put back on without discarding
      // every other staged change.
      expect(picker().hasAttribute("disabled")).toBe(false);
    },
  );

  it("an off lane job reads not_private from the other lane job and cannot be turned on", () => {
    renderWith({
      sleep_lane_picker: true,
      sleep_jobs_state: {
        sleep_lane_picker: "not_private",
        sleep_lane_questions: "off",
        sleep_topic_bundles: "off",
      },
    });
    expect(screen.getAllByText("state.not_private")).toHaveLength(2);
    expect(picker().hasAttribute("disabled")).toBe(false);
    expect(questions().hasAttribute("disabled")).toBe(true);
    expect(questions().getAttribute("aria-describedby")).toContain(
      "sleep_lane_questions-state",
    );
    expect(bundles().disabled).toBe(false);
  });

  it("sleep_off on the bundles blocks the off lane switches too", () => {
    renderWith({
      sleep_topic_bundles: "timeline",
      sleep_jobs_state: {
        sleep_lane_picker: "off",
        sleep_lane_questions: "off",
        sleep_topic_bundles: "sleep_off",
      },
    });
    expect(screen.getAllByText("state.sleep_off")).toHaveLength(3);
    expect(picker().hasAttribute("disabled")).toBe(true);
    expect(questions().hasAttribute("disabled")).toBe(true);
    expect(bundles().disabled).toBe(false);
  });

  it("a blocked bundles setting stored on can be set off and back on", () => {
    const config = {
      sleep_topic_bundles: "timeline" as const,
      sleep_jobs_state: {
        sleep_lane_picker: "off" as const,
        sleep_lane_questions: "off" as const,
        sleep_topic_bundles: "sleep_off" as const,
      },
    };
    renderWith(config);
    expect(stateText("sleep_topic_bundles")).toBe("state.sleep_off");
    expect(bundles().disabled).toBe(false);
    cleanup();
    renderWith(config, { values: { sleep_topic_bundles: "off" } });
    expect(bundles().disabled).toBe(false);
  });

  it("the lane off in the form blocks the lane jobs, not the bundles", () => {
    renderWith({}, { laneOn: false });
    expect(screen.getAllByText("state.lane_off")).toHaveLength(2);
    expect(picker().hasAttribute("disabled")).toBe(true);
    expect(questions().hasAttribute("disabled")).toBe(true);
    expect(bundles().disabled).toBe(false);
  });

  it("an unknown state says so and leaves the controls enabled", () => {
    renderWith({ sleep_jobs_state: null });
    expect(screen.getAllByText("state.unknown")).toHaveLength(3);
    expect(picker().hasAttribute("disabled")).toBe(false);
  });

  it("a running job says it is on", () => {
    renderWith({
      sleep_lane_picker: true,
      sleep_jobs_state: {
        sleep_lane_picker: "on",
        sleep_lane_questions: "off",
        sleep_topic_bundles: "off",
      },
    });
    expect(screen.getByText("state.on")).toBeTruthy();
  });

  it("keeps the empty state line in the accessibility tree, so a change is announced", () => {
    renderWith({});
    const region = document.getElementById("sleep_lane_picker-state");
    expect(region).not.toBeNull();
    expect(region?.getAttribute("role")).toBe("status");
    expect(region?.textContent).toBe("");
    // display:none (or visibility:hidden) while empty would take the region
    // out of the tree, and its first text would not be read.
    const classes = region?.className.split(/\s+/) ?? [];
    for (const hiding of [
      "hidden",
      "empty:hidden",
      "invisible",
      "empty:invisible",
    ])
      expect(classes).not.toContain(hiding);
    expect(region?.hasAttribute("aria-hidden")).toBe(false);
  });

  it("a switch staged on says the state follows the save", () => {
    renderWith({}, { values: { sleep_lane_questions: true } });
    expect(screen.getByText("state.afterSave")).toBeTruthy();
  });
});

describe("lists", () => {
  it("reads the picked, confirmed and asked rows on mount", async () => {
    renderWith({});
    await waitFor(() => expect(mockListDecisions).toHaveBeenCalledTimes(3));
    for (const state of ["picked", "confirmed", "asked"])
      expect(mockListDecisions).toHaveBeenCalledWith("ctx-1", {
        state,
        limit: 200,
      });
    expect(await screen.findByText("lane.emptyTitle")).toBeTruthy();
  });

  it("reads the topic bundles only when the field is reported", async () => {
    renderWith({});
    expect(await screen.findByText("bundlesList.emptyTitle")).toBeTruthy();
    expect(mockListBundles).toHaveBeenCalledWith("ctx-1", { limit: 20 });
    cleanup();
    vi.clearAllMocks();
    renderWith({ sleep_topic_bundles: undefined });
    await waitFor(() => expect(mockListDecisions).toHaveBeenCalled());
    expect(mockListBundles).not.toHaveBeenCalled();
    expect(screen.queryByText("bundlesList.title")).toBeNull();
  });

  // The route lists the questions while the switch is stored on with the
  // deployment switch on, the lane on and the context private to its
  // creator, whatever the Sleep mode and whether the creator can still write
  // there (lane_questions._job_on).
  it.each([
    [false, "off"],
    [true, "deployment_off"],
    [true, "lane_off"],
    [true, "not_private"],
  ] as const)(
    "does not read the questions when stored %s and reading %s",
    async (stored, state) => {
      renderWith({
        sleep_lane_questions: stored,
        sleep_jobs_state: {
          sleep_lane_picker: "off",
          sleep_lane_questions: state,
          sleep_topic_bundles: "off",
        },
      });
      await waitFor(() => expect(mockListDecisions).toHaveBeenCalledTimes(3));
      expect(mockListQuestions).not.toHaveBeenCalled();
      expect(screen.queryByText("ask.title")).toBeNull();
    },
  );

  it.each([["on"], ["sleep_off"], ["not_writable"], [null]] as const)(
    "reads and lists the questions of a switch stored on reading %s",
    async (state) => {
      mockListQuestions.mockResolvedValue({
        questions: [
          {
            memory_id: "m-1",
            question: "Is this about you?",
            about: "Lives in Kyoto",
            asked_at: null,
            expires_at: null,
          },
        ],
        count: 1,
      });
      renderWith({
        sleep_lane_questions: true,
        sleep_jobs_state:
          state === null
            ? null
            : {
                sleep_lane_picker: "off",
                sleep_lane_questions: state,
                sleep_topic_bundles: "off",
              },
      });
      expect(await screen.findByText("Lives in Kyoto")).toBeTruthy();
      expect(mockListQuestions).toHaveBeenCalledWith("ctx-1");
      expect(
        screen.getByRole("button", {
          name: "ask.yesFor(about=Lives in Kyoto)",
        }),
      ).toBeTruthy();
    },
  );

  it("Revert all can withdraw questions left while the questions job is off", async () => {
    mockListDecisions.mockImplementation(
      async (_ctx: string, { state }: { state: string }) => ({
        decisions:
          state === "asked"
            ? [{ decision_id: "d-a", memory_id: "m-a", state: "asked" }]
            : [],
        next_cursor: null,
      }),
    );
    renderWith({});
    const button = screen.getByRole("button", { name: "revert.button" });
    await waitFor(() => expect(button.hasAttribute("disabled")).toBe(false));
    expect(mockListQuestions).not.toHaveBeenCalled();
  });

  it("reads the lists again after a save", async () => {
    const props = {
      contextId: "ctx-1",
      values: {},
      laneOn: true,
      dirty: {},
      saving: false,
      onChange,
    };
    const { rerender } = render(
      <SleepJobsSection {...props} config={STORED} />,
    );
    await waitFor(() => expect(mockListDecisions).toHaveBeenCalledTimes(3));
    rerender(
      <SleepJobsSection
        {...props}
        config={{ ...STORED, updated_at: "2026-01-02T00:00:00Z" }}
      />,
    );
    await waitFor(() => expect(mockListDecisions).toHaveBeenCalledTimes(6));
  });
});

describe("refresh after a revert or an answer", () => {
  const ASKING = {
    sleep_lane_questions: true,
    sleep_jobs_state: {
      sleep_lane_picker: "on",
      sleep_lane_questions: "on",
      sleep_topic_bundles: "off",
    },
  } as Partial<ContextSearchConfig>;

  const QUESTION = {
    memory_id: "m-q",
    question: "Is this about you?",
    about: "Lives in Kyoto",
    asked_at: null,
    expires_at: null,
  };

  function pick(memoryId: string, state: string, via: string | null = null) {
    return {
      decision_id: `d-${memoryId}`,
      memory_id: memoryId,
      state,
      p: 0.9,
      reason: "preference",
      memory_type: "fact",
      prior_type: "preference",
      judged_at: "2026-01-02T00:00:00Z",
      judged_report_id: null,
      judge_model: null,
      prompt_version: 1,
      applied_at: "2026-01-03T00:00:00Z",
      applied_report_id: null,
      answered_via: via,
    };
  }

  it("a recorded Yes reads the ledger, the questions and the bundles again", async () => {
    mockListQuestions
      .mockResolvedValueOnce({ questions: [QUESTION], count: 1 })
      .mockResolvedValue({ questions: [], count: 0 });
    mockAnswer.mockResolvedValue("recorded");
    renderWith(ASKING);
    await screen.findByText("Lives in Kyoto");
    await waitFor(() => expect(mockListBundles).toHaveBeenCalledTimes(1));
    expect(mockListDecisions).toHaveBeenCalledTimes(3);

    fireEvent.click(
      screen.getByRole("button", { name: "ask.yesFor(about=Lives in Kyoto)" }),
    );

    await waitFor(() =>
      expect(screen.queryByText("Lives in Kyoto")).toBeNull(),
    );
    expect(mockAnswer).toHaveBeenCalledWith("ctx-1", "m-q", "yes");
    expect(mockListQuestions).toHaveBeenCalledTimes(2);
    expect(mockListDecisions).toHaveBeenCalledTimes(6);
    await waitFor(() => expect(mockListBundles).toHaveBeenCalledTimes(2));
    expect(await screen.findByText("ask.emptyTitle")).toBeTruthy();
  });

  it.each([
    ["without", false],
    ["with", true],
  ] as const)(
    "Revert all %s the relayed answers reads every list again",
    async (_label, tick) => {
      let reverted = false;
      mockListDecisions.mockImplementation(
        async (_ctx: string, { state }: { state: string }) => ({
          decisions: reverted
            ? []
            : state === "picked"
              ? [pick("m-picked", "picked")]
              : state === "confirmed"
                ? [pick("m-relayed", "confirmed", "mcp")]
                : [pick("m-q", "asked")],
          next_cursor: null,
        }),
      );
      mockListQuestions
        .mockResolvedValueOnce({ questions: [QUESTION], count: 1 })
        .mockResolvedValue({ questions: [], count: 0 });
      mockRevert.mockImplementation(async () => {
        reverted = true;
        return { reverted: 1, kept: tick ? 0 : 1 };
      });
      renderWith(ASKING);
      expect(await screen.findByText("m-picked")).toBeTruthy();
      await screen.findByText("Lives in Kyoto");
      await waitFor(() => expect(mockListBundles).toHaveBeenCalledTimes(1));

      fireEvent.click(screen.getByRole("button", { name: "revert.button" }));
      await screen.findByText("revert.title");
      if (tick)
        fireEvent.click(
          screen.getByRole("checkbox", {
            name: "revert.includeRelayed(count=1)",
          }),
        );
      fireEvent.click(screen.getByRole("button", { name: "revert.confirm" }));

      await waitFor(() => expect(screen.queryByText("m-picked")).toBeNull());
      expect(mockRevert).toHaveBeenCalledWith("ctx-1", tick);
      expect(mockListDecisions).toHaveBeenCalledTimes(6);
      expect(mockListQuestions).toHaveBeenCalledTimes(2);
      await waitFor(() =>
        expect(screen.queryByText("Lives in Kyoto")).toBeNull(),
      );
      await waitFor(() => expect(mockListBundles).toHaveBeenCalledTimes(2));
    },
  );
});
