/**
 * Context types for multi-collection support.
 *
 * Issue #82: Context-based Multi-Collection Support
 */

import type { RerankerKeyProvider } from "@/lib/rerankerKeys";

export type SleepMode = "full" | "edges_only" | "skip";

export interface Context {
  id: string;
  workspace_id?: string | null;
  name: string;
  display_name: string | null;
  description: string | null;
  summary: string | null;
  usage_guide: string | null;
  collection_name: string;
  is_default: boolean;
  // Issue #246: is_current removed (context always explicit from URL)
  is_private: boolean; // Issue #165: Privacy control (shared/private)
  is_public: boolean; // Issue #238: Public context flag (external access)
  is_locked: boolean; // Issue #85: Lock flag (prevent deletion)
  feed_management_mode?: "feed" | "stopping" | "manual" | null;
  public_mcp_endpoint_live?: boolean; // #2995: backs a live public MCP endpoint (display only)
  writes_paused?: boolean; // #1943: no writable slot on the plan (reads keep working)
  sleep_mode: SleepMode;
  resource_id: string | null; // Issue #238: Resource-backed context
  created_by: string | null; // Issue #165: Creator user_id
  created_by_name: string | null; // Creator name
  created_at: string;
  updated_at: string | null;
  // Issue #217: Search config summary
  use_rerank: boolean | null;
  reranker_provider: string | null; // 'voyage' | 'cohere' | 'self_hosted'
  // #3393: the external reranker recalls send to now (GET of one context only)
  external_reranker_provider?: RerankerKeyProvider | null;
  // Embedding model info (Issue #49)
  embedding_model: string | null;
  embedding_dimensions: number | null;
  // Context members count
  member_count: number | null;
  // Issue #187: Memory stats for contexts table
  memory_count: number;
  last_activity_at: string | null;
  // #3091: the context stores conversation turns (optional: an older backend omits it)
  store_turns?: boolean;
}

/** #3091: why `send` is false on a context's `store_turns` setting. */
export type StoreTurnsReason = "off" | "deployment" | "plan";

/**
 * #3091: why the caller cannot turn `store_turns` on now (first failing check).
 * #3104: `web_session` — the caller may, but only from a web session (an API
 * key or an OAuth access token cannot turn it on).
 */
export type StoreTurnsDisabledReason =
  | "permission"
  | "deployment"
  | "not_private"
  | "share_key"
  | "plan"
  | "mark_off"
  | "web_session";

/** #3091: `GET` / `PUT /api/v1/contexts/{id}/store-turns` (`StoreTurnsResponse`). */
export interface StoreTurns {
  enabled: boolean;
  send: boolean;
  reason: StoreTurnsReason | null;
  type: string;
  retention_days: number;
  turn_retention_days: number | null;
  retention_default_days: number;
  tombstone_grace_days: number;
  changed_at: string | null;
  changed_by: string | null;
  turn_count: number;
  /** #3098: live stored turns the user-fact mark has not judged yet. */
  unjudged_count: number;
  /** #3098: days past the period an unjudged turn may be kept (0 = no hold). */
  unjudged_hold_days: number;
  can_change: boolean;
  disabled_reason: StoreTurnsDisabledReason | null;
  /**
   * #3104: whether the caller can turn it off (the person whose private
   * context it is, whatever their workspace role). Optional: an older
   * backend omits it.
   */
  can_turn_off?: boolean;
  notice: string;
  notice_version: string;
  also_changed: string[];
}

/**
 * #3091: the `PUT` body. At least one of `enabled` / `turn_retention_days`;
 * `ack` is the notice version shown (required to turn it on);
 * `turn_retention_days: null` resets the period to the deployment default.
 */
export interface StoreTurnsUpdate {
  enabled?: boolean;
  ack?: string;
  turn_retention_days?: number | null;
}

export interface ContextListResponse {
  contexts: Context[];
  // Issue #246: current_context_id removed
  total: number;
}

export interface ContextStats {
  context_id: string;
  context_name: string;
  collection_name: string;
  points_count: number;
  vectors_count: number;
  status: string;
}

export interface CreateContextRequest {
  expected_workspace_id?: string;
  name: string;
  display_name?: string;
  description?: string;
  summary?: string;
  usage_guide?: string;
  embedding_model?: string; // Issue #49: Embedding model selection
  is_private?: boolean; // Issue #165: Privacy control (default: true)
}

export interface UpdateContextRequest {
  display_name?: string;
  description?: string;
  summary?: string;
  usage_guide?: string;
  is_private?: boolean; // Issue #165: Privacy control (shared/private)
  is_public?: boolean; // Issue #238: Public context flag (external access)
  resource_id?: string; // Issue #238: Resource ID (auto-generated: prefix_contextId)
  is_locked?: boolean; // Issue #85: Lock flag (prevent deletion)
  sleep_mode?: SleepMode;
}
