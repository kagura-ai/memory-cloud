/**
 * Workspaces API Client
 *
 * Issue #115 Phase B-5: Workspace-level Multi-tenancy Frontend
 */

import { apiClient } from "./base";
import { WorkspaceRole } from "@/lib/auth/rbac";
import type {
  DailyLimitResetResult,
  UsageCurrentResponse,
  UsageHistoryResponse,
  UsageBreakdownResponse,
} from "./usage";

export interface Workspace {
  id: string;
  name: string;
  description: string | null;
  owner_user_id: string;
  plan_name: string;
  member_count: number;
  context_count: number;
  /**
   * Effective context cap for this workspace (#1487) — the same number the
   * create path enforces, already including the plan tier, any
   * PLAN_*_MAX_CONTEXTS override and the purchasable addon bonus.
   *
   * Optional because an older API build does not send it. Treat `undefined` as
   * "unknown, do not block": the create call is authoritative either way, and
   * blocking on a guess is what #1487 was about.
   */
  max_contexts?: number;
  created_at: string;
  current_user_role?: string | null; // Current user's role in this workspace
  /**
   * Memory Analysis allowlist gate (#497). True iff this workspace
   * is in ANALYSIS_ENABLED_WORKSPACE_IDS on the server. The other 3 gates
   * (Pro tier / BYOK / quota) are evaluated lazily on the actual API call;
   * this flag exists purely so the UI can hide the analyses tab + kebab
   * entry for non-allowlisted workspaces (cleaner UX than showing an
   * empty state).
   */
  analyses_enabled?: boolean;
  /**
   * #2918: suspended because its owner has more workspaces than their plan
   * allows. Sent on every row (members see it too); absent on an older API.
   * A suspended workspace is never selectable as the current one.
   */
  slot_suspended?: boolean;
}

export interface CredentialsStatusInfo {
  api_key_count: number;
  api_key_visible: boolean;
  claude_app_visible: boolean | null;
  chatgpt_app_visible: boolean | null;
  custom_app_count: number;
}

export interface WorkspaceMember {
  user_id: string;
  user_name: string | null;
  user_email: string | null;
  role: WorkspaceRole;
  joined_at: string | null;
  /** #1943: no seat on the plan — refused until seats are freed or the plan grows. */
  seat_paused?: boolean;
  credentials_status?: CredentialsStatusInfo | null; // New: credentials info

  // User activity fields
  last_login_at?: string | null;
  current_context_id?: string | null;
  current_context_name?: string | null;

  // Issue #234: Context access restriction
  allowed_context_ids?: string[] | null;
}

export interface CreateWorkspaceRequest {
  name: string;
  description?: string;
  // Issue #169: Default context settings
  default_context_name?: string;
  default_context_summary?: string;
  default_context_usage_guide?: string;
  // #1517: the server validates this against the embedding-model registry
  // narrowed by the deployment's allowlist, not against a fixed pair. Pinning
  // two OpenAI names here left typed callers unable to send a self-hosted
  // model the deployment actually serves without a cast.
  default_context_embedding_model?: string;
}

export interface UpdateWorkspaceRequest {
  name?: string;
  description?: string;
}

export interface AddMemberRequest {
  user_id: string;
  role: WorkspaceRole;
  allowed_context_ids?: string[] | null; // #2326: omitted or null = not set
}

export interface UpdateMemberRoleRequest {
  role: WorkspaceRole;
}

// Issue #249: Context usage statistics
export interface ContextStatsItem {
  context_id: string;
  context_name: string;
  memory_count: number;
  last_activity: string | null;
  member_count: number;
  api_calls_week: number;
  active_users_week: number;
  avg_response_time_ms: number;
}

export interface WorkspaceTotals {
  memory_count: number;
  // #2744: distinct users over the same 7-day rows as the per-context
  // counts (not their sum: a user active in several contexts counts once).
  active_users_week: number;
}

// Dashboard context stat (workspace-level, distinct from Qdrant ContextStats in types/context.ts)
export interface DashboardContextStats {
  context_id: string;
  context_name: string;
  created_by: string | null;
  created_by_name: string | null;
  memory_count: number;
  is_private?: boolean;
  /**
   * #1496: saved but not searchable. A failed embedding never reaches Qdrant,
   * and BM25 lives there too, so recall misses these in both modes.
   * Optional — an older backend does not send it.
   */
  unsearchable_count?: number;
  /** Subset of the above that has stopped retrying on its own (#1496). */
  stalled_count?: number;
  erased_count?: number;
}

export interface PrivateContextAggregation {
  context_count: number;
  memory_count: number;
}

export interface WorkspaceStats {
  total_memories: number;
  context_count: number;
  contexts: DashboardContextStats[];
  private_aggregation?: PrivateContextAggregation | null;
  plan_name: string;
  /** #1496: totals across the contexts this caller can see. */
  unsearchable_memories?: number;
  stalled_memories?: number;
  erased_memories?: number;
}

export interface ContextStatsResponse {
  contexts: ContextStatsItem[];
  total_contexts: number;
  workspace_totals: WorkspaceTotals;
}

export interface DailyUsageItem {
  date: string;
  api_calls: number;
  unique_users: number;
}

export interface UserActivityItem {
  user_id: string;
  user_name: string | null;
  user_email: string | null;
  api_calls: number;
  last_activity: string | null;
  timezone?: string;
}

export interface ContextUsageTimelineResponse {
  context_id: string;
  context_name: string;
  daily_usage: DailyUsageItem[];
  total_calls: number;
}

export interface ContextUserActivityResponse {
  context_id: string;
  context_name: string;
  users: UserActivityItem[];
  total_users: number;
}

/**
 * List all workspaces user belongs to
 */
export async function listWorkspaces(): Promise<Workspace[]> {
  return apiClient.get<Workspace[]>("/api/v1/workspaces");
}

/**
 * Create a new workspace
 */
export async function createWorkspace(
  data: CreateWorkspaceRequest,
): Promise<Workspace> {
  return apiClient.post<Workspace>("/api/v1/workspaces", data);
}

/**
 * Get workspace details
 */
export async function getWorkspace(workspaceId: string): Promise<Workspace> {
  return apiClient.get<Workspace>(`/api/v1/workspaces/${workspaceId}`);
}

/**
 * Update workspace
 */
export async function updateWorkspace(
  workspaceId: string,
  data: UpdateWorkspaceRequest,
): Promise<Workspace> {
  return apiClient.put<Workspace>(`/api/v1/workspaces/${workspaceId}`, data);
}

/**
 * Delete workspace
 */
export async function deleteWorkspace(workspaceId: string): Promise<void> {
  return apiClient.delete<void>(`/api/v1/workspaces/${workspaceId}`);
}

/**
 * List workspace members
 */
export async function listMembers(
  workspaceId: string,
): Promise<WorkspaceMember[]> {
  return apiClient.get<WorkspaceMember[]>(
    `/api/v1/workspaces/${workspaceId}/members`,
  );
}

/**
 * Add member to workspace
 */
export async function addMember(
  workspaceId: string,
  data: AddMemberRequest,
): Promise<WorkspaceMember> {
  return apiClient.post<WorkspaceMember>(
    `/api/v1/workspaces/${workspaceId}/members`,
    data,
  );
}

/**
 * Update member role
 */
export async function updateMemberRole(
  workspaceId: string,
  userId: string,
  data: UpdateMemberRoleRequest,
): Promise<WorkspaceMember> {
  return apiClient.put<WorkspaceMember>(
    `/api/v1/workspaces/${workspaceId}/members/${userId}`,
    data,
  );
}

/**
 * Remove member from workspace
 */
export async function removeMember(
  workspaceId: string,
  userId: string,
): Promise<void> {
  return apiClient.delete<void>(
    `/api/v1/workspaces/${workspaceId}/members/${userId}`,
  );
}

/**
 * Update member's context access restriction
 * Issue #234: Context access restriction for member/viewer
 *
 * @param allowedContextIds - null: no restriction, []: no access, [uuid,...]: only these contexts
 */
export async function updateMemberContextAccess(
  workspaceId: string,
  userId: string,
  allowedContextIds: string[] | null,
): Promise<{
  status: string;
  user_id: string;
  allowed_context_ids: string[] | null;
}> {
  return apiClient.put(
    `/api/v1/workspaces/${workspaceId}/members/${userId}/context-access`,
    {
      allowed_context_ids: allowedContextIds,
    },
  );
}

/** A context the context access dialog offers for one member (#2327). */
export interface MemberContextAccessContext {
  id: string;
  name: string;
  display_name: string | null;
  summary: string | null;
  is_private: boolean;
  /** The member's own private context: assignable to them, to nobody else. */
  is_own_private: boolean;
}

/** A member's context access list and the contexts it may hold (#2327). */
export interface MemberContextAccess {
  user_id: string;
  role: string;
  allowed_context_ids: string[] | null;
  /** Every shared context of the workspace plus the member's own private ones. */
  contexts: MemberContextAccessContext[];
}

/**
 * The contexts the context access dialog offers for a member (#2327): the
 * workspace's shared contexts and the member's own private ones, with the
 * member's current list. Admin or owner only.
 */
export async function getMemberContextAccess(
  workspaceId: string,
  userId: string,
): Promise<MemberContextAccess> {
  return apiClient.get<MemberContextAccess>(
    `/api/v1/workspaces/${workspaceId}/members/${userId}/context-access`,
  );
}

/**
 * Get workspace statistics
 */
export async function getWorkspaceStats(workspaceId: string): Promise<{
  total_memories: number;
  total_storage_mb: number;
  context_count: number;
  member_count: number;
}> {
  return apiClient.get(`/api/v1/workspaces/${workspaceId}/stats`);
}

/**
 * Switch to a different workspace
 */
export async function switchWorkspace(workspaceId: string): Promise<void> {
  return apiClient.put<void>(`/api/v1/workspaces/${workspaceId}/switch`);
}

/**
 * Get workspace-wide current usage vs plan limits
 * Aggregates usage across all workspace members
 */
export async function getWorkspaceUsageCurrent(): Promise<UsageCurrentResponse> {
  return apiClient.get<UsageCurrentResponse>("/api/v1/workspace/usage/current");
}

/**
 * #3260: use one daily creation limit reset of the workspace (owner or admin,
 * browser session). Adds the configured amount to the current UTC day.
 */
export async function postDailyLimitReset(
  workspaceId: string,
): Promise<DailyLimitResetResult> {
  return apiClient.post<DailyLimitResetResult>(
    `/api/v1/workspaces/${encodeURIComponent(workspaceId)}/daily-limit-resets`,
  );
}

/**
 * Get workspace-wide historical usage data
 * Aggregates daily API calls across all workspace members
 */
export async function getWorkspaceUsageHistory(
  days: number = 7,
): Promise<UsageHistoryResponse> {
  return apiClient.get<UsageHistoryResponse>(
    `/api/v1/workspace/usage/history?days=${days}`,
  );
}

/**
 * Get workspace-wide usage breakdown by endpoint
 * Aggregates endpoint usage across all workspace members
 */
export async function getWorkspaceUsageBreakdown(
  days: number = 30,
): Promise<UsageBreakdownResponse> {
  return apiClient.get<UsageBreakdownResponse>(
    `/api/v1/workspace/usage/breakdown?days=${days}`,
  );
}

// ============================================================================
// Workspace Plan Management (Issue #164)
// ============================================================================

export interface WorkspacePlanInfo {
  workspace_id: string;
  workspace_name: string;
  current_plan: string;
  plan_display_name: string;
  usage: {
    memories: number;
    contexts: number;
  };
  quotas: {
    memory_limit: number;
    /** #3310: the part of `memory_limit` that referrals added. Absent on an older backend. */
    referral_memory_bonus?: number;
    max_contexts: number;
    mcp_calls_per_day: number;
    mcp_calls_per_week: number;
    rest_calls_per_day: number;
    public_calls_per_day: number;
    // #242 / #1560: SERVE caps for resource tokens on this tier — the source
    // for the token screens' "used / max" and quota-capacity displays. Stay
    // positive on M/L for tokens that already exist there even though
    // creating a new one is XL-only (#1551); the create gate is the tier
    // matrix boolean (`usePlanFeatures`), not these numbers.
    max_resource_tokens: number;
    max_quota_capacity: number;
    // #3091: the stored-turn pool (live turns; turns created per UTC day).
    // Optional: an older backend omits them.
    turn_memory_limit?: number;
    turns_per_day?: number;
  };
  can_upgrade: boolean;
  can_downgrade: boolean;
  /** #3091: live stored conversation turns (not in `usage.memories`). */
  turn_memory_count?: number;
  /** #3091: whether this deployment stores conversation turns at all. */
  store_turns_available?: boolean;
  /**
   * #1939: paid-only features paused because the plan no longer carries them
   * (back on Free) while the workspace still has objects they drive. Nothing
   * was deleted; re-subscribing resumes them. Kept as `string[]` so a name a
   * newer backend adds degrades to "not shown" rather than a type error.
   */
  suspended?: string[];
}

export interface AvailablePlanInfo {
  name: string;
  display_name: string;
  quotas: {
    memory_limit: number;
    max_contexts: number;
    mcp_calls_per_day: number;
    mcp_calls_per_week: number;
    rest_calls_per_day: number;
    public_calls_per_day: number;
  };
  features: string[];
}

/**
 * Get workspace plan information
 * Issue #164: Workspace plan management
 */
export async function getWorkspacePlan(
  workspaceId: string,
): Promise<WorkspacePlanInfo> {
  return apiClient.get<WorkspacePlanInfo>(
    `/api/v1/workspaces/${workspaceId}/plan`,
  );
}

/**
 * One tier's curated feature/limit values for the Plan-page comparison matrix
 * (#1138). Mirrors the backend `PlanTierFeature`. Numeric fields use `0` for
 * "not available on this tier"; price is intentionally absent (it lives on the
 * payment side — #1141 / #1096).
 */
export interface PlanTierFeature {
  name: string;
  display_name: string;
  max_contexts: number;
  max_members: number;
  owned_workspaces: number; // #1550: per-user owned cap on this tier (1 + grant)
  memory_limit: number;
  // #1549: memories created per UTC day. Optional: an API predating #1549
  // omits it (rolling deploy), and the matrix renders it as ✗ / 0.
  memories_per_day?: number;
  // #3147: the tier's stored-turn pool (#3091). Optional: an older API omits
  // them, and the matrix renders them as ✗ / 0.
  turn_memory_limit?: number;
  turns_per_day?: number;
  storage_limit_bytes: number;
  mcp_calls_per_day: number;
  rest_calls_per_day: number;
  public_calls_per_day: number;
  max_resource_tokens: number;
  max_connectors: number;
  // #2103: contexts that may have content chunk vectors active (0 without
  // `content_chunks`). Optional: an API predating #2103 omits both fields.
  max_content_chunk_contexts?: number;
  analysis_runs_per_day: number;
  sleep_enabled_contexts_limit: number;
  reranking: boolean;
  managed_embeddings: boolean;
  // #1569: Memory Analysis may run on the deployment's managed LLM lane
  // (no workspace OpenAI key). Optional: an API predating #1569 omits it.
  managed_llm?: boolean;
  secret_store: boolean;
  shared_contexts: boolean;
  team_invitations: boolean;
  // #1551: XL-only "may create" gates. When false the matching numeric rows
  // above (tokens / connectors / public calls) are served as 0.
  resources: boolean;
  connectors: boolean;
  public_contexts: boolean;
  operation_history?: boolean;
  // #2103: content chunk vectors. Enforced only where the deployment sets
  // CONTENT_CHUNKS_REQUIRE_PLAN (`feature_enforcement.content_chunks` is
  // "conditional"), so no control hard-disables on this column alone.
  content_chunks?: boolean;
  // #3076: the user-fact mark. Applied only where the deployment sets
  // USER_FACT_MARK_REQUIRE_PLAN ("conditional"); nothing is refused.
  user_fact_mark?: boolean;
  // #1648: what each feature name actually does at runtime — "enforced" (the
  // backend refuses), "conditional" (it refuses or withholds only where a
  // deployment setting turns the check on), "degrades" (the request still
  // succeeds with less) or "advertised" (no runtime check at all; plan pages
  // only).
  // Tier-independent: the same map rides on every row, so a control can look
  // up a feature THIS tier does not have. Optional — an API predating #1648
  // omits it, and a caller must then treat the mode as unknown rather than
  // assume a gate exists.
  feature_enforcement?: Record<string, FeatureEnforcementMode>;
}

/**
 * How a plan feature behaves at runtime (#1648). A feature appearing in the
 * plan registry is NOT by itself evidence of a gate: only `"enforced"` has a
 * backend refusal behind it on every deployment, so only `"enforced"` may be
 * hard-disabled in the UI. `"conditional"` refuses only where a deployment
 * setting turns the check on (it is off by default), and `"degrades"` /
 * `"advertised"` features keep working on every tier — gating any of those
 * three would refuse what this deployment actually allows.
 */
export type FeatureEnforcementMode =
  "enforced" | "conditional" | "degrades" | "advertised";

/** Curated per-tier feature matrix (upgrade order, free → promax) for the Plan page (#1138). */
export async function getPlanTierMatrix(): Promise<PlanTierFeature[]> {
  return apiClient.get<PlanTierFeature[]>("/api/v1/workspaces/plans/tiers");
}

/**
 * Get available plan tiers
 * Issue #164: Plan selection
 */
export async function getAvailablePlans(): Promise<AvailablePlanInfo[]> {
  return apiClient.get<AvailablePlanInfo[]>(
    "/api/v1/workspaces/plans/available",
  );
}

/**
 * Get context usage statistics for workspace
 * Issue #249: Context usage overview
 */
export async function getContextStats(
  workspaceId: string,
): Promise<ContextStatsResponse> {
  return apiClient.get<ContextStatsResponse>(
    `/api/v1/workspaces/${workspaceId}/contexts/stats`,
  );
}

/**
 * Get usage timeline for a specific context
 * Issue #249: Time-series usage data
 */
export async function getContextUsageTimeline(
  workspaceId: string,
  contextId: string,
  days: number = 7,
): Promise<ContextUsageTimelineResponse> {
  return apiClient.get<ContextUsageTimelineResponse>(
    `/api/v1/workspaces/${workspaceId}/contexts/${contextId}/usage-timeline?days=${days}`,
  );
}

/**
 * Get user activity for a specific context
 * Issue #249: Per-user activity breakdown
 */
export async function getContextUserActivity(
  workspaceId: string,
  contextId: string,
  days: number = 7,
): Promise<ContextUserActivityResponse> {
  return apiClient.get<ContextUserActivityResponse>(
    `/api/v1/workspaces/${workspaceId}/contexts/${contextId}/user-activity?days=${days}`,
  );
}

/**
 * Memory Timeline (Issue #275 Task 6)
 */

export interface DailyMemoryCount {
  date: string;
  count: number;
}

export interface MemoryTimelineResponse {
  workspace_id: string;
  workspace_name: string;
  daily_counts: DailyMemoryCount[];
  memories_created_in_period: number; // Renamed for clarity
  period_start: string;
  period_end: string;
}

export async function getWorkspaceMemoryTimeline(
  workspaceId: string,
  days: number = 30,
  contextId?: string,
): Promise<MemoryTimelineResponse> {
  const params = new URLSearchParams({ days: days.toString() });
  if (contextId) params.set("context_id", contextId);
  return apiClient.get<MemoryTimelineResponse>(
    `/api/v1/workspaces/${workspaceId}/memory-timeline?${params.toString()}`,
  );
}

/**
 * Resource Ingest API statistics
 * Issue #265
 */
export interface ResourceIngestStats {
  total_events: number;
  last_n_days: number;
  avg_per_day: number;
  active_tokens: number;
  timeline: Array<{ date: string; count: number }>;
}

/**
 * Public Search API statistics
 * Issue #265
 */
export interface PublicSearchStats {
  total_searches: number;
  last_n_days: number;
  anonymous: number;
  authenticated: number;
  timeline: Array<{
    date: string;
    total: number;
    anonymous: number;
    authenticated: number;
  }>;
}

/**
 * Public API statistics response
 * Issue #265
 */
export interface PublicAPIStatsResponse {
  resource_ingest: ResourceIngestStats;
  public_search: PublicSearchStats;
}

/**
 * Get Public API usage statistics for a public context
 * Issue #265: Resource Ingest and Public Search API stats
 */
export async function getContextPublicAPIStats(
  workspaceId: string,
  contextId: string,
  days: number = 7,
): Promise<PublicAPIStatsResponse> {
  return apiClient.get<PublicAPIStatsResponse>(
    `/api/v1/workspaces/${workspaceId}/contexts/${contextId}/public-api-stats?days=${days}`,
  );
}

/**
 * OpenAI API key status for workspace
 * Issue #181: API key guidance in context creation
 */
export interface OpenAIKeyStatus {
  /** Does this workspace own an OpenAI key? Describes the workspace's keys. */
  has_key: boolean;
  /**
   * #1495: can embeddings actually be generated — own key OR the platform
   * credential. This is the question availability warnings must ask; `has_key`
   * says nothing about whether the workspace is healthy.
   *
   * Optional so a response from a server predating the field reads as
   * undefined rather than false, and callers can fall back deliberately.
   */
  embedding_available?: boolean;
  can_configure: boolean;
  external_keys_url: string;
}

/**
 * Check if workspace has OpenAI API key
 * Issue #181: Prevent context creation errors
 */
export async function checkOpenAIKeyStatus(
  workspaceId: string,
): Promise<OpenAIKeyStatus> {
  return apiClient.get<OpenAIKeyStatus>(
    `/api/v1/workspaces/${workspaceId}/openai-key-status`,
  );
}

// ============================================================================
// Member Usage (Issue #331)
// ============================================================================

export interface MemberUsageEntry {
  user_id: string;
  name: string | null;
  email: string | null;
  memory_count: number;
  api_calls_today: number;
  api_calls_week: number;
}

export interface MemberUsageResponse {
  members: MemberUsageEntry[];
  total_members: number;
}

export async function getWorkspaceMemberUsage(): Promise<MemberUsageResponse> {
  return apiClient.get<MemberUsageResponse>("/api/v1/workspace/usage/members");
}
