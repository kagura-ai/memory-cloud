/** The inviter's card and dialog (#3310), with the real catalogues. */
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { NextIntlClientProvider } from "next-intl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import en from "@/messages/en.json";
import ja from "@/messages/ja.json";
import type { ReferralSummary } from "@/lib/api/referrals";

const mockGetMine = vi.fn();
vi.mock("@/lib/api/referrals", () => ({
  getMyReferral: () => mockGetMine(),
}));
const mockCopy = vi.fn();
vi.mock("@/lib/utils/clipboard", () => ({
  copyText: (...a: unknown[]) => mockCopy(...a),
}));
let mockHelpUrl: string | null | undefined;
vi.mock("@/hooks/useSystemFeatures", () => ({
  useSystemInfo: () => ({ referral_help_url: mockHelpUrl }),
}));

import { REFERRAL_CARD_DISMISS_KEY, ReferralCard } from "./ReferralCard";
import { ReferralDialog } from "./ReferralDialog";

const summary = (override: Partial<ReferralSummary> = {}): ReferralSummary => ({
  code: "MyCode_-123",
  max_grants: 7,
  used_grants: 2,
  remaining_grants: 5,
  referee_reward_memories: 1234,
  referrer_reward_memories: 321,
  earned_memories: 642,
  can_redeem: false,
  redeem_window_ends_at: null,
  ...override,
});

const wrap = (ui: React.ReactNode, locale: "en" | "ja" = "en") => (
  <NextIntlClientProvider locale={locale} messages={locale === "en" ? en : ja}>
    {ui}
  </NextIntlClientProvider>
);
const show = (locale: "en" | "ja" = "en") =>
  render(wrap(<ReferralDialog open onOpenChange={() => {}} />, locale));

/** The value beside a term. */
const figure = (label: string) =>
  screen.getByText(label, { selector: "dt" }).nextElementSibling?.textContent;

beforeEach(() => {
  vi.clearAllMocks();
  window.localStorage.clear();
  mockHelpUrl = null;
  mockCopy.mockResolvedValue(undefined);
  mockGetMine.mockResolvedValue(summary());
});
afterEach(cleanup);

describe("ReferralDialog (#3310)", () => {
  it.each([
    ["en", en, "2 of 7"],
    ["ja", ja, "2 / 7 人"],
  ] as const)(
    "%s: shows the link and every figure from the API",
    async (locale, messages, used) => {
      show(locale);
      const d = messages.referrals.dialog;
      expect(await screen.findByLabelText(d.linkLabel)).toHaveValue(
        `${window.location.origin}/login?ref=MyCode_-123`,
      );
      expect(figure(d.rewardFriend)).toBe("+1,234");
      expect(figure(d.rewardYou)).toBe("+321");
      expect(figure(d.used)).toBe(used);
      expect(figure(d.earned)).toBe("+642");
      expect(screen.queryByText(d.capReached)).toBeNull();
      expect(mockGetMine).toHaveBeenCalledTimes(1);
    },
  );

  it("is a labelled dialog holding the focus, with a labelled link field", async () => {
    show();
    const dialog = await screen.findByRole("dialog");
    expect(dialog).toHaveAccessibleName(en.referrals.dialog.title);
    expect(dialog).toHaveAccessibleDescription(en.referrals.dialog.description);
    const field = await within(dialog).findByRole("textbox", {
      name: en.referrals.dialog.linkLabel,
    });
    expect(field).toHaveAttribute("readonly");
    expect(dialog).toContainElement(document.activeElement as HTMLElement);
    expect(
      within(dialog).getByRole("button", { name: en.referrals.dialog.copy }),
    ).toBeEnabled();
  });

  it("copies the link", async () => {
    show();
    fireEvent.click(
      await screen.findByRole("button", { name: en.referrals.dialog.copy }),
    );
    expect(mockCopy).toHaveBeenCalledWith(
      `${window.location.origin}/login?ref=MyCode_-123`,
    );
    expect(
      await screen.findByRole("button", { name: en.referrals.dialog.copied }),
    ).toBeVisible();
  });

  it("says so when the copy fails, and keeps the link on screen", async () => {
    mockCopy.mockRejectedValue(new Error("denied"));
    show();
    fireEvent.click(
      await screen.findByRole("button", { name: en.referrals.dialog.copy }),
    );
    expect(await screen.findByRole("alert")).toHaveTextContent(
      en.referrals.dialog.copyFailed,
    );
    expect(screen.getByLabelText(en.referrals.dialog.linkLabel)).toBeVisible();
  });

  it("says when no referral is left", async () => {
    mockGetMine.mockResolvedValue(
      summary({ used_grants: 7, remaining_grants: 0 }),
    );
    show();
    expect(
      await screen.findByText(en.referrals.dialog.capReached),
    ).toBeVisible();
  });

  it("leaves out a side that gets nothing", async () => {
    mockGetMine.mockResolvedValue(summary({ referrer_reward_memories: 0 }));
    show();
    await screen.findByText(en.referrals.dialog.rewardFriend);
    expect(screen.queryByText(en.referrals.dialog.rewardYou)).toBeNull();
  });

  it("shows a loader, then an error in the dialog when the read fails", async () => {
    let fail!: (e: Error) => void;
    mockGetMine.mockReturnValue(new Promise((_, r) => (fail = r)));
    show();
    expect(screen.getByTestId("referral-loading")).toBeInTheDocument();
    await act(async () => fail(new Error("down")));
    expect(screen.getByRole("alert")).toHaveTextContent(
      en.referrals.dialog.loadFailed,
    );
  });

  it("asks nothing while closed and reads again on each open", async () => {
    const ui = (open: boolean) =>
      wrap(<ReferralDialog open={open} onOpenChange={() => {}} />);
    const view = render(ui(false));
    expect(mockGetMine).not.toHaveBeenCalled();
    view.rerender(ui(true));
    await waitFor(() => expect(mockGetMine).toHaveBeenCalledTimes(1));
    view.rerender(ui(false));
    view.rerender(ui(true));
    await waitFor(() => expect(mockGetMine).toHaveBeenCalledTimes(2));
  });

  it("links to the help page the deployment set", async () => {
    mockHelpUrl = "https://example.com/help/referrals";
    show();
    const link = await screen.findByRole("link", {
      name: en.referrals.dialog.learnMore,
    });
    expect(link).toHaveAttribute("href", mockHelpUrl);
    expect(link).toHaveAttribute("target", "_blank");
    expect(link).toHaveAttribute("rel", "noopener noreferrer");
  });

  it.each([null, undefined, "", "http://example.com/x", "javascript:alert(1)"])(
    "renders no link for %s",
    async (value) => {
      mockHelpUrl = value;
      show();
      await screen.findByLabelText(en.referrals.dialog.linkLabel);
      expect(screen.queryByRole("link")).toBeNull();
    },
  );
});

describe("ReferralCard (#3310)", () => {
  it("opens the dialog, asks nothing itself and can be dismissed for good", () => {
    const onOpen = vi.fn();
    const view = render(wrap(<ReferralCard onOpen={onOpen} />, "ja"));
    fireEvent.click(screen.getByRole("button", { name: /友だちを紹介/ }));
    expect(onOpen).toHaveBeenCalledTimes(1);
    fireEvent.click(
      screen.getByRole("button", { name: ja.referrals.card.dismiss }),
    );
    expect(screen.queryByRole("button")).toBeNull();
    expect(window.localStorage.getItem(REFERRAL_CARD_DISMISS_KEY)).toBe("true");
    view.unmount();
    render(wrap(<ReferralCard onOpen={onOpen} />, "ja"));
    expect(screen.queryByRole("button")).toBeNull();
    expect(mockGetMine).not.toHaveBeenCalled();
  });
});
