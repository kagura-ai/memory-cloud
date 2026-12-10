/**
 * MemoriesTable (#3139): importance scale, no Scope column, quiet row actions.
 */
import { render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import { MemoriesTable } from "./MemoriesTable";
import type { MemoryListItem } from "@/lib/types/memory";

const stableT = (key: string) => key;

vi.mock("next-intl", () => ({
  useTranslations: () => stableT,
  useLocale: () => "en",
}));

function row(overrides: Partial<MemoryListItem>): MemoryListItem {
  return {
    id: "m1",
    summary: "A memory",
    type: "note",
    scope: "working",
    importance: 0.5,
    created_at: "2026-12-01T00:00:00Z",
    updated_at: "2026-12-01T00:00:00Z",
    location: null,
    ...overrides,
  };
}

function renderTable(memories: MemoryListItem[]) {
  return render(
    <MemoriesTable
      memories={memories}
      loading={false}
      onView={vi.fn()}
      onDelete={vi.fn()}
      page={1}
      pageSize={20}
      total={memories.length}
      onPageChange={vi.fn()}
    />,
  );
}

describe("MemoriesTable", () => {
  it("has no Scope column", () => {
    renderTable([row({ scope: "persistent" })]);
    expect(screen.queryByText("columnScope")).toBeNull();
    expect(screen.queryByText("scopePersistent")).toBeNull();
    expect(screen.queryByText("scopeWorking")).toBeNull();
  });

  it("labels importance on one scale without a red badge", () => {
    renderTable([
      row({ id: "a", importance: 0.9 }),
      row({ id: "b", importance: 0.6 }),
      row({ id: "c", importance: 0.1 }),
    ]);
    const high = screen.getByText("importanceHigh");
    expect(high).toHaveClass("text-primary");
    expect(high).not.toHaveClass("bg-destructive");
    expect(screen.getByText("importanceMedium")).toHaveClass("text-foreground");
    expect(screen.getByText("importanceLow")).toHaveClass(
      "text-muted-foreground",
    );
  });

  it("renders the delete action muted at rest", () => {
    renderTable([row({})]);
    const del = screen.getByRole("button", { name: "actionDelete" });
    expect(del).toHaveClass("text-muted-foreground");
    expect(del).toHaveClass("hover:text-destructive");
    expect(del.className).not.toMatch(/text-red-600/);
  });

  it("shows the type as plain text, not a code chip", () => {
    renderTable([row({ type: "decision" })]);
    expect(screen.getByText("decision").tagName).toBe("SPAN");
  });
});
