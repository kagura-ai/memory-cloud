/**
 * SearchDiagnosisCard (#3101): nothing is fetched before the button is
 * clicked; counts and shares come from the response; zero-count lines are
 * hidden; the sample heading uses the rows actually sampled; an error shows
 * a banner with Retry; the "not recorded" line is always there.
 */

import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import type { SearchDiagnosis } from "@/lib/api/search-diagnosis";

import { SearchDiagnosisCard } from "./SearchDiagnosisCard";

const { mockGet } = vi.hoisted(() => ({ mockGet: vi.fn() }));

vi.mock("@/lib/api/search-diagnosis", () => ({
  getSearchDiagnosis: (...a: unknown[]) => mockGet(...a),
}));

vi.mock("@/contexts/AuthContext", () => ({
  useAuth: () => ({ user: { timezone: "UTC" } }),
}));

const { stableT, stableFormat } = vi.hoisted(() => ({
  stableT: (k: string, values?: Record<string, unknown>) => {
    if (!values) return k;
    return `${k}:${Object.values(values).map(String).join(",")}`;
  },
  stableFormat: {
    number: (x: number) => `${Math.round(x * 100)}%`,
  },
}));
vi.mock("next-intl", () => ({
  useTranslations: () => stableT,
  useFormatter: () => stableFormat,
  useLocale: () => "en",
}));

const RESPONSE: SearchDiagnosis = {
  context_id: "ctx-1",
  memories: 40,
  origins: { remembered: 30, resource: 0, turn: 10 },
  types: [
    { type: "note", count: 20 },
    { type: "conversation", count: 12 },
  ],
  other_types: { types: 3, count: 8 },
  not_embedded: 4,
  text_sample: { rows: 40, limit: 200, content_chars: 500, cjk: 6, code_like: 18 },
};

beforeEach(() => {
  mockGet.mockReset();
});

async function open(response: SearchDiagnosis = RESPONSE) {
  mockGet.mockResolvedValue(response);
  render(<SearchDiagnosisCard contextId="ctx-1" />);
  fireEvent.click(screen.getByRole("button", { name: "show" }));
  await screen.findByTestId("search-diagnosis-result");
}

describe("SearchDiagnosisCard", () => {
  it("fetches nothing before the click", () => {
    render(<SearchDiagnosisCard contextId="ctx-1" />);
    expect(mockGet).not.toHaveBeenCalled();
    expect(screen.getByText("title")).toBeInTheDocument();
    expect(screen.getByText("description")).toBeInTheDocument();
    expect(screen.getByText("notRecorded")).toBeInTheDocument();
  });

  it("fetches the context on the click and renders counts and shares", async () => {
    await open();
    expect(mockGet).toHaveBeenCalledWith("ctx-1");
    expect(screen.getByText("total:40")).toBeInTheDocument();
    expect(screen.getByText("origins.remembered")).toBeInTheDocument();
    expect(screen.getByText("share:30,75%")).toBeInTheDocument();
    expect(screen.getByText("origins.turn")).toBeInTheDocument();
    expect(screen.getByText("note")).toBeInTheDocument();
    expect(screen.getByText("share:20,50%")).toBeInTheDocument();
    expect(screen.getByText("conversation")).toBeInTheDocument();
    expect(screen.getByText("typesOther:3,8")).toBeInTheDocument();
    expect(screen.getByText("notEmbedded:4")).toBeInTheDocument();
    expect(screen.getByText("notRecorded")).toBeInTheDocument();
    expect(screen.getByText("asOf:", { exact: false })).toBeInTheDocument();
  });

  it("hides zero-count origins except remembered", async () => {
    await open({ ...RESPONSE, origins: { remembered: 0, resource: 0, turn: 40 } });
    expect(screen.getByText("origins.remembered")).toBeInTheDocument();
    expect(screen.getByText("share:0,0%")).toBeInTheDocument();
    expect(screen.queryByText("origins.resource")).toBeNull();
    expect(screen.getByText("origins.turn")).toBeInTheDocument();
  });

  it("hides the other-types line and the not-embedded line at zero", async () => {
    await open({ ...RESPONSE, other_types: { types: 0, count: 0 }, not_embedded: 0 });
    expect(screen.queryByText(/^typesOther/)).toBeNull();
    expect(screen.queryByText(/^notEmbedded/)).toBeNull();
  });

  it("uses the sampled rows, not the limit, in the sample", async () => {
    await open();
    expect(screen.getByText("sampleTitle:40")).toBeInTheDocument();
    expect(screen.getByText("sampleCjk")).toBeInTheDocument();
    expect(screen.getByText("share:6,15%")).toBeInTheDocument();
    expect(screen.getByText("share:18,45%")).toBeInTheDocument();
    expect(screen.getByText("sampleCodeLike")).toBeInTheDocument();
    expect(screen.queryByText("sampleTitle:200")).toBeNull();
  });

  it("hides the sample when no row was sampled", async () => {
    await open({
      ...RESPONSE,
      text_sample: { ...RESPONSE.text_sample, rows: 0, cjk: 0, code_like: 0 },
    });
    expect(screen.queryByText(/^sampleTitle/)).toBeNull();
    expect(screen.getByText("total:40")).toBeInTheDocument();
  });

  it("shows the empty state for a context without memories", async () => {
    await open({
      ...RESPONSE,
      memories: 0,
      origins: { remembered: 0, resource: 0, turn: 0 },
      types: [],
      other_types: { types: 0, count: 0 },
      not_embedded: 0,
      text_sample: { ...RESPONSE.text_sample, rows: 0, cjk: 0, code_like: 0 },
    });
    expect(screen.getByText("empty")).toBeInTheDocument();
    expect(screen.queryByText(/^total/)).toBeNull();
    expect(screen.queryByText("originsTitle")).toBeNull();
    expect(screen.queryByText(/^sampleTitle/)).toBeNull();
    expect(screen.getByText("notRecorded")).toBeInTheDocument();
  });

  it.each([500, 503])("shows a banner and Retry fetches again after a %s", async (status) => {
    mockGet.mockRejectedValueOnce(Object.assign(new Error("failed"), { status }));
    render(<SearchDiagnosisCard contextId="ctx-1" />);
    fireEvent.click(screen.getByRole("button", { name: "show" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("error");
    mockGet.mockResolvedValueOnce(RESPONSE);
    fireEvent.click(screen.getByRole("button", { name: "retry" }));
    expect(await screen.findByText("total:40")).toBeInTheDocument();
    expect(screen.queryByRole("alert")).toBeNull();
    expect(mockGet).toHaveBeenCalledTimes(2);
  });

  it("fetches again when the button is clicked after a load", async () => {
    await open();
    mockGet.mockResolvedValueOnce({ ...RESPONSE, memories: 41 });
    fireEvent.click(screen.getByRole("button", { name: "show" }));
    expect(await screen.findByText("total:41")).toBeInTheDocument();
    await waitFor(() => expect(mockGet).toHaveBeenCalledTimes(2));
  });
});
