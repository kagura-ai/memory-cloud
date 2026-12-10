import { describe, expect, it } from "vitest";
import { render, screen } from "@testing-library/react";
import {
  CategoryTabs,
  CategoryTabsList,
  CategoryTabsTrigger,
  Tabs,
  TabsList,
  TabsTrigger,
} from "./tabs";

// #3138: a long strip scrolls inside its own box with no visible scrollbar
// instead of widening the page at 390px, and the focus ring is drawn inset
// so the scroll box does not clip it.
describe("tab strips (#3138)", () => {
  it("TabsList scrolls sideways, start-aligned, without a scrollbar", () => {
    render(
      <Tabs defaultValue="a">
        <TabsList>
          <TabsTrigger value="a">A</TabsTrigger>
          <TabsTrigger value="b">B</TabsTrigger>
        </TabsList>
      </Tabs>,
    );
    const list = screen.getByRole("tablist");
    expect(list).toHaveClass("max-w-full", "overflow-x-auto", "justify-start", "scrollbar-none");
    expect(list).not.toHaveClass("justify-center");
    const tab = screen.getByRole("tab", { name: "A" });
    expect(tab).toHaveClass("shrink-0", "focus-visible:ring-inset");
    expect(tab).not.toHaveClass("focus-visible:ring-offset-2");
  });

  it("CategoryTabsList scrolls sideways and its triggers do not shrink", () => {
    render(
      <CategoryTabs defaultValue="a">
        <CategoryTabsList>
          <CategoryTabsTrigger value="a">A</CategoryTabsTrigger>
        </CategoryTabsList>
      </CategoryTabs>,
    );
    expect(screen.getByRole("tablist")).toHaveClass(
      "max-w-full",
      "overflow-x-auto",
      "scrollbar-none",
    );
    expect(screen.getByRole("tab", { name: "A" })).toHaveClass(
      "shrink-0",
      "focus-visible:ring-inset",
    );
  });

  it("CategoryTabs underline stays inside the clipped scroll box", () => {
    render(
      <CategoryTabs defaultValue="a">
        <CategoryTabsList>
          <CategoryTabsTrigger value="a">A</CategoryTabsTrigger>
        </CategoryTabsList>
      </CategoryTabs>,
    );
    const list = screen.getByRole("tablist");
    expect(list).toHaveClass("items-stretch", "shadow-[inset_0_-1px_0_hsl(var(--border))]");
    expect(list).not.toHaveClass("border-b");
    const tab = screen.getByRole("tab", { name: "A" });
    expect(tab).toHaveClass("border-b-2", "data-[state=active]:border-primary");
    expect(tab).not.toHaveClass("-mb-px");
  });

  it("a caller's flex-wrap still wins over the scroll default", () => {
    render(
      <Tabs defaultValue="a">
        <TabsList className="h-auto flex-wrap">
          <TabsTrigger value="a">A</TabsTrigger>
        </TabsList>
      </Tabs>,
    );
    const list = screen.getByRole("tablist");
    expect(list).toHaveClass("flex-wrap", "h-auto");
    expect(list).not.toHaveClass("h-9");
  });
});
