/**
 * StoreTurnsSection — the context's `store_turns` setting (#3091).
 *
 * Hidden while the deployment does not store turns and the setting is off.
 * Turning it on shows the notice with an acknowledgement checkbox and sends
 * the notice version the server gave; a server whose notice version differs
 * from the copy this build ships has its own text shown. Turning it off asks
 * once. The retention field takes 1 to 365 days, empty for the default.
 * Version 2 of the notice names the hold for turns the judge model has not
 * judged yet, and the section shows how many are not judged yet (#3098).
 * Version 3 (#3104) links the privacy policy, its checkbox is consent, a 409
 * `store_turns_notice_required` reads the status again and shows the new
 * notice, and turning off stays open to whoever may withdraw (`can_turn_off`).
 */

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import type { StoreTurns } from "@/lib/types/context";
import en from "@/messages/en.json";
import ja from "@/messages/ja.json";

vi.mock("next-intl", () => ({
  useTranslations: () => (k: string, values?: Record<string, unknown>) =>
    values
      ? `${k}(${Object.entries(values)
          .map(([name, v]) => `${name}=${String(v)}`)
          .join(",")})`
      : k,
  useFormatter: () => ({
    dateTime: (d: Date) => d.toISOString(),
  }),
}));

const mockToast = vi.fn();
vi.mock("@/hooks/use-toast", () => ({
  useToast: () => ({ toast: mockToast }),
}));

const mockUpdate = vi.fn();
const mockGet = vi.fn();
vi.mock("@/lib/api/contexts", () => ({
  updateStoreTurns: (...a: unknown[]) => mockUpdate(...a),
  getStoreTurns: (...a: unknown[]) => mockGet(...a),
}));

import { ApiError } from "@/lib/api/base";
import { PRIVACY_URL } from "@/components/auth/TermsAgreement";
import { StoreTurnsSection, STORE_TURNS_NOTICE_VERSION } from "./StoreTurnsSection";

function status(overrides: Partial<StoreTurns> = {}): StoreTurns {
  return {
    enabled: false,
    send: false,
    reason: "off",
    type: "conversation",
    retention_days: 30,
    turn_retention_days: null,
    retention_default_days: 30,
    tombstone_grace_days: 7,
    changed_at: null,
    changed_by: null,
    turn_count: 0,
    unjudged_count: 0,
    unjudged_hold_days: 7,
    can_change: true,
    disabled_reason: null,
    can_turn_off: true,
    notice: "SERVER NOTICE TEXT",
    notice_version: "3",
    also_changed: [],
    ...overrides,
  };
}

function renderSection(s: StoreTurns | null, onChanged = vi.fn()) {
  render(
    <StoreTurnsSection
      contextId="ctx-1"
      status={s}
      loading={false}
      error={null}
      onChanged={onChanged}
    />,
  );
  return onChanged;
}

beforeEach(() => {
  mockUpdate.mockReset();
  mockGet.mockReset();
  mockToast.mockReset();
});

afterEach(() => {
  cleanup();
});

describe("StoreTurnsSection", () => {
  it("ships the copy of notice version 3", () => {
    expect(STORE_TURNS_NOTICE_VERSION).toBe("3");
  });

  it("is hidden when the deployment does not store turns and it is off", () => {
    renderSection(status({ disabled_reason: "deployment", can_change: false }));
    expect(screen.queryByText("title")).toBeNull();
    expect(screen.queryByRole("switch")).toBeNull();
  });

  it("stays visible while on when the deployment pauses it, with the paused line", () => {
    renderSection(
      status({
        enabled: true,
        send: false,
        reason: "deployment",
        disabled_reason: "deployment",
        can_change: false,
      }),
    );
    expect(screen.getByText("title")).toBeInTheDocument();
    expect(
      screen.getByText("paused(reason=pausedReason.deployment)"),
    ).toBeInTheDocument();
    // Turning off stays possible.
    expect(screen.getByRole("switch")).not.toBeDisabled();
  });

  it("shows the plan pause reason", () => {
    renderSection(status({ enabled: true, send: false, reason: "plan" }));
    expect(screen.getByText("paused(reason=pausedReason.plan)")).toBeInTheDocument();
  });

  it("shows no paused line while turns are sent", () => {
    renderSection(status({ enabled: true, send: true, reason: null }));
    expect(screen.queryByText(/^paused/)).toBeNull();
  });

  it.each(["permission", "plan", "mark_off", "not_private", "share_key", "web_session"] as const)(
    "disables the switch with the reason text for %s",
    (reason) => {
      renderSection(status({ can_change: false, disabled_reason: reason }));
      expect(screen.getByRole("switch")).toBeDisabled();
      expect(screen.getByText(`disabled.${reason}`)).toBeInTheDocument();
    },
  );

  it("keeps the switch disabled while on for a caller who may not turn it off", () => {
    renderSection(
      status({
        enabled: true,
        send: true,
        reason: null,
        can_change: false,
        disabled_reason: "permission",
        can_turn_off: false,
      }),
    );
    expect(screen.getByRole("switch")).toBeDisabled();
    expect(screen.getByText("disabled.permission")).toBeInTheDocument();
  });

  it("lets the person whose context it is turn it off whatever their role (#3104)", async () => {
    mockUpdate.mockResolvedValue(status({ can_change: false, disabled_reason: "permission" }));
    renderSection(
      status({
        enabled: true,
        send: true,
        reason: null,
        can_change: false,
        disabled_reason: "permission",
        can_turn_off: true,
      }),
    );
    const toggle = screen.getByRole("switch");
    expect(toggle).not.toBeDisabled();
    expect(screen.queryByText("disabled.permission")).toBeNull();
    fireEvent.click(toggle);
    fireEvent.click(await screen.findByRole("button", { name: "turnOff" }));
    await waitFor(() =>
      expect(mockUpdate).toHaveBeenCalledWith("ctx-1", { enabled: false }),
    );
  });

  it("opens the notice; confirm is disabled until the box is checked; sends the version", async () => {
    const next = status({ enabled: true, send: true, reason: null, also_changed: ["user_facts_lane"] });
    mockUpdate.mockResolvedValue(next);
    const onChanged = renderSection(status());

    fireEvent.click(screen.getByRole("switch"));
    expect(await screen.findByText("notice.title")).toBeInTheDocument();
    // The translated copy of version 3, with the deployment's figures and
    // the hold for turns the judge model has not judged yet (#3098).
    expect(
      screen.getByText("notice.p5Hold(retentionDays=30,holdDays=7,graceDays=7)"),
    ).toBeInTheDocument();
    expect(screen.queryByText(/^notice\.p5\(/)).toBeNull();
    for (const p of ["p1", "p2", "p3", "p4", "p6", "p7"]) {
      expect(
        screen.getByText(`notice.${p}(retentionDays=30,graceDays=7)`),
      ).toBeInTheDocument();
    }
    // #3104: the privacy policy, at the deployment's existing link.
    expect(screen.getByRole("link", { name: "notice.privacyLink" })).toHaveAttribute(
      "href",
      PRIVACY_URL,
    );
    expect(screen.queryByText("SERVER NOTICE TEXT")).toBeNull();

    const confirm = screen.getByRole("button", { name: "confirm" });
    expect(confirm).toBeDisabled();
    fireEvent.click(screen.getByRole("checkbox"));
    expect(confirm).not.toBeDisabled();
    fireEvent.click(confirm);

    await waitFor(() =>
      expect(mockUpdate).toHaveBeenCalledWith("ctx-1", { enabled: true, ack: "3" }),
    );
    await waitFor(() => expect(onChanged).toHaveBeenCalledWith(next));
    expect(mockToast).toHaveBeenCalledWith(
      expect.objectContaining({ title: "enabledToast", description: "alsoChangedLane" }),
    );
  });

  it("shows the server's notice and sends its version when it differs from this build's", async () => {
    mockUpdate.mockResolvedValue(status({ enabled: true, send: true, reason: null }));
    renderSection(status({ notice_version: "4", notice: "Line one\nLine two" }));

    fireEvent.click(screen.getByRole("switch"));
    expect(await screen.findByText("Line one")).toBeInTheDocument();
    expect(screen.getByText("Line two")).toBeInTheDocument();
    expect(screen.queryByText("notice.p1")).toBeNull();

    fireEvent.click(screen.getByRole("checkbox"));
    fireEvent.click(screen.getByRole("button", { name: "confirm" }));
    await waitFor(() =>
      expect(mockUpdate).toHaveBeenCalledWith("ctx-1", { enabled: true, ack: "4" }),
    );
  });

  it("names no hold in the notice where the deployment has none (#3098)", async () => {
    renderSection(status({ unjudged_hold_days: 0 }));
    fireEvent.click(screen.getByRole("switch"));
    await screen.findByText("notice.title");
    expect(screen.getByText("notice.p5(retentionDays=30,graceDays=7)")).toBeInTheDocument();
    expect(screen.queryByText(/^notice\.p5Hold/)).toBeNull();
  });

  it("cancelling the notice sends nothing", async () => {
    renderSection(status());
    fireEvent.click(screen.getByRole("switch"));
    await screen.findByText("notice.title");
    fireEvent.click(screen.getByRole("button", { name: "cancel" }));
    await waitFor(() => expect(screen.queryByText("notice.title")).toBeNull());
    expect(mockUpdate).not.toHaveBeenCalled();
  });

  it("shows a refusal inside the notice dialog", async () => {
    mockUpdate.mockRejectedValue(new Error("Revoke this context's share keys first."));
    renderSection(status());
    fireEvent.click(screen.getByRole("switch"));
    await screen.findByText("notice.title");
    fireEvent.click(screen.getByRole("checkbox"));
    fireEvent.click(screen.getByRole("button", { name: "confirm" }));
    expect(
      await screen.findByText("Revoke this context's share keys first."),
    ).toBeInTheDocument();
  });

  it("reads the status again when the notice changed meanwhile (#3104)", async () => {
    mockUpdate.mockRejectedValue(
      new ApiError({
        message: "Show the notice to the user and send its version as ack.",
        status: 409,
        details: { reason: "store_turns_notice_required", notice_version: "4" },
      }),
    );
    const fresh = status({ notice_version: "4", notice: "New line" });
    mockGet.mockResolvedValue(fresh);
    const onChanged = renderSection(status());
    fireEvent.click(screen.getByRole("switch"));
    await screen.findByText("notice.title");
    fireEvent.click(screen.getByRole("checkbox"));
    fireEvent.click(screen.getByRole("button", { name: "confirm" }));

    await waitFor(() => expect(mockGet).toHaveBeenCalledWith("ctx-1"));
    await waitFor(() => expect(onChanged).toHaveBeenCalledWith(fresh));
    expect(await screen.findByText("notice.changed")).toBeInTheDocument();
    // No error string; the consent has to be given again.
    expect(screen.queryByText(/send its version as ack/)).toBeNull();
    expect(screen.getByRole("checkbox")).not.toBeChecked();
    expect(screen.getByRole("button", { name: "confirm" })).toBeDisabled();
  });

  it("turning off asks once, says nothing is deleted, and sends enabled false", async () => {
    const next = status();
    mockUpdate.mockResolvedValue(next);
    const onChanged = renderSection(status({ enabled: true, send: true, reason: null }));

    fireEvent.click(screen.getByRole("switch"));
    expect(await screen.findByText("turnOffConfirm")).toBeInTheDocument();
    expect(mockUpdate).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "turnOff" }));
    await waitFor(() =>
      expect(mockUpdate).toHaveBeenCalledWith("ctx-1", { enabled: false }),
    );
    await waitFor(() => expect(onChanged).toHaveBeenCalledWith(next));
  });

  it("shows the count of stored turns and the last change", () => {
    renderSection(
      status({ enabled: true, send: true, reason: null, turn_count: 12, changed_at: "2026-12-01T10:00:00Z" }),
    );
    expect(screen.getByText("turnCount(count=12)")).toBeInTheDocument();
    expect(
      screen.getByText("lastChanged(date=2026-12-01T10:00:00.000Z)"),
    ).toBeInTheDocument();
  });

  it("shows the turns not judged yet when there are some (#3098)", () => {
    renderSection(status({ enabled: true, send: true, reason: null, turn_count: 12, unjudged_count: 3 }));
    expect(screen.getByText("unjudgedCount(count=3)")).toBeInTheDocument();
  });

  it("asks for consent in both languages (#3104)", () => {
    expect(en.contexts.storeTurns.confirmCheckbox).toContain("I consent");
    expect(ja.contexts.storeTurns.confirmCheckbox).toContain("同意します");
    expect(Object.keys(ja.contexts.storeTurns.notice)).toEqual(
      Object.keys(en.contexts.storeTurns.notice),
    );
    expect(en.contexts.storeTurns.turnOffConfirm).toContain("refused");
    expect(en.contexts.storeTurns.disabled.mark_off).toContain(
      "\"Add memories about you\" first",
    );
  });

  it("words the count without promising a judgement (#3098)", () => {
    expect(en.contexts.storeTurns.unjudgedCount).toBe("Turns not judged yet: {count}");
    expect(ja.contexts.storeTurns.unjudgedCount).toBe("まだ判定されていないターン: {count}");
  });

  it("shows no line when every stored turn is judged (#3098)", () => {
    renderSection(status({ enabled: true, send: true, reason: null, turn_count: 12, unjudged_count: 0 }));
    expect(screen.queryByText(/^unjudgedCount/)).toBeNull();
  });

  describe("retention days", () => {
    it("names the deployment default in the help text", () => {
      renderSection(status({ retention_default_days: 45 }));
      expect(screen.getByText("retentionHelp(days=45)")).toBeInTheDocument();
    });

    it.each(["0", "366", "2.5", "-3"])("refuses %s", (value) => {
      renderSection(status());
      fireEvent.change(screen.getByLabelText("retentionLabel"), {
        target: { value },
      });
      expect(screen.getByText("retentionInvalid")).toBeInTheDocument();
      expect(screen.getByRole("button", { name: "retentionSave" })).toBeDisabled();
    });

    it.each([
      ["1", 1],
      ["365", 365],
    ])("accepts the bound %s", async (value, days) => {
      mockUpdate.mockResolvedValue(status({ turn_retention_days: days }));
      renderSection(status());
      fireEvent.change(screen.getByLabelText("retentionLabel"), {
        target: { value },
      });
      expect(screen.queryByText("retentionInvalid")).toBeNull();
      fireEvent.click(screen.getByRole("button", { name: "retentionSave" }));
      await waitFor(() =>
        expect(mockUpdate).toHaveBeenCalledWith("ctx-1", { turn_retention_days: days }),
      );
    });

    it("sends null when the field is emptied, to use the default", async () => {
      mockUpdate.mockResolvedValue(status());
      renderSection(status({ turn_retention_days: 14, retention_days: 14 }));
      const field = screen.getByLabelText("retentionLabel");
      expect(field).toHaveValue(14);
      fireEvent.change(field, { target: { value: "" } });
      fireEvent.click(screen.getByRole("button", { name: "retentionSave" }));
      await waitFor(() =>
        expect(mockUpdate).toHaveBeenCalledWith("ctx-1", { turn_retention_days: null }),
      );
    });

    it("keeps save disabled while the value is the stored one", () => {
      renderSection(status({ turn_retention_days: 14, retention_days: 14 }));
      expect(screen.getByRole("button", { name: "retentionSave" })).toBeDisabled();
    });

    it("is read-only for a caller without the role", () => {
      renderSection(status({ can_change: false, disabled_reason: "permission" }));
      expect(screen.getByLabelText("retentionLabel")).toBeDisabled();
    });
  });

  it("renders the error banner when the setting failed to load", () => {
    render(
      <StoreTurnsSection
        contextId="ctx-1"
        status={null}
        loading={false}
        error="boom"
        onChanged={vi.fn()}
      />,
    );
    expect(screen.getByText("boom")).toBeInTheDocument();
  });
});
