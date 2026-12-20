/**
 * LaneDecisionsPanel — Sleep's picks, the confirmed rows and "Revert all"
 * (#3245).
 *
 * Picked rows show the reason and the old type; confirmed rows the channel
 * and whether the answer is firm or relayed. "Revert all" asks first; the
 * relayed answers are taken back only when ticked (the box is offered only
 * when there are some). After a revert the lists are read again; a 409 (a
 * Sleep run holds the context) changes nothing.
 */

import { describe, it, expect, beforeEach, afterEach, vi } from "vitest";
import {
  render,
  screen,
  cleanup,
  fireEvent,
  waitFor,
} from "@testing-library/react";
import type { ContextSearchConfig } from "@/lib/api/contexts";
import type { LaneDecision } from "@/lib/api/sleepJobs";
import type { LaneLists, SleepList } from "./useSleepJobLists";

vi.mock("next-intl", () => ({
  useTranslations: () => (k: string, values?: Record<string, unknown>) =>
    values
      ? `${k}(${Object.entries(values)
          .map(([name, v]) => `${name}=${String(v)}`)
          .join(",")})`
      : k,
  useLocale: () => "en",
}));

const mockToast = vi.fn();
vi.mock("@/hooks/use-toast", () => ({
  useToast: () => ({ toast: mockToast }),
}));

vi.mock("@/contexts/AuthContext", () => ({
  useAuth: () => ({ user: { timezone: "UTC" } }),
}));

const mockRevert = vi.fn();
vi.mock("@/lib/api/sleepJobs", () => ({
  revertLaneDecisions: (...a: unknown[]) => mockRevert(...a),
}));

import { LaneDecisionsPanel } from "./LaneDecisionsPanel";

function row(over: Partial<LaneDecision>): LaneDecision {
  return {
    decision_id: "d-" + (over.memory_id ?? "m"),
    memory_id: "m",
    state: "picked",
    p: 0.9,
    reason: "preference",
    memory_type: "fact",
    prior_type: "event",
    judged_at: "2026-01-02T00:00:00Z",
    judged_report_id: null,
    judge_model: null,
    prompt_version: 1,
    applied_at: "2026-01-03T00:00:00Z",
    applied_report_id: null,
    answered_via: null,
    ...over,
  };
}

const PICKED = [
  row({ memory_id: "m-1" }),
  row({ memory_id: "m-2", reason: "brand_new", prior_type: null }),
];
const FIRM = row({
  memory_id: "m-3",
  state: "confirmed",
  answered_via: "web",
});
const RELAYED = row({
  memory_id: "m-4",
  state: "confirmed",
  answered_via: "mcp",
});

const CONFIG = {
  user_facts_lane_rows: null,
  user_facts_lane_chars: 4000,
} as unknown as ContextSearchConfig;

const onChanged = vi.fn();

function lane(
  data: LaneLists | null,
  error: unknown = null,
): SleepList<LaneLists> {
  return { data, error, loading: false, reload: vi.fn() };
}

function renderWith(
  data: LaneLists | null,
  options: { openQuestions?: number; error?: unknown } = {},
) {
  const list = lane(data, options.error ?? null);
  render(
    <LaneDecisionsPanel
      contextId="ctx-1"
      config={CONFIG}
      lane={list}
      openQuestions={options.openQuestions ?? 0}
      onChanged={onChanged}
    />,
  );
  return list;
}

function revertButton() {
  return screen.getByRole("button", { name: "revert.button" });
}

beforeEach(() => {
  vi.clearAllMocks();
  onChanged.mockResolvedValue(undefined);
  mockRevert.mockResolvedValue({ reverted: 2, kept: 0 });
});

afterEach(() => cleanup());

describe("lists", () => {
  it("shows the caps and the counts", () => {
    renderWith({ picked: PICKED, confirmed: [FIRM], truncated: false });
    expect(screen.getByText(/lane\.caps\(rows=2\)/)).toBeTruthy();
    expect(screen.getByText(/lane\.capsChars\(chars=4000\)/)).toBeTruthy();
    expect(screen.getByText("lane.counts(picked=2,confirmed=1)")).toBeTruthy();
  });

  it("picked rows show the reason, the old type and the date", () => {
    renderWith({ picked: PICKED, confirmed: [], truncated: false });
    expect(screen.getByText("m-1")).toBeTruthy();
    expect(screen.getByText("reasons.preference")).toBeTruthy();
    expect(screen.getByText(/picked\.was\(type=event\)/)).toBeTruthy();
    expect(screen.getAllByText(/^picked\.at\(date=/)).toHaveLength(2);
    // An unknown reason code is shown as sent.
    expect(screen.getByText("brand_new")).toBeTruthy();
  });

  it("confirmed rows show the channel and firm or relayed", () => {
    renderWith({ picked: [], confirmed: [FIRM, RELAYED], truncated: false });
    expect(screen.getByText("via.web")).toBeTruthy();
    expect(screen.getByText("confirmed.firm")).toBeTruthy();
    expect(screen.getByText("via.mcp")).toBeTruthy();
    expect(screen.getByText("confirmed.relayed")).toBeTruthy();
  });

  it("says when the lists are cut", () => {
    renderWith({ picked: PICKED, confirmed: [], truncated: true });
    expect(screen.getByText("lane.truncated(count=200)")).toBeTruthy();
  });

  it("shows an empty state", () => {
    renderWith({ picked: [], confirmed: [], truncated: false });
    expect(screen.getByText("lane.emptyTitle")).toBeTruthy();
    expect(revertButton().hasAttribute("disabled")).toBe(true);
  });

  it("shows a placeholder while the first read runs", () => {
    renderWith(null);
    expect(screen.queryByText(/lane\.counts/)).toBeNull();
    expect(revertButton().hasAttribute("disabled")).toBe(true);
  });

  it("shows a read error with a retry", () => {
    const list = renderWith(null, { error: new Error("Workspace locked") });
    expect(screen.getByRole("alert").textContent).toContain("Workspace locked");
    fireEvent.click(screen.getByRole("button", { name: "retry" }));
    expect(list.reload).toHaveBeenCalled();
  });
});

describe("revert all", () => {
  async function confirmRevert(tickRelayed = false) {
    fireEvent.click(revertButton());
    await screen.findByText("revert.title");
    if (tickRelayed)
      fireEvent.click(
        screen.getByRole("checkbox", {
          name: "revert.includeRelayed(count=1)",
        }),
      );
    fireEvent.click(screen.getByRole("button", { name: "revert.confirm" }));
    await waitFor(() => expect(mockRevert).toHaveBeenCalledTimes(1));
  }

  it("asks first and sends include_relayed false by default", async () => {
    renderWith({ picked: PICKED, confirmed: [RELAYED], truncated: false });
    await confirmRevert();
    expect(mockRevert).toHaveBeenCalledWith("ctx-1", false);
    await waitFor(() => expect(onChanged).toHaveBeenCalledTimes(1));
    expect(mockToast).toHaveBeenCalledWith(
      expect.objectContaining({ description: "revert.done(reverted=2)" }),
    );
  });

  it("sends include_relayed true when ticked and reports what was kept", async () => {
    mockRevert.mockResolvedValue({ reverted: 3, kept: 1 });
    renderWith({ picked: PICKED, confirmed: [RELAYED], truncated: false });
    await confirmRevert(true);
    expect(mockRevert).toHaveBeenCalledWith("ctx-1", true);
    await waitFor(() =>
      expect(mockToast).toHaveBeenCalledWith(
        expect.objectContaining({
          description: "revert.done(reverted=3) revert.kept(kept=1)",
        }),
      ),
    );
  });

  it("offers no relayed box without a relayed row", async () => {
    renderWith({ picked: PICKED, confirmed: [FIRM], truncated: false });
    fireEvent.click(revertButton());
    await screen.findByText("revert.title");
    expect(screen.queryByRole("checkbox")).toBeNull();
  });

  it("is enabled for open questions alone", () => {
    renderWith(
      { picked: [], confirmed: [FIRM], truncated: false },
      { openQuestions: 2 },
    );
    expect(revertButton().hasAttribute("disabled")).toBe(false);
  });

  it("is disabled when only firm answers remain", () => {
    renderWith({ picked: [], confirmed: [FIRM], truncated: false });
    expect(revertButton().hasAttribute("disabled")).toBe(true);
  });

  it("after a confirmed revert the focus lands on the lane heading", async () => {
    renderWith({ picked: PICKED, confirmed: [RELAYED], truncated: false });
    revertButton().focus();
    await confirmRevert(true);
    await waitFor(() => expect(onChanged).toHaveBeenCalledTimes(1));
    await waitFor(() =>
      expect(document.activeElement).toBe(
        screen.getByRole("heading", { name: "lane.title" }),
      ),
    );
  });

  it("a cancelled dialog gives the focus back to Revert all", async () => {
    renderWith({ picked: PICKED, confirmed: [], truncated: false });
    revertButton().focus();
    fireEvent.click(revertButton());
    await screen.findByText("revert.title");
    fireEvent.click(screen.getByRole("button", { name: "cancel" }));
    await waitFor(() => expect(document.activeElement).toBe(revertButton()));
    expect(mockRevert).not.toHaveBeenCalled();
  });

  it("a 409 says try again shortly and changes nothing", async () => {
    mockRevert.mockRejectedValue(
      Object.assign(new Error("busy"), { status: 409 }),
    );
    renderWith({ picked: PICKED, confirmed: [], truncated: false });
    await confirmRevert();
    await waitFor(() =>
      expect(mockToast).toHaveBeenCalledWith({ description: "revert.busy" }),
    );
    expect(onChanged).not.toHaveBeenCalled();
  });

  it("another error is a destructive toast and the lists are read again", async () => {
    mockRevert.mockRejectedValue(
      Object.assign(new Error("Forbidden"), { status: 403 }),
    );
    renderWith({ picked: PICKED, confirmed: [], truncated: false });
    await confirmRevert();
    await waitFor(() =>
      expect(mockToast).toHaveBeenCalledWith(
        expect.objectContaining({
          description: "Forbidden",
          variant: "destructive",
        }),
      ),
    );
    expect(onChanged).toHaveBeenCalledTimes(1);
  });
});
