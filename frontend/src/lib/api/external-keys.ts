import { apiClient } from "./base";
import type { ExternalKeyKind } from "@/lib/rerankerKeys";

export interface ExternalAPIKey {
  key_name: string;
  provider: string;
  masked_value: string;
  enabled: boolean; // Issue #105
  // Issue #1613: the server's verdict that the key can be neither deleted nor
  // disabled right now. Optional so a backend older than the UI reads as
  // "not protected" — the server still refuses, and the dialog shows why.
  is_protected?: boolean;
  created_at: string;
  updated_at: string;
  updated_by: string | null;
}

export interface CreateExternalAPIKeyRequest {
  key_name: string;
  provider: string;
  value: string;
  enabled?: boolean; // Issue #105, defaults to true
  /** #3393: required for a voyage / cohere key (`RERANKER_NOTICE_VERSIONS`). */
  acknowledged_notice_version?: string;
}

export interface UpdateExternalAPIKeyRequest {
  value: string;
  acknowledged_notice_version?: string; // #3393
}

export interface ToggleExternalAPIKeyRequest {
  enabled: boolean;
  acknowledged_notice_version?: string; // #3393, only to enable
}

export interface ExternalKeyListResponse {
  keys: ExternalAPIKey[];
  total: number;
  /** #3393: the kinds that can be stored now. An older backend omits it. */
  accepted_key_kinds?: ExternalKeyKind[];
}

/** The stored keys with what the deployment accepts now (#3393). */
export async function getExternalKeyList(): Promise<ExternalKeyListResponse> {
  return apiClient.get<ExternalKeyListResponse>("/api/v1/external-keys");
}

/**
 * List all external API keys, optionally filtered by provider
 */
export async function listExternalAPIKeys(
  provider?: string,
): Promise<ExternalAPIKey[]> {
  const params = provider ? `?provider=${provider}` : "";
  const response = await apiClient.get<ExternalKeyListResponse>(
    `/api/v1/external-keys${params}`,
  );
  return response.keys;
}

/**
 * Create a new external API key
 */
export async function createExternalAPIKey(
  data: CreateExternalAPIKeyRequest,
): Promise<ExternalAPIKey> {
  return apiClient.post<ExternalAPIKey>("/api/v1/external-keys", data);
}

/**
 * Update an existing external API key
 */
export async function updateExternalAPIKey(
  keyName: string,
  value: string,
  acknowledgedNoticeVersion?: string,
): Promise<ExternalAPIKey> {
  const body: UpdateExternalAPIKeyRequest = {
    value,
    acknowledged_notice_version: acknowledgedNoticeVersion,
  };
  return apiClient.put<ExternalAPIKey>(
    `/api/v1/external-keys/${keyName}`,
    body,
  );
}

/**
 * Toggle enabled/disabled state (Issue #105)
 */
export async function toggleExternalAPIKey(
  keyName: string,
  enabled: boolean,
  acknowledgedNoticeVersion?: string,
): Promise<ExternalAPIKey> {
  const body: ToggleExternalAPIKeyRequest = {
    enabled,
    acknowledged_notice_version: acknowledgedNoticeVersion,
  };
  return apiClient.patch<ExternalAPIKey>(
    `/api/v1/external-keys/${keyName}/toggle`,
    body,
  );
}

/**
 * Delete an external API key
 */
export async function deleteExternalAPIKey(keyName: string): Promise<void> {
  await apiClient.delete(`/api/v1/external-keys/${keyName}`);
}
