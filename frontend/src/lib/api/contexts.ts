/**
 * Contexts API Client
 *
 * Issue #82 → #160: Context-based Multi-Collection Support (renamed from Projects)
 */

import type { RerankerKeyProvider } from "@/lib/rerankerKeys";
import { apiClient } from "./base";
import { ContextRole, WorkspaceRole } from "@/lib/auth/rbac";
import type {
  Context,
  ContextListResponse,
  ContextStats,
  CreateContextRequest,
  StoreTurns,
  StoreTurnsUpdate,
  UpdateContextRequest,
} from "@/lib/types/context";

// Re-export types for consumers
export type {
  Context,
  ContextListResponse,
  ContextStats,
  StoreTurns,
  StoreTurnsUpdate,
};

// ---------------------------------------------------------------------------
// Tags (#614 / #618): GET /contexts/{id}/tags drives the tag cloud + autocomplete
// ---------------------------------------------------------------------------

export type TagSortMode = "count" | "recent" | "alpha";

export interface ContextTagItem {
  tag: string;
  count: number;
  /** ISO-8601 UTC; present on list_tags (#614). */
  last_used_at?: string | null;
  sample_summary?: string | null;
}

export interface ContextTagsResponse {
  context_id: string;
  /** Context name (#1669); optional so older servers still type-check. */
  context_name?: string | null;
  tags: ContextTagItem[];
  total: number;
}

export interface GetContextTagsParams {
  prefix?: string;
  limit?: number;
  minCount?: number;
  sort?: TagSortMode;
  /** #618: facet the tags to memories whose summary matches this substring. */
  q?: string;
  /**
   * #830: multi-tag AND drill-down. Facets the cloud to tags that co-occur on
   * memories carrying ALL of these tags; the with_tags values are excluded
   * from the result. Sent as repeated `?with_tags=a&with_tags=b`.
   */
  withTags?: string[];
}

/**
 * List a context's tags with counts (#614). Powers the TagCloud (sort=count)
 * and TagAutocomplete (prefix + sort=count) on the context detail page (#618).
 */
export async function getContextTags(
  contextId: string,
  params: GetContextTagsParams = {},
): Promise<ContextTagsResponse> {
  const sp = new URLSearchParams();
  if (params.prefix) {
    const trimmed = params.prefix.trim();
    if (trimmed) sp.set("prefix", trimmed);
  }
  if (params.limit != null) sp.set("limit", String(params.limit));
  if (params.minCount != null) sp.set("min_count", String(params.minCount));
  if (params.sort) sp.set("sort", params.sort);
  if (params.q) {
    const trimmed = params.q.trim();
    if (trimmed) sp.set("q", trimmed);
  }
  for (const tag of params.withTags ?? []) {
    const trimmed = tag.trim();
    if (trimmed) sp.append("with_tags", trimmed);
  }
  const qs = sp.toString();
  return apiClient.get<ContextTagsResponse>(
    `/api/v1/contexts/${contextId}/tags${qs ? `?${qs}` : ""}`,
  );
}

/**
 * Get all contexts for the current user
 */
export async function getContexts(): Promise<ContextListResponse> {
  return apiClient.get<ContextListResponse>("/api/v1/contexts");
}

// Issue #246: getCurrentContext() removed (context always explicit from URL)

/**
 * Get a specific context by ID
 */
export async function getContext(contextId: string): Promise<Context> {
  return apiClient.get<Context>(`/api/v1/contexts/${contextId}`);
}

/**
 * Get context statistics
 */
export async function getContextStats(
  contextId: string,
): Promise<ContextStats> {
  return apiClient.get<ContextStats>(`/api/v1/contexts/${contextId}/stats`);
}

/**
 * #3022: how many of the caller's own memories in a context were never
 * delivered (older than `older_than_days`, content never returned by a search
 * or read, no earlier use). Session only; computed per request.
 */
export interface NeverDeliveredCount {
  count: number;
  older_than_days: number;
  /** Tags that keep a memory out of the count (exact match), sorted. */
  exempt_tags: string[];
}

export async function getNeverDeliveredCount(contextId: string): Promise<NeverDeliveredCount> {
  return apiClient.get<NeverDeliveredCount>(
    `/api/v1/contexts/${contextId}/never-delivered-count`,
  );
}

/**
 * Create a new context
 */
export async function createContext(
  data: CreateContextRequest,
): Promise<Context> {
  return apiClient.post<Context>("/api/v1/contexts", data);
}

/**
 * Update a context
 */
export async function updateContext(
  contextId: string,
  data: UpdateContextRequest,
): Promise<Context> {
  return apiClient.put<Context>(`/api/v1/contexts/${contextId}`, data);
}

// Issue #246: switchContext() removed (use URL navigation: router.push(`/memories?context=${contextId}`))

/**
 * Export a context as portable JSON (#950): its metadata, search config and
 * every memory the caller can see. Stays available while the workspace is
 * over its Free capacity (#1941), so the owner can keep a copy before deleting.
 */
export async function exportContext(contextId: string): Promise<unknown> {
  return apiClient.get<unknown>(`/api/v1/contexts/${contextId}/export`);
}

/**
 * Delete a context
 */
export async function deleteContext(contextId: string): Promise<void> {
  await apiClient.delete<void>(`/api/v1/contexts/${contextId}`);
}

// ============================================================================
// Context Search Config APIs (Issue #130)
// ============================================================================

export interface ContextSearchConfig {
  context_id: string;
  semantic_weight: number;
  bm25_weight: number;
  fetch_factor: number;
  use_rerank: boolean;
  reranker_provider: "voyage" | "cohere" | "self_hosted";
  reranker_model: string;
  // #3393: server-computed; null also when the server could not read them.
  // Optional — a backend predating them omits both.
  /** The provider that recalls of this context which rerank send to now. */
  external_reranker_provider?: RerankerKeyProvider | null;
  /** Provider of the stored key this context can use, reranking or not. */
  reranker_key_provider?: RerankerKeyProvider | null;
  embedding_model?: string;
  embedding_dimensions?: number;
  // #2015 / #2091: content chunk vectors. Optional throughout — a backend
  // predating them omits every field, and the settings card is then hidden.
  // The card also needs `content_chunks_can_change`, which a backend between
  // #2042 and #2091 does not send (#2119).
  // `content_chunks_enabled` is the STORED flag: never write
  // `content_chunks_effective` back into it (that would turn the flag off and
  // remove the chunk vectors).
  content_chunks_enabled?: boolean;
  /** The caller may change the flag: always to turn it off (owner rule
   * permitting); to turn it on only when the store, plan and cap allow. */
  content_chunks_can_change?: boolean;
  /** False on the LanceDB vector store, which keeps no chunk vectors. */
  content_chunks_supported?: boolean;
  /** Where memory content goes when chunks are on; null when unknown. */
  embedding_provider?: string | null;
  /** Memories still queued for chunk re-embedding; 0 while the flag is off. */
  content_chunks_backfill_pending?: number;
  // #2103 / #2080: whether the stored flag is acted on, and why not.
  content_chunks_effective?: boolean;
  /** The plan's cap on contexts with chunks; null where the deployment does
   * not gate content chunks by plan. */
  content_chunks_limit?: number | null;
  /** Workspace contexts with the flag stored on (this one included). */
  content_chunks_in_use?: number;
  content_chunks_disabled_reason?: ContentChunksDisabledReason | null;
  // #2980: the context's hybrid fusion. Optional — a backend predating it
  // omits both, and the control is then hidden (nothing is sent).
  /** The STORED choice: auto, rrf or weighted. */
  fusion?: ContextFusion;
  /** The fusion a hybrid search of this context uses now (auto resolved). */
  fusion_effective?: EffectiveFusion;
  // #3014: the user facts lane switch. Optional — a backend predating it
  // omits it, and the switch is then hidden (nothing is sent).
  user_facts_lane?: boolean;
  // #3076: whether the deployment runs the user-fact mark for this context's
  // workspace — "plan": gated by plan and the plan lacks it (the lane returns
  // fact memories only, no text goes to the judge model); null when the
  // server could not tell. Optional — a backend predating it omits it.
  user_fact_mark_state?: UserFactMarkState | null;
  // #3095: the context's stored user-fact mark setting. Optional — a backend
  // predating it omits it, and the checkbox is then not shown.
  user_fact_mark?: ContextUserFactMark;
  // #3245: the caps of the user facts lane. Optional — a backend predating
  // them omits both, and the inputs are then hidden (nothing is sent).
  /** Rows per recall, 1-20; null is the default (two). */
  user_facts_lane_rows?: number | null;
  /** Characters of memory text per recall, 500-20000; null is no cap. */
  user_facts_lane_chars?: number | null;
  /** #3245: whether a PUT changing the two caps or the Sleep job switches
   * would be accepted for the caller (the context owner or a workspace
   * owner/admin, with the person's own credential). False: leave them out
   * of the PUT, which would refuse the whole save. A backend predating it
   * omits it: they are offered as before. */
  lane_settings_can_change?: boolean;
  // #3245: the experimental Sleep job switches, as STORED. Optional — a
  // backend predating them omits them, and the card is then hidden.
  sleep_lane_picker?: boolean;
  sleep_lane_questions?: boolean;
  /** `qa` may be read but is never written over REST. */
  sleep_topic_bundles?: SleepTopicBundles;
  /** Why each job switch does or does not take effect. A switch stored off
   * always reads `off`; null when the server could not tell. */
  sleep_jobs_state?: Partial<Record<SleepJobField, SleepJobState>> | null;
  created_at: string;
  updated_at: string;
}

/** #3245: the experimental Sleep job switches of a context. */
export type SleepJobField =
  "sleep_lane_picker" | "sleep_lane_questions" | "sleep_topic_bundles";

/** #3245: whether a job switch takes effect, and why not. `lane_off`,
 * `not_private` and `not_writable` apply to the two lane jobs only. */
export type SleepJobState =
  | "off"
  | "deployment_off"
  | "sleep_off"
  | "lane_off"
  | "not_private"
  | "not_writable"
  | "on";

/** #3245: the topic bundle job's setting (`qa` is read-only over REST). */
export type SleepTopicBundles = "off" | "timeline" | "qa";

/** Why the content chunk toggle cannot be turned on, or the chunks are inactive. */
export type ContentChunksDisabledReason =
  "permission" | "unsupported" | "plan" | "cap";

/** #3076: whether the deployment runs the user-fact mark for a context's
 * workspace (off / on / plan). #3095: `context_off` — the mark is available
 * and this context's setting is off. */
export type UserFactMarkState = "off" | "on" | "plan" | "context_off";

/** #3095: a context's user-fact mark setting. */
export type ContextUserFactMark = "auto" | "off";

/** #2980: a context's fusion setting. */
export type ContextFusion = "auto" | "rrf" | "weighted";

/** #2980: the fusion a hybrid search uses (keyword_floor only via auto). */
export type EffectiveFusion = "weighted" | "rrf" | "keyword_floor";

export interface ContextSearchConfigUpdate {
  semantic_weight: number;
  bm25_weight: number;
  fetch_factor: number;
  use_rerank: boolean;
  reranker_provider: "voyage" | "cohere" | "self_hosted";
  reranker_model: string;
  /** #2015: sent only when the user changed it (optional on the server). */
  content_chunks_enabled?: boolean;
  /** #2980: sent only when the server reports it (optional on the server). */
  fusion?: ContextFusion;
  /** #3014: sent only when the user changed it (optional on the server). */
  user_facts_lane?: boolean;
  /** #3095: sent only when the user changed it (optional on the server). */
  user_fact_mark?: ContextUserFactMark;
  /** #3245: sent only when changed; an explicit null clears the cap. */
  user_facts_lane_rows?: number | null;
  /** #3245: sent only when changed; an explicit null clears the cap. */
  user_facts_lane_chars?: number | null;
  /** #3245: the experimental Sleep jobs, sent only when changed. */
  sleep_lane_picker?: boolean;
  sleep_lane_questions?: boolean;
  /** #3245: `qa` is refused on write. */
  sleep_topic_bundles?: Exclude<SleepTopicBundles, "qa">;
}

/**
 * Get context search configuration
 */
export async function getContextSearchConfig(
  contextId: string,
): Promise<ContextSearchConfig> {
  return apiClient.get<ContextSearchConfig>(
    `/api/v1/contexts/${contextId}/search-config`,
  );
}

/**
 * Update context search configuration
 */
export async function updateContextSearchConfig(
  contextId: string,
  data: ContextSearchConfigUpdate,
): Promise<ContextSearchConfig> {
  return apiClient.put<ContextSearchConfig>(
    `/api/v1/contexts/${contextId}/search-config`,
    data,
  );
}

/**
 * Reset context search configuration to defaults
 */
export async function resetContextSearchConfig(
  contextId: string,
): Promise<ContextSearchConfig> {
  return apiClient.post<ContextSearchConfig>(
    `/api/v1/contexts/${contextId}/search-config/reset`,
  );
}

/**
 * #3091: the context's `store_turns` setting, its retention period, the count
 * of stored turns and the notice (read access to the context).
 */
export async function getStoreTurns(contextId: string): Promise<StoreTurns> {
  return apiClient.get<StoreTurns>(`/api/v1/contexts/${contextId}/store-turns`);
}

/**
 * #3091: turn `store_turns` on (with the notice version as `ack`) or off, or
 * set the retention period. Turning it on without a matching `ack` answers
 * 409 `store_turns_notice_required` with the current notice.
 */
export async function updateStoreTurns(
  contextId: string,
  body: StoreTurnsUpdate,
): Promise<StoreTurns> {
  return apiClient.put<StoreTurns>(
    `/api/v1/contexts/${contextId}/store-turns`,
    body,
  );
}

// ============================================================================
// Context Members Management (Issue #165)
// ============================================================================

export interface ContextMember {
  user_id: string;
  user_name: string | null;
  user_email: string | null;
  // Cross-axis union: workspace-role-derived rows carry WorkspaceRole (owners/admins and viewers),
  // while explicit ContextMember rows carry ContextRole.
  role: WorkspaceRole | ContextRole;
  added_at: string | null; // null only for workspace owner/admin rows (viewer rows use joined_at)
  is_workspace_admin: boolean; // true if access is via workspace role
  /** #2327: the add also put the context on the member's context access list. */
  access_list_extended?: boolean;
}

export interface AddContextMemberRequest {
  user_id: string;
  role: ContextRole;
  /**
   * #2327: when the member's context access list does not include the
   * context, add it to that list in the same step. Without it such an add is
   * refused with 409 `details.reason` = `context_not_in_access_list`.
   */
  extend_access_list?: boolean;
}

export interface UpdateContextMemberRoleRequest {
  role: ContextRole;
}

/**
 * List all members of a context
 */
export async function listContextMembers(
  contextId: string,
): Promise<ContextMember[]> {
  return apiClient.get<ContextMember[]>(
    `/api/v1/contexts/${contextId}/members`,
  );
}

/**
 * Add a member to a context
 */
export async function addContextMember(
  contextId: string,
  data: AddContextMemberRequest,
): Promise<ContextMember> {
  return apiClient.post<ContextMember>(
    `/api/v1/contexts/${contextId}/members`,
    data,
  );
}

/**
 * Update a context member's role
 */
export async function updateContextMemberRole(
  contextId: string,
  userId: string,
  data: UpdateContextMemberRoleRequest,
): Promise<ContextMember> {
  return apiClient.put<ContextMember>(
    `/api/v1/contexts/${contextId}/members/${userId}`,
    data,
  );
}

/**
 * Remove a member from a context
 */
export async function removeContextMember(
  contextId: string,
  userId: string,
): Promise<void> {
  return apiClient.delete<void>(
    `/api/v1/contexts/${contextId}/members/${userId}`,
  );
}

// ============================================================================
// Embedding Models (Issue #49)
// ============================================================================

export interface EmbeddingModel {
  name: string;
  dimensions: number;
  provider: string;
  available: boolean;
}

export interface EmbeddingModelsResponse {
  models: EmbeddingModel[];
  default_model: string;
}

/**
 * Get available embedding models with availability status
 */
export async function getEmbeddingModels(): Promise<EmbeddingModelsResponse> {
  return apiClient.get<EmbeddingModelsResponse>(
    "/api/v1/system/embedding/models",
  );
}
