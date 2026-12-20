/**
 * DailyLimitResetCard — daily creation limit resets on the usage tab (#3260).
 *
 * Shows the resets left and when they expire. The button is enabled only for
 * an owner or admin while a reset can be used (`can_use`), asks for
 * confirmation, and reports the outcome in a toast: success, or the reason
 * of a `409 RESET-001` refusal. UsageStats renders it only when the usage
 * payload carries `daily_limit_resets`.
 */

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import type { DailyLimitResets } from "@/lib/api/usage";
import en from "@/messages/en.json";
import ja from "@/messages/ja.json";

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

const mockPost = vi.fn();
vi.mock("@/lib/api/workspaces", () => ({
  postDailyLimitReset: (...a: unknown[]) => mockPost(...a),
}));

import { ApiError } from "@/lib/api/base";
import { DailyLimitResetCard, minutesLeftInUtcDay } from "./DailyLimitResetCard";
import { timeLeftValues } from "./DailyLimitResetDialog";

function resets(overrides: Partial<DailyLimitResets> = {}): DailyLimitResets {
  return {
    resets_left: 3,
    resets_total: 3,
    amount: 20,
    expires_at: "2026-09-25T12:00:00Z",
    extra_today: 0,
    can_use: true,
    ...overrides,
  };
}

const button = () => screen.getByRole("button", { name: "useButton" });

beforeEach(() => {
  role = "owner";
  features = { plan_page: true };
  mockToast.mockReset();
  mockPost.mockReset();
});
afterEach(cleanup);

describe("DailyLimitResetCard", () => {
  it("shows the resets left and when they expire", () => {
    render(<DailyLimitResetCard resets={resets({ resets_left: 2 })} />);
    expect(screen.getByText("left(left=2,total=3)")).toBeTruthy();
    expect(screen.getByText(/^expires\(date=09\/25\/2026/)).toBeTruthy();
    expect(screen.getByText("description(amount=20)")).toBeTruthy();
    expect(screen.queryByText(/^extraToday/)).toBeNull();
  });

  it("names today's extra allowance", () => {
    render(<DailyLimitResetCard resets={resets({ extra_today: 20 })} />);
    expect(screen.getByText(/^extraToday\(amount=20\) timeLeft\(hours=\d+,minutes=\d+\)$/)).toBeTruthy();
  });

  it.each(["owner", "admin"])("is enabled for an %s at the limit", (r) => {
    role = r;
    render(<DailyLimitResetCard resets={resets()} />);
    expect((button() as HTMLButtonElement).disabled).toBe(false);
  });

  it.each(["member", "viewer", undefined])("is disabled for role %s", (r) => {
    role = r;
    render(<DailyLimitResetCard resets={resets()} />);
    expect((button() as HTMLButtonElement).disabled).toBe(true);
    expect(screen.getByText("adminOnly")).toBeTruthy();
  });

  it("is disabled before the limit is reached and when none are left", () => {
    render(<DailyLimitResetCard resets={resets({ can_use: false })} />);
    expect((button() as HTMLButtonElement).disabled).toBe(true);
    expect(screen.getByText("notAtLimit")).toBeTruthy();
    cleanup();
    render(<DailyLimitResetCard resets={resets({ resets_left: 0, can_use: false })} />);
    expect((button() as HTMLButtonElement).disabled).toBe(true);
    expect(screen.getByText("noneLeft")).toBeTruthy();
  });

  it("says the total memory limit blocks it when the workspace is at that limit", () => {
    render(<DailyLimitResetCard resets={resets({ can_use: false })} atMemoryLimit />);
    expect((button() as HTMLButtonElement).disabled).toBe(true);
    expect(screen.getByText("memoryLimitReached")).toBeTruthy();
    expect(screen.queryByText("notAtLimit")).toBeNull();
  });

  it("asks before using one, then reports the new limit and reloads", async () => {
    const onUsed = vi.fn();
    mockPost.mockResolvedValue({
      resets_left: 2,
      resets_total: 3,
      amount: 20,
      expires_at: "2026-09-25T12:00:00Z",
      memories_per_day: 70,
      memories_created_today: 50,
    });
    render(<DailyLimitResetCard resets={resets()} onUsed={onUsed} />);

    fireEvent.click(button());
    expect(mockPost).not.toHaveBeenCalled();
    expect(screen.getByText("confirmDescription(amount=20,left=2)")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "confirmAction" }));

    await waitFor(() => expect(onUsed).toHaveBeenCalled());
    expect(mockPost).toHaveBeenCalledWith("ws-1");
    expect(mockToast).toHaveBeenCalledWith({
      title: "usedTitle",
      description: "usedDescription(amount=20,limit=70,left=2)",
    });
  });

  it("does nothing when the confirmation is cancelled", () => {
    render(<DailyLimitResetCard resets={resets()} />);
    fireEvent.click(button());
    fireEvent.click(screen.getByRole("button", { name: "cancel" }));
    expect(mockPost).not.toHaveBeenCalled();
  });

  it.each([
    ["not_offered", "refusedNotOffered"],
    ["window_ended", "refusedWindowEnded"],
    ["none_left", "refusedNoneLeft"],
    ["not_at_limit", "refusedNotAtLimit"],
    ["over_limit", "refusedOverLimit"],
    ["memory_limit_reached", "refusedMemoryLimit"],
  ])("reports a %s refusal in a destructive toast", async (reason, key) => {
    const onUsed = vi.fn();
    mockPost.mockRejectedValue(
      new ApiError({ error: "RESET-001", message: "refused", status: 409, details: { reason } }),
    );
    render(<DailyLimitResetCard resets={resets()} onUsed={onUsed} />);
    fireEvent.click(button());
    fireEvent.click(screen.getByRole("button", { name: "confirmAction" }));

    await waitFor(() =>
      expect(mockToast).toHaveBeenCalledWith({
        title: "failedTitle",
        description: key,
        variant: "destructive",
      }),
    );
    expect(onUsed).toHaveBeenCalled();
  });

  it("reports any other failure generically", async () => {
    mockPost.mockRejectedValue(new Error("network"));
    render(<DailyLimitResetCard resets={resets()} />);
    fireEvent.click(button());
    fireEvent.click(screen.getByRole("button", { name: "confirmAction" }));
    await waitFor(() =>
      expect(mockToast).toHaveBeenCalledWith(expect.objectContaining({ description: "failed" })),
    );
  });
});

describe("the owner's shared count and the plan link", () => {
  const sharedNote = () => screen.queryByText("sharedNote");
  const planLink = () => screen.queryByRole("link", { name: "plan" });

  it("leaves the shared-count note out for the owner of one workspace", () => {
    render(<DailyLimitResetCard resets={resets()} ownedWorkspaces={1} />);
    expect(sharedNote()).toBeNull();
  });

  it("names the shared count to an owner of several workspaces", () => {
    render(<DailyLimitResetCard resets={resets()} ownedWorkspaces={2} />);
    expect(sharedNote()).toBeTruthy();
  });

  it.each(["admin", "member"])("names the shared count to an %s", (r) => {
    role = r;
    render(<DailyLimitResetCard resets={resets()} ownedWorkspaces={1} />);
    expect(sharedNote()).toBeTruthy();
  });

  it("links the plan screen when none are left, for the owner", () => {
    render(<DailyLimitResetCard resets={resets({ resets_left: 0, can_use: false })} />);
    expect(screen.getByText(/^noneLeft/)).toBeTruthy();
    expect(planLink()?.getAttribute("href")).toBe("/workspace/settings/plan");
  });

  it("shows no plan link where the deployment has no plan screen, or to an admin", () => {
    features = { plan_page: false };
    render(<DailyLimitResetCard resets={resets({ resets_left: 0, can_use: false })} />);
    expect(planLink()).toBeNull();
    cleanup();
    features = { plan_page: true };
    role = "admin";
    render(<DailyLimitResetCard resets={resets({ resets_left: 0, can_use: false })} />);
    expect(planLink()).toBeNull();
  });
});

describe("daily limit reset messages", () => {
  it("say nothing about UTC to the user", () => {
    for (const messages of [en, ja]) {
      for (const text of Object.values(messages.usageStats.dailyLimitResets)) {
        expect(text).not.toMatch(/UTC/);
      }
    }
  });

  it("exist in en and ja with the same keys", () => {
    const enKeys = Object.keys(en.usageStats.dailyLimitResets).sort();
    expect(Object.keys(ja.usageStats.dailyLimitResets).sort()).toEqual(enKeys);
    expect(en.operationHistory.operations.workspace.daily_limit_reset).toBeTruthy();
    expect(ja.operationHistory.operations.workspace.daily_limit_reset).toBeTruthy();
    expect(en.operationHistory.types.workspace).toBeTruthy();
    expect(ja.operationHistory.types.workspace).toBeTruthy();
  });
});

describe("the confirmation and the busy state", () => {
  it("names the minutes left in the current UTC day", () => {
    expect(minutesLeftInUtcDay(new Date("2026-09-18T22:30:00Z"))).toBe(90);
    expect(minutesLeftInUtcDay(new Date("2026-09-18T23:59:30Z"))).toBe(0);
    expect(minutesLeftInUtcDay(new Date("2026-09-18T00:00:00Z"))).toBe(24 * 60);
  });

  it("counts the time back to the normal limit across a day boundary", () => {
    expect(timeLeftValues(new Date("2026-09-18T23:50:00Z"))).toEqual({ hours: 0, minutes: 10 });
    expect(timeLeftValues(new Date("2026-09-19T00:10:00Z"))).toEqual({ hours: 23, minutes: 50 });
    expect(timeLeftValues(new Date("2026-09-18T18:48:00Z"))).toEqual({ hours: 5, minutes: 12 });
    // Month and year ends roll over like any other day.
    expect(timeLeftValues(new Date("2026-12-31T22:00:00Z"))).toEqual({ hours: 2, minutes: 0 });
  });

  it("shows the time left when the dialog opens", () => {
    vi.useFakeTimers({ toFake: ["Date"] });
    vi.setSystemTime(new Date("2026-09-18T21:15:00Z"));
    try {
      render(<DailyLimitResetCard resets={resets()} />);
      fireEvent.click(button());
      expect(screen.getByText("timeLeft(hours=2,minutes=45)")).toBeTruthy();
    } finally {
      vi.useRealTimers();
    }
  });

  it("shows a spinner on the button while the use is in flight", async () => {
    let finish!: (value: unknown) => void;
    mockPost.mockReturnValue(new Promise((resolve) => { finish = resolve; }));
    render(<DailyLimitResetCard resets={resets()} />);
    fireEvent.click(button());
    fireEvent.click(screen.getByRole("button", { name: "confirmAction" }));
    await waitFor(() => expect((button() as HTMLButtonElement).disabled).toBe(true));
    expect(button().querySelector("span.rounded-full")).not.toBeNull();
    finish({
      resets_left: 2, resets_total: 3, amount: 20,
      expires_at: "2026-09-25T12:00:00Z", memories_per_day: 70, memories_created_today: 50,
    });
    await waitFor(() => expect(button().querySelector("span.rounded-full")).toBeNull());
  });
});
