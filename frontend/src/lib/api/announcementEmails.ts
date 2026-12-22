/**
 * Announcement-email consent (#2761).
 *
 *   GET  /api/v1/me/announcement-emails            (session only)
 *   PUT  /api/v1/me/announcement-emails            (session only)
 *        { announcement_emails, wording_version } → 409 when turning it on is
 *        not offered or the wording changed, 429 when changed too often
 *   POST /api/v1/me/announcement-emails/prompt     (session only, #3264)
 *        { answer: "yes" | "no" | "dismissed", wording_version } → how the
 *        one-time prompt was closed; "dismissed" records no answer. A "yes"
 *        is refused with 409 ANNOUNCE-001 when not offered and 409
 *        ANNOUNCE-002 when the wording changed
 *   POST /api/v1/announcement-emails/unsubscribe   { token } (no auth)
 *        → always { status: "accepted" }; 429 after many invalid tokens
 */

import { apiClient } from "./base";

export interface AnnouncementEmailsSetting {
  /** Whether the deployment offers announcement emails. */
  offered: boolean;
  /** The current answer (false when never answered). */
  announcement_emails: boolean;
  answered: boolean;
  source: "signup" | "settings" | "unsubscribe_link" | "prompt" | null;
  recorded_at: string | null;
  /** The wording version to send back when turning it on (null when not offered). */
  wording_version: string | null;
}

export interface AnnouncementEmailsUpdate extends AnnouncementEmailsSetting {
  recorded: boolean;
}

const SETTING_PATH = "/api/v1/me/announcement-emails";

export function getAnnouncementEmails(): Promise<AnnouncementEmailsSetting> {
  return apiClient.get<AnnouncementEmailsSetting>(SETTING_PATH);
}

export function setAnnouncementEmails(
  value: boolean,
  wordingVersion: string | null,
): Promise<AnnouncementEmailsUpdate> {
  return apiClient.put<AnnouncementEmailsUpdate>(SETTING_PATH, {
    announcement_emails: value,
    wording_version: value ? wordingVersion : null,
  });
}

/** How the one-time prompt was closed (#3264). */
export type AnnouncementPromptAnswer = "yes" | "no" | "dismissed";

export interface AnnouncementPromptResult {
  /** Whether an answer was written (false for "dismissed" and an unchanged answer). */
  recorded: boolean;
  announcement_emails: boolean;
  answered: boolean;
  source: AnnouncementEmailsSetting["source"];
  recorded_at: string | null;
}

/**
 * Record how the one-time prompt was closed. `wordingVersion` is the
 * `announcement_prompt_version` from `/auth/me`; a dismissal sends none.
 */
export function closeAnnouncementPrompt(
  answer: AnnouncementPromptAnswer,
  wordingVersion: string | null,
): Promise<AnnouncementPromptResult> {
  return apiClient.post<AnnouncementPromptResult>(`${SETTING_PATH}/prompt`, {
    answer,
    wording_version: answer === "dismissed" ? null : wordingVersion,
  });
}

export function unsubscribeAnnouncementEmails(
  token: string,
): Promise<{ status: "accepted" }> {
  return apiClient.post<{ status: "accepted" }>(
    "/api/v1/announcement-emails/unsubscribe",
    { token },
  );
}
