/**
 * System Management API Client
 *
 * Issue #684 - System Backend Status and Vector Collections
 */

import { apiClient } from "./base";

// ============================================================================
// Types
// ============================================================================

export interface BackendInfo {
  type: string;
  url: string | null;
  connected: boolean;
  status: "ok" | "warning" | "error" | "info";
  message: string;
  stats: Record<string, any> | null;
}

export interface BackendStatusResponse {
  database: BackendInfo;
  vector_db: BackendInfo;
  cache: BackendInfo;
}

export interface VectorCollectionInfo {
  name: string;
  vector_count: number;
  embedding_dimension: number | null;
}

export interface VectorCollectionsResponse {
  backend: string;
  collections: VectorCollectionInfo[];
}

export interface HealthResponse {
  status: "healthy" | "unhealthy" | "degraded";
  version: string;
  uptime_seconds: number;
  timestamp: string;
}

// ============================================================================
// System APIs
// ============================================================================

/**
 * Get backend status (Database, Vector DB, Cache)
 */
export async function getBackendStatus(): Promise<BackendStatusResponse> {
  return await apiClient.get<BackendStatusResponse>("/system/backends");
}

/**
 * Get vector database collections
 */
export async function getVectorCollections(): Promise<VectorCollectionsResponse> {
  return await apiClient.get<VectorCollectionsResponse>(
    "/system/vector/collections",
  );
}

/**
 * Restart the application
 * Note: This endpoint is admin-only and requires application restart permissions
 */
export async function restartApplication(): Promise<void> {
  await apiClient.post("/system/restart");
}

/**
 * Poll health endpoint until application is back online
 * @param maxAttempts - Maximum number of polling attempts (default: 60)
 * @param intervalMs - Interval between attempts in milliseconds (default: 1000)
 * @returns true if application is healthy, false if max attempts reached
 */
export async function pollHealth(
  maxAttempts: number = 60,
  intervalMs: number = 1000,
): Promise<boolean> {
  for (let i = 0; i < maxAttempts; i++) {
    try {
      const health = await apiClient.get<HealthResponse>("/health");
      if (health.status === "healthy") {
        return true;
      }
    } catch (error) {
      // Ignore errors during polling (application may still be restarting)
    }

    // Wait before next attempt
    await new Promise((resolve) => setTimeout(resolve, intervalMs));
  }

  return false;
}

/**
 * Get application health status
 */
export async function getHealth(): Promise<HealthResponse> {
  return await apiClient.get<HealthResponse>("/health");
}

/**
 * #1572: the reranker values new contexts are created with (the deployment
 * default — `DEFAULT_USE_RERANK` / `DEFAULT_RERANKER_PROVIDER` /
 * `DEFAULT_RERANKER_MODEL`). Names only; never URLs or keys.
 */
export interface SearchDefaults {
  use_rerank: boolean;
  reranker_provider: string;
  reranker_model: string;
}

/**
 * Backend feature flags (e.g. `plan_page`, `neural_memory`, `reranking`). A
 * flag a backend does not send reads as off.
 */
export type SystemFeatures = Record<string, boolean> & {
  /**
   * #2767: this deployment serves the system-admin surface to signed-in
   * admins (`SYSTEM_ADMIN_MODE=session`). Absent ⇒ off (fail closed).
   */
  system_admin?: boolean;
  /** #1470: the referral program (`ENABLE_REFERRALS`). Absent ⇒ off. */
  referrals?: boolean;
  /** #1582: beta invite links. Absent on backends older than #1581 ⇒ off. */
  beta_invites?: boolean;
  /** #1734: email + password sign-up (`ENABLE_EMAIL_SIGNUP`). Absent ⇒ off. */
  email_signup?: boolean;
  /**
   * #1734: `ALLOW_REGISTRATION` — anyone may sign up while the signup gate is
   * off. Absent ⇒ off.
   */
  open_registration?: boolean;
  /**
   * #2786: an `email_in_use` sign-in may be connected to an account created
   * by email sign-up through an emailed link (the switch is on and mail can
   * really be sent). Per deployment, never per address. Absent ⇒ off.
   */
  provider_link_confirmation?: boolean;
  /**
   * #3162: REQUIRE_MFA_FOR_PASSWORD is admins or all (the exact value is not
   * published). Absent ⇒ off.
   */
  require_mfa_for_password?: boolean;
  /**
   * #3162: `PASSWORD_LOGIN_ENABLED`. Default ON: read it as
   * `password_login !== false`, so an absent flag (an older backend, or the
   * hook's failure fallback) keeps the password surfaces.
   */
  password_login?: boolean;
  /**
   * #2918: owned workspaces over the allowance are suspended, and the account
   * page Workspace management is served. Absent ⇒ off.
   */
  workspace_slots?: boolean;
  /**
   * #3147: the user-fact mark runs here (`USER_FACT_MARK_MODE=llm` on the
   * Qdrant store). Absent ⇒ off.
   */
  user_fact_mark?: boolean;
  /**
   * #3147: this deployment stores conversation turns (#3091: the switch, the
   * retention job and the mark). Absent ⇒ off.
   */
  store_turns?: boolean;
  /**
   * #3147: the vector store keeps content chunk vectors (Qdrant; not the
   * embedded LanceDB store). Absent ⇒ off.
   */
  content_chunks?: boolean;
  /**
   * #3245: this deployment runs the experimental Sleep jobs
   * (`SLEEP_EXPERIMENTAL_JOBS_ENABLED`). Absent ⇒ off.
   */
  sleep_experimental_jobs?: boolean;
  /**
   * #3393: the deployment's own (self-hosted) reranker has an endpoint. An
   * older backend omits it: unknown.
   */
  platform_reranker?: boolean;
  /**
   * #3393: a workspace owner can store a Voyage AI or Cohere key and recalls
   * use it. An older backend omits it: unknown.
   */
  reranker_keys?: boolean;
};

export interface SystemInfo {
  name: string;
  version: string;
  description: string;
  environment: string;
  features: SystemFeatures;
  /** Absent on backends older than #1572. */
  search_defaults?: SearchDefaults;
  /**
   * The current terms-of-service version (#1665), or null when the deployment
   * does not record acceptance (`TERMS_VERSION` empty). Absent on older
   * backends — treat absent like null.
   */
  terms_version?: string | null;
  /**
   * The announcement-email consent wording version (#2761), or null when the
   * deployment does not offer announcement emails
   * (`ANNOUNCEMENT_EMAILS_ENABLED` off). Absent on older backends — treat like
   * null. The sign-up pages show the opt-in checkbox only when it is set.
   */
  announcement_consent_version?: string | null;
  /**
   * The deployment's ChatGPT app listing URL (#2760), or null when
   * `CHATGPT_APP_URL` is empty. Absent on older backends — treat like null.
   */
  chatgpt_app_url?: string | null;
  /**
   * The deployment's connector listing in Claude's directory (#3256), or null
   * when `CLAUDE_DIRECTORY_URL` is empty. Absent on older backends — treat like
   * null. The Claude tab leads there only for an https value (`httpsHref`).
   */
  claude_directory_url?: string | null;
  /**
   * The deployment's own page on connecting AI clients (#3256), or null when
   * `CONNECT_HELP_URL` is empty. Absent on older backends — treat like null.
   * The guide links go there only for an https value, else to the docs.
   */
  connect_help_url?: string | null;
  /**
   * The deployment's own page about its referral program (#3310), or null when
   * `REFERRAL_HELP_URL` is empty. Absent on older backends — treat like null.
   * The referral dialog links there only for an https value (`httpsHref`).
   */
  referral_help_url?: string | null;
  /**
   * The address the plan page links back to after an arrival from the
   * application (#2950), or null when `KAGURA_PUBLIC_RETURN_URL` is empty.
   * Absent on older backends — treat like null. The link is shown only for an
   * https value (`httpsHref`); the address is never taken from anywhere else.
   */
  kagura_public_return_url?: string | null;
}

/**
 * Get system info — version + backend feature flags (Issue #1145).
 * Used to gate UI surfaces (e.g. the Plan page) behind a backend toggle.
 */
export async function getSystemInfo(): Promise<SystemInfo> {
  return await apiClient.get<SystemInfo>("/api/v1/system/info");
}

// ============================================================================
// Issue #31: New APIs for System Overview
// ============================================================================

export interface SystemOverview {
  database: {
    status: string;
    type: string;
    version: string;
    connections: {
      active: number;
      idle: number;
      max: number;
    };
    size: string;
    tables: number;
  };
  qdrant: {
    status: string;
    version: string;
    collections: number;
    vectors: number;
    memory_usage: string;
  };
  redis: {
    status: string;
    version: string;
    memory_usage: string;
    keys: number;
    uptime_seconds: number;
  };
  graph: {
    status: string;
    nodes: number;
    edges: number;
    memory_usage: string;
  };
  neural: {
    status: string;
    learning_rate: number;
    consolidation_enabled: boolean;
    last_consolidation: string;
    total_associations: number;
  };
  overall_health: string;
  uptime_seconds: number;
  version: string;
}

export interface MCPStatus {
  running: boolean;
  sessions: number;
  uptime_seconds: number;
  tools: Array<{
    name: string;
    description: string;
    usage_count: number;
  }>;
  version: string;
}

/**
 * Get comprehensive system overview (DB, VDB, Cache, Graph, Neural)
 * Issue #45 - Real API implementation
 */
export async function getSystemOverview(): Promise<SystemOverview> {
  return await apiClient.get<SystemOverview>("/api/v1/system/overview");
}

/**
 * Get MCP server status
 * Issue #45 - Real API implementation
 */
export async function getMCPStatus(): Promise<MCPStatus> {
  return await apiClient.get<MCPStatus>("/api/v1/mcp/status");
}
