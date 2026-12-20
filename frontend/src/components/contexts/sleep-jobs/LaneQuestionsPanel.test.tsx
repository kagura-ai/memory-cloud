/**
 * LaneQuestionsPanel — Sleep's open questions with Yes and No (#3245).
 *
 * The call carries the memory id and the answer (the client confirms it for
 * the person at the keyboard). Each status gets its own message: recorded
 * and the statuses that change the list read it again; busy and no_room
 * leave the question open; failed and a thrown error are destructive.
 */

import { describe, it, expect, beforeEach, afterEach, vi } from "vitest";
import {
  render,
  screen,
  cleanup,
  fireEvent,
  waitFor,
} from "@testing-library/react";
import type { LaneQuestion } from "@/lib/api/sleepJobs";
import type { SleepList } from "./useSleepJobLists";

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

const mockAnswer = vi.fn();
vi.mock("@/lib/api/sleepJobs", () => ({
  answerLaneQuestion: (...a: unknown[]) => mockAnswer(...a),
}));

import { LaneQuestionsPanel } from "./LaneQuestionsPanel";

const Q: LaneQuestion = {
  memory_id: "m-1",
  question: "Is this a lasting fact about you?",
  about: "Allergic to peanuts",
  asked_at: "2026-01-01T00:00:00Z",
  expires_at: "2026-01-31T00:00:00Z",
};

const onAnswered = vi.fn();
const onStateStale = vi.fn();

function renderWith(
  data: LaneQuestion[] | null,
  error: unknown = null,
): SleepList<LaneQuestion[]> {
  const list = { data, error, loading: false, reload: vi.fn() };
  render(
    <LaneQuestionsPanel
      contextId="ctx-1"
      questions={list}
      onAnswered={onAnswered}
      onStateStale={onStateStale}
    />,
  );
  return list;
}

function yes() {
  return screen.getByRole("button", {
    name: "ask.yesFor(about=Allergic to peanuts)",
  });
}
function no() {
  return screen.getByRole("button", {
    name: "ask.noFor(about=Allergic to peanuts)",
  });
}

beforeEach(() => {
  vi.clearAllMocks();
  onAnswered.mockResolvedValue(undefined);
  onStateStale.mockResolvedValue(undefined);
});

afterEach(() => cleanup());

describe("questions", () => {
  it("shows the question, what it is about and until when", () => {
    renderWith([Q]);
    expect(screen.getByText(Q.question)).toBeTruthy();
    expect(screen.getByText(Q.about)).toBeTruthy();
    expect(screen.getByText(/^ask\.openUntil\(date=/)).toBeTruthy();
  });

  it("shows an empty state", () => {
    renderWith([]);
    expect(screen.getByText("ask.emptyTitle")).toBeTruthy();
  });

  it("shows a read error with a retry", () => {
    const list = renderWith(null, new Error("Over capacity"));
    expect(screen.getByRole("alert").textContent).toContain("Over capacity");
    fireEvent.click(screen.getByRole("button", { name: "retry" }));
    expect(list.reload).toHaveBeenCalled();
  });

  it.each([
    ["yes", yes],
    ["no", no],
  ] as const)(
    "%s calls the route with the memory id",
    async (answer, button) => {
      mockAnswer.mockResolvedValue("recorded");
      renderWith([Q]);
      fireEvent.click(button());
      await waitFor(() =>
        expect(mockAnswer).toHaveBeenCalledWith("ctx-1", "m-1", answer),
      );
    },
  );

  it("recorded: a toast and the lists are read again", async () => {
    mockAnswer.mockResolvedValue("recorded");
    renderWith([Q]);
    fireEvent.click(yes());
    await waitFor(() => expect(onAnswered).toHaveBeenCalledTimes(1));
    expect(mockToast).toHaveBeenCalledWith(
      expect.objectContaining({ description: "answer.recorded" }),
    );
  });

  it.each([["busy"], ["no_room"]])(
    "%s: says so, the question stays and nothing is read again",
    async (status) => {
      mockAnswer.mockResolvedValue(status);
      renderWith([Q]);
      fireEvent.click(yes());
      await waitFor(() =>
        expect(mockToast).toHaveBeenCalledWith({
          title: "answer.notRecorded",
          description: `answer.${status}`,
        }),
      );
      expect(onAnswered).not.toHaveBeenCalled();
      await waitFor(() => expect(yes().hasAttribute("disabled")).toBe(false));
    },
  );

  it.each([
    ["not_open"],
    ["binding_type_filter"],
    ["not_private"],
    ["not_writable"],
  ])("%s: says so and the lists are read again", async (status) => {
    mockAnswer.mockResolvedValue(status);
    renderWith([Q]);
    fireEvent.click(no());
    await waitFor(() => expect(onAnswered).toHaveBeenCalledTimes(1));
    expect(mockToast).toHaveBeenCalledWith({
      title: "answer.notRecorded",
      description: `answer.${status}`,
    });
  });

  // #3245: the context changed (it left private, or the person cannot
  // write there any more): the jobs' state is read again too.
  it.each([
    ["not_private", 1],
    ["not_writable", 1],
    ["not_open", 0],
    ["binding_type_filter", 0],
    ["busy", 0],
    ["recorded", 0],
  ])("%s: the jobs' state is read again %i time(s)", async (status, times) => {
    mockAnswer.mockResolvedValue(status);
    renderWith([Q]);
    fireEvent.click(yes());
    await waitFor(() => expect(mockToast).toHaveBeenCalled());
    await waitFor(() => expect(onStateStale).toHaveBeenCalledTimes(times));
  });

  it.each([["failed"], ["unconfirmed"], ["something_new"]])(
    "%s: a destructive toast",
    async (status) => {
      mockAnswer.mockResolvedValue(status);
      renderWith([Q]);
      fireEvent.click(yes());
      await waitFor(() =>
        expect(mockToast).toHaveBeenCalledWith(
          expect.objectContaining({
            description: "answer.failed",
            variant: "destructive",
          }),
        ),
      );
      expect(onAnswered).not.toHaveBeenCalled();
    },
  );

  it("a thrown error: a destructive toast with its message", async () => {
    mockAnswer.mockRejectedValue(new Error("Forbidden"));
    renderWith([Q]);
    fireEvent.click(yes());
    await waitFor(() =>
      expect(mockToast).toHaveBeenCalledWith(
        expect.objectContaining({
          description: "Forbidden",
          variant: "destructive",
        }),
      ),
    );
  });

  it("marks the buttons unavailable while the call runs, keeping the focus", async () => {
    let resolve: (s: string) => void = () => {};
    mockAnswer.mockReturnValue(
      new Promise<string>((r) => {
        resolve = r;
      }),
    );
    renderWith([Q]);
    yes().focus();
    fireEvent.click(yes());
    await waitFor(() =>
      expect(yes().getAttribute("aria-disabled")).toBe("true"),
    );
    expect(no().getAttribute("aria-disabled")).toBe("true");
    // aria-disabled, not disabled: the pressed button keeps the focus.
    expect(yes().hasAttribute("disabled")).toBe(false);
    expect(document.activeElement).toBe(yes());
    // A second press while the call runs sends nothing.
    fireEvent.click(no());
    expect(mockAnswer).toHaveBeenCalledTimes(1);
    resolve("busy");
    await waitFor(() =>
      expect(yes().hasAttribute("aria-disabled")).toBe(false),
    );
    expect(document.activeElement).toBe(yes());
  });
});

describe("focus after an answer", () => {
  const QS: LaneQuestion[] = ["a", "b", "c"].map((id) => ({
    ...Q,
    memory_id: `m-${id}`,
    about: `About ${id}`,
  }));

  /** Renders the list; onAnswered re-renders it without `gone`. */
  function renderAnswering(list: LaneQuestion[], gone: string) {
    const props = (data: LaneQuestion[]) => ({
      contextId: "ctx-1",
      questions: { data, error: null, loading: false, reload: vi.fn() },
    });
    const view = render(
      <LaneQuestionsPanel {...props(list)} onAnswered={onAnswered} />,
    );
    onAnswered.mockImplementation(async () => {
      view.rerender(
        <LaneQuestionsPanel
          {...props(list.filter((q) => q.memory_id !== gone))}
          onAnswered={onAnswered}
        />,
      );
    });
  }

  function yesFor(about: string) {
    return screen.getByRole("button", { name: `ask.yesFor(about=${about})` });
  }

  it("moves to the question that took the answered one's place", async () => {
    mockAnswer.mockResolvedValue("recorded");
    renderAnswering(QS, "m-b");
    yesFor("About b").focus();
    fireEvent.click(yesFor("About b"));
    await waitFor(() => expect(document.activeElement).toBe(yesFor("About c")));
  });

  it("moves to the last question when the last one was answered", async () => {
    mockAnswer.mockResolvedValue("not_open");
    renderAnswering(QS, "m-c");
    yesFor("About c").focus();
    fireEvent.click(yesFor("About c"));
    await waitFor(() => expect(document.activeElement).toBe(yesFor("About b")));
  });

  it("moves to the heading when no question is left", async () => {
    mockAnswer.mockResolvedValue("recorded");
    renderAnswering([QS[0]], "m-a");
    yesFor("About a").focus();
    fireEvent.click(yesFor("About a"));
    await waitFor(() =>
      expect(document.activeElement).toBe(
        screen.getByRole("heading", { name: "ask.title" }),
      ),
    );
  });

  it("leaves the focus alone when it went elsewhere during the call", async () => {
    mockAnswer.mockResolvedValue("recorded");
    renderAnswering(QS, "m-b");
    const outside = document.createElement("button");
    document.body.appendChild(outside);
    try {
      fireEvent.click(yesFor("About b"));
      outside.focus();
      await waitFor(() => expect(onAnswered).toHaveBeenCalled());
      await waitFor(() => expect(screen.queryByText("About b")).toBeNull());
      expect(document.activeElement).toBe(outside);
    } finally {
      outside.remove();
    }
  });
});
