/**
 * Account settings → Recent sign-ins (#3164): loading, error, empty, the
 * entries (method, outcome, count, address and browser) and "Show more"
 * following the cursor.
 */
import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";

const mockGet = vi.fn();
vi.mock("@/lib/api/signIns", () => ({
  getSignIns: (...args: unknown[]) => mockGet(...args),
}));
vi.mock("@/i18n", () => ({ useLocale: () => ({ locale: "en" }) }));
vi.mock("@/contexts/AuthContext", () => ({
  useAuth: () => ({ user: { id: "u1", timezone: "UTC" } }),
}));
const stableT = (k: string, v?: Record<string, unknown>) =>
  v ? `${k}:${JSON.stringify(v)}` : k;
vi.mock("next-intl", () => ({ useTranslations: () => stableT }));

import en from "@/messages/en.json";
import ja from "@/messages/ja.json";
import { RecentSignIns } from "./RecentSignIns";

const SUCCESS = {
  id: 9,
  created_at: "2026-12-15T01:00:00Z",
  outcome: "succeeded",
  method: "passkey",
  reason: null,
  count: null,
  last_at: null,
  held: false,
  ip_address: "198.51.100.7",
  user_agent: "Firefox",
};
const FAILED = {
  ...SUCCESS,
  id: 8,
  outcome: "failed",
  method: "password",
  reason: "invalid_credentials",
  count: 3,
  last_at: "2026-12-15T00:10:00Z",
};

beforeEach(() => {
  mockGet.mockReset();
});

describe("RecentSignIns", () => {
  it("shows a loading state, then the entries", async () => {
    let resolve: (value: unknown) => void = () => {};
    mockGet.mockReturnValue(
      new Promise((r) => {
        resolve = r;
      }),
    );
    render(<RecentSignIns />);
    expect(screen.queryByRole("list")).toBeNull();

    resolve({ entries: [SUCCESS, FAILED], next_before_id: null });
    expect(await screen.findByText("methods.passkey")).toBeInTheDocument();
    expect(screen.getByText("outcomes.succeeded")).toBeInTheDocument();
    expect(screen.getByText("methods.password")).toBeInTheDocument();
    expect(
      screen.getByText(`failed:${JSON.stringify({ count: 3, reason: "reasons.invalid_credentials" })}`),
    ).toBeInTheDocument();
    expect(
      screen.getAllByText(`from:${JSON.stringify({ ip: "198.51.100.7", agent: "Firefox" })}`),
    ).toHaveLength(2);
    expect(screen.queryByText("showMore")).toBeNull();
  });

  it("marks a held sign-in and maps an unknown method to other", async () => {
    mockGet.mockResolvedValue({
      entries: [{ ...SUCCESS, held: true, method: "something_new", ip_address: null }],
      next_before_id: null,
    });
    render(<RecentSignIns />);
    expect(await screen.findByText("succeededHeld")).toBeInTheDocument();
    expect(screen.getByText("methods.other")).toBeInTheDocument();
    expect(
      screen.getByText(`from:${JSON.stringify({ ip: "unknown", agent: "Firefox" })}`),
    ).toBeInTheDocument();
  });

  it("maps an unknown reason to other", async () => {
    mockGet.mockResolvedValue({
      entries: [{ ...FAILED, reason: "something_new" }],
      next_before_id: null,
    });
    render(<RecentSignIns />);
    expect(
      await screen.findByText(`failed:${JSON.stringify({ count: 3, reason: "reasons.other" })}`),
    ).toBeInTheDocument();
    expect(screen.queryByText(/something_new/)).toBeNull();
  });

  it("names a sign-in refused for its host profile", async () => {
    mockGet.mockResolvedValue({
      entries: [{ ...FAILED, reason: "profile_not_allowed" }],
      next_before_id: null,
    });
    render(<RecentSignIns />);
    expect(
      await screen.findByText(
        `failed:${JSON.stringify({ count: 3, reason: "reasons.profile_not_allowed" })}`,
      ),
    ).toBeInTheDocument();
    expect(screen.queryByText(/reasons\.other/)).toBeNull();
  });

  it("has the label in both catalogues", () => {
    const labels = [en, ja].map((m) => m.profile.recentSignIns.reasons.profile_not_allowed);
    expect(labels[0]).toBe("sign-in is not available on that site");
    expect(labels[1].length).toBeGreaterThan(0);
    for (const label of labels) expect(label).not.toMatch(/@|http|\{/);
  });

  it("shows the empty state", async () => {
    mockGet.mockResolvedValue({ entries: [], next_before_id: null });
    render(<RecentSignIns />);
    expect(await screen.findByText("emptyTitle")).toBeInTheDocument();
  });

  it("shows an error banner when loading fails", async () => {
    mockGet.mockRejectedValue(new Error("down"));
    render(<RecentSignIns />);
    expect(await screen.findByText("loadFailed")).toBeInTheDocument();
  });

  it("follows the cursor with Show more", async () => {
    mockGet
      .mockResolvedValueOnce({ entries: [SUCCESS], next_before_id: 9 })
      .mockResolvedValueOnce({ entries: [FAILED], next_before_id: null });
    render(<RecentSignIns />);
    fireEvent.click(await screen.findByText("showMore"));

    await waitFor(() => expect(screen.getByText("methods.password")).toBeInTheDocument());
    expect(mockGet).toHaveBeenLastCalledWith(9);
    expect(screen.queryByText("showMore")).toBeNull();
  });

  it("names the emailed link confirmation method", async () => {
    mockGet.mockResolvedValue({
      entries: [{ ...SUCCESS, method: "provider_link_confirm" }],
      next_before_id: null,
    });
    render(<RecentSignIns />);
    expect(await screen.findByText("methods.provider_link_confirm")).toBeInTheDocument();
  });

  it("shows counts above 16 as a lower bound", async () => {
    mockGet.mockResolvedValue({
      entries: [
        { ...FAILED, id: 7, count: 16 },
        { ...FAILED, id: 6, count: 32 },
      ],
      next_before_id: null,
    });
    render(<RecentSignIns />);
    expect(
      await screen.findByText(
        `failed:${JSON.stringify({ count: 16, reason: "reasons.invalid_credentials" })}`,
      ),
    ).toBeInTheDocument();
    expect(
      screen.getByText(
        `failedAtLeast:${JSON.stringify({ count: 32, reason: "reasons.invalid_credentials" })}`,
      ),
    ).toBeInTheDocument();
  });

  it("clears the error after a failed Show more succeeds on retry", async () => {
    mockGet
      .mockResolvedValueOnce({ entries: [SUCCESS], next_before_id: 9 })
      .mockRejectedValueOnce(new Error("down"))
      .mockResolvedValueOnce({ entries: [FAILED], next_before_id: null });
    render(<RecentSignIns />);
    fireEvent.click(await screen.findByText("showMore"));
    expect(await screen.findByText("loadFailed")).toBeInTheDocument();

    fireEvent.click(screen.getByText("showMore"));
    await waitFor(() => expect(screen.getByText("methods.password")).toBeInTheDocument());
    expect(screen.queryByText("loadFailed")).toBeNull();
  });
});
