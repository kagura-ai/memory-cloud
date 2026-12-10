import { describe, expect, it } from "vitest";
import { render, screen } from "@testing-library/react";
import { PageHeader } from "./PageHeader";

describe("PageHeader (#3138)", () => {
  it("keeps titleAddon outside the h1, so the heading name is the title alone", () => {
    render(
      <PageHeader
        title="Overview"
        titleAddon={<div data-testid="addon">Plan: L</div>}
      />,
    );
    const heading = screen.getByRole("heading", { level: 1, name: "Overview" });
    const addon = screen.getByTestId("addon");
    expect(heading).not.toContainElement(addon);
    expect(heading.parentElement).toContainElement(addon);
  });

  it("lets a long title shrink and wrap beside a titleAddon", () => {
    render(
      <PageHeader
        title="customer_support_knowledge_base_v2"
        titleAddon={<span>Pro</span>}
      />,
    );
    expect(screen.getByRole("heading", { level: 1 })).toHaveClass(
      "min-w-0",
      "break-words",
    );
  });

  it("renders the breadcrumb above the title row", () => {
    render(
      <PageHeader
        title="Context"
        breadcrumb={<nav aria-label="crumbs">Contexts</nav>}
      />,
    );
    const crumbs = screen.getByRole("navigation", { name: "crumbs" });
    const heading = screen.getByRole("heading", { level: 1 });
    expect(
      crumbs.compareDocumentPosition(heading) & Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();
  });

  it("stacks below sm and lets the title column and actions shrink and wrap", () => {
    render(<PageHeader title="Title" actions={<button>Export</button>} />);
    const heading = screen.getByRole("heading", { level: 1 });
    const titleColumn = heading.parentElement!;
    const row = titleColumn.parentElement!;
    expect(row).toHaveClass("flex-col", "sm:flex-row");
    expect(titleColumn).toHaveClass("min-w-0");
    expect(screen.getByRole("button", { name: "Export" }).parentElement).toHaveClass(
      "flex-wrap",
    );
    expect(heading).toHaveClass("text-2xl", "sm:text-3xl");
    expect(heading).not.toHaveClass("text-3xl");
  });

  it("merges a caller's margin without !important hacks", () => {
    const { container } = render(<PageHeader title="T" className="mb-3 sm:mb-3" />);
    const root = container.firstElementChild!;
    expect(root).toHaveClass("mb-3", "sm:mb-3");
    expect(root).not.toHaveClass("mb-6");
    expect(root).not.toHaveClass("sm:mb-8");
  });
});
