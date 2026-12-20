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

  it("disables the buttons while the call runs", async () => {
    let resolve: (s: string) => void = () => {};
    mockAnswer.mockReturnValue(
      new Promise<string>((r) => {
        resolve = r;
      }),
    );
    renderWith([Q]);
    fireEvent.click(yes());
    await waitFor(() => expect(yes().hasAttribute("disabled")).toBe(true));
    expect(no().hasAttribute("disabled")).toBe(true);
    resolve("busy");
    await waitFor(() => expect(yes().hasAttribute("disabled")).toBe(false));
  });
});
