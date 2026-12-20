/**
 * SearchSettingsSection — the caps of the user facts lane (#3245).
 *
 * Two number inputs under the lane switch, shown only by a backend that
 * reports the fields and only while the lane is on in the form. A typed value
 * rides the save bar and is sent only when it differs from the stored one; an
 * emptied input clears the cap with an explicit null; a value out of range
 * blocks Save with the reason. An unrelated save sends neither cap.
 *
 * The Radix select is swapped for a native one (jsdom has no pointer events).
 */

import type { ReactNode } from "react";
import { describe, it, expect, beforeEach, afterEach, vi } from "vitest";
import {
  render,
  screen,
  waitFor,
  cleanup,
  fireEvent,
} from "@testing-library/react";
import type { PlanTierFeature } from "@/lib/api/workspaces";

vi.mock("next-intl", () => ({
  useTranslations: () => {
    const t = ((k: string, values?: Record<string, unknown>) =>
      values
        ? `${k}(${Object.entries(values)
            .map(([name, v]) => `${name}=${String(v)}`)
            .join(",")})`
        : k) as ((k: string, values?: Record<string, unknown>) => string) & {
      rich: (
        k: string,
        values?: Record<string, (chunks: string) => unknown>,
      ) => unknown;
    };
    t.rich = (k, values) => (values?.link ? values.link(k) : k);
    return t;
  },
  useFormatter: () => ({
    list: (items: Iterable<string>) => Array.from(items).join(", "),
  }),
  useLocale: () => "en",
}));

vi.mock("@/components/ui/select", () => ({
  Select: ({
    value,
    onValueChange,
    disabled,
    children,
  }: {
    value: string;
    onValueChange?: (v: string) => void;
    disabled?: boolean;
    children: ReactNode;
  }) => (
    <select
      value={value}
      disabled={disabled}
      onChange={(e) => onValueChange?.(e.target.value)}
    >
      {children}
    </select>
  ),
  SelectTrigger: ({ children }: { children?: ReactNode }) => <>{children}</>,
  SelectValue: () => null,
  SelectContent: ({ children }: { children?: ReactNode }) => <>{children}</>,
  SelectItem: ({ value, children }: { value: string; children: ReactNode }) => (
    <option value={value}>{children}</option>
  ),
}));

const mockToast = vi.fn();
vi.mock("@/hooks/use-toast", () => ({
  useToast: () => ({ toast: mockToast }),
}));

vi.mock("next/navigation", () => ({
  useRouter: () => ({ push: vi.fn() }),
}));

vi.mock("@/contexts/WorkspaceContext", () => ({
  useWorkspace: () => ({
    currentWorkspace: { id: "ws-1", plan_name: "basic" },
  }),
}));

const mockInfo = { features: { byok: false } };
vi.mock("@/hooks/useSystemFeatures", () => ({
  isSystemInfoUnavailable: () => false,
  useSystemFeatures: () => mockInfo.features,
  useSystemInfo: () => mockInfo,
}));

const TIERS = [
  { name: "free", display_name: "S", reranking: false },
  { name: "basic", display_name: "M", reranking: true },
] as unknown as PlanTierFeature[];
vi.mock("@/hooks/usePlanFeatures", () => ({
  usePlanTierMatrix: () => TIERS,
}));

const mockGetConfig = vi.fn();
const mockUpdateConfig = vi.fn();
vi.mock("@/lib/api/contexts", async (importOriginal) => {
  const actual = (await importOriginal()) as Record<string, unknown>;
  return {
    ...actual,
    getContextSearchConfig: (...a: unknown[]) => mockGetConfig(...a),
    updateContextSearchConfig: (...a: unknown[]) => mockUpdateConfig(...a),
  };
});

vi.mock("@/lib/api/external-keys", () => ({
  listExternalAPIKeys: vi.fn().mockResolvedValue([]),
}));

vi.mock("@/lib/api/base", () => ({
  apiClient: { get: vi.fn().mockResolvedValue({ services: {} }) },
  ApiError: class ApiError extends Error {},
}));

import { SearchSettingsSection } from "./SearchSettingsSection";

const BASE = {
  context_id: "ctx-1",
  semantic_weight: 0.6,
  bm25_weight: 0.4,
  fetch_factor: 3,
  use_rerank: false,
  reranker_provider: "voyage",
  reranker_model: "rerank-2",
  created_at: "2026-01-01T00:00:00Z",
  updated_at: "2026-01-01T00:00:00Z",
};

const ON = {
  ...BASE,
  fusion: "auto",
  fusion_effective: "rrf",
  user_facts_lane: true,
};

const STORED_FIELDS = {
  semantic_weight: 0.6,
  bm25_weight: 0.4,
  fetch_factor: 3,
  use_rerank: false,
  reranker_provider: "voyage",
  reranker_model: "rerank-2",
};

function laneSwitch(): HTMLElement {
  return screen.getByRole("switch", { name: "userFactsLane.label" });
}

function saveBar() {
  return screen.queryByTestId("search-settings-save-bar");
}

async function renderWith(config: Record<string, unknown>) {
  mockGetConfig.mockResolvedValue(config);
  render(<SearchSettingsSection contextId="ctx-1" />);
  await waitFor(() =>
    expect(screen.getByText("hybridSearchWeights")).toBeTruthy(),
  );
}

beforeEach(() => {
  vi.clearAllMocks();
  mockUpdateConfig.mockResolvedValue({});
});

afterEach(() => cleanup());

const CAPS = { ...ON, user_facts_lane_rows: null, user_facts_lane_chars: 4000 };

function rowsInput(): HTMLInputElement {
  return screen.getByLabelText("userFactsLane.rowsLabel") as HTMLInputElement;
}

function charsInput(): HTMLInputElement {
  return screen.getByLabelText("userFactsLane.charsLabel") as HTMLInputElement;
}

async function save() {
  fireEvent.click(await screen.findByRole("button", { name: "saveChanges" }));
  await waitFor(() => expect(mockUpdateConfig).toHaveBeenCalledTimes(1));
  return mockUpdateConfig.mock.calls[0][1] as Record<string, unknown>;
}

describe("user facts lane caps", () => {
  it("are not shown by a backend that predates the fields", async () => {
    await renderWith(ON);
    expect(screen.queryByLabelText("userFactsLane.rowsLabel")).toBeNull();
    expect(screen.queryByLabelText("userFactsLane.charsLabel")).toBeNull();
  });

  it("show the stored values under the lane switch with their helpers", async () => {
    await renderWith(CAPS);
    expect(rowsInput().value).toBe("");
    expect(rowsInput().getAttribute("min")).toBe("1");
    expect(rowsInput().getAttribute("max")).toBe("20");
    expect(charsInput().value).toBe("4000");
    expect(charsInput().getAttribute("min")).toBe("500");
    expect(charsInput().getAttribute("max")).toBe("20000");
    expect(screen.getByText("userFactsLane.rowsHelp")).toBeTruthy();
    expect(screen.getByText("userFactsLane.charsHelp")).toBeTruthy();
  });

  it("are not shown while the lane is off", async () => {
    await renderWith({ ...CAPS, user_facts_lane: false });
    expect(screen.queryByLabelText("userFactsLane.rowsLabel")).toBeNull();
  });

  it("a typed value stages and Save sends only that cap", async () => {
    await renderWith(CAPS);
    fireEvent.change(rowsInput(), { target: { value: "5" } });
    expect(
      await screen.findByText("unsavedFields(fields=unsavedFieldLaneRows)"),
    ).toBeTruthy();
    const body = await save();
    expect(body).toEqual({ ...STORED_FIELDS, user_facts_lane_rows: 5 });
  });

  it("emptying a stored cap sends an explicit null", async () => {
    await renderWith(CAPS);
    fireEvent.change(charsInput(), { target: { value: "" } });
    expect(
      await screen.findByText("unsavedFields(fields=unsavedFieldLaneChars)"),
    ).toBeTruthy();
    const body = await save();
    expect(body).toEqual({ ...STORED_FIELDS, user_facts_lane_chars: null });
    expect(body).not.toHaveProperty("user_facts_lane_rows");
  });

  it.each([
    ["rows", "0"],
    ["rows", "21"],
    ["rows", "2.5"],
    ["chars", "499"],
    ["chars", "20001"],
  ])("a %s value of %s blocks Save with the reason", async (which, value) => {
    await renderWith(CAPS);
    const input = which === "rows" ? rowsInput() : charsInput();
    fireEvent.change(input, { target: { value } });
    expect(await screen.findByText("userFactsLane.capsInvalid")).toBeTruthy();
    expect(input.getAttribute("aria-invalid")).toBe("true");
    const errorId = input
      .getAttribute("aria-describedby")
      ?.split(" ")
      .find((id) => id.endsWith("-error"));
    expect(errorId).toBeTruthy();
    expect(document.getElementById(errorId as string)).not.toBeNull();
    const button = screen.getByRole("button", { name: "saveChanges" });
    expect(button.hasAttribute("disabled")).toBe(true);
    fireEvent.click(button);
    expect(mockUpdateConfig).not.toHaveBeenCalled();
  });

  // Text a number input cannot parse ("20,000", "10k", "5e", "-") reads as
  // an empty value with `validity.badInput` set. jsdom keeps most such text
  // as the value and never sets the flag, so both are stubbed as a browser
  // reports them.
  function typeInto(input: HTMLInputElement, value: string, badInput: boolean) {
    Object.defineProperty(input, "validity", {
      configurable: true,
      value: { badInput, valid: !badInput },
    });
    fireEvent.input(input, { target: { value } });
  }
  function typeUnparsable(input: HTMLInputElement) {
    typeInto(input, "", true);
  }

  it.each([["chars"], ["rows"]])(
    "%s text the input cannot parse blocks Save instead of clearing the cap",
    async (which) => {
      // The chars are stored (the value changes from "4000" to ""), the rows
      // are not (the value stays "").
      await renderWith(CAPS);
      const input = which === "rows" ? rowsInput() : charsInput();
      typeUnparsable(input);
      expect(await screen.findByText("userFactsLane.capsInvalid")).toBeTruthy();
      expect(input.getAttribute("aria-invalid")).toBe("true");
      const button = screen.getByRole("button", { name: "saveChanges" });
      expect(button.hasAttribute("disabled")).toBe(true);
      fireEvent.click(button);
      expect(mockUpdateConfig).not.toHaveBeenCalled();
    },
  );

  it("emptying the field after text it cannot parse clears the cap", async () => {
    await renderWith(CAPS);
    typeUnparsable(charsInput());
    expect(await screen.findByText("userFactsLane.capsInvalid")).toBeTruthy();
    typeInto(charsInput(), "", false);
    await waitFor(() =>
      expect(screen.queryByText("userFactsLane.capsInvalid")).toBeNull(),
    );
    expect(charsInput().hasAttribute("aria-invalid")).toBe(false);
    const body = await save();
    expect(body).toEqual({ ...STORED_FIELDS, user_facts_lane_chars: null });
  });

  it("typing a cap back to its stored value clears the bar", async () => {
    await renderWith(CAPS);
    fireEvent.change(charsInput(), { target: { value: "5000" } });
    expect(saveBar()).not.toBeNull();
    fireEvent.change(charsInput(), { target: { value: "4000" } });
    await waitFor(() => expect(saveBar()).toBeNull());
  });

  it("an unrelated save sends neither cap", async () => {
    await renderWith(CAPS);
    fireEvent.change(screen.getByLabelText("fetchFactorLabel"), {
      target: { value: "5" },
    });
    const body = await save();
    expect(body).not.toHaveProperty("user_facts_lane_rows");
    expect(body).not.toHaveProperty("user_facts_lane_chars");
  });

  it("turning the lane off drops a staged cap", async () => {
    await renderWith(CAPS);
    fireEvent.change(rowsInput(), { target: { value: "4" } });
    fireEvent.click(laneSwitch());
    expect(screen.queryByLabelText("userFactsLane.rowsLabel")).toBeNull();
    const body = await save();
    expect(body).toEqual({ ...STORED_FIELDS, user_facts_lane: false });
  });
});
