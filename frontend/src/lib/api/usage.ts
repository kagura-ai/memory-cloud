/**
 * Usage API Client
 *
 * Issue #48: Usage statistics API types
 */

export interface PlanLimits {
  plan_name: string;
  memory_limit: number;
  // Issue #147: Combined daily/weekly sums (MCP + REST + Public).
  daily_total_limit: number;
  weekly_total_limit: number;
  // Issue #147: Per-type limits (aligned with internal naming convention).
  mcp_calls_per_day: number;
  mcp_calls_per_week: number;
  rest_calls_per_day: number;
  rest_calls_per_week: number;
  public_calls_per_day: number;
  public_calls_per_week: number;
  // Issue #1549: memories that may be created per UTC day. Optional so a
  // frontend deployed ahead of the backend still parses the payload.
  memories_per_day?: number;
}

/**
 * Sleep-enabled contexts quota usage (Issue #560).
 *
 * This is the dashboard READ shape — `used` / `limit` / `remaining` for
 * showing "X / Y" in the UI. The 429 quota-exceeded body raised by
 * `_assert_sleep_quota_or_raise` uses a parallel-but-distinct shape
 * (`current` / `requested` / `limit` / `addon_bonus`) optimized for the
 * action-rejection case ("you tried to enable one more, here's the new total").
 * Both surfaces share `limit` and `addon_bonus`; the read surface adds
 * `remaining` (= max(0, limit - used)) for direct display, and the error
 * surface adds `requested` (= current + 1) for "how many would there be."
 */
export interface SleepContextsUsage {
  used: number;
  limit: number;
  addon_bonus: number;
  remaining: number;
}

/**
 * Owned-workspace cap usage (Issue #661 / #675).
 *
 * User-level: counts the caller's owned (`deleted_at IS NULL`) workspaces
 * against the effective cap `1 + users.workspace_slot_bonus`. Populated
 * unconditionally — unlike `analysis` / `sleep_contexts`, this does not
 * depend on the caller's current workspace selection.
 */
export interface WorkspacesUsage {
  used: number;
  limit: number;
  remaining: number;
}

export interface CurrentUsage {
  memory_count: number;
  api_calls_today: number;
  api_calls_this_week: number;
  mcp_calls_today: number; // Issue #238: MCP quota separation
  mcp_calls_this_week: number;
  rest_calls_today: number; // Issue #238: REST quota separation
  rest_calls_this_week: number;
  public_calls_today: number; // Issue #238: Public quota separation
  public_calls_this_week: number;
  memories_created_today?: number; // Issue #1549 (optional: additive field)
  sleep_contexts: SleepContextsUsage | null; // Issue #560
  // Issue #661 — always populated (user-level cap), unlike sleep_contexts
  // which is workspace-scoped. See backend WorkspacesUsage docstring.
  workspaces: WorkspacesUsage;
}

export interface UsageStatus {
  current: number;
  limit: number;
  percentage: number;
  is_warning: boolean;
  is_critical: boolean;
  is_exceeded: boolean;
}

/**
 * #1941: a Free workspace over its plan capacity. While present, search and
 * saving are refused (`CAPACITY-001`); listing, deleting and export work.
 * `over_*` is 0 on an axis that is within its limit.
 */
export interface CapacityLock {
  memory_count: number;
  memory_limit: number;
  over_memories: number;
  used_bytes: number;
  storage_limit_bytes: number;
  over_bytes: number;
  cleanup_url: string;
  /** #1969: when the data is deleted if still over (ISO-8601 UTC) — null until the daily sweep stamped it. */
  purge_at?: string | null;
}

export interface QuotaUsage {
  id: string;
  used: number | null;
  limit: number | null;
  bonus: number;
  /** #3310: the part of `bonus` that referrals added. Absent on an older backend. */
  referral_bonus?: number;
  unit: "count" | "bytes" | "usd";
  scope: "workspace" | "account" | "api_key";
  period: "current" | "day" | "week" | "month" | "minute" | "hour";
  /** false: the plan serves existing objects up to the limit but cannot create new ones. */
  creation_included?: boolean;
}

/**
 * #3260: the daily creation limit resets usable in the workspace. They are
 * the workspace owner's: one count across every workspace the owner owns,
 * usable for a set number of days after the owner registered. Present in
 * `/workspace/usage/current` only while the owner is inside that window and
 * the workspace's plan is listed.
 */
export interface DailyLimitResets {
  /** Resets the workspace owner can still use (shared by their workspaces). */
  resets_left: number;
  /** Resets an account gets in total. */
  resets_total: number;
  /** Creations one reset adds to the current UTC day. */
  amount: number;
  /** The last second the resets can be used (UTC): 23:59:59 of the day the owner's window ends. */
  expires_at: string;
  /** Creations the resets used today in this workspace added to today's allowance. */
  extra_today: number;
  /** A reset is left and today's creations have reached today's allowance. */
  can_use: boolean;
}

/** #3260: the answer of `POST /workspaces/{id}/daily-limit-resets`. */
export interface DailyLimitResetResult {
  resets_left: number;
  resets_total: number;
  amount: number;
  expires_at: string;
  memories_per_day: number;
  memories_created_today: number;
}

export interface UsageCurrentResponse {
  /** #3260: the workspace the answer is for (the caller's current one). */
  workspace_id?: string | null;
  quota_usage?: QuotaUsage[];
  plan: PlanLimits;
  usage: CurrentUsage;
  memory_usage: UsageStatus;
  daily_api_usage: UsageStatus;
  weekly_api_usage: UsageStatus;
  memories_today_usage?: UsageStatus | null; // Issue #1549 (optional: additive field)
  capacity_lock?: CapacityLock | null; // Issue #1941 (optional: additive field)
  daily_limit_resets?: DailyLimitResets; // #3260: absent unless the workspace has resets
}

export interface DailyUsage {
  date: string;
  count: number;
}

export interface UsageHistoryResponse {
  daily_stats: DailyUsage[];
  total_requests: number;
  period_start: string;
  period_end: string;
}

export interface EndpointUsage {
  endpoint: string;
  count: number;
  percentage: number;
}

export interface UsageBreakdownResponse {
  by_endpoint: EndpointUsage[];
  total_requests: number;
  period_days: number;
}
