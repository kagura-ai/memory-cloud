/**
 * DailyLimitResetSidebarCard (#3260): the compact card above the account menu.
 * Hidden while unknown or without resets; quiet, at-limit, none-left and
 * memory-limit states; the button only for an owner or admin.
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
let features: Record<string, boolean> | null = { plan_page: true };
vi.mock("@/hooks/useSystemFeatures", () => ({
  useSystemFeatures: () => features,
}));

import { DailyLimitResetSidebarCard } from "./DailyLimitResetSidebarCard";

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
function renderCard(
  value: DailyLimitResets | null,
  opts: { atMemoryLimit?: boolean; canManage?: boolean; busy?: boolean } = {},
) {
  return render(
    <DailyLimitResetSidebarCard
      resets={value}
      atMemoryLimit={opts.atMemoryLimit ?? false}
      canManage={opts.canManage ?? true}
      busy={opts.busy ?? false}
      onUse={onUse}
    />,
  );
}
const region = () => screen.queryByRole("region", { name: "title" });
const useButton = () => screen.queryByRole("button", { name: "useButton" });

beforeEach(() => {
  role = "owner";
  features = { plan_page: true };
  onUse.mockReset();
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
    expect(screen.queryByRole("link")).toBeNull();
    cleanup();
    features = { plan_page: true };
    role = "admin";
    renderCard(resets({ resets_left: 0 }));
    expect(screen.queryByRole("link")).toBeNull();
  });

  it("at the total memory limit: the short explanation, no button", () => {
    renderCard(resets({ can_use: false }), { atMemoryLimit: true });
    expect(region()!.getAttribute("data-state")).toBe("memory-limit");
    expect(screen.getByText("memoryLimitReached")).toBeTruthy();
    expect(useButton()).toBeNull();
  });
});
