/**
 * Service notices in AI tools (#2762): the person's own opt-in.
 *
 *   GET  /api/v1/me/mcp-notices   (session only)
 *   PUT  /api/v1/me/mcp-notices   (session only)
 *        { mcp_notices, wording_version } → 409 MCPNOTICE-005 when turning it
 *        on is not offered, 409 MCPNOTICE-006 when the wording changed, 429
 *        when turned on too often. Turning it off always works (never counted
 *        or refused by the limit).
 *   POST /api/v1/me/mcp-notices/prompt   (session only, #3324)
 *        { answer: "yes" | "no" | "dismissed", wording_version } → how the
 *        one-time question was closed; "dismissed" records no answer. A "yes"
 *        is refused like the PUT that turns it on
 */

import { apiClient } from "./base";

/**
 * The version of the consent copy in THIS bundle (`profile.mcpNotices.*`).
 * Change it with the copy and `MCP_NOTICES_WORDING_VERSION` in the backend. A
 * "yes" names the copy the person saw, so it is never the version the API
 * reports: a tab opened before an upgrade shows the old copy (#3322).
 */
export const MCP_NOTICES_WORDING_VERSION = "2026-12-25";

export interface McpNoticesSetting {
  /** Whether the deployment offers notices in AI tools. */
  offered: boolean;
  /** The current answer (false when never answered, or for a "yes" to an earlier wording). */
  mcp_notices: boolean;
  answered: boolean;
  source: "settings" | "prompt" | null;
  recorded_at: string | null;
  /** The current wording version of the API (null when not offered). */
  wording_version: string | null;
}

export interface McpNoticesUpdate extends McpNoticesSetting {
  recorded: boolean;
}

const SETTING_PATH = "/api/v1/me/mcp-notices";

export function getMcpNotices(): Promise<McpNoticesSetting> {
  return apiClient.get<McpNoticesSetting>(SETTING_PATH);
}

export function setMcpNotices(value: boolean): Promise<McpNoticesUpdate> {
  return apiClient.put<McpNoticesUpdate>(SETTING_PATH, {
    mcp_notices: value,
    wording_version: value ? MCP_NOTICES_WORDING_VERSION : null,
  });
}

/** How the one-time question was closed (#3324). */
export type McpNoticePromptAnswer = "yes" | "no" | "dismissed";

export interface McpNoticePromptResult {
  /** Whether an answer was written (false for "dismissed" and an unchanged answer). */
  recorded: boolean;
  mcp_notices: boolean;
  answered: boolean;
  source: McpNoticesSetting["source"];
  recorded_at: string | null;
}

/**
 * Record how the one-time question was closed. Every answer names the version
 * of the copy in this bundle: an outdated page must not mark a later wording
 * as asked.
 */
export function closeMcpNoticePrompt(
  answer: McpNoticePromptAnswer,
): Promise<McpNoticePromptResult> {
  return apiClient.post<McpNoticePromptResult>(`${SETTING_PATH}/prompt`, {
    answer,
    wording_version: MCP_NOTICES_WORDING_VERSION,
  });
}
