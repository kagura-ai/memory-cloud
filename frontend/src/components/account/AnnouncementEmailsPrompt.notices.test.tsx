/**
 * The one-time question about notices in AI tools (#3324), alone and in one
 * dialog with the announcement-email question: when each is asked, that
 * nothing is preselected, which request each answer sends, that one failed
 * request leaves the other's result in place, and the 409 rules per question.
 * The email question alone is pinned in AnnouncementEmailsPrompt.test.tsx.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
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

import en from "@/messages/en.json";
import ja from "@/messages/ja.json";
import type { User } from "@/lib/auth/auth";

const mockEmail = vi.fn();
vi.mock("@/lib/api/announcementEmails", () => ({
  closeAnnouncementPrompt: (...args: unknown[]) => mockEmail(...args),
}));
const mockNotices = vi.fn();
vi.mock("@/lib/api/mcpNotices", () => ({
  MCP_NOTICES_WORDING_VERSION: "bundle-version",
  closeMcpNoticePrompt: (...args: unknown[]) => mockNotices(...args),
}));

const { FakeApiError } = vi.hoisted(() => {
  class FakeApiError extends Error {
    readonly status: number;
    readonly error?: string;
    constructor(status: number, error?: string) {
      super("fake");
      this.status = status;
      this.error = error;
    }
  }
  return { FakeApiError };
});
vi.mock("@/lib/api/base", () => ({ ApiError: FakeApiError }));

const mockToast = vi.fn();
vi.mock("@/hooks/use-toast", () => ({
  useToast: () => ({ toast: mockToast }),
}));

const auth: { user: User | null; refetchUser: ReturnType<typeof vi.fn> } = {
  user: null,
  refetchUser: vi.fn(),
};
vi.mock("@/contexts/AuthContext", () => ({ useAuth: () => auth }));

const nav = { pathname: "/workspace/dashboard" };
vi.mock("next/navigation", () => ({
  usePathname: () => nav.pathname,
  useSearchParams: () => new URLSearchParams(),
}));

import { AnnouncementEmailsPrompt } from "./AnnouncementEmailsPrompt";
import { useHoldAnnouncementPrompt } from "./announcementPromptHold";

const EMAIL_V = "2026-11";
const NOTICES_V = "bundle-version";
const EMAIL_NOTE = "announcementPrompt:u1:closed";
const NOTICES_NOTE = "mcpNoticesPrompt:u1:closed";

const emailCopy = en.announcementEmails.prompt;
const noticesCopy = en.profile.mcpNotices.prompt;

function account(overrides: Partial<User> = {}): User {
  return {
    id: "u1",
    email: "u1@example.test",
    name: "U1",
    announcement_prompt_version: EMAIL_V,
    mcp_notice_prompt_version: NOTICES_V,
    ...overrides,
  };
}

function tree(locale: "en" | "ja" = "en", extra?: React.ReactNode) {
  return (
    <NextIntlClientProvider
      locale={locale}
      messages={locale === "en" ? en : ja}
      timeZone="UTC"
    >
      <AnnouncementEmailsPrompt />
      {extra}
    </NextIntlClientProvider>
  );
}

function Holder() {
  useHoldAnnouncementPrompt(true);
  return null;
}

const dialog = () => screen.queryByRole("dialog");
const group = (name: string) => screen.getByRole("radiogroup", { name });
const radio = (question: string, label: string) =>
  within(group(question)).getByRole("radio", { name: label });
const save = () => screen.getByRole("button", { name: emailCopy.save });
const button = (name: string) => screen.getByRole("button", { name });
const escape = () =>
  fireEvent.keyDown(screen.getByRole("dialog"), { key: "Escape" });

const pickEmail = (label: "yes" | "no") =>
  fireEvent.click(radio(emailCopy.question, emailCopy[label]));
const pickNotices = (label: "yes" | "no") =>
  fireEvent.click(radio(noticesCopy.question, noticesCopy[label]));

beforeEach(() => {
  localStorage.clear();
  mockEmail.mockReset().mockResolvedValue({ announcement_emails: true });
  mockNotices.mockReset().mockResolvedValue({ mcp_notices: true });
  mockToast.mockReset();
  auth.user = account();
  auth.refetchUser = vi.fn().mockResolvedValue(null);
  nav.pathname = "/workspace/dashboard";
});

afterEach(() => {
  cleanup();
});

describe("only the notices question is due", () => {
  beforeEach(() => {
    auth.user = account({ announcement_prompt_version: null });
  });

  it.each([
    ["en", en],
    ["ja", ja],
  ] as const)("asks with the account setting's text (%s)", (locale, m) => {
    render(tree(locale));
    expect(dialog()).toHaveAccessibleName(
      m.profile.mcpNotices.prompt.question,
    );
    expect(dialog()).toHaveAccessibleDescription(
      `${m.profile.mcpNotices.description} ${m.profile.mcpNotices.prompt.closeNote}`,
    );
    expect(screen.queryByRole("radio")).not.toBeInTheDocument();
    expect(dialog()).toHaveFocus();
    expect(button(m.profile.mcpNotices.prompt.yes).className).toBe(
      button(m.profile.mcpNotices.prompt.no).className,
    );
  });

  it.each([
    ["an outdated or newer bundle", { mcp_notice_prompt_version: "other" }],
    ["no version", { mcp_notice_prompt_version: null }],
    ["an older backend", { mcp_notice_prompt_version: undefined }],
    ["updated terms pending", { terms_acceptance_required: true }],
  ])("does not ask with %s", (_label, overrides) => {
    auth.user = account({ announcement_prompt_version: null, ...overrides });
    render(tree());
    expect(dialog()).not.toBeInTheDocument();
  });

  it("does not ask on account settings or while held", () => {
    nav.pathname = "/profile";
    render(tree());
    expect(dialog()).not.toBeInTheDocument();
    cleanup();

    nav.pathname = "/workspace/dashboard";
    render(tree("en", <Holder />));
    expect(dialog()).not.toBeInTheDocument();
    expect(mockNotices).not.toHaveBeenCalled();
  });

  it.each([
    ["yes", true, en.profile.mcpNotices.saved],
    ["no", false, noticesCopy.savedNo],
    // An answer given elsewhere stays: the toast names what the account has.
    ["yes", false, noticesCopy.savedNo],
  ] as const)("%s (now %s) is sent and closes it", async (answer, now, title) => {
    mockNotices.mockResolvedValue({ mcp_notices: now });
    render(tree());
    fireEvent.click(button(noticesCopy[answer]));

    await waitFor(() => expect(dialog()).not.toBeInTheDocument());
    expect(mockNotices.mock.calls).toEqual([[answer]]);
    expect(mockEmail).not.toHaveBeenCalled();
    expect(mockToast).toHaveBeenCalledWith({ title });
    expect(auth.refetchUser).toHaveBeenCalled();
  });

  it("MCPNOTICE-005 closes it and says why", async () => {
    mockNotices.mockRejectedValue(new FakeApiError(409, "MCPNOTICE-005"));
    render(tree());
    fireEvent.click(button(noticesCopy.yes));

    await waitFor(() => expect(dialog()).not.toBeInTheDocument());
    expect(mockToast).toHaveBeenCalledWith({
      title: en.profile.mcpNotices.notOfferedNow,
    });
  });

  it("MCPNOTICE-006 leaves only a reload, also after the user is refetched", async () => {
    mockNotices.mockRejectedValue(new FakeApiError(409, "MCPNOTICE-006"));
    // The refetched user names a wording this bundle does not have.
    auth.refetchUser = vi.fn().mockImplementation(async () => {
      auth.user = account({
        announcement_prompt_version: null,
        mcp_notice_prompt_version: "later",
      });
      return auth.user;
    });
    const view = render(tree());
    fireEvent.click(button(noticesCopy.yes));

    expect(await screen.findByText(emailCopy.stale)).toBeInTheDocument();
    view.rerender(tree());
    expect(button(emailCopy.reload)).toHaveFocus();
    expect(screen.queryByRole("button", { name: noticesCopy.yes })).toBeNull();
    expect(screen.queryByRole("button", { name: noticesCopy.no })).toBeNull();
  });

  it("a close the server did not get is kept with its wording version and sent again", async () => {
    mockNotices.mockRejectedValue(new FakeApiError(500));
    render(tree());
    escape();
    await waitFor(() => expect(dialog()).not.toBeInTheDocument());
    expect(mockNotices.mock.calls).toEqual([["dismissed"]]);
    expect(localStorage.getItem(NOTICES_NOTE)).toBe(NOTICES_V);
    cleanup();

    mockNotices.mockReset().mockResolvedValue({ recorded: false });
    const view = render(tree());
    expect(dialog()).not.toBeInTheDocument();
    await waitFor(() => expect(localStorage.getItem(NOTICES_NOTE)).toBeNull());
    expect(mockNotices.mock.calls).toEqual([["dismissed"]]);
    expect(auth.refetchUser).toHaveBeenCalledTimes(1);
    // Still closed when something renders before the new user arrives.
    view.rerender(tree());
    expect(dialog()).not.toBeInTheDocument();
  });

  it("a close of an earlier wording does not close this one", () => {
    localStorage.setItem(NOTICES_NOTE, "earlier");
    render(tree());
    expect(dialog()).toBeInTheDocument();
    expect(mockNotices).not.toHaveBeenCalled();
  });
});

describe("both questions are due", () => {
  it.each([
    ["en", en],
    ["ja", ja],
  ] as const)("asks both in one dialog, nothing preselected (%s)", (locale, m) => {
    render(tree(locale));
    expect(screen.getAllByRole("dialog")).toHaveLength(1);
    expect(dialog()).toHaveAccessibleName(m.announcementEmails.prompt.bothTitle);
    expect(dialog()).toHaveAccessibleDescription(
      m.announcementEmails.prompt.bothNote,
    );
    expect(dialog()).toHaveFocus();
    expect(
      group(m.announcementEmails.prompt.question),
    ).toHaveAccessibleDescription(m.announcementEmails.optIn);
    expect(
      group(m.profile.mcpNotices.prompt.question),
    ).toHaveAccessibleDescription(m.profile.mcpNotices.description);
    const radios = screen.getAllByRole("radio");
    expect(radios).toHaveLength(4);
    for (const item of radios) expect(item).not.toBeChecked();
    expect(button(m.announcementEmails.prompt.save)).toBeDisabled();
  });

  it("scrolls inside the dialog on a small screen", () => {
    render(tree());
    expect(dialog()).toHaveClass("overflow-y-auto");
    expect(dialog()?.className).toMatch(/max-h-/);
  });

  it("sends each answer to its own endpoint and says both results", async () => {
    mockNotices.mockResolvedValue({ mcp_notices: false });
    render(tree());
    pickEmail("yes");
    pickNotices("no");
    expect(radio(emailCopy.question, emailCopy.yes)).toBeChecked();
    fireEvent.click(save());

    await waitFor(() => expect(dialog()).not.toBeInTheDocument());
    expect(mockEmail.mock.calls).toEqual([["yes", EMAIL_V]]);
    expect(mockNotices.mock.calls).toEqual([["no"]]);
    // One toast shows at a time, so both results are in it.
    expect(mockToast.mock.calls).toEqual([
      [
        {
          title: en.profile.announcementEmails.saved,
          description: noticesCopy.savedNo,
        },
      ],
    ]);
    expect(auth.refetchUser).toHaveBeenCalled();
  });

  it("dismisses the question left unanswered", async () => {
    render(tree());
    pickNotices("yes");
    fireEvent.click(save());

    await waitFor(() => expect(dialog()).not.toBeInTheDocument());
    expect(mockNotices.mock.calls).toEqual([["yes"]]);
    expect(mockEmail.mock.calls).toEqual([["dismissed", null]]);
    expect(mockToast.mock.calls).toEqual([
      [{ title: en.profile.mcpNotices.saved }],
    ]);
    await waitFor(() => expect(localStorage.getItem(EMAIL_NOTE)).toBeNull());
  });

  it.each([
    ["en", en, /close without saving, is not shown again/, /if its wording changes/],
    ["ja", ja, /保存せずに閉じた質問.*再び表示されません/, /文言が変わった場合/],
  ] as const)(
    "says what closing with an unsaved pick does (%s)",
    (locale, m, unsaved, reworded) => {
      render(tree(locale));
      fireEvent.click(
        within(group(m.announcementEmails.prompt.question)).getByRole("radio", {
          name: m.announcementEmails.prompt.yes,
        }),
      );
      expect(dialog()).toHaveAccessibleDescription(unsaved);
      expect(dialog()).toHaveAccessibleDescription(reworded);
    },
  );

  it("another tab's close keeps both questions and the picks here", async () => {
    render(tree());
    pickEmail("yes");
    // A close another tab has noted and not yet sent.
    localStorage.setItem(EMAIL_NOTE, "1");
    pickNotices("yes");

    expect(radio(emailCopy.question, emailCopy.yes)).toBeChecked();
    expect(radio(noticesCopy.question, noticesCopy.yes)).toBeChecked();
    fireEvent.click(save());
    await waitFor(() => expect(dialog()).not.toBeInTheDocument());
    expect(mockEmail.mock.calls).toEqual([["yes", EMAIL_V]]);
    expect(mockNotices.mock.calls).toEqual([["yes"]]);
  });

  it("closing dismisses both, also a picked but unsaved answer", async () => {
    mockEmail.mockRejectedValue(new FakeApiError(500));
    render(tree());
    pickEmail("yes");
    escape();

    await waitFor(() => expect(dialog()).not.toBeInTheDocument());
    expect(mockEmail.mock.calls).toEqual([["dismissed", null]]);
    expect(mockNotices.mock.calls).toEqual([["dismissed"]]);
    // Each question keeps its own note until the server has its close.
    await waitFor(() => expect(localStorage.getItem(NOTICES_NOTE)).toBeNull());
    expect(localStorage.getItem(EMAIL_NOTE)).not.toBeNull();
  });

  it("saves once and cannot be closed while saving", async () => {
    let resolve: (value: unknown) => void = () => undefined;
    mockEmail.mockReturnValue(new Promise((r) => (resolve = r)));
    render(tree());
    pickEmail("yes");
    pickNotices("yes");
    fireEvent.click(save());
    fireEvent.click(save());
    escape();

    expect(save()).toBeDisabled();
    expect(save()).toHaveAttribute("aria-busy", "true");
    expect(radio(emailCopy.question, emailCopy.no)).toBeDisabled();
    await act(async () => resolve({ announcement_emails: true }));
    await waitFor(() => expect(dialog()).not.toBeInTheDocument());
    expect(mockEmail).toHaveBeenCalledTimes(1);
    expect(mockNotices).toHaveBeenCalledTimes(1);
  });

  it.each([
    ["email", mockEmail, emailCopy, noticesCopy, en.profile.mcpNotices.saved],
    [
      "notices",
      mockNotices,
      noticesCopy,
      emailCopy,
      en.profile.announcementEmails.saved,
    ],
  ] as const)(
    "a failed %s request leaves only that question, with the error",
    async (_kind, failing, copy, other, saved) => {
      failing.mockRejectedValueOnce(new FakeApiError(500));
      render(tree());
      pickEmail("yes");
      pickNotices("yes");
      fireEvent.click(save());

      expect(await screen.findByRole("alert")).toHaveTextContent(
        emailCopy.failed,
      );
      expect(dialog()).toHaveAccessibleName(copy.question);
      expect(dialog()).toHaveFocus();
      expect(screen.queryByText(other.question)).not.toBeInTheDocument();
      expect(mockToast.mock.calls).toEqual([[{ title: saved }]]);

      fireEvent.click(button(copy.yes));
      await waitFor(() => expect(dialog()).not.toBeInTheDocument());
      expect(failing).toHaveBeenCalledTimes(2);
      expect(mockEmail.mock.calls.length + mockNotices.mock.calls.length).toBe(3);
    },
  );

  it("both failed: both stay with their choices, and save works again", async () => {
    mockEmail.mockRejectedValueOnce(new FakeApiError(500));
    mockNotices.mockRejectedValueOnce(new FakeApiError(429));
    render(tree());
    pickEmail("no");
    pickNotices("yes");
    fireEvent.click(save());

    expect(await screen.findAllByRole("alert")).toHaveLength(2);
    expect(radio(emailCopy.question, emailCopy.no)).toBeChecked();
    expect(radio(noticesCopy.question, noticesCopy.yes)).toBeChecked();
    expect(save()).toHaveFocus();
    expect(mockToast).not.toHaveBeenCalled();
    expect(auth.refetchUser).not.toHaveBeenCalled();

    fireEvent.click(save());
    await waitFor(() => expect(dialog()).not.toBeInTheDocument());
  });

  it("changed wording of one leaves its reload; the other's answer stands", async () => {
    mockNotices.mockRejectedValue(new FakeApiError(409, "MCPNOTICE-006"));
    render(tree());
    pickEmail("yes");
    pickNotices("yes");
    fireEvent.click(save());

    expect(await screen.findByText(emailCopy.stale)).toBeInTheDocument();
    expect(dialog()).toHaveAccessibleName(noticesCopy.question);
    expect(button(emailCopy.reload)).toHaveFocus();
    expect(screen.queryByRole("button", { name: noticesCopy.yes })).toBeNull();
    expect(mockEmail).toHaveBeenCalledTimes(1);
  });

  it("changed wording of one and a failure of the other: the failed one can be saved again", async () => {
    mockEmail.mockRejectedValueOnce(new FakeApiError(500));
    mockNotices.mockRejectedValue(new FakeApiError(409, "MCPNOTICE-006"));
    render(tree());
    pickEmail("yes");
    pickNotices("yes");
    fireEvent.click(save());

    expect(await screen.findByText(emailCopy.stale)).toBeInTheDocument();
    expect(screen.getAllByRole("radiogroup")).toHaveLength(1);
    expect(button(emailCopy.reload)).toHaveFocus();

    fireEvent.click(save());
    await waitFor(() =>
      expect(dialog()).toHaveAccessibleName(noticesCopy.question),
    );
    expect(mockEmail).toHaveBeenCalledTimes(2);
    // The changed question is not sent again.
    expect(mockNotices).toHaveBeenCalledTimes(1);
    expect(button(emailCopy.reload)).toHaveFocus();
  });

  it("not offered any more closes that question only", async () => {
    mockEmail.mockRejectedValueOnce(new FakeApiError(500));
    mockNotices.mockRejectedValue(new FakeApiError(409, "MCPNOTICE-005"));
    render(tree());
    pickEmail("yes");
    pickNotices("yes");
    fireEvent.click(save());

    await waitFor(() =>
      expect(dialog()).toHaveAccessibleName(emailCopy.question),
    );
    expect(mockToast.mock.calls).toEqual([
      [{ title: en.profile.mcpNotices.notOfferedNow }],
    ]);
  });

  it("asks only the email question in an outdated bundle", () => {
    auth.user = account({ mcp_notice_prompt_version: "later" });
    render(tree());
    expect(dialog()).toHaveAccessibleName(emailCopy.question);
    expect(screen.queryByRole("radio")).not.toBeInTheDocument();
  });

  it("a close of one not yet received leaves the other to ask", async () => {
    localStorage.setItem(EMAIL_NOTE, "1");
    render(tree());
    expect(dialog()).toHaveAccessibleName(noticesCopy.question);
    await waitFor(() =>
      expect(mockEmail.mock.calls).toEqual([["dismissed", null]]),
    );
    await waitFor(() => expect(localStorage.getItem(EMAIL_NOTE)).toBeNull());
    expect(dialog()).toHaveAccessibleName(noticesCopy.question);
    expect(mockNotices).not.toHaveBeenCalled();
  });
});
