/**
 * Sleep Reports API Client
 *
 * Issue #526: workspace-scoped sleep reports view.
 * Wraps the two endpoints:
 * - GET /api/v1/admin/sleep-reports (admin cross-workspace)
 * - GET /api/v1/workspaces/{workspace_id}/sleep-reports (owner/admin scoped)
 *
 * Both endpoints accept the same status / source / limit / offset / user_id /
 * context_id filters; the workspace-scoped one omits ``workspace_id``
 * from the query string because it comes from the path.
 */

import { apiClient } from "./base";
import {
  SLEEP_STATUS_OPTIONS,
  type SleepReportSource,
  type SleepStatus,
} from "@/lib/sleep-report";

export { SLEEP_STATUS_OPTIONS, type SleepReportSource, type SleepStatus };

/** #2219: the list filter; the API defaults to "all" when it is left out. */
export type SleepReportSourceFilter = SleepReportSource | "all";

export interface SleepReportSummary {
  id: string;
  user_id: string;
  workspace_id: string | null;
  context_id: string | null;
  context_name: string | null;
  // #1201: email of the user whose partition this run belongs to. Always present
  // on the wire (computed fresh per response, mirroring context_name — hence
  // required, not optional). null when the user_id is a non-human/connector
  // identity absent from the users table, or — on the workspace-scoped routes
  // (#1882) — an account that is no longer a member of that workspace. The UI
  // then falls back to a shortened user_id (see formatUserPartitionLabel).
  user_email: string | null;
  status: SleepStatus;
  // #2219: a Sleep run, or a Memory Analysis run's spend row.
  source: SleepReportSource;
  started_at: string;
  completed_at: string | null;
  memories_processed: number;
  edges_created: number;
  memories_merged: number;
  memories_promoted: number;
  memories_flagged: number;
  llm_calls_made: number;
  llm_tokens_used: number;
  // #1183: judge-LLM calls that raised across all phases — the magnitude
  // behind a 'degraded'/'failed' grading. Optional: reports written before
  // v0.43.0 lack the column in older cached payloads.
  llm_call_failures?: number;
  // #3019: the phases this run's budget limited, in run order: "skipped" (not
  // run, its budget was used up at entry) or "cut" (stopped with work left).
  // Derived by the API from the stored phase results; {} when none was
  // limited. Optional: older API versions do not send it.
  budget_limited_phases?: Record<string, BudgetLimit>;
}

/** #3019: how a phase's budget limited it in a run. */
export type BudgetLimit = "skipped" | "cut";

export interface PhaseResult {
  success: boolean;
  skipped: boolean;
  skip_reason: string | null;
  error: string | null;
  llm_calls: number;
  // #1183: judge calls that raised in THIS phase. Absent on pre-v0.43.0
  // report blobs (JSONB written by older reporters).
  llm_call_failures?: number;
  memories_processed: number;
  details: Record<string, unknown> | null;
}

export interface SleepReportDetail extends SleepReportSummary {
  context_deleted: boolean;
  embedding_calls_made: number;
  error_message: string | null;
  edge_discovery_result: PhaseResult | null;
  dedup_result: PhaseResult | null;
  importance_result: PhaseResult | null;
  consolidation_result: PhaseResult | null;
  reindex_result: PhaseResult | null;
}

export interface SleepActionItem {
  id: number;
  phase: string;
  action_type: string;
  memory_id: string | null;
  target_id: string | null;
  details: Record<string, unknown> | null;
  created_at: string;
}

export interface SleepReportListResponse {
  reports: SleepReportSummary[];
  total: number;
  limit: number;
  offset: number;
}

export interface SleepReportDetailResponse {
  report: SleepReportDetail;
  actions: SleepActionItem[];
  action_count: number;
  /** #3245: lane picker actions left out of this read (shown only to the
   * report's own user); null or absent when none were. */
  lane_select_actions_withheld?: number | null;
}

export interface SleepRunResponse {
  report_ids: string[];
}

export interface FetchAdminSleepReportsParams {
  status?: SleepStatus;
  source?: SleepReportSourceFilter;
  limit?: number;
  offset?: number;
  user_id?: string;
  context_id?: string;
}

export interface FetchWorkspaceSleepReportsParams {
  status?: SleepStatus;
  source?: SleepReportSourceFilter;
  limit?: number;
  offset?: number;
  user_id?: string;
  context_id?: string;
}

/**
 * Fetch admin (cross-workspace) sleep reports list.
 */
export async function fetchAdminSleepReports(
  params: FetchAdminSleepReportsParams = {},
): Promise<SleepReportListResponse> {
  const search = new URLSearchParams();
  if (params.status) search.set("status", params.status);
  if (params.source) search.set("source", params.source);
  if (params.limit !== undefined) search.set("limit", String(params.limit));
  if (params.offset !== undefined) search.set("offset", String(params.offset));
  if (params.user_id) search.set("user_id", params.user_id);
  if (params.context_id) search.set("context_id", params.context_id);
  const query = search.toString();
  return apiClient.get<SleepReportListResponse>(
    `/api/v1/admin/sleep-reports${query ? `?${query}` : ""}`,
  );
}

/**
 * Fetch a single admin sleep report detail.
 */
export async function fetchAdminSleepReportDetail(
  reportId: string,
): Promise<SleepReportDetailResponse> {
  return apiClient.get<SleepReportDetailResponse>(
    `/api/v1/admin/sleep-reports/${encodeURIComponent(reportId)}`,
  );
}

/**
 * Fetch workspace-scoped sleep reports list.
 */
export async function fetchWorkspaceSleepReports(
  workspaceId: string,
  params: FetchWorkspaceSleepReportsParams = {},
): Promise<SleepReportListResponse> {
  const search = new URLSearchParams();
  if (params.status) search.set("status", params.status);
  if (params.source) search.set("source", params.source);
  if (params.limit !== undefined) search.set("limit", String(params.limit));
  if (params.offset !== undefined) search.set("offset", String(params.offset));
  if (params.user_id) search.set("user_id", params.user_id);
  if (params.context_id) search.set("context_id", params.context_id);
  const query = search.toString();
  return apiClient.get<SleepReportListResponse>(
    `/api/v1/workspaces/${encodeURIComponent(workspaceId)}/sleep-reports${query ? `?${query}` : ""}`,
  );
}

/**
 * Fetch a single workspace-scoped sleep report detail.
 */
export async function fetchWorkspaceSleepReportDetail(
  workspaceId: string,
  reportId: string,
): Promise<SleepReportDetailResponse> {
  return apiClient.get<SleepReportDetailResponse>(
    `/api/v1/workspaces/${encodeURIComponent(workspaceId)}/sleep-reports/${encodeURIComponent(reportId)}`,
  );
}
