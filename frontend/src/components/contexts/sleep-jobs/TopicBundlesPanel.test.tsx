/**
 * TopicBundlesPanel — the topic bundles Sleep built (#3245).
 *
 * Current and Stale are said in text; each bundle lists its members; "Load
 * more" passes the cursor and appends; empty and error states.
 */

import { describe, it, expect, beforeEach, afterEach, vi } from "vitest";
import {
  render,
  screen,
  cleanup,
  fireEvent,
  waitFor,
} from "@testing-library/react";
import type { TopicBundleListItem } from "@/lib/api/sleepJobs";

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

const mockList = vi.fn();
vi.mock("@/lib/api/sleepJobs", () => ({
  listTopicBundles: (...a: unknown[]) => mockList(...a),
}));

import { TopicBundlesPanel } from "./TopicBundlesPanel";

function bundle(id: string, current: boolean): TopicBundleListItem {
  return {
    bundle_id: id,
    type: "topic_bundle",
    derived: true,
    form: "timeline",
    built_at: "2026-01-05T00:00:00Z",
    current,
    similarity_threshold: 0.8,
    report_id: null,
    member_count: 2,
    total_items: 2,
    items: [
      {
        memory_id: `${id}-a`,
        date: "2026-01-01",
        type: "event",
        summary: `${id} first`,
      },
      {
        memory_id: `${id}-b`,
        date: "2026-01-04",
        type: "fact",
        summary: `${id} second`,
      },
    ],
  };
}

function page(bundles: TopicBundleListItem[], next: string | null = null) {
  return { context_id: "ctx-1", bundles, next_cursor: next };
}

beforeEach(() => {
  vi.clearAllMocks();
});

afterEach(() => cleanup());

describe("topic bundles", () => {
  it("lists bundles with Current or Stale in text and their members", async () => {
    mockList.mockResolvedValue(page([bundle("b1", true), bundle("b2", false)]));
    render(<TopicBundlesPanel contextId="ctx-1" reloadKey="k1" />);
    expect(await screen.findByText("bundlesList.current")).toBeTruthy();
    expect(screen.getByText("bundlesList.stale")).toBeTruthy();
    expect(screen.getByText("bundlesList.staleHint")).toBeTruthy();
    expect(screen.getByText("b1 first")).toBeTruthy();
    expect(screen.getByText("b2 second")).toBeTruthy();
    expect(
      screen.getAllByText("bundlesList.range(from=2026-01-01,to=2026-01-04)"),
    ).toHaveLength(2);
    expect(screen.getAllByText("bundlesList.items(count=2)")).toHaveLength(2);
    expect(mockList).toHaveBeenCalledWith("ctx-1", { limit: 20 });
  });

  it("each bundle row shows a chevron that turns when it opens", async () => {
    mockList.mockResolvedValue(page([bundle("b1", true)]));
    const { container } = render(
      <TopicBundlesPanel contextId="ctx-1" reloadKey="k1" />,
    );
    await screen.findByText("bundlesList.current");
    const details = container.querySelector("details");
    const summary = details?.querySelector("summary");
    // A flex summary has no native marker: the chevron replaces it.
    expect(summary?.className).toContain("list-none");
    const chevron = summary?.querySelector("svg.lucide-chevron-right");
    expect(chevron).not.toBeNull();
    expect(chevron?.getAttribute("aria-hidden")).toBe("true");
    expect(chevron?.getAttribute("class")).toContain("group-open:rotate-90");
    expect(details?.className).toContain("group");
  });

  it("Load more passes the cursor and appends", async () => {
    mockList
      .mockResolvedValueOnce(page([bundle("b1", true)], "b1"))
      .mockResolvedValueOnce(page([bundle("b2", true)]));
    render(<TopicBundlesPanel contextId="ctx-1" reloadKey="k1" />);
    fireEvent.click(
      await screen.findByRole("button", { name: "bundlesList.loadMore" }),
    );
    expect(await screen.findByText("b2 first")).toBeTruthy();
    expect(screen.getByText("b1 first")).toBeTruthy();
    expect(mockList).toHaveBeenLastCalledWith("ctx-1", {
      limit: 20,
      cursor: "b1",
    });
    expect(
      screen.queryByRole("button", { name: "bundlesList.loadMore" }),
    ).toBeNull();
  });

  it("shows an empty state", async () => {
    mockList.mockResolvedValue(page([]));
    render(<TopicBundlesPanel contextId="ctx-1" reloadKey="k1" />);
    expect(await screen.findByText("bundlesList.emptyTitle")).toBeTruthy();
  });

  it("shows a read error with a retry", async () => {
    mockList
      .mockRejectedValueOnce(new Error("Workspace locked"))
      .mockResolvedValueOnce(page([bundle("b1", true)]));
    render(<TopicBundlesPanel contextId="ctx-1" reloadKey="k1" />);
    expect((await screen.findByRole("alert")).textContent).toContain(
      "Workspace locked",
    );
    fireEvent.click(screen.getByRole("button", { name: "retry" }));
    expect(await screen.findByText("b1 first")).toBeTruthy();
  });

  it("a failed Load more is a destructive toast", async () => {
    mockList
      .mockResolvedValueOnce(page([bundle("b1", true)], "b1"))
      .mockRejectedValueOnce(new Error("Server error"));
    render(<TopicBundlesPanel contextId="ctx-1" reloadKey="k1" />);
    fireEvent.click(
      await screen.findByRole("button", { name: "bundlesList.loadMore" }),
    );
    await waitFor(() =>
      expect(mockToast).toHaveBeenCalledWith(
        expect.objectContaining({
          description: "Server error",
          variant: "destructive",
        }),
      ),
    );
  });
});
