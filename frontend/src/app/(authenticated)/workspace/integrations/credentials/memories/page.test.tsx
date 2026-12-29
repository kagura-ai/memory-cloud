/**
 * The caller's memories that carry one connected app's `source_ref` (#3365).
 */

import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import ConnectedAppMemoriesPage from "./page";

const REF = "msrc_0123456789abcdefABCDEF";

const state = vi.hoisted(() => ({
  query: "",
  getMemories: vi.fn(),
  listGrants: vi.fn(),
}));
vi.mock("next/navigation", () => ({
  useSearchParams: () => new URLSearchParams(state.query),
}));
vi.mock("next-intl", () => ({
  useTranslations: () => (key: string, values?: Record<string, unknown>) =>
    values?.name ? `${key}:${values.name}` : key,
  useLocale: () => "en",
}));
vi.mock("@/lib/api/memory", () => ({
  getMemories: (...a: unknown[]) => state.getMemories(...a),
}));
vi.mock("@/lib/api/oauth-grants", () => ({
  listOAuthGrants: () => state.listGrants(),
}));
vi.mock("@/components/dashboard/WorkspacePageHeader", () => ({
  WorkspacePageHeader: () => null,
}));

function memory(id: string) {
  return {
    id,
    summary: `summary ${id}`,
    type: "note",
    scope: "persistent",
    importance: 0.5,
    created_at: "2026-10-01T00:00:00Z",
    updated_at: "2026-10-01T00:00:00Z",
    location: null,
  };
}

beforeEach(() => {
  state.query = `source_ref=${REF}`;
  state.getMemories.mockReset().mockResolvedValue({
    memories: [memory("one")],
    total: 1,
    has_more: false,
  });
  state.listGrants.mockReset().mockResolvedValue([
    {
      client_id: "c",
      client_name: "Claude",
      sources: [{ workspace_id: "ws-1", source_ref: REF }],
    },
  ]);
});

describe("connected app memories page (#3365)", () => {
  it("lists the caller's memories of the reference, whatever their context", async () => {
    render(<ConnectedAppMemoriesPage />);

    expect(await screen.findByText("summary one")).toBeInTheDocument();
    // Turns included: they carry the reference and count as the app's.
    expect(state.getMemories).toHaveBeenCalledTimes(1);
    expect(state.getMemories).toHaveBeenCalledWith({
      sourceRef: REF,
      includeTurns: true,
      limit: 50,
      offset: 0,
    });
    expect(await screen.findByText("titleFor:Claude")).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "back" })).toHaveAttribute(
      "href",
      "/workspace/integrations/credentials?tab=connected-apps",
    );
  });

  it.each(["", "source_ref=", "source_ref=unknown", "source_ref=msrc_short"])(
    "sends nothing for %j",
    (query) => {
      state.query = query;
      render(<ConnectedAppMemoriesPage />);
      expect(screen.getByText("invalidTitle")).toBeInTheDocument();
      expect(state.getMemories).not.toHaveBeenCalled();
      expect(state.listGrants).not.toHaveBeenCalled();
    },
  );

  it("pages through the list", async () => {
    state.getMemories.mockImplementation(
      async ({ offset }: { offset: number }) => ({
        memories: [memory(offset === 0 ? "one" : "two")],
        total: 51,
        has_more: offset === 0,
      }),
    );
    render(<ConnectedAppMemoriesPage />);

    await screen.findByText("summary one");
    expect(screen.getByText("paginationPrevious")).toBeDisabled();
    fireEvent.click(screen.getByText("paginationNext"));

    await screen.findByText("summary two");
    expect(state.getMemories).toHaveBeenLastCalledWith(
      expect.objectContaining({ offset: 50 }),
    );
    expect(screen.getByText("paginationNext")).toBeDisabled();
    fireEvent.click(screen.getByText("paginationPrevious"));
    await screen.findByText("summary one");
  });

  it("shows a load failure as a banner, not as an empty list", async () => {
    state.getMemories.mockRejectedValue(new Error("Network down"));
    render(<ConnectedAppMemoriesPage />);
    expect(await screen.findByText("Network down")).toBeInTheDocument();
    expect(screen.queryByText("emptyTitle")).not.toBeInTheDocument();
  });

  it("shows the list without the app's name when that is not found", async () => {
    state.getMemories.mockResolvedValue({
      memories: [],
      total: 0,
      has_more: false,
    });
    state.listGrants.mockRejectedValue(new Error("nope"));
    render(<ConnectedAppMemoriesPage />);
    expect(await screen.findByText("emptyTitle")).toBeInTheDocument();
    await waitFor(() => expect(state.listGrants).toHaveBeenCalled());
    expect(screen.getByText("title")).toBeInTheDocument();
  });
});
