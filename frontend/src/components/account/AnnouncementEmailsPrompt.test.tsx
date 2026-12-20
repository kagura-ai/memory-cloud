/**
 * The one-time announcement-email question (#3264): when it shows (also: not
 * while another first-run dialog holds it), that no answer is focused or
 * selected on open, what each way of closing sends, a close the server did
 * not get (kept closed here, sent again on the next load), the error states
 * inside the dialog (changed wording leaves only a reload), and that its
 * question is the sign-up checkbox's sentence in en and ja (the real
 * catalogs).
 */
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import { NextIntlClientProvider } from "next-intl";

import en from "@/messages/en.json";
import ja from "@/messages/ja.json";
import type { User } from "@/lib/auth/auth";

const mockClose = vi.fn();
vi.mock("@/lib/api/announcementEmails", () => ({
  closeAnnouncementPrompt: (...args: unknown[]) => mockClose(...args),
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

const nav = { pathname: "/workspace/dashboard", search: "" };
vi.mock("next/navigation", () => ({
  usePathname: () => nav.pathname,
  useSearchParams: () => new URLSearchParams(nav.search),
}));

import { AnnouncementEmailsPrompt } from "./AnnouncementEmailsPrompt";
import { useHoldAnnouncementPrompt } from "./announcementPromptHold";
import { AnnouncementEmailsOptIn } from "@/components/auth/AnnouncementEmailsOptIn";

const V = "2026-11";

function account(overrides: Partial<User> = {}): User {
  return {
    id: "u1",
    email: "u1@example.test",
    name: "U1",
    announcement_prompt_version: V,
    ...overrides,
  };
}

function renderPrompt(locale: "en" | "ja" = "en") {
  return render(
    <NextIntlClientProvider
      locale={locale}
      messages={locale === "en" ? en : ja}
      timeZone="UTC"
    >
      <AnnouncementEmailsPrompt />
    </NextIntlClientProvider>,
  );
}

const dialog = () => screen.queryByRole("dialog");
const yes = () => screen.getByRole("button", { name: en.announcementEmails.prompt.yes });
const no = () => screen.getByRole("button", { name: en.announcementEmails.prompt.no });

const CLOSE_NOTE = "announcementPrompt:u1:closed";

function Holder({ hold }: { hold: boolean }) {
  useHoldAnnouncementPrompt(hold);
  return null;
}

beforeEach(() => {
  localStorage.clear();
  mockClose.mockReset();
  mockToast.mockReset();
  auth.user = account();
  auth.refetchUser = vi.fn().mockResolvedValue(null);
  nav.pathname = "/workspace/dashboard";
  nav.search = "";
});

afterEach(() => {
  cleanup();
});

describe("AnnouncementEmailsPrompt: when it shows", () => {
  it("shows for an account the server asks about", () => {
    renderPrompt();
    expect(dialog()).toBeInTheDocument();
    expect(dialog()).toHaveAccessibleName(
      en.announcementEmails.prompt.question,
    );
    // The question, then what closing it does, both read out on open.
    expect(dialog()).toHaveAccessibleDescription(
      `${en.announcementEmails.optIn} ${en.announcementEmails.prompt.closeNote}`,
    );
  });

  it.each([
    ["no version", { announcement_prompt_version: null }],
    ["an older backend", { announcement_prompt_version: undefined }],
    ["updated terms pending", { terms_acceptance_required: true }],
    ["second-step set-up pending", { mfa_enrolment_required: true }],
    ["a workspace choice pending", { workspace_selection_required: true }],
  ])("does not show with %s", (_label, overrides) => {
    auth.user = account(overrides as Partial<User>);
    renderPrompt();
    expect(dialog()).not.toBeInTheDocument();
  });

  it("does not show without a user", () => {
    auth.user = null;
    renderPrompt();
    expect(dialog()).not.toBeInTheDocument();
  });

  it.each([
    ["account settings", "/profile", ""],
    ["an application return", "/workspace/settings/plan", "return=kagura-public"],
    ["a Slack install return", "/workspace/integrations/connectors", "slack_install=h"],
  ])("does not show on %s", (_label, pathname, search) => {
    nav.pathname = pathname;
    nav.search = search;
    renderPrompt();
    expect(dialog()).not.toBeInTheDocument();
  });
});

describe("AnnouncementEmailsPrompt: layout", () => {
  it("draws no focus ring around the dialog itself", () => {
    renderPrompt();
    const content = screen.getByTestId("announcement-emails-prompt");
    expect(content).toHaveFocus();
    // The dialog takes focus so Enter picks nothing; the ring belongs on
    // the buttons, not on the whole panel.
    expect(content).toHaveClass("focus:outline-none");
  });

  it("gives both answers the same look and size", () => {
    renderPrompt();
    expect(yes().className).toBe(no().className);
    expect(yes()).toHaveClass("w-full");
  });

  it("asks a question as its title, with a decorative mail icon", () => {
    renderPrompt("ja");
    expect(dialog()).toHaveAccessibleName(
      ja.announcementEmails.prompt.question,
    );
    const icon = screen.getByTestId("announcement-emails-prompt-icon");
    expect(icon).toHaveAttribute("aria-hidden", "true");
  });
});

describe("AnnouncementEmailsPrompt: another first-run dialog", () => {
  function renderWithHolder(hold: boolean) {
    return render(
      <NextIntlClientProvider locale="en" messages={en} timeZone="UTC">
        <AnnouncementEmailsPrompt />
        <Holder hold={hold} />
      </NextIntlClientProvider>,
    );
  }

  it("stays closed while held, records nothing, and opens once released", () => {
    const view = renderWithHolder(true);
    expect(dialog()).not.toBeInTheDocument();

    view.rerender(
      <NextIntlClientProvider locale="en" messages={en} timeZone="UTC">
        <AnnouncementEmailsPrompt />
        <Holder hold={false} />
      </NextIntlClientProvider>,
    );

    expect(dialog()).toBeInTheDocument();
    expect(mockClose).not.toHaveBeenCalled();
  });

  it("gives way to a dialog that opens after it", () => {
    const view = renderWithHolder(false);
    expect(dialog()).toBeInTheDocument();

    view.rerender(
      <NextIntlClientProvider locale="en" messages={en} timeZone="UTC">
        <AnnouncementEmailsPrompt />
        <Holder hold />
      </NextIntlClientProvider>,
    );

    expect(dialog()).not.toBeInTheDocument();
    // Giving way is not a close: nothing is sent and it comes back.
    expect(mockClose).not.toHaveBeenCalled();
    view.unmount();
    renderPrompt();
    expect(dialog()).toBeInTheDocument();
  });
});

describe("AnnouncementEmailsPrompt: answering and closing", () => {
  it("focuses the dialog itself, with neither answer focused or pressed", () => {
    renderPrompt();
    const content = screen.getByTestId("announcement-emails-prompt");
    expect(content).toHaveFocus();
    expect(yes()).not.toHaveFocus();
    expect(no()).not.toHaveFocus();
    expect(yes()).toBeEnabled();
    expect(no()).toBeEnabled();
    expect(screen.queryByRole("checkbox")).not.toBeInTheDocument();
  });

  it.each([
    ["yes", () => yes(), en.profile.announcementEmails.saved],
    ["no", () => no(), en.announcementEmails.prompt.savedNo],
  ] as const)("%s records the answer with the version and closes", async (answer, button, toast) => {
    mockClose.mockResolvedValue({
      recorded: true,
      answered: true,
      announcement_emails: answer === "yes",
    });
    renderPrompt();

    fireEvent.click(button());

    await waitFor(() => expect(dialog()).not.toBeInTheDocument());
    expect(mockClose).toHaveBeenCalledTimes(1);
    expect(mockClose).toHaveBeenCalledWith(answer, V);
    expect(mockToast).toHaveBeenCalledWith({ title: toast });
    expect(auth.refetchUser).toHaveBeenCalled();
  });

  it("names the account's answer when an earlier answer stays", async () => {
    // Turned off in account settings in another tab: a late "yes" changes
    // nothing on the server, and the toast says what the account has.
    mockClose.mockResolvedValue({
      recorded: false,
      answered: true,
      announcement_emails: false,
      source: "settings",
    });
    renderPrompt();

    fireEvent.click(yes());

    await waitFor(() => expect(dialog()).not.toBeInTheDocument());
    expect(mockToast).toHaveBeenCalledWith({
      title: en.announcementEmails.prompt.savedNo,
    });
  });

  it("a double click sends one request", async () => {
    let resolve: (value: unknown) => void = () => undefined;
    mockClose.mockReturnValue(new Promise((r) => (resolve = r)));
    renderPrompt();

    fireEvent.click(yes());
    fireEvent.click(yes());
    fireEvent.click(no());

    expect(mockClose).toHaveBeenCalledTimes(1);
    expect(yes()).toBeDisabled();
    expect(yes()).toHaveAttribute("aria-busy", "true");
    await act(async () => resolve({ recorded: true }));
    await waitFor(() => expect(dialog()).not.toBeInTheDocument());
  });

  it("Escape closes it without an answer", async () => {
    mockClose.mockResolvedValue({ recorded: false });
    renderPrompt();

    fireEvent.keyDown(screen.getByTestId("announcement-emails-prompt"), {
      key: "Escape",
    });

    await waitFor(() => expect(dialog()).not.toBeInTheDocument());
    expect(mockClose).toHaveBeenCalledWith("dismissed", null);
    expect(mockToast).not.toHaveBeenCalled();
    await waitFor(() => expect(auth.refetchUser).toHaveBeenCalled());
    // The server has the close: no note is left behind.
    expect(localStorage.getItem(CLOSE_NOTE)).toBeNull();
  });

  it("the close button closes it without an answer", async () => {
    mockClose.mockResolvedValue({ recorded: false });
    renderPrompt();

    fireEvent.click(screen.getByRole("button", { name: "Close" }));

    await waitFor(() => expect(dialog()).not.toBeInTheDocument());
    expect(mockClose).toHaveBeenCalledWith("dismissed", null);
  });

  it("closes at once even when the dismissal request fails", async () => {
    mockClose.mockRejectedValue(new FakeApiError(500));
    renderPrompt();

    fireEvent.keyDown(screen.getByTestId("announcement-emails-prompt"), {
      key: "Escape",
    });

    await waitFor(() => expect(dialog()).not.toBeInTheDocument());
    expect(mockToast).not.toHaveBeenCalled();
    await waitFor(() => expect(mockClose).toHaveBeenCalledTimes(1));
    expect(localStorage.getItem(CLOSE_NOTE)).not.toBeNull();
    expect(auth.refetchUser).not.toHaveBeenCalled();
  });

  it("a close the server did not get stays closed on the next load and is sent again", async () => {
    // The previous page load noted a close whose request failed; the server
    // still offers the prompt.
    localStorage.setItem(CLOSE_NOTE, "1");
    mockClose.mockResolvedValue({ recorded: false });
    renderPrompt();

    expect(dialog()).not.toBeInTheDocument();
    await waitFor(() => expect(mockClose).toHaveBeenCalledWith("dismissed", null));
    expect(mockClose).toHaveBeenCalledTimes(1);
    await waitFor(() => expect(localStorage.getItem(CLOSE_NOTE)).toBeNull());
    expect(auth.refetchUser).toHaveBeenCalled();
  });

  it("keeps the note when sending the close again fails", async () => {
    localStorage.setItem(CLOSE_NOTE, "1");
    mockClose.mockRejectedValue(new FakeApiError(503));
    renderPrompt();

    await waitFor(() => expect(mockClose).toHaveBeenCalledTimes(1));
    expect(dialog()).not.toBeInTheDocument();
    expect(localStorage.getItem(CLOSE_NOTE)).not.toBeNull();
  });

  it("another account's note does not close it", () => {
    localStorage.setItem("announcementPrompt:u2:closed", "1");
    renderPrompt();

    expect(dialog()).toBeInTheDocument();
    expect(mockClose).not.toHaveBeenCalled();
  });

  it("a stale-wording 409 shows the stale message inside the dialog and reloads the user", async () => {
    mockClose.mockRejectedValue(new FakeApiError(409, "ANNOUNCE-002"));
    renderPrompt();

    fireEvent.click(yes());

    expect(await screen.findByText(en.announcementEmails.prompt.stale)).toBeInTheDocument();
    expect(dialog()).toBeInTheDocument();
    expect(auth.refetchUser).toHaveBeenCalled();
    expect(mockToast).not.toHaveBeenCalled();
  });

  it("after a stale-wording 409 only a reload is offered, never an answer to the old sentence", async () => {
    mockClose.mockRejectedValue(new FakeApiError(409, "ANNOUNCE-002"));
    // The refetched user carries the new wording version.
    auth.refetchUser = vi.fn().mockImplementation(async () => {
      auth.user = account({ announcement_prompt_version: "2026-12" });
      return auth.user;
    });
    const reload = vi.fn();
    const original = window.location;
    Object.defineProperty(window, "location", {
      configurable: true,
      value: { ...original, reload },
    });
    try {
      renderPrompt();
      fireEvent.click(yes());

      const button = await screen.findByRole("button", {
        name: en.announcementEmails.prompt.reload,
      });
      expect(screen.queryByRole("button", { name: en.announcementEmails.prompt.yes })).toBeNull();
      expect(screen.queryByRole("button", { name: en.announcementEmails.prompt.no })).toBeNull();
      expect(button).toHaveFocus();

      fireEvent.click(button);
      expect(reload).toHaveBeenCalledTimes(1);
      expect(mockClose).toHaveBeenCalledTimes(1);
    } finally {
      Object.defineProperty(window, "location", { configurable: true, value: original });
    }
  });

  it("a 409 without a known code is treated as changed wording", async () => {
    mockClose.mockRejectedValue(new FakeApiError(409));
    renderPrompt();

    fireEvent.click(yes());

    expect(await screen.findByText(en.announcementEmails.prompt.stale)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: en.announcementEmails.prompt.reload })).toBeInTheDocument();
  });

  it("a not-offered 409 closes the prompt with a note and reloads the user", async () => {
    mockClose.mockRejectedValue(new FakeApiError(409, "ANNOUNCE-001"));
    renderPrompt();

    fireEvent.click(yes());

    await waitFor(() => expect(dialog()).not.toBeInTheDocument());
    expect(mockToast).toHaveBeenCalledWith({ title: en.announcementEmails.prompt.notOffered });
    expect(auth.refetchUser).toHaveBeenCalled();
    expect(screen.queryByText(en.announcementEmails.prompt.stale)).toBeNull();
    expect(mockClose).toHaveBeenCalledTimes(1);
  });

  it("another failure shows an error inside the dialog and enables the buttons again", async () => {
    mockClose.mockRejectedValueOnce(new FakeApiError(500));
    renderPrompt();

    fireEvent.click(no());

    expect(await screen.findByRole("alert")).toHaveTextContent(
      en.announcementEmails.prompt.failed,
    );
    expect(no()).toBeEnabled();
    expect(yes()).toBeEnabled();

    mockClose.mockResolvedValueOnce({ recorded: true });
    fireEvent.click(no());
    await waitFor(() => expect(dialog()).not.toBeInTheDocument());
    expect(mockClose).toHaveBeenCalledTimes(2);
  });

  it("another account in the same tab gets its own prompt", async () => {
    mockClose.mockResolvedValue({ recorded: false });
    const view = renderPrompt();
    fireEvent.click(screen.getByRole("button", { name: "Close" }));
    await waitFor(() => expect(dialog()).not.toBeInTheDocument());

    auth.user = account({ id: "u2" });
    view.rerender(
      <NextIntlClientProvider locale="en" messages={en} timeZone="UTC">
        <AnnouncementEmailsPrompt />
      </NextIntlClientProvider>,
    );

    expect(dialog()).toBeInTheDocument();
  });
});

describe("AnnouncementEmailsPrompt: wording", () => {
  it.each([
    ["en", en],
    ["ja", ja],
  ] as const)("asks with the sign-up checkbox's sentence (%s)", (locale, messages) => {
    const checkbox = render(
      <NextIntlClientProvider locale={locale} messages={messages} timeZone="UTC">
        <AnnouncementEmailsOptIn checked={false} onCheckedChange={() => undefined} />
      </NextIntlClientProvider>,
    );
    const label = checkbox.container.textContent ?? "";
    checkbox.unmount();
    expect(label).toBe(messages.announcementEmails.optIn);

    renderPrompt(locale);

    expect(dialog()).toHaveAccessibleDescription(
      `${label} ${messages.announcementEmails.prompt.closeNote}`,
    );
  });

  it.each([
    ["en", en],
    ["ja", ja],
  ] as const)("adds no second copy of that sentence (%s)", (_locale, messages) => {
    const sentence = messages.announcementEmails.optIn;
    for (const value of Object.values(messages.announcementEmails.prompt)) {
      expect(value).not.toContain(sentence);
    }
  });
});
