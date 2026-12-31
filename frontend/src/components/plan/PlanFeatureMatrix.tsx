"use client";

/**
 * PlanFeatureMatrix (#1138)
 *
 * Per-tier capability comparison (free / basic / pro / promax) for the owner
 * Plan page.
 * Source of truth = backend `GET /api/v1/workspaces/plans/tiers` (curated from
 * `config/plan_tiers.py`, env-overridable), read through the shared module
 * cache every gate uses (#1645) — one fetch, with its retry, instead of a
 * private one. **No price column** — pricing lives on the payment side
 * (#1141 / #1096); this surface is feature limits only.
 *
 * Numeric `0` renders as ✗ ("not available on this tier"); booleans render
 * ✓ / ✗. The caller's current tier column is highlighted.
 *
 * #1654: the matrix says which TIER has a feature; it does not know whether
 * THIS DEPLOYMENT provides it. A row whose feature the deployment has
 * switched off (its `GATE_SPECS` flag, by that flag's own polarity — the
 * reranker is off only on an explicit `reranking: false`) is no benefit of
 * any tier here, so it is not listed. Hidden rather than marked: saying "not
 * available on this deployment" in a cell needs copy that does not exist yet
 * (the `gate.deployment.*` namespace is #1646's), and ✗ alone would read as
 * "not on this tier" — a plan answer to a deployment question. Deployment
 * copy never carries a CTA either way. The table waits for `/system/info`
 * rather than list a row it may have to withdraw.
 *
 * #3147: the same rule for rows with no gate of their own. The user-fact mark
 * row is listed only where the mark runs (`features.user_fact_mark`), the two
 * stored-turn quota rows only where turns are stored (`features.store_turns`),
 * content chunks only where the vector store keeps chunk vectors
 * (`features.content_chunks`, not on the embedded LanceDB store).
 * The mark is its own row, not a turn row: it judges every memory of a context
 * whose user facts lane is on, stored turns or not. The mark and content
 * chunks are "conditional" plan features (`feature_enforcement`): a plan
 * without them is refused or skipped only where `*_require_plan` is set. Not
 * set, every plan has the feature here, so the row shows ✓ on every tier
 * rather than the tier column, whose ✗ would be a plan answer the deployment
 * does not give. Unknown (a failed or older `/system/info`), the row is not
 * listed. Turns are paused for a plan without the mark where the mark is
 * plan-gated, so the turn quotas read ✗ on such a tier.
 *
 * #3393: reranking is described as working with the workspace's own API key,
 * with what is sent to the key's provider, except on a deployment that has a
 * reranker of its own (`features.platform_reranker`).
 */

import { useTranslations } from "next-intl";
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table";
import { ErrorBanner } from "@/components/common/ErrorBanner";
import { TableLoadingState } from "@/components/common/LoadingState";
import { useLocale } from "@/i18n";
import { usePlanTierMatrixState } from "@/hooks/usePlanFeatures";
import { useSystemFeatures } from "@/hooks/useSystemFeatures";
import {
  GATE_KEYS,
  GATE_SPECS,
  deploymentFlagOff,
  type GateKey,
  type GateSpec,
} from "@/lib/gates/featureGates";
import { planLabelForTier } from "@/lib/utils/planLabel";
import type { PlanTierFeature } from "@/lib/api/workspaces";

type RowKind = "number" | "bytes" | "bool";

interface MatrixRow {
  key: string;
  field: keyof PlanTierFeature;
  kind: RowKind;
  beta?: boolean; // tag this capability as Beta (badge next to the row label)
  /** #3147: a default-off `/system/info` flag the row needs to be listed. */
  deploymentFlag?: "user_fact_mark" | "store_turns" | "content_chunks";
  /**
   * #3147: a "conditional" plan feature the row depends on. `flag` says
   * whether this deployment gates it by plan; `field` is the tier column that
   * says which tiers have it.
   */
  planGate?: {
    flag: "user_fact_mark_require_plan" | "content_chunks_require_plan";
    field: "user_fact_mark" | "content_chunks";
  };
}

const USER_FACT_MARK_GATE = {
  flag: "user_fact_mark_require_plan",
  field: "user_fact_mark",
} as const;

const ROWS: MatrixRow[] = [
  { key: "contexts", field: "max_contexts", kind: "number" },
  { key: "members", field: "max_members", kind: "number" },
  // #1550: owned-workspace cap for a user whose top workspace is on this
  // tier (1 base + tier grant; per-user slot bonuses stack on top).
  { key: "ownedWorkspaces", field: "owned_workspaces", kind: "number" },
  { key: "memories", field: "memory_limit", kind: "number" },
  { key: "memoriesPerDay", field: "memories_per_day", kind: "number" }, // #1549
  // #3147: the stored-turn pool (#3091), a pool of its own next to memories.
  {
    key: "storedTurns",
    field: "turn_memory_limit",
    kind: "number",
    deploymentFlag: "store_turns",
    planGate: USER_FACT_MARK_GATE,
  },
  {
    key: "turnsPerDay",
    field: "turns_per_day",
    kind: "number",
    deploymentFlag: "store_turns",
    planGate: USER_FACT_MARK_GATE,
  },
  { key: "storage", field: "storage_limit_bytes", kind: "bytes" },
  { key: "mcpPerDay", field: "mcp_calls_per_day", kind: "number" },
  { key: "restPerDay", field: "rest_calls_per_day", kind: "number" },
  { key: "publicPerDay", field: "public_calls_per_day", kind: "number" },
  { key: "resourceTokens", field: "max_resource_tokens", kind: "number" },
  // #1551: the API serves these three numeric rows as 0 below XL (creation
  // view); the boolean rows further down name the capability itself.
  {
    key: "connectorSeats",
    field: "max_connectors",
    kind: "number",
    beta: true,
  },
  {
    key: "analysisPerDay",
    field: "analysis_runs_per_day",
    kind: "number",
    beta: true,
  },
  {
    key: "sleepContexts",
    field: "sleep_enabled_contexts_limit",
    kind: "number",
    beta: true,
  },
  { key: "reranking", field: "reranking", kind: "bool" },
  {
    key: "contentChunks",
    field: "content_chunks",
    kind: "bool",
    deploymentFlag: "content_chunks",
    planGate: { flag: "content_chunks_require_plan", field: "content_chunks" },
  },
  {
    key: "userFactMark",
    field: "user_fact_mark",
    kind: "bool",
    deploymentFlag: "user_fact_mark",
    planGate: USER_FACT_MARK_GATE,
  },
  { key: "managedEmbeddings", field: "managed_embeddings", kind: "bool" },
  // #1569: Memory Analysis on the deployment's managed LLM (no workspace key).
  { key: "managedLlm", field: "managed_llm", kind: "bool", beta: true },
  { key: "secretStore", field: "secret_store", kind: "bool", beta: true },
  { key: "sharedContexts", field: "shared_contexts", kind: "bool" },
  { key: "teamInvitations", field: "team_invitations", kind: "bool" },
  // #1551: XL-only to CREATE — existing objects on lower tiers keep serving.
  { key: "resources", field: "resources", kind: "bool" },
  { key: "connectors", field: "connectors", kind: "bool", beta: true },
  { key: "publicFeatures", field: "public_contexts", kind: "bool" },
  { key: "operationHistory", field: "operation_history", kind: "bool" },
];

/**
 * #1654: the gate each row describes — the `GATE_SPECS` entry whose matrix
 * test reads the row's column. Derived rather than listed, so every row whose
 * feature carries a deployment flag (today `reranking` and `managed_llm`)
 * follows the same rule, and a flag added to a spec later needs no change
 * here.
 */
const GATE_BY_FIELD: ReadonlyMap<keyof PlanTierFeature, GateKey> = new Map(
  GATE_KEYS.flatMap((key): [keyof PlanTierFeature, GateKey][] => {
    const field = (GATE_SPECS[key] as GateSpec).matrix?.field;
    return field ? [[field, key]] : [];
  }),
);

// GiB/MiB storage, matching the admin plan-tiers convention. The shared
// `formatBytes` util renders MB/GB, which diverges from the GiB convention
// used for plan quotas (see components/admin/plans/_addon-types.ts).
function formatStorage(bytes: number): string {
  const gib = bytes / 1024 ** 3;
  if (gib >= 1) {
    return Number.isInteger(gib) ? `${gib} GiB` : `${gib.toFixed(1)} GiB`;
  }
  const mib = bytes / 1024 ** 2;
  if (mib >= 1) {
    return Number.isInteger(mib) ? `${mib} MiB` : `${mib.toFixed(0)} MiB`;
  }
  return `${bytes.toLocaleString()} B`;
}

export function PlanFeatureMatrix({
  currentTier,
}: {
  currentTier?: string | null;
}) {
  const t = useTranslations("workspace");
  const tTiers = useTranslations("admin.plans.tiersTable");
  const { locale } = useLocale();
  // #1645: the shared matrix cache. Unlike the gates, which read a failure
  // as pending, this surface owns an error UI, so it reads the failure too.
  const { tiers, failed } = usePlanTierMatrixState();
  // #1654: `null` while /system/info is in flight (a test double may hand
  // back `undefined`; that is unresolved too).
  const features = useSystemFeatures() ?? null;
  // true = switched off here; null = its flag has not resolved yet.
  const offOnDeployment = (row: MatrixRow): boolean | null => {
    const key = GATE_BY_FIELD.get(row.field);
    if (key) return deploymentFlagOff(key, features);
    if (!row.deploymentFlag && !row.planGate) return false;
    if (features === null) return null;
    // #3147: default-off, and a plan gate whose setting is unknown hides too.
    if (row.deploymentFlag && features[row.deploymentFlag] !== true)
      return true;
    return row.planGate
      ? typeof features[row.planGate.flag] !== "boolean"
      : false;
  };

  if (failed) return <ErrorBanner error={tTiers("loadError")} />;
  if (!tiers || ROWS.some((row) => offOnDeployment(row) === null)) {
    return <TableLoadingState rows={6} />;
  }
  const rows = ROWS.filter((row) => offOnDeployment(row) !== true);

  const no = (
    <span
      className="text-gray-300 dark:text-gray-600"
      aria-label={t("planMatrix.notIncluded")}
    >
      ✗
    </span>
  );

  const platformReranker = features?.platform_reranker === true;
  const rowLabel = (row: MatrixRow): string =>
    row.key === "reranking" && platformReranker
      ? t("planMatrix.row_rerankingPlatform")
      : t(`planMatrix.row_${row.key}`);

  const renderCell = (row: MatrixRow, tier: PlanTierFeature) => {
    const value = tier[row.field];
    // #3147: a listed planGate row has a resolved flag (see offOnDeployment).
    // Gated, a tier without the feature is ✗; not gated, every tier has it.
    const planGated = row.planGate
      ? features?.[row.planGate.flag] === true
      : undefined;
    if (row.planGate && planGated && !tier[row.planGate.field]) return no;
    if (row.kind === "bool") {
      return value || planGated === false ? (
        <span
          className="text-green-600 dark:text-green-400"
          aria-label={t("planMatrix.included")}
        >
          ✓
        </span>
      ) : (
        no
      );
    }
    // A field an older API omits (e.g. memories_per_day before #1549) renders
    // as ✗ rather than crashing on `undefined.toLocaleString`.
    const n = (value as number | undefined) ?? 0;
    if (n === 0) return no;
    return row.kind === "bytes" ? formatStorage(n) : n.toLocaleString(locale);
  };

  return (
    <div className="overflow-x-auto rounded-lg border border-gray-200 dark:border-gray-700">
      <Table>
        <TableHeader>
          <TableRow>
            <TableHead>{t("planMatrix.featureColumn")}</TableHead>
            {tiers.map((tier) => (
              <TableHead
                key={tier.name}
                className={`text-center ${
                  tier.name === currentTier ? "font-bold text-primary" : ""
                }`}
              >
                {planLabelForTier(tier.name, tier.display_name, locale)}
                {tier.name === currentTier && (
                  <span className="ml-1 text-xs font-normal text-gray-500">
                    ({t("planMatrix.current")})
                  </span>
                )}
              </TableHead>
            ))}
          </TableRow>
        </TableHeader>
        <TableBody>
          {rows.map((row) => (
            <TableRow key={row.key}>
              <TableCell className="text-sm font-medium">
                <span className="inline-flex items-center gap-2">
                  {rowLabel(row)}
                  {row.beta && (
                    <span className="rounded-full bg-amber-100 px-1.5 py-0.5 text-[10px] font-medium text-amber-800 dark:bg-amber-900/30 dark:text-amber-200">
                      {t("planMatrix.beta")}
                    </span>
                  )}
                </span>
                {row.key === "reranking" && !platformReranker && (
                  <p className="max-w-xs text-xs font-normal text-muted-foreground">
                    {t("planMatrix.rerankingOwnKeyDesc")}
                  </p>
                )}
              </TableCell>
              {tiers.map((tier) => (
                <TableCell
                  key={tier.name}
                  className={`text-center text-sm ${
                    tier.name === currentTier
                      ? "bg-gray-50 dark:bg-gray-800/40"
                      : ""
                  }`}
                >
                  {renderCell(row, tier)}
                </TableCell>
              ))}
            </TableRow>
          ))}
        </TableBody>
      </Table>
    </div>
  );
}
