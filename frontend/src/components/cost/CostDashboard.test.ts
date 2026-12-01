/**
 * Tests for the pure helpers in CostDashboard.tsx (Issue #473).
 *
 * Scope is the data-shaping logic — sticky-NULL aggregation in
 * ``buildChartData`` and null-as-em-dash in ``formatCost``. Component
 * rendering is exercised end-to-end by the Next.js prerender during
 * ``next build``; the focus here is the contracts that would silently
 * regress if someone edited the helpers.
 */

import { describe, expect, it } from "vitest";

import type { CostAggregationRow } from "@/lib/api";
import { COST_SOURCES } from "@/lib/api/cost-aggregation";
import {
  buildChartData,
  buildSourceTotals,
  formatCost,
  MAX_LOOKBACK_DAYS,
  userLabel,
  workspaceLabel,
} from "./CostDashboard";

function row(overrides: Partial<CostAggregationRow>): CostAggregationRow {
  return {
    period_start: "2026-04-01",
    workspace_id: "11111111-1111-1111-1111-111111111111",
    workspace_name: null,
    user_id: "user-1",
    user_email: null,
    calls: 0,
    tokens_in: 0,
    tokens_out: 0,
    tokens_cached_in: 0,
    embedding_tokens: 0,
    cost_usd: 0,
    cost_usd_byok: 0,
    cost_breakdown_by_model: [],
    cost_breakdown_by_source: [],
    ...overrides,
  };
}

describe("MAX_LOOKBACK_DAYS", () => {
  // Cross-stack drift guard (#528): the backend enforces the identical cap in
  // backend/src/services/cost_aggregation_service.py. The backend value is
  // pinned by its own 365/366 boundary integration tests; this pins the UI
  // side, so a one-sided bump here trips CI instead of silently producing a
  // "UI accepts, API 400s" mismatch. If you change this, change the backend.
  it("is pinned to 365 to match the backend cap", () => {
    expect(MAX_LOOKBACK_DAYS).toBe(365);
  });
});

describe("formatCost", () => {
  it("renders a positive number as $X.XXXX", () => {
    expect(formatCost(0.083)).toBe("$0.0830");
    expect(formatCost(125.5)).toBe("$125.5000");
  });

  it("renders zero as $0.0000 — distinct from cost-unknown", () => {
    // Genuine $0 must NOT collapse to em-dash; otherwise the UI would
    // conflate "no spend" with "cost unknown" and break the v1
    // cost-grade contract.
    expect(formatCost(0)).toBe("$0.0000");
  });

  it("renders null as em-dash (cost unknown)", () => {
    // Sticky-NULL contract from the backend: null means "at least one
    // contributing usage row had no resolved pricing." Render it as
    // "—" so operators don't read it as $0.
    expect(formatCost(null)).toBe("—");
  });
});

describe("buildChartData", () => {
  it("returns an empty array when no rows are provided", () => {
    expect(buildChartData([])).toEqual([]);
  });

  it("collapses multiple rows on the same date into one bucket", () => {
    const result = buildChartData([
      row({ period_start: "2026-04-01", cost_usd: 1.0, cost_usd_byok: 0.5 }),
      row({ period_start: "2026-04-01", cost_usd: 2.0, cost_usd_byok: 0.25 }),
    ]);
    expect(result).toHaveLength(1);
    expect(result[0].date).toBe("2026-04-01");
    expect(result[0].cost_usd).toBeCloseTo(3.0, 6);
    expect(result[0].cost_usd_byok).toBeCloseTo(0.75, 6);
  });

  it("sorts buckets by date ascending (lexicographic on YYYY-MM-DD)", () => {
    const result = buildChartData([
      row({ period_start: "2026-04-30", cost_usd: 1.0 }),
      row({ period_start: "2026-04-01", cost_usd: 2.0 }),
      row({ period_start: "2026-04-15", cost_usd: 3.0 }),
    ]);
    expect(result.map((p) => p.date)).toEqual([
      "2026-04-01",
      "2026-04-15",
      "2026-04-30",
    ]);
  });

  it("propagates null cost via sticky-NULL: any null contribution → bucket is null", () => {
    // The chart MUST render a gap for unpriced periods. Summing
    // null + 1.5 = 1.5 would silently understate "cost unknown" as a
    // misleading $1.50 dip — the exact bug the backend's BOOL_AND CTE
    // exists to prevent.
    const result = buildChartData([
      row({ period_start: "2026-04-01", cost_usd: 1.5, cost_usd_byok: 0.0 }),
      row({ period_start: "2026-04-01", cost_usd: null, cost_usd_byok: 0.0 }),
    ]);
    expect(result).toEqual([
      { date: "2026-04-01", cost_usd: null, cost_usd_byok: 0.0 },
    ]);
  });

  it("sticky-NULL is per-field — cost_usd_byok null does NOT taint cost_usd", () => {
    // Independent buckets per field: a workspace running BYOK with
    // unpriced models shouldn't blank out its platform-billed total.
    const result = buildChartData([
      row({
        period_start: "2026-04-01",
        cost_usd: 1.0,
        cost_usd_byok: null,
      }),
      row({
        period_start: "2026-04-01",
        cost_usd: 2.0,
        cost_usd_byok: 0.5,
      }),
    ]);
    expect(result).toEqual([
      { date: "2026-04-01", cost_usd: 3.0, cost_usd_byok: null },
    ]);
  });

  it("once a bucket goes null it stays null even if a later non-null row arrives", () => {
    // Reduce-style: the order of the input rows is irrelevant — a
    // single null contribution permanently sinks the bucket.
    const result = buildChartData([
      row({ period_start: "2026-04-01", cost_usd: null }),
      row({ period_start: "2026-04-01", cost_usd: 5.0 }),
      row({ period_start: "2026-04-01", cost_usd: 10.0 }),
    ]);
    expect(result[0].cost_usd).toBeNull();
  });

  it("keeps separate buckets independent — null on one date does not leak to another", () => {
    const result = buildChartData([
      row({ period_start: "2026-04-01", cost_usd: null }),
      row({ period_start: "2026-04-02", cost_usd: 3.5 }),
    ]);
    const byDate = Object.fromEntries(result.map((p) => [p.date, p.cost_usd]));
    expect(byDate["2026-04-01"]).toBeNull();
    expect(byDate["2026-04-02"]).toBe(3.5);
  });
});

describe("workspaceLabel", () => {
  it("prefers the resolved workspace name", () => {
    expect(
      workspaceLabel({
        workspace_id: "61b5cf6f-0000-4000-8000-000000000000",
        workspace_name: "Team Alpha",
      }),
    ).toBe("Team Alpha");
  });

  it("falls back to the shortened id when the name did not resolve", () => {
    expect(
      workspaceLabel({
        workspace_id: "61b5cf6f-0000-4000-8000-000000000000",
        workspace_name: null,
      }),
    ).toBe("61b5cf6f");
  });

  it("renders an em-dash for a row with no workspace", () => {
    expect(workspaceLabel({ workspace_id: null, workspace_name: null })).toBe(
      "—",
    );
  });
});

describe("userLabel", () => {
  it("prefers the resolved email", () => {
    expect(
      userLabel({
        user_id: "104714482900000",
        user_email: "alice@example.com",
      }),
    ).toBe("alice@example.com");
  });

  it("falls back to the sleep-reports uid:<8> shape", () => {
    expect(userLabel({ user_id: "104714482900000", user_email: null })).toBe(
      "uid:10471448",
    );
  });
});

describe("buildSourceTotals", () => {
  it("mirrors the backend COST_SOURCES (#2154, #3068)", () => {
    // backend/src/services/cost_aggregation_service.py, pinned by
    // backend/tests/services/test_cost_aggregation_filters.py.
    expect(COST_SOURCES).toEqual([
      "sleep",
      "analysis",
      "supersede_verify",
      "llm_selector",
      "user_fact_mark",
    ]);
  });

  it("sums each source across rows, in COST_SOURCES order", () => {
    const totals = buildSourceTotals([
      row({
        cost_breakdown_by_source: [
          {
            source: "supersede_verify",
            calls: 3,
            cost_usd: 0.01,
            cost_usd_byok: 0,
          },
          { source: "sleep", calls: 1, cost_usd: 0.5, cost_usd_byok: 0 },
        ],
      }),
      row({
        user_id: "user-2",
        cost_breakdown_by_source: [
          {
            source: "supersede_verify",
            calls: 2,
            cost_usd: 0.02,
            cost_usd_byok: 0.1,
          },
        ],
      }),
    ]);
    expect(totals.map((t) => t.source)).toEqual(["sleep", "supersede_verify"]);
    const judge = totals[1];
    expect(judge.calls).toBe(5);
    expect(judge.cost_usd).toBeCloseTo(0.03);
    expect(judge.cost_usd_byok).toBeCloseTo(0.1);
  });

  it("orders the recall LLM selector after the supersede judge (#2154)", () => {
    const totals = buildSourceTotals([
      row({
        cost_breakdown_by_source: [
          {
            source: "llm_selector",
            calls: 2,
            cost_usd: null,
            cost_usd_byok: 0,
          },
          {
            source: "supersede_verify",
            calls: 1,
            cost_usd: 0.01,
            cost_usd_byok: 0,
          },
          { source: "sleep", calls: 1, cost_usd: 0.5, cost_usd_byok: 0 },
        ],
      }),
    ]);
    expect(totals.map((t) => t.source)).toEqual([
      "sleep",
      "supersede_verify",
      "llm_selector",
    ]);
    // A timed-out selector call has unknown cost: it counts, priced as null.
    expect(totals[2].calls).toBe(2);
    expect(totals[2].cost_usd).toBeNull();
  });

  it("keeps cost unknown sticky", () => {
    const totals = buildSourceTotals([
      row({
        cost_breakdown_by_source: [
          {
            source: "supersede_verify",
            calls: 1,
            cost_usd: null,
            cost_usd_byok: 0,
          },
        ],
      }),
      row({
        user_id: "user-2",
        cost_breakdown_by_source: [
          {
            source: "supersede_verify",
            calls: 1,
            cost_usd: 0.02,
            cost_usd_byok: 0,
          },
        ],
      }),
    ]);
    expect(totals[0].cost_usd).toBeNull();
    expect(totals[0].cost_usd_byok).toBe(0);
  });
});
