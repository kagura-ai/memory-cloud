/**
 * LaneDecisionsPanel — Sleep's picks, the confirmed rows and "Revert all"
 * (#3245).
 *
 * Picked rows show the reason and the old type; confirmed rows the channel
 * and whether the answer is firm or relayed. "Revert all" asks first; the
 * relayed answers are taken back only when ticked (the box is offered when
 * the listed rows hold some, or when the confirmed rows are cut, since the
 * unlisted ones may). The open questions it withdraws are the ledger's
 * asked rows, counted whether or not the questions job runs. After a revert
 * the lists are read again; a 409 (a Sleep run holds the context) changes
 * nothing.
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

const ASKED = row({ memory_id: "m-5", state: "asked", prior_type: null });

/** Lane lists; nothing cut unless `more` says so. */
function lists(over: Partial<LaneLists> = {}): LaneLists {
  return {
    picked: [],
    confirmed: [],
    asked: [],
    more: { picked: false, confirmed: false, asked: false },
    ...over,
  };
}

function lane(
  data: LaneLists | null,
  error: unknown = null,
): SleepList<LaneLists> {
  return { data, error, loading: false, reload: vi.fn() };
}

function renderWith(data: LaneLists | null, options: { error?: unknown } = {}) {
  const list = lane(data, options.error ?? null);
  render(
    <LaneDecisionsPanel
      contextId="ctx-1"
      config={CONFIG}
      lane={list}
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
    renderWith(lists({ picked: PICKED, confirmed: [FIRM] }));
    expect(screen.getByText(/lane\.caps\(rows=2\)/)).toBeTruthy();
    expect(screen.getByText(/lane\.capsChars\(chars=4000\)/)).toBeTruthy();
    // One message joins the two sentences (no space after a Japanese "。").
    expect(
      screen.getByText(
        "lane.capsLine(caps=lane.caps(rows=2),chars=lane.capsChars(chars=4000))",
      ),
    ).toBeTruthy();
    expect(
      screen.getByText("lane.counts(picked=2,confirmed=1,asked=0)"),
    ).toBeTruthy();
  });

  it("picked rows show the reason, the old type and the date", () => {
    renderWith(lists({ picked: PICKED, confirmed: [] }));
    expect(screen.getByText("m-1")).toBeTruthy();
    expect(screen.getByText("reasons.preference")).toBeTruthy();
    expect(screen.getByText(/picked\.was\(type=event\)/)).toBeTruthy();
    expect(screen.getAllByText(/^picked\.at\(date=/)).toHaveLength(2);
    // An unknown reason code is shown as sent.
    expect(screen.getByText("brand_new")).toBeTruthy();
  });

  it("confirmed rows show the channel and firm or relayed", () => {
    renderWith(lists({ picked: [], confirmed: [FIRM, RELAYED] }));
    expect(screen.getByText("via.web")).toBeTruthy();
    expect(screen.getByText("confirmed.firm")).toBeTruthy();
    expect(screen.getByText("via.mcp")).toBeTruthy();
    expect(screen.getByText("confirmed.relayed")).toBeTruthy();
  });

  it("each row's id links to the memory in the memories tab", () => {
    const long = row({ memory_id: "0123456789abcdef-x/y" });
    renderWith(lists({ picked: [long], confirmed: [FIRM] }));
    const pickedLink = screen.getByRole("link", {
      name: "openMemory(id=01234567)",
    });
    expect(pickedLink.getAttribute("href")).toBe(
      "/workspace/contexts/ctx-1?tab=memories&memoryId=0123456789abcdef-x%2Fy",
    );
    // The full id stays visible as the link text.
    expect(pickedLink.textContent).toBe("0123456789abcdef-x/y");
    expect(
      screen
        .getByRole("link", { name: "openMemory(id=m-3)" })
        .getAttribute("href"),
    ).toBe("/workspace/contexts/ctx-1?tab=memories&memoryId=m-3");
  });

  it("says when the lists are cut", () => {
    renderWith(
      lists({
        picked: PICKED,
        more: { picked: true, confirmed: false, asked: false },
      }),
    );
    expect(screen.getByText("lane.truncated(count=200)")).toBeTruthy();
    // A cut list's count says there are more.
    expect(
      screen.getByText("lane.counts(picked=2+,confirmed=0,asked=0)"),
    ).toBeTruthy();
  });

  it("shows an empty state", () => {
    renderWith(lists());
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
  async function confirmRevert(tickRelayed = false, box?: string) {
    fireEvent.click(revertButton());
    await screen.findByText("revert.title");
    if (tickRelayed || box)
      fireEvent.click(
        screen.getByRole("checkbox", {
          name: box ?? "revert.includeRelayed(count=1)",
        }),
      );
    fireEvent.click(screen.getByRole("button", { name: "revert.confirm" }));
    await waitFor(() => expect(mockRevert).toHaveBeenCalledTimes(1));
  }

  it("asks first and sends include_relayed false by default", async () => {
    renderWith(lists({ picked: PICKED, confirmed: [RELAYED] }));
    await confirmRevert();
    expect(mockRevert).toHaveBeenCalledWith("ctx-1", false);
    await waitFor(() => expect(onChanged).toHaveBeenCalledTimes(1));
    expect(mockToast).toHaveBeenCalledWith(
      expect.objectContaining({ description: "revert.done(reverted=2)" }),
    );
  });

  it("sends include_relayed true when ticked and reports what was kept", async () => {
    mockRevert.mockResolvedValue({ reverted: 3, kept: 1 });
    renderWith(lists({ picked: PICKED, confirmed: [RELAYED] }));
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
    renderWith(lists({ picked: PICKED, confirmed: [FIRM] }));
    fireEvent.click(revertButton());
    await screen.findByText("revert.title");
    expect(screen.queryByRole("checkbox")).toBeNull();
  });

  it("is enabled for open questions alone, and counts them", () => {
    renderWith(lists({ confirmed: [FIRM], asked: [ASKED] }));
    expect(revertButton().hasAttribute("disabled")).toBe(false);
    expect(
      screen.getByText("lane.counts(picked=0,confirmed=1,asked=1)"),
    ).toBeTruthy();
  });

  it("a revert that only withdrew questions says so, not that nothing changed", async () => {
    mockRevert.mockResolvedValue({ reverted: 0, kept: 0 });
    renderWith(lists({ asked: [ASKED] }));
    await confirmRevert();
    await waitFor(() =>
      expect(mockToast).toHaveBeenCalledWith(
        expect.objectContaining({
          description: "revert.done(reverted=0) revert.withdrawn",
        }),
      ),
    );
  });

  it("offers the relayed box when the confirmed rows are cut, without a count", async () => {
    renderWith(
      lists({
        picked: PICKED,
        confirmed: [FIRM],
        more: { picked: false, confirmed: true, asked: false },
      }),
    );
    await confirmRevert(false, "revert.includeRelayedUncounted");
    expect(mockRevert).toHaveBeenCalledWith("ctx-1", true);
  });

  it("is enabled when the confirmed rows are cut, as unlisted relayed ones may exist", () => {
    renderWith(
      lists({
        confirmed: [FIRM],
        more: { picked: false, confirmed: true, asked: false },
      }),
    );
    expect(revertButton().hasAttribute("disabled")).toBe(false);
  });

  it("is disabled when only firm answers remain", () => {
    renderWith(lists({ picked: [], confirmed: [FIRM] }));
    expect(revertButton().hasAttribute("disabled")).toBe(true);
  });

  it("after a confirmed revert the focus lands on the lane heading", async () => {
    renderWith(lists({ picked: PICKED, confirmed: [RELAYED] }));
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
    renderWith(lists({ picked: PICKED, confirmed: [] }));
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
    renderWith(lists({ picked: PICKED, confirmed: [] }));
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
    renderWith(lists({ picked: PICKED, confirmed: [] }));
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
