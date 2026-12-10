import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { NextIntlClientProvider } from "next-intl";
import { beforeEach, describe, expect, it, vi } from "vitest";
import en from "@/messages/en.json";
import ja from "@/messages/ja.json";
import { GettingStarted, guideStartsOpen } from "./GettingStarted";

const recall = vi.hoisted(() => vi.fn());
vi.mock("@/lib/api/memory", () => ({ recallMemories: recall }));
const contexts = [{ id: "c1", name: "Team", display_name: null }, { id: "c2", name: "Launch", display_name: null }];
function guide(scope: string, locale: "en" | "ja" = "en", options = contexts) {
  return <NextIntlClientProvider locale={locale} messages={locale === "en" ? en : ja}>
    <GettingStarted key={scope} scope={scope} owner={false} contexts={options} />
  </NextIntlClientProvider>;
}
beforeEach(() => { localStorage.clear(); recall.mockReset(); });
describe("getting started for an invited workspace member", () => {
  it("recalls only in the selected accessible context without a practice write", async () => {
    recall.mockResolvedValue({ results: [{ memory_id: "m1", summary: "Decided on Friday" }] });
    render(guide("a", "ja"));
    fireEvent.click(screen.getByRole("combobox", { name: ja.gettingStarted.choose }));
    fireEvent.click(await screen.findByRole("option", { name: "Launch" }));
    fireEvent.change(screen.getByLabelText(ja.gettingStarted.queryLabel), { target: { value: "when" } });
    fireEvent.click(screen.getByRole("button", { name: ja.gettingStarted.find }));
    expect(await screen.findByText("Decided on Friday")).toBeInTheDocument();
    expect(recall).toHaveBeenCalledWith({ query: "when", k: 3, filters: { context_id: "c2" } });
    expect(screen.queryByRole("button", { name: ja.gettingStarted.practice })).toBeNull();
    fireEvent.click(screen.getByRole("combobox", { name: ja.gettingStarted.choose }));
    fireEvent.click(await screen.findByRole("option", { name: "Team" }));
    expect(screen.queryByText("Decided on Friday")).toBeNull();
  });
  it("scopes skip and replay to the current user and workspace", async () => {
    const page = render(guide("u1:ws1"));
    fireEvent.click(screen.getByText(en.gettingStarted.skip));
    expect(screen.getByRole("button", { name: en.gettingStarted.show })).toHaveFocus();
    page.rerender(guide("u2:ws1")); expect(screen.getByText(en.gettingStarted.intro)).toBeInTheDocument();
    page.rerender(guide("u1:ws2")); expect(screen.getByText(en.gettingStarted.intro)).toBeInTheDocument();
    page.rerender(guide("u1:ws1")); expect(screen.queryByText(en.gettingStarted.intro)).toBeNull();
    fireEvent.click(screen.getByRole("button", {name: en.gettingStarted.show}));
    await waitFor(() => expect(screen.getByText(en.gettingStarted.intro)).toBeInTheDocument());
  });
  it("offers connection or access guidance when no context is available", () => {
    render(guide("u:empty", "en", []));
    expect(screen.getByText(en.gettingStarted.noContexts)).toBeInTheDocument();
    expect(screen.getByText(en.gettingStarted.noContextsTitle)).toBeInTheDocument();
    expect(screen.getByRole("link", { name: en.integrationEntry.tasks.client.title })).toHaveAttribute("href", "/workspace/integrations#mcp-connection");
    expect(screen.queryByRole("button", { name: en.gettingStarted.find })).toBeNull();
    expect(recall).not.toHaveBeenCalled();
  });
  it("reports a failed search as an alert and no matches as an empty state", async () => {
    recall.mockRejectedValueOnce(new Error("offline")).mockResolvedValueOnce({ results: [] });
    render(guide("u:search"));
    fireEvent.change(screen.getByLabelText(en.gettingStarted.queryLabel), { target: { value: "launch" } });
    fireEvent.click(screen.getByRole("button", { name: en.gettingStarted.find }));
    expect(await screen.findByRole("alert")).toHaveTextContent(en.gettingStarted.searchFailed);
    fireEvent.click(screen.getByRole("button", { name: en.gettingStarted.find }));
    expect(await screen.findByText(en.gettingStarted.noHitsTitle)).toBeInTheDocument();
    expect(screen.getByText(en.gettingStarted.noHits)).toBeInTheDocument();
    expect(screen.queryByRole("alert")).toBeNull();
  });
});
describe("getting started default state (#3139)", () => {
  const withMemories = [{ id: "c1", name: "Team", display_name: null, memory_count: 4 }];
  it("collapses to a one-line row when a context already has memories", () => {
    render(guide("u:mem", "en", withMemories));
    expect(screen.queryByText(en.gettingStarted.intro)).toBeNull();
    const show = screen.getByRole("button", { name: en.gettingStarted.show });
    expect(show).toHaveAttribute("aria-expanded", "false");
    fireEvent.click(show);
    expect(screen.getByText(en.gettingStarted.intro)).toBeInTheDocument();
    expect(screen.getByRole("heading", { name: en.gettingStarted.title })).toHaveFocus();
    expect(screen.getByRole("button", { name: en.gettingStarted.skip })).toHaveAttribute("aria-expanded", "true");
    expect(localStorage.getItem("u:mem:guide")).toBe("open");
  });
  it("lets a stored choice win over the memory count", () => {
    localStorage.setItem("u:open:guide", "open");
    render(guide("u:open", "en", withMemories));
    expect(screen.getByText(en.gettingStarted.intro)).toBeInTheDocument();
  });
  it("stays open while the practice wizard is mid-way", () => {
    expect(guideStartsOpen(null, withMemories, "saving")).toBe(true);
    expect(guideStartsOpen(null, withMemories, "recall")).toBe(true);
    expect(guideStartsOpen(null, withMemories, "ended")).toBe(false);
    expect(guideStartsOpen("closed", [], "memory")).toBe(false);
    expect(guideStartsOpen(null, [{ id: "c", name: "c", display_name: null, memory_count: 0 }], "context")).toBe(true);
  });
});
