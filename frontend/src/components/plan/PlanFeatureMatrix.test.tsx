/**
 * Tests for the per-tier feature matrix (#1138).
 *
 * Covers: rows render from the API; numeric 0 → ✗; booleans → ✓/✗; locale
 * number + GiB/MiB storage formatting; current-tier highlight; and the hard
 * requirement that NO price is rendered (pricing lives on the payment side).
 */

import { act, render, screen, waitFor, within } from "@testing-library/react";
import { useEffect, useState } from "react";
import { describe, it, expect, vi, beforeEach } from "vitest";

import en from "@/messages/en.json";
import ja from "@/messages/ja.json";

import { PlanFeatureMatrix } from "./PlanFeatureMatrix";

const stableTranslator = (key: string) => key;
vi.mock("next-intl", () => ({
  useTranslations: (_ns: string) => stableTranslator,
}));
vi.mock("@/i18n", () => ({ useLocale: () => ({ locale: "en" }) }));
// Keep the real PLAN_TIER_ORDER; echo a canonical tier as its label (#1645:
// through planLabelForTier, which the table now calls for every column).
vi.mock("@/lib/utils/planLabel", async () => {
  const actual = await vi.importActual<typeof import("@/lib/utils/planLabel")>(
    "@/lib/utils/planLabel",
  );
  return {
    ...actual,
    planLabelFromEnv: (tier: string) => tier,
    planLabelForTier: (name: string, displayName: string | undefined) =>
      actual.isPlanTier(name) ? name : (displayName ?? name),
  };
});

// #1645: the table reads the shared matrix cache (usePlanTierMatrixState)
// instead of fetching on its own. The stand-in serves that hook's contract
// from `mockGetMatrix`, so each case still sets its payload the same way.
const mockGetMatrix = vi.fn();
vi.mock("@/hooks/usePlanFeatures", () => ({
  usePlanTierMatrixState: () => {
    const [state, setState] = useState<{
      tiers: unknown[] | null;
      failed: boolean;
    }>({ tiers: null, failed: false });
    useEffect(() => {
      Promise.resolve(mockGetMatrix()).then(
        (tiers) => setState({ tiers, failed: false }),
        () => setState({ tiers: null, failed: true }),
      );
    }, []);
    return state;
  },
}));

// #1654: the deployment flags the table consults. Default: a deployment that
// provides both flag-bearing features, i.e. the table exactly as the matrix
// serves it. `null` = /system/info still in flight.
let mockFeatures: Record<string, boolean> | null = {
  reranking: true,
  managed_llm: true,
};
vi.mock("@/hooks/useSystemFeatures", () => ({
  useSystemFeatures: () => mockFeatures,
}));

const TIERS = [
  {
    name: "free",
    display_name: "S",
    max_contexts: 1,
    max_members: 1,
    owned_workspaces: 1,
    memory_limit: 1000,
    memories_per_day: 50,
    storage_limit_bytes: 100 * 1024 * 1024,
    mcp_calls_per_day: 1000,
    rest_calls_per_day: 100,
    public_calls_per_day: 0,
    max_resource_tokens: 0,
    max_connectors: 0,
    analysis_runs_per_day: 0,
    sleep_enabled_contexts_limit: 0,
    reranking: false,
    managed_embeddings: false,
    managed_llm: false,
    secret_store: true,
    shared_contexts: false,
    team_invitations: false,
    resources: false,
    connectors: false,
    public_contexts: false,
    content_chunks: false,
    user_fact_mark: false,
    turn_memory_limit: 1000,
    turns_per_day: 50,
  },
  {
    // #1551: the matrix is the CREATION view — the API zeroes the
    // resource-token / connector / public rows below XL even though the tier
    // keeps serve-only caps for objects that already exist.
    name: "basic",
    display_name: "M",
    max_contexts: 3,
    max_members: 1,
    owned_workspaces: 1,
    memory_limit: 10000,
    memories_per_day: 300,
    storage_limit_bytes: 1024 ** 3,
    mcp_calls_per_day: 10000,
    rest_calls_per_day: 1000,
    public_calls_per_day: 0,
    max_resource_tokens: 0,
    max_connectors: 0,
    analysis_runs_per_day: 0,
    sleep_enabled_contexts_limit: 0,
    reranking: true,
    managed_embeddings: true,
    managed_llm: false,
    secret_store: true,
    shared_contexts: false,
    team_invitations: false,
    resources: false,
    connectors: false,
    public_contexts: false,
    content_chunks: true,
    user_fact_mark: true,
    turn_memory_limit: 10000,
    turns_per_day: 300,
  },
  {
    name: "pro",
    display_name: "L",
    max_contexts: 20,
    max_members: 10,
    owned_workspaces: 3,
    memory_limit: 100000,
    memories_per_day: 2000,
    storage_limit_bytes: 10 * 1024 ** 3,
    mcp_calls_per_day: 50000,
    rest_calls_per_day: 5000,
    public_calls_per_day: 0,
    max_resource_tokens: 0,
    max_connectors: 0,
    analysis_runs_per_day: 3,
    sleep_enabled_contexts_limit: 3,
    reranking: true,
    managed_embeddings: true,
    managed_llm: true,
    secret_store: true,
    shared_contexts: true,
    team_invitations: true,
    resources: false,
    connectors: false,
    public_contexts: false,
    content_chunks: true,
    user_fact_mark: true,
    turn_memory_limit: 100000,
    turns_per_day: 2000,
  },
  {
    // #1548: XL — every pro capability, higher limits. Values mirror the
    // backend PLAN_PROMAX registry (config/plan_tiers.py); #1551: the only
    // tier that may create resources / connectors / public contexts.
    name: "promax",
    display_name: "XL",
    max_contexts: 1000,
    max_members: 50,
    owned_workspaces: 20,
    memory_limit: 100000,
    memories_per_day: 10000,
    storage_limit_bytes: 50 * 1024 ** 3,
    mcp_calls_per_day: 250000,
    rest_calls_per_day: 25000,
    public_calls_per_day: 5000,
    max_resource_tokens: 150,
    max_connectors: 50,
    analysis_runs_per_day: 15,
    sleep_enabled_contexts_limit: 15,
    reranking: true,
    managed_embeddings: true,
    managed_llm: true,
    secret_store: true,
    shared_contexts: true,
    team_invitations: true,
    resources: true,
    connectors: true,
    public_contexts: true,
    content_chunks: true,
    user_fact_mark: true,
    turn_memory_limit: 100000,
    turns_per_day: 10000,
  },
];

beforeEach(() => {
  vi.clearAllMocks();
  mockGetMatrix.mockResolvedValue(TIERS);
  mockFeatures = { reranking: true, managed_llm: true };
});

const rowOf = (label: string) =>
  within(screen.getByText(label).closest("tr") as HTMLElement);

describe("PlanFeatureMatrix (#1138)", () => {
  it("renders numeric limits with ✗ for zero", async () => {
    render(<PlanFeatureMatrix currentTier="basic" />);
    await screen.findByText("planMatrix.row_connectors");

    // #1551: connector seats are a creation cap — ✗ everywhere below XL.
    const seats = rowOf("planMatrix.row_connectorSeats");
    expect(seats.getByText("50")).toBeInTheDocument(); // promax
    expect(seats.getAllByText("✗").length).toBe(3); // free / basic / pro
    const tokens = rowOf("planMatrix.row_resourceTokens");
    expect(tokens.getByText("150")).toBeInTheDocument(); // promax
    expect(tokens.getAllByText("✗").length).toBe(3);

    // Locale-grouped number + GiB storage. pro and promax share the memory
    // limit (promax is a superset on features, not every quota).
    expect(
      rowOf("planMatrix.row_memories").getAllByText("100,000").length,
    ).toBe(2);
    expect(
      rowOf("planMatrix.row_storage").getByText("100 MiB"),
    ).toBeInTheDocument();
    expect(
      rowOf("planMatrix.row_storage").getByText("10 GiB"),
    ).toBeInTheDocument();
    expect(
      rowOf("planMatrix.row_storage").getByText("50 GiB"),
    ).toBeInTheDocument();
  });

  // #3112: one meaning of a storage limit — 0 is "not included" (never
  // "unlimited"), 1 byte and an ordinary value are shown as sizes. The
  // backend side of the same table is tests/services/test_storage_zero_limit_table.py.
  it.each([
    [0, null],
    [1, "1 B"],
    [100 * 1024 * 1024, "100 MiB"],
  ])("renders a Free storage limit of %s bytes", async (bytes, shown) => {
    mockGetMatrix.mockResolvedValue([
      { ...TIERS[0], storage_limit_bytes: bytes },
      ...TIERS.slice(1),
    ]);
    render(<PlanFeatureMatrix currentTier="free" />);
    await screen.findByText("planMatrix.row_storage");
    const cells = within(
      screen.getByText("planMatrix.row_storage").closest("tr") as HTMLElement,
    ).getAllByRole("cell");
    const free = cells[1];
    if (shown === null) {
      expect(within(free).getByLabelText("planMatrix.notIncluded")).toHaveTextContent("✗");
    } else {
      expect(free).toHaveTextContent(shown);
      expect(within(free).queryByText("✗")).toBeNull();
    }
  });

  it("renders the memories-per-day row (#1549) as a stable numeric row", async () => {
    render(<PlanFeatureMatrix currentTier="basic" />);
    await screen.findByText("planMatrix.row_memoriesPerDay");

    // S 50 · M 300 · L 2,000 · XL 10,000 — locale-grouped like the other
    // numeric rows, no Beta badge, and sits right under the memory cap.
    const row = rowOf("planMatrix.row_memoriesPerDay");
    expect(row.getByText("50")).toBeInTheDocument();
    expect(row.getByText("300")).toBeInTheDocument();
    expect(row.getByText("2,000")).toBeInTheDocument();
    expect(row.getByText("10,000")).toBeInTheDocument();
    expect(row.queryByText("✗")).toBeNull();
    expect(row.queryByText("planMatrix.beta")).toBeNull();

    const labels = screen
      .getAllByRole("row")
      .map((tr) => tr.querySelector("td")?.textContent ?? "");
    expect(labels.indexOf("planMatrix.row_memoriesPerDay")).toBe(
      labels.indexOf("planMatrix.row_memories") + 1,
    );
  });

  it("renders the daily REST calls of every plan", async () => {
    render(<PlanFeatureMatrix currentTier="free" />);
    await screen.findByText("planMatrix.row_restPerDay");
    const cells = rowOf("planMatrix.row_restPerDay").getAllByRole("cell");
    expect(cells.map((cell) => cell.textContent)).toEqual([
      "planMatrix.row_restPerDay",
      "100",
      "1,000",
      "5,000",
      "25,000",
    ]);
  });

  it("renders ✗ (not a crash) for a tier payload that predates memories_per_day", async () => {
    // Rolling deploy: the frontend ships before the API; the field is absent.
    const legacyFree = { ...TIERS[0] } as Partial<(typeof TIERS)[number]>;
    delete legacyFree.memories_per_day;
    mockGetMatrix.mockResolvedValue([legacyFree, ...TIERS.slice(1)]);
    render(<PlanFeatureMatrix currentTier="basic" />);
    await screen.findByText("planMatrix.row_memoriesPerDay");

    const row = rowOf("planMatrix.row_memoriesPerDay");
    expect(row.getAllByText("✗").length).toBe(1); // free: field missing
    expect(row.getByText("300")).toBeInTheDocument(); // the rest still render
    expect(row.getByText("10,000")).toBeInTheDocument();
  });

  it("renders the owned-workspaces row (1 / 1 / 3 / 20) next to members (#1550)", async () => {
    render(<PlanFeatureMatrix currentTier="basic" />);
    await screen.findByText("planMatrix.row_ownedWorkspaces");

    const owned = rowOf("planMatrix.row_ownedWorkspaces");
    const cells = owned.getAllByRole("cell").map((c) => c.textContent);
    expect(cells).toEqual([
      "planMatrix.row_ownedWorkspaces",
      "1",
      "1",
      "3",
      "20",
    ]);
    expect(owned.queryByText("✗")).toBeNull(); // every tier owns at least one

    // Sits directly under the members row.
    const rows = screen.getAllByRole("row").map((r) => r.textContent ?? "");
    const membersIdx = rows.findIndex((r) =>
      r.startsWith("planMatrix.row_members"),
    );
    expect(rows[membersIdx + 1]).toMatch(/^planMatrix\.row_ownedWorkspaces/);
  });

  it("renders ✓/✗ for boolean capabilities", async () => {
    render(<PlanFeatureMatrix currentTier="basic" />);
    await screen.findByText("planMatrix.row_reranking");

    const reranking = rowOf("planMatrix.row_reranking");
    expect(reranking.getAllByText("✓").length).toBe(3); // basic + pro + promax
    expect(reranking.getAllByText("✗").length).toBe(1); // free

    // team_invitations is Pro-or-better.
    const team = rowOf("planMatrix.row_teamInvitations");
    expect(team.getAllByText("✓").length).toBe(2);
    expect(team.getAllByText("✗").length).toBe(2);

    // #1569: managed_llm rides with memory_analysis (Pro-or-better).
    const managedLlm = rowOf("planMatrix.row_managedLlm");
    expect(managedLlm.getAllByText("✓").length).toBe(2);
    expect(managedLlm.getAllByText("✗").length).toBe(2);

    // secret_store (Volt) is included on every tier.
    const secrets = rowOf("planMatrix.row_secretStore");
    expect(secrets.getAllByText("✓").length).toBe(4);
    expect(secrets.queryByText("✗")).toBeNull();
  });

  it("marks resources / connectors / public features as XL-only (#1551)", async () => {
    render(<PlanFeatureMatrix currentTier="pro" />);
    await screen.findByText("planMatrix.row_resources");

    for (const key of [
      "planMatrix.row_resources",
      "planMatrix.row_connectors",
      "planMatrix.row_publicFeatures",
    ]) {
      const row = rowOf(key);
      expect(row.getAllByText("✓").length).toBe(1); // promax only
      expect(row.getAllByText("✗").length).toBe(3); // free / basic / pro
    }
    // Shared contexts stay on L — the public re-map does not drag them along.
    expect(
      rowOf("planMatrix.row_sharedContexts").getAllByText("✓").length,
    ).toBe(2);
  });

  it("labels every PLAN_TIER_ORDER tier via planLabelFromEnv, unknown tiers via display_name (#1548)", async () => {
    mockGetMatrix.mockResolvedValue([
      ...TIERS,
      { ...TIERS[3], name: "enterprise", display_name: "Enterprise" },
    ]);
    render(<PlanFeatureMatrix />);
    await screen.findByText("planMatrix.row_connectors");

    // promax is a known key → env-resolvable label (mock echoes the tier),
    // NOT the backend display_name.
    expect(
      screen.getByRole("columnheader", { name: "promax" }),
    ).toBeInTheDocument();
    expect(screen.queryByText("XL")).toBeNull();
    // A tier the frontend doesn't know falls back to display_name.
    expect(
      screen.getByRole("columnheader", { name: "Enterprise" }),
    ).toBeInTheDocument();
  });

  it("highlights the current tier and never renders a price", async () => {
    render(<PlanFeatureMatrix currentTier="pro" />);
    await screen.findByText("planMatrix.row_connectors");

    expect(screen.getByText(/planMatrix\.current/)).toBeInTheDocument();
    // No price/currency leaks into the matrix.
    expect(document.body.textContent ?? "").not.toMatch(/\$|¥|price/i);
  });

  it("tags Connectors / Analysis / Sleep / Secrets rows as Beta, not the stable rows", async () => {
    render(<PlanFeatureMatrix currentTier="pro" />);
    await screen.findByText("planMatrix.row_connectors");

    for (const key of [
      "planMatrix.row_connectors",
      "planMatrix.row_connectorSeats",
      "planMatrix.row_analysisPerDay",
      "planMatrix.row_sleepContexts",
      "planMatrix.row_secretStore",
    ]) {
      expect(rowOf(key).getByText("planMatrix.beta")).toBeInTheDocument();
    }
    // A stable capability row carries no Beta badge.
    expect(
      rowOf("planMatrix.row_memories").queryByText("planMatrix.beta"),
    ).toBeNull();
  });
});

describe("PlanFeatureMatrix and deployment flags (#1654)", () => {
  const rowLabels = () =>
    screen
      .getAllByRole("row")
      .map((tr) => tr.querySelector("td")?.textContent ?? "")
      .filter(Boolean);

  it("reranking off on this deployment: no tier shows it as a benefit", async () => {
    mockFeatures = { reranking: false, managed_llm: true };
    render(<PlanFeatureMatrix currentTier="basic" />);
    await screen.findByText("planMatrix.row_connectors");

    expect(screen.queryByText("planMatrix.row_reranking")).toBeNull();
    // Only that row: the rest of the table is the matrix as served.
    expect(rowLabels()).not.toContain("planMatrix.row_reranking");
    expect(rowOf("planMatrix.row_managedLlm").getAllByText("✓").length).toBe(2);
  });

  it("reranking on: the table is unchanged", async () => {
    render(<PlanFeatureMatrix currentTier="basic" />);
    await screen.findByText("planMatrix.row_reranking");

    const reranking = rowOf("planMatrix.row_reranking");
    expect(reranking.getAllByText("✓").length).toBe(3);
    expect(reranking.getAllByText("✗").length).toBe(1);
    expect(rowLabels()).toHaveLength(23); // every row the matrix defines
  });

  it("says what is sent with an API key where the deployment has no reranker of its own (#3393)", async () => {
    mockFeatures = {
      reranking: false,
      platform_reranker: false,
      reranker_keys: true,
    };
    render(<PlanFeatureMatrix currentTier="basic" />);
    expect(
      await screen.findByText("planMatrix.row_reranking"),
    ).toBeInTheDocument();
    expect(
      screen.getByText("planMatrix.rerankingOwnKeyDesc"),
    ).toBeInTheDocument();
  });

  it("does not ask for an API key where the deployment reranks itself (#3393)", async () => {
    mockFeatures = {
      reranking: true,
      platform_reranker: true,
      reranker_keys: true,
    };
    render(<PlanFeatureMatrix currentTier="basic" />);
    expect(
      await screen.findByText("planMatrix.row_rerankingPlatform"),
    ).toBeInTheDocument();
    expect(screen.queryByText("planMatrix.row_reranking")).toBeNull();
    expect(screen.queryByText("planMatrix.rerankingOwnKeyDesc")).toBeNull();
  });

  it("an older backend with no reranking flag keeps the row (#1580 polarity)", async () => {
    mockFeatures = { managed_llm: true };
    render(<PlanFeatureMatrix currentTier="basic" />);

    expect(
      await screen.findByText("planMatrix.row_reranking"),
    ).toBeInTheDocument();
  });

  it("/system/info pending: the table waits instead of listing a row it may withdraw", async () => {
    mockFeatures = null;
    const { rerender } = render(<PlanFeatureMatrix currentTier="basic" />);
    await waitFor(() => expect(mockGetMatrix).toHaveBeenCalled());
    await act(async () => {
      await Promise.resolve();
    });
    // Matrix loaded, flags not: no row at all — never a ✓ for reranking
    // that a moment later disappears.
    expect(screen.queryByText("planMatrix.row_contexts")).toBeNull();
    expect(screen.queryByText("planMatrix.row_reranking")).toBeNull();

    mockFeatures = { reranking: false, managed_llm: true };
    rerender(<PlanFeatureMatrix currentTier="basic" />);
    expect(
      await screen.findByText("planMatrix.row_contexts"),
    ).toBeInTheDocument();
    expect(screen.queryByText("planMatrix.row_reranking")).toBeNull();
  });

  it("is generic: the managed LLM row follows its own default-off flag", async () => {
    // managed_llm is on /system/info as "the deployment has a managed LLM
    // provider"; without one, no tier gets analysis on it.
    mockFeatures = { reranking: true, managed_llm: false };
    render(<PlanFeatureMatrix currentTier="basic" />);
    await screen.findByText("planMatrix.row_reranking");

    expect(screen.queryByText("planMatrix.row_managedLlm")).toBeNull();
    expect(rowLabels()).toHaveLength(22);
  });

  it("a failed /system/info ({}) hides default-off rows and keeps the default-on reranker", async () => {
    mockFeatures = {};
    render(<PlanFeatureMatrix currentTier="basic" />);
    await screen.findByText("planMatrix.row_reranking");

    expect(screen.queryByText("planMatrix.row_managedLlm")).toBeNull();
  });
});

// #1654: every cell of {tier matrix} x {/system/info} for the two rows that
// carry a deployment flag. The rule: a flagged row is never shown as a tier
// benefit unless its flag has RESOLVED on by that flag's polarity, and
// nothing is listed while either input is still unresolved (no row shown and
// then withdrawn). Every unflagged row is untouched.
describe("PlanFeatureMatrix — every matrix x /system/info cell (#1654)", () => {
  const MATRIX = {
    pending: () => new Promise<never>(() => {}),
    resolved: () => Promise.resolve(TIERS),
    failed: () => Promise.reject(new Error("tiers down")),
  } as const;
  const INFO: Record<string, Record<string, boolean> | null> = {
    pending: null,
    "both on": { reranking: true, managed_llm: true },
    "both off": { reranking: false, managed_llm: false },
    "reranking off only": { reranking: false, managed_llm: true },
    "managed_llm off only": { reranking: true, managed_llm: false },
    "older backend (no flags)": { plan_page: true },
    "failed ({})": {},
  };
  const CELLS = (Object.keys(MATRIX) as (keyof typeof MATRIX)[]).flatMap((m) =>
    Object.keys(INFO).map((i) => [m, i] as const),
  );
  // The ✓ count each flagged row shows when it is listed (the matrix as served).
  const TICKS = {
    "planMatrix.row_reranking": TIERS.filter((t) => t.reranking).length,
    "planMatrix.row_managedLlm": TIERS.filter((t) => t.managed_llm).length,
  };

  it.each(CELLS)("matrix %s, /system/info %s", async (m, i) => {
    mockGetMatrix.mockImplementation(MATRIX[m]);
    mockFeatures = INFO[i];
    render(<PlanFeatureMatrix currentTier="basic" />);
    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
    });

    if (m === "failed") {
      expect(screen.getByText("loadError")).toBeInTheDocument();
      expect(screen.queryByText("planMatrix.row_contexts")).toBeNull();
      return;
    }
    const features = INFO[i];
    if (m === "pending" || features === null) {
      // Nothing listed yet — and so no benefit that may be withdrawn.
      expect(screen.queryByText("planMatrix.row_contexts")).toBeNull();
      expect(screen.queryByText("planMatrix.row_reranking")).toBeNull();
      expect(screen.queryByText("planMatrix.row_managedLlm")).toBeNull();
      return;
    }

    const shown = {
      // default-ON (#1580): hidden only on an explicit false
      "planMatrix.row_reranking": features.reranking !== false,
      // default-OFF: listed only on an explicit true
      "planMatrix.row_managedLlm": features.managed_llm === true,
    };
    for (const [label, listed] of Object.entries(shown)) {
      if (!listed) {
        expect(screen.queryByText(label)).toBeNull();
      } else {
        expect(rowOf(label).getAllByText("✓").length).toBe(
          TICKS[label as keyof typeof TICKS],
        );
      }
    }
    // The unflagged rows are the matrix as served, in every resolved cell.
    const listedRows = screen.getAllByRole("row").length - 1; // minus header
    expect(listedRows).toBe(21 + Object.values(shown).filter(Boolean).length);
  });
});

// #3147: the user-fact mark, content chunks and the stored-turn quotas.
describe("PlanFeatureMatrix — user-fact mark, content chunks, stored turns (#3147)", () => {
  const ON = {
    reranking: true,
    managed_llm: true,
    user_fact_mark: true,
    store_turns: true,
    content_chunks: true,
  };
  const cellsOf = (label: string) =>
    rowOf(label)
      .getAllByRole("cell")
      .slice(1)
      .map((c) => c.textContent);
  const rowLabels = () =>
    screen
      .getAllByRole("row")
      .map((tr) => tr.querySelector("td")?.textContent ?? "")
      .filter(Boolean);

  it("plan-gated deployment: the tier columns, turn quotas ✗ on a tier without the mark", async () => {
    mockFeatures = {
      ...ON,
      user_fact_mark_require_plan: true,
      content_chunks_require_plan: true,
    };
    render(<PlanFeatureMatrix currentTier="basic" />);
    await screen.findByText("planMatrix.row_storedTurns");

    expect(cellsOf("planMatrix.row_userFactMark")).toEqual([
      "✗",
      "✓",
      "✓",
      "✓",
    ]);
    expect(cellsOf("planMatrix.row_contentChunks")).toEqual([
      "✗",
      "✓",
      "✓",
      "✓",
    ]);
    // Free has a turn pool but no mark: turns are paused there.
    expect(cellsOf("planMatrix.row_storedTurns")).toEqual([
      "✗",
      "10,000",
      "100,000",
      "100,000",
    ]);
    expect(cellsOf("planMatrix.row_turnsPerDay")).toEqual([
      "✗",
      "300",
      "2,000",
      "10,000",
    ]);
    // The turn rows sit right under the memory rows.
    const labels = rowLabels();
    const perDay = labels.indexOf("planMatrix.row_memoriesPerDay");
    expect(labels.slice(perDay + 1, perDay + 3)).toEqual([
      "planMatrix.row_storedTurns",
      "planMatrix.row_turnsPerDay",
    ]);
  });

  it("not plan-gated here: no ✗ for the lower tiers, the turn pools as served", async () => {
    mockFeatures = {
      ...ON,
      user_fact_mark_require_plan: false,
      content_chunks_require_plan: false,
    };
    render(<PlanFeatureMatrix currentTier="basic" />);
    await screen.findByText("planMatrix.row_userFactMark");

    expect(cellsOf("planMatrix.row_userFactMark")).toEqual([
      "✓",
      "✓",
      "✓",
      "✓",
    ]);
    expect(cellsOf("planMatrix.row_contentChunks")).toEqual([
      "✓",
      "✓",
      "✓",
      "✓",
    ]);
    expect(cellsOf("planMatrix.row_storedTurns")).toEqual([
      "1,000",
      "10,000",
      "100,000",
      "100,000",
    ]);
    expect(cellsOf("planMatrix.row_turnsPerDay")).toEqual([
      "50",
      "300",
      "2,000",
      "10,000",
    ]);
  });

  it("turns not stored on this deployment: the turn rows are hidden, the mark stays", async () => {
    mockFeatures = {
      ...ON,
      store_turns: false,
      user_fact_mark_require_plan: true,
      content_chunks_require_plan: true,
    };
    render(<PlanFeatureMatrix currentTier="basic" />);
    await screen.findByText("planMatrix.row_userFactMark");

    expect(screen.queryByText("planMatrix.row_storedTurns")).toBeNull();
    expect(screen.queryByText("planMatrix.row_turnsPerDay")).toBeNull();
  });

  it("the mark does not run here: no mark row and no turn rows", async () => {
    mockFeatures = {
      reranking: true,
      managed_llm: true,
      content_chunks: true,
      user_fact_mark_require_plan: true,
      content_chunks_require_plan: true,
    };
    render(<PlanFeatureMatrix currentTier="basic" />);
    await screen.findByText("planMatrix.row_contentChunks");

    expect(screen.queryByText("planMatrix.row_userFactMark")).toBeNull();
    expect(screen.queryByText("planMatrix.row_storedTurns")).toBeNull();
    expect(screen.queryByText("planMatrix.row_turnsPerDay")).toBeNull();
  });

  it.each([
    ["false", { content_chunks: false }],
    ["absent", {}],
  ])(
    "no chunk vectors on this store (content_chunks %s): the content chunks row is hidden",
    async (_label, chunks) => {
      const { content_chunks: _unused, ...rest } = ON;
      void _unused;
      for (const requirePlan of [false, true]) {
        mockFeatures = {
          ...rest,
          ...chunks,
          user_fact_mark_require_plan: false,
          content_chunks_require_plan: requirePlan,
        };
        const { unmount } = render(<PlanFeatureMatrix currentTier="basic" />);
        await screen.findByText("planMatrix.row_userFactMark");
        expect(screen.queryByText("planMatrix.row_contentChunks")).toBeNull();
        unmount();
      }
    },
  );

  it("plan gate unknown (failed or older /system/info): the conditional rows are not listed", async () => {
    mockFeatures = { ...ON };
    render(<PlanFeatureMatrix currentTier="basic" />);
    await screen.findByText("planMatrix.row_reranking");

    for (const label of [
      "planMatrix.row_userFactMark",
      "planMatrix.row_contentChunks",
      "planMatrix.row_storedTurns",
      "planMatrix.row_turnsPerDay",
    ]) {
      expect(screen.queryByText(label)).toBeNull();
    }
  });

  it("renders ✗ (not a crash) for tier rows that predate the new fields", async () => {
    mockFeatures = {
      ...ON,
      user_fact_mark_require_plan: false,
      content_chunks_require_plan: true,
    };
    const legacy = TIERS.map((tier) => {
      const row = { ...tier } as Partial<(typeof TIERS)[number]>;
      delete row.turn_memory_limit;
      delete row.turns_per_day;
      delete row.content_chunks;
      return row;
    });
    mockGetMatrix.mockResolvedValue(legacy);
    render(<PlanFeatureMatrix currentTier="basic" />);
    await screen.findByText("planMatrix.row_storedTurns");

    expect(cellsOf("planMatrix.row_storedTurns")).toEqual(["✗", "✗", "✗", "✗"]);
    expect(cellsOf("planMatrix.row_turnsPerDay")).toEqual(["✗", "✗", "✗", "✗"]);
    expect(cellsOf("planMatrix.row_contentChunks")).toEqual([
      "✗",
      "✗",
      "✗",
      "✗",
    ]);
    // The rest of the table still renders.
    expect(cellsOf("planMatrix.row_memoriesPerDay")).toEqual([
      "50",
      "300",
      "2,000",
      "10,000",
    ]);
  });

  it("has an en and a ja label for every new row", () => {
    for (const key of [
      "row_storedTurns",
      "row_turnsPerDay",
      "row_userFactMark",
      "row_contentChunks",
    ]) {
      for (const messages of [en, ja]) {
        const value = (messages.workspace.planMatrix as Record<string, string>)[
          key
        ];
        expect(typeof value === "string" && value.length > 0).toBe(true);
      }
    }
  });
});

// #1645: against the REAL shared cache — a fresh module graph per case, the
// API call the only stand-in.
describe("PlanFeatureMatrix on the shared matrix cache (#1645)", () => {
  async function loadReal(getPlanTierMatrix: () => Promise<unknown>) {
    vi.resetModules();
    vi.doUnmock("@/hooks/usePlanFeatures");
    vi.doMock("@/lib/api/workspaces", () => ({ getPlanTierMatrix }));
    const hooks = await import("@/hooks/usePlanFeatures");
    const { PlanFeatureMatrix: Table } = await import("./PlanFeatureMatrix");
    return { hooks, Table };
  }

  it("reads the shared cache instead of issuing its own fetch", async () => {
    const getPlanTierMatrix = vi.fn().mockResolvedValue(TIERS);
    const { hooks, Table } = await loadReal(getPlanTierMatrix);
    // A gate elsewhere on the page (the Sidebar, say) reads the same matrix.
    function Gate() {
      return (
        <span>{hooks.usePlanTierMatrix() ? "gate:ready" : "gate:pending"}</span>
      );
    }

    render(
      <>
        <Gate />
        <Table currentTier="basic" />
      </>,
    );
    await screen.findByText("planMatrix.row_connectors");
    expect(screen.getByText("gate:ready")).toBeInTheDocument();
    expect(getPlanTierMatrix).toHaveBeenCalledTimes(1);
  });

  it("renders an error banner when the retried fetch fails", async () => {
    vi.useFakeTimers();
    try {
      const getPlanTierMatrix = vi
        .fn()
        .mockRejectedValue(new Error("upstream said no"));
      const { Table } = await loadReal(getPlanTierMatrix);

      render(<Table currentTier="basic" />);
      // It inherits the shared hook's three attempts (500 ms / 1000 ms back-off).
      await vi.advanceTimersByTimeAsync(2000);
      expect(getPlanTierMatrix).toHaveBeenCalledTimes(3);
      await vi.advanceTimersByTimeAsync(0);
      // A translated message, never the transport's raw text.
      expect(screen.getByText("loadError")).toBeInTheDocument();
      expect(screen.queryByText(/upstream said no/)).toBeNull();
    } finally {
      vi.useRealTimers();
    }
  });
});
