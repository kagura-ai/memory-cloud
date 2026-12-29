/**
 * OAuth grant types (#2129).
 *
 * One OAuth app (client) the signed-in user has authorized, from
 * `GET /api/v1/me/oauth/grants`.
 */

// `active`: a token still works. `reconnect_required`: the tokens have
// expired. `settings_only`: no token, only a saved setting (#3364).
export type OAuthGrantState =
  "active" | "reconnect_required" | "settings_only";

export interface OAuthGrant {
  client_id: string;
  client_name: string;
  state: OAuthGrantState;
  // Of the usable tokens: empty unless the state is `active`.
  scopes: string[];
  // The grant's MCP default context; the name is null when none is set or
  // the user can no longer read the context.
  default_context_id: string | null;
  default_context_name: string | null;
  // When the newest token was issued, not when the app last made a request;
  // null for `settings_only`.
  last_issued_at: string | null;
}
