/**
 * #2219: the detail view names the row's source, and a Memory Analysis spend
 * row says why it has no phase results instead of listing five empty Sleep
 * phases.
 */

import { render, screen } from "@testing-library/react";
import { describe, it, expect, vi } from "vitest";

import { SleepReportDetailView } from "./SleepReportDetailView";
import type {
  SleepReportDetail,
  SleepReportDetailResponse,
} from "@/lib/api/sleep-reports";

const stableTranslator = (key: string, values?: Record<string, unknown>) =>
  values && Object.keys(values).length > 0
    ? `${key}:${JSON.stringify(values)}`
    : key;

vi.mock("next-intl", () => ({
  useTranslations: () => stableTranslator,
  useLocale: () => "en",
}));

vi.mock("@/contexts/AuthContext", () => ({
  useAuth: () => ({ user: { timezone: "UTC" } }),
}));

vi.mock("next/link", () => ({
  default: ({
    children,
    href,
  }: {
    children: React.ReactNode;
    href: string;
  }) => <a href={href}>{children}</a>,
}));

function detail(
  overrides: Partial<SleepReportDetail>,
  extra: Partial<SleepReportDetailResponse> = {},
): SleepReportDetailResponse {
  return {
    report: {
      id: "r-1",
      user_id: "u-1",
      workspace_id: "w-1",
      context_id: "c-1",
      context_name: "ctx",
      user_email: "a@example.com",
      status: "completed",
      source: "sleep",
      started_at: "2026-11-01T00:00:00Z",
      completed_at: "2026-11-01T00:01:00Z",
      memories_processed: 3,
      edges_created: 0,
      memories_merged: 0,
      memories_promoted: 0,
      memories_flagged: 0,
      llm_calls_made: 4,
      llm_tokens_used: 900,
      context_deleted: false,
      embedding_calls_made: 0,
      error_message: null,
      edge_discovery_result: null,
      dedup_result: null,
      importance_result: null,
      consolidation_result: null,
      reindex_result: null,
      ...overrides,
    },
    actions: [],
    action_count: 0,
    ...extra,
  };
}

function renderDetail(
  overrides: Partial<SleepReportDetail>,
  extra: Partial<SleepReportDetailResponse> = {},
) {
  return render(
    <SleepReportDetailView
      detail={detail(overrides, extra)}
      backHref="/admin/sleep-reports"
      backLabel="back"
    />,
  );
}

describe("SleepReportDetailView — source (#2219)", () => {
  it("shows a Sleep run's source and its five phases", () => {
    renderDetail({ source: "sleep" });

    expect(screen.getByTestId("sleep-report-source")).toHaveTextContent(
      "source.sleep",
    );
    expect(screen.getByText("detail.edgeDiscovery")).toBeInTheDocument();
    expect(screen.getByText("detail.reindex")).toBeInTheDocument();
    expect(screen.queryByText("detail.analysisNoPhases")).toBeNull();
  });

  it("says an analysis row has no phase results instead of listing empty Sleep phases", () => {
    renderDetail({ source: "analysis" });

    expect(screen.getByTestId("sleep-report-source")).toHaveTextContent(
      "source.analysis",
    );
    expect(screen.getByText("detail.analysisNoPhases")).toBeInTheDocument();
    expect(screen.queryByText("detail.edgeDiscovery")).toBeNull();
    expect(screen.queryByText("detail.reindex")).toBeNull();
    // The Sleep headline (merged / edges / promoted) does not describe an
    // analysis row; its own headline counts the LLM spend.
    expect(
      screen.getByText(/^detail\.narrative\.headlineAnalysis/),
    ).toBeInTheDocument();
    expect(screen.queryByText(/^detail\.narrative\.headline:/)).toBeNull();
  });

  it("renders an analysis row whose phase result fields are missing", () => {
    const missing = {
      source: "analysis",
      edge_discovery_result: undefined,
      dedup_result: undefined,
      importance_result: undefined,
      consolidation_result: undefined,
      reindex_result: undefined,
    } as unknown as Partial<SleepReportDetail>;
    renderDetail(missing);

    expect(screen.getByText("detail.analysisNoPhases")).toBeInTheDocument();
  });

  it("does not show the Sleep judge warning on a degraded analysis row", () => {
    renderDetail({
      source: "analysis",
      status: "degraded",
      llm_call_failures: 2,
    });

    // The Sleep text blames merge/importance judgments and points at phase
    // results the analysis row does not show.
    expect(
      screen.queryByText(/^detail\.narrative\.runDegraded(Phase)?:/),
    ).toBeNull();
    expect(
      screen.getByText(/^detail\.narrative\.runDegradedAnalysis/),
    ).toHaveTextContent('"count":2');
  });

  it("keeps the Sleep judge warning on a degraded Sleep run", () => {
    renderDetail({ source: "sleep", status: "degraded", llm_call_failures: 2 });

    expect(
      screen.getByText(/^detail\.narrative\.runDegraded:/),
    ).toBeInTheDocument();
  });
});

describe("SleepReportDetailView — budget-limited phases (#3019)", () => {
  it("names the limited phases per kind above the phase cards", () => {
    renderDetail({
      budget_limited_phases: {
        edge_discovery: "cut",
        dedup_merge: "skipped",
      },
    });

    const note = screen.getByTestId("sleep-report-budget-note");
    expect(note).toHaveAttribute("role", "status");
    expect(note).toHaveTextContent(
      'detail.narrative.budgetSkipped:{"phases":"budget.phases.dedup"}',
    );
    expect(note).toHaveTextContent(
      'detail.narrative.budgetCut:{"phases":"budget.phases.edgeDiscovery"}',
    );
  });

  it("adds a note on the card of a phase that was cut", () => {
    renderDetail({
      budget_limited_phases: { consolidation: "cut" },
      consolidation_result: {
        success: true,
        skipped: false,
        skip_reason: null,
        error: null,
        llm_calls: 1,
        memories_processed: 7,
        details: { working_count: 7, llm_pass_cut_for_budget: true },
      },
    });

    expect(
      screen.getByText("detail.narrative.budgetCutPhase"),
    ).toBeInTheDocument();
  });

  it("renders a report without the field as before", () => {
    renderDetail({});

    expect(screen.queryByTestId("sleep-report-budget-note")).toBeNull();
    expect(screen.queryByText("detail.narrative.budgetCutPhase")).toBeNull();
    expect(screen.getByText("detail.edgeDiscovery")).toBeInTheDocument();
  });

  it("does not show the note on an analysis row", () => {
    renderDetail({
      source: "analysis",
      budget_limited_phases: { consolidation: "cut" },
    });

    expect(screen.queryByTestId("sleep-report-budget-note")).toBeNull();
  });
});

describe("SleepReportDetailView — experimental Sleep jobs (#3245)", () => {
  const PHASE = {
    success: true,
    skipped: false,
    skip_reason: null,
    error: null,
    llm_calls: 0,
    memories_processed: 0,
  };

  it("shows the lane selection and topic bundle cards from the nested results", () => {
    renderDetail({
      importance_result: {
        ...PHASE,
        details: { candidates: 2, updated: 1 },
        lane_select: {
          ...PHASE,
          llm_calls: 1,
          details: { judged: 4, picked: 1, asked: 1, evicted: 0 },
        },
      } as unknown as SleepReportDetail["importance_result"],
      consolidation_result: {
        topic_bundle: {
          ...PHASE,
          details: { bundles_written: 2, bundles_dropped: 0, members_added: 5 },
        },
      } as unknown as SleepReportDetail["consolidation_result"],
    });

    expect(screen.getByText("detail.laneSelect")).toBeInTheDocument();
    expect(
      screen.getByText(/^detail\.narrative\.phases\.laneSelect\.success:/),
    ).toHaveTextContent('"judged":4');
    expect(screen.getByText("detail.topicBundle")).toBeInTheDocument();
    expect(
      screen.getByText(/^detail\.narrative\.phases\.topicBundle\.success:/),
    ).toHaveTextContent('"written":2');
    // The importance phase ran itself; the consolidation column holds only
    // the nested result, so that phase did not.
    expect(
      screen.getByText(/^detail\.narrative\.phases\.importance\.success:/),
    ).toBeInTheDocument();
    expect(screen.getAllByText("detail.noResults")).toHaveLength(4);
  });

  it("shows neither card without the nested results", () => {
    renderDetail({});
    expect(screen.queryByText("detail.laneSelect")).toBeNull();
    expect(screen.queryByText("detail.topicBundle")).toBeNull();
  });

  it("labels the phases and the new action types, and keeps other types raw", () => {
    renderDetail(
      {},
      {
        action_count: 3,
        actions: [
          {
            id: 1,
            phase: "lane_select",
            action_type: "lane_pick",
            memory_id: "m-1",
            target_id: null,
            details: null,
            created_at: "2026-11-01T00:00:30Z",
          },
          {
            id: 2,
            phase: "topic_bundle",
            action_type: "bundle_drop",
            memory_id: null,
            target_id: null,
            details: null,
            created_at: "2026-11-01T00:00:31Z",
          },
          {
            id: 3,
            phase: "some_phase",
            action_type: "some_action",
            memory_id: null,
            target_id: null,
            details: null,
            created_at: "2026-11-01T00:00:32Z",
          },
        ],
      },
    );
    expect(screen.getByText("budget.phases.laneSelect")).toBeInTheDocument();
    expect(
      screen.getByText("detail.actionTypes.lanePick"),
    ).toBeInTheDocument();
    expect(screen.getByText("budget.phases.topicBundle")).toBeInTheDocument();
    expect(
      screen.getByText("detail.actionTypes.bundleDrop"),
    ).toBeInTheDocument();
    expect(screen.getByText("some_phase")).toBeInTheDocument();
    expect(screen.getByText("some_action")).toBeInTheDocument();
  });

  it("says how many lane actions were withheld", () => {
    renderDetail({}, { lane_select_actions_withheld: 3 });
    expect(screen.getByTestId("sleep-report-lane-withheld")).toHaveTextContent(
      'detail.laneActionsWithheld:{"count":3}',
    );
  });

  it("says nothing when none were withheld", () => {
    renderDetail({}, { lane_select_actions_withheld: null });
    expect(screen.queryByTestId("sleep-report-lane-withheld")).toBeNull();
  });
});
