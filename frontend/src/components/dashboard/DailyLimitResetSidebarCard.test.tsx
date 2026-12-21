/**
 * DailyLimitResetSidebarCard (#3260): the compact card above the account menu.
 * Hidden while unknown or without resets; quiet, at-limit, none-left and
 * memory-limit states; the button only for an owner or admin. The title
 * links the dashboard's Usage tab (#3284).
 */
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import type { DailyLimitResets } from "@/lib/api/usage";

vi.mock("next-intl", () => ({
  useTranslations:
    (ns: string) => (k: string, values?: Record<string, unknown>) =>
      `${ns === "sidebar" ? "sidebar." : ""}${k}${
        values
          ? `(${Object.entries(values)
              .map(([name, v]) => `${name}=${String(v)}`)
              .join(",")})`
          : ""
      }`,
  useLocale: () => "en",
}));
vi.mock("@/contexts/AuthContext", () => ({
  useAuth: () => ({ user: { timezone: "UTC" } }),
}));
let role: string | undefined = "owner";
vi.mock("@/contexts/WorkspaceContext", () => ({
  useWorkspace: () => ({
    currentWorkspace: { id: "ws-1", current_user_role: role },
    loading: false,
  }),
}));
let pathname = "/workspace/memories";
vi.mock("next/navigation", () => ({
  usePathname: () => pathname,
}));
let features: Record<string, boolean> | null = { plan_page: true };
vi.mock("@/hooks/useSystemFeatures", () => ({
  useSystemFeatures: () => features,
}));

import {
  DailyLimitResetSidebarCard,
  USAGE_TAB_HREF,
} from "./DailyLimitResetSidebarCard";

function resets(overrides: Partial<DailyLimitResets> = {}): DailyLimitResets {
  return {
    resets_left: 3,
    resets_total: 3,
    amount: 20,
    expires_at: "2026-09-25T12:00:00Z",
    extra_today: 0,
    can_use: false,
    ...overrides,
  };
}

const onUse = vi.fn();
const onNavigate = vi.fn();
function renderCard(
  value: DailyLimitResets | null,
  opts: {
    atMemoryLimit?: boolean;
    canManage?: boolean;
    busy?: boolean;
    canOpenUsage?: boolean;
  } = {},
) {
  return render(
    <DailyLimitResetSidebarCard
      resets={value}
      atMemoryLimit={opts.atMemoryLimit ?? false}
      canManage={opts.canManage ?? true}
      busy={opts.busy ?? false}
      onUse={onUse}
      canOpenUsage={opts.canOpenUsage ?? true}
      onNavigate={onNavigate}
    />,
  );
}
const region = () => screen.queryByRole("region", { name: "title" });
const useButton = () => screen.queryByRole("button", { name: "useButton" });
const usageLink = () => screen.queryByRole("link", { name: "title" });

beforeEach(() => {
  role = "owner";
  features = { plan_page: true };
  pathname = "/workspace/memories";
  onUse.mockReset();
  onNavigate.mockReset();
  window.history.replaceState(null, "", "/");
});
afterEach(cleanup);

describe("DailyLimitResetSidebarCard", () => {
  it("renders nothing while unknown or without resets", () => {
    const { container } = renderCard(null);
    expect(container.innerHTML).toBe("");
  });

  it("is a labelled region; quiet before the limit: the count and the date, no button", () => {
    renderCard(resets({ resets_left: 2 }));
    expect(region()).toBeTruthy();
    expect(region()!.getAttribute("data-state")).toBe("quiet");
    expect(
      screen.getByText("sidebarLeft(left=2,date=09/25/2026)"),
    ).toBeTruthy();
    expect(useButton()).toBeNull();
  });

  it("at the limit: highlighted, says so in words, and the button asks to use one", () => {
    renderCard(resets({ can_use: true }));
    expect(region()!.getAttribute("data-state")).toBe("at-limit");
    expect(region()!.className).toMatch(/border-brand-green-500/);
    expect(screen.getByText("sidebarAtLimit(amount=20)")).toBeTruthy();
    const button = useButton() as HTMLButtonElement;
    expect(button.disabled).toBe(false);
    expect(button.textContent).toBe("sidebarUse");
    fireEvent.click(button);
    expect(onUse).toHaveBeenCalledTimes(1);
  });

  it("disables the button while a use is in flight", () => {
    renderCard(resets({ can_use: true }), { busy: true });
    expect((useButton() as HTMLButtonElement).disabled).toBe(true);
  });

  it("shows another role the count without a button", () => {
    renderCard(resets({ can_use: true }), { canManage: false });
    expect(region()!.getAttribute("data-state")).toBe("quiet");
    expect(screen.getByText(/^sidebarLeft\(left=3/)).toBeTruthy();
    expect(useButton()).toBeNull();
  });

  it("none left: says so and links the plan screen with its label", () => {
    renderCard(resets({ resets_left: 0 }));
    expect(region()!.getAttribute("data-state")).toBe("none-left");
    expect(screen.getByText(/^noneLeft/)).toBeTruthy();
    const link = screen.getByRole("link", { name: "sidebar.plan" });
    expect(link.getAttribute("href")).toBe("/workspace/settings/plan");
    expect(useButton()).toBeNull();
  });

  it("none left: no link where there is no plan screen for this user", () => {
    features = { plan_page: false };
    renderCard(resets({ resets_left: 0 }));
    expect(screen.queryByRole("link", { name: "sidebar.plan" })).toBeNull();
    cleanup();
    features = { plan_page: true };
    role = "admin";
    renderCard(resets({ resets_left: 0 }));
    expect(screen.queryByRole("link", { name: "sidebar.plan" })).toBeNull();
  });

  it("at the total memory limit: the short explanation, no button", () => {
    renderCard(resets({ can_use: false }), { atMemoryLimit: true });
    expect(region()!.getAttribute("data-state")).toBe("memory-limit");
    expect(screen.getByText("memoryLimitReached")).toBeTruthy();
    expect(useButton()).toBeNull();
  });

  describe("links the dashboard's Usage tab (#3284)", () => {
    it.each([
      ["quiet", resets(), {}],
      ["at-limit", resets({ can_use: true }), {}],
      ["none-left", resets({ resets_left: 0 }), {}],
      ["memory-limit", resets(), { atMemoryLimit: true }],
    ] as const)("%s: the title is the link", (state, value, opts) => {
      renderCard(value, opts);
      expect(region()!.getAttribute("data-state")).toBe(state);
      expect(usageLink()!.getAttribute("href")).toBe(USAGE_TAB_HREF);
      expect(USAGE_TAB_HREF).toBe("/workspace/dashboard#dashboard-usage");
    });

    it("from another page: follows the link and closes the sidebar", () => {
      renderCard(resets());
      const event = new MouseEvent("click", { bubbles: true, cancelable: true });
      usageLink()!.dispatchEvent(event);
      expect(onNavigate).toHaveBeenCalledTimes(1);
      // The card leaves the click to the link; it switches no tab itself.
      expect(event.defaultPrevented).toBe(false);
    });

    it("on the dashboard: switches the tab through the hash, no navigation", () => {
      pathname = "/workspace/dashboard";
      window.history.replaceState(null, "", "/workspace/dashboard?context=c-1");
      renderCard(resets());
      const event = new MouseEvent("click", { bubbles: true, cancelable: true });
      const onHash = vi.fn();
      window.addEventListener("hashchange", onHash);
      const before = window.history.length;
      usageLink()!.dispatchEvent(event);
      window.removeEventListener("hashchange", onHash);
      expect(event.defaultPrevented).toBe(true);
      // Only the hash changes: the path and the selected context stay.
      expect(
        window.location.pathname + window.location.search + window.location.hash,
      ).toBe("/workspace/dashboard?context=c-1#dashboard-usage");
      // The entry is replaced, as the page's own tab switch does.
      expect(window.history.length).toBe(before);
      expect(onHash).toHaveBeenCalledTimes(1);
      expect(onNavigate).toHaveBeenCalledTimes(1);
    });

    it.each([
      ["metaKey", { metaKey: true }],
      ["ctrlKey", { ctrlKey: true }],
      ["shiftKey", { shiftKey: true }],
      ["middle button", { button: 1 }],
    ] as const)(
      "a %s click is left to the browser (new tab), the sidebar stays",
      (_name, init) => {
        pathname = "/workspace/dashboard";
        renderCard(resets());
        const event = new MouseEvent("click", {
          bubbles: true,
          cancelable: true,
          ...init,
        });
        // Keep jsdom from following the link; only the card's handling counts.
        usageLink()!.addEventListener("click", (e) => e.preventDefault());
        usageLink()!.dispatchEvent(event);
        expect(onNavigate).not.toHaveBeenCalled();
        expect(window.location.hash).toBe("");
      },
    );

    it("a viewer, who cannot open the dashboard, gets the title as text", () => {
      renderCard(resets(), { canOpenUsage: false, canManage: false });
      expect(usageLink()).toBeNull();
      expect(screen.getByRole("heading", { name: "title" })).toBeTruthy();
    });

    it("the Use button sits above the card's link, also while disabled", () => {
      renderCard(resets({ can_use: true }), { busy: true });
      const wrapper = useButton()!.parentElement!;
      expect(wrapper.className).toMatch(/\brelative\b/);
      expect(wrapper.className).toMatch(/\bz-10\b/);
    });

    it("the Use button keeps its own action", () => {
      renderCard(resets({ can_use: true }));
      fireEvent.click(useButton()!);
      expect(onUse).toHaveBeenCalledTimes(1);
      expect(onNavigate).not.toHaveBeenCalled();
    });
  });
});
