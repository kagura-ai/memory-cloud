# API Reference

Kagura Memory Cloud provides both REST APIs and MCP (Model Context Protocol) tools for AI memory management.

## Overview

- **REST API Base URL**: `http://localhost:8080/api/v1`
- **MCP Server Endpoint**: `http://localhost:8080/mcp` (Streamable HTTP transport)
- **OpenAPI Specification**: `http://localhost:8080/openapi.json`

## Authentication

### Password sign-in with two-factor authentication

`GET /api/v1/auth/me` includes `user.mfa_enabled` and `user.mfa_recovery_codes_remaining`. An account with a password can manage its authenticator with a signed-in browser session.

| Endpoint | Request | Result |
|---|---|---|
| `POST /api/v1/auth/mfa/setup` | `current_password` | A base32 `secret` and `provisioning_uri` to display locally. Pending setup expires after five minutes and is bound to this session and credential state. |
| `POST /api/v1/auth/mfa/enable` | `code` from the new authenticator | Enables TOTP and returns eight single-use `recovery_codes`. Save them before closing the dialog. |
| `POST /api/v1/auth/mfa/recovery-codes/regenerate` | `current_password` and a fresh authenticator or unused recovery `code` | Replaces all old codes, signs out other browser sessions and returns eight new codes once. Also available to existing CLI admins with zero codes. |
| `POST /api/v1/auth/mfa/disable` | `current_password`, plus an authenticator or recovery `code` | HTTP 204. Invalidates the secret and every remaining recovery code. |

Enabling or disabling MFA signs out the account's other browser sessions and sends the owner a security notification. A password login that returns `mfa_required` also returns `mfa_session_token` and `mfa_methods`, the factors that finish the step: `totp`, and `passkey` when the account has a passkey (#3162). A client that does not read `mfa_methods` can treat it as `["totp"]`. With `totp`, the step finishes at `POST /api/v1/auth/mfa/verify`; its existing `totp_code` field accepts either the authenticator value or a recovery code. With `passkey`, it finishes in two requests:

| Endpoint | Request | Result |
|---|---|---|
| `POST /api/v1/auth/passkeys/mfa/options` | `mfa_session_token` | WebAuthn request options with user verification required and no credential list: the browser offers the passkeys it holds for this site, and one of another account is refused at verify. The pending step is not consumed. 401 when the step is unknown or expired, 409 when the account has no passkey, 429 when the sign-in budget is spent or after five requests for one step. |
| `POST /api/v1/auth/passkeys/mfa/verify?return_to=` | `mfa_session_token`, `challenge`, `credential` | `{"redirect_url": ...}` and the session cookie. 401 ends the pending step (sign in with the password again); 429 leaves it in place. |

A pending step completes once, by either factor. Failed attempts of both share the account's password sign-in budget. Recovery codes work at `POST /api/v1/auth/mfa/verify` only. OAuth sign-in continues to use the provider's authentication. A password reset retains MFA, removes the account's passkeys (#2660) and disconnects its Google / GitHub sign-ins (#2676), so an account with MFA still needs its authenticator or a recovery code afterwards. Disable MFA before removing the password. For lockouts, an operator can run `python -m src.cli.reset_password` with the login ID or user ID and choose “Disable MFA only”.

With `REQUIRE_MFA_FOR_PASSWORD` set to `admins` or `all` (#3162; [deployment](deployment.md#requiring-a-second-step-for-password-sign-in-issue-3162)), an account it covers must have TOTP or a passkey. A password login of such an account whose only factor is a passkey returns `mfa_methods: ["passkey"]` (`POST /api/v1/auth/mfa/verify` refuses that token). One without a factor gets its session, but until it sets one up the session reaches only `GET /auth/me`, `GET /auth/accounts`, `POST /auth/accounts/switch`, `POST /auth/mfa/setup`, `POST /auth/mfa/enable`, `GET /auth/passkeys`, `POST /auth/passkeys/register/options`, `POST /auth/passkeys/register/verify`, logout, and `DELETE /me/password` from a session not opened with the password alone; anything else answers `403 AUTH-311`. A session opened with the password alone on a covered account that has a factor answers `401 AUTH-313` (sign in again); a failed check answers `503 AUTH-304`. `GET /api/v1/auth/me` reports `user.mfa_enrolment_required` (held at the set-up routes), `user.mfa_enforced` (the account is covered) and `user.mfa_password_removal_allowed` (held, the session was not opened with the password alone, and a Google or GitHub sign-in is attached); all `false` while the setting is off. Setting up the account's first factor marks the session it was done in as having passed a second step. `POST /api/v1/auth/mfa/enable` counts its own attempts (five per account per five minutes), not the sign-in budget.

With `PASSWORD_LOGIN_ENABLED=false` (#3162; [deployment](deployment.md#turning-password-sign-in-off-issue-3162)), `POST /api/v1/auth/login`, `POST /api/v1/auth/mfa/verify`, `POST /api/v1/auth/passkeys/mfa/options`, `POST /api/v1/auth/passkeys/mfa/verify`, `POST /api/v1/auth/password/reset-request`, `/reset`, `/setup` and `POST /api/v1/me/password/setup-request` answer `403 AUTH-312` before anything is read; `GET /api/v1/auth/config` returns `password_login_enabled: false`; the email sign-up routes answer `404`; a session opened with a password answers `401 AUTH-313` (sign in with a passkey, Google or GitHub). Changing or removing a password from a session is unchanged.

While Turnstile is on (both keys set and `TURNSTILE_ENABLED` not `false`; #3243; [deployment](deployment.md#turnstile-on-the-sign-in-forms-issue-3243)), `POST /api/v1/auth/login`, `POST /api/v1/auth/password/reset-request` and `POST /api/v1/auth/signup/email/request` need a Turnstile token in the body field `turnstile_token`, issued for the action `login`, `password_reset` or `email_signup`; without one that siteverify accepts they answer `403 AUTH-314`, also when siteverify cannot be reached. `GET /api/v1/auth/config` returns the site key as `turnstile_site_key` (`null` while Turnstile is off, the default; the field is then ignored in the three bodies).

While `HOST_PROFILES` lists a host profile (#3388, #3389, #3390, #3391; [deployment](deployment.md#account-access-per-host-profile-issues-3388-3389-3390-3391)), a sign-in whose account may not use the profile of the request answers `403 AUTH-315` ("This sign-in is not available here.") once its credential was accepted: `POST /api/v1/auth/login`, `POST /api/v1/auth/mfa/verify`, the passkey sign-in and second step, `POST /api/v1/auth/link-confirm/complete` and `POST /api/v1/auth/signup/email/complete` (the last two answer their existing `503` when the refusal comes after the provider was connected or the account was created). An account that may start the profile by itself gets a confirmation step instead of the refusal at the first two ([Starting a host profile](#starting-a-host-profile)). On the default host profile `POST /api/v1/auth/accounts/switch` answers it for an account of the session that may not use the profile (another id is still `404`), and `POST /api/v1/invitations/accept` for an account that may not use the default profile. `POST /api/v1/auth/signup/email/request` carries no credential: on a host profile that does not offer sign-up it answers `403 AUTH-315` by the host's settings alone, whatever the address. A Google or GitHub callback redirects to `/login?error=profile_not_allowed` instead. A web session whose active account may not use the profile is answered as no session (`401`), except on `GET /api/v1/auth/accounts` and, on the default host profile, `POST /api/v1/auth/accounts/switch`, which are reached and answer as before; no request with such a session renews it, on these two routes either (a switch that succeeds writes the session with its full lifetime). On an additional host profile the routes under `/api/v1/auth/passkeys`, `GET /api/v1/auth/github/login`, `GET /api/v1/auth/github/callback`, "add another account" and, unless the profile has [a Google client of its own](deployment.md#the-google-sign-in-of-a-host-profile), `GET /api/v1/auth/google/login` and `GET /api/v1/auth/google/callback` answer `404 HTTP-404`, like every route the profile does not serve (next paragraph), the two provider starts of a signed-in session, `POST /api/v1/me/account/link-provider` and `POST /api/v1/me/refresh-oauth`, included, and `GET /api/v1/auth/config` returns `github_oauth_enabled` as `false` and `google_oauth_enabled` as `true` only with such a client. There the Google callback redirects to the sign-in page of the profile, also with `profile_start_required=1` (a start ticket was set, see [Starting a host profile](#starting-a-host-profile)) and `error=registration_disabled`. A profile is enabled only [outside production](deployment.md#trying-a-host-profile-outside-production-issue-3421); in every other deployment every account is admitted and none of these refusals is given. With `HOST_PROFILES` empty no request is answered differently and nothing more is read. With an entry listed, every sign-in and every request with a live web session (outside the public paths, such as `/health`) reads the account's rows in `account_host_profiles`; when that read fails the answer is `503 AUTH-304` (a Google or GitHub callback: `/login?error=oauth_failed`; the MCP endpoint does not accept the session cookie; the completion of an e-mail sign-up, and a link confirmation once the provider is connected: their existing `503`).

An additional host profile serves a closed list of routes ([deployment](deployment.md#additional-public-host-names-issue-3355), "Routes a host profile serves"; #3425); every other method and path answers `404 HTTP-404` there, with the body of an unknown path and before a credential or the body is read.

On an additional host profile (#3402; [deployment](deployment.md#account-access-per-host-profile-issues-3388-3389-3390-3391)) a web session is a credential on `GET /api/v1/auth/me`, `POST /api/v1/auth/logout`, `GET /api/v1/auth/accounts`, `POST /api/v1/me/terms-acceptance`, `GET` and `POST /api/v1/oauth/authorize`, the two routes under [Connections of a host profile](#connections-of-a-host-profile) and the eight reads under [Reading on a host profile](#reading-on-a-host-profile) only; the other routes it serves do not read the cookie. There `GET /api/v1/auth/me` returns an opaque account id as `user.id` (32 hexadecimal characters, the same for one account on one profile, never the account id), an empty `user.linked_user_ids`, the workspace of the profile as `user.current_workspace_id`, and `user.terms_acceptance_required` and `user.terms_version` for the profile's own terms document, which `POST /api/v1/me/terms-acceptance` records for; `GET /api/v1/auth/accounts` and a sign-out with `scope=current` return the same opaque id. An API key is answered `401` there by the routes that need a session, the MCP endpoint takes neither a web session nor an API key there, and an API key and an access token are refused by the reads, and the other routes that take one, `GET /api/v1/auth/providers` and the public search are not served there. On every profile `POST /api/v1/auth/logout` ends only a session of the host profile the request came in on. A profile is enabled only [outside production](deployment.md#trying-a-host-profile-outside-production-issue-3421); in every other deployment none of this is reached. With `HOST_PROFILES` empty nothing changes; with an entry listed, the callback of a provider link and `GET` and `POST /api/v1/me/account/identity-links` read the rows of the other account in `account_host_profiles`.

Successful recovery-code sign-ins consume one code, append a `recovery_code_used` audit entry and notify the account owner. A failed sign-in releases its reservation. If a worker stops mid-sign-in, the reservation expires after five minutes. Code regeneration also writes an audit entry and notifies the owner. Creating an admin with MFA or re-enabling MFA in the operator CLI displays a new recovery set after the change commits.

All API requests require authentication using one of the following methods:

### 1. API Key (Recommended for programmatic access)

```bash
curl -H "Authorization: Bearer kagura_xxxxxxxxxxxx" \
  http://localhost:8080/api/v1/memory/recall
```

API keys come in three scoping shapes:

| Scope | Created via | Access | Issue |
|---|---|---|---|
| Owner-scoped | `POST /api/v1/config/api-keys` | All of the owner's contexts (current workspace) | — |
| Workspace-scoped | `POST /api/v1/workspaces/{wsid}/members/{uid}/credentials/api-keys` | All contexts in one workspace the holder reaches. A key a workspace owner mints for another member (with an owner API key) reaches none of that member's private contexts and is listed with `issued_by_other: true` | #169 |
| Public-bound | Same as workspace-scoped, with `bound_context_id` in the body | One `is_public=true` context only — for attributed access to `/api/v1/public/{ctx}/*` (per-key rate limit, audit, independent revocation) | #626 |

Public-bound keys are immutable: to change which context a key attributes to, revoke the key and create a new one. They cannot also be workspace-scoped (DB CHECK constraint).

A workspace-scoped key (agent and connector keys included) authenticates only while its owner holds the workspace: the workspace is not deleted, and the owner is the workspace's owner or has a membership row in it (any role, with or without a plan seat). Otherwise it answers like an unknown key: `401` on REST, and MCP refuses the request at authentication ([#2928](https://github.com/kagura-ai/memory-cloud/issues/2928)). Minting one requires a membership row in the workspace of the path. A public-bound key follows the same rule for the workspace of its bound context: it is accepted only while that workspace is not deleted and the key's owner is its owner or has a membership row in it; otherwise the public routes answer like an unknown key (`401`). Removing a member deletes the member's public-bound keys of that workspace's contexts ([#3047](https://github.com/kagura-ai/memory-cloud/pull/3047)).

A connector key (a connector's write key: linked to its connector, or named `connector:…`) is accepted by no REST route: a route that authenticates an API key answers `403` `AUTH-204` "This credential is not accepted on this route", and a refused key is never tried as a browser session the request may also carry; the public context routes (`/api/v1/public/{context_id}/search`, `/info`) accept only public-bound keys and answer their own `403` `AUTH-101`. On MCP it calls the connector worker's tools only ([MCP tools › Connector keys](mcp-tools.md#connector-keys), [#2929](https://github.com/kagura-ai/memory-cloud/issues/2929)).

A workspace-scoped key you mint for yourself (session only) takes an optional `default_context_id` ([#2188](https://github.com/kagura-ai/memory-cloud/issues/2188)), the key's MCP default context with the same rules as the [config route](#patch-apiv1configapi-keyskey_id): a context you cannot read within the key's workspace is `404` `Context not found` and no key is created, and a public-bound key cannot carry one (`422`). An owner-provisioned key for another member cannot carry one either (`400`). The member key list and create responses carry `default_context_id`, `default_context_name` (`null` when none is set or when you, the viewer, cannot read the context) and `agent_id` (`null` unless the key is agent-bound). A default is changed later with `PATCH /api/v1/config/api-keys/{key_id}`.

### 2. OAuth2 Access Token

```bash
curl -H "Authorization: Bearer <access_token>" \
  http://localhost:8080/api/v1/memory/recall
```

### 3. Session Cookie (Web UI)

Session-based authentication for the web management interface.

The OAuth sign-in endpoints (`GET /api/v1/auth/{google,github}/login`) also take `locale` (`en` or `ja`, the sign-in page's language) and `timezone` (an IANA name such as `Asia/Tokyo`, the browser's time zone). Both are bound to the OAuth state like `accepted_terms`, and an account created by that sign-in starts with them instead of `en` / `UTC`. An existing account keeps its own settings, and an unsupported value is ignored. With `ANNOUNCEMENT_EMAILS_ENABLED` on they also take `announcement_emails` (`true` / `false`) and `announcement_consent_version`, the answer to the sign-up opt-in for announcement emails (Issue #2761) — see [Announcement-email consent](#announcement-email-consent).

Both modes of these endpoints (a `303` to the provider with `return_to`, JSON `{authorization_url, state}` without) set an HttpOnly sign-in cookie, and the sign-in finishes only in the browser that holds it: the provider callback answers `/login?error=oauth_other_browser&provider=<p>` otherwise and creates nothing. A client of the JSON mode must open `authorization_url` with the cookie jar that received the response's `Set-Cookie`. The `redirect_uri` parameter of the Google endpoint is ignored; the configured `GOOGLE_REDIRECT_URI` is always used (on an additional host profile the callback address of that profile). See [deployment](deployment.md#a-google-or-github-sign-in-finishes-in-the-browser-that-started-it-issue-2791).

---

### Passkeys

The prefix for these endpoints is `/api/v1/auth/passkeys`. Management uses a browser
session. A maximum of ten passkeys may be registered per account. Public key
credential IDs and WebAuthn binary fields travel in base64url form.

| Method and path | Request and result |
|---|---|
| `POST /register/options` | Submit a current password, a fresh passkey proof, or an empty object for recent session proof. Returns discoverable credential creation options. |
| `POST /register/verify` | Submit the options' `challenge` and the browser's `credential`. Returns 201 with the registered key's ID, label, and timestamps. |
| `POST /authenticate/options` | Anonymous. Returns assertion options and sets the browser ceremony cookie. |
| `POST /authenticate/verify` | Anonymous. Submit `challenge`, `credential`, and optional `accepted_terms`, with cookies included. Success sets the session cookie and returns `redirect_url`. The optional `return_to` query uses the ordinary sign-in redirect rules. Five assertions per account per five minutes, counted separately from the password sign-in budget; a completed sign-in clears the account's password sign-in failures as well. |
| `GET /` (prefix without trailing slash) | Lists the active account's IDs, labels and timestamps. `?include_limit=true` returns `{keys: [...], limit: N}` so clients can disable registration at the server's limit; the default remains an array. |
| `PATCH /{key_id}` | Supply `name` (1–100 characters). |
| `POST /proof/options` | Obtain assertion options for another registration, or use `?removing={key_id}` to prove a different key for removal. `?linking={provider}` proves a key for connecting a sign-in provider (`POST /api/v1/me/account/link-provider`). Submit the assertion as `assertion` alongside `challenge` on the management request. |
| `DELETE /{key_id}` | Submit `current_password` or the scoped assertion proof. Returns 204. Removing the last available sign-in method returns 409. |

An account with a linked Google or GitHub provider, one passkey and no password gets
403 on removal until it can prove a different credential. From Profile → Passkeys,
follow **Set up a password by email**, request the link in the Password section, and
finish setup from that mailbox. Return to Passkeys and enter the new password to
remove the key. Alternatively, register another passkey and confirm removal with it.

A passkey assertion requires local user verification and signs in an existing account
without a subsequent TOTP prompt. Account deletion cascades to all its credentials.

Registration checks the account limit before password or passkey proof and again
when persisting the credential. A limit refusal returns 409 with
`details.reason="passkey_limit"` and `details.limit`. The two password setup
buttons on Profile share their pending/sent state; a replacement link can be
requested explicitly if the first link is lost.

### Workspace invitation availability

Pending invitations and token previews include `plan_blocked` when the workspace's
current plan prevents acceptance. The invitation stays visible, with guidance to
contact its owner. Such an invitation does not admit a new account while registration
is closed, and does not suppress creation of a new user's personal workspace.
Acceptance still checks the workspace's current plan at the time of the request.

Addressed invitations need a verified address: `GET /api/v1/invitations/pending`
lists, and `POST /api/v1/invitations/accept` accepts, an invitation addressed to an
email address only when the signed-in account's address is verified; otherwise the
list is empty and accept answers `400`. A link-only invitation is accepted as before.
While `HOST_PROFILES` lists a host profile, accept also needs an account that may use
the default profile (`403 AUTH-315` otherwise, `503 AUTH-304` when its rows cannot be
read), decided before the invitation is looked up.

The public preview `GET /api/v1/invitations/{token}` also returns
`email_signup_available`: whether a person without an account can create one with
this invitation's address by email. True when email sign-up is on and the sign-up
controls admit it: the invitation is addressed to an email, is not an owner-role
invitation, and its workspace exists on a plan that allows invitations (signup gate
on or off, see
[deployment](deployment.md#workspace-invitations-and-the-signup-gate-issue-2785));
or the gate is off and `ALLOW_REGISTRATION=true`; or no account exists yet. It
names no address.

### Email + password sign-up

Public, `404` unless `ENABLE_EMAIL_SIGNUP=true` (see
[deployment](deployment.md#email-sign-up-issue-1734)). The emailed link is the
credential.

| Method / path | Body | Answers |
|---|---|---|
| `POST /api/v1/auth/signup/email/request` | `{"email", "invite"?, "locale"?, "timezone"?, "turnstile_token"?}` | `202 {"status": "accepted", "message": ...}` for every address; `429` per client address; `422` only for an address of the wrong shape (one ASCII mailbox); `403 AUTH-314` with Turnstile on and no valid `turnstile_token` (#3243), whatever the address; `403 AUTH-315` on a host profile that does not offer sign-up, before any limit and whatever the address |
| `POST /api/v1/auth/signup/email/preview` | `{"token"}` | `200 {"email", "expires_at"}`; `400 AUTH-301` unknown, expired or used link, or a link requested on another host profile |
| `POST /api/v1/auth/signup/email/complete` | `{"token", "new_password", "name"?, "accepted_terms"?, "return_to"?, "announcement_emails"?, "announcement_consent_version"?}` | `200 {"redirect_url"}` plus the session cookie; `400 AUTH-301` (also a link requested on another host profile; it stays usable there); `403 AUTH-308` the sign-up controls refuse it now; `403 AUTH-315` the host profile does not offer sign-up (the link stays usable); `409 AUTH-309` the address has an account; `422` password policy (`field: new_password`) or terms (`field: accepted_terms`); `429`; `503` the account was created but no session could be opened (sign in with the password) |

`invite` is a beta invite token (a malformed one is ignored). The request body
has no return path: the page that started the sign-up keeps it and sends it as
`return_to` on completion, validated like the password sign-in's (same origin
only). The policy and terms are checked before the link is spent.
`announcement_emails` is the answer to the announcement-email opt-in shown on
the completion page, sent with the `announcement_consent_version` from
`/system/info`; the new account records it (an absent answer, a stale version or
the feature switched off records nothing). The request body never carries it.

### Provider link confirmation

Public, `404` when `ENABLE_PROVIDER_LINK_CONFIRMATION=false` (see
[deployment](deployment.md#connecting-github-to-an-email-account-by-email-issue-2786)).
The emailed token and the browser nonce cookie set by
`GET /api/v1/auth/{google,github}/login` (the same cookie every Google / GitHub
sign-in needs to finish) are the credentials; send requests with cookies
(`credentials: "include"`).

| Method / path | Body | Answers |
|---|---|---|
| `POST /api/v1/auth/link-confirm/preview` | `{"token"}` | `200 {"provider", "provider_login", "provider_name", "provider_avatar_url", "expires_at", "same_browser"}`; `400 AUTH-301` unknown, expired or used link; `429` |
| `POST /api/v1/auth/link-confirm/complete` | `{"token"}` | `200 {"redirect_url"}` plus the session cookie; `403 AUTH-310` not the browser that started the sign-in (the link stays usable there); `400 AUTH-301` unknown, expired or used link, or an account that cannot take the link any more; also a link offered by a sign-in on another host profile (it stays usable there); `403 AUTH-315` the account may not use the host profile (nothing is connected, the link stays usable); `429`; `503 AUTH-304` whether it may could not be read (likewise); `503` the provider was connected but no session could be opened, also when the host profile refuses the account only then (sign in again) |
| `POST /api/v1/auth/link-confirm/cancel` | `{"token"}` | `204` always ("This wasn't me": the link is discarded and the account gets no further offers and no automatic Google link); `429` |

Preview consumes nothing. `provider` is `github` or `google`; `provider_login`
is the GitHub login or the Google address (show it as the primary
identifier); `provider_name` is free text from the provider (at most 80
characters, secondary); `provider_avatar_url` is `null` or an https URL on the
provider's avatar host. Only `same_browser: true` can complete.

### Starting a host profile

Only while `HOST_PROFILES` lists a host profile ([deployment](deployment.md#account-access-per-host-profile-issues-3388-3389-3390-3391)), and `404` on the default host profile (another method `405`, a confirmation body that is not valid JSON `422`, a trailing slash `307` to the path without it; on an additional host profile another method and a trailing slash are `404`). The credential is the start ticket cookie a password sign-in set when it answered `profile_start_required`, or a Google sign-in when it redirected to `/login?profile_start_required=1`. On a profile with a Google client the `403 AUTH-312` below is given for the ticket of a password sign-in only. Send requests with cookies.

| Method / path | Body | Answers |
|---|---|---|
| `POST /api/v1/auth/profile-start/preview` | none | `200 {"terms_version", "expires_at"}` (`terms_version` is `null` when there is nothing to accept); `400 AUTH-316` no ticket, or one that is unknown, used, expired or of another host profile; `403 AUTH-312` password sign-in is switched off (the ticket is kept); `503` the ticket store cannot be reached; `429` |
| `POST /api/v1/auth/profile-start/confirm` | `{"accepted_terms"}` | `200 {"redirect_url"}` plus the session cookie (`redirect_url` as described below); `409 AUTH-317` `accepted_terms` is not the current terms version of the profile (the ticket stays usable); `400 AUTH-316` no usable ticket, an account that changed since it signed in, or one that cannot start the profile any more (no access row, acceptance or session is written; sign in again); `403 AUTH-312` password sign-in is switched off (the ticket is kept); `503 AUTH-304` the account's rows could not be read (the ticket is used); `503` the ticket store or the session store cannot be reached, or the profile was started but no session could be opened (sign in again); `429` |

`redirect_url` is the `return_to` that the `POST /api/v1/auth/login` or `POST /api/v1/auth/mfa/verify` answering `profile_start_required` was sent with, or the `GET /api/v1/auth/google/login` that led to the start, under the rule of an ordinary sign-in there: a path, or an address on the origin of the host profile's `base_url`, unchanged. Without one, with another one or with one of more than 8192 characters it is `<base_url>/`. An authorize request that led to the sign-in is therefore resumed at its consent page; confirming the start approves no client. Read `GET /api/v1/auth/me` before going there: with `user.mfa_enrolment_required` the session is held, and an authorize address answers an error page (`403`) that says a second factor must be set up ([deployment](deployment.md#the-web-front-of-a-host-profile-issue-3425)). The confirmation takes no target itself, and a refusal names none.

### Reading on a host profile

On an additional host profile a web session reads the person's own data in the one context of the workspace of the profile, and only there: `GET /api/v1/contexts`, `GET /api/v1/memory/list`, `POST /api/v1/memory/reference`, `GET /api/v1/contexts/{context_id}/tags`, `GET /api/v1/contexts/{context_id}/measurements`, `.../measurements/metrics`, `.../measurements/series` and `GET /api/v1/workspace/usage/current`. They are served on the host of `base_url`, take no API key and no access token, and answer with `Cache-Control: no-store`. An id of another workspace or of another context of the same workspace is `404`, and so is every one of them while the account has no live workspace on the profile. They differ from the default host in this:

- `GET /api/v1/contexts` and `POST /api/v1/memory/reference` return fewer fields. The list has at most one context, the one connections of the profile work in, with `is_default` `true`; it is empty while there is none, and the reads that take a context or a memory are then `404`. `GET /api/v1/memory/list` without `context_id` answers that context. Its filters and those of the two measurement lists, [`tag_groups`](#tag-groups) included, are the ones of the default host. `record_access` is always `false`.
- `GET .../measurements/series` without `unit` or `unit_mode=unitless` is `422` `VAL-001`.
- `GET /api/v1/workspace/usage/current` returns `workspace_id` and three meters in `quota_usage` (`memories`, `memories_daily`, `contexts`). `used` is `null` when it could not be read, `limit` is `null` when there is none.

The fields, the errors and what a web front does with them are in [deployment](deployment.md#the-web-front-of-a-host-profile-issue-3425), "Reading a person's own data".

## Memory APIs

### POST /api/v1/memory/remember

Store a new memory with 3-layer architecture (summary, context_summary, details).

**Request Body:**

```json
{
  "summary": "User prefers dark mode in development tools",
  "content": "The user explicitly stated they prefer dark color schemes...",
  "type": "preference",
  "tags": ["ui", "preferences"],
  "context_summary": "Conversation about IDE settings and developer workflow",
  "details": {
    "ide": "VSCode",
    "theme": "Monokai Pro",
    "font_size": 14
  },
  "importance": 0.8
}
```

**Parameters:**

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| `summary` | string | Yes | Concise summary (10-500 chars) for search |
| `content` | string | Yes | Main content of the memory |
| `type` | string | Yes | Memory type: `code`, `note`, `decision`, `bug-fix`, etc. |
| `tags` | array[string] | No | Tags for filtering (e.g., `["python", "auth"]`) |
| `context_summary` | string | No | Contextual explanation (max 2000 chars) |
| `details` | object | No | Structured metadata (JSON) |
| `importance` | float | No | Importance score 0.0-1.0 (default: 0.5) |
| `observed_at` | string | No | When the fact held or the event happened ([#2330](https://github.com/kagura-ai/memory-cloud/issues/2330)): an ISO 8601 date (`2024-03-07`) or datetime, stored in UTC as `details.observed_at`. If `details.observed_at` is also given, the two must agree. An invalid value is `422` |
| `observations` | array[object] | No | 1–50 numbers stored with the memory, all or nothing ([#3345](https://github.com/kagura-ai/memory-cloud/issues/3345)): see [Observations with a memory](#observations-with-a-memory) |
| `idempotency_key` | string | With `observations` | 1–128 characters of `A-Z a-z 0-9 . _ : -`; only accepted together with `observations` |

A relative date in `details.event_phrase` ("last weekend", 先週の土曜日) is resolved from the `observed_at` day into `details.event_start` / `details.event_end` for English and Japanese phrases ([#3213](https://github.com/kagura-ai/memory-cloud/issues/3213); rules in [MCP tools](mcp-tools.md)); for any other phrase (another language, or a Japanese one the rules leave open such as 今度の土曜日) send `event_start` / `event_end` yourself: the pair is kept when the phrase does not resolve and replaced when it does. This response does not echo the resolved days (the MCP `remember` reply does, with `event_weekday`); they are stored in `details`, where reads return them.

The response's `lint` holds advisory hints about the write (see [Write lint](mcp-tools.md)); among them `observed_at_no_offset` when `observed_at` has a time without an offset (it was read as UTC; send the offset, for example `+09:00`, or the date alone — only the date alone when the memory has a `details.event_phrase`) and `supersedes_shorter` when a `supersedes` write is under half as long as the memory it replaces ([#3218](https://github.com/kagura-ai/memory-cloud/issues/3218)), and `event_unresolved` when `details.event_phrase` did not resolve ([#3229](https://github.com/kagura-ai/memory-cloud/issues/3229)): send the days as `event_start` / `event_end` in a `details_patch`, or, without `observed_at`, send that; and `content_long` when `content` is longer than the 2,000 characters keyword search indexes ([#3306](https://github.com/kagura-ai/memory-cloud/issues/3306)): the content is stored whole, so split it by topic or put the key terms of the rest in `summary`. `PATCH /api/v1/memory/{memory_id}` returns the memory and carries no `lint`.

#### Observations with a memory

`observations` and `idempotency_key` ([#3345](https://github.com/kagura-ai/memory-cloud/issues/3345)) store a memory and the numbers that belong to it in one transaction: both are there, or neither is.

```json
{
  "summary": "Morning weigh-in after the long run.",
  "content": "Slept well, 16 km before breakfast.",
  "type": "note",
  "tags": ["training"],
  "context": {"context_id": "<context uuid>"},
  "observations": [
    {"metric": "weight", "value": 70.5, "unit": "kg", "measured_at": "2026-03-10T08:00:00+09:00"},
    {"metric": "distance", "value": 16, "unit": "km"}
  ],
  "idempotency_key": "weigh-in-2026-03-10"
}
```

- **An observation** follows the rules of `record_measurement`: `metric` 1–64 characters, `value` a finite number (or a numeric string), `unit` 1–32 characters or absent, `measured_at` ISO 8601, a naive time read as UTC. Without `measured_at` it is dated when the memory is created. No other field is taken; `details` is not accepted here.
- **The reply** adds `measurement_ids`, in the order of the request, and `replayed` (`false` on a first write). A write without observations answers `[]` and `false`.
- **Retry.** After a timeout or a lost reply, send the same request again. The key belongs to the caller and the context: an identical request returns the first write's `memory_id` and `measurement_ids` with `replayed: true`, and stores, charges and embeds nothing, also when both arrive at the same time. These are the ids the first write created: observations follow measurement retention and may be gone by then. A retry is authorized like a first request. It is answered before the duplicate check and the limits, and does not repeat the links: when the first attempt stored the memory but not its `supersedes` or `linked_memory_ids` link, the link stays missing.
- **Another request under the key** is `409` (`RES-002`, `details.reason: "idempotency_key_reused"`) and writes nothing. Every field counts, and the order of the observations; a default spelled out and an equivalent form of a value (`"70.5"`, the same instant with another offset) do not make another request.
- **How long a key holds:** as long as its memory exists, in the trash included. When the memory is purged, the key is free. A context merge (the `merge_contexts` MCP tool) copies the memory and its observations but not the key: the same request sent to the target context is a new write.
- **Refused** with `422`, nothing written: one of the two fields without the other, more than 50 observations, an invalid one (the message names it, `observations[1]: ...`), and the type `conversation`.
- **Limits.** The memory counts once against the memory and daily limits, the observations do not. A write a limit refuses stores no observation.
- **MCP and REST** share keys: a write of one surface is replayed on the other when both send the same fields, the MCP call leaves `tags_normalize` and `dedupe` at their defaults and its summary was short enough not to be cut.

What happens to the observations afterwards: [Measurement APIs](#measurement-apis).

**Response:**

```json
{
  "id": "550e8400-e29b-41d4-a716-446655440000",
  "user_id": "user_123",
  "summary": "User prefers dark mode in development tools",
  "type": "preference",
  "importance": 0.8,
  "created_at": "2025-11-22T10:30:00Z"
}
```

**Type `conversation`** ([#3091](https://github.com/kagura-ai/memory-cloud/issues/3091)) is the type of stored conversation turns. It is matched exactly: `Conversation` or a padded spelling is an ordinary memory of an unknown type. In a context whose `store_turns` setting is off (and in a shared, public, resource or connector context) a `conversation` write is refused: `409 RES-002` with `reason: "store_turns_off"`, nothing stored ([#3104](https://github.com/kagura-ai/memory-cloud/issues/3104); it was stored as an ordinary memory before). A `PATCH` that gives another memory the type `conversation` is refused the same way while the setting is off, and with `422` while it is on. Where the setting is on, it is stored as a turn in the workspace's turn pool, or refused — see [Stored conversation turns](#stored-conversation-turns) for each answer (`403 FEAT-001` with `store_turns_paused`, `409 RES-002` with `reason: "store_turns_changed"`, `422` for a pin, guardrail, supersede or link on the write, `429 QUOTA-001` with `quota_type` `turn_memories` or `turns_per_day`).

**Refused at the workspace's memory limit** (`429 QUOTA-001`, [#3022](https://github.com/kagura-ai/memory-cloud/issues/3022)):

```json
{
  "error": "QUOTA-001",
  "message": "Memory quota exceeded. Current: 1000, Limit: 1000 (free plan + addons). 12 of your memories in this context are over 180 days old and were never delivered.",
  "details": {
    "gate": "quota",
    "quota_type": "memories",
    "current": 1000,
    "limit": 1000,
    "current_plan": "free",
    "required_plan": "basic",
    "required_plan_display": "M",
    "feature": null,
    "resets_at": null,
    "remedies": ["cleanup"],
    "never_delivered_count": 12
  }
}
```

`never_delivered_count` is how many of your own memories in the target context are never
delivered (the `total` of `GET /api/v1/memory/list?context_id=…&never_delivered=true`); it is
left out when it could not be read, and the message names it only when it is above 0.
`remedies` is `["cleanup"]`, or `["cleanup", "admin"]` on a deployment without billing; the tier
that would hold the write is `required_plan`. The daily creation limit answers `QUOTA-001` with
`quota_type: "memories_per_day"` and `resets_at` instead (plus `resets_left` and
`reset_hint` while the workspace has [daily limit resets](#daily-creation-limit-resets)). See
[error responses](api-surface-1.0/error-responses.md#the-total-memory-cap-3022).

**Example (Python):**

```python
import requests

response = requests.post(
    "http://localhost:8080/api/v1/memory/remember",
    headers={"Authorization": "Bearer kagura_xxxxxxxxxxxx"},
    json={
        "summary": "FastAPI async best practices",
        "content": "Use async/await for I/O operations, asyncpg for PostgreSQL...",
        "type": "code",
        "tags": ["python", "fastapi", "async"],
        "importance": 0.9
    }
)
print(response.json())
```

---

### Chunking Best Practices

For long documents or code files, create **multiple semantic memories** instead of storing everything in one memory. This improves search quality and follows RAG best practices (optimal chunk size: 100-500 characters for summary).

#### ✅ Good Example: Long Code File

Instead of storing an entire 5000-line file:

```python
# ❌ BAD - Entire file in one memory
requests.post(
    "http://localhost:8080/api/v1/memory/remember",
    headers={"Authorization": "Bearer kagura_xxx"},
    json={
        "summary": "auth.py file",
        "content": "<entire 5000-line file>",
        "type": "code"
    }
)
```

Split by logical modules:

```python
# ✅ GOOD - Semantic chunks with meaningful summaries

# Chunk 1: OAuth2 login
requests.post(
    "http://localhost:8080/api/v1/memory/remember",
    headers={"Authorization": "Bearer kagura_xxx"},
    json={
        "summary": "OAuth2 login implementation using FastAPI",
        "content": "def oauth2_login(provider: str): ...",
        "tags": ["auth", "oauth2", "login"],
        "context": {"file": "backend/src/auth.py", "lines": "10-45"},
        "importance": 0.8,
        "type": "code"
    }
)

# Chunk 2: JWT validation
requests.post(
    "http://localhost:8080/api/v1/memory/remember",
    headers={"Authorization": "Bearer kagura_xxx"},
    json={
        "summary": "JWT token validation with expiry check",
        "content": "def validate_jwt(token: str) -> dict: ...",
        "tags": ["auth", "jwt", "validation"],
        "context": {"file": "backend/src/auth.py", "lines": "47-82"},
        "importance": 0.9,
        "type": "code"
    }
)

# Chunk 3: Session management
requests.post(
    "http://localhost:8080/api/v1/memory/remember",
    headers={"Authorization": "Bearer kagura_xxx"},
    json={
        "summary": "Session management utilities for Redis",
        "content": "class SessionManager: ...",
        "tags": ["auth", "session", "redis"],
        "context": {"file": "backend/src/auth.py", "lines": "84-150"},
        "importance": 0.7,
        "type": "code"
    }
)
```

**Benefits**:
- Each memory has a semantic summary (searchable)
- Common tags (`["auth"]`) link related memories
- `context` object provides file location
- `recall("JWT validation")` finds the right memory

#### ✅ Good Example: Long Document

Instead of storing an entire research paper:

```bash
# ❌ BAD - Entire paper
curl -X POST http://localhost:8080/api/v1/memory/remember \
  -H "Authorization: Bearer kagura_xxx" \
  -H "Content-Type: application/json" \
  -d '{
    "summary": "RAG paper",
    "content": "<entire 20-page paper>",
    "type": "note"
  }'
```

Split by sections:

```bash
# ✅ GOOD - Introduction section
curl -X POST http://localhost:8080/api/v1/memory/remember \
  -H "Authorization: Bearer kagura_xxx" \
  -H "Content-Type: application/json" \
  -d '{
    "summary": "RAG systems: Introduction and motivation",
    "context_summary": "Explains why RAG is needed for LLMs. Covers limitations of pure parametric models.",
    "content": "<introduction section text>",
    "tags": ["RAG", "LLM", "paper-2024"],
    "context": {"paper_id": "rag-2024", "section": "intro", "pages": "1-3"},
    "importance": 0.7,
    "type": "learning"
  }'

# ✅ GOOD - Methodology section
curl -X POST http://localhost:8080/api/v1/memory/remember \
  -H "Authorization: Bearer kagura_xxx" \
  -H "Content-Type: application/json" \
  -d '{
    "summary": "RAG systems: Hybrid search methodology",
    "context_summary": "Describes hybrid search combining semantic (60%) and BM25 (40%). Includes chunking strategies.",
    "content": "<methodology section text>",
    "tags": ["RAG", "hybrid-search", "paper-2024"],
    "context": {"paper_id": "rag-2024", "section": "methods", "pages": "4-8"},
    "importance": 0.9,
    "type": "learning"
  }'
```

**Linking strategies**:
1. **Common tags**: `["paper-2024", "RAG"]` across all sections
2. **Context object**: `{"paper_id": "rag-2024", "section": "intro"}`
3. **Context overlap**: Mention related sections in `context_summary`

See [Chunking Guide](chunking-guide.md) for comprehensive examples and anti-patterns.

---

### POST /api/v1/memory/recall

Search memories using Hybrid Search (60% semantic + 40% BM25) with optional Neural Memory boosting.

**Request Body:**

```json
{
  "query": "How do I implement authentication in FastAPI?",
  "k": 10,
  "filters": {
    "context_id": "550e8400-e29b-41d4-a716-446655440000",
    "type": "code",
    "tags": ["python", "auth"],
    "importance": {"gte": 0.7}
  },
  "use_rerank": false
}
```

**Parameters:**

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| `query` | string | Yes | Natural language search query |
| `k` | integer | No | Number of results (default: 5, max: 100) |
| `filters` | object | No | `context_id` (UUID) names the context to search — required. Also filter by type, tags, importance, date ranges. `tags_match: "all"` for AND logic. `tag_groups` (an array of arrays of tags, not a string here) combines tag conditions instead of `tags`, `tags_match` and `tags_normalize`: `[["A","B"],["C"],["D"]]` is (A or B) and C and D on one memory, in every `search_mode`, with the matching rules and the group, tag and character limits of [Tag groups](#tag-groups). Date: `created_after`, `created_before`, `updated_after`, `updated_before` (ISO 8601). Event time ([#2330](https://github.com/kagura-ai/memory-cloud/issues/2330)): `observed_after` (inclusive) / `observed_before` (exclusive) on `details.observed_at`, ISO 8601 date or datetime; a date means the start of that day (UTC) and a memory without one never matches. **Trust:** `trust_tier: "trusted"` excludes `external`-tier contexts and `connector`-sourced memories — pass it for behaviour-influencing reads (see [Trust tier](concepts.md#agent-memory-substrate)) |
| `use_rerank` | boolean | No | Request reranking (default: false). Only effective if reranking is also enabled in the context's search config and a provider (Voyage/Cohere) is configured. |
| `search_mode` | string | No | `hybrid` (semantic + BM25), `semantic` (vector only) or `keyword` (BM25 only). Omitted: `hybrid`, or on a context with `routing_mode: "active"` the lane the query router picks for the query (see [Query-intent routing](concepts.md#query-intent-routing-experiment-gated-1212)). |
| `full` | integer | No | How many of the top results carry `content` (default `0` — summaries only — on REST; `0`-`100`, never more than `k`; the MCP `recall` tool defaults to 3). Each is cut at 1,500 characters; a cut one carries `content_truncated: true` and `content_next_offset` (the `content_offset` that continues it in `reference`). Results past the first `full` carry no `content` key. The share-key `/recall` ignores it and returns summaries only. |
| `order` | string | No | `relevance` (default: the response as before) or `date` ([#3004](https://github.com/kagura-ai/memory-cloud/issues/3004)): the same results, oldest first, each with `date` (`YYYY-MM-DD`; an event day as stored, the others UTC) and `date_source` (`event`, `observed` or `created`), and `order: "date"` on the response; rows of one day go by their full time (a date without a time as 00:00 UTC), then `created_at`, then id ([#3212](https://github.com/kagura-ai/memory-cloud/issues/3212)). Under `date`, `include_superseded` defaults to `true` unless sent. Any other value is a `422`. The share-key `/recall` takes it too. |
| `semantic_weight`, `bm25_weight` | number | No | Hybrid weights for this request only ([#3149](https://github.com/kagura-ai/memory-cloud/issues/3149)). Both or neither; each `0`-`1`, the two summing to `1` (within `1e-6`); `search_mode` omitted or `hybrid`. The search then fuses its semantic and keyword legs with the `weighted` fusion and these weights, whatever the context's `semantic_weight` / `bm25_weight` and `fusion`; reranking, when on, still runs after the fusion. Nothing is written: the context's search config, and the lock of a sync-managed context, are unchanged, and any caller allowed to search the context may send them. The response then carries `hybrid_weights: {semantic_weight, bm25_weight, fusion: "weighted"}`; without them the request and its response are as before. A half pair, a value outside `0`-`1`, a pair not summing to `1` or a pair with `search_mode` `semantic` / `keyword` is a `422` `VAL-001`. The share-key `/recall` takes them too. |

Errors: `422` for a missing or malformed `filters.context_id`, for a malformed `filters.tag_groups` or one beside a flat tag key (nothing is searched), and for a `tag_groups` beside `filters` instead of inside it; a context the caller may not read (unknown, other workspace, private non-creator, not a member, suspended, outside the member's context whitelist, or outside a workspace-scoped key's workspace) is the uniform `404` `Context not found` — the same check as `/memory/list`, `/memory/stats` and the MCP `recall` tool.

When the semantic half of the search is unavailable, a `hybrid` search, and a `semantic` lane the query router chose because `search_mode` was omitted ([#2960](https://github.com/kagura-ai/memory-cloud/issues/2960)), answer from keyword search alone: the response then carries `degraded: true` and `degraded_reason` — `embedding_unavailable` (the embedding provider failed or the self-hosted inference server could not be reached) or `vector_search_unavailable` (the vector store failed). A healthy search carries neither key. An explicit `search_mode: "semantic"` has no keyword arm to fall back to and answers the error: `500` `CFG-001` when a self-hosted inference server cannot be reached, `502` for a provider or vector-store failure.

When the context's search config has `user_facts_lane: true` (`PUT /api/v1/contexts/{id}/search-config`, off by default, [#3014](https://github.com/kagura-ai/memory-cloud/issues/3014)), the response also carries `user_facts`: up to the context's row cap (two by default, see below) of the context's memories about the user that are not in `results` (its `fact` memories and, where the deployment enables the user-fact mark, [#3068](https://github.com/kagura-ai/memory-cloud/issues/3068), the caller's own memories of any `type` the server judged to be about the user), in the `results` row shape with their dates, and with `content` when the request's `full` is 1 or more (a row carries it as a `results` row would). Present (possibly empty) when the lane ran; absent when the switch is off or the request filters by `type`, uses `order: "date"` or was served degraded. While the deployment's user-fact mark is on, changing `user_facts_lane` (on or off, also by `POST /api/v1/contexts/{id}/search-config/reset` while it is on) takes the context owner or a workspace owner/admin, like `content_chunks_enabled`: an editor gets `403` `AUTH-101`; with the mark off it takes the role of the other search settings. The search config also reports `user_fact_mark_state` ([#3076](https://github.com/kagura-ai/memory-cloud/issues/3076)): `off` (the deployment does not run the mark), `on` (it runs for this context's workspace), `plan` (the deployment sets `USER_FACT_MARK_REQUIRE_PLAN` and the workspace's plan lacks the `user_fact_mark` feature: the lane returns `fact` memories only and no memory text is sent to the judge model), `context_off` (the mark is available and this context's `user_fact_mark` is `off`), or `null` when it could not be determined. The search config's `user_fact_mark` ([#3095](https://github.com/kagura-ai/memory-cloud/issues/3095), `auto` by default, `off` on request) keeps the context's memories out of the mark: none of their text is sent to the judge model for it and the lane returns `fact` memories only; marks already stored are kept and not read. Changing it takes the context owner or a workspace owner/admin (`403` `AUTH-101` for an editor), sending the stored value is a no-op, and `POST .../search-config/reset` keeps it. The search config's `user_facts_lane_rows` (1-20) and `user_facts_lane_chars` (500-20000) ([#3245](https://github.com/kagura-ai/memory-cloud/issues/3245), both `null` by default) cap what the lane returns per recall: `user_facts_lane_rows` is the number of rows (`null`: two), and with `user_facts_lane_chars` rows are taken in rank order while their summary plus the content they ship fits; a row that would pass the cap is returned without its content when its summary still fits, otherwise the list stops there (`null`: no character cap). Changing either takes the context owner or a workspace owner/admin (`403` `AUTH-101`, reason `lane_settings_owner_only`, for an editor), sending the stored value is a no-op, an explicit `null` clears a cap, `POST .../search-config/reset` keeps both, and a context export carries them. The MCP `update_search_config` tool does not set them. For an experiment, 10 rows and 4,000 characters are a starting point. A real change of either is recorded as a `context.updated` operation-history event naming the field; sending the stored value records none. See [mcp-tools](mcp-tools.md#recall). The search config's `sleep_lane_picker` ([#3245](https://github.com/kagura-ai/memory-cloud/issues/3245), `false` by default, experimental) lets Sleep retype memories it judges to be standing facts about the user to `fact`, within these caps (see [Lane picker decisions](#lane-picker-decisions-3245) and [sleep-maintenance.md](sleep-maintenance.md#phase-42--lane-select-3245-experimental)); `sleep_jobs_state` says whether it applies (`off`, `deployment_off`, `sleep_off`, `lane_off`, `not_private`, `not_writable`, `on`; `not_private` also while a live share key reads the context; `null` when it could not be determined). Changing it takes the context owner or a workspace owner/admin with the person's own credential: an agent-bound, delegated or connector key gets `403` `AUTH-101` (reason `own_credential_required`); a reset keeps it. The search config's `sleep_lane_questions` (also `false` by default, experimental) lets Sleep ask the user about memories it is unsure of instead of picking them (see [Lane questions](#lane-questions-3245)): the same gate, the same states in `sleep_jobs_state`, with or without `sleep_lane_picker`. The search config (GET, PUT and reset) also reports `lane_settings_can_change`: whether a PUT that changes any of these five settings (the two caps and the three Sleep job switches) would be accepted for the caller, by the same check the PUT applies: the context owner or a workspace owner/admin, with the person's own credential. The caps alone need the owner rule only, so the flag is the stricter rule: an editor reads `false`, and so does an owner on an agent-bound, delegated or connector key. A client that reads `false` should leave the five fields out of its PUT so the rest of the change is saved.

Topic bundles ([#3245](https://github.com/kagura-ai/memory-cloud/issues/3245), experimental, off by default): the search config's `sleep_topic_bundles` (`off` or `timeline`; the response may also read `qa`) lets Sleep group the context's memories into topic bundles where the deployment sets `SLEEP_EXPERIMENTAL_JOBS_ENABLED`. Changing it takes the context owner or a workspace owner/admin (`403` `AUTH-101`) with the person's own credential (`403` `AUTH-101`, reason `own_credential_required`, for an agent-bound, delegated or connector key), sending the stored value is a no-op, a reset keeps it, an export does not carry it, and a real change is recorded as a `context.updated` event. The search config also reports `sleep_jobs_state`, per job switch: `off`, `deployment_off`, `sleep_off`, `lane_off`, `not_private`, `not_writable` or `on` (`null` when it could not be determined); the three lane states are the lane jobs' only, so a live share key, which makes them `not_private`, leaves the bundles `on` (a share-key recall never carries `topic_bundles`). With the job on, the recall response may carry `topic_bundles`: at most one bundle, `[{bundle_id, type: "topic_bundle", derived: true, form, built_at, items: [{memory_id, date, type, summary, superseded_by?, on_page?}], total_items, truncated?}]`, at most 2,000 characters, for the author of its memories only and only with the person's own credential (an agent-bound, delegated or connector key gets none), absent when none (a request with a filter other than `context_id`, or with `order: "date"`, gets none). `GET /api/v1/contexts/{id}/topic-bundles?limit=&cursor=` lists the caller's bundles in the context, each with `current`, `similarity_threshold`, `report_id`, `member_count` and every member still live there (no 2,000-character cap; a member forgotten, erased or moved out since is not listed, and `total_items` counts the listed ones), and `next_cursor`; it needs the person's own credential (`403` `AUTH-101`, reason `own_credential_required`, for an agent-bound, delegated or connector key) and is refused on a capacity-locked workspace.

**Response:**

```json
{
  "results": [
    {
      "id": "550e8400-e29b-41d4-a716-446655440000",
      "summary": "FastAPI OAuth2 implementation guide",
      "context_summary": "Detailed walkthrough of OAuth2 setup...",
      "score": 0.95,
      "created_at": "2025-11-20T15:00:00Z"
    }
  ],
  "total": 1
}
```

With a reranker, `score` is the reranker's relevance; a candidate it could not score is placed after the scored ones and reported at or below the lowest scored one ([#2084](https://github.com/kagura-ai/memory-cloud/issues/2084)).

A result that is one of two or more current versions of a fact carries `also_current: {memory_ids, dates, own_date, hint}` ([#3217](https://github.com/kagura-ai/memory-cloud/issues/3217)): no live memory supersedes it, and a memory it replaces (directly or through a chain of `supersedes` edges) also leads up to another such memory. `memory_ids` names at most 5 of those others, newest first, only ones you may see, and none the row already names (`supersede_candidate`, its `target_superseded_by`, `contradicts`, `folded`); `dates` ([#3228](https://github.com/kagura-ai/memory-cloud/issues/3228)) gives each one's `observed_at` as stored, else its `created_at`, in the same order, and `own_date` the row's own, read the same way. The key is absent on every other result, and on the share-key `/recall`. Retire the stale one with `POST /api/v1/graph/edges` and `{"source_id": <current>, "target_id": <stale>, "edge_type": "supersedes"}`, where the current one holds now: usually the later `observed_at` (else `created_at`), the text deciding when the dates are equal. An edge written the wrong way hides the current one; deleting it (the MCP tool `delete_edge`; there is no REST route for it) brings both back, marked; when both are right (one fact split in two), `{"source_id": <one>, "target_id": <the other>, "edge_type": "related_to"}`, either way round, ends the mark for both rows, also after either is updated. Nothing is written by the recall and the order is not changed. [MCP Tools › Also current](mcp-tools.md#recall) has the details.

**Example (curl):**

```bash
curl -X POST http://localhost:8080/api/v1/memory/recall \
  -H "Authorization: Bearer kagura_xxxxxxxxxxxx" \
  -H "Content-Type: application/json" \
  -d '{
    "query": "neural memory implementation",
    "k": 5,
    "filters": {"context_id": "550e8400-e29b-41d4-a716-446655440000"},
    "use_rerank": false
  }'
```

---

### POST /api/v1/memory/reference

Retrieve complete details (Layer 3) of a specific memory by ID.

**Request body:**

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| `memory_id` | string (UUID) | Yes | Memory ID from recall results |
| `version` | integer ≥ 1 | No | An earlier version to read ([#2043](https://github.com/kagura-ai/memory-cloud/issues/2043)); omitted, the current one |
| `record_access` | boolean | No | Default `true`: the read counts in the memory's access stats (`access_count`, the adoption signal `reference_count`, `last_used_at`, and the delivery stamps `first_delivered_at` / `last_delivered_at`, [#3022](https://github.com/kagura-ai/memory-cloud/issues/3022)). `false` reads without them, for a client's own re-read that is not an adoption ([#2518](https://github.com/kagura-ai/memory-cloud/issues/2518)); the access check and the response are unchanged. On an additional host profile always `false` ([reading on a host profile](#reading-on-a-host-profile)) |

**Response:**

```json
{
  "memory_id": "550e8400-e29b-41d4-a716-446655440000",
  "summary": "FastAPI OAuth2 implementation guide",
  "content": "Full content of the memory...",
  "context_summary": "Detailed context...",
  "details": {
    "library": "Authlib",
    "version": "1.3.0"
  },
  "type": "code",
  "tags": ["python", "oauth2"],
  "importance": 0.9,
  "created_at": "2025-11-20T15:00:00Z",
  "updated_at": "2025-11-20T15:00:00Z",
  "observed_at": null,
  "version": 1,
  "source_ref": "msrc_ExampleExampleExample1",
  "historical": false,
  "current_version": null,
  "unavailable_fields": null,
  "partially_unavailable_fields": null
}
```

`observed_at` ([#2330](https://github.com/kagura-ai/memory-cloud/issues/2330)) is `details.observed_at` (a date or a UTC datetime, when the fact held), or `null`; an earlier version shows its own value.

`source_ref` ([#3346](https://github.com/kagura-ai/memory-cloud/issues/3346)) is the opaque reference of the client registration that created the memory, or `"unknown"`: see [creation source](mcp-tools.md#creation-source). Every version shows the same value. `GET /api/v1/memory/list` carries it on each row and takes it as a filter: `?source_ref=<reference>` or `?source_ref=unknown`, applied before `total` and the page, together with `context_id`, `tags` and the time filters; any other value is `422`. `POST /api/v1/memory/recall` does not filter by source: `filters.source_ref` there is `422`.

`version` ([#2043](https://github.com/kagura-ai/memory-cloud/issues/2043)) is 1 when the memory is created and moves by one with each edit that changes `summary`, `context_summary`, `content`, `details`, `type`, `importance` or `tags`; `remember` and `recall` results carry it too. Pass it as `expected_version` to `PATCH` below.

`supersede_candidate` ([#1403](https://github.com/kagura-ai/memory-cloud/issues/1403)), when the memory carries a live suggestion, adds `acceptance: {allowed, reason?}` here and on the `PATCH` reply below ([#2427](https://github.com/kagura-ai/memory-cloud/issues/2427)): whether you may accept it (write the `supersedes` edge). `reason` is present only when `allowed` is false, in this order: `not_writable` (you have no write access to the context; for an agent-bound API key, also a binding that does not grant writes there; on a memory that carries a tool guardrail (`details.tool_trigger`), also a role below context editor or an agent-bound API key, which the accept refuses as any edit of a guardrail ([#2614](https://github.com/kagura-ai/memory-cloud/issues/2614))), `not_owner` (one or both memories are not your own; a linked account counts only in a private context), `newer_candidate` (the candidate was written after this memory), `target_superseded` ([#3210](https://github.com/kagura-ai/memory-cloud/issues/3210): another live memory already supersedes the candidate, so accepting would leave two current versions), `edge_exists` (a different declared edge kept by the memory's author, the account the accept writes under, already links the pair, so the accept would return a 409 with `details.reason` = `edge_exists`: keep that edge, or, as its author, replace it with `POST /api/v1/graph/edges` and `overwrite: true`; an edge kept by another account, a linked caller's own included, does not refuse it ([#2549](https://github.com/kagura-ai/memory-cloud/issues/2549), [#2614](https://github.com/kagura-ai/memory-cloud/issues/2614))) ([#2518](https://github.com/kagura-ai/memory-cloud/issues/2518)). `recall` rows carry it too ([#2508](https://github.com/kagura-ai/memory-cloud/issues/2508)), except on the share-key `/recall`, whose reader cannot accept anything. The candidate's `target_superseded_by` ([#3210](https://github.com/kagura-ai/memory-cloud/issues/3210)) is the memory that already replaced it (the head of the chain of `supersedes` edges), whatever `reason` says, when you may see that memory; otherwise `null`. Link this memory to that one with `POST /api/v1/graph/edges`, or dismiss the suggestion. When that head is this memory itself (it already replaces the candidate through later links), `target_superseded_by` is `null` and `already_current` is `true`: this memory is the current version and the suggestion can be ignored or dismissed; the accept is still refused (`target_superseded`). `already_current` is `null` otherwise. The server still checks write access and ownership when the edge is written; the `newer_candidate` rule is the one `update_memory(accept_supersede_candidate=true)` enforces, while `POST /api/v1/graph/edges` writes any pair you own in either direction.

With `version` below the current one, the response is that earlier version, rebuilt from the memory's revision log: `historical: true`, `current_version` is the live version, `updated_at` is when that version was written (`created_at` for version 1), and `outgoing_links` / `incoming_links` / `supersede_candidate` come back empty because they describe the memory now. `unavailable_fields` names fields whose old value account erasure removed (they read `null`). `partially_unavailable_fields` ([#2389](https://github.com/kagura-ai/memory-cloud/issues/2389)) maps a field to how many of its top-level keys account erasure removed from that version, e.g. `{"details": 2}`: the value shows the other keys (`{}` when it removed every key) and is not `null`; the removed keys are not named. Both are `null` when nothing is missing. A `version` above the current one is `422`; a forgotten memory is `404`, as for every read. [MCP Tools › `list_revisions`](mcp-tools.md#list_revisions-and-earlier-versions) explains what a rebuilt version contains.

**Example (Python):**

```python
response = requests.post(
    "http://localhost:8080/api/v1/memory/reference",
    headers={"Authorization": "Bearer kagura_xxxxxxxxxxxx"},
    json={"memory_id": "550e8400-e29b-41d4-a716-446655440000"},
)
print(response.json()["content"])
```

---

### GET /api/v1/memory/list

List memories without ranking, newest first unless ordered otherwise. With `context_id`: every live memory of a shared context, or the caller's own in a private one. Without it: the caller's own memories in every context they reach. Stored conversation turns are left out unless asked for (see [the turn pool, the memory list and the other refusals](#the-turn-pool-the-memory-list-and-the-other-refusals)).

| Query parameter | Type | Description |
|-----------------|------|-------------|
| `context_id` | string (UUID) | One context. A context the caller cannot read is `404`, before any filter is applied |
| `scope` | string | `working` or `persistent` |
| `type` | string | Exact memory type |
| `q` | string | Case-insensitive substring of `summary`, at most 200 characters; blank is no filter |
| `tags` | array[string] | Exact tags; repeat the parameter (`?tags=a&tags=b`). Blank entries are ignored |
| `tags_match` | string | `any` (default) or `all` of `tags` |
| `tag_groups` | string | Several tag conditions at once: a JSON array of arrays, URL-encoded. OR inside a group, AND between groups. Instead of `tags` and `tags_match`; see [Tag groups](#tag-groups) |
| `source_ref` | string | One [creation source](mcp-tools.md#creation-source), or `unknown` |
| `created_after` | string | Created at or after this time. ISO 8601 date or datetime; naive is UTC, a date is midnight UTC |
| `created_before` | string | Created before this time (exclusive). Same forms |
| `observed_after` | string | `observed_at` at or after this bound. ISO 8601 date (the start of that day, UTC) or datetime. A memory without `observed_at` never matches |
| `observed_before` | string | `observed_at` before this bound (exclusive). Same forms |
| `event_after` | string | The event (`event_start` to `event_end`) ends on or after this day. ISO 8601 date, or a datetime, read as its UTC day. A memory without event dates never matches |
| `event_before` | string | The event starts before this day (exclusive). Same forms; a datetime past midnight UTC includes its own day |
| `trigger_from`, `trigger_until` | string | Window of `type: "time"` memories: those whose stored trigger window overlaps it. Naive ISO; `trigger_from=now` lists upcoming ones |
| `lat_min`, `lat_max`, `lon_min`, `lon_max` | number | Bounding box in degrees, each bound optional; only memories with a complete location match. `lon_min > lon_max` is the box across the 180° meridian |
| `never_delivered` | boolean | Only the caller's own memories of the context that were never delivered; needs `context_id` |
| `include_turns` | boolean | Also list stored conversation turns |
| `order_by` | string | `created_at` (default), `trigger_from` or `event_start` (the day the event began) |
| `direction` | string | `asc` or `desc`. Default: `desc` for `created_at` and `event_start`, `asc` for `trigger_from` |
| `limit` | integer | 1–500, default 50 |
| `offset` | integer | Rows to skip, default 0 |

**Response:**

```json
{
  "memories": [
    {
      "id": "550e8400-e29b-41d4-a716-446655440000",
      "summary": "Morning check",
      "type": "note",
      "scope": "persistent",
      "importance": 0.6,
      "created_at": "2026-03-10T08:00:00Z",
      "updated_at": "2026-03-10T08:00:00Z",
      "location": null,
      "observed_at": "2026-03-10",
      "event_start": null,
      "event_end": null,
      "source_ref": "msrc_ExampleExampleExample1",
      "tags": ["health", "morning"],
      "context_id": "7c9e6679-7425-40de-944b-e07fc1f90ae7",
      "delivery_mode": "on_recall",
      "measurement_count": 2
    }
  ],
  "total": 1,
  "has_more": false
}
```

**Order and pages** ([#3376](https://github.com/kagura-ai/memory-cloud/issues/3376), [#3380](https://github.com/kagura-ai/memory-cloud/issues/3380)). Rows are ordered by the `order_by` key in its `direction`, then by `id` in the same direction; without either parameter that is `created_at` descending. Rows with the same key therefore have a fixed order, and paging with `offset` returns each of them once. `order_by=event_start` orders by the day the event began, latest first unless `direction=asc`, as the MCP `list` tool does. Memories without an event date come after all dated ones in both directions (among themselves by `id`); add `event_after` or `event_before` to list dated memories only. Likewise, `order_by=trigger_from` puts memories without a trigger last in both directions. `total` is the number of rows that match all the filters and `has_more` says whether rows remain after this page. Paging is by offset: a memory written or removed between two requests can still shift a page.

<a id="tag-groups"></a>**Tag groups.** `tag_groups` takes an array of groups, each an array of tags. A memory matches when it has at least one tag of **every** group: `[["A","B"],["C"],["D"]]` is (A or B) and C and D. One group is `tags_match=any` and groups of one tag are `tags_match=all`. A memory that satisfies a group with several tags, or several groups with one tag, is still one row. On this route the value is one string, the JSON array URL-encoded, so a tag may contain commas or any other character:

```bash
# tag_groups=[["A","B"],["C"],["D"]]
curl -G "http://localhost:8080/api/v1/memory/list" \
  -H "Authorization: Bearer kagura_xxxxxxxxxxxx" \
  --data-urlencode 'context_id=7c9e6679-7425-40de-944b-e07fc1f90ae7' \
  --data-urlencode 'tag_groups=[["A","B"],["C"],["D"]]'
```

- It joins the other filters by AND, before `total`, the order and the page are read.
- Tags are compared exactly as stored: upper and lower case, the Unicode form and outer spaces all count (`tags`, in contrast, ignores outer spaces around the requested tag). A tag repeated inside a group counts once.
- Limits: 10 groups, 50 tags in all groups together (repeats included), 100 characters per tag, and 16,000 characters for the URL-encoded value. A proxy in front of the server may accept less: many limit the request line to 8 KB.
- Nothing is dropped or cut. An empty array or group, a blank tag, anything but strings, deeper nesting, broken JSON, an empty value, the parameter given twice, a limit exceeded, and `tag_groups` together with `tags`, `tags_match` or `tags_normalize` (even with the default value) are each `422` (`VAL-001`, `details.field` is `tag_groups`). The message names the position, for example `tag_groups[1][0] must be a string that is not blank`.
- `offset` does not remember the condition. After a change of `tag_groups` start again at `offset=0`, as with any other filter.

**Date filters.** All six join the other filters before `total` and the page are read. A lower bound is inclusive and an upper bound exclusive, as in the MCP `list` tool: `created_after=2026-03-01&created_before=2026-04-01` is all of March (UTC). `event_after` and `event_before` read the event's own days: a memory matches when its `event_start` to `event_end` overlaps the window, so `event_after=2026-03-01&event_before=2026-04-01` also returns an event that began in February and ended in March. `POST /api/v1/memory/recall` differs: its `created_before` and `updated_before` are inclusive. A value that is not an ISO 8601 date or datetime is `422` (`VAL-001`), an empty one included; a range that holds nothing is an empty list. Write the `+` of an offset as `%2B` in the URL.

**Fields.** `updated_at` is `created_at` for a memory that was never edited. `location` and `observed_at` are `null` when the memory has none. `event_start` and `event_end` are the days the event began and ended (`YYYY-MM-DD`, equal for a one-day event), both `null` when the memory has no event dates. `tags` is the memory's tags (`[]` when none), `context_id` its context, and `delivery_mode` one of `always` (pinned), `on_recall` or `on_trigger`. `measurement_count` is present only when measurements are stored with the memory, never `0` or `null`: the number of [observations of the memory](#measurement-apis), read with one statement for the whole page; if that read fails the page is returned without the key. `GET /api/v1/contexts/{context_id}/measurements?memory_id=<id>` lists them. `content` and `details` are not listed: read them with `POST /api/v1/memory/reference`.

**Errors.** `422` for a value outside a parameter's form or range, and for `never_delivered` without `context_id`; `404` for a context the caller cannot read, whatever the date bounds, the tag groups and the trigger window say.

---

### GET /api/v1/memory/{memory_id}/revisions

A memory's revision log, newest first ([#2043](https://github.com/kagura-ai/memory-cloud/issues/2043)): one item per write event, with the version right after it.

**Query parameters:** `limit` (1–100, default 20), `cursor` (the `next_cursor` of the previous page).

```json
{
  "memory_id": "550e8400-e29b-41d4-a716-446655440000",
  "current_version": 3,
  "revisions": [
    {"version": 3, "kind": "updated", "at": "2025-11-22T09:00:00Z", "changed_fields": ["importance"], "writer": "api", "by_you": true, "agent_id": null, "session_id": null},
    {"version": 2, "kind": "updated", "at": "2025-11-21T10:00:00Z", "changed_fields": ["summary", "tags"], "writer": "api", "by_you": false, "agent_id": null, "session_id": null},
    {"version": 1, "kind": "created", "at": "2025-11-20T15:00:00Z", "changed_fields": [], "writer": "api", "by_you": true, "agent_id": null, "session_id": null}
  ],
  "has_more": false,
  "next_cursor": null
}
```

`kind` is `created`, `updated`, `forgotten` or `restored`; `changed_fields` names the fields an `updated` event changed, and is empty when you may not read the version before or after the edit (`POST /reference` with that `version` answers `404`, as under a binding's memory-type filter). No member identity is returned: `by_you` marks events you (or an account linked to you) wrote, and only those carry `agent_id` / `session_id`. Read a version's text with `POST /reference` and `version`. Permission is the same as `reference`; `404` for no such memory, no access, or a forgotten memory; `422` for a `limit` out of range or a malformed `cursor`.

---

### PATCH /api/v1/memory/{memory_id}

Partial update: send any of `summary`, `content`, `type`, `importance`, `tags`, `details`, `observed_at`, `add_tags`, `remove_tags`, `details_patch`; omitted fields keep their value, `tags` replaces the list and `"details": null` clears it. `observed_at` ([#2330](https://github.com/kagura-ai/memory-cloud/issues/2330)) sets `details.observed_at`: alone, it keeps the rest of the stored details (a new version); with `details` or `details_patch` it must match their `observed_at` if that is given; `null` means unchanged. The response is the updated memory in the `reference` shape, `version` included.

`add_tags` / `remove_tags` and `details_patch` ([#2585](https://github.com/kagura-ai/memory-cloud/issues/2585)) edit the stored values instead of replacing them, as on `update_memory`: removals first, then each added tag not already present is appended once; `details_patch` merges into the stored details (a `NULL` column starts from `{}`) and a key set to `null` is deleted. The resulting list may hold at most 100 tags and each added tag at most 64 characters; a longer stored tag (one written through MCP, which allows 100) is kept. The reserved `details` keys are validated as in `details`. `tags` with `add_tags` / `remove_tags`, `details` (`null` included) with `details_patch`, or an explicit `null` for any of the three is `422`.

```json
{"remove_tags": ["status:open"], "add_tags": ["status:done"]}
```

`expected_version` (optional, integer ≥ 1) makes the patch conditional: it applies only while the memory is still at that version. Otherwise nothing is written and the call answers `409`:

```json
{
  "error": "RES-002",
  "message": "Memory 550e8400-… is at version 4, not the expected version 3. Read it again and resend with its current version.",
  "details": {"reason": "version_conflict", "expected_version": 3, "current_version": 4}
}
```

Read the memory again (`POST /reference`) and decide. Two patches racing with the same `expected_version` serialize on the row: one applies, the other gets the `409`. Without `expected_version` the last writer wins. `404`: no such memory or no access; `410`: the memory was forgotten; `422`: an invalid body (a body with only `expected_version` is one).

`accept_supersede_candidate` and `dismiss_supersede_candidate` ([#2600](https://github.com/kagura-ai/memory-cloud/issues/2600), JSON booleans, default `false`) accept or reject the memory's current `supersede_candidate` with the rules of [`update_memory`](mcp-tools.md#update_memory): `{"accept_supersede_candidate": true}` writes the declared `supersedes` edge from this memory to the candidate and clears the suggestion — the web app's accept. The edge is kept under the author of the memory carrying the suggestion (in a private context an account linked to yours may be that author), the account supersede detection looks the pair's edge up under, unlike `POST /api/v1/graph/edges`, which keeps an edge under the caller. Either flag set to `true` is a patch on its own; both together, or an accept with any field edit (`"details": null` included), is `422`. A dismissal may share the patch with edits, and `expected_version` applies to both. An accept with no live suggestion, with a memory that is not your own at either end, or with a candidate written after this memory is `422` and writes nothing; a different declared edge already linking the pair is `409` with `details.reason` = `edge_exists` and `details.existing_edge`; a candidate another live memory already supersedes is `409` with `details.reason` = `target_superseded` and, when you may see it, `details.target_superseded_by` ([#3210](https://github.com/kagura-ai/memory-cloud/issues/3210)), or `details.already_current` = `true` (no `target_superseded_by`) when this memory itself heads that chain: it already replaces the candidate, so dismiss the suggestion; while another request holds the candidate it is `409` with `details.reason` = `supersede_target_busy` and `Retry-After` (send it again); an endpoint that stops being yours between resolving the suggestion and writing the edge is `403`. An accept or dismissal-only patch leaves `version` and `updated_at` alone; the reply shows the memory without the suggestion (and, after an accept, the new edge in `outgoing_links`).

Every write records its session ([#2044](https://github.com/kagura-ai/memory-cloud/issues/2044)): a REST `PATCH` (and the other memory writes) takes it from the `gen_ai.conversation.id` / `session.id` baggage key of the request, the agent from the API key's agent binding only — a `gen_ai.agent.id` baggage value never becomes the writer's agent. MCP `changes_since(session_id=...)` lists one session's writes and `rollback_session` undoes them, a session or a time window ([MCP Tools](mcp-tools.md#rollback_session)); there is no REST route for either. One deleted memory comes back with [`POST /api/v1/memory/{memory_id}/restore`](#post-apiv1memorymemory_idrestore).

---

### POST /api/v1/memory/forget

Soft-delete one memory by ID. The row is kept until the cleanup purge (`CLEANUP_DELETED_MEMORIES_RETENTION_DAYS`, default 30 days) and can be brought back with [`POST /api/v1/memory/{memory_id}/restore`](#post-apiv1memorymemory_idrestore) until then; its graph edges are removed at once.

**Request Body:**

```json
{
  "memory_id": "550e8400-e29b-41d4-a716-446655440000"
}
```

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| `memory_id` | string (UUID) | Yes* | The memory to delete |
| `query` | string | No | Ignored next to `memory_id`; alone it is `422`, since deleting by query searches one context and this route takes no `context_id` (use `POST /api/v1/memory/forget-bulk`) |

**Response:**

```json
{
  "status": "success",
  "deleted_count": 1,
  "memory_ids": ["550e8400-e29b-41d4-a716-446655440000"]
}
```

A memory you may not delete, or one already gone, is skipped: `deleted_count: 0`.

---

### POST /api/v1/memory/{memory_id}/restore

Bring back one memory `/forget` deleted ([#3216](https://github.com/kagura-ai/memory-cloud/issues/3216)), until the cleanup purge removes the row. No request body. The memory counts against the plan's memory limit again and is searchable once it is re-embedded (`embedding_status: "pending"`). The graph edges the delete removed do not come back: an older memory this one superseded is visible beside it again, and if a newer memory superseded this one, both are visible (`note` says so).

**Response:**

```json
{
  "status": "success",
  "restored": true,
  "memory_id": "550e8400-e29b-41d4-a716-446655440000",
  "context_id": "7c9e6679-7425-40de-944b-e07fc1f90ae7",
  "version": 3,
  "embedding_status": "pending",
  "edges_restored": false,
  "note": "Searchable once re-embedded. The graph edges the delete removed are not restored. ..."
}
```

| Status | When |
|--------|------|
| `200` | Restored, or `restored: false` when the memory was not deleted (nothing changed; repeating the call is safe) |
| `403` | The memory is a tool guardrail and you are below context editor |
| `404` | No such memory, or you may not change it (the same answer) |
| `409` | It may not be restored; `details.reason` is `merged_by_sleep` (undo the Sleep run instead), `resource_row`, `author_erased`, `rolled_back`, `replaced` (a newer memory has its `external_id`), `turn_not_private` or `not_forgotten` (removed by a cleanup, a context or account deletion, or a connector) |
| `422` | The memory is a tool guardrail and the call used an agent credential |
| `429` | The plan's memory limit (or the stored-turn limit) is reached |

Permission: what `/forget` needs plus a write (workspace member, the agent binding, private-context rules; a workspace-scoped key reaches its own workspace only). The MCP tool is [`restore_memory`](mcp-tools.md#restore_memory).

---

### POST /api/v1/memory/forget-bulk

Delete every memory in one context that matches a filter. Filters combine with AND.
`dry_run` defaults to `true`, so a first call only counts.

**Request Body:**

```json
{
  "context_id": "550e8400-e29b-41d4-a716-446655440000",
  "created_before": "2026-01-01T00:00:00Z",
  "type": "note",
  "tags": ["scratch"],
  "dry_run": true
}
```

**Parameters:**

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| `context_id` | string (UUID) | Yes | The context to delete from |
| `created_before` | string (ISO 8601) | No* | Only memories created before this instant (exclusive) |
| `created_after` | string (ISO 8601) | No* | Only memories created at or after this instant (inclusive) |
| `type` | string | No* | Only memories of this type |
| `tags` | string[] | No* | Only memories carrying any of these tags |
| `all` | boolean | No* | Match every memory in the context |
| `dry_run` | boolean | No | Count without deleting (default: `true`) |
| `cursor` | string | No | The previous response's `next_cursor` (ignored on a dry run) |

*At least one filter, or `"all": true`, is required — an empty body is refused with 422. So is a body with `tag_groups`: this route does not take it, and ignoring it would delete too much.

Permissions are the same as `/forget`: write access to the context (404 otherwise), and a
memory the caller may not delete is skipped and not counted. Each deleted memory is removed the
way `/forget` removes one (soft delete, search index point and graph edges), in batches of 500,
each committed and audited on its own. One request deletes at most 2,000 memories: when more
match, the response says `"remaining": true` and carries `next_cursor` — repeat the same request
with `"cursor": "<next_cursor>"` until `remaining` is `false`. The cursor is opaque; it resumes after
the last memory deleted, so memories the caller may not delete are not scanned again.
Allowed while the workspace is over its Free plan's capacity (`CAPACITY-001`).

**Response:**

```json
{ "status": "success", "dry_run": true, "matched": 120, "deleted": null }
```

With `"dry_run": false` the response carries `deleted`, `remaining` and `next_cursor` instead of `matched`
(a dry run always reports the full match count).

---

### POST /api/v1/memory/explore

Discover related memories through Neural Memory graph traversal using activation spreading.

**Request Body:**

```json
{
  "memory_id": "550e8400-e29b-41d4-a716-446655440000",
  "depth": 2,
  "min_weight": 0.5,
  "relation_types": ["related_to", "caused_by"]
}
```

**Parameters:**

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| `memory_id` | string (UUID) | Yes | Seed memory ID to start exploration |
| `depth` | integer | No | Max hops in graph (default: 2, max: 5) |
| `min_weight` | float | No | Min edge weight (default: 0.5, range: 0.0-1.0) |
| `relation_types` | array[string] | No | Filter by relation types |

**Response:**

```json
{
  "explored_memories": [
    {
      "id": "650e8400-e29b-41d4-a716-446655440001",
      "summary": "Neural network activation functions",
      "relation": "related_to",
      "weight": 0.85,
      "distance": 1
    }
  ],
  "total": 1
}
```

---

### POST /api/v1/memory/guardrails

Deterministically load a context's guardrail set — the REST twin of the MCP `load_guardrails` tool and `/pinned`'s sibling. The trusted-tier pinned set (`delivery_mode="always"`) plus the memories marked with `details.tool_trigger`, each list ordered `importance DESC, created_at ASC, id ASC` and capped on its own. Plain SQL: no ranking, no rerank. The stored patterns are returned as data and never run on the server. Contract and cache format: [MCP Tools › Tool guardrails](mcp-tools.md#tool-guardrails).

**Request Body:**

```json
{
  "context_id": "550e8400-e29b-41d4-a716-446655440000",
  "cap": 50
}
```

`cap` (1–1000, default 50) bounds `tool_triggered` only; the pinned list is bounded by the server's `pinned_load_cap`.

**Response:**

```json
{
  "status": "success",
  "format": 1,
  "version": "3f9c1a7b2d4e6f80",
  "pinned": [
    {
      "memory_id": "…", "summary": "…", "context_summary": "…", "type": "note",
      "importance": 0.9, "delivery_mode": "always", "tool_trigger": null,
      "source_type": "manual", "authored_by_caller": true,
      "created_at": "2026-09-01T00:00:00Z", "updated_at": "2026-09-01T00:00:00Z"
    }
  ],
  "tool_triggered": [
    {
      "memory_id": "…", "summary": "…", "context_summary": null, "type": "troubleshooting",
      "importance": 0.8, "delivery_mode": "on_recall",
      "tool_trigger": {"tool": "Bash|PowerShell", "on": "pre", "match": "gh pr merge\\b.*--delete-branch", "action": "inform"},
      "source_type": "manual", "authored_by_caller": true,
      "created_at": "2026-09-02T00:00:00Z", "updated_at": "2026-09-02T00:00:00Z"
    }
  ],
  "total_available": 2, "truncated": false, "cap": 50,
  "pinned_cap": 100, "pinned_total_available": 1, "pinned_truncated": false,
  "tool_triggered_total_available": 1, "tool_triggered_truncated": false
}
```

Errors: `422` for a malformed `context_id` or an invalid `cap`; a context the caller may not read is the uniform `404` `Context not found`.

Writes that add, change or remove `details.tool_trigger` (and any edit or delete of a memory that carries one) need context editor or above: `POST /remember`, `PATCH /{memory_id}` and the MCP write tools return `403` / `permission_denied` otherwise, and `DELETE /forget` skips the guardrail (`deleted_count: 0` by `memory_id`; a `query` sweep leaves it out of its count). Validation failures are `422` with `invalid details.tool_trigger: <code>: …`.

---

### GET /api/v1/memory/guardrails/digest

Render a context's tool guardrails for MCP clients without tool hooks — the export block a Codex cloud setup script writes into `AGENTS.md`, or a preview of the MCP server `instructions` this credential would receive. Same trusted-only read and agent-binding filter as `/guardrails`; summaries only, never `content`, `details` or patterns. Lane description: [MCP Tools › Server instructions](mcp-tools.md#server-instructions).

**Query parameters:**

| Parameter | Meaning |
|---|---|
| `context_id` (required) | Context UUID; malformed → `422` `context_id must be a valid UUID: …` |
| `target` | `export` (default) → `text/markdown`, the whole block; `instructions` → `text/plain`, exactly the `instructions` string the MCP endpoint serves this credential for this context. Anything else → `422` |
| `profile`, `tools`, `add_tools` | `target=instructions` only: the MCP URL's values, so the truncation suffix names the same tool the URL's `tools/list` shows |

**Response (`target=export`):**

```
<!-- kagura-memory:guardrails begin context=550e8400-e29b-41d4-a716-446655440000 tool_triggered_version=3f9c1a7b2d4e6f80 -->
- (3f9c1a7b) Squash-merge only after gh pr view --json headRefOid equals the pushed SHA.
- (a1b2c3d4) gh pr merge --delete-branch on a stacked parent closes the child PR; retarget the child first.
<!-- kagura-memory:guardrails end -->
```

Up to 20 entries, each summary flattened to one line and cut at 500 characters on a word boundary with `…`; the block is at most 12,000 characters including the markers, LF line endings, a trailing newline, exactly one begin and one end line (a summary containing `<!--` or `-->` is written as `<!- -` / `- ->`, so it can never forge a marker). When entries are left out the last content line is `(+N more: get_context_info(context_id))`. A context with no tool guardrails — or an external-tier context — is a `200` with an empty body: nothing to write (the Codex cloud recipe removes an earlier block on it).

Headers: `Content-Type: text/markdown; charset=utf-8` (`text/plain; charset=utf-8` for `instructions`), `Cache-Control: private, no-store`, `X-Content-Type-Options: nosniff`, `X-Kagura-Guardrails-Tool-Triggered-Version: <hash>` — `guardrail_version` over the tool-triggered items only, after the binding filter, over the whole set up to `guardrail_load_cap` rather than the rendered entries ([Shared cache format](mcp-tools.md#shared-cache-format-format-1)); never the bare `version`, which also covers the pinned list.

Errors: `422` for a malformed `context_id` or an unknown `target`; a context the caller may not read (unknown, other workspace, private non-creator, not a member) is the uniform `404` `Context not found`. Auth: API key or session, like `/guardrails`; a workspace-scoped key is confined to its workspace and an agent-bound key to its bindings.

The Codex cloud setup-script recipe that consumes this endpoint is in [MCP Client Setup › Codex cloud](mcp-clients.md#codex-cloud).

---

## Context APIs

### GET /api/v1/contexts

List all contexts in the current workspace. On an additional host profile: those of its workspace, with [fewer fields](#reading-on-a-host-profile).

**Response:**

```json
{
  "contexts": [
    {
      "id": "550e8400-e29b-41d4-a716-446655440000",
      "name": "my-project",
      "display_name": "My Project",
      "is_default": false,
      "is_private": true,
      "sleep_mode": "skip",
      "created_at": "2025-11-22T10:00:00Z"
    }
  ],
  "total": 1
}
```

---

### POST /api/v1/contexts

Create a new context.

**Request Body:**

```json
{
  "name": "my-project",
  "display_name": "My Project",
  "description": "Personal project notes",
  "is_private": true
}
```

`is_private: false` is refused with `409 WS-KIND-002` in a workspace of a host profile (#3395): `details.reason` is `fixed_setting` and `details.setting` `is_private`. At the plan's context limit the quota refusal answers first; the refusal comes before the check of the caller's role.

**Response:**

```json
{
  "id": "550e8400-e29b-41d4-a716-446655440000",
  "name": "my-project",
  "display_name": "My Project",
  "is_default": false,
  "is_private": true,
  "sleep_mode": "skip",
  "created_at": "2025-11-22T10:00:00Z"
}
```

---

### GET /api/v1/contexts/{context_id}

Get a single context by ID.

**Response:**

```json
{
  "id": "550e8400-e29b-41d4-a716-446655440000",
  "name": "my-project",
  "display_name": "My Project",
  "description": "Personal project notes",
  "is_default": false,
  "is_private": true,
  "is_public": false,
  "is_locked": false,
  "sleep_mode": "skip",
  "created_at": "2025-11-22T10:00:00Z",
  "updated_at": "2025-11-22T10:00:00Z"
}
```

---

### PUT /api/v1/contexts/{context_id}

Update a context. All fields are optional.

**Request Body:**

```json
{
  "display_name": "Renamed Project",
  "description": "Updated description",
  "sleep_mode": "edges_only"
}
```

**Parameters:**

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| `display_name` | string | No | Human-readable display name |
| `description` | string | No | Context description |
| `summary` | string | No | LLM-oriented context summary |
| `usage_guide` | string | No | The owner's notes on what the context holds and how it is organised (returned to AI clients as data, not instructions) |
| `is_private` | boolean | No | Privacy setting (owner-only) |
| `is_public` | boolean | No | Public API access flag (owner-only) |
| `resource_id` | string | No | Resource ID for public contexts (owner-only). Changing or clearing a context's resource ID (unpublishing clears it) revokes every token of the old ID, whoever minted it; so does deleting the context. Setting an ID no live context holds revokes any token still active on it. An ID a connector's resource of the workspace uses is refused like one another context holds (`400`) |
| `is_locked` | boolean | No | Lock to prevent deletion (owner-only) |
| `sleep_mode` | string | No | Sleep maintenance mode: `full`, `edges_only`, or `skip` (owner-only) |

A context that stores conversation turns, or still holds stored turns after the setting was turned off, stays private ([#3091](https://github.com/kagura-ai/memory-cloud/issues/3091)): a request that makes it shared (`is_private: false`) or public (`is_public: true`), or sets a `resource_id`, answers `409 RES-002` with `details.reason` `store_turns_on` ("Turn store_turns off first.") or `stored_turns_remain` (delete the stored turns or wait for their retention period). The context responses (list and detail) carry `store_turns` (boolean). See [Stored conversation turns](#stored-conversation-turns).

In a workspace of a host profile `is_private`, `is_public` and `resource_id` have fixed values (`true`, `false`, none) (#3395). A request that would set one of them to another value is refused as a whole with `409 WS-KIND-002`; `details.setting` names the first such setting and `details.settings` all of them. Sending the fixed value, or other fields only, is accepted.

**Response:**

```json
{
  "id": "550e8400-e29b-41d4-a716-446655440000",
  "name": "my-project",
  "display_name": "Renamed Project",
  "sleep_mode": "edges_only",
  "updated_at": "2025-11-22T10:30:00Z"
}
```

---

### DELETE /api/v1/contexts/{context_id}

Soft-delete a context. The context row is marked deleted (sets `deleted_at`) so it stops appearing in listings, but the record and its memories are retained for recovery / audit purposes.

**Response:** `204 No Content` (no response body)

---

### POST /api/v1/contexts/{context_id}/members

Give a workspace member a role in a shared context. Session only; the caller owns the context or is a workspace owner or admin.

**Request Body:**

```json
{
  "user_id": "member-user-id",
  "role": "editor",
  "extend_access_list": false
}
```

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| `user_id` | string | Yes | A member of the context's workspace |
| `role` | string | Yes | `owner`, `editor` or `viewer` |
| `extend_access_list` | boolean | No | Default `false`. When the member's (or viewer's) context access list does not include this context, add the context to that list in the same transaction. Workspace owner or admin only (`403` otherwise) |

A context role does nothing for a member whose context access list does not include the context (see [Concepts](concepts.md)). Without `extend_access_list` such an add answers `409`:

```json
{
  "error": "RES-002",
  "message": "This member's context access list does not include this context, so a context role would give them nothing. A workspace owner or admin can add it to the list by resending with extend_access_list=true, or edit the member's context access first.",
  "details": {
    "reason": "context_not_in_access_list",
    "user_id": "member-user-id",
    "context_id": "550e8400-e29b-41d4-a716-446655440000"
  }
}
```

A context member row the member already holds but whose list does not reach the context (it grants nothing and is hidden from the context member list) is handled the same way: `409` without the flag; with it the list is extended and that row is kept at the requested role. Only a row that already grants the context answers `400` (already a context member).

**Response:** `201 Created` with `user_id`, `role`, `added_at` and `access_list_extended` (`true` when the context was added to the member's list).

---

### GET /api/v1/contexts/{context_id}/never-delivered-count

How many of the caller's own memories in the context were never delivered ([#3022](https://github.com/kagura-ai/memory-cloud/issues/3022)): memories of the caller and of accounts linked to the caller, created more than 180 days ago, whose content no recall returned and no `reference` read, with no earlier use (access count, reference count and last use all empty). Pinned memories, time memories, tool guardrails, memories indexed from a connected source, memories carrying an exempt tag, every memory of a public context and a memory that superseded an older one are not counted. This is the number on the context's Overview tab. Session only.

**Response:**

```json
{
  "count": 12,
  "older_than_days": 180,
  "exempt_tags": ["status:open"]
}
```

| Field | Description |
|-------|-------------|
| `count` | Never-delivered memories of the caller in this context; `0` in a public context |
| `older_than_days` | The age threshold applied (a fixed server default) |
| `exempt_tags` | Tags that keep a memory out of the count (exact match, sorted): the API service's `SLEEP_ARCHIVE_EXEMPT_TAGS` |

The count is computed on every request (nothing caches it) and is served while the workspace is over its capacity, like the memory list. Errors: `401` without a session; `403` for any bearer credential (API key, workspace-scoped or agent-bound key, connector key, OAuth access token); the uniform `404` `Context not found` for a context the caller may not read.

**Programmatic equivalent:** `GET /api/v1/memory/list?context_id=<id>&never_delivered=true&limit=1` returns the same number as `total` (and the memories themselves without `limit=1`), and so does the MCP `list` tool with `filters={"never_delivered": true}`. `never_delivered=true` needs `context_id` (`422` `never_delivered needs context_id` without it) and ANDs with `q`, `tags`, `type` and `scope`; under it a shared context lists the caller's own memories only.

### GET /api/v1/contexts/{context_id}/search-config/diagnosis

What the context holds, as counts, to help choose its search settings ([#3101](https://github.com/kagura-ai/memory-cloud/issues/3101)). Read-only: it suggests nothing and changes no setting. This is the "Search diagnosis" card under the context's search settings in the web UI (Settings tab, shown to workspace owners and admins).

**Response:**

```json
{
  "context_id": "550e8400-e29b-41d4-a716-446655440000",
  "memories": 1240,
  "origins": {"remembered": 900, "resource": 300, "turn": 40},
  "types": [{"type": "note", "count": 700}, {"type": "document", "count": 300}],
  "other_types": {"types": 4, "count": 240},
  "not_embedded": 3,
  "text_sample": {"rows": 200, "limit": 200, "content_chars": 500, "cjk": 61, "code_like": 88}
}
```

| Field | Description |
|-------|-------------|
| `memories` | Live memories of the context (stored conversation turns and memories not indexed yet included) |
| `origins.turn` | Stored conversation turns (`source` `conversation_turn`) |
| `origins.resource` | Memories indexed from a connected source: `source` `resource_ingest`, or `source_type` `connector` (a memory the indexer took over keeps its earlier `source`) |
| `origins.remembered` | Every other memory: written by a client (`remember`, the REST API, imports and the like) |
| `types` | The ten most common memory types, by count (descending), then by type name |
| `other_types` | How many further types there are (`types`) and how many memories they hold (`count`) |
| `not_embedded` | Memories whose embedding has not succeeded (waiting, in progress or failed). The search index holds a memory's dense and keyword vectors together, so search finds no new such memory yet; an edited one waiting for its new embedding is still found by its earlier text |
| `text_sample.rows` | Memories sampled: the `limit` most recent memories not from a connected source (fewer when the context holds fewer) |
| `text_sample.limit` | The sample size, 200 |
| `text_sample.content_chars` | How much content is read per memory: its summary and the first 500 characters of its content |
| `text_sample.cjk` | Sampled memories with kana or kanji: the text whose keyword tokens are Japanese normalized forms, with readings. Chinese text counts too |
| `text_sample.code_like` | Sampled memories with at least one code-like token: an ASCII run of letters and digits, joined by `-`, `_`, `.` or `/`, at least 3 characters long, that mixes letters and digits (`RTX4090`, `gpt-4o`, `v0.193.0`) or holds an `_` (`user_id`). Dates and date-times (`2024-12-04`, `2024-12-04T10:00:00Z`) are not counted. A memory counts once however many such tokens it has |

Memories from a connected source are left out of the sample: their content is the source's document as JSON and their summary is generated, so they would count as code-like by construction. Shares are the client's to compute (`count / memories`, `cjk / rows`). Recall confidence and which side of a hybrid search found a result are not recorded, so the diagnosis does not give them.

Session only, context editor or above (workspace owners and admins included). In a private context it counts the caller's own memories (and those of accounts linked to the caller). The counts are computed on every request (nothing caches them), in two statements read a moment apart, so a write in flight can make them differ by one; the read is served while the workspace is over its capacity. Errors: `401` without a session; `403` for any bearer credential (API key, OAuth access token) and below context editor; the uniform `404` `Context not found` for a context the caller may not read; `503` `search_diagnosis_timeout` ("The search diagnosis took too long. Try again later.") when a statement runs longer than 5 seconds.

### Lane picker decisions (#3245)

What Sleep's experimental lane picker ([sleep-maintenance.md](sleep-maintenance.md#phase-42--lane-select-3245-experimental)) decided about the caller's memories in a context, and taking its picks back. The picks are also taken back, in the same transaction, wherever the context stops being private to its creator: made shared or public, given a `resource_id`, made a connector's write target, or given a share key ([Share keys](#share-keys-apiv1configshare-keys)). While a Sleep run of the context holds picks or picked rows it has not committed, each of those requests answers `409 RES-002` with `Retry-After` at once (it holds the workspace row and does not wait), and the revert below after waiting at most half a second; nothing is changed (send it again; the answer repeats until the run commits). Session or API key; both routes need the person's own credential: an agent-bound key, a key someone else issued for the holder and a connector key get `403` `AUTH-101`. Rows of the caller's own memories only; no memory text. Both work whatever `SLEEP_EXPERIMENTAL_JOBS_ENABLED` says.

#### GET /api/v1/contexts/{context_id}/lane-decisions

Read access to the context; served while the workspace is over its capacity. Query: `state` (`judged`, `picked`, `asked`, `confirmed`, `declined`, `expired`, `withdrawn`), `report_id` (a Sleep report that judged or applied the row), `limit` (1-200, default 50), `cursor` (`next_cursor` of the previous page). Oldest first.

```json
{
  "decisions": [
    {"decision_id": "...", "memory_id": "...", "state": "picked", "p": 0.93, "reason": "constraint",
     "memory_type": "fact", "prior_type": "preference", "judged_at": "2026-12-19T02:00:00Z",
     "judged_report_id": "...", "judge_model": "...", "prompt_version": 1,
     "applied_at": "2026-12-19T02:00:01Z", "applied_report_id": "...", "answered_via": null}
  ],
  "next_cursor": null
}
```

`p` is the model's probability that the memory states a standing fact the user stated about themself; `reason` a closed code (`constraint`, `risk`, `preference`, `circumstance`, `event_or_task`, `temporary`, `not_about_user`, `unclear`). `declined`: the person retyped a pick back (never picked again); `withdrawn`: taken back (not picked again until the text changes).

#### POST /api/v1/contexts/{context_id}/lane-decisions/revert

The editor role on the context; refused while the workspace is over its capacity. Body (optional): `{"include_relayed": false}` (`true` also takes back a yes a client relayed). Every Sleep pick of the caller's memories in the context gets its old type back (version + 1, a revision with writer `api` by the caller, marked `lane_revert` in its `prior`: `rollback_session` neither reverses it nor counts it as another writer's change), a forgotten one included, and its ledger row becomes `withdrawn`; a memory the person retyped since keeps its type and its ledger row becomes `declined`. The vector payloads are patched after the commit (a failed patch re-queues the memory for embedding). Response: `{"reverted": 2, "kept": 0}` (`kept`: relayed yes answers left). Open questions are withdrawn too.

### Lane questions (#3245)

Sleep's questions about the caller's memories (job 2, the search config's `sleep_lane_questions`, experimental; [sleep-maintenance.md](sleep-maintenance.md#questions-3245-job-2-experimental)): the web UI's twins of the MCP tool [`lane_questions`](mcp-tools.md#lane_questions). Session or API key, with the person's own credential (an agent-bound key, a key someone else issued for the holder and a connector key get `403` `AUTH-101`, reason `own_credential_required`); questions about the caller's own memories only; both refused while the workspace is over its capacity (the items carry memory text; an answer retypes a memory). While `SLEEP_EXPERIMENTAL_JOBS_ENABLED` or the context's `sleep_lane_questions` is off the list is empty and every answer is `not_open`; while the context is not private to the caller with the lane on, the list is empty and every answer is `not_private`; while it is feed-managed (`feed` or `stopping`), the list is empty and every answer is `not_writable`.

#### GET /api/v1/contexts/{context_id}/lane-questions

Read access to the context. The open questions, most valuable first (the memory's use times how unsure the judgement is), at most 10. `question` is a fixed sentence in the person's UI language and `about` the first 160 characters of the memory's summary, read when the list is; nothing model-written.

```json
{
  "questions": [
    {"memory_id": "...", "question": "Is this a lasting fact about you that should always be kept in mind?",
     "about": "The user may be vegetarian", "asked_at": "2026-12-19T02:00:00Z", "expires_at": "2027-01-18T02:00:00Z"}
  ],
  "count": 1
}
```

#### POST /api/v1/contexts/{context_id}/lane-questions/answers

The editor role on the context. Body: `{"answers": [{"memory_id": "...", "answer": "yes"}], "confirmed_by_user": true}` (1 to 10 answers; a repeated memory counts once). Without `confirmed_by_user: true` nothing is recorded. Either answer is taken only while the context is still private to the caller with the lane and the questions on, the caller can write there and the context is not feed-managed (a no too: `not_writable`). A yes retypes the memory to `fact` (version + 1, one revision, `updated_at` unchanged) only while no agent binding's type filter reads the memory differently as `fact` and the lane has room under its caps; a no is recorded as `declined` and never asked again. Each answer locks the memory and its ledger row without waiting, and waits at most half a second on any other lock; a yes also holds the context's pick lock exclusively, so two yeses never fill one free row. A yes given in a browser session is firm (`answered_via` `web`; the revision is the person's, writer `api`): Sleep never takes it back. One sent with an API key or an OAuth token is relayed (`rest`; the revision is Sleep's, writer `sleep`): Sleep takes it back when the lane is over a cap (after its own picks) or the context stops being private, and `lane-decisions/revert` with `include_relayed` does. Response: `{"answered": [{"memory_id": "...", "answer": "yes", "status": "recorded"}]}`; `status` is `recorded`, `unconfirmed`, `not_open` (no open question about the memory: answered, expired, its text changed, its embedding failed, or the job is off), `no_room` (the question stays open), `busy` (a Sleep run holds the memory or a row the yes writes, another yes in the context is being recorded, or the memory is waiting for a re-embed: nothing is written and the question stays open; send it again), `binding_type_filter`, `not_private`, `not_writable` or `failed`. The response reports the answers once they are committed; the vector payload of a memory a yes retyped is patched after that, best effort (a row lock waited on for at most half a second; the re-embed the yes queued rewrites the payload if the patch did not run).


### Stored conversation turns

A context's `store_turns` setting ([#3091](https://github.com/kagura-ai/memory-cloud/issues/3091), off by default) lets connected clients store whole conversation turns as memories of type `conversation`. What the setting does, the block clients read and the hook contract are in the [MCP tools reference](mcp-tools.md#stored-conversation-turns). Session or API key (an agent-bound key cannot change it), like the search-config routes. Turning it on needs a web session ([#3104](https://github.com/kagura-ai/memory-cloud/issues/3104)): an API key or an OAuth access token can read it and turn it off, not on.

#### GET /api/v1/contexts/{context_id}/store-turns

Read access to the context (viewer or above; the uniform `404` otherwise). Served while the workspace is over its capacity.

```json
{
  "enabled": false,
  "send": false,
  "reason": "off",
  "type": "conversation",
  "retention_days": 30,
  "turn_retention_days": null,
  "retention_default_days": 30,
  "tombstone_grace_days": 7,
  "changed_at": null,
  "changed_by": null,
  "turn_count": 0,
  "unjudged_count": 0,
  "unjudged_hold_days": 7,
  "can_change": true,
  "disabled_reason": null,
  "can_turn_off": true,
  "notice": "Turning this on stores every conversation turn ...",
  "notice_version": "3",
  "also_changed": []
}
```

| Field | Description |
|-------|-------------|
| `enabled` | The stored setting |
| `send` | Enabled and effective: a client sends turns now |
| `reason` | Why `send` is false: `off`, `deployment` (the deployment does not store turns or run the user-fact mark) or `plan` (the workspace's plan does not include the mark, where the deployment makes it a plan feature); `null` when `send` is true |
| `type` | The memory type a client sends a turn as (`conversation`) |
| `retention_days` | The effective retention period in days |
| `turn_retention_days` | The context's own period, `null` for the deployment default |
| `retention_default_days`, `tombstone_grace_days` | The deployment's `TURN_RETENTION_DAYS` and `TURN_TOMBSTONE_GRACE_DAYS` |
| `changed_at`, `changed_by` | The last change of the setting (either direction) and who made it; `changed_by` is `null` after a hand-over |
| `turn_count` | Live stored turns in the context |
| `unjudged_count` | Of those, turns the user-fact mark has not judged yet ([#3098](https://github.com/kagura-ai/memory-cloud/issues/3098)). A daily job judges such turns where the mark runs for the context; the count does not say that it will |
| `unjudged_hold_days` | The deployment's `TURN_UNJUDGED_HOLD_DAYS`: days past the retention period a turn not judged yet is kept where the mark runs for the context; `0` = removed at the period. The notice names it |
| `can_change` / `disabled_reason` | Whether this caller could turn it on now, and why not: `permission`, `deployment`, `not_private`, `share_key`, `plan`, `mark_off` or `web_session` (the caller may, but only from a web session: an API key or an OAuth access token cannot turn it on) — the first failing check; read without locks, the `PUT` decides again |
| `can_turn_off` | Whether this caller could turn it off: the owner role, or the person whose private context it is whatever their workspace role ([#3104](https://github.com/kagura-ai/memory-cloud/issues/3104)) |
| `notice`, `notice_version` | The notice to show before turning it on, and the version to send back as `ack` (version `3` since [#3104](https://github.com/kagura-ai/memory-cloud/issues/3104)) |
| `also_changed` | `PUT` only: other settings the call changed (`user_facts_lane` when turning on turned it on) |

#### PUT /api/v1/contexts/{context_id}/store-turns

Turn the setting on or off, or set the context's retention period. The context owner or a workspace owner/admin (for a private context, its creator or an account linked to the creator), with a user credential. Turning it on needs a web session. Blocked while the workspace is over its capacity, except a body that only turns it off (`{"enabled": false}`), which is served then too and is also accepted from the person whose private context it is when their workspace role is viewer.

```json
{"enabled": true, "ack": "3"}
```

| Field | Type | Description |
|-------|------|-------------|
| `enabled` | boolean | Turn it on or off |
| `ack` | string | The `notice_version` of the notice shown; required to turn it on |
| `turn_retention_days` | integer or null | 1 to 365; `null` resets it to the deployment default |

At least one of `enabled` / `turn_retention_days` (`422` otherwise; unknown fields are `422` too). Turning it off and changing the retention period need no `ack`. Turning it on also turns the context's `user_facts_lane` on. Sending the stored value changes nothing. Every change writes an audit row (`context.store_turns_enabled`, `context.store_turns_disabled` or `context.turn_retention_changed`) and an operation-history `context.updated` event. The response is the `GET` body with `also_changed`.

Refusals, in the order the checks run (nothing is written):

| Status | Code | `details.reason` / gate | When |
|--------|------|-------------------------|------|
| `404` | `RES-001` | — | The caller cannot reach the context |
| `403` | `AUTH-101` | — | Not the context owner or a workspace owner/admin, or an agent credential |
| `403` | `AUTH-101` | — | Turning it on with an API key or an OAuth access token: the message names the web setting |
| `403` | `FEAT-001` | `gate: "deployment"`, `feature: "store_turns"` | The deployment does not store turns, or does not run the user-fact mark |
| `409` | `RES-002` | `store_turns_private_only` | The context is shared or public, has a `resource_id`, is not of trust tier `trusted`, or is a connector's destination |
| `409` | `RES-002` | `store_turns_share_key` | A live share key is bound to the context (revoke it first) |
| `403` | `FEAT-001` | `gate: "plan"`, `feature: "user_fact_mark"` | The deployment makes the mark a plan feature and the workspace's plan lacks it |
| `409` | `RES-002` | `store_turns_mark_off` | The context's `user_fact_mark` is `off` |
| `409` | `RES-002` | `store_turns_notice_required` | `ack` is missing or not the current version; `details` carry `notice` and `notice_version` |

#### The turn pool, the memory list and the other refusals

- **Plan.** `GET /api/v1/workspaces/{workspace_id}/plan` carries `turn_memory_count` (live stored turns, not in `usage.memories`), `quotas.turn_memory_limit`, `quotas.turns_per_day` and `store_turns_available` (whether the deployment stores turns). A write refused by the pool answers `429 QUOTA-001` with `quota_type: "turn_memories"` (`current`, `limit`, `remedies`) or `"turns_per_day"` (`current`, `limit`, `used_today`, `requested`, `resets_at`).
- **Memory list.** `GET /api/v1/memory/list` leaves stored turns out, with and without `context_id`. `include_turns=true`, or a `type` filter naming `conversation`, lists them; `include_turns` must be a boolean (`422`).
- **A turn write** to a context whose setting is on but paused answers `403 FEAT-001` with `details.store_turns_paused` (`deployment` or `plan`); one that met a concurrent turn-off answers `409 RES-002` with `reason: "store_turns_changed"`. Nothing was stored in either case.
- **Guards.** While the setting is on, a search-config update that turns `user_facts_lane` off or sets `user_fact_mark` to `off` answers `409 RES-002` with `reason: "store_turns_on"` (a reset keeps both). While it is on or stored turns remain: making the context shared or public or setting a `resource_id` (`PUT /api/v1/contexts/{id}`), minting a share key for it, choosing it as a connector's destination and merging it answer `409 RES-002` with `reason` `store_turns_on` or `stored_turns_remain`.

---

## Daily creation limit resets

Where the deployment offers them (`DAILY_LIMIT_RESET_COUNT` above 0, [deployment](deployment.md#daily-creation-limit-resets-3260); off by default), a newly registered account has a few resets of the daily creation limit (`memories_per_day`) of the workspaces it owns on a listed plan, during the first `DAILY_LIMIT_RESET_DAYS` days after its registration, to the end of the UTC day on which they end ([#3260](https://github.com/kagura-ai/memory-cloud/issues/3260)). The count is the workspace owner's, across every workspace they own or have owned: a use by an admin counts on the owner's account, deleting and re-creating a workspace starts no new count or window, and after an ownership transfer the workspace follows the new owner's window and count.

### POST /api/v1/workspaces/{workspace_id}/daily-limit-resets

Uses one of the workspace owner's resets: the current UTC day's allowance of this workspace grows by `DAILY_LIMIT_RESET_AMOUNT` creations, for today only. No body. Browser session only (an API key or OAuth token gets `403`), owner or admin of the path workspace (`403` `AUTH-101` otherwise, also when the caller's role was lowered or their membership removed while the request was processed; nothing is spent); `403` `SLOT-001` for a slot-suspended workspace, `403` `CAPACITY-001` while it is capacity-locked; `401` `SYSADMIN-005` when the caller's account was erased or deleted after the request was authorized (nothing is spent or recorded). The plan's memory limit still applies; stored conversation turns keep their own daily limit.

Answer `200`: `{"resets_left", "resets_total", "amount", "expires_at", "memories_per_day", "memories_created_today"}` (`memories_per_day` is today's allowance after the use). Refused with `409` `RESET-001`, `details.reason`:

| `reason` | Meaning |
|----------|---------|
| `not_offered` | No resets for this workspace (the deployment does not offer them, or not on its plan, or its tier cannot create memories, or it is a workspace of a host profile, or its owner's account is not found). |
| `window_ended` | The UTC day on which the `DAILY_LIMIT_RESET_DAYS` days after the workspace owner's registration end is over; `details.expires_at` (23:59:59 UTC of that day). |
| `none_left` | The owner has used every reset, in this or another workspace they own or have owned (also the answer of a concurrent use in another of their workspaces that lost the last reset). |
| `not_at_limit` | Today's creations (`details.used_today`) have not reached today's allowance (`details.limit`), so a reset would add nothing yet. Also the answer of a second concurrent use for the same reached limit, and of a use whose UTC day ended while it was processed (the numbers are then the new day's). |
| `over_limit` | Today's creations (`details.used_today`) are already one amount or more above today's allowance (`details.limit`, for example after it dropped during the day), so a reset would add nothing usable today. |
| `memory_limit_reached` | The workspace is at its total memory limit (`details.memory_count`, `details.memory_limit`): every write is refused by that limit first, so a reset would add nothing. |

The plan, today's allowance, the memory count, the caller's role and the UTC day are read again once the use holds the workspace row and the `users` rows it updates or records, so a plan or add-on change, a memory write, a role change or midnight UTC that comes first decides the answer (a plan no longer listed: `not_offered`; a changed allowance: the at-limit rule on the new one).

Each use writes an operation-history event `workspace.daily_limit_reset` (target the workspace, `count` the amount) and an audit row `workspace.daily_limit_reset_used`. `GET /api/v1/workspace/usage/current` (whose `workspace_id` names the workspace the answer is for, the caller's current one) reports `daily_limit_resets` (`resets_left`, `resets_total`, `amount`, `expires_at`, `extra_today`, `can_use`; `expires_at` is the window's last second, 23:59:59 UTC of its last day, the same in the `200` above) only while the workspace's owner is inside their reset window and the workspace is on a listed plan (also with `resets_left` 0), and `plan.memories_per_day` includes the resets used today. `can_use` is true when this route would accept a use now: a reset is left, the workspace is not capacity-locked and is below its total memory limit, and today's creations are at today's allowance (reached, and less than one amount above it). While the owner is inside their window, the daily-limit refusal (`429` `QUOTA-001`, `quota_type: "memories_per_day"`) adds `details.resets_left` and `details.reset_hint`. The hint names this route only when it would accept a use; a request refused below the allowance (a batch larger than what is left today) is told how many creations remain today instead.

## Workspace Member APIs

A member's **context access list** (`allowed_context_ids`) decides which contexts a member or viewer reaches ([concepts](concepts.md#workspace)):

| Role | Not set (`null`) | Empty (`[]`) | A list |
|------|------------------|--------------|--------|
| **Owner / Admin** | Every context (the list is ignored) | Every context | Every context |
| **Member** | No context until one is assigned | No context | Exactly these contexts |
| **Viewer** | Every shared context | No context | Exactly these contexts |

A private context stays open only to its creator, whatever the list says, and the list is kept when the member's role changes. Every id in a list must be a live context of the workspace: an id of another workspace, a deleted context or an unknown id is `400` `Invalid context IDs: [...]`, and two spellings of one id are stored once.

The endpoints below accept a session admin or owner, or a **workspace-owner API key** (#1164, #2326; a key bound to another workspace gets `404`, an admin's key `403`, and a deployment can switch owner-key member management off). OAuth access tokens are refused with `403`. A change made with an API key is written to the audit log.

**Workspaces of a host profile (Issue #3396).** A workspace of a host profile (`kind` = `profile`) belongs to its owner alone. Adding a member, creating or accepting an invitation, changing a member's role, transferring ownership (by the owner, by an administrator, by approving a force-transfer request, or while deleting a user), deleting the workspace, creating a share key, a resource token or a connector, and registering an agent all answer `409` `WS-KIND-001` with `details.reason` = `workspace_kind` and `details.action` naming the operation: `member_add`, `invitation_create`, `invitation_accept`, `member_role_change`, `ownership_transfer`, `workspace_delete`, `share_key_create`, `resource_token_create`, `connector_create`, `agent_register` or `api_key_create` (an API key for the workspace or one of its contexts, while `HOST_PROFILES` lists an entry). The `409` comes before the plan and seat checks. On a default host the access check comes first: the owner gets `403` `AUTH-101`, or `404` for a context, like an account that is no member (Issue #3423), and a system administrator, service authentication and a person who accepts an invitation get the `409`. An MCP connection on a default host does not work in such a workspace. Renaming the workspace and switching to it answer `403` there too, and it is in no workspace list. An account erasure deletes the workspace with its owner's account; while another member is in it, confirming the erasure answers `409` `ERASURE-005`, and a run that finds one ends as failed. Remove the other member, then confirm again (after a failed run, file a new erasure request): a transfer or a role change is refused. Such a workspace is created when an account signs in on that profile while it is enabled ([Trying a host profile outside production](deployment.md#trying-a-host-profile-outside-production-issue-3421)).

**Billing and feed set-up of such a workspace (Issue #3394).** The routes below answer `409` `WS-KIND-001` too; nothing is written. `details.reason` is `workspace_kind`, except on the two synchronization routes, whose body carries no `details`.

| Route | `details.action` | Notes |
|-------|------------------|-------|
| `POST /api/v1/billing/handoff` | `billing_handoff` | For the owner. The refusal does not count against the rate limit. A caller who is not the owner gets `403` as before. |
| `PUT /internal/workspaces/{workspace_id}/plan` | `plan_change` | A paid plan pushed to a soft-deleted workspace stays `404`. |
| `PUT /internal/workspaces/{workspace_id}/integration-entitlements`, `PUT /internal/workspaces/{workspace_id}/billing-snapshot` | `billing_entitlement_change` | Every snapshot, one without a plan included. No receipt is stored, so a repeated delivery gets the same answer. |
| `POST /api/v1/workspaces/{workspace_id}/sync-billing-handoffs`, `POST /api/v1/workspaces/{workspace_id}/sync-authorizations` | not returned | For the owner. The body is `{"error": "WS-KIND-001"}`, the error form of the synchronization controls. A caller who is not the owner gets `404` as before. |

The operator routes are under [Workspace plans](#workspace-plans).

### POST /api/v1/workspaces/{workspace_id}/members

Add an existing user as a member. An API key cannot assign `owner` (`422`).

**Request Body:**

```json
{
  "user_id": "user-123",
  "role": "member",
  "allowed_context_ids": ["550e8400-e29b-41d4-a716-446655440000"]
}
```

`allowed_context_ids` is optional: left out or `null`, the list is not set (the table above; a member then reaches no context until one is assigned). Unlike an invitation, which requires at least one context for a member or viewer, a direct add does not require a list.

**Response:** `201 Created`

```json
{
  "user_id": "user-123",
  "role": "member",
  "joined_at": "2026-11-04T10:00:00Z",
  "allowed_context_ids": ["550e8400-e29b-41d4-a716-446655440000"]
}
```

---

### PUT /api/v1/workspaces/{workspace_id}/members/{user_id}/context-access

Replace a member's context access list.

**Request Body:**

```json
{
  "allowed_context_ids": ["550e8400-e29b-41d4-a716-446655440000"]
}
```

`null` clears the list (not set), `[]` gives no context.

**Response:**

```json
{
  "status": "ok",
  "user_id": "user-123",
  "allowed_context_ids": ["550e8400-e29b-41d4-a716-446655440000"]
}
```

---

### GET /api/v1/workspaces/{workspace_id}/members/{user_id}/context-access

A member's context access list and the contexts it can be given: every live shared context of the workspace plus the member's own private contexts (including those of an account linked to the member, `is_own_private`), ordered by name. Another member's private context is never listed. A read: nothing is written to the audit log. `404` when `user_id` is not a member of the workspace. Set the list with `PUT` on the same path.

**Response:**

```json
{
  "user_id": "member-user-id",
  "role": "member",
  "allowed_context_ids": ["550e8400-e29b-41d4-a716-446655440000"],
  "contexts": [
    {
      "id": "550e8400-e29b-41d4-a716-446655440000",
      "name": "team-notes",
      "display_name": "Team Notes",
      "summary": null,
      "is_private": false,
      "is_own_private": false
    },
    {
      "id": "6fa459ea-ee8a-4ca4-894e-db77e160355e",
      "name": "drafts",
      "display_name": null,
      "summary": null,
      "is_private": true,
      "is_own_private": true
    }
  ]
}
```

### POST /api/v1/workspaces/{workspace_id}/members/{user_id}/credentials/api-key/regenerate

Session only. `key_id` (query, `akey_…`) selects the key; without it the member's newest active workspace key.

- **Your own key** (`user_id` is you): the key is revoked and a replacement with the same name, bindings, default context and expiry is returned once: `{"status": "regenerated", "key": "kagura_…", "key_prefix": "…", "key_id": "akey_…"}`.
- **Another member's key** (the workspace owner for an admin, member or viewer; an admin for a member or viewer): the key is revoked and **no key is issued**. A key acts as its owner, so a secret is never minted for someone else: `{"status": "revoked", "key": null, "key_prefix": "…", "key_id": "<the revoked key>"}`. The member creates a new key themselves. A slot suspension does not block this. The member is emailed that the key was revoked and by whom.

A connector's key is `422` either way (rotate it through its connector).

### POST /api/v1/workspaces/{workspace_id}/members/{user_id}/credentials/oauth/regenerate

The same rule for the member's OAuth app in the workspace: for your own app a new secret is returned once (`{"status": "regenerated", "client_secret": "…", "client_id": "…"}`); for another member's app the current secret stops working, nothing is returned (`{"status": "revoked", "client_secret": null, "client_id": "…"}`) and the member generates a new secret themselves. In the same transaction the app's grants end: its pending authorization and device codes are deleted and every access and refresh token it was issued is revoked, so clients connected through the app must connect again. Regenerating your own secret leaves the app's tokens as they are.

---

## Agent Control Plane APIs (v0.49.0 preview)

Agents are workspace-scoped registry resources, not principals. Registry and binding mutations require workspace `Owner` or `Admin`. Agent-bound member keys keep their existing RBAC ceiling; bindings are purely subtractive.

| Endpoint | Purpose |
|---|---|
| `POST /api/v1/agents` | Register an agent (`active`, `enforce` by default) |
| `GET /api/v1/agents` | List registered agents |
| `GET /api/v1/agents/{agent_id}` | Get one agent |
| `PATCH /api/v1/agents/{agent_id}` | Update metadata, lifecycle status, or enforcement mode |
| `DELETE /api/v1/agents/{agent_id}` | Permanently delete the agent and cascade agent-bound keys; prefer `status="retired"` operationally |
| `POST /api/v1/agents/{agent_id}/bindings` | Add a context binding |
| `GET /api/v1/agents/{agent_id}/bindings` | List bindings |
| `PATCH /api/v1/agents/{agent_id}/bindings/{binding_id}` | Update read/write/default policy |
| `DELETE /api/v1/agents/{agent_id}/bindings/{binding_id}` | Remove a binding |
| `POST /api/v1/agents/{agent_id}/bootstrap` | Compose context info, pinned, optional trusted recall, upcoming, and state for session start |

A binding created or updated with an `allowed_memory_types` that answers differently for a Sleep lane pick's old type and for `fact` takes that pick back in the same request ([#3245](https://github.com/kagura-ai/memory-cloud/issues/3245), [Sleep Maintenance](sleep-maintenance.md)); while a Sleep run of the context holds such picks uncommitted it answers `409` (`RES-002`) with `Retry-After` and writes nothing.

Owner-provisioned member keys are minted through `POST /api/v1/workspaces/{workspace_id}/members/{user_id}/credentials/api-keys`; supplying `agent_id` attaches the registered agent. Such a key is issued by the owner, not by the member: it acts as the member but never reaches the member's private contexts (in `shadow` and `enforce` mode alike; a binding to one grants nothing), creates no context, mints no keys and manages nothing in the workspace. The member's credential list marks it `issued_by_other: true`. Agent-bound keys for `suspended` or `retired` agents fail verification. In `enforce` mode, requests to unbound contexts use the same not-found shape as inaccessible contexts.

For registered ranking evaluations, the optional `recall_evaluation` object accepts a
deterministic `seed`, an exact `exploration_floor`, and `candidate_pool_k` (1–100, at least
`recall_k`). The successful recall component then adds identity-only
`selection_probabilities` for the complete authorized trusted candidate pool and a stamped
`selection_policy`. Ordinary bootstrap clients are unchanged when the object is omitted;
component errors never include this evidence.

The bootstrap reply is held to `max_chars` characters (default 20,000, range 10,000–100,000):
over budget, `context_summary` is left out first (`context_summary_omitted: true`), then the
pinned, recall and upcoming lists are cut from the end, each flagged `truncated: true`.
`pinned_cap` defaults to 20 here, and the state component is the first `get_state` page
(`has_more` / `next_cursor`). Recall results are the MCP `recall` tool's `verbosity="full"`
items: an empty `context_summary`, `tags`, `superseded_by` or `contradicts` is absent, not
`null` / `[]`. Unlike `recall`, a bootstrap row never carries `supersede_candidate` or
`observed_weekday` (#2689: this REST response stays as it was); like it, a row
carries `folded: {count, memory_ids}` when judge-verified older versions were folded under it. See [the bootstrap contract](design/agent-bootstrap-contract.md).

> **Preview boundary:** `allowed_memory_types` and `allowed_source_types` are enforced per read-lane row as of [#1299](https://github.com/kagura-ai/memory-cloud/issues/1299) (`null` = all, `[]` = deny-all) on the memory-read lanes (recall, reference, forget, explore, load_pinned, upcoming) for enforce-mode agents — `reference` with a `version` is judged on that version's type as well as the live one ([#2116](https://github.com/kagura-ai/memory-cloud/issues/2116)); shadow mode records `would_deny` without filtering. REST and MCP accept W3C `traceparent` and baggage keys `gen_ai.agent.id`, `gen_ai.conversation.id` (or `session.id`), and `kagura.agent.run.id`; invalid advisory values are dropped and credential-bound agent identity always wins. Server-side span export is not part of P0. The append-only `memory_access_events` table and writer cover bootstrap, load-pinned, feedback, recall, reference, remember, update, and forget emission with binding deny capture.

---

## Agent State APIs

A per-context key→value scratch lane for autonomous agent loops (current task, plan step, cursor). Stored in a dedicated `agent_states` table — **structurally excluded from `recall()`** so it never pollutes semantic search. Part of the [Agent Memory Substrate](concepts.md#agent-memory-substrate). Reads require `Viewer`; writes require `Editor`.

### PUT /api/v1/contexts/{context_id}/state/{key}

Set (upsert) a state value under a key.

**Request Body:**

```json
{
  "value": {"step": 3, "plan": "refactor auth"},
  "ttl_seconds": 3600
}
```

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| `value` | any (JSON) | Yes | Arbitrary JSON value to store |
| `ttl_seconds` | integer | No | Time-to-live; clamped server-side to a 30-day max. Omit for no expiry |

**Response:** `{ "key": "<key>" }`

### GET /api/v1/contexts/{context_id}/state/{key}

Get one key's live value. Expired entries are reaped lazily and reported as not found.

**Response:** `{ "key": "<key>", "value": <json> }`

### GET /api/v1/contexts/{context_id}/state

List all live state entries for the context.

**Response:** `{ "states": { "<key>": <json>, ... }, "count": 2 }`

### DELETE /api/v1/contexts/{context_id}/state/{key}

Delete one entry.

**Response:** `{ "key": "<key>" }`

---

## Measurement APIs

The numeric series of a context (written with the `record_measurement` MCP tool, or with a memory: [Observations with a memory](#observations-with-a-memory)), kept apart from memories and never returned by `recall()`. The three routes are the REST companions of the `list_measurement_metrics`, `list_measurements` and `recall_series` MCP tools. All require `Viewer`; it is checked on every request, before the arguments and the cursor are read. A context the caller cannot read is `404`, whatever the arguments.

**Observations of a memory** ([#3345](https://github.com/kagura-ai/memory-cloud/issues/3345)). An observation stored with a memory carries its `memory_id`; one from `record_measurement` is standalone (`null`), as is every observation from before this release: no link is inferred. An attached observation is read only while the caller can read its memory now. It leaves the lists, their counts, `latest_value` and `recall_series` while the memory is in the trash, and for an agent whose binding does not show it the memory; restoring the memory brings back the observations that measurement retention left. Purging the memory deletes them. Standalone observations depend on the context alone. An attached observation stays with its memory: Sleep does not merge a memory that has some, and an `external_id` replacement, which is a new memory, starts without. A context merge (the `merge_contexts` MCP tool) copies the observations into the target context, attached ones under the copied memory and standalone ones as standalone, with new ids.

**Tags.** Both lists take `tags` (repeat the parameter: `?tags=run&tags=morning`) and `tags_match`, and match them against the tags the memory has now, before paging and counting. Editing the memory's tags moves its observations with it. An observation is counted once however many of its memory's tags match, units stay separate, and a standalone observation matches no tag filter.

**Tag groups.** Instead of `tags` and `tags_match`, both lists take `tag_groups`, several tag conditions at once: OR inside a group, AND between groups. `tag_groups=[["A","B"],["C"],["D"]]` keeps the observations whose own memory has A or B, and C, and D, now; tags spread over several memories are never added up. The form, the exact comparison, the limits and the refused values are those of the memory list ([Tag groups](#tag-groups)): on REST one JSON string, URL-encoded, over MCP the array itself. The `422` of these two routes has the same message, but `details.field` is null, as for their other parameters. `count`, `latest_value` and the pages are of the matching observations.

```bash
# tag_groups=[["A","B"],["C"],["D"]]
curl -G "http://localhost:8080/api/v1/contexts/7c9e6679-7425-40de-944b-e07fc1f90ae7/measurements/metrics" \
  -H "Authorization: Bearer kagura_xxxxxxxxxxxx" \
  --data-urlencode 'tag_groups=[["A","B"],["C"],["D"]]'
```

The series takes no tag condition: the route ignores `tags`, `tags_match` and `tag_groups`, and the `recall_series` tool refuses them as unknown arguments.

**Source.** `source_ref` ([#3346](https://github.com/kagura-ai/memory-cloud/issues/3346)) keeps the observations of memories whose [creation source](mcp-tools.md#creation-source) is the given reference, or with `unknown` of memories without a recorded one. It joins the other filters, before paging and counting. A standalone observation matches neither. Any other value is `422`.

### GET /api/v1/contexts/{context_id}/measurements/metrics

What has been recorded: one row per exact `(metric, unit)` pair, sorted by metric then unit in byte order (`B` before `a`), unitless first. Units are never merged or converted: `kg`, `KG` and no unit are three rows. A row exists while at least one observation of the pair is retained.

| Query parameter | Type | Description |
|-----------------|------|-------------|
| `start` | string | Only observations at or after this time. ISO 8601 (not a Unix time), inclusive; naive is UTC |
| `end` | string | Only observations before this time. ISO 8601 (not a Unix time), exclusive; naive is UTC |
| `tags` | array[string] | Only observations of memories with these tags: exact spelling, at most 50 |
| `tags_match` | string | `any` (default) or `all`; needs `tags` |
| `tag_groups` | string | Instead of `tags`: a JSON array of arrays, URL-encoded. OR inside a group, AND between groups |
| `source_ref` | string | Only observations of memories with this creation source, or `unknown` |
| `limit` | integer | 1–100, default 50 |
| `cursor` | string | `next_cursor` of the previous page |

**Response:**

```json
{
  "metrics": [
    {
      "metric": "weight",
      "unit": "kg",
      "count": 42,
      "latest_value": 71.2,
      "latest_measured_at": "2026-03-10T08:00:00Z"
    }
  ],
  "count": 1,
  "has_more": false,
  "next_cursor": null
}
```

`count` in a row is the number of observations of the pair the caller can read; the outer `count` is the number of rows on the page. `latest_value` is the value with the newest `measured_at`; of equal times, the one with the highest id. Each page aggregates the pairs after the cursor, so its cost grows with the context's observations.

**Window** ([#3380](https://github.com/kagura-ai/memory-cloud/issues/3380)). With `start` or `end`, `count`, `latest_value` and `latest_measured_at` are of the observations in the window, and a pair with none in it has no row. There is no default window and no 365-day limit. A cursor belongs to its window: repeat the same `start` and `end` with it.

### GET /api/v1/contexts/{context_id}/measurements

Single observations, newest first; equal times by descending id. Without filters the pages cover every retained observation the caller can read: there is no default time window and no 365-day limit, unlike `recall_series`. The free-form `details` of an observation are not returned.

| Query parameter | Type | Description |
|-----------------|------|-------------|
| `metric` | string | Exact series name |
| `unit_mode` | string | `all`, `unitless` (recorded without a unit) or `exact` (needs `unit`). Default: `exact` when `unit` is given, else `all` |
| `unit` | string | Exact unit as recorded: case-sensitive, no alias, no conversion |
| `start` | string | ISO 8601 (not a Unix time), inclusive; naive is UTC |
| `end` | string | ISO 8601 (not a Unix time), exclusive; naive is UTC |
| `tags` | array[string] | Only observations of memories with these tags: exact spelling, at most 50 |
| `tags_match` | string | `any` (default) or `all`; needs `tags` |
| `tag_groups` | string | Instead of `tags`: a JSON array of arrays, URL-encoded. OR inside a group, AND between groups |
| `source_ref` | string | Only observations of memories with this creation source, or `unknown` |
| `memory_id` | string (UUID) | Only observations stored with this memory |
| `limit` | integer | 1–100, default 50 |
| `cursor` | string | `next_cursor` of the previous page |

**Response:**

```json
{
  "measurements": [
    {
      "id": "550e8400-e29b-41d4-a716-446655440000",
      "metric": "weight",
      "value": 71.2,
      "unit": "kg",
      "measured_at": "2026-03-10T08:00:00Z",
      "memory_id": null
    }
  ],
  "count": 1,
  "has_more": false,
  "next_cursor": null
}
```

**One memory** ([#3380](https://github.com/kagura-ai/memory-cloud/issues/3380)). `memory_id` lists the observations stored with that memory; it joins the other filters, before paging. An id the caller cannot read in this context is an empty list, not an error, whatever the reason: unknown, of another context, in the trash, another person's in a private context, or hidden from an agent by its binding. A value that is not a UUID is `422`.

**Cursors.** `next_cursor` is opaque and belongs to one context, one of the two lists and one set of filters: repeat the same filters with it (the order of `tag_groups` and of the tags in a group does not matter). `limit` may change between pages. A cursor of another question, or one that is not a cursor, is `422` (`VAL-001`), as are a `start` or `end` that is not ISO 8601, `start >= end`, a `unit_mode` that does not fit `unit`, a `tags_match` without `tags` and a refused `tag_groups`. A valid question with no match is an empty list. Observations recorded while a client pages never shift a page; one that is newer than the page already read is seen on a new first page.

**REST and MCP.** Rows, order, field names, validation messages and cursors are the same, and a cursor of one surface continues on the other. The differences:

| | REST | MCP |
|---|------|-----|
| `limit` outside 1–100 | `422` | clamped |
| `tags` | the parameter repeated; none given is no filter | a list; an empty one is `validation_error` |
| `tag_groups` | one JSON string, URL-encoded, at most 16,000 characters | an array of arrays of strings |
| `start` / `end` on the metric summary, `memory_id` on the observations | filters | `invalid_argument`; a cursor of such a list continues on REST only |
| An argument the list does not take | ignored | `invalid_argument` |
| Envelope | the body above | the same keys plus `status` |
| Context the caller cannot read | `404` | `context_not_found` |

### GET /api/v1/contexts/{context_id}/measurements/series

One metric as a time series ([#3380](https://github.com/kagura-ai/memory-cloud/issues/3380)): its observations in `[start, end)`, grouped into UTC buckets and reduced to one value per bucket, oldest first.

| Query parameter | Type | Description |
|-----------------|------|-------------|
| `metric` | string | Exact series name. Required |
| `period` | string | Bucket size: `day` (default), `week` or `month` |
| `agg` | string | `avg` (default), `min`, `max`, `sum`, `count` or `last` (the newest observation of the bucket; of equal times, the one with the highest id) |
| `unit_mode` | string | `all`, `unitless` (recorded without a unit) or `exact` (needs `unit`). Default: `exact` when `unit` is given, else `all` |
| `unit` | string | Exact unit as recorded: case-sensitive, no alias, no conversion |
| `start` | string | ISO 8601 (not a Unix time), inclusive; naive is UTC. Default: 30 days before `end` |
| `end` | string | ISO 8601 (not a Unix time), exclusive; naive is UTC. Default: now |

**Response:**

```json
{
  "metric": "weight",
  "period": "week",
  "agg": "avg",
  "unit_mode": "exact",
  "unit": "kg",
  "series": [
    { "bucket": "2026-03-09T00:00:00Z", "value": 71.2, "count": 3 }
  ],
  "count": 1
}
```

`count` in a bucket is the number of observations in it; the outer `count` is the number of buckets.

**Units.** Without `unit` and `unit_mode` a bucket aggregates every observation of the metric whatever its unit, as `recall_series` does, and the reply says `"unit_mode": "all"`. To keep units apart, read the `(metric, unit)` pairs from the [metric summary](#get-apiv1contextscontext_idmeasurementsmetrics) with the same `start` and `end` and ask for one series per pair: `unit=kg`, or `unit_mode=unitless` for the pair whose unit is `null`. Nothing is converted. On an [additional host profile](#reading-on-a-host-profile) the selection is required: without it, and with `unit_mode=all`, the answer is `422`.

**Window and buckets.** The default window is the last 30 days; one of more than 365 days is `422`. The cap is 365 days of 24 hours, so a calendar year that contains 29 February is refused; to ask for the widest window send both `start` and `end`, because `end` defaults to the server's current time. Buckets begin on UTC boundaries (a day at 00:00 UTC, a week on Monday, a month on its first day) and `bucket` is that beginning; an offset in `start` or `end` moves the window, not the boundaries. Empty buckets are omitted, and there are no pages.

**Errors and MCP.** A missing `metric` and every refused value is `422` (`VAL-001`), a refused value with the MCP tool's message where the tool has the argument. So is `agg=sum` when the sum of a bucket is too large for a 64-bit float (`sum is out of range for this window`). For the same arguments and no unit selection, `series` equals the tool's. The tool takes no unit selection.

---

## Retrieval Feedback API

Record an explicit, attributable signal on whether a recalled memory was helpful. Stored **append-only** in a dedicated `retrieval_feedback` table (a time series — contradicting signals are kept), embedded nowhere and excluded from `recall()`. Recording is **read-adjacent**: any `Viewer` who consumes recall may rate it. See the [eval-gate policy](eval/retrieval-feedback-and-eval-gate.md) — feedback is collected now but **not acted on automatically** until the golden eval gate (#344) is green.

### POST /api/v1/contexts/{context_id}/feedback

**Request Body:**

```json
{
  "memory_id": "550e8400-e29b-41d4-a716-446655440000",
  "helpful": true,
  "query": "how do I rotate JWT refresh tokens?",
  "note": "exact match, used verbatim"
}
```

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| `memory_id` | string (UUID) | Yes | The recalled memory being rated (must belong to the context) |
| `helpful` | boolean | Yes | Whether the memory was useful for the query |
| `query` | string | No | The originating query (max 1024 chars) |
| `note` | string | No | Free-text rationale (max 2000 chars) |

**Response:** `201 Created` — `{ "feedback_id": "<uuid>", "memory_id": "<uuid>", "helpful": true }`

### POST /api/v1/contexts/{context_id}/host-feedback

Record an independently verified outcome with server-stamped `host` provenance.
This endpoint is for trusted workspace owners/admins and operator automation only;
agent-bound API keys are always rejected. The public feedback endpoint above is
unchanged and can only produce `agent` provenance.

```json
{
  "memory_id": "550e8400-e29b-41d4-a716-446655440000",
  "helpful": true,
  "query": "bootstrap task 07",
  "verdict_source": "objective_check",
  "verdict_reference": "pytest://bootstrap/task-07",
  "experiment_id": "bootstrap-ab-2026-07-16",
  "note": "all assertions passed"
}
```

`verdict_source` must be `objective_check`, `trusted_host_check`, or
`hitl_approval`; `verdict_reference` must identify the check/run/approval that
produced the verdict. The feedback event and its actor/context/memory/experiment
audit record are append-only and committed together.

Keep this operator credential outside the evaluated agent's process and prompt.
An evaluated model must never receive, read, log, or invoke the credential; the
trusted harness submits the verdict only after its independent check completes.

---

## Memory Analysis APIs

Memory Analysis clusters a context with UMAP + KMeans and labels clusters with the workspace owner's BYOK provider. It requires workspace `Owner`, Pro plan access, the configured allowlist/quota gates, and an active BYOK key.

| Endpoint | Purpose |
|---|---|
| `POST /api/v1/contexts/{context_id}/analyses/preview` | Estimate count/cost and validate the run without creating it |
| `POST /api/v1/contexts/{context_id}/analyses` | Start a run (`202 Accepted`) |
| `GET /api/v1/contexts/{context_id}/analyses` | List runs with cursor pagination |
| `GET /api/v1/contexts/{context_id}/analyses/active` | Return the most recent succeeded run |
| `GET /api/v1/contexts/{context_id}/analyses/{run_id}` | Get one run |
| `GET /api/v1/contexts/{context_id}/analyses/{run_id}/clusters` | List cluster summaries |
| `GET /api/v1/contexts/{context_id}/analyses/{run_id}/positions` | List per-memory 2D positions |
| `DELETE /api/v1/contexts/{context_id}/analyses/{run_id}` | Cancel a running analysis |

The body of preview and start takes the flat `tags` only. One with `tag_groups` is refused with `422`, whatever its value: ignoring it would analyze more than was asked for.

`ANALYSIS_MAX_MEMORY_COUNT` defaults to 10,000 and is enforced by preview, start, and the pre-materialization count probe. Since v0.47.0, cancellation is all-or-nothing and stops in-flight labeling, deleted-context runs are invisible across REST and MCP, the labeling path disallows platform-key fallback, and a run fails when more than `MAX_CLUSTER_FAILURE_RATIO` (0.5) of labelable clusters fail.

---

## Resource Ingest APIs

| Endpoint | Purpose / authentication |
|---|---|
| `POST /api/v1/resources/{resource_id}/events` | Ingest one event with a resource token |
| `POST /api/v1/resources/{resource_id}/events/batch` | Ingest up to 100 events with partial-success semantics and a resource token |
| `GET /api/v1/resources` | List resources visible to the authenticated workspace principal |
| `GET /api/v1/resources/{resource_id}/events` | Inspect a resource's event history |

Since v0.48.0, the REST batch endpoint and MCP `ingest_events` delegate to the same `ResourceIngestService`. Authentication and wire envelopes remain surface-specific, while quota, authoritative Resource resolution, UTF-8 byte-size validation, per-event SAVEPOINT handling, constraint mapping, commit behavior, and post-commit indexer scheduling share one implementation.

All ingest routes refuse a feed-managed target with 409 `SYNC-LOCKED` and store nothing, and refuse a request whose `event_metadata` carries `sync_run_id` or `installation_generation` (keys only feed synchronization sets) with 422 `VAL-001` before quota is counted ([#2906](https://github.com/kagura-ai/memory-cloud/issues/2906); see [Feed ownership and safe manual operation](ops/feed-managed-sync.md)).

### Resource token management

Workspace owner only. Full usage in the [Resource Tokens Guide](resource-tokens-guide.md).

| Endpoint | Purpose |
|---|---|
| `GET /api/v1/resource-tokens` | List the workspace's tokens (metadata only; `?resource_id=` narrows to one resource) |
| `POST /api/v1/resource-tokens` | Mint a token for a resource with a live context; the plaintext is returned once |
| `PATCH /api/v1/resource-tokens/{token_id}` | Change `description` and/or `quota_events_per_hour` |
| `DELETE /api/v1/resource-tokens/{token_id}` | Revoke (soft delete; the row stays listed as `revoked`) |

**The population is the workspace's** ([#1919](https://github.com/kagura-ai/memory-cloud/issues/1919)). A token belongs to the workspace when the `resources` row its `resource_pk` points at does; a legacy row without `resource_pk` belongs through its own `workspace_id` column. The list and the `PATCH` / `DELETE` lookup use that attribution over all of the workspace's tokens, revoked ones included (a revoked token can still be relabelled or revoked again). The two limits are taken over the subset that counts: the workspace's **active** tokens, whoever minted them, excluding connector-owned ones (a connector's token is gated by `max_connectors` seats, not by this cap). MCP `setup_resource` and the downgrade-eligibility read count that same subset.

- **Count cap** (`POST`): the number of tokens in that set must be under the plan's `max_resource_tokens` (M/basic 3, L/pro 30, XL/promax 150; only XL may mint, [#1551](https://github.com/kagura-ai/memory-cloud/issues/1551)). Refused with `403` `QUOTA-001` carrying `current` and `limit`. Before #1919 the count was per creator, so two owners could each mint a full set.
- **Quota ceiling** (`PATCH` raising `quota_events_per_hour`): the sum of `quota_events_per_hour` over that set, including the new value, must not exceed `max_resource_tokens × 10,000` events/hour. Refused with `400`. Lowering a quota is never refused. Because each token is at most 10,000 events/hour, a workspace within its count cap is always within its ceiling, so creation does not check the sum.
- **Lookup** (`PATCH`, `DELETE`): the token is resolved with the same predicate, so any token that counts can be updated and revoked. A token of another workspace, or a row whose `resource_pk` points at another workspace's resource, answers the same `404` as an unknown id.

MCP `list_resource_tokens` lists the tokens that can authenticate — those with a `resources` row — and leaves out legacy rows without `resource_pk` (they cannot authenticate ingest, since `verify_token` joins through `resource_pk`). The REST list includes them so an owner can still revoke or relabel them.

### Public MCP endpoint publication

Workspace owner only (session or owner API key). Publishes a resource's public context as the anonymous read-only MCP endpoint `/mcp/public/<public_id>` ([#2675](https://github.com/kagura-ai/memory-cloud/issues/2675)); usage in the [Resource Tokens Guide](resource-tokens-guide.md#publishing-a-resource-as-a-public-mcp-endpoint), the MCP surface in [MCP Tools › Public endpoint tools](mcp-tools.md#public-endpoint-tools).

| Endpoint | Purpose |
|---|---|
| `POST /api/v1/resources/{resource_id}/public-mcp` | Publish with `{public_name, public_description?, public_usage_guide?}` → `201`. `404` unknown resource; `422` with `details.precondition` `context_bound` (no live context for the resource) or `context_public` (the context is not public); `409` when the resource already has a live endpoint |
| `GET /api/v1/resources/{resource_id}/public-mcp` | The live endpoint, or `404` |
| `PATCH /api/v1/resources/{resource_id}/public-mcp` | Edit any of the three texts (`""` clears the description or usage guide); the address does not change |
| `POST /api/v1/workspaces/{workspace_id}/sync-installations/{installation_id}/publication-text` | Experimental ([#2995](https://github.com/kagura-ai/memory-cloud/issues/2995)): a managing application, acting for the canonical owner with the installation's browser client and an `integrations:manage` OIDC token, sets the description and usage guide (not the name) of the installation's endpoint, with the binding last read; advertised as `public.text.operations.v1`. Same limits, blank handling and `integration.updated` record as `PATCH`, plus the acting client. See [Workspace sync installations](ops/workspace-sync-installations.md) |
| `DELETE /api/v1/resources/{resource_id}/public-mcp` | Unpublish → `204`; `404` when none is live. Publishing again mints a new address |
| `GET /api/v1/resources/{resource_id}/public-mcp/usage-health` | Usage event health ([#2678](https://github.com/kagura-ai/memory-cloud/issues/2678)): `{resource_id, endpoint_id, window_hours, events, outcomes, gaps: {count, dropped_events, last_gap_at}, writer: {enabled, queue_depth, queue_capacity, dropped_since_start, last_flush_at, last_flush_ok, process_local}, retention_days}`. `endpoint_id` is the live endpoint (`null` when unpublished); `events` / `outcomes` count its calls of the last 24 hours; `gaps` are the deployment's gap rows in that window (events the server could not record); `writer` is the answering API process only. `404` for a slug of another workspace. See [Public MCP usage events](public-mcp-usage-events.md) |
| `GET /api/v1/resources/{resource_id}/public-mcp/usage-stats?days=7` | Usage statistics of the live endpoint ([#3035](https://github.com/kagura-ai/memory-cloud/issues/3035)), workspace owner: `{resource_id, endpoint_id, window_days, first_day, last_day, retention_days, recording_enabled, rest_recording_enabled, visitors: {status, counting_enabled}, totals: {calls, searches, search_outcomes, calls_by_route, searches_by_route, searches_answered_by_route, calls_by_caller}, days: [{date, calls, searches, search_outcomes, calls_by_route, searches_by_route, searches_answered_by_route, calls_by_caller, visitors}], documents: {status, publication_serving, searches_scanned, scan_limit, scanned_since, items: [{doc_key, searches, best_rank, title, source_url}]}, generated_at}`. Per UTC day (`days` 1–90, at most the retention): calls to the public MCP endpoint and, while `PUBLIC_SEARCH_TELEMETRY_ENABLED` is on, REST public searches of the context made with a key bound to it (route `mcp` / `rest`, caller `anonymous` / `bound_key`); anonymous REST public searches are not included, and answers a cache in front of the server served are not counted. `days[].visitors` is the number of distinct visitor values servers reported with a bound key that UTC day (null when they could not be read); there is no window total. `documents.scanned_since` is the time of the oldest search the list is based on. `title` / `source_url` only while the endpoint serves. `404` (one body) for an unknown slug, a resource without a live endpoint or a context the credential cannot read; `422` for `days` out of range; `429` `RATE-001` (30 reads per minute per workspace) and `503` `usage_stats_unavailable` with `Retry-After: 60`. See [Statistics for the owner](public-mcp-usage-events.md#statistics-for-the-owner) |
| `GET /api/v1/workspaces/{workspace_id}/sync-installations/{installation_id}/publication-usage-stats?days=7` | Experimental ([#3035](https://github.com/kagura-ai/memory-cloud/issues/3035)): the same statistics body for the endpoint a synchronization installation's binding names, for the canonical owner with the installation's browser client and a `workspaces:read` OIDC token; advertised as `public.usage.stats.v1`. Same read, time budget and per-workspace reads per minute as the route above. `403` `owner_required` for a current member who is not the canonical owner and reaches the installation; `404` `not_found` for anyone else and for an installation whose endpoint is not live; `400` `invalid_request` for `days` out of range or another query key. See [Workspace sync installations](ops/workspace-sync-installations.md) |

Response: `{public_id, endpoint_path, resource_id, context_id, public_name, public_description, public_usage_guide, created_at, updated_at, serving, usage_budget}`. `endpoint_path` is a path on this deployment; `serving` is true while `MCP_PUBLIC_ENDPOINTS_ENABLED` is on and the context is still public and bound to the resource.

`usage_budget` ([#2805](https://github.com/kagura-ai/memory-cloud/issues/2805)) is the **workspace-wide** seven-day budget of anonymous public calls, the same on every endpoint of the workspace: `{state, limit, period_days, used, remaining, period_started_at, resets_at, period_seq, as_of}`. `state` is `disabled` (operator switch `MCP_PUBLIC_USAGE_BUDGET_ENABLED` off; the numbers and times are `null`), `idle` (no period runs; `used` 0), `active` or `exhausted` (`used >= limit`). It does not change `serving`. Contract: [Public usage budget](public-usage-budget.md).

While custom domains are switched on (below), `DELETE` also releases the endpoint's custom domains in the same transaction: claims are deleted, held names are released with the reassignment cooldown. A republish gets no alias.

### Custom domains of a public MCP endpoint

Verified custom domains ([#2809](https://github.com/kagura-ai/memory-cloud/issues/2809)): an alias `https://<host>/mcp` that serves the same endpoint as its fixed address, after the owner proved control of the name with the DNS TXT record `_kagura-public-mcp.<host>` = `kagura-public-mcp-verification=<token>` or, where the deployment sets `MCP_PUBLIC_DOMAINS_CNAME_PROOF_ZONE` ([#2979](https://github.com/kagura-ai/memory-cloud/issues/2979)), a CNAME of the name to the claim's own `verification.cname_target`. Every route answers `404` `RES-001` before any statement while the operator switch `MCP_PUBLIC_DOMAINS_ENABLED` is off, and sends `Cache-Control: no-store` (except the generic request-validation `422`: a body with no, an empty or a too long `hostname`, a `domain_id` that is not a UUID, a `resource_id` outside the slug pattern). Contract (states, right, lease, cooldown, limits): [Public MCP custom domains](public-mcp-domains.md).

| Endpoint | Who | Purpose |
|---|---|---|
| `GET /api/v1/resources/{resource_id}/public-mcp/domains` | workspace owner | `200` `{"domains": [domain, …]}`: the live endpoint's domains that are not released; `404` when the resource has no live endpoint |
| `POST /api/v1/resources/{resource_id}/public-mcp/domains` | canonical owner | Add `{hostname}` (1–255 characters; ASCII, `xn--` A-labels for international names) → `201` domain in state `pending`, with the TXT record to publish |
| `POST /api/v1/resources/{resource_id}/public-mcp/domains/{domain_id}/verify` | canonical owner | Look the records up now → `200` domain. A `pending` domain whose proof is found becomes `active` when the right is active and the name is free; an `active` or `suspended` one gets the periodic check's result |
| `DELETE /api/v1/resources/{resource_id}/public-mcp/domains/{domain_id}` | workspace owner | Remove → `204`. A `pending` domain is deleted, a held one released with the cooldown; the alias answers `404` from the next request on |

The **canonical owner** is the owner whose user id is the workspace's `owner_user_id`; another owner member can list and remove but gets `403` on add and verify.

Domain: `{domain_id, hostname, url, state, suspended_reason, serving, verification: {record_type: "TXT", record_name, record_value}, routing: {target, status}, last_check: {result, checked_at}, proof_ok_at, proof_missing_checks, serve_until, created_at, verified_at}`. `state` is `pending`, `active` or `suspended`; `suspended_reason` `proof_lost`, `right_ended`, `reserved` or `null`; `serving` says whether the alias answers right now (the alias statement resolves the domain and the name is still claimable; a plan pause does not change it); `routing.status` (`ok`, `mismatch`, `unresolved`) is informational; `last_check.result` is `ok`, `missing` or `unavailable`; `serve_until` is the lease (the alias is served only before it). Two keys are present only while the deployment sets `MCP_PUBLIC_DOMAINS_CNAME_PROOF_ZONE` (with it empty the object has exactly the keys above): `verification.cname_target`, the claim's own CNAME target (a CNAME of the name to it routes the name and proves control), and `last_check.proof`, the record the last check found the proof in (`txt`, `cname`, `both`; `null` when it found none, and `null` or the previous check's value until the first check after the zone was set or changed).

| Status | `error` | When |
|---|---|---|
| `404` | `RES-001` | switch off; no live endpoint for the resource; a `domain_id` that is not an open domain of this workspace and endpoint |
| `403` | `public_mcp_domain_owner_required` | add or verify by an owner member who is not the canonical owner (no counter, no lookup) |
| `403` | `public_mcp_domain_not_entitled` | `MCP_PUBLIC_DOMAINS_AUTHORITY=entitlement` and the workspace has no active `public-mcp-domains` right; on verify of an `active` domain it is suspended first |
| `422` | `public_mcp_domain_hostname_not_allowed` | malformed or reserved name; one code and one message ("This host name cannot be used as a custom domain.") for both |
| `409` | `public_mcp_domain_limit_reached` | the workspace already has `MCP_PUBLIC_DOMAINS_MAX_PER_WORKSPACE` domains (`pending`, `active` or `suspended`) |
| `409` | `public_mcp_domain_exists` | the endpoint already has a domain |
| `409` | `public_mcp_endpoint_not_published` | the endpoint was unpublished or replaced during verify |
| `409` | `public_mcp_domain_held` | another domain holds the name; answered only after the caller's own proof was found |
| `409` | `public_mcp_domain_in_cooldown` | another workspace released the name recently; `details.available_after` (ISO UTC, `Z`); answered only after the caller's own proof was found |
| `409` | `public_mcp_domain_changed` | the domain changed during the lookup; retry |
| `409` | `public_mcp_domain_command_stale` | installation-bound operations only (experimental, below): the binding or the named domain is no longer as the command sent it; read the observation again |
| `429` | `RATE-001` | more than 20 verify calls per workspace per hour, or 6 activation attempts per workspace per day; `Retry-After` header, `details.retry_after`, `details.limit` = `verify_per_hour` or `activations_per_day` |
| `503` | `public_mcp_domain_verification_unavailable` | the DNS lookup was indeterminate (nothing is written), or a limit counter could not be read |

**Through an installation's browser client** (experimental, [#2921](https://github.com/kagura-ai/memory-cloud/issues/2921)). The canonical owner can also claim, verify and remove the custom domain of a synchronization installation's endpoint with the installation's registered browser client and an `integrations:manage` OIDC token: `POST /api/v1/workspaces/{workspace_id}/sync-installations/{installation_id}/publication-domains/claim`, `.../verify` and `.../remove`, advertised as `public.domains.operations.v1` while the operator switch `SYNC_PUBLICATION_DOMAIN_OPERATIONS_ENABLED` is on. Each command carries the binding last read in the installation's domain observation and, for verify and remove, the domain's id and state; the answers use the fixed `{"error": "<code>"}` envelope of the synchronization controls. Bodies, errors and duplicates: "Installation-bound owner operations" in [Public MCP custom domains](public-mcp-domains.md).

**Certificate permission call.** `GET /internal/public-mcp-domains/tls-permission?domain=<name>` is for a TLS proxy that obtains certificates on demand; it is not in the OpenAPI document and carries no credential, so it must stay unreachable from outside, like every `/internal` route (under a Host that is neither the application's nor an internal one the API itself answers `404` for `/internal`). It answers with an empty body: `200` when the name is an `active` alias with a current lease of a live endpoint and both `MCP_PUBLIC_DOMAINS_ENABLED` and `MCP_PUBLIC_ENDPOINTS_ENABLED` are on; `404` for anything else (either switch off, no or several `domain` values, a malformed, special-use, application or reserved name, a name that is not served); `503` when it cannot answer now (4 lookups already run in this process, the lookup takes over 3 s, or a database error), which a proxy reads as a refusal. Plan pause and capacity lock do not withdraw the permission. The query of this path is redacted in every log line.

### Observation credentials and the observability API

Workspace owner only (session or owner API key) for the credential routes; the observability routes accept **only** an observation credential (`Authorization: Bearer kagura_obs_…`) and answer `404` while `OBSERVABILITY_API_ENABLED` is off ([#2679](https://github.com/kagura-ai/memory-cloud/issues/2679)). Bodies, cursors, limits and error codes: [Observability API](observability-api.md).

| Endpoint | Purpose |
|---|---|
| `POST /api/v1/observation-credentials` | Issue `{name, scope: "workspace" \| "resource", resource_id?, ttl_days? (1-365, default 90)}` → `201` with the secret, shown once |
| `GET /api/v1/observation-credentials` | The workspace's credentials with `status` (`active` / `expired` / `revoked`) |
| `POST /api/v1/observation-credentials/{credential_id}/rotate` | `{grace_seconds? (0-86400)}` → `201` with a new secret of the same binding and remaining lifetime |
| `DELETE /api/v1/observation-credentials/{credential_id}` | Revoke → `204` |
| `GET /api/v1/observability/capabilities` | Scope, limits, schema versions, retention |
| `GET /api/v1/observability/resources` | Resources in scope with their live public MCP publication |
| `GET /api/v1/observability/snapshots` | Sanitised indexer state per resource (`never_run` / `idle` / `queued` / `running` / `error`) |
| `GET /api/v1/observability/events` | Public MCP usage events, commit-safe cursor |
| `GET /api/v1/observability/ingestion-events` | Payload-free, time-sealed summary of one resource's ingestion events |
| `POST /api/v1/observability/documents/resolve` | Up to 100 doc keys → current public title and source URL, or `null` |

### Connector create errors

`POST /api/v1/workspace-connectors` (workspace admin; MCP `setup_connector` raises the same errors). One platform team (for example a Slack workspace) can be connected to one Kagura workspace only; one workspace may connect it under several worker apps. A team that is already connected answers `409` `RES-002` with a stable `details.reason` ([#1753](https://github.com/kagura-ai/memory-cloud/issues/1753)):

| Status | `error` | `details.reason` | When |
|---|---|---|---|
| `409` | `RES-002` | `connector_team_connected_here` | This workspace already has a connector for the team under the same worker app. `details.connector_id` and `details.display_name` name it — edit that connector instead of creating another. When the request carried a `slack_install_handle`, that install's bot token is stored on the existing connector and the body adds `details.token_refreshed: true` ([#1880](https://github.com/kagura-ai/memory-cloud/issues/1880)); the key is absent otherwise (manual bind, or the token could not be stored) |
| `409` | `RES-002` | `connector_team_connected_elsewhere` | Another workspace has a connector for the team, under any worker app. The body carries nothing about that workspace (no id, name or owner) and does not echo the team id. To move the team, delete the connector in the original workspace; to share it, join that workspace |
| `409` | `RES-002` | — | `resource_id` already exists (not connector-owned, or already bound to a connector) |
| `403` | `FEAT-001` / `CONNECTOR-001` | — | Plan without the `connectors` feature / connector seat cap reached |

### Connector channel destinations

`PATCH /api/v1/workspace-connectors/{connector_id}` (workspace admin, [#1759](https://github.com/kagura-ai/memory-cloud/issues/1759)) takes two more optional fields next to `channel_ids`, `context_id` and the others, with the same PATCH semantics, `expected_config_version` lock (`409`) and `config_version` bump:

```json
{
  "channel_routes": [
    {"channel_id": "C0SALES", "action": "route", "context_id": "<context uuid>"},
    {"channel_id": "C0HR", "action": "skip"}
  ],
  "unrouted_private_channels": "skip",
  "expected_config_version": 7
}
```

- `channel_routes` is the full list: it replaces every stored route; `[]` or `null` removes them all; absent leaves them. `action` is `route` (default; needs `context_id`) or `skip` (do not ingest the channel; takes no `context_id`). At most 500 items, each `channel_id` once, by the `channel_ids` rule, and exactly as the platform names the channel: no surrounding whitespace or control characters, and on a Slack connector a conversation id (uppercase letters and digits, e.g. `C01ABCDEF`, never a `#name`), since the worker matches ids exactly. Routes do not depend on `channel_ids`. A route destination is a connector write target like the default context: a private context chosen as a destination serves the workspace from then on, so if its creator leaves the workspace or deletes their account it passes to the workspace owner with everything already in it instead of being deleted. The settings dialog says so on the row.
- `unrouted_private_channels`: `default` (a private channel without a route goes to the connector's context) or `skip` (it is not ingested). `null` is invalid.
- A channel with a route never falls back to the connector's context: when its destination is deleted, it is not ingested until an admin picks a new one (`status: "destination_missing"` in the read model).

| Status | `error` | When |
|---|---|---|
| `422` | `VAL-001` (`field: channel_routes` / `unrouted_private_channels`) | Malformed item; `CONNECTOR_CHANNEL_ROUTING_ENABLED` is off and the request creates or changes a route or sets the switch to `skip` (`channel routing is not enabled on this deployment`; clearing is always allowed); the connector has no write key or no default context; or the connector's key owner cannot write a destination (the message names the channel: the connector writes as its key's owner — pick a shared context or one that user created) |
| `404` | `RES-001` (`Context not found`) | A destination that is not a live context of this workspace you can read — the same answer whether it does not exist, is in another workspace, is in the trash, or is another member's private context |

The response, and each row of `GET /api/v1/workspace-connectors`, carries `unrouted_private_channels` and `channel_routes`: `{channel_id, action, context_id, context_name, context_is_private, status}` with `status` `ok` or `destination_missing`. A change is recorded in the operation history as `integration.updated` with `changed_fields: ["channel_routes"]` (field names only). The worker side is in [`docs/connector-ingest-contract.md`](connector-ingest-contract.md#worker-config-vend-per-channel-destinations-1759).

---

### Staged feed synchronization: record schema versions

The worker and human feed routes of a synchronization installation are described in [Staged feed synchronization](ops/staged-feed-sync.md) (OIDC and installation-bound worker tokens, fixed `{"error": "<code>"}` envelopes). Record schema version 2 ([#3055](https://github.com/kagura-ai/memory-cloud/issues/3055)) adds the `page` and `review` kinds and ten product fields; each installation is validated against the schema it stores.

| Endpoint | Purpose |
|---|---|
| `GET /api/v1/sync/installations/{installation_id}/schema` | Worker (`schema:read`): the stored schema's definitions, kinds and limits. Version 1's answer is unchanged; version 2's `limits` also carry `record_bytes`, `field_chars` and `attributes`. `409` `RES-002` without a registered stored schema |
| `PUT /api/v1/sync/installations/{installation_id}/runs/{run_id}/chunks/{chunk_index}` | A refused record answers `400` `{"error":"invalid_record","record":n,"field":"...","reason":"..."}`; `field` is absent for `record_too_large` and for an unknown key that is not a field name of the installation's version; `reason` is one of 37 codes |
| `POST /api/v1/workspaces/{workspace_id}/sync-installations/{installation_id}/schema/upgrade` | A current Context Editor with an `integrations:manage` OIDC token upgrades the installation to version 2 with `{"target_schema_version":2,"expected":{"schema_version","schema_hash","generation"}}` → `200` `{schema_hash, schema_version, generation, changed}` (`changed: false` when already on version 2). `404` while `sync.schema.v2` is not advertised (`SYNC_SCHEMA_V2_ENABLED` off); `409` `RES-002` for a changed snapshot or no / an unregistered stored schema; `409` `sync_schema_upgrade_runs_active` while a run of the installation is active. One-way; clears the installation's resume candidates and preview; the generation is not changed |

### Staged feed synchronization: resume with retained feeds

`POST /api/v1/workspaces/{workspace_id}/sync-installations/{installation_id}/management/resume/preview` takes an optional JSON body `{"retained_feed_ids": ["<uuid>", ...]}` (1 to 20 different feed ids, [#3357](https://github.com/kagura-ai/memory-cloud/issues/3357)) while discovery advertises `sync.resume.retained.v1` (`SYNC_RESUME_RETAINED_FEEDS_ENABLED`). The named feeds need no resume candidate: their unchanged records stay published and searchable, their edited or deleted records return to the last committed version. Without a body the request and the answer are unchanged. While the capability is not advertised, a JSON object of at most 8,192 bytes that has the key `retained_feed_ids` is refused and any other body is ignored, whatever its content type, shape or size.

With the list the answer also carries `retained_feed_ids`, `totals.restore` and `totals.retained`, and the pages of `GET .../management/resume/diff` hold `retain` and `restore` items. `POST .../management/resume/confirm` is unchanged; another list needs a new preview.

| Status | `error` | When |
|---|---|---|
| `400` | `invalid_request` | While the capability is advertised: a malformed body, a `null`, empty or repeated list, or more than 20 ids. While it is not: `retained_feed_ids` is sent |
| `409` | `RES-002` | An id that is not a feed of the installation, a list naming every feed, or another feed without a fresh candidate |
| `413` | `request_too_large` | A body over 8,192 bytes while the capability is advertised |

Details: [Feed ownership and safe manual operation](ops/feed-managed-sync.md#retained-feeds).

## Public Read API

`POST /api/v1/public/{context_id}/search` and `GET /api/v1/public/{context_id}/info` expose `is_public=true` contexts to anonymous and attributed callers (Issue #238, extended by Issue #626).

### Anonymous access (no Authorization header)

```bash
curl -X POST https://memory.example.com/api/v1/public/CTX_UUID/search \
  -H "Content-Type: application/json" \
  -d '{"query": "What is Hebbian learning", "limit": 3}'
```

Rate-limited to **50 requests/minute per context**, shared across all anonymous callers. The bucket is `public_search:{ctx}:minute` in Redis. The shared quota means a single noisy client can saturate the bucket — that's the gap public-bound API keys fill.

When the operator enables the public usage budget (`MCP_PUBLIC_USAGE_BUDGET_ENABLED`, [#2805](https://github.com/kagura-ai/memory-cloud/issues/2805)), an anonymous search of a context that has a live public MCP endpoint also spends that workspace's seven-day budget, shared with its public MCP endpoints: over it the search answers `429` `usage_budget_exhausted` with `Retry-After` (60–3600 s), and when the budget cannot be charged — or the per-minute bucket cannot be read — `503` `temporarily_unavailable` with `Retry-After: 60`. A request with a bound key is never charged; the route does not read the session cookie, so a signed-in request is bucketed, paused and charged like an anonymous one ([#2823](https://github.com/kagura-ai/memory-cloud/issues/2823)). A context without a live publication is not counted. Contract: [Public usage budget](public-usage-budget.md).

### Results ([#3035](https://github.com/kagura-ai/memory-cloud/issues/3035))

- **No caller is reranked.** `use_rerank` is accepted and ignored (it is marked deprecated in the schema), with or without a key.
- **Per-request hybrid weights** ([#3149](https://github.com/kagura-ai/memory-cloud/issues/3149)). `semantic_weight` and `bm25_weight` (optional, both or neither, each `0`-`1`, summing to `1`, `search_mode` `hybrid` only) rank this search with the `weighted` fusion and these weights instead of the context's; nothing is written, so a sync-managed context accepts them. The response then carries `hybrid_weights: {semantic_weight, bm25_weight, fusion: "weighted"}`. A bad pair is a `422` `VAL-001`, as on [`POST /api/v1/memory/recall`](#post-apiv1memoryrecall).
- **Each row once, only the published resource's documents.** The search fetches twice `limit`, answers each row once (at its first position), and returns only the live documents of the resource the context publishes (`resource_id`), the rows public MCP serves for it, at most `limit`. Memories written into the context by hand are not returned (including one written with `external_id` equal to the resource's slug), and a public context without a resource returns no results. A search can therefore return fewer results than `limit`; `count` is the number returned. When that check cannot be read, no results are returned.
- **Result fields.** A result is `{memory_id, content, score, metadata, highlighted}`. `metadata` is `{doc_id, resource_id, version, updated_at, type, tags, facets, sortable, metadata}`: the document's identity, its type and tags, and its fields that the resource's latest schema classifies as `public` (`metadata.metadata`: all of them, e.g. `record_type` for a feed record; `metadata.facets` / `metadata.sortable`: those whose `index_hint` names `facet` / `sort`). `content` is the document's text built from those fields the way the indexer builds it (`<description>: <value>` per `fulltext` / `vector` field, else `Document ID: <doc_id>`; a row whose index entry stores no document fields answers with its stored summary). A field a newer schema version no longer classifies as `public` is not returned and not in `content`, also for documents indexed before that version. Nothing else of the stored row or its search index entry is returned. `highlighted` is always `null`.
- **`/info` schema.** `schema` is `{version, field_definitions, updated_at}` of the resource's latest schema; `field_definitions` lists only the fields it classifies as `public` (a field without a classification is public), in schema order, each with the keys it has of `name`, `type`, `description`, `classification`, `index_hint`, `unit`, `enum_values`, `example` and `required`. Other fields are not listed.

### Field filters ([#3261](https://github.com/kagura-ai/memory-cloud/issues/3261))

`filters` (optional) keeps only resource rows whose field has one of the given values, for example rows of some kinds, or in one language:

```bash
curl -X POST https://memory.example.com/api/v1/public/CTX_UUID/search \
  -H "Content-Type: application/json" \
  -d '{"query": "return policy", "limit": 10, "filters": {"record_type": ["faq", "page"], "lang": "en"}}'
```

- **Shape.** An object of at most 4 fields; each value is a string or a list of 1–16 strings, each 1–256 characters. Values of one field are OR, fields are AND. Matching is exact and case-sensitive (`FAQ` does not match `faq`); a stored list matches when any of its elements does. Anything else (a number, a boolean, `null`, an empty list or string, a nested object) is a `422` `VAL-001` with `details.errors[].loc` under `["body", "filters", ...]`; the sent value is not echoed. `null` or `{}` is an unfiltered search.
- **Which fields.** A field qualifies when every definition of it in the context's latest resource schema (`GET /api/v1/public/{context_id}/info` lists them) is `classification: "public"`, `type: "text"`, has a name of 1–64 characters of `[A-Za-z0-9_-]`, and carries `facet` in its `index_hint`. In a context synchronized from a registered feed schema, `record_type` (the record kind) qualifies as well. Any other field — unknown, not public, not text, without `facet`, or any field of a context without a resource schema — is refused before the search with `422` `VAL-001`, `details.reason: "filter_field_not_filterable"`, `details.field: "filters.<name>"` (the first refused field in name order) and `details.filterable_fields` (the fields this context can filter on). An unknown and a non-public field get the same answer.
- **Rows covered.** The filter matches the values written when each row was indexed. A row indexed while the field was public matches, whatever the field's hint was then; a row indexed before the field was declared public carries no value and does not match until it is indexed again. A field made non-public in a newer schema version is refused, also for older rows. Rows that are not resource rows (notes written into the context) carry no fields and never match a filter. Values are not checked against `enum_values` or the feed's kinds: a value no row has returns no results. Only stored strings (or strings in a stored list) match: the declared `text` type is not enforced when a row is written, so a row whose value is a number or a boolean (`2024`, `true`) keeps it as such and is never matched, also not by `"2024"` or `"true"`.
- **Cost and limits.** A filtered search is one request: it counts against the same per-minute bucket as an unfiltered one (also when its filter is refused), is charged to the public usage budget only when it passes the field check, fetches the same twice `limit`, and has the same response shape. It applies in `hybrid`, `semantic` and `keyword` mode. `record_type` has a payload index, created at API start in every vector collection; other fields are filtered within the context's rows without one.
- **Vector store.** Filters need the Qdrant vector store. On a server running another store (`KAGURA_VECTOR_BACKEND=lance`) a request with `filters` is a `422` `VAL-001` with `details.reason: "filters_not_supported"`; without `filters` the search is unchanged.
- **Owner statistics.** A recorded bound-key search refused for its filter is stored with outcome `invalid_request` and error code `invalid_argument`.

### Attributed access (with public-bound API key)

```bash
curl -X POST https://memory.example.com/api/v1/public/CTX_UUID/search \
  -H "Authorization: Bearer kagura_xxxxxxxxxxxx" \
  -H "Content-Type: application/json" \
  -d '{"query": "What is Hebbian learning", "limit": 3}'
```

When the bound key matches the URL context (CWE-639 IDOR guard fires otherwise with `403`), the request gets:

- **Per-key rate-limit bucket** (`public_bound_key:{key_id}:minute`) sized by the workspace plan's `bound_public_calls_per_minute` (PRO default: 100/min).
- **Per-key audit attribution** in `usage_stats` (`api_key_id` populated alongside `context_id` and `workspace_id`).
- **Independent revocation** — the key can be deleted without flipping `is_public=false` on the context.
- **Last-used time** — the key's last-used time is updated once it passes the context check (`404` / `403` above), before the search runs, also when its own per-minute limit or its plan then refuses the search. A key refused before that keeps its row unchanged.
- **Owner statistics** ([#3035](https://github.com/kagura-ai/memory-cloud/issues/3035)) — while the operator switch `PUBLIC_SEARCH_TELEMETRY_ENABLED` is on, a search made with the bound key of a context whose public MCP endpoint is serving is recorded for the owner's statistics of that endpoint (route `rest`, caller `bound_key`; see [Statistics for the owner](public-mcp-usage-events.md#statistics-for-the-owner)). Anonymous searches, and searches of a context without a serving endpoint, are not recorded.

The bound key MUST be created with `bound_context_id` set (see API Keys Management); a regular owner-scoped or workspace-scoped key passed here is rejected with `403`.

### Visitors (`Kagura-Visitor`)

A server calling with a bound key may send the header `Kagura-Visitor: <value>`, one per search, so the owner's statistics can count distinct visitors per UTC day ([#3035](https://github.com/kagura-ai/memory-cloud/issues/3035)):

```bash
curl -X POST https://memory.example.com/api/v1/public/CTX_UUID/search \
  -H "Authorization: Bearer kagura_xxxxxxxxxxxx" \
  -H "Kagura-Visitor: 3f9c2a7d-visit" \
  -H "Content-Type: application/json" \
  -d '{"query": "What is Hebbian learning", "limit": 3}'
```

- The value is 1–64 characters of `[A-Za-z0-9_-]`, sent once. A malformed value or a repeated header is ignored (the search is served as usual, never refused); no header means no visitor.
- The server turns the value at once into a key valid for one UTC day and one endpoint and never stores or logs it as sent. Use a random value per visitor or per visit; never a user id, an e-mail address or anything else that names a person. Your application decides what one visitor is: one value per page view counts page views.
- It is read only with a bound key, while the operator switch is on, on a plan that gives bound keys an allowance, for a context whose public MCP endpoint is serving. An anonymous caller's header is never read.
- Only answered searches count a visitor.

### Error matrix

| Condition | Status |
|---|---|
| Context not found, deleted, or of a deleted workspace | `404` |
| Context is not public | `403` |
| API key supplied but invalid / expired, or public-bound while the workspace of its bound context is deleted or its owner no longer owns or belongs to it (checked before the context) | `401` |
| API key is not public-bound | `403` |
| API key is bound to a different context (CWE-639) | `403` |
| Per-key / shared rate limit exhausted | `429` `RATE-001`; `details.reason` (#3035): `anonymous_limit` (the context's shared bucket), `pre_auth_limit` (requests with `Authorization` per context, also on `/info`, counted before the key is verified; a search whose public-bound key verified and whose own per-key limit admitted it gives its count back, so valid keys do not use this limit up with searches, [#3054](https://github.com/kagura-ai/memory-cloud/issues/3054); a `/info` request with `Authorization` still counts, valid key or not, and never gives its count back, because `/info` has no per-key limit), `key_limit` (the bound key's own bucket), `key_not_provisioned` (the plan gives bound keys no allowance) |
| Public usage budget exhausted (anonymous, published context, #2805) | `429` `usage_budget_exhausted` |
| Public usage budget could not be charged (#2805) | `503` `temporarily_unavailable` (`Retry-After: 60`) |
| The workspace cannot run searches for now (#3035) | `503` `temporarily_unavailable` (`Retry-After: 300`), no reason given |
| Malformed body, including a malformed `filters` (#3261) | `422` `VAL-001`, `details.errors` |
| A `filters` field the context cannot filter on (#3261) | `422` `VAL-001`, `details.reason: "filter_field_not_filterable"`, `details.field`, `details.filterable_fields` |
| `filters` on a server whose vector store is not Qdrant (#3261) | `422` `VAL-001`, `details.reason: "filters_not_supported"` |

---

## OAuth2 APIs

### POST /api/v1/oauth/clients

Create a new OAuth2 client application.

**Request Body:**

```json
{
  "name": "My AI Application",
  "redirect_uris": ["https://myapp.com/callback"],
  "scopes": ["memory:read", "memory:write"],
  "grant_types": ["authorization_code", "refresh_token"]
}
```

**Response:**

```json
{
  "client_id": "client_abc123",
  "client_secret": "secret_xyz789",
  "name": "My AI Application",
  "created_at": "2025-11-22T10:00:00Z"
}
```

⚠️ **Important**: `client_secret` is shown only once. Store it securely.

---

### GET /api/v1/oauth/clients

List all OAuth2 clients for the authenticated user.

**Response:**

```json
{
  "clients": [
    {
      "client_id": "client_abc123",
      "name": "My AI Application",
      "scopes": ["memory:read", "memory:write"],
      "created_at": "2025-11-22T10:00:00Z"
    }
  ]
}
```

---

### DELETE /api/v1/oauth/clients/{client_id}

Delete an OAuth2 client.

**Response:**

```json
{
  "message": "Client deleted successfully"
}
```

---

### Authorization Code Grant (MCP clients)

Remote MCP clients register through Dynamic Client Registration
(`POST /api/v1/oauth/register`, always a public client) and sign in with the
authorization code grant and PKCE:

1. `GET /api/v1/oauth/authorize` with `response_type=code`, `client_id`,
   `redirect_uri`, `state`, `scope`, `code_challenge`,
   `code_challenge_method=S256` and `resource`. A signed-in user gets the
   consent page; anyone else is sent to sign in first. The consent page names
   the host the user is sent to after approving (with its port for a loopback
   redirect), and warns when every registered `redirect_uri` of the client is
   a loopback URI, since such a client's name cannot be verified.
   Each of `response_type`, `client_id`, `redirect_uri`, `scope`, `state`,
   `code_challenge` and `code_challenge_method` may be sent once; a repeated
   one gets the error page (`400`, `invalid_request`) on the GET and on the
   consent POST, without a redirect (a signed-out user is sent to sign in
   first, as for any request). `resource` may be repeated (RFC 8707);
   every value must name this server's MCP resource
   ([#2208](https://github.com/kagura-ai/memory-cloud/issues/2208)).
2. Approving redirects to `redirect_uri` with `code` and `state`. The consent
   page posts its form to `POST /api/v1/oauth/authorize` with the
   authorization request in the query string; the form sends only `confirm`,
   `default_context` and `csrf_token`, a token bound to the browser session.
   The OAuth parameters are read from the query only (form fields of the same
   name are ignored), and a missing or wrong `csrf_token` (for approving or
   denying) gets an error page (`400`, `invalid_request`) without a redirect
   or a stored code ([#2199](https://github.com/kagura-ai/memory-cloud/issues/2199)).
3. `POST /api/v1/oauth/token` with `grant_type=authorization_code`, `code`,
   `redirect_uri`, `client_id`, `code_verifier` and `resource`.
4. `POST /api/v1/oauth/token` with `grant_type=refresh_token` issues a new
   pair and revokes the old one.

**Body size.** `POST /api/v1/oauth/token`, the consent
`POST /api/v1/oauth/authorize`, `POST /api/v1/oauth/revoke` and
`POST /api/v1/oauth/introspect` refuse a form body over 16384 bytes, before it
is parsed, with `413` `invalid_request` (RFC 6749 JSON, `Cache-Control:
no-store`); the consent POST answers it without a redirect.

**Registration.** Each entry of `redirect_uris` is accepted on its own when
its host is `claude.ai`, `claude.com`, `anthropic.com`, `chatgpt.com`,
`chat.openai.com`, `platform.openai.com`, `cursor.sh` or `cursor.com` (or a
subdomain of one), or it is a loopback `http://localhost` / `127.0.0.1` /
`[::1]` URI and the `client_name` names a supported client, or (Gemini) it is
`https://oauth-redirect.googleusercontent.com`,
`https://oauth-redirect-sandbox.googleusercontent.com` or
`https://oauth-redirect-test.googleusercontent.com` exactly — no userinfo,
port, trailing dot or case variant, no subdomain — with the path
`/r/user_bound_custom-mcp-<one segment>` (RFC 3986 unreserved characters,
written as is or percent-encoded; no `..`, query, fragment or params), or (Muse) it is
`https://agent.meta.ai/api/hatch/oauth/callback`,
`https://muse.ai/api/hatch/oauth/callback` or
`https://platform.muse.ai/oauth/credential-test/callback` exactly, as written
([#2410](https://github.com/kagura-ai/memory-cloud/issues/2410),
[#2487](https://github.com/kagura-ai/memory-cloud/issues/2487)), or (Grok)
it is `https://grok.com/connectors-oauth-exchange-code/` exactly, as written,
trailing slash included
([#2779](https://github.com/kagura-ai/memory-cloud/issues/2779)), or (Cursor's
native callback) it is `cursor://anysphere.cursor-mcp/oauth/callback` exactly,
as written, never through `client_name` or loopback, the only non-http(s)
redirect URI registration accepts for a built-in client
([#3207](https://github.com/kagura-ai/memory-cloud/issues/3207)), or (Google
connected apps) it is listed in `GOOGLE_CONNECTED_APPS_REDIRECT_URIS`, as
written ([#2773](https://github.com/kagura-ai/memory-cloud/issues/2773)). A
registration gets the provider `google_connected_apps` only when every entry
it keeps is listed there; listed entries sent next to any other qualifying
entry are left out. Such a client keeps its refresh token: a refresh answers
with the same `refresh_token` and a new access token, which replaces the
previous one; every other client's refresh rotates the pair. For that client,
`POST /api/v1/oauth/revoke` with the current access token revokes the refresh
token too, also when it races a refresh (the access token that refresh
issued is revoked with it); an access token already replaced before the
revocation arrives matches nothing and is answered `200`. Entries
that do not qualify are left out of the registration (RFC 7591 §3.2.1): the
response's `redirect_uris` lists what was registered, and only those are
accepted at `/authorize` and `/token`, so compare it with what you sent. A
registration with no qualifying entry is refused with `invalid_client_metadata`
([#2232](https://github.com/kagura-ai/memory-cloud/issues/2232)). An entry that
is not a redirect URI pattern at all (not an `http`/`https` URL with a host,
or a `*` other than one trailing `/*` after a non-empty path) still fails the
whole request with `422` before these checks. Each entry
left out is logged as host and path (userinfo, query and fragment dropped, the Gemini
binding segment masked, at most 10 per registration plus a count). Registered
redirect URIs are stored as sent and compared exactly at `/authorize` and
`/token`.
Registrations are limited to 5 per minute per client address (`429`
`invalid_request` over it). `OAUTH_DCR_RATE_LIMIT_EXEMPT_CIDRS`
(comma-separated CIDR ranges, empty by default) exempts callers in those
ranges, for example a connector platform's published egress range; behind a
reverse proxy, set `FORWARDED_ALLOW_IPS` so the address is the caller's.
A malformed range stops the server at startup.

**Clients an operator added.** A `redirect_uris` entry none of the rules above
accepts is then looked up among the enabled entries of
[OAuth registration clients](#oauth-registration-clients): it qualifies when an
entry lists exactly that string. The entries are read at each registration, so a
change applies to the next one. A client's stored provider is that of its first
accepted URI: `operator_registered`, whatever the entry's name, when an
operator's entry accepted it, or the built-in value when a built-in client's URI
comes first. Such a client follows the rules of any other client: its refresh
rotates the token pair and the consent page shows the host it sends the user to.
The refusal of a registration never names the entries
([#3298](https://github.com/kagura-ai/memory-cloud/issues/3298)).

**Loopback redirects.** A `redirect_uri` that is `http` on `localhost`,
`127.0.0.1` or `[::1]` matches a registered loopback URI on any port
(RFC 8252 §7.3), so a native client may listen on an ephemeral port. The
scheme, host, path and query must still match: `localhost` and `127.0.0.1`
are different hosts. Every other `redirect_uri` is matched exactly (or by
its registered trailing `/*`). The stored
scope is the requested scopes the server defines (`scopes_supported`). A
registration that omits `scope`, or whose defined scopes include no
`memory:*` scope (for example `claudeai` or `openid offline_access`), gets the
default scope, which leaves out `memory:admin`; a registration may name
`memory:admin` in its `scope`.

**Authorization request rules.** They are checked before the consent page is
shown and again when it is submitted. A request that breaks one gets an error
page naming the `error` (HTTP 400) instead of the consent page, and nothing is
sent to the client. If the submitted consent breaks one, the response
redirects to the registered `redirect_uri` with `error`, `error_description`
and `state` (RFC 6749 §4.1.2.1). An unregistered `redirect_uri` always gets an
error page and no redirect.

| Rule | `error` |
|---|---|
| `code_challenge_method` must be `S256`, the only value in `code_challenge_methods_supported`. `plain`, or a `code_challenge` sent without a method (which means `plain`, RFC 7636 §4.3), is refused. | `invalid_request` |
| A public client (`token_endpoint_auth_method=none`, which includes every DCR client) must send a `code_challenge`. A confidential client may leave PKCE out; if it sends one, the rule above applies. | `invalid_request` |
| Scope, see below. | `invalid_scope` for an admin-managed client registered without a `memory:*` scope |
| `resource` (RFC 8707), when sent, must name this server's MCP resource, see below. | `invalid_target` |

**Scope.** The granted scope is the requested scopes that the client
registered and that the server defines (`scopes_supported`); any other
requested scope is dropped (RFC 6749 §3.3). When that leaves no `memory:*`
scope (the request named none the client registered, for example only
`openid` / `offline_access` or scopes the server does not define, or had no
`scope`), the client's registered scope that the server defines is granted
instead. A DCR client whose stored scope has no `memory:*` scope is treated as
registered with the default scope. `memory:admin` is granted only to a client
that registered it. The consent page lists the permissions of the granted
scope, and the token response's `scope` carries it.

**Resource.** The MCP resource is the `resource` published at
`/.well-known/oauth-protected-resource` (`FRONTEND_URL` plus `MCP_BASE_PATH`,
for example `https://<your-domain>/mcp`). A `resource` names it when it has the
same scheme and host (compared case-insensitively after dropping a trailing
dot and IDNA encoding; the default port may be given or left out) and its path
is `MCP_BASE_PATH` or a path beneath it, such as `/mcp/`,
`/mcp/w/<workspace-id>` or `/mcp/sse`. Its query and fragment are
ignored (`/mcp?profile=full` names it). Any other origin or path is
`invalid_target`. Codes and tokens store the published value.

**Token requests.** Errors use the RFC 6749 §5.2 body
`{"error": "...", "error_description": "..."}`.

- A parameter the token endpoint reads (`grant_type`, `code`, `redirect_uri`,
  `client_id`, `client_secret`, `code_verifier`, `refresh_token`, `scope`,
  `device_code`) may be sent once; a repeated one gets `invalid_request`.
  `resource` may be repeated (RFC 8707), and every value must name this
  server's MCP resource.
- `code_verifier` must match the `S256` challenge (`invalid_grant` otherwise).
  A public client that leaves it out gets `invalid_request`. A code issued
  without a `code_challenge` is not exchanged with a `code_verifier`
  (`invalid_request`, RFC 9700 §4.8).
- An authorization code, a refresh token and a device code each yield one
  token. A second exchange of a code, or a second refresh with a refresh
  token, gets `invalid_grant`, also when both are sent at the same moment. A
  device code is deleted when its token is issued, so a second poll is
  refused.
- The authorization code carries the `resource` of the authorization request.
  The token's audience (`aud` in `POST /api/v1/oauth/introspect`) is that
  `resource`, or else the token request's. A token request whose `resource`
  does not name this server's MCP resource gets `invalid_target`. When
  neither request sends `resource`, the token has no audience.
- Refresh: the requested `scope` cannot go beyond the original grant
  (`invalid_scope`). The new token keeps the audience of the refreshed one; an
  audience stored in another form of the MCP resource (for example
  `.../mcp/w/<workspace-id>`) is stored as the published value. A `resource`
  on the refresh request must name the MCP resource (`invalid_target`
  otherwise). A token without an audience, refreshed with the MCP resource as
  `resource`, gets that audience. A token whose audience is not a form of the
  MCP resource keeps it when the refresh omits `resource`; a refresh naming
  the MCP resource gets `invalid_target`.
- One more audience is recognised: the public base URL followed by
  `/resource/api-mcp`, which names the REST API and the MCP endpoint
  together. The MCP endpoint accepts a token bound to exactly that value (a
  query, a fragment, a trailing slash, a path beneath it or another origin
  does not match). The server assigns it to the clients the deployment lists
  in `OAUTH_SURFACE_AUDIENCE_CLIENTS` (empty by default; see the
  [deployment guide](deployment.md)), when a device token request or the
  refresh of a token without an audience sends no `resource`. It cannot be
  requested: sent as `resource` on an authorization or token request it gets
  `invalid_target`, like any value that is not the MCP resource. A token
  bound to it keeps it on a refresh without `resource`; a refresh that sends
  any `resource` gets `invalid_target` and does not consume the refresh
  token. When `MCP_BASE_PATH` is `/` (or a path above `/resource/api-mcp`)
  the value is a form of the MCP resource and this audience does not exist.

The token endpoint logs the grant type and the names of the parameters it
receives, not their values.

**Revocation and introspection.** Both endpoints take
`application/x-www-form-urlencoded` and authenticate the caller (#1741):

| Endpoint | Who may call | A token issued to another client |
|---|---|---|
| `POST /api/v1/oauth/revoke` (RFC 7009) | A public client by `client_id` (form, or HTTP Basic with an empty secret); a confidential client with its secret by HTTP Basic (`client_secret_basic`) or `client_id` + `client_secret` in the form (`client_secret_post`) | Left alone; the response is `200`, the same as for an unknown token |
| `POST /api/v1/oauth/introspect` (RFC 7662) | A confidential client with its secret, by either method. Public clients cannot introspect | `{"active": false}` |

A missing `client_id`, an unknown client or a wrong secret gets `401`
`invalid_client` with `WWW-Authenticate: Basic`, whose realm on an
[additional host profile](deployment.md#additional-public-host-names-issue-3355)
is the name of the profile (#3427). HTTP Basic together with a
form `client_secret`, or with a form `client_id` naming another client, gets
`400` `invalid_request`. Revoking a
refresh token also revokes the access token issued with it; revoking an
access token leaves its refresh token usable.

A form body over 16384 bytes gets `413` `invalid_request` on both endpoints,
before it is parsed and before the client is authenticated. A missing or
empty `token` gets `400` `invalid_request` (RFC 6749 JSON, `Cache-Control:
no-store`); before #2207 it was a `422` validation error.

---

### Device Authorization Grant (CLI / SDK login)

The Kagura Memory Python SDK (and any future first-party CLI) uses the
pre-registered `kagura-cli` public OAuth2 client to drive RFC 8628
device authorization grant — no client registration step is required
from the end user. From the terminal, `kagura auth login` does roughly:

1. SDK calls `POST /api/v1/oauth/device/authorize` with
   `client_id=kagura-cli`.
2. The server returns a `verification_uri` plus a short `user_code`.
3. The user opens `verification_uri` in a browser, signs in to Kagura
   Memory, picks the workspace they want to grant access to, and
   approves the consent screen.
4. The SDK polls `POST /api/v1/oauth/token` (with
   `grant_type=urn:ietf:params:oauth:grant-type:device_code`) and
   receives an `access_token` plus a `refresh_token` scoped to the
   chosen (user × workspace). An optional `resource` on the polling
   request must name this server's MCP resource (the rule above;
   `invalid_target` otherwise, checked before the authorization state)
   and becomes the token's audience. The device code is deleted when the
   token is issued: a later poll is refused, and its `user_code` no longer
   resolves on the `/device` page or through `POST /api/v1/oauth/device/verify`
   (`404`).
5. `kagura auth refresh` exchanges the refresh token for a new pair
   (refresh-token rotation is enforced server-side per RFC 6819
   §5.2.2.3 — the old access/refresh pair is revoked when a new pair
   is issued).
6. `kagura auth logout` calls `POST /api/v1/oauth/revoke` to revoke
   the issued tokens.

**Device authorization request.** `POST /api/v1/oauth/device/authorize`
takes `client_id` (required) and `scope` (optional, space-separated) in
either body encoding. The scope is granted by the rule of the authorization
code grant above:

```bash
# RFC 8628 §3.1 form encoding
curl -X POST http://localhost:8080/api/v1/oauth/device/authorize \
  -d client_id=kagura-cli -d scope=memory:read

# JSON
curl -X POST http://localhost:8080/api/v1/oauth/device/authorize \
  -H "Content-Type: application/json" \
  -d '{"client_id": "kagura-cli", "scope": "memory:read"}'
```

The media type is matched case-insensitively and parameters such as
`charset=utf-8` are ignored. In the form encoding, a parameter sent without a
value is treated as omitted and unrecognised parameters are ignored (RFC 6749
§3.1); a `%` that does not start a two-hex-digit escape makes the body
malformed. Errors use the RFC 6749 §5.2 body
`{"error": "...", "error_description": "..."}` with `Cache-Control: no-store`:

| Condition | Status | `error` |
|---|---|---|
| Unknown `client_id` | `400` | `invalid_client` |
| A [deployment-defined client](deployment.md#deployment-defined-oauth-clients-issue-3262) (its grant types are `authorization_code` and `refresh_token` only) | `400` | `unauthorized_client` |
| An admin-managed client registered without a `memory:*` scope | `400` | `invalid_scope` |
| Missing `client_id`, malformed body, `client_id` or `scope` sent twice | `400` | `invalid_request` |
| No `Content-Type`, or any other one (for example `text/plain` or `multipart/form-data`) | `400` | `invalid_request` |
| Body larger than 4096 bytes | `413` | `invalid_request` |
| The device authorization could not be stored | `500` | `server_error` |

The request limit below is counted before the body is read, so a refused
request counts against it too.

**Request limits.** The two unauthenticated device-flow steps are limited
per client address, counted over a one-minute window:

| Endpoint | Default limit | Setting | Over the limit |
|---|---|---|---|
| `POST /api/v1/oauth/device/authorize` (step 1) | 10 / min | `OAUTH_DEVICE_AUTHORIZE_RATE_LIMIT_PER_MINUTE` | `429` with the RFC 6749 §5.2 body `{"error": "invalid_request", "error_description": "..."}`, `Cache-Control: no-store` and `Retry-After: 60`. No device code is created. |
| `POST /api/v1/oauth/device/verify` (the `/device` page looking up the `user_code` in step 3) | 30 / min | `OAUTH_DEVICE_VERIFY_RATE_LIMIT_PER_MINUTE` | `429` with the standard error envelope (`message` set) and `Retry-After: 60`. Every lookup counts, whether the code exists or not. |

A client that gets a `429` should wait for `Retry-After` seconds before
retrying. If the rate-limit store (Redis) is unavailable, requests are let
through. Token polling (step 4) is not part of these limits; it is bounded
per device code by the `interval` / `slow_down` rules of RFC 8628 §3.5.

The limits key on the address the API server sees as the client
(`request.client.host`). Behind a reverse proxy this is the caller's address
only when uvicorn trusts the proxy's forwarded headers
(`--forwarded-allow-ips` / `FORWARDED_ALLOW_IPS`); otherwise all callers
share the proxy's budget.

Expired device codes are deleted by an hourly background job once they are
older than `OAUTH_DEVICE_CODE_RETENTION_SECONDS` past expiry (default
`3600`).

The `kagura-cli` row is seeded by alembic migration
`e10_624_seed_kagura_cli_client` and has these capabilities:

| Field | Value |
|---|---|
| `client_id` | `kagura-cli` |
| `client_name` | `Kagura Memory CLI` (shown on the `/device` consent page) |
| `token_endpoint_auth_method` | `none` (public client — no secret) |
| `grant_types` | `urn:ietf:params:oauth:grant-type:device_code`, `refresh_token` only |
| `scope` | `memory:read memory:write` |
| `redirect_uris` | `urn:ietf:wg:oauth:2.0:oob` (OOB sentinel for device-flow), `http://127.0.0.1:0/` (loopback wildcard reserved for future PKCE fallback) |

`memory:admin` is **intentionally excluded** from this client's scope
(narrowing-first ordering per #608 D1). Admin operations on memories
require a workspace-admin-managed client with an explicit non-default
scope grant — they are not reachable through the SDK device-flow login.

Workspace context is resolved at consent time from the signed-in
user's session, not from the client record (`owner_id=NULL`,
`workspace_id=NULL` on the seed row — same DCR pattern as #519).
Workspaces the user is not a member of are not selectable on the
`/device` consent screen.

SDK companion: `kagura-ai/kagura-memory-python-sdk#100`.

---

### Authorized apps and their default context

An OAuth grant can carry an MCP default context: a context-scoped tool called over a bearer token of that client without `context_id` runs in it (`?context=` on the MCP URL still wins). The consent page offers the choice when the app is authorized; these routes change it afterwards ([#2129](https://github.com/kagura-ai/memory-cloud/issues/2129)). Session auth only (like API key management: an API key or another app's token cannot change an app's default); only the caller's own grants are visible, and a `client_id` the caller holds no grant for is `404` like one that does not exist.

#### GET /api/v1/me/oauth/grants

The OAuth clients the caller holds a live token for (an access token or a refresh token not revoked), plus any with a stored setting, newest issuance first. Only tokens of the default host profile count; those of an additional one are listed as [connections](#connections-of-a-host-profile) there.

```json
[
  {
    "client_id": "abc123",
    "client_name": "Desktop App",
    "client_name_source": "self_declared",
    "state": "active",
    "scopes": ["memory:read", "memory:write"],
    "default_context_id": "b3abeabe-7ab1-44bd-8e52-18a191bda66b",
    "default_context_name": "my-project",
    "last_issued_at": "2026-10-20T09:00:00Z",
    "sources": [
      {
        "workspace_id": "0f0e3a52-6c0b-4a3e-9a53-0d5f1f8f2b11",
        "source_ref": "msrc_4fGh7KpQ2sTvWxYz1aBcDe"
      }
    ],
    "sources_available": true
  }
]
```

`state` says whether the grant still works ([#3364](https://github.com/kagura-ai/memory-cloud/issues/3364)):

| `state` | Meaning |
|---------|---------|
| `active` | The caller holds a token for the client that is not revoked and has an unexpired access token or a usable refresh token. |
| `reconnect_required` | The caller's tokens for the client have expired and none can be refreshed. The app has to be connected again. |
| `settings_only` | Only the setting saved for the client (its default context) is left, no token. |

`scopes` is the union of the scopes of the caller's usable tokens, so it is `[]` unless `state` is `active`. `last_issued_at` is when the newest token was issued (`null` for `settings_only`). It is neither the time the app last made a request nor a sign that the app is online. `default_context_name` is `null` when no default is set or the caller can no longer read the context.

`client_name_source` says where `client_name` comes from ([#3381](https://github.com/kagura-ai/memory-cloud/issues/3381)). It is `deployment` for a [deployment-defined client](deployment.md#deployment-defined-oauth-clients-issue-3262): the name is the one in the deployment's configuration, and it stays `deployment` while the client is listed, also after the operator removed its entry. It is `self_declared` for every other client: the name was sent by the client when it registered, or typed by the user who created the client, and the server did not check it. That includes a client that registered through an entry an operator added, because the entry allows a redirect URI, not a name. Treat a value not named here like `self_declared`. The field describes the origin of the stored name; it does not verify who runs the app.

`sources` says which `source_ref` the memories the app created carry ([#3365](https://github.com/kagura-ai/memory-cloud/issues/3365)), so that `GET /api/v1/memory/list?source_ref=...` lists them (with `include_turns=true` also the stored conversation turns, which count here). There is one entry per workspace the caller is a member of and in which a memory of the caller, not in the trash and in a context the caller can read, carries the reference. It is `[]` before the app's first write for the caller, and it does not tell that another member used the app in a workspace. An app that registered again has another `client_id` and its own entries. A `source_ref` identifies a client registration within a workspace; it is not proof of who wrote a memory. `sources_available` is `false` when the server could not read the sources while it built this answer; `sources` is then `[]` and does not mean that the app wrote nothing. The other fields are complete, and disconnecting the app or changing its default does not depend on that read. See [creation source](mcp-tools.md#creation-source).

#### PUT /api/v1/me/oauth/grants/{client_id}/default-context

```json
{ "default_context_id": "b3abeabe-7ab1-44bd-8e52-18a191bda66b" }
```

Sets the grant's default (`null` clears it) and returns the grant in the shape above. The context must be readable by the caller now (viewer); otherwise `404` `Context not found`.

#### DELETE /api/v1/me/oauth/grants/{client_id}/default-context

Clears the grant's default. `204 No Content`.

#### DELETE /api/v1/me/oauth/grants/{client_id}

Disconnects the app from the caller's account ([#3262](https://github.com/kagura-ai/memory-cloud/issues/3262)): the caller's access and refresh tokens for the client, the caller's pending authorization codes and approved device codes for it and the grant's setting (its default context) are deleted, so a code exchange or device poll that comes later gets no token. Only what was issued on the default host profile is deleted (#3424): connections of an additional host profile stay and are ended [there](#connections-of-a-host-profile). Other users' grants of the same app, the caller's grants of other apps and the client itself are unchanged; connecting again on the default profile needs a new consent, which counts as a new authorization (the new-authorization email is sent again). Works for every client the caller holds a grant for, a deployment-defined client included, and for an app the caller approved that has not collected its token yet (a pending authorization code or an approved device code, which the list above does not show). It works in every `state`. `204 No Content`; `404` when the caller holds no grant, pending code or approved device code for `client_id` on the default host profile.

### Connections of a host profile

On an [additional host profile](deployment.md#oauth-codes-and-tokens-of-a-host-profile-issue-3407) an account lists and ends its OAuth connections one by one (#3414). A connection is one approval of an app, with every token issued from it: two approvals of the same app are two connections, and a refresh keeps the connection and its id. Session auth only, with a session of that profile; only the caller's own connections on the profile of the request are visible. The routes exist only while `HOST_PROFILES` lists an entry, and answer `404` like an unknown path on the default host profile. A profile is enabled only [outside production](deployment.md#trying-a-host-profile-outside-production-issue-3421); in every other deployment neither is reached.

#### GET /api/v1/me/oauth/connections

The connections that still work: those with a token that is not revoked and has an unexpired access token or a usable refresh token. Newest issue first.

| Query parameter | Default | Meaning |
|-----------------|---------|---------|
| `limit` | `50` | The most connections of a page, 1 to 100 |
| `cursor` | none | `next_cursor` of the page before |

```json
{
  "connections": [
    {
      "grant_id": "5f0c0f5e-7d2e-4b1a-9d0e-3c3f5b0f6a11",
      "client_name": "Example Connector",
      "scopes": ["memory:read"],
      "first_issued_at": "2026-10-20T09:00:00Z",
      "last_issued_at": "2026-10-21T09:00:00Z",
      "sources": [
        {
          "workspace_id": "0f0e3a52-6c0b-4a3e-9a53-0d5f1f8f2b11",
          "source_ref": "msrc_4fGh7KpQ2sTvWxYz1aBcDe"
        }
      ],
      "sources_available": true
    }
  ],
  "next_cursor": null
}
```

`client_name` is the stored name of the client and `scopes` are the scopes of the usable tokens. `first_issued_at` is when the first token of the connection was issued, `last_issued_at` when the newest one was; neither is the time of the app's last request. `sources` and `sources_available` mean what they mean in the list above, but only the workspace of the host profile is looked at. A source belongs to the client registration, not to one connection, so two connections of one client show the same.

`next_cursor` is `null` on the last page. A connection that is refreshed between two pages moves to the front of the list and is not on a later page; read the first page again to see it.

#### DELETE /api/v1/me/oauth/connections/{grant_id}

Ends one connection: its pending authorization code is deleted and its access and refresh tokens are revoked at once. The caller's other connections, also those of the same app, go on. A connection that is no longer listed because its token expired can still be ended. `204 No Content`.

| Status | Error | When |
|--------|-------|------|
| `400` | `cursor_invalid` | `cursor` is not one of this list |
| `401` | | No session of the host profile, or the account may not use the profile |
| `404` | `HTTP-404` | `grant_id` is not a UUID in its canonical form in lower case: such a path does not exist, and the session is not read for it |
| `404` | `RES-001` | `grant_id` is unknown, of another account, of another host profile, or already ended: one answer for all of them |
| `422` | | `limit` or the length of `cursor` is out of its bounds |
| `503` | `AUTH-304` | Whether the account may use the profile could not be read |

---

## API Keys Management

### POST /api/v1/config/api-keys

Create a new API key (Admin only).

**Request Body:**

```json
{
  "name": "Production API Key",
  "scopes": ["memory:read", "memory:write"],
  "expires_at": "2026-11-22T00:00:00Z",
  "default_context_id": "b3abeabe-7ab1-44bd-8e52-18a191bda66b"
}
```

`default_context_id` (optional, [#2129](https://github.com/kagura-ai/memory-cloud/issues/2129)) is the key's MCP default context — see [PATCH](#patch-apiv1configapi-keyskey_id). A context you cannot read is `404` `Context not found`, and no key is created.

**Response:**

```json
{
  "id": "akey_3fJ0kQ9pLm2ZtX7cVb1NaR",
  "name": "Production API Key",
  "key": "kagura_abc123xyz789",
  "scopes": ["memory:read", "memory:write"],
  "created_at": "2025-11-22T10:00:00Z",
  "expires_at": "2026-11-22T00:00:00Z"
}
```

⚠️ **Important**: The `key` value is shown only once. Store it securely.

`name` is 1–100 characters. Names starting with `connector:` are reserved for
the write keys the server mints for ai-worker connectors and are refused with
`422` ([#1944](https://github.com/kagura-ai/memory-cloud/issues/1944)); the
same applies to every key created through the API (owner-provisioned member
keys and public-bound keys included).

---

### GET /api/v1/config/api-keys

List all API keys (Admin only).

**Response:**

```json
{
  "keys": [
    {
      "id": "akey_3fJ0kQ9pLm2ZtX7cVb1NaR",
      "name": "Production API Key",
      "scopes": ["memory:read", "memory:write"],
      "created_at": "2025-11-22T10:00:00Z",
      "expires_at": "2026-11-22T00:00:00Z",
      "last_used_at": "2025-11-22T15:30:00Z",
      "revoked_at": null
    }
  ]
}
```

---

### PATCH /api/v1/config/api-keys/{key_id}

Set or clear the key's MCP default context ([#2129](https://github.com/kagura-ai/memory-cloud/issues/2129)) — the only field this route changes. A context-scoped MCP tool called with this key and without `context_id` runs in it; `?context=` on the MCP URL still wins.

```json
{ "default_context_id": "b3abeabe-7ab1-44bd-8e52-18a191bda66b" }
```

`null` clears it. The context must be readable by the key's owner now, within the key's workspace scope; otherwise `404` `Context not found`. A public-bound or agent-bound key cannot carry one (`422`; an agent key uses its agent's default binding), and a revoked key is `400`. Returns the key in the list shape. The create, list and regenerate responses carry `default_context_id` and `default_context_name` (`null` when none is set or the owner can no longer read the context); regenerating a key keeps its default. A context in the trash stays the default (and is not readable) until it is restored or purged; purging clears it. A connector's shared key cannot carry one either (`422`), and it cannot be regenerated here or through the member credentials either (`422`, [#1952](https://github.com/kagura-ai/memory-cloud/issues/1952)): its connector holds the secret, so rotate it with `POST /api/v1/workspace-connectors/{connector_id}/rotate-kmc-key`. That rotation returns the new key only to the key's owner; when someone else rotates it, `kmc_api_key` is `null` (`kmc_api_key_returned: false`) and the connector's worker receives the new key with its configuration.

---

### DELETE /api/v1/config/api-keys/{key_id}

Permanently delete an API key (Admin only).

`key_id` is the key's public id from the list or create response: `akey_` followed by 22 letters and digits. The integer database id is not accepted (an integer path id returns `422`), and a key that is not yours returns the same `404` as one that does not exist. The same applies to `/revoke`, `/regenerate` and `/stats`, to the share-key, resource-token and invitation routes (`skey_…`, `rtok_…`, `winv_…`), and to `DELETE /api/v1/workspaces/{workspace_id}/members/{user_id}/credentials/api-keys/{key_id}`.

`/regenerate` of a workspace-scoped key also returns that `404` while the key's owner does not hold the workspace (the condition under which the key authenticates, [#2928](https://github.com/kagura-ai/memory-cloud/issues/2928)), and so does `/regenerate` of a public-bound key while its owner does not hold the workspace of its bound context or that context is deleted ([#3047](https://github.com/kagura-ai/memory-cloud/pull/3047)). Deleting or revoking your own key always works; the workspace's operation history records it only while you hold that workspace.

**Response:**

```json
{
  "message": "API key deleted successfully"
}
```

---

### POST /api/v1/config/api-keys/{key_id}/revoke

Revoke an API key (soft delete, preserves audit trail).

**Response:**

```json
{
  "message": "API key revoked successfully"
}
```

---

### Share keys (`/api/v1/config/share-keys`)

A share key (`kagura_sk_…`) lets its holder run `POST /api/v1/share/recall` and `GET /api/v1/share/sessions` against one context, read-only, for at most 30 days. Minting it (`POST /api/v1/config/share-keys`) takes OWNER-level access to that context: on a shared context the workspace owner or an admin, or a member holding the context's owner role whose access list reaches it; on a private context only its creator (or an account linked to the creator); always with a plan seat. The management routes are session-only. A context that stores conversation turns, or still holds stored turns, gets no share key: minting answers `409 RES-002` with `details.reason` `store_turns_on` or `stored_turns_remain` ([#3091](https://github.com/kagura-ai/memory-cloud/issues/3091)). Minting a key also takes back Sleep's experimental lane picks in the context, in the same transaction ([#3245](https://github.com/kagura-ai/memory-cloud/issues/3245), as when a context is made shared: see [Lane picker decisions](#lane-picker-decisions-3245)); while a Sleep run of that context holds picks or picked rows it has not committed, minting answers `409 RES-002` with `Retry-After` and mints nothing. While a live key exists the lane jobs do not run there (`sleep_jobs_state` `not_private`); revoking it restores no pick.

**Lifetime ([#2930](https://github.com/kagura-ai/memory-cloud/issues/2930)).** A share key never outlives its creator's right to share the context: on every request the creator must have that OWNER-level access. When the creator leaves the workspace, loses the context's owner role, loses the context from the access list or has no plan seat (until seated again), the share routes answer `401` "Invalid or missing share key", the same answer as for an unknown, revoked or expired key or a deleted context or workspace; a refused request records no use of the key. Removing a member revokes the member's share keys for that workspace's contexts; deleting or erasing an account deletes its share keys, and migration `f57_2930_share_key_creators` deletes those whose creating account does not exist.

**`GET /api/v1/config/share-keys`** lists the caller's own share keys, newest first. With `?context_id=<uuid>` (experimental): every share key bound to that context, whoever created it (`user_id` names the creator), for a caller with OWNER-level access to it (the rule minting applies); anyone else gets `404` `Context not found`, and a caller with that access gets `403` `SLOT-001` while the workspace is slot-suspended.

**`POST /api/v1/config/share-keys/{key_id}/revoke`** revokes a key (`204`). Allowed for its creator and for a caller with OWNER-level access to its context (the rule minting applies); never blocked by a slot suspension. An unknown id, an already revoked key and a key the caller may not revoke answer the same `404` `Share key not found`. The `credential.revoked` operation record names the caller as actor and the creator as subject.

---

## External API Keys (BYOK)

Workspace-level provider credentials (OpenAI, Anthropic, Cohere, Voyage, …), stored encrypted and returned masked. Every route requires the workspace `Owner` role (Issue #381) and acts on the caller's current workspace.

| Endpoint | With `ENABLE_BYOK=false` | Purpose |
|---|---|---|
| `GET /api/v1/external-keys` | open | List the stored keys (`{"keys": [...], "total": n, "accepted_key_kinds": [...], "reranker_notices": {...}}`) |
| `POST /api/v1/external-keys` | `404` | Store a key (`key_name`, `provider`, `value`, optional `enabled`, `acknowledged_notice_version` for a reranker key) |
| `PUT /api/v1/external-keys/{key_name}` | `404` | Replace a key's value (`value`, `acknowledged_notice_version` for a reranker key) |
| `PATCH /api/v1/external-keys/{key_name}/toggle` | open | Enable / disable a key (`{"enabled": bool}`, `acknowledged_notice_version` to enable a reranker key) |
| `DELETE /api/v1/external-keys/{key_name}` | open | Remove a key |

The `404` on the two write routes is answered before authentication, so every caller sees the same response. List, toggle and delete stay open so an owner can always see and withdraw a credential that was stored before provisioning was turned off.

A key object:

```json
{
  "key_name": "OPENAI_API_KEY",
  "provider": "openai",
  "masked_value": "sk-p****9f2a",
  "user_id": "user_abc",
  "enabled": true,
  "is_protected": false,
  "created_at": "2026-01-10T09:00:00Z",
  "updated_at": "2026-01-10T09:00:00Z"
}
```

### Accepted kinds and the reranker notice (Issue #3393)

`accepted_key_kinds` of the list lists the kinds of keys the deployment accepts now: `llm`, `embedding`, `reranker` (`BYOK_KEY_KINDS`; empty with `ENABLE_BYOK=false`). With a narrowed `BYOK_KEY_KINDS`, storing, replacing or enabling a key of a provider that serves none of the named kinds, or of a provider that is not one of `openai`, `anthropic`, `gemini`, `self_hosted`, `ollama_cloud`, `voyage` and `cohere`, answers `403 BYOK-001` with `details` `{"gate": "deployment", "provider", "accepted_kinds"}`. Listing, disabling and deleting stay open. With `ENABLE_BYOK=false` storing and replacing answer the `404` above, and a stored key can still be enabled.

A Voyage AI (`voyage`) or Cohere (`cohere`) key makes recalls that rerank send the search query and the text of the candidate memories to that provider. `POST`, `PUT` and `PATCH …/toggle` with `{"enabled": true}` therefore need `acknowledged_notice_version`, equal to the provider's current entry in `reranker_notices` (`{"voyage": "<version>", "cohere": "<version>"}`), also when a key is stored disabled or the value of a disabled key is replaced. Otherwise they answer `422 BYOK-002` with `details` `{"reason": "missing" | "outdated", "provider", "notice_version"}` and change nothing. Send the version only after the owner has seen and confirmed the notice; the server records the account, the workspace, the provider, the version and the time. The field is ignored for other providers and by a toggle with `{"enabled": false}`. See [Key-based reranking](deployment.md#key-based-reranking--issue-3393).

The search-config response of a context (`GET` / `PUT /api/v1/contexts/{context_id}/search-config` and its reset) has two read-only fields about such keys, without key material:

- `external_reranker_provider`: `"voyage"`, `"cohere"` or `null`. The provider that recalls of this context which rerank send to now. `null` when they send to none, or when it could not be read. A recall over several contexts (`context_ids`) is sent only when reranking with the key is on in all of them. `GET /api/v1/contexts/{context_id}` answers it too, for every reader of the context.
- `reranker_key_provider`: `"voyage"`, `"cohere"` or `null`. The provider of the stored key this context can use, whether or not it reranks now.

### Protected keys (`is_protected`, Issue #1613)

`is_protected` is `true` while the key can be neither deleted nor disabled; the web UI shows such a row as "Required". Only `OPENAI_API_KEY` can be protected, and only while something would break without it — all of:

- `ENABLE_BYOK=true` and `RESOLVE_STORED_BYOK_KEYS=true` (the defaults). With either off, no key is protected.
- OpenAI embeddings are in use: the deployment runs `EMBEDDING_PROVIDER=openai`, **or** the workspace has at least one live (not deleted) context whose embedding model is an OpenAI model.
  A legacy context that has no search-config row yet counts too: its next recall creates the row with the default OpenAI model, so the key would be needed right after it was deleted.

So on a deployment whose embeddings do not use OpenAI, a stored `OPENAI_API_KEY` is an ordinary key: deletable, and it can be disabled.

While a key is protected:

- `DELETE` answers `400`; the envelope's `message` is the reason, e.g. `{"error": "HTTP-400", "message": "Cannot delete OPENAI_API_KEY: OpenAI embeddings are in use by 2 contexts of this workspace.", "details": {}}`.
- `PATCH …/toggle` with `{"enabled": false}` (and `POST` with `"enabled": false`) answers `400` with a generic `message` (`Request failed`) and the structured reason under `details.detail`: `{"error": "cannot_disable_embeddings", "message": "Cannot disable OPENAI_API_KEY: OpenAI embeddings are in use by this deployment (EMBEDDING_PROVIDER=openai)."}`. Branch on `details.detail.error`, not on the top-level `error` (`HTTP-400`).
  This refusal alone also covers a key stored under another name whose `provider` is `openai` (possible through the API only): the embedding service selects the stored key by provider, so disabling it would break embeddings just the same. Such a key was never refused on `DELETE` and still is not, so it reports `is_protected: false`.

Status codes and body shapes are the same as before #1613; only the messages changed, and the refusals no longer fire when nothing reads the key. Re-enabling a disabled key is never refused by this rule.

---

## Beta Invite APIs

Closed-beta invite links (Issues #1581, #1595): a signed-in user mints a one-time link that lets one new person through the admin-configured signup gate. Off by default — every route below answers a plain `404` (before authentication) unless the deployment sets `ENABLE_BETA_INVITES=true`; `GET /api/v1/system/info` → `features.beta_invites` reports availability. Inviter routes accept a session cookie only (no API keys). See [Closed-beta invite links](deployment.md#closed-beta-invite-links-issue-1581) for the operator view.

| Endpoint | Auth | Purpose |
|---|---|---|
| `GET /api/v1/beta-invites/me` | session | The caller's quota standing and their invites, newest first |
| `POST /api/v1/beta-invites` | session | Mint a link (`201`), optionally labelled — the response carries the URL, once |
| `POST /api/v1/beta-invites/{id}/reissue` | session | Replace an own `active` / `expired` invite with a fresh link carrying the same label (`201`, same payload as mint) |
| `DELETE /api/v1/beta-invites/{id}` | session | Revoke an own, unused invite (`204`; idempotent) |
| `GET /api/v1/beta-invites/{token}/preview` | none | Landing-page check: is this link still usable? Read-only, per-IP rate-limited (30/min) |

`GET /api/v1/beta-invites/me`:

```json
{
  "quota": 4,
  "used": 2,
  "active": 1,
  "redeemed": 1,
  "remaining": 2,
  "invites": [
    {
      "id": "0b9f6c1e-5d0a-4a3e-9d57-2f4f3f6f8a11",
      "status": "active",
      "label": "Alice (university)",
      "created_at": "2026-09-01T12:00:00Z",
      "expires_at": "2026-09-08T12:00:00Z",
      "redeemed_at": null,
      "revoked_at": null,
      "redeemed_email": null
    },
    {
      "id": "5a0e2f0c-3c55-4f0e-8a55-0d6c1c0b7e42",
      "status": "redeemed",
      "label": null,
      "created_at": "2026-08-30T09:00:00Z",
      "expires_at": "2026-09-06T09:00:00Z",
      "redeemed_at": "2026-08-31T18:20:00Z",
      "revoked_at": null,
      "redeemed_email": "bob@example.com"
    }
  ]
}
```

- `status` is derived: `revoked` > `redeemed` > `expired` > `active`.
- `used` counts the invites occupying a quota slot; `active` (unused, still valid) and `redeemed` are its two parts — `active + redeemed == used` always. Expired and revoked invites free their slot.
- `quota` and `remaining` are `null` for a system admin (unlimited). Only in `SYSTEM_ADMIN_MODE=session`: in `off` / `service` an admin-role account is capped like everyone (#2767).
- `label` (since #1595) is the inviter's own note, or `null`. Only the inviter ever sees it.
- `redeemed_email` (since #1595) is the **current** e-mail of the account a `redeemed` invite admitted — the inviter vouched for that person, so they may see who it was. It is `null` for every other status, and `null` for a redeemed invite whose account no longer exists (erased) or whose allowlist entry an admin removed: it is read from the live account, never from a stored copy. #1581 exposed the lifecycle only; this field reverses that on purpose.

`POST /api/v1/beta-invites` → `201`. The JSON body is optional — sending no body at all (what clients written before #1595 do) mints an unlabelled invite:

```json
{ "label": "Alice (university)" }
```

`label` is free text for the inviter's own bookkeeping (a name, an address): surrounding whitespace is trimmed, an empty value means no label, and more than 100 characters, any control character (`U+0000`–`U+001F`, `U+007F`) or text that is not valid Unicode (a lone surrogate such as the JSON escape `"\ud800"`) is a `422` (`VAL-001`; the rejected value is never echoed). There is no endpoint to edit a label afterwards.

```json
{
  "id": "0b9f6c1e-5d0a-4a3e-9d57-2f4f3f6f8a11",
  "url": "https://your-domain.com/join/<token>",
  "expires_at": "2026-09-08T12:00:00Z",
  "label": "Alice (university)"
}
```

The link is valid for 7 days and works once. Only a hash of the token is stored, so the URL cannot be shown again — reissue the invite if the link is lost.

`POST /api/v1/beta-invites/{id}/reissue` → `201`, no request body, the same payload as mint. In one transaction it revokes `{id}` and mints a replacement with the same label; the old link stops working immediately. Allowed for the caller's own `active` and `expired` invites. Reissuing an `active` invite never changes the quota standing (the revoked link frees the slot the new one takes); an `expired` invite held no slot, so reissuing one needs a free slot like any mint. A second request for the same `{id}` — a double-click — is a `409` and mints nothing.

`GET /api/v1/beta-invites/{token}/preview` → `200 {"valid": true, "expires_at": "…"}`.

| Status | `error` | When |
|---|---|---|
| `404` | `HTTP-404` | Feature disabled (every route) |
| `404` | `RES-001` | Preview: unknown, revoked or malformed token · Revoke / reissue: unknown id or someone else's invite |
| `409` | `BETA-INVITE-001` | Mint, or reissue of an `expired` invite: the caller already holds `quota` invites (`details.reason` = `"quota_exceeded"`, `details.quota`). A refused reissue leaves the invite as it was |
| `409` | `BETA-INVITE-002` | Revoke / reissue: the invite was already used (`details.reason` = `"already_redeemed"`) |
| `409` | `BETA-INVITE-003` | Reissue: the invite was already revoked (`details.reason` = `"already_revoked"`). Revoke stays idempotent instead |
| `422` | `VAL-001` | Mint: `label` too long, contains a control character, is not a string, or is not valid Unicode |
| `410` | `RES-003` | Preview: expired or already redeemed |
| `429` | `RATE-001` | Preview: per-IP limit exceeded |

**Redeeming a link** is not an API call of its own: the landing page sends the invitee to `GET /api/v1/auth/{google|github}/login?return_to=…&invite=<token>`. The token's hash rides along with the OAuth state, and the signup gate spends the invite at the callback **only if it would otherwise have blocked the sign-in**. A malformed `invite` value is ignored rather than rejected.

---

## Referral APIs

The referral program: a user shares a code, a new user redeems it, and both get a higher memory limit. Off by default — both routes answer a plain `404` (before authentication) unless the deployment sets `ENABLE_REFERRALS=true`; `GET /api/v1/system/info` → `features.referrals` reports availability. Session cookie only (no API keys). See [Referral program](deployment.md#referral-program) for the link form, the screens and the settings, and [Referral ledger](#referral-ledger) for the admin routes.

| Endpoint | Purpose |
|---|---|
| `GET /api/v1/referrals/me` | The caller's code and standing. The first call creates the code |
| `POST /api/v1/referrals/redeem` | Redeem somebody's code: body `{"code": "<code>"}`, 1–24 characters (`201`) |

`GET /api/v1/referrals/me`:

```json
{
  "code": "q3Zx-8VbN_t0LrKe",
  "max_grants": 3,
  "used_grants": 1,
  "remaining_grants": 2,
  "referee_reward_memories": 500,
  "referrer_reward_memories": 500,
  "earned_memories": 500,
  "can_redeem": false,
  "redeem_window_ends_at": "2026-09-04T12:00:00Z"
}
```

- `referee_reward_memories` is added to the invited user's memory limit, `referrer_reward_memories` to the caller's for each referral. Either may be `0`.
- `can_redeem` and `redeem_window_ends_at` ([#3310](https://github.com/kagura-ai/memory-cloud/issues/3310)) are about the caller as an invited user. The window is `REFERRAL_REDEEM_WINDOW_HOURS` from the caller's sign-up (`null`: no end). `can_redeem` is `true` while it is open and no grant names the caller as the invited user. A revoked grant counts: a user is referred at most once.

`GET /api/v1/auth/me` → `user.created_at` and `user.server_time` ([#3310](https://github.com/kagura-ai/memory-cloud/issues/3310)): when the account was created and the server's time of the answer (ISO 8601, UTC). The web UI redeems a code kept from a referral link by itself only for an account created after the code was entered: it compares the account's age (`server_time` − `created_at`) with the code's age in the browser, so a wrong browser clock does not matter.

`POST /api/v1/referrals/redeem` → `201`:

```json
{
  "id": "8f0e7c52-0b51-4b0e-9a55-6d1f5f0f2c10",
  "granted_at": "2026-09-01T12:00:00Z",
  "referrer_bonus_memories": 500,
  "referred_bonus_memories": 500,
  "revoked_at": null
}
```

| Status | `error` | When |
|---|---|---|
| `400` | `REFERRAL-001` | Unknown code, or its owner has no referral left. The two are not told apart on purpose |
| `400` | `REFERRAL-002` | The caller's own code |
| `400` | `REFERRAL-003` | The caller already redeemed a code (also after that grant was revoked), whatever the submitted code |
| `400` | `REFERRAL-004` | The redeem window is over (`details.window_hours`), whatever the submitted code |
| `409` | `RES-002` | A workspace to credit was busy. Nothing was paid; the call may be sent again |
| `404` | `HTTP-404` | Program disabled (both routes) |

The bonus is part of the workspace's effective memory limit. `GET /api/v1/workspace/usage/current` names it in the `memories` entry of `quota_usage` as `referral_bonus` (already in `limit` and in `bonus`), and `GET /api/v1/workspaces/{workspace_id}/plan` as `quotas.referral_memory_bonus` (already in `quotas.memory_limit`).

---

## System APIs

### GET /health

Health check endpoint.

**Response:**

```json
{
  "status": "healthy",
  "timestamp": "2025-11-22T10:00:00Z"
}
```

---

### GET /api/v1/system/info

System information. Public (no authentication): the version plus non-sensitive deployment feature flags that the web UI reads before a workspace context exists. The `version` reflects the running server (current stable: see [GitHub Releases](https://github.com/kagura-ai/memory-cloud/releases)).

**Response:**

```json
{
  "name": "Kagura Memory Cloud",
  "version": "<server_version>",
  "description": "Remote MCP Server + Web Management",
  "environment": "production",
  "terms_version": null,
  "announcement_consent_version": null,
  "chatgpt_app_url": null,
  "claude_directory_url": null,
  "connect_help_url": null,
  "referral_help_url": null,
  "kagura_public_return_url": null,
  "search_defaults": {
    "use_rerank": false,
    "reranker_provider": "voyage",
    "reranker_model": "rerank-3-lite",
    "content_chunks_enabled": false
  },
  "features": {
    "system_admin": true,
    "neural_memory": true,
    "research_tools": false,
    "plan_page": false,
    "byok": true,
    "cost_display": true,
    "managed_connectors": false,
    "managed_llm": false,
    "referrals": false,
    "beta_invites": false,
    "email_signup": false,
    "open_registration": false,
    "provider_link_confirmation": false,
    "public_mcp_domains": false,
    "require_mfa_for_password": false,
    "reranking": true,
    "platform_reranker": false,
    "reranker_keys": true,
    "byok_key_kinds": ["llm", "embedding", "reranker"]
  }
}
```

`features.email_signup` is `ENABLE_EMAIL_SIGNUP` (and `false` while `PASSWORD_LOGIN_ENABLED` is `false`) and `features.open_registration` is `ALLOW_REGISTRATION` as configured (it is ignored while the signup gate is on) — see [Email + password sign-up](#email--password-sign-up).

`features.provider_link_confirmation` is `ENABLE_PROVIDER_LINK_CONFIRMATION` while a mail backend other than `logging` is configured: when true, a sign-in that ends at `email_in_use` may have mailed a confirmation link to an email sign-up account — see [Provider link confirmation](#provider-link-confirmation). It is per deployment and says nothing about any address.

`features.require_mfa_for_password` is `true` while `REQUIRE_MFA_FOR_PASSWORD` is `admins` or `all` and password sign-in is on ([#3162](https://github.com/kagura-ai/memory-cloud/issues/3162)); the value itself is not published.

`features.password_login` is `PASSWORD_LOGIN_ENABLED` (default `true`, [#3162](https://github.com/kagura-ai/memory-cloud/issues/3162)). Read it as `password_login !== false`: an older backend does not send it. While it is `false`, `features.email_signup` is `false` too.

`features.sleep_experimental_jobs` is `SLEEP_EXPERIMENTAL_JOBS_ENABLED` (default `false`, [#3245](https://github.com/kagura-ai/memory-cloud/issues/3245)): while it is `false` no experimental Sleep job runs, whatever a context's switches say — see [Experimental Sleep jobs](sleep-maintenance.md#experimental-sleep-jobs-3245).

`features.platform_reranker` and `features.reranker_keys` ([#3393](https://github.com/kagura-ai/memory-cloud/issues/3393)) are the two ways to rerank: the first is true when the deployment [configures a reranker of its own](deployment.md#when-the-self-hosted-reranker-is-available) (`SELF_HOSTED_BASE_URL` alone does not), the second when a workspace owner can store a Voyage AI or Cohere key; both are `false` with `ENABLE_RERANKING=false`. `features.reranking` keeps its meaning and is `false` on a deployment whose default provider is `self_hosted` without a configured reranker, also while `features.reranker_keys` is `true`. `features.byok_key_kinds` lists the kinds of keys that can be stored (`[]` with `ENABLE_BYOK=false`).

`features.public_mcp_domains` is `MCP_PUBLIC_DOMAINS_ENABLED`: when true, owners may bind verified custom domains to their public MCP endpoints ([#2809](https://github.com/kagura-ai/memory-cloud/issues/2809), [Custom domains of a public MCP endpoint](#custom-domains-of-a-public-mcp-endpoint)). It says nothing about the deployment's hosts.

`search_defaults` are the reranker values and the content chunk flag (`DEFAULT_CONTENT_CHUNKS_ENABLED`) new contexts are created with (provider and model names only). Each `features` flag mirrors a deployment setting (`ENABLE_*`, `MANAGED_LLM_PROVIDER`); the values above are illustrative, not the defaults of every deployment. `terms_version` is the deployment's `TERMS_VERSION`, or `null` when it is empty (server-side terms acceptance off) — see [Terms-of-service acceptance](#terms-of-service-acceptance). `announcement_consent_version` is the version of the announcement-email consent wording while `ANNOUNCEMENT_EMAILS_ENABLED` is on, `null` otherwise — see [Announcement-email consent](#announcement-email-consent). `chatgpt_app_url` is the deployment's `CHATGPT_APP_URL` (the public URL of its app in ChatGPT's app directory), or `null` when it is empty — see [Client directory links](deployment.md#chatgpt-app-link-issue-2760). `claude_directory_url` is the deployment's `CLAUDE_DIRECTORY_URL` (the public URL of its connector in Claude's connector directory) and `connect_help_url` its `CONNECT_HELP_URL` (its own page on connecting AI clients), each `null` when empty — same section. `referral_help_url` is the deployment's `REFERRAL_HELP_URL` (its own page about its referral program), or `null` when it is empty — see [Referral program](deployment.md#referral-program). `kagura_public_return_url` is the deployment's `KAGURA_PUBLIC_RETURN_URL` (the https address the plan page links back to after a visit from the application), or `null` when it is empty — see [Link back to the application on the plan page](deployment.md#link-back-to-the-application-on-the-plan-page-issue-2950). `features.system_admin` is `true` only when this process serves the system-admin surface to signed-in admins (`SYSTEM_ADMIN_MODE=session`, the default); the web UI hides the admin menu and `/admin/*` otherwise (#2767, [Admin APIs](#admin-apis)).

---

## Terms-of-service acceptance

Issue #1665. Everything below is inert while the deployment's `TERMS_VERSION` is empty; see [Terms-of-service acceptance](deployment.md#terms-of-service-acceptance-issue-1665) for the operator view.

- `GET /api/v1/auth/{google,github}/login?accepted_terms=<version>` — the version the person agreed to, bound to the OAuth state. A sign-up (an identity with no account yet) without the current version is refused: no account is created and the callback redirects to `{FRONTEND_URL}/login?error=terms_required&provider=<provider>` (plus the flow's `return_to` when it is safe). A browser flow that also carries a well-formed `invite=` (with `ENABLE_BETA_INVITES` on) is redirected by the login endpoint itself, before the provider, to `{FRONTEND_URL}/join/{token}?error=terms_required` (plus a safe `return_to`). Existing users — including an identity whose e-mail already belongs to an account, which still ends on `error=email_in_use` — are not refused.
- `POST /api/v1/auth/login` accepts an optional `"accepted_terms": "<version>"` in the body; it is recorded on success (after `POST /api/v1/auth/mfa/verify` when MFA is on).
- `GET /api/v1/auth/me` → `user.terms_acceptance_required`: `true` when a version is configured and the user's latest accepted version differs; `user.terms_version`: the current version (`null` when off). An acceptance from an OAuth sign-in is recorded for the account that owns the identity — for a provider linked to another account, that account.

### GET /api/v1/me/sign-ins

Issue #3164. Session cookie only (an API key or an OAuth token is refused). The signed-in user's own sign-in rows of the last 30 days, newest first: `{"entries": [...], "next_before_id": <id or null>}`.

| Parameter | Meaning |
|-----------|---------|
| `limit` | 1 to 100 (default 50). |
| `before_id` | Cursor: rows with a smaller `id`; pass the previous answer's `next_before_id`. |

An entry: `{"id", "created_at", "outcome", "method", "reason", "count", "last_at", "held", "ip_address", "user_agent"}`. `outcome` is `succeeded`, `failed` (one entry per 15-minute window, `count` attempts; exact up to 16, then updated at each power of two) or `locked` (the attempt that spent a sign-in budget). `method` and `reason` use the vocabulary of [Sign-in records](ops/audit-trails.md#sign-in-records). OAuth token issuance, rejected credentials and failed attempts that named no account are not listed. `user_agent`: its first 512 characters.

### POST /api/v1/me/terms-acceptance

Session cookie only. Records that the signed-in user accepts the current terms version (source `reaccept`) and writes a `terms.accepted` audit row naming the version.

**Request:** `{"version": "2026-09"}`

**Response (200):**

```json
{ "version": "2026-09", "recorded": true, "terms_acceptance_required": false }
```

`recorded` is `false` when that version was already the user's latest acceptance (a repeat is still `200`).

| Status | When |
|---|---|
| `404` | `TERMS_VERSION` is empty — the feature is off |
| `409` | `version` is not the current terms version (the page loaded before it changed); `detail` says to reload |
| `401` / `403` | no session / an API key or bearer token instead of a session |

---

## Announcement-email consent

Issue #2761. Whether the person wants announcement emails (new features, product news). Service notices (invitations, password, security, capacity, erasure) never depend on it. See [Announcement email consent](deployment.md#announcement-email-consent-issue-2761) for the operator view.

- `GET /api/v1/auth/{google,github}/login?announcement_emails=<true|false>&announcement_consent_version=<version>` — the answer to the unchecked-by-default sign-up checkbox, bound to the OAuth state. Recorded (source `signup`) only when the sign-in creates the account and only with the current version from `/system/info`; ignored while `ANNOUNCEMENT_EMAILS_ENABLED` is off, for any other value, and when the request's `Sec-Fetch-Site` is `cross-site` or `none`; a `true` answer is recorded only when the callback runs in the browser that called this URL (its sign-in nonce cookie). It never blocks a sign-in.
- `GET /api/v1/auth/me` → `user.announcement_prompt_version` (Issue #3264): the current consent wording version when the web UI should ask this account once (`ANNOUNCEMENT_EMAILS_ENABLED` is on, the account has no recorded answer and has not closed the prompt), `null` otherwise. See [POST /api/v1/me/announcement-emails/prompt](#post-apiv1meannouncement-emailsprompt).

### GET /api/v1/me/announcement-emails

Session cookie only.

**Response (200):**

```json
{
  "offered": true,
  "announcement_emails": false,
  "answered": true,
  "source": "signup",
  "recorded_at": "2026-11-12T09:00:00Z",
  "wording_version": "2026-11"
}
```

`offered` is `false` while `ANNOUNCEMENT_EMAILS_ENABLED` is off. `answered` is `false` (and `source` / `recorded_at` `null`) when the user never answered. `source` is `signup`, `settings`, `unsubscribe_link` or `prompt` (the one-time prompt, below). `wording_version` is the current consent wording to send back when turning the emails on (`null` while not offered).

### PUT /api/v1/me/announcement-emails

Session cookie only. Records a new answer with source `settings`; an unchanged answer writes nothing.

**Request:** `{"announcement_emails": true, "wording_version": "2026-11"}` (`wording_version` is needed only to turn them on)

**Response (200):** the body of `GET` plus `"recorded": true|false`.

| Status | When |
|---|---|
| `409` | turning them on while `ANNOUNCEMENT_EMAILS_ENABLED` is off, or with a `wording_version` other than the current one (the page loaded before the wording changed); turning them off always works |
| `429` | more than 20 `PUT` requests that turn them on in an hour (an unchanged answer counts too); a request that turns them off is not counted and never refused |
| `401` / `403` | no session / an API key or bearer token instead of a session |

### POST /api/v1/me/announcement-emails/prompt

Issue #3264. Session cookie only. How the one-time prompt was closed. `yes` and `no` record an answer with source `prompt` while the account has none. When it already answered elsewhere (e.g. in account settings or another tab), a `no` still withdraws a "yes"; any other late answer writes nothing and the response reports the current answer with `recorded: false`. A `no` names `wording_version` when it is the current one, and stores none otherwise. `dismissed` (closed without choosing) records no answer. Every outcome marks the prompt as seen for the account (`users.announcement_prompt_seen_at`, set once), so `/auth/me` reports `announcement_prompt_version: null` from then on.

**Request:** `{"answer": "yes" | "no" | "dismissed", "wording_version": "2026-11"}` (`wording_version` is the `announcement_prompt_version` from `/auth/me`; needed for `yes`)

**Response (200):**

```json
{
  "recorded": true,
  "announcement_emails": true,
  "answered": true,
  "source": "prompt",
  "recorded_at": "2026-12-01T10:00:00Z"
}
```

`recorded` is `false` for `dismissed` and for a late answer that changes nothing. The other fields are the current answer, as in `GET`.

| Status | When |
|---|---|
| `409 ANNOUNCE-001` | `yes` while `ANNOUNCEMENT_EMAILS_ENABLED` is off; `no` and `dismissed` always work |
| `409 ANNOUNCE-002` | `yes` with a `wording_version` other than the current one (the page loaded before the wording changed) |
| `422` | an `answer` other than `yes`, `no`, `dismissed` |
| `429` | `yes` past the limit shared with `PUT` (20 requests that turn them on in an hour); `no` and `dismissed` are not counted and never refused |
| `401` / `403` | no session / an API key or bearer token instead of a session |
| `404` | the account no longer exists |

### POST /api/v1/announcement-emails/unsubscribe/{token}

No authentication: the token from an announcement email is the only authority. The one-click target named in the `List-Unsubscribe` header (RFC 8058); the body is not read. Turns announcement emails off for the token's account (source `unsubscribe_link`) and can do nothing else. Always `200 {"status": "accepted"}` — for a valid token, a forged or malformed one, an account that no longer exists, and an answer that was already off — and never `429`. `503` only when a valid token could not be applied (try again).

### GET /api/v1/announcement-emails/unsubscribe/{token}

No authentication. Changes nothing: `303` to `{FRONTEND_URL}/email/unsubscribe`, with `Cache-Control: no-store` and `Referrer-Policy: no-referrer`. For a valid token the fragment (`#<token>`) holds a token the server issues afresh for the same account; the path's own text never goes into `Location`, and any other value lands on the page without a fragment. Checking the token reads no database.

### POST /api/v1/announcement-emails/unsubscribe

No authentication. What the unsubscribe page posts: `{"token": "<token>"}`. Same behaviour and answer as the one-click route, except that invalid tokens are counted per client address and answered `429` past 30 in 15 minutes. A valid token is never refused.

---

## Service notices over MCP

Issue #2762. Whether the person wants short service notices from this deployment's operator (a maintenance window, an important feature update, a change that needs action) in the MCP `bootstrap` reply of their AI tools. Off by default; kept in its own history, apart from the announcement-email answers. See [Service notices over MCP](deployment.md#service-notices-over-mcp-issue-2762) for the operator view and [`bootstrap` → `notices`](mcp-tools.md#service-notices--notices) for what the tools receive.

- `GET /api/v1/auth/me` → `user.mcp_notice_prompt_version` (Issue #3324): the current consent wording version when the web UI should ask this account (`MCP_NOTICES_ENABLED` is on, the account was not asked about this wording yet, and its newest answer is absent or a "yes" to an earlier wording), `null` otherwise. Never set for an account whose newest answer is "no". See [POST /api/v1/me/mcp-notices/prompt](#post-apiv1memcp-noticesprompt).

### GET /api/v1/me/mcp-notices

Session cookie only.

**Response (200):**

```json
{
  "offered": true,
  "mcp_notices": false,
  "answered": false,
  "source": null,
  "recorded_at": null,
  "wording_version": "2026-12-25"
}
```

`offered` is `false` while `MCP_NOTICES_ENABLED` is off. `answered` is `false` (and `source` / `recorded_at` `null`) when the user never answered; `source` is otherwise `settings` or `prompt` (the one-time question, below). `mcp_notices` is `false` also after a "yes" to an earlier wording: it counts again once the user turns notices on with the current one. `wording_version` is the current consent wording to send back when turning notices on (`null` while not offered).

### PUT /api/v1/me/mcp-notices

Session cookie only. Records a new answer with source `settings`; an unchanged answer writes nothing.

**Request:** `{"mcp_notices": true, "wording_version": "2026-12-25"}` (`wording_version` is needed only to turn them on; no other key is accepted)

**Response (200):** the body of `GET` plus `"recorded": true|false`.

| Status | When |
|---|---|
| `409 MCPNOTICE-005` | turning them on while `MCP_NOTICES_ENABLED` is off; turning them off always works |
| `409 MCPNOTICE-006` | turning them on with a `wording_version` other than the current one (the page loaded before the wording changed) |
| `429` | more than 20 `PUT` requests that turn them on in an hour (an unchanged answer counts too); a request that turns them off is not counted and never refused |
| `401` / `403` | no session / an API key or bearer token instead of a session |

### POST /api/v1/me/mcp-notices/prompt

Issue #3324. Session cookie only. How the one-time question was closed. `yes` records an answer with source `prompt` when there is none or only a "yes" to an earlier wording; after a "no" given elsewhere it writes nothing. `no` records one when there is none or the current answer is a "yes" to any wording; it stores no wording version. `dismissed` (closed without choosing) records no answer. When the request names the current wording version, each of these marks it as asked (`users.mcp_notice_prompt_seen_version`), so `/auth/me` reports `mcp_notice_prompt_version: null` until the wording changes; a request that names another version or none does not.

**Request:** `{"answer": "yes" | "no" | "dismissed", "wording_version": "2026-12-25"}` (`wording_version` is the version of the wording on screen, sent with every answer and needed for `yes`; no other key is accepted)

**Response (200):**

```json
{
  "recorded": true,
  "mcp_notices": true,
  "answered": true,
  "source": "prompt",
  "recorded_at": "2026-12-25T10:00:00Z"
}
```

`recorded` is `false` for `dismissed` and for a late answer that changes nothing. The other fields are the current answer, as in `GET`.

| Status | When |
|---|---|
| `409 MCPNOTICE-005` | `yes` while `MCP_NOTICES_ENABLED` is off; `no` and `dismissed` always work |
| `409 MCPNOTICE-006` | `yes` with a `wording_version` other than the current one (the page loaded before the wording changed) |
| `422` | an `answer` other than `yes`, `no`, `dismissed`, or an unknown key |
| `429` | `yes` past the limit shared with `PUT` (20 requests that turn them on in an hour); `no` and `dismissed` are not counted and never refused |
| `401` / `403` | no session / an API key or bearer token instead of a session |
| `404` | the account no longer exists |

---

## Workspace slots (experimental)

Issue #2918. **Experimental**: these routes may change in a minor release. An event that ends a paid contract, lowers a plan's owned-workspace grant or lowers the slot bonus (a subscription ended, an admin lowered a plan or the slot bonus), and does not raise the allowance, suspends the owner's excess owned workspaces over the allowance, with their data kept. These routes let the owner see the allowance, choose which workspaces stay active, and list what they can export from a suspended workspace.

Session cookie only (an API key or bearer token gets `403`, no session `401`). Every route of this surface answers `404 HTTP-404` "Not Found" before authentication unless the deployment sets `WORKSPACE_SLOT_SUSPENSION=enforce` (a body that is not JSON gets the framework's `422` first); `GET /api/v1/system/info` says which as `features.workspace_slots`. Response models: [`api-surface-1.0/rest-response-models.md`](api-surface-1.0/rest-response-models.md#me_workspace_slotspy); refusals: [`SLOT-001`..`SLOT-004`](api-surface-1.0/error-responses.md#slot-001-403--workspace-slot-gate-2918).

### GET /api/v1/me/workspace-slots

The allowance (`cap`, `base`, `slot_bonus`, `tier_grant`, `tier`, `next_tier`, `cap_on_next_tier`), `owned_count`, `active_count`, `active_slots` ("active `active_count` of `active_slots`"), `contracted_count`, `selection_required`, the saved `selection`, `version`, `if_paid_plans_end` (`null` unless an owned workspace has a paid subscription) and `workspaces[]` (`id`, `name`, `plan_name`, `status` `active` | `slot_suspended`, `suspended_at`, `under_billing_contract`, `is_current`, `created_at`), oldest first. An owner of nothing gets `200` with `workspaces: []`.

### POST /api/v1/me/workspace-slots/preview

**Request:** `{"workspace_ids": ["<uuid>", ...], "scenario": "current" | "paid_plans_end"}` (at most 500 ids, in priority order). Saves nothing and checks no version.

**Response (200):** `{scenario, cap, active_slots, active[], suspended[], unmet[], changes: {suspend[], resume[]}}`: `active` / `suspended` are the complete sets after applying, `unmet` the selected ids that stay suspended, `changes` the differences from now.

### PUT /api/v1/me/workspace-slots/selection

**Request:** `{"workspace_ids": [...], "expected_version": 4}`. Replaces the saved ordered selection and applies it at once while anything is suspended (a swap, or a resume within the allowance). An empty list means the default order: it clears `selection_required` now, but it is not a choice, so a later drop that suspends something sets it again. Saving the list that is already stored changes nothing and answers `200` with the same `version` and `saved_at`.

**Response (200):** the body of `GET` after applying.

### GET /api/v1/me/workspace-slots/workspaces/{workspace_id}/contexts

**Response (200):** `{workspace_id, contexts: [{id, name, display_name, is_private}]}` for a live workspace the caller owns, active or suspended: the contexts the caller can export with `GET /api/v1/contexts/{context_id}/export` (deleted contexts and other creators' private contexts are left out), ordered by `name`, then `id`.

| Status | When |
|---|---|
| `422 VAL-001`, `details.errors` | the request shape is wrong: more than 500 ids, a malformed UUID, a missing `expected_version`, an unknown `scenario` |
| `422 VAL-001`, `details: {field: "workspace_ids", invalid_ids}` | ids that are duplicated or not workspaces the caller owns (one message whether or not an id exists); preview and selection |
| `409 SLOT-003` | `expected_version` is stale; nothing was saved (`details: {expected_version, current_version}`) |
| `409 SLOT-002` | the selection names a suspended workspace while workspaces with a paid subscription hold every active slot (`details`: `cap`, `active_slots`, `active_count`, `contracted_count`, `next_tier`, `cap_on_next_tier`, `unmet`) |
| `409 RES-002`, `details.reason: "workspace_slots_busy"` | another change for the same owner is in progress; retry the same request |
| `404 RES-001` | contexts route: the workspace is not a live one the caller owns (one body for not owned, deleted and unknown); selection: the account was erased meanwhile (nothing was saved) |
| `404 HTTP-404` | the deployment does not enforce workspace slots |
| `401` / `403` | no session / an API key or bearer token instead of a session |

---

## Memory Health

The per-context memory health report (#1211, #1225), for the contexts the
caller created. Session only: an API key or an OAuth bearer token gets `403`.
Any signed-in user may call it; no system-admin or workspace role is needed,
because every number in it is the caller's own (#2764).

| Endpoint | Purpose |
|----------|---------|
| `GET /api/v1/memory-health` | Breakdown: one graded entry per context the caller created (consolidation / graph / retrieval statuses, `ok`/`warn`/`fail`) from Sleep telemetry, graph invariants and usage stats, plus an entry with `context_id: null` when signals were recorded outside those contexts. |
| `GET /api/v1/memory-health?context_id=<uuid>` | The 3-section detail of one context the caller created. A context created by someone else and an unknown id get the same `404`. |
| `GET /api/v1/memory-health?context_id=unattributed` | The 3-section detail of the signals recorded outside the caller's contexts. |

| Status | When |
|--------|------|
| `401` / `403` | no session / an API key or bearer token instead of a session |
| `404` | the context does not exist or the caller did not create it |
| `422` | `context_id` is neither a UUID nor `unattributed` |

The web UI shows the detail on the **Health** tab of a context the viewer
created and a status badge on each of those contexts in the context list.
See [Memory Health Report](ops/memory-health-report.md) for every metric and
threshold.

---

## Admin APIs

Admin endpoints require `system_admin` or `workspace_admin` role.

The system-admin routes (`/api/v1/admin/*`, `PUT /api/v1/config/{key}`, `POST /api/v1/config/batch`, `GET /api/v1/oauth/providers`) follow the deployment's `SYSTEM_ADMIN_MODE` (#2767; [System-admin surface](deployment.md#system-admin-surface-issue-2767)):

- `session` (default): a session cookie of a user with `role=admin`; `401` without a session, `403` (`HTTP-403`) otherwise. Unchanged.
- `off`: every such route answers `404` with the unknown-path body (`HTTP-404`), whatever the caller sends, and is left out of the OpenAPI document.
- `service`: only an operator console. Send `Authorization: Bearer <SYSTEM_ADMIN_SERVICE_TOKEN>` and `X-Operator-Email: <address of the person acting>`; a session cookie is ignored. Errors, in this order: `404` outside `SYSTEM_ADMIN_SERVICE_ALLOWED_CIDRS`, `503 SYSADMIN-001` (credential not configured), `401 SYSADMIN-002` (credential missing, another scheme, wrong, or sent in two `Authorization` headers even when the first one is valid; `WWW-Authenticate: Bearer`), `400 SYSADMIN-003` (`X-Operator-Email` missing, repeated or not a plain address), `403 SYSADMIN-004` (a route that acts on the caller's own account: `POST /admin/sleep/run`, `POST /admin/sleep/actions/{action_id}/undo-merge`, `GET /admin/memory-health`, and `POST /admin/contexts/recover` with `dry_run=false`; for Sleep an operator calls the target-user routes of #2838 instead, see [Sleep Maintenance](#sleep-maintenance)). Writes record the actor as `operator:<address>`.

An admin write that records its actor (an audit row, `plan_changes.changed_by`, `workspace_addons.created_by`, a worker app identity's `created_by` / `updated_by`, the context and memories an applied `POST /admin/contexts/recover` creates) answers `401 SYSADMIN-005` when the acting admin's account no longer exists: an erasure of that account committed after the request was let in. A write that meets the erasure while it runs waits for it, then answers the same; it writes nothing (#3198). The force-transfer routes answer this case as `401 WS-OWNER-003`. An operator (`service` mode) has no account and never gets it.

`PUT /api/v1/admin/users/{user_id}/role` writes a `system_role_update` audit row with the acting admin or operator (#2767). Its `role` is `admin` or `user`, the two system roles; any other name, `read_only` included, answers `422` and changes nothing (#2854).

Two rules protect the accounts with `role=admin`, in every mode and on both routes that can take the role away (`PUT /api/v1/admin/users/{user_id}/role` with another role, and `DELETE /api/v1/admin/system-admins/{user_id}`) (#2828): the initial system administrator keeps the role, and so does the last remaining admin. Either answers `403 ADMIN-001` with the message naming the rule, changes nothing and writes no audit row. The check and the change are one transaction under a lock on the admin rows, so two demotions sent at once leave one admin: one succeeds, the other answers `403 ADMIN-001`. Promotion to `admin` and changes that take the admin role from nobody are not affected. On the role PUT a session admin still cannot change their own admin role; the demote route has no such check. On both routes a `user_id` that holds a NUL character answers `422`.

The deletion of an admin account (`DELETE /api/v1/admin/users/{user_id}` and `POST /api/v1/admin/users/{user_id}/erase`) checks the same two rules under the same lock, in the transaction that deletes the account (#2855): a deletion and a demotion, or two deletions, sent at once leave one admin, and the refused request answers as before (`403 ADMIN-001` for the delete, `403 ERASURE-004` / `403 ERASURE-003` for the erasure) and changes nothing. An admin erasure decides in the transaction that creates its request, and its run holds no admin row: an account with an open erasure request (`pending`, `cooling_off` or `in_progress`, self-service or admin-started) does not count as a remaining admin for any role change, deletion or erasure, and counts again once its request ends `failed` or `cancelled`. On both routes a `user_id` that holds a NUL character answers `422`, and so does a `reason_detail` with one on the erasure, or a successor id with one in `workspace_transfers` / `context_transfers` on the delete (#2857).

### Users

How each account was admitted (Issue #2803). Both routes answer a session admin in `session` and a service operator in `service`, and `404` in `off`, like every system-admin route.

| Endpoint | Purpose |
|----------|---------|
| `GET /api/v1/admin/users` | The user list. Each row carries `admitted_via`. Two filters, combined with the existing `search`, `role`, `workspace_id` and `plan`: `admitted_via=<value>` (one of the values below; anything else is a `422`) and `invited_by=<user_id>` (1-255 characters: the accounts admitted by an invite that user minted). `total` counts the users that match every filter, so it gives the number of accounts per channel and per inviter. `user_id=<user_id>` (1-255 characters, no NUL character, #2843) finds one account by its own id: the match is exact and case-sensitive, nothing is trimmed, and it is ANDed with the other filters. The answer is the same list shape with at most one row and `total` 0 or 1; an id that is no account answers `200` with `{"users": [], "total": 0}`, not `404`. It reads the row, its memory count and its owned-workspace cap only (plus the live workspaces with `include_workspaces=true`), so it is the light way to put an address and a name beside a bare user id. Bounds of the other parameters: `workspace_id` is a UUID (an empty value is no filter), `offset` goes from 0 to 2^63 - 1, and `search`, `role`, `plan` and `invited_by` hold no NUL character; a value outside these answers `422`. |
| `GET /api/v1/admin/users/{user_id}` | The user detail. `admission` = `{"via", "invite_issuer", "invite_id", "invited_by"}`. `workspace_summary` = `{"owned_count", "workspace_slot_bonus", "base_cap", "tier_grant", "tier", "cap", "is_at_cap", "owned_workspaces", "profile_workspaces"}` (Issue #3383): `owned_workspaces` lists every live workspace the user owns as `{"id", "name", "plan_name", "kind"}`, newest first, where `kind` is `standard` or `profile` (a workspace of a host profile), and `profile_workspaces` counts the `profile` ones. `owned_count`, `cap` and `is_at_cap` are about standard workspaces only, so `owned_count` is the length of the list minus `profile_workspaces`. |

`admitted_via` is written once, by the code that creates the account, and never rewritten:

| Value | Admitted by |
|-------|-------------|
| `beta_invite` | a closed-beta invite link ([Closed-beta invite links](deployment.md#closed-beta-invite-links-issue-1581)) |
| `allowlist` | a manual allowlist row (a pending Google row included) |
| `workspace_invitation` | a pending workspace invitation addressed to the verified address |
| `open_registration` | `ALLOW_REGISTRATION` with the signup gate off |
| `first_user` | the first account of an empty deployment |
| `admin_cli` | a local admin created by `create_admin` / `seed_e2e_admin` |
| `unknown` | no evidence: accounts created before v0.162.0 that the backfill could not place, and a second account that lost the first-user race |

For `beta_invite`:

- `invite_id` is the id of the invite spent (it stays after the invite row is gone);
- `invite_issuer` is `admin` when the inviter's `users.role` was `admin` when the account was created, in every `SYSTEM_ADMIN_MODE`, and `user` otherwise; it is null when the inviter's account was already gone then;
- `invited_by` (`{"user_id", "email"}`) names the inviter of a user-minted invite. It is read live from the inviter's account: null for an admin-minted invite and once the inviter's account is erased or deleted.
- accounts created before v0.162.0 were filled by the upgrade's backfill ([How each account was admitted](deployment.md#how-each-account-was-admitted-issue-2803)): their `invite_issuer` is the inviter's role at upgrade time, not at sign-up, and `invite_id`, `invite_issuer` and `invited_by` are all null when no live invite remained then, even though `via` is `beta_invite`.

For every other value the three fields are null. The invite's label (the inviter's private note) is never part of a response, a log line or an audit row. Neither filter value is written to the application's structured log lines or audit rows; the request line itself (the API's uvicorn access log and a reverse proxy's access log) records the query string, as for any admin URL that names a user.

### User activity

What each user added and used, per day (Issue #3301). Both routes read only, answer numbers and times, never a memory's text, and follow `SYSTEM_ADMIN_MODE` like every system-admin route (`404` in `off`).

| Endpoint | Purpose |
|----------|---------|
| `GET /api/v1/admin/users/activity` | One page of users: `{"items", "total", "limit", "offset", "window": {"from", "to", "timezone"}, "as_of"}`. |
| `GET /api/v1/admin/users/{user_id}/activity` | One user's days: `{"user": {"user_id", "email", "name", "created_at"}, "window", "as_of", "daily"}`. An unknown id is `404 RES-001`. |

| Parameter | Route | Meaning |
|-----------|-------|---------|
| `days` | both | Calendar days, today included (default 30). The list takes 7, 30 or 90; one user takes any number from 7 to 90. |
| `timezone` | both | The IANA time zone whose days are counted (default `UTC`). The last day runs up to `as_of`. |
| `sort` | list | `last_memory_at` (default), `memories_added`, `memories_total`, `active_days` or `created_at`. A user without a time comes last in both orders; equal values are ordered by `user_id`. |
| `order` | list | `desc` (default) or `asc`. |
| `limit`, `offset` | list | `limit` 1-200 (default 50), `offset` 0 to 2^63-1. |

Any other value is a `422`. A read that takes longer than 9 seconds is stopped and answers `503` with `"error": "user_activity_query_timeout"`: ask for fewer days or a smaller `limit`.

A memory counts for the user who owns it now, in one of these groups:

| Group | Memories | Counted in |
|-------|----------|------------|
| Own | Every memory not named below | `memories_added`, `memories_added_7d`, `last_memory_at`, `memories_total` |
| Ingested | Created by a resource or a connector | `memories_ingested`, `memories_ingested_total`, `memories_total` |
| Conversation turns | Stored turns; they are removed after their retention period | `turns_added`, `turns_total`, `memories_total` |
| Restored | Rebuilt by an administrator's recovery | `memories_total` |

- `memories_added`, `memories_ingested` and `turns_added` count what was created in the period and is live now. A memory of a deleted workspace is not live. Memories a connector stored before v0.214.0 count as the user's own: the mark that tells them apart is written since that release. A list item answers them for the window; each day of `daily` answers its own.
- In one user's `daily`, `memories_total`, `memories_ingested_total` and `turns_total` are what the user owned at the end of that day, as far as the deleted rows are still stored.
- A copy made by a context merge counts from the creation time of its original, in every number. When the original was deleted, the two count as one memory; while both are live, as two, on the days before the merge too.
- `mcp_calls` counts MCP tool calls made with the user's sign-in or API keys, a connector's key included, as the usage statistics record them. Calls of these tools are not recorded there and are not counted: `get_state`, `set_state`, `record_measurement`, `recall_series`, `list_measurement_metrics`, `list_measurements`, `feedback`, the file tools, the agent registry tools, `guide` and `describe_tools`. `web_requests` (one user only) counts the requests of the signed-in web app, its automatic refreshes included. Public search and resource events are in neither.
- A day is `active` when it has an MCP call (one with a connector's key included), an own memory or a turn. `active_days` counts those days in the window. `web_requests` never makes a day active.
- `last_memory_at` and `last_active_at` look at all stored rows, not only the window.

### Workspace plans

The plan and add-on reads under `/api/v1/admin/plans`. They answer a session admin in `session` and a service operator in `service`, and `404` in `off`, like every system-admin route.

| Endpoint | Purpose |
|----------|---------|
| `GET /api/v1/admin/plans/workspaces` | The live workspaces with their plan, one page at a time (Issue #2841): `{"items", "total", "limit", "offset"}`. Each item is `{"id", "name", "plan_name", "owner_user_id", "owner_name", "owner_email", "total_memories", "memory_limit", "mcp_calls_per_day", "mcp_calls_per_week", "entitlement_source", "eligible_on_grant", "public_context_count"}`. |
| `GET /api/v1/admin/plans/workspaces/{workspace_id}` | One live workspace, as the list's item for it (Issue #2841). `404` (`RES-001`, "Workspace not found") for an unknown or soft-deleted workspace; `422` for an id that is not a UUID. |
| `GET /api/v1/admin/plans/workspaces/{workspace_id}/quotas` | One workspace's limits: `base`, `addon`, `effective`, `usage`, `spend_cap`, its `entitlement_source`, its `eligible_on_grant` and its `addon_records`. `404` for an unknown or soft-deleted workspace; `422` for an id that is not a UUID. |
| `GET /api/v1/admin/plans/audit` | The plan changes made through the admin plan route, newest first, as a bare array of `{"id", "workspace_id", "workspace_name", "old_plan", "new_plan", "changed_by", "changed_by_name", "changed_by_email", "changed_at", "reason", "old_eligible_on_grant", "new_eligible_on_grant"}`. A change of `eligible_on_grant` (Issue #3114) is a row whose `old_plan` and `new_plan` are the workspace's plan at the time, with the two permission values; a plan change has both `null`. Parameters (Issue #2830): `workspace_id` (a UUID: only that workspace's changes, a soft-deleted workspace's included; an id with no change answers `[]`), `limit` (1 to 500, default 100) and `offset` (from 0, at most 2^63 - 1). The order is `changed_at` descending, then `id` descending; page until a page holds fewer entries than `limit`. A value outside these rules answers `422` (`VAL-001`). |
| `PUT /api/v1/admin/plans/workspaces/{workspace_id}/eligible-on-grant` | Set or clear the workspace's `eligible_on_grant` permission (Issue #3114). Body `{"eligible_on_grant": true or false, "reason": optional text}`; answers `{"message", "eligible_on_grant", "changed"}`. A change writes one row to the plan change audit log; sending the value the workspace already has writes none (`changed` false). `404` (`RES-001`) for an unknown or soft-deleted workspace; `422` for a body without a boolean `eligible_on_grant`. |

The workspace list's parameters, all optional and combined with AND:

| Parameter | Meaning |
|-----------|---------|
| `limit` | Page size, 1 to 500 (default 50). |
| `offset` | Rows to skip, from 0 (default 0), at most 2^63 - 1. |
| `search` | A case-insensitive substring of the workspace name, at most 255 characters. It is trimmed and an empty value means no filter; `\`, `%` and `_` match literally. |
| `plan` | Exact: one of the plan keys (`free`, `basic`, `pro`, `promax`). |
| `owner_user_id` | Exact, 1 to 255 characters without a NUL. |
| `has_public` | `true`: only workspaces with at least one live public context (`public_context_count` above 0); `false`: only those with none (Issue #3152). Any other value answers `422`. |

A value outside these rules (a `limit` of 0 or 501, a negative `offset`, an unknown `plan`, a `search` that is too long or holds a control character) answers `422` (`VAL-001`); nothing is clamped. The order is `created_at` ascending, then `id`, so walking the pages with `offset` returns each workspace once while none is added or removed. `total` counts every live workspace that matches the filters; soft-deleted workspaces are in neither `items` nor `total`. The `search` text is not written to the application's structured log lines. Until v0.164.0 the route took no parameter and answered every live workspace as a bare array.

`public_context_count` (Issue #3152) is the number of the workspace's live (not soft-deleted) contexts with `is_public` set, those that Kagura Public syncs included. The list counts it for the whole page in one grouped query.

`entitlement_source` (Issue #2829) says who owns the workspace's plan: `admin_grant` (the default, and what `PUT /api/v1/admin/plans/workspaces/{workspace_id}/plan` sets) or `external_billing` (what a billing push sets). Only an `external_billing` workspace counts as under a running contract or can be capacity-locked.

In a workspace of a host profile (Issue #3394) the four operator changes `PUT /api/v1/admin/plans/workspaces/{workspace_id}/plan`, `/eligible-on-grant`, `/quotas` and `/spend-cap` answer `409` `WS-KIND-001`, whoever calls; `details.action` is `plan_change`, `integration_eligibility_change`, `addon_grant` or `spend_cap_change`. Nothing is written.

`eligible_on_grant` (Issue #3114) decides whether a Max plan an administrator granted counts for `eligible_for=kagura-public` on `GET /api/v1/me/workspaces` and `GET /api/v1/me/workspaces/{workspace_id}/access`. That rule is: the caller is the workspace's canonical owner, holds the `owner` role, the workspace is of the standard kind (a workspace of a host profile is never eligible, Issue #3383) and on the Max plan (`promax`) now, and the plan's `entitlement_source` is `external_billing` or `eligible_on_grant` is `true`. A workspace that does not meet it is not listed and its access check answers `404`, as for a workspace the caller cannot reach. New workspaces start at `false`; the value is set whatever the current plan, kept when the plan or its source changes, and not consulted while the plan comes from billing. The upgrade to v0.196.0 sets it for every workspace on a granted Max plan at that time. Contract of the routes: [OIDC workspace access](ops/oidc-workspace-access.md#kagura-public-eligibility).

`addon_records` (Issue #2829) are the workspace's active add-on records, the rows its add-on limits are computed from: `{"id", "addon_type", "source", "quantity", "bonus", "active_from", "active_until", "created_at", "created_by"}`, ordered by `addon_type`, then `source` (`admin_grant` or `stripe`). `bonus` is `quantity` times the unit value of the add-on type, so the sum of `bonus` per add-on type is the `expected_value` of `GET /api/v1/admin/plans/addon-cache-consistency`. `active_until` is `null` for a record with no end; a record that has expired or starts later is not listed. A later admin grant changes only `quantity`, so `created_by` names who first granted it. A billing push that carries add-ons sets the workspace's add-on values directly and writes no record.

### Signup allowlist

| Endpoint | Purpose |
|----------|---------|
| `GET /api/v1/admin/signup-gate/allowlist` | The signup allowlist, one page at a time (Issue #2831): `{"items", "total", "limit", "offset"}`, newest first (`created_at` descending, then `id`). Each item is `{"id", "provider", "subject_id", "subject_label", "github_user_id", "github_username", "source", "state", "added_by_user_id", "created_at"}`. |

Its parameters, all optional and combined with AND:

| Parameter | Meaning |
|-----------|---------|
| `limit` | Page size, 1 to 200 (default 50). |
| `offset` | Rows to skip, from 0 (default 0), at most 2^63 - 1. |
| `search` | A case-insensitive substring of `subject_label`, at most 255 characters. It is trimmed and an empty value means no filter; `\`, `%` and `_` match literally. `subject_id` and the legacy `github_*` fields are not searched. |
| `provider` | Exact: `github`, `google` or `email`. |
| `source` | Exact: `manual`, `github_sponsors` or `beta_invite`. |
| `state` | Exact: `active`, `grace` or `revoked`. |

A value outside these rules answers `422` (`VAL-001`); nothing is clamped. `total` counts every row that matches the filters. Walking the pages with `offset` returns each row once while none is added; a row added meanwhile (an admin add, a redeemed closed-beta invite link) is the newest and moves the later rows down by one. Until v0.164.0 the route took no parameter and answered every row as a bare array.

### Referral ledger

| Endpoint | Purpose |
|----------|---------|
| `GET /api/v1/admin/referrals` | The referral grants, newest first: `{"items", "total", "limit", "offset"}`. Filters, combined with AND: `referrer_user_id` (the grants a user earned by inviting others), `referred_user_id` (Issue #2836: the grant a user received; exact, and a user is referred at most once, so at most one row) and `include_revoked` (default `true`). `limit` 1 to 200 (default 50), `offset` from 0 (at most 2^63 - 1). A user id with a NUL, like any value outside these, answers `422`. The grant of an erased user is not found by `referred_user_id`. |
| `POST /api/v1/admin/referrals/{grant_id}/revoke` | Revoke a grant: body `{"reason": "<text>"}`, 1 to 500 characters. Both workspaces lose the bonus and the answer is the grant with `revoked_at` and `revoked_reason`. An unknown id answers `404`; a workspace that stays busy answers `409` (`RES-002`) and nothing is revoked. Revoking a revoked grant again changes nothing and answers the grant as it is, with its first reason. |

The call that revokes a grant also emails both of its users ([#3316](https://github.com/kagura-ai/memory-cloud/issues/3316)), after the answer: the referral bonus was removed, and the memory limit of their workspace now. The mail does not carry the reason. The answer does not say whether a mail went out, and a mail that fails changes nothing about the revoke; see [Notices of a revoked grant](deployment.md#notices-of-a-revoked-referral-grant). `GET /api/v1/referrals/me` does not show that a bonus was removed: its numbers only count the grants that are left.

### Deleted contexts

| Endpoint | Purpose |
|----------|---------|
| `GET /api/v1/admin/contexts/deleted` | The soft-deleted contexts a restore can be asked for (#2833): the contexts with a deletion time whose workspace is not deleted. Read only, no audit row. A session admin in `session`, a service operator in `service`, `404` in `off`. |

Query: `workspace_id` (UUID), `created_by` and `deleted_by` (1-255 characters without a NUL character, exact match on the stored value; `deleted_by` is a user id, `system:capacity-purge` or `system:member-removal`), ANDed; `limit` 1-500 (default 50) and `offset` from 0 to 2^63-1. A value outside these answers `422`. Order: `deleted_at` newest first, then `id`.

Answer `{"items": [...], "total", "limit", "offset"}`; `total` counts the filtered rows. An item:

| Field | Value |
|-------|-------|
| `context_id`, `name` | the context |
| `workspace_id`, `workspace_name` | its workspace |
| `created_by`, `deleted_by` | the stored ids, or null |
| `deleted_at` | UTC time of the deletion |
| `deleted_memories` | the context's soft-deleted memory rows still held: `memories_restored + memories_left_deleted` of the restore's dry run. `0` once the tombstone purge removed them: the context is still listed, and a restore brings it back empty |
| `name_taken` | a live context of the workspace has this name: `POST /api/v1/admin/contexts/{context_id}/restore` answers `409` without `new_name` |
| `resource_taken` | the context has a `resource_id` and a live context serves it or a connector's resource of the workspace uses it: the restore answers `409` |

With both flags false the restore's dry run answers `200`. The answer holds no description, summary or usage guide of the context, no memory text and no email address; a context of a deleted workspace is not listed, because the restore always refuses it. See [Restoring a deleted context](deployment.md#restoring-a-deleted-context--issue-1804).

### Failed embeddings

| Endpoint | Purpose |
|----------|---------|
| `GET /api/v1/admin/embedding/failures` | Where failed embeddings are, per workspace and context, in counts (#2832). Read only, no audit row. A session admin in `session`, a service operator in `service`, `404` in `off`. |
| `POST /api/v1/admin/embedding/retry-failed` | Reset failed embeddings to `pending` for a `workspace_id`, a `context_id` or both (at least one; an empty value is no filter, and no filter is a `400`). Both are UUIDs: a value that is not one is a `422`, as on the read. Answers `reset_count`. |

The read counts the rows the retry counts (`embedding_status = 'failed'`, not deleted), grouped by `workspace_id` and `context_id`; memories without a context are a group with `context_id: null`. Query: optional `workspace_id` and `context_id` (UUIDs), `limit` 1-500 (default 100), `offset` from 0 to 2^63-1; a value outside these answers `422`. Order: `failed` descending, then `workspace_id`, then `context_id`. Answer `{"total", "limit", "offset", "groups": [...]}`; `total` is the number of groups. A group:

| Field | Value |
|-------|-------|
| `workspace_id`, `workspace_name` | the workspace; the name is null when it has no row |
| `context_id`, `context_name` | the context, both null for memories without one |
| `failed` | failed rows that are not an erased author's: what the retry resets without `include_erased` |
| `stalled` | the part of `failed` with no retry left (`embedding_retry_count >= 3`): nothing retries it on its own, only the retry route starts it again |
| `capped` | the part of `failed` refused by the embedding spend cap (`QUOTA-002`) |
| `configuration` | the part of `failed` that failed on configuration (`CFG-*`, `FEAT-*`: no credential, no plan feature, an unreachable self-hosted endpoint). The sweep retries these without bound, so a reset changes nothing until the configuration does; the same holds for `capped` and the cap |
| `other` | the rest of `failed` (a provider or input failure, and rows failed before the code prefix existed) |
| `erased` | failed rows of an erased author, kept out of the queue. `failed + erased` is what the retry resets with `include_erased=true` |
| `oldest_attempt_at`, `newest_attempt_at` | the earliest and latest embedding attempt among the group's rows, null when none has one |

`failed = capped + configuration + other`. The answer holds no memory id, summary, content, tag, author id or stored error text: the error is answered as a class only. The deployment-wide totals are in [Operations status](#operations-status) (`embedding_failed_retryable`, `embedding_failed_stalled`).

### Ownership force-transfer requests

With `REQUIRE_DUAL_CONTROL_FORCE_TRANSFER` on, `POST /api/v1/admin/workspaces/{workspace_id}/force-transfer-ownership` files a `pending` request (`202` with its `request_id`) that a second, different system admin approves or cancels.

| Endpoint | Purpose |
|----------|---------|
| `GET /api/v1/admin/force-transfer-requests` | The requests, newest first, then by `id` (#2846), so the approver finds the ones that wait without being given an id. Read only, no audit row. A session admin in `session`, a service operator in `service`, `404` in `off`. |
| `GET /api/v1/admin/force-transfer-requests/{request_id}` | One request. |

Query of the list: `status` (`pending`, `approved`, `cancelled` or `superseded`) and `workspace_id` (UUID), both optional and ANDed; `limit` 1-500 (default 50) and `offset` from 0 to 2^63-1. A value outside these answers `422`. Answer `{"items": [...], "total", "limit", "offset"}`; `total` counts the filtered rows, and for `status=pending` it is the `force_transfer_requests_pending` count of [Operations status](#operations-status).

An item has the fields of the read by id and no other: `request_id`, `workspace_id`, `target_user_id`, `reason` (the initiating admin's text), `status`, `initiated_by_user_id`, `initiated_by_email` (as stored: `operator:<address>` in `service` mode; the four-eyes check compares it), `ownership_epoch_at_initiation`, `created_at`, `decided_by_user_id`, `decided_at`. The deciding admin's address is not answered, and no name or address is looked up for the workspace, its owner or the target user. Once an account named there is erased, its account id (`target_user_id`, `initiated_by_user_id`, `decided_by_user_id`) and the address beside its id are the salted pseudonyms (64 hex, #3176). A request still `pending` when its initiator's account is erased is `cancelled` by that erasure, with a `decided_at` and no `decided_by_user_id`: the four-eyes check cannot recognise the initiator behind the pseudonyms, so nobody approves it; file a new request if the transfer is still wanted. A request approved before the erasure keeps its audit row, which the erasure rewrites like the request.

The list reads the request table alone. A request whose workspace was deleted is still listed, and stays `pending`: approving, cancelling and filing a new request all need the live workspace. Filing a request for a workspace marks its pending one `superseded`, so `?status=pending&workspace_id=<id>` shows first whether one is waiting.

### Operations status

| Endpoint | Purpose |
|----------|---------|
| `GET /api/v1/admin/operations/status` | The state of operations in aggregates only (#2768): every scheduled job's last run, every work queue's size and oldest item, every platform LLM lane's recorded usage and latest probe. Any process answers (stored rows only). A service operator gets `200`. `Cache-Control: no-store`; concurrent polls of one process share one read for 5 s. |

The response (`schema_version: 1`) has `as_of`, `overdue_grace_seconds`, `scheduler_registered_at`, `probe_enabled`, and three lists:

| Field | Entry fields |
|-------|--------------|
| `jobs` | `job_id`, `name`, `trigger` (`interval` / `cron` / `other`), `expected_interval_seconds`, `registered`, `running`, `overdue`, `last_started_at`, `last_finished_at`, `last_outcome` (`ok` / `failed` / `missed`), `last_outcome_at`, `last_success_at`, `consecutive_failures`, `error_class` (exception class name, never the message), `last_duration_ms`, `counts` (integer counts the run returned) |
| `backlogs` | `name`, `drained_by` (job ids; empty = people), `count`, `oldest_at`, `oldest_age_seconds`, `error_class` (set when the count could not be read; `DeadlineExceeded` when the request ran out of time) |
| `llm` | `lane` (`embedding`, `sleep_judge`, `supersede_verify`, `analysis`, `rerank`), `provider`, `model`, `credential_present`, `snapshot_at`, `usage_recorded`, `usage_attribution` (`platform` / `includes_workspace_keys`), `last_success_at`, `calls_last_hour`, `calls_last_day`, `error_class`, `probe` (`null` unless the opt-in probe ran: `last_probe_at`, `last_outcome`, `last_latency_ms`, `error_class`, `consecutive_failures`, `last_success_at`) |

No user, workspace or context identifier, email address, memory text or exception message is part of the response. See [Operations status](deployment.md#operations-status-scheduled-jobs-backlogs-llm-lanes--issue-2768) for the meaning of each field, the probe setting and what to alert on.

### Erasure requests

Issue #2834. Read-only: where an account erasure stands after it was requested. Both routes answer a session admin in `session` and a service operator in `service`, and `404` in `off`, like every system-admin route. Neither writes a row.

| Endpoint | Purpose |
|----------|---------|
| `GET /api/v1/admin/erasure-requests` | A page of requests, newest `requested_at` first, then by `request_id`: `{"items", "total", "limit", "offset"}`. Filters, combined with AND: `status` (`pending`, `cooling_off`, `in_progress`, `complete`, `failed` or `cancelled`), `user_id` (1-255 characters without a NUL, compared exactly with the stored value: the account's id while it exists, its pseudonym once erased; for the cancelled and failed requests of an account erased before v0.209.0, its raw id until `reprocess_erasures --all --apply` has run) and `is_self_service` (`true` / `false`). `limit` 1-200 (default 50), `offset` from 0 (at most 2^63 - 1). A value outside these is a `422`. `total` counts the requests that match the filters. |
| `GET /api/v1/admin/erasure-requests/{request_id}` | One request, with the same fields. `404 RES-001` for an unknown id, `422` for an id that is not a UUID. |

A request:

| Field | Meaning |
|-------|---------|
| `request_id` | The request's id, as `POST /api/v1/admin/users/{user_id}/erase` answered it. |
| `user_id` | As stored: the subject's id until the account is erased, its pseudonym afterwards, on every request of the account (cancelled and failed ones included, #3222; a self-service filing that raced the erasure stays `pending` with the id until the hourly sweep cancels it after its token expired, and is pseudonymized then). The `user_id` filter therefore finds an erased account's requests by its pseudonym, not by the id the account had. An account erased before v0.209.0 keeps its raw id on its cancelled and failed requests until the operator runs `reprocess_erasures --all --apply` ([deployment](deployment.md)); until then the filter finds those rows by the raw id and the completed request by the pseudonym. |
| `status` | One of the six statuses above. |
| `is_self_service`, `reason_code` | Who asked (the member, or an admin on the member's behalf) and the reason code given. |
| `initiated_by` | As stored: the admin's user id (its pseudonym once that admin's account is erased, #3214), `operator:<address>` for a request made in `service` mode, or the subject for a self-service request (pseudonymized with it, also on its cancelled and failed requests, #3222; same exception for accounts erased before v0.209.0). |
| `requested_at`, `confirmed_at`, `scheduled_for`, `started_at`, `completed_at`, `cancelled_at` | Times with their zone; null when the step did not happen. `scheduled_for` is when the sweep runs a `cooling_off` request next. |
| `retry` | `{"attempts", "step", "error_class", "last_attempt_at", "embeddings_requeued"}` for a request that was rescheduled (`503 ERASURE-007`, a lock conflict) or whose embeddings were re-queued; null otherwise. A key the request does not have is null. |
| `failure_kind` | For a `failed` request, one of `after_postgres_commit` (the account is erased in Postgres; a later step failed or was interrupted), `billing_contract_active`, `workspace_transfer_required`, `vector_store_unavailable`, `lock_conflict` or `other`. Null for every other status. |

### Audit log

Issues #2835, #3163. Read-only: every action written to `audit_logs`. The route answers a session admin in `session` and a service operator in `service`, and `404` in `off`, like every system-admin route. What each trail records, who reads it and how long it is kept: [Audit trails](ops/audit-trails.md).

| Endpoint | Purpose |
|----------|---------|
| `GET /api/v1/admin/audit-logs` | The rows, newest first (`id` descending): `{"entries": [...], "next_before_id": <id or null>}`. |

Query parameters, all optional and combined with AND. A value outside these rules is a `422`:

| Parameter | Meaning |
|-----------|---------|
| `action` | Repeatable. Each value must be a listed action (the API description lists them by category). Without it the route returns every listed action. |
| `category` | Repeatable. `admin`, `signup`, `account`, `account_security`, `workspace`, `workspace_membership`, `credentials`, `agent_registry`, `public_mcp`, `sync`, `feedback`, `export`, `audit_read` or `sign_in`: only the actions of these categories. With `action`, an action must match both. |
| `user_id`, `user_email`, `resource` | 1-255 characters without a NUL, compared exactly with the stored value (no trimming, no case folding, no wildcard). |
| `from`, `to` | Bounds on `created_at`: `from` inclusive, `to` exclusive. ISO 8601 with a zone (`2026-11-15T09:00:00Z`; percent-encode the `+` of an offset as `%2B`). A value without a zone, a time whose UTC value is outside the years 1 to 9999, and `from` later than `to`, are refused. |
| `limit` | 1 to 100 (default 50). |
| `before_id` | Cursor, 1 to 2147483647: rows with a smaller `id`. Pass the previous answer's `next_before_id`; it is `null` on the last page. |

An entry: `{"id", "created_at", "action", "category", "user_id", "user_email", "resource", "old_value", "new_value", "metadata", "ip_address", "user_agent"}`. `created_at` is UTC with its zone. `user_id`, `user_email` and `resource` are answered as stored, so after an account erasure a row shows what the erasure left (pseudonyms). `user_id` and `user_email` are the actor, the subject on sign-up rows and `account_erasure`, or a fixed actor string for system and CLI rows; in `service` mode a writer stores the actor as `operator:<address>`. `ip_address` and `user_agent` are answered where the writer stored them (`user_agent`: its first 512 characters), else `null`.

Reading writes one `audit_log_read` row (category `audit_read`), committed before the answer: `metadata` holds `actions`, `categories`, `from`, `to`, `limit`, `before_id`, the `count` of entries answered, and `user_id_filter`, `user_email_filter`, `resource_filter` (whether the filter was given, never its value). The next read returns it; to poll for new rows, ask for the other categories.

Some actions and what their three columns hold:

| `action` | `user_id` | `user_email` | `resource` | `metadata` keys |
|----------|-----------|--------------|------------|-----------------|
| `system_role_update` | the actor | the actor | `user:<target id>` | `actor_user_id`, `target_user_id`, `old_role`, `new_role` |
| `system_admin_promote`, `system_admin_demote` | the target | the actor | `user:<target address>` | `promoted_by`, `is_initial_admin` / `demoted_by`, `was_initial_admin` |
| `role_assign` | the target | the actor or `system` | `user:<target address>` | none (`assigned_by` holds an address and is not answered) |
| `workspace_slot_bonus_update` | the actor | the actor | `user:<target address>` | `actor_user_id`, `target_user_id`, `before_value`, `after_value`, `delta`, `reason` |
| `referral_grant_revoke` | the actor | the actor | `referral_grant:<id>` | `actor_user_id`, `referrer_user_id`, `referred_user_id`, `referrer_bonus_memories`, `referred_bonus_memories`, `reason` |
| `workspace_ownership_force_transfer` | the actor | the actor | `workspace:<id>` | `break_glass`, `reason`, `previous_owner_id`, `new_owner_id`, `ownership_epoch`, `target_was_member`, `self_transfer`; with dual control also `dual_control`, `force_transfer_request_id`, `initiated_by_user_id`, `initiated_by_email`, `approved_by_user_id` |
| `workspace_ownership_transfer` | the actor: the owner handing on, an admin or a CLI run | the actor | `workspace:<id>` | `previous_owner_id`, `new_owner_id`, `ownership_epoch` |
| `workspace_purged` | the actor or the owner | the actor | `workspace:<id>` | `previous_owner_id`, `soft_deleted`, `contexts`, `memories`, `billing_contract_active` |
| `workspace.daily_limit_reset_used` | the actor | the actor | `workspace:<id>` | `workspace_id`, `target` (the workspace id), `via` (`session`), `amount`, `resets_left` |
| `account_erasure` | the subject's pseudonym | the pseudonym of the subject's address | `user_pseudonym:<prefix>` | `request_id`, `is_self_service`, `initiated_by`, `reason_code` |
| `context_restore` | the actor | the actor | `context:<id>` | `workspace_id`, `name`, `renamed_from`, `deleted_at`, `deleted_by`, `memories_restored`, `memories_left_deleted`, `files_restored`, `file_bytes_restored` |
| `bm25_drift_reveal_terms` | the actor | the actor | `bm25_drift_log:<id>` | `outcome`, `context_id`, `reason`, `num_terms_resolved`, `num_terms_total` |
| `mcp_notice.created`, `mcp_notice.withdrawn` | the actor | the actor | `mcp_notice:<id>` | `text_chars`; a create also `starts_at`, `expires_at`, `plans` |
| `oauth_registration_client.created`, `oauth_registration_client.updated`, `oauth_registration_client.deleted` | the actor | the actor | `oauth_registration_client:<id>` | `name`, `enabled`, `redirect_uris` (as stored after a create or change, before a delete); a change also `changed_fields` (of `name`, `redirect_uris`, `enabled`) |
| `signup_blocked` | the subject | `oauth-callback` | `signup_gate:<provider>` | `provider` |
| `signup_admitted` | the subject | the sign-up path | `signup_gate:<provider>` | `provider`, `admission`, `invitations` (each `id`, `workspace_id`, `invited_by`), `invitation_count` |
| `beta_invite.redeemed` | the subject | `email-signup` or `oauth-callback` | `beta_invite:<id>` | `provider`, `inviter_user_id`, `allowlist_entry_id` |
| `sleep_run_trigger` | the actor | the actor | `context:<id>` | `target_user_id`, `workspace_id`, `context_id`, `report_id`, `phases` (only when the run named them, #3245) |
| `sleep_merge_undo` | the actor | the actor | `sleep_report:<id>` | `target_user_id`, `workspace_id`, `context_id`, `report_id`, `action_id`, `restored_memory_id`, `winner_id` |
| `user_deleted` | the admin | the admin | `user:<deleted id>` | `target_user_id` and the counts the deletion answers (`memories`, `api_keys`, `share_keys`, `contexts`, `agent_api_keys`, `bound_api_keys`, `connector_api_keys_reowned`, `agents_reowned`, `agents_suspended`, `workspaces_transferred`, `workspaces_purged`) |
| `signup_gate.config_updated` | the admin | the admin | `signup_gate:config` | `enabled`, `mode`, `previous_enabled`, `previous_mode` |
| `signup_gate.allowlist_added`, `signup_gate.allowlist_removed` | the admin | the admin | `signup_allowlist:<entry id>` | `allowlist_entry_id`, `provider`; an add also `pending` |
| `api_key_created`, `api_key_regenerated` | the key's owner | the owner | `api_key:<public id>` | `workspace_id`, `agent_id`, `minted_key_prefix`, `via`, `expires_at`; a rotation also `replaced_key_id` |
| `workspace_member_added`, `workspace_member_role_changed`, `workspace_member_context_access_set`, `workspace_member_removed`, `workspace_invitation_revoked`, `workspace_invitation_accepted` | the actor (the invitee for an acceptance) | the actor | `workspace:<id>` | `workspace_id`, `target` (the member's id, or the invitation's public id), `via` (`session` or `api_key`), `key_prefix` (the acting key); plus `role`, `new_role` or `context_count` |
| `workspace_invitation_created` | the actor | the actor | `workspace:<id>` | `workspace_id`, `via`, `key_prefix`, `role` (`target` holds the invitation's public id from v0.203.0 and the invitee's address on older rows, so it is not answered) |
| `member_api_key_provisioned`, `member_api_key_revoked` | the actor | the actor | `api_key:<public id>` | `workspace_id`, `target`, `via`, `key_prefix`; a mint `minted_key_prefix`, `expires_days`, `agent_id`; a revoke `revoked_key_prefix`, `self_revoke` |
| `context_exported` | the caller | the caller | `context:<id>` | `workspace_id`, `memory_count`, `via` (`session`, `api_key` or `oauth_bearer`), `key_prefix` |
| `audit_log_read` | the reader | the reader | `audit_logs` | see above |
| `access_events_read` | the reader | the reader | `memory_access_events` (system admin) or `workspace:<id>` | see [Access events](#access-events) |
| `sign_in_succeeded` | the account | `self-service` | `sign_in:<method>` | `method`, `held`, `added_to_session`, `client_id` (device flow), `provider` (`provider_link_confirm`) |
| `sign_in_failed` | the account, or `anonymous` (the typed identifier's keyed hash is in `new_value_hash`, never answered) | `self-service` | `sign_in:<method>` | `method`, `reason`, `count`, `window_start`, `last_at`, `overflow` |
| `sign_in_locked` | the account, or `anonymous` | `self-service` | `sign_in:<method>` | `method` |
| `oauth_token_issued` | the token's user | `self-service` | `oauth_client:<client id>` | `client_id`, `grant_type` (`authorization_code`, `refresh_token`, `device_code`) |
| `credential_rejected` (with `AUDIT_REJECTED_CREDENTIALS=true`) | `anonymous` | `self-service` | `credential:<api_key or oauth_bearer>` | `method`, `surface` (`rest`, `mcp`), `count`, `window_start`, `last_at`, `overflow` |
| `audit_export_read` | the exporter (`cli:audit-export` for the CLI, `audit_reader:<n>` for the audit reader token, the admin or `operator:<address>` over HTTP) | the exporter | `audit_export:<trail>` | `trail`, `workspace_id`, `categories`, `from`, `to` (the end actually exported), `cursor_given`, `max_rows`, `via`; written only for an export that wrote rows |

- `old_value` and `new_value` are the stored values for `system_role_update`, `system_admin_promote`, `system_admin_demote`, `role_assign`, `workspace_slot_bonus_update` and `referral_grant_revoke` (roles and numbers) and for `agent_updated` and `agent_enforcement_widened` (the old and new agent status or enforcement mode), and `null` for every other action: their writers store nothing there or a keyed hash.
- `metadata` holds the keys listed for the row's action that the row has, each as stored when it is a string, a number, a boolean or null (`plans`, `changed_fields`, `redirect_uris`, `suspended_agent_ids`, `reowned_agent_ids`, `retained_feed_ids`, `actions`, `categories` and `phases` also a list of strings, `invitations` a list of objects with the three keys named). It is `null` for a row that stores none. `backend/src/services/audit_log_catalog.py` lists every action's keys; keys that hold free text, names, addresses or keyed hashes are never answered.
- A row of an action no writer stores (a removed writer, a row written by hand) is not returned; asking for one with `action` is a `422`. Plan changes have their own read, `GET /api/v1/admin/plans/audit`.

### Access events

Issue #3165. Read-only: the rows of `memory_access_events` (who read, searched or changed which context and memory), newest first. What the table records and who reads it: [Audit trails](ops/audit-trails.md#memory_access_events).

| Endpoint | Who | Purpose |
|----------|-----|---------|
| `GET /api/v1/workspaces/{workspace_id}/access-events` | An owner or admin of the workspace, browser session (an API key is refused). No plan gate. | The workspace's rows. A private context's rows only for its creator (and accounts linked to the creator); rows of a purged context only when recorded as shared. `403` for anyone else; `404` for an owner or admin of a soft-deleted workspace. |
| `GET /api/v1/admin/access-events` | A system admin, as every system-admin route (`404` in `off`). | Every workspace's rows, soft-deleted and purged workspaces included. |

Query parameters, all optional and combined with AND. A value outside these rules is a `422`:

| Parameter | Meaning |
|-----------|---------|
| `since`, `until` | The window `[since, until)`, ISO 8601 with a zone (percent-encode the `+` of an offset as `%2B`). `until` defaults to now, `since` to `until` minus 7 days. At most 31 days; a value without a zone, or a window that would start before year 1, is refused. |
| `limit` | 1 to 100 (default 50). |
| `cursor` | The previous answer's `next_cursor` (at most 512 characters); send the same filters and window. |
| `workspace_id` | System-admin route only: one workspace. |
| `user_id` | 1-255 characters without a NUL, exact. |
| `context_id`, `agent_id` | Exact. |
| `memory_id` | The row's `memory_id`, or the memory in the row's `content_memory_ids` / `memory_ids` (the workspace route: on rows with a context, where the list would answer the id; the system-admin route also `requested_memory_id`). |
| `credential_id`, `client_id`, `auth_session_ref` | Exact (`auth_session_ref`: 32 lowercase hex characters, a keyed hash of a browser session that an operator holding `AUDIT_HMAC_KEY` computes; no answer carries it). |
| `principal_type` | `api_key`, `oauth` or `session`. |
| `operation` | One of the table's operations (`recall`, `reference`, `remember`, `update`, `forget`, `load_pinned`, `bootstrap`, `feedback`, `explore`, `load_guardrails`, `list`, `changes_since`, `recall_upcoming`, `recall_nearby`, `export`). |
| `outcome` | `success`, `denied`, `error` or `partial`. |
| `surface` | `mcp` or `rest`. |

The answer: `{"items": [...], "next_cursor": <string or null>, "since", "until"}` (`since` / `until` are the window read, UTC). An item: `{"id", "occurred_at", "workspace_id", "context_id", "memory_id", "user_id", "principal_type", "credential_id", "client_id", "api_key_prefix", "agent_id", "trace_id", "surface", "operation", "outcome", "policy_decision", "result_count", "latency_ms", "has_query", "metadata"}`, times in UTC with `Z`. `query_hash` is never answered: `has_query` says whether the row holds one. As in the [audit export](ops/audit-trails.md#export), `auth_session_ref`, `session_id` and `run_id` are not answered: the session ref links one person's rows and account erasure cannot reach a copy of it, the other two are client-supplied tokens. `metadata` holds the keys the export carries (`MAE_METADATA_KEYS` in `backend/src/models/memory_access_event.py`), each only when its value has the listed kind: `access`, `filter_kind`, `content_memory_ids`, `content_count`, `memory_ids`, `binding_row_filtered_count`, `would_deny_count`, `rollback_id`, and `redacted` (`"erased_subject"` on the rows of an erased account); on the system-admin route also `requested_memory_id`, or `requested_context_id` when no memory was named. On the workspace route a row without a context answers no memory id list, and a row with one answers only the listed ids whose memory is, at read time, in the row's context or another context the reader may see (a cross-context recall records its first context only); a `recall` row drops the id of a memory that no longer exists. The `memory_id` filter matches the lists by the same rule.

A page that takes longer than 5 seconds answers `503` with `"error": "access_events_query_timeout"`: ask for a narrower window or more filters. The answer carries `Cache-Control: no-store`.

Every read writes one `audit_logs` row `access_events_read` (category `audit_read`), committed before the answer; a read whose row cannot be stored answers an error and no rows. Its `metadata`: `workspace_id`, `context_id`, `memory_id`, `agent_id`, `operation`, `outcome`, `principal_type`, `surface`, `since`, `until`, `limit`, `cursor_set`, `count`, and `user_id_filter`, `credential_id_filter`, `client_id_filter`, `auth_session_ref_filter` (whether the filter was given, never its value). The row also stores `user_id_filter_hash`, a keyed hash of the `user_id` filter, which neither `GET /api/v1/admin/audit-logs` nor the audit export answers.

### Audit export

Issue #3166. Read-only: the rows of one audit trail (`audit_logs`, `operation_history` or `access_events`) in a time window, as JSON lines in the `kagura-audit-event/1` envelope (identifiers only), oldest first. The same export as `python -m src.cli.audit_export`: [Audit trails: Export](ops/audit-trails.md#export).

| Endpoint | Who | Purpose |
|----------|-----|---------|
| `GET /api/v1/audit/export` | A system admin of the deployment's `SYSTEM_ADMIN_MODE` (`404` in `off`), or the audit reader token (`Authorization: Bearer <AUDIT_READER_TOKEN>`) in every mode. The token is refused by every other route. | `200 application/x-ndjson`: one event line per row, then one end line. |

| Parameter | Meaning |
|-----------|---------|
| `trail` | Required: `audit_logs`, `operation_history` or `access_events`. |
| `from`, `to` | Required: `from` inclusive, `to` exclusive, ISO 8601 with a zone; `from` before `to`. |
| `workspace_id` | One workspace (`operation_history` and `access_events` only; `422` with `audit_logs`). |
| `category` | Repeatable, `audit_logs` only: the categories of [Audit log](#audit-log). |
| `cursor` | Resume after this cursor (an event line's `cursor`, or the end line's `next_cursor`), at most 512 characters; one of another trail or before `from` is a `422`. |
| `max_rows` | 1 to 100,000 (default 10,000). |

An event line is `{"type": "event", "cursor": <cursor after this row>, ...envelope}`. The last line is `{"type": "end", "window_end", "next_cursor", "complete", "rows"}`: `window_end` is the end actually read (at most `to`, held back while a transaction that may still write into the window is open); `complete` false means `max_rows` was reached (call again with the same `from` / `to` and `cursor=<next_cursor>`); when true, the next window starts at `window_end`. An error after the first byte ends the stream with `{"type": "error", "code"}` and no end line. The answer carries `Cache-Control: no-store`. At most two exports run at once per API process; another answers `429 RATE-001`.

An answer with at least one row first stores and commits one `audit_logs` row `audit_export_read` (see [Audit log](#audit-log)); one whose row cannot be stored answers an error and no line. An empty window answers the end line alone and stores nothing.

### Service notices over MCP

Issue #2762. The notices delivered once per opted-in user in the MCP `bootstrap` reply ([Service notices over MCP](#service-notices-over-mcp)). The routes follow `SYSTEM_ADMIN_MODE` like every system-admin route (a service operator may call them) and work while `MCP_NOTICES_ENABLED` is off, so a notice can be prepared first. There is no edit and no delete: a correction is withdraw + create. Every create and withdraw writes an audit row (`mcp_notice.created` / `mcp_notice.withdrawn`, the actor, the SHA-256 of the text, never the text; a create also `plans`) and a WARNING log line `mcp_notice_created` / `mcp_notice_withdrawn` with the actor, the id and the character count (a create also `plans`).

| Endpoint | Purpose |
|----------|---------|
| `POST /api/v1/admin/mcp-notices` | Write a notice. Body `{"text", "expires_at", "starts_at"?, "plans"?}` (no other key; times with a UTC offset). `201` with the notice. |
| `GET /api/v1/admin/mcp-notices?state=all&limit=50` | The notices, newest first: `{"notices": [...], "delivering": <MCP_NOTICES_ENABLED>}`. `state`: `active`, `scheduled`, `ended` (expired or withdrawn) or `all` (default); `limit` 1-100 (default 50). |
| `POST /api/v1/admin/mcp-notices/{notice_id}/withdraw` | End a notice now: every `bootstrap` that claims notices after the withdrawal commits skips it, while one already claiming at that moment may still deliver it once. Idempotent: an ended notice (withdrawn, or expired on its own) is returned unchanged and no audit row is written. |

A notice: `{"id", "text", "starts_at", "expires_at", "withdrawn_at", "created_at", "state", "delivered_count", "plans"}`; `delivered_count` is the number of people it was delivered to (an aggregate: no recipient is ever listed); `plans` is the list of tier keys it is for, in tier order, or `null` for everyone (notices written before Issue #2800 read `null`). A notice with `plans` is delivered only in a `bootstrap` call whose context is in a workspace on one of those plans, read at delivery, still once per person across all workspaces.

The rules, checked on create:

- **Text** (`422 MCPNOTICE-001`, `details.reason`): one line of plain text, 1-300 characters and at most 900 UTF-8 bytes after normalisation (Unicode NFC, the ideographic space read as a space, spaces trimmed and collapsed). Refused: control and formatting characters, line breaks, every space but U+0020 (`control_or_format_char`); invisible characters such as zero-width or variation selectors (`invisible_char`); `<` `>` `[` `]` `` ` `` `"` `\` `{` `}` `@` and HTML character references such as `&#64;` or `&lt;` (`markup_char`; a plain `&` as in `Q&A` passes); and anything a client could render as a link (`link`): a scheme with `//`, `//` followed by anything but a space (a protocol-relative link such as `//localhost`; also `a//b`), `mailto:` / `javascript:` / `data:` / `vbscript:` / `file:` / `tel:` / `sms:`, `www.`, a host name in any script such as `example.com`, `例え.jp` or `пример.рф` (also `README.md`, `Node.js`, `Ver.アップ`, or `。` with ASCII on both sides such as `Kagura。Kagura` or `MCP。Kagura`: reword them or put a space after `。`; `。` and `｡` count as a dot unless the character directly before or directly after them is Japanese — kanji, kana including `ー`, CJK punctuation, fullwidth and halfwidth forms — so `example。com`, `examplе。com` with a Cyrillic `е`, `test_。com`, `例えa。jp` and `пример。рф` are refused while 「…しました。Kagura」, 「対象は MCP。保存は…」 and 「接続先は MCP。」 pass; accepted residual: a label whose character next to `。` is Japanese, such as `例え。jp` or `exa例。com`, is read as prose, although a browser still resolves such a host; the ideographic numerals `〇` and `〡` do not count as Japanese, so `hell〇。com` is refused), an `xn--` label, an IPv4 or IPv6 address — also in their fullwidth forms and with combining marks inside them. Other reasons: `empty`, `too_long` (also any text over 1,200 characters before normalisation), `too_many_bytes`. The text is never echoed in an error.
- **Window** (`422 MCPNOTICE-002`, `details.reason`): `expires_at` after `starts_at` (`ends_before_start`) and in the future (`already_expired`); at most 30 days long (`too_long`); `starts_at` (default now) at most 90 days ahead (`starts_too_far_ahead`) and not more than 60 seconds in the past (`starts_in_the_past`).
- **Plans** (Issue #2800, `422 VAL-001` with `details.errors[].loc` starting `["body", "plans", ...]`): absent or `null` means everyone who opted in; otherwise a JSON array of one or more distinct tier keys (`free`, `basic`, `pro`, `promax`), compared exactly. Refused: `[]`, an unknown, miscased or padded name (`"enterprise"`, `"Pro"`, `" pro"`), a repeated name (for these `msg` lists the allowed keys), an entry that is not a string (`loc` `["body", "plans", 0]`) and a value that is not an array (pydantic's own `msg`). The input is never echoed. Stored and returned in tier order; a list of all four tiers stays a list (a tier added later is not in it). No edit: withdraw + create.
- **Caps**: at most 3 notices live or scheduled at a time (`409 MCPNOTICE-003`); at most 5 created in any 24 hours, withdrawn ones included (`409 MCPNOTICE-007`). Targeted notices count alike.

`POST .../withdraw` with an unknown id: `404 MCPNOTICE-004`.

### OAuth registration clients

Issue #3298. The OAuth clients allowed to register dynamically (`POST /api/v1/oauth/register`) beside the built-in ones: a name and one or more exact redirect URIs. The routes follow `SYSTEM_ADMIN_MODE` like every system-admin route (a service operator may call them). There is no page in the web UI. Setup and removal: [Clients an operator adds](deployment.md#clients-allowed-to-register-dynamically-issue-3298).

| Endpoint | Purpose |
|----------|---------|
| `GET /api/v1/admin/oauth-registration-clients?limit=50&offset=0` | One page of the entries, newest first (then by `id`): `{"items", "total", "limit", "offset", "builtin"}`. `limit` 1-200 (default 50), `offset` 0 to 2^63-1; `total` counts every entry. |
| `POST /api/v1/admin/oauth-registration-clients` | Add an entry. Body `{"name", "redirect_uris", "enabled"?}` (`enabled` defaults to `true`; no other key). `201` with the entry. |
| `PATCH /api/v1/admin/oauth-registration-clients/{id}` | Change any of the three fields: at least one, never `null`. `redirect_uris` replaces the whole list. Answers the entry; a request that changes nothing leaves `updated_at` alone and writes no audit row. |
| `DELETE /api/v1/admin/oauth-registration-clients/{id}` | Delete an entry. `204`. |

An entry: `{"id", "name", "redirect_uris", "enabled", "created_by", "updated_by", "created_at", "updated_at"}`. `created_by` and `updated_by` hold the admin's user id, or `operator:<address>` for a service operator, and are `null` once that account is deleted. `builtin` (read only, the same on every page, not counted in `total`) lists the clients accepted without an entry, taken from the values registration itself compares with: `{"name", "redirect_uris", "rule"}`, where `redirect_uris` holds the exact callbacks (empty when the client is matched by rule only; for `google_connected_apps`, the configured URIs) and `rule` is a short description of any other match, or `null`.

The rules of a field (`422 VAL-001`, with `loc`, `msg` and `type` per field in `details.errors`):

- **`name`**: 1-100 characters after trimming, at least one of them a visible letter or digit, printable (spaces allowed; no control, zero-width or formatting character, and no space but U+0020). Two names are the same when they differ only in case, full-width or half-width form, or repeated spaces.
- **`redirect_uris`**: 1-10 URIs, none twice.
- **Each URI**: an absolute `https://` URI (lower-case scheme) of at most 512 ASCII characters whose host is a DNS name of two labels or more. A port, a path, a query and a trailing `/` are allowed and are part of the comparison. Not allowed: user information (`user@`), a fragment (`#`), `*`, a backslash, whitespace or a control character, an IP address, a trailing dot on the host, or a character RFC 3986 requires to be percent-encoded.
- **`enabled`**: `true` or `false`.

`409 RES-002` names the reason in `details.reason` and the field in `details.field`:

| `details.reason` | `details.field` | Meaning |
|------------------|-----------------|---------|
| `duplicate_name` | `name` | Another entry, enabled or not, has this name. |
| `duplicate_redirect_uri` | `redirect_uris` | Another entry, enabled or not, lists one of the URIs. |
| `builtin_collision` | `name` | The name is a built-in client's or a reserved provider value. |
| `builtin_collision` | `redirect_uris` | A built-in client already uses one of the URIs. |

An unknown id is `404 RES-001`.

Registration reads the entries in the database at each request and keeps no copy per process, so a change applies to the next registration in every process once the call has answered; no restart. `enabled: false` and `DELETE` both stop new registrations only: clients already registered, and their tokens, keep working. Every create, change and delete writes an audit row (`oauth_registration_client.created`, `.updated`, `.deleted`; see [Audit log](#audit-log)) with the redirect URIs, and one INFO log line `oauth_registration_client_created` / `_updated` / `_deleted` with the actor, the id, the name and, for a change, the fields that changed.

### Sleep Maintenance

| Endpoint                                         | Purpose                                                       |
|--------------------------------------------------|---------------------------------------------------------------|
| `GET /api/v1/admin/sleep-reports`                | List reports with filters (`status`, `source`, `context_id`, `user_id`, `workspace_id`) and pagination. `source` is `sleep` (Sleep runs), `analysis` (Memory Analysis spend rows) or `all` (default); each row carries its `source` (#2219). `workspace_id` (#2844) answers only the reports whose stored workspace id is that UUID, ANDed with the other filters, and `total` counts only those; a value that is not a UUID is a `422`, an id with no report answers an empty list, and a report without a workspace id never matches. |
| `GET /api/v1/admin/sleep-reports/{report_id}`    | Fetch a single report with per-phase results and the full action audit log: `{"report", "actions", "action_count"}`. `?include_actions=false` (#2842) answers `actions: []` and reads no action; `action_count` is still the run's number of actions. |
| `GET /api/v1/admin/sleep-reports/{report_id}/actions` | One page of a report's actions (#2842): `{"actions", "total", "limit", "offset"}`. `limit` 1-500 (default 50) and `offset` from 0 to 2^63-1; a value outside is a `422`, as is a `report_id` that is not a UUID. Actions come in `id` order (the order the run recorded them, so a running report's new actions land on later pages) and carry the fields of the detail route's actions. `total` equals the detail route's `action_count`. An unknown report is a `404` on both routes. Read only. |
| `POST /api/v1/admin/sleep/run` | Run Sleep for the calling admin's own contexts. Body `{"context_id"?, "phases"?}` (`phases`, #3245: see below). `202 {"report_ids": [...]}`; `409 SLEEP-002` while the caller has a running report (a running report that no process is running and that was started more than 15 minutes ago no longer counts: it is marked `failed` as interrupted and the run is admitted, #2856); `404 SLEEP-003` when no context is eligible. Own-account: a service operator gets `403 SYSADMIN-004`. |
| `POST /api/v1/admin/sleep/actions/{action_id}/undo-merge` | Undo one dedup merge of the calling admin's own report. Own-account: a service operator gets `403 SYSADMIN-004`. |
| `POST /api/v1/admin/users/{user_id}/sleep/run` | Run Sleep once for a named user's context (#2838). Body `{"context_id": "<uuid>", "phases"?}` (`context_id` required, `422` without it). `202 {"report_ids": ["<uuid>"]}`: one report, whose `user_id` is the target user. A session admin and a service operator may call it. |
| `POST /api/v1/admin/sleep-reports/{report_id}/actions/{action_id}/undo-merge` | Undo one dedup merge of a named sleep report (#2838). No body. `200 {"restored_memory_id", "winner_id", "report_id", "undone_action_id"}` (ids only). A session admin and a service operator may call it. |

**Run for a user** (`POST /api/v1/admin/users/{user_id}/sleep/run`). The run is the one the scheduled sweep starts for `(user_id, the context's workspace, context_id)`, in the background; the run itself applies the workspace's Sleep state, as for the sweep. It executes inside the process that answers the request, with that process's LLM, embedding, vector-store and Sleep settings (as does the re-embedding of the undo below), so a `service` process needs the same settings as the public processes for these two routes. Checks, in this order:

- `404 RES-001`: no account with this `user_id`.
- `409 SLEEP-002` with `details.running_report_id` and `details.started_at`: the target user has a running report (a running report of the caller does not count). Best-effort under concurrent calls. A running report that no process is running and that was started more than 15 minutes ago no longer counts: it is marked `failed` as interrupted and the run is admitted (#2856).
- `404 SLEEP-003` with `details.context_id`: the context is not eligible. Eligible means the context is live, its `sleep_mode` is not `skip` and the user has a live memory in it. Every cause answers the same message.

The handler writes an `audit_logs` row in the report's commit: action `sleep_run_trigger`, the caller as actor (`operator:<address>` in `service` mode), resource `context:<context_id>`, metadata `{"target_user_id", "workspace_id", "context_id", "report_id"}`, plus `"phases"` (the requested names once each, in run order) when the request named them (#3245). The row records the request and stays when the run fails. A refusal writes nothing. The row is read back through `GET /api/v1/admin/audit-logs` (`action=sleep_run_trigger`, see [Audit log](#audit-log)).

**One-phase runs** (`phases`, #3245, both run routes). An optional list of phase names: `edge_discovery`, `related_index`, `dedup_merge`, `merge_retention`, `forget_retention`, `measurement_retention`, `importance_reeval`, `consolidation`, `supersede_apply`. Any other name (`reindex` included) or an empty list is a `422` before anything is written; a repeated name counts once; omitted or `null` runs every phase, as before. Only the named phases run: every other phase is in the report as skipped with `skip_reason: "not_requested"`, the named phases that call a model share the run's whole call allowance, and Reindex and Report always run. The context's `sleep_mode` still decides first, and the related index and Supersede Apply run only with their switch on. See [One-phase runs](sleep-maintenance.md#one-phase-runs-3245).

**Undo for a report** (`POST /api/v1/admin/sleep-reports/{report_id}/actions/{action_id}/undo-merge`). The action is found by `action_id` and `report_id`, whoever the report belongs to. `404 SLEEP-UNDO-action_not_found` for an unknown action, an action of another report and an unknown report alike. Then the checks and answers of the own-account undo: `400 SLEEP-UNDO-not_a_merge`, `409 SLEEP-UNDO-already_restored`, `409 SLEEP-UNDO-edge_changed`, `409 SLEEP-UNDO-not_merge_deleted`, `410 SLEEP-UNDO-memory_purged`. A successful undo records:

- an `undo_merge` action on the same report, whose `undone_by` is the caller's `user_id` for a session admin and the fixed string `operator` for a service operator (the report's actions are read by workspace members; an operator's address is recorded in `audit_logs` only);
- the workspace's operation history event `sleep.undo` (without an actor for an operator);
- an `audit_logs` row: action `sleep_merge_undo`, the caller as actor, resource `sleep_report:<report_id>`, metadata `{"target_user_id", "workspace_id", "context_id", "report_id", "action_id", "restored_memory_id", "winner_id"}`, read back through `GET /api/v1/admin/audit-logs` (`action=sleep_merge_undo`).

Neither route answers, logs or audits memory text, tags, the target user's e-mail or name, or a context's name; the audit row names the caller, as stated above. The own-account undo writes no `audit_logs` row.

Each report, in the list rows and in the detail's `report`, carries `budget_limited_phases` (#3019): `{phase: "skipped" | "cut"}` in run order, `{}` when no phase was limited. `skipped` means the phase did not run because its budget was used up at entry, `cut` that it stopped with work left; the map is derived from the stored phase results. Every phase that ran has `candidates_considered`, `no_action_reasons` and `budget_cut` in its result's `details`, and the detail's `merge_retention_result` holds the `forget_retention` and `measurement_retention` results under those keys.

Each report, in the list rows and in the detail's `report`, carries `workspace_name` next to `workspace_id` (#2844): the workspace's name while it is live, `null` for a soft-deleted or missing workspace and for a report without a workspace id. One query resolves the names of a response; nothing else about the workspace (owner, members, plan) is answered. The workspace-scoped routes (`GET /api/v1/workspaces/{workspace_id}/sleep-reports` and its detail) share the model and fill it the same way.

Sleep's lane picker actions (phase `lane_select`) and `importance_result.lane_select` ([#3245](https://github.com/kagura-ai/memory-cloud/issues/3245)) are shown only to the report's own user reading with their own credential: they judge that person's memories, which only that person reads ([Lane picker decisions](#lane-picker-decisions-3245)). Every other read leaves them out, by one rule on the admin detail and actions routes, the workspace-scoped detail (`GET /api/v1/workspaces/{workspace_id}/sleep-reports/{report_id}`, workspace owner or admin) and the MCP `get_sleep_report`: a system admin or a service operator reading another user's report, a workspace owner or admin reading another member's, and anyone reading with an agent-bound, delegated or connector credential. `action_count` and `total` count what is returned, and `lane_select_actions_withheld` says how many lane picker actions were left out (`null` when nothing was: the caller sees them, or the run has neither such an action nor the blob); no detail of them is returned. Why the lane phase did nothing is in the report its own user reads (`skipped`, `skip_reason`); a failed preflight is also logged as `sleep_lane_preflight_failed`.

See [Sleep Maintenance](sleep-maintenance.md) for the full Sleep cycle design, `sleep_mode`, and rollback semantics.

### Memory Health (deprecated)

| Endpoint | Purpose |
|----------|---------|
| `GET /api/v1/admin/memory-health` | **Deprecated** (#2764): an alias of [`GET /api/v1/memory-health`](#memory-health) that answers a system admin with the same document, with the same `context_id` parameter. It is removed in a later release; call the new path. A service operator gets `403 SYSADMIN-004` (it has no contexts of its own). |

### Environment Console

Read-only view of the deployment's environment-backed settings, behind the admin UI's Environment page. Every key is set via environment variables and applied on restart/redeploy — there is no runtime override.

| Endpoint                          | Purpose                                                       |
|-----------------------------------|---------------------------------------------------------------|
| `GET /api/v1/config`              | The **effective** value of each key (what the running process uses), as `{key, value, category, description, is_sensitive, read_only}`. `read_only` is `true` for every key. Any authenticated caller; the admin-only categories are returned to system admins only: `hosted` (BYOK / cost-display / plan-page flags, managed LLM lane, reranker defaults and endpoint), `signup` (registration, email sign-up, provider-link confirmation, beta invites and the per-user invite quota), `rewards` (the referral switch, rewards, cap and redeem window) and `operations` (MCP notices, dual-control force-transfer, BM25 drift cron and reveal rate limit, the operations probe interval, upload scanning, `SLEEP_LLM_FORCE_ENV`). Credentials embedded in a URL value are always masked (`https://***@host`). |
| `GET /api/v1/config/schema`       | Display metadata per key (type, description, `requires_restart`, impact, examples). |
| `PUT /api/v1/config/{key}`, `POST /api/v1/config/batch` | Always refused with `409` `CFG-002` (`details.keys` lists the refused keys); a batch is refused as a whole. Change the environment and restart/redeploy instead. |
| `GET /api/v1/admin/environment` | The same settings for an administrator (#2837): a session admin in `session`, a service operator in `service`, `404` in `off`, like every system-admin route. No query parameter. `{"configs": [...], "embedding_models": {...}}`, described below. |

`GET /api/v1/admin/environment` answers the values of the process that serves the request. Processes of one deployment can run with different environments (a `service` process beside public ones), so the answer describes that process only.

- `configs`: every key of the seven categories (`embedding`, `search`, `system`, `hosted`, `signup`, `rewards`, `operations`), in that order, as `{"key", "category", "value", "type", "description", "requires_restart"}`. `value` is the effective value; `type`, `description` and `requires_restart` come from the key's schema entry and are null for a key without one. Credentials embedded in a URL inside any string value are masked (`https://***@host`). A key whose value is not answered carries the string `***MASKED***` as its `value`, whatever it is set to; every key of today's categories is answered.
- `embedding_models`: `{"default_model", "offered": [{"name", "dimensions", "provider"}]}`, the models the deployment offers (`EMBEDDING_MODEL_ALLOWLIST`) and its default. The route does not report whether a provider is reachable: it reads no stored key and calls no endpoint.

Rows written to the `config_overrides` table by earlier versions were never read by any runtime consumer; they are ignored.

### Neural Config

Sleep and Neural Memory tuning knobs (LLM provider, budgets, per-phase toggles, reranker weights) are persisted in `neural_config` and exposed under `/api/v1/admin/neural-config`. The fields are editable from the admin UI's Neural Config page.

### Embedding calibrations

| Endpoint | Purpose |
|----------|---------|
| `POST /api/v1/admin/neural/recalibrate?model=&dimensions=` | Start a model-global calibration for one embedding model and dimensions. Always `202` with `accepted` (`false` when a run for the pair is already in flight) and an echo of the pair. The answer does not say what the run wrote: read the rows below. |
| `GET /api/v1/admin/neural/calibrations` | The model-global calibration rows (#2845). Read only, no parameters, no paging: at most two rows (`knn_seed`, `edge_gate`) per model and dimensions. Follows `SYSTEM_ADMIN_MODE` like every system-admin route (a service operator may call it). |

```json
{
  "knn_seed_override": null,
  "calibrations": [
    {
      "model_name": "text-embedding-3-small",
      "dimensions": 512,
      "kind": "knn_seed",
      "p25": 0.41, "p50": 0.48, "p75": 0.55, "p90": 0.63, "p95": 0.67, "p99": 0.74,
      "sample_size": 10000,
      "sampled_at": "2026-11-01T03:00:00Z",
      "valid_until": "2026-12-01T03:00:00Z",
      "expired": false,
      "threshold": 0.63
    }
  ]
}
```

- `calibrations` is ordered by `model_name`, `dimensions`, `kind`. A pair that was never calibrated has no row. A run that writes nothing (no context uses the pair, or the sample was too small) leaves the pair's earlier rows as they are. A successful run replaces the pair's rows, so `sampled_at` tells when the values were computed and whether a run wrote.
- `kind`: `knn_seed` is the top-k neighbour distribution behind the k-NN seed edges written on ingest; `edge_gate` is the random-pair distribution behind the co-activation edge gate.
- `expired`: `valid_until` has passed. An expired row is still used at runtime.
- `threshold` is computed with the config of the process that answers (its `neural_config` values at that moment): for `knn_seed`, the larger of the row's `knn_seed_min_percentile` percentile and `knn_seed_min_similarity_floor`; for `edge_gate`, the larger of its `min_similarity_for_edge_percentile` percentile and `min_similarity_for_edge_floor`. Another process with a different config can give another value for the same row.
- `knn_seed_override` is `knn_seed_min_similarity`, or `null`. When it is set, it is the seeding threshold and the `knn_seed` rows are not used.
- The read starts no calibration, also for an expired row. Per-context rows are never answered, and the answer holds no row id and no context, workspace, memory or user identifier.

### Worker App Identities

System-admin (`role=admin`) lifecycle API for platform worker app identities (Slack / Discord / Teams bridge apps) — [#1315](https://github.com/kagura-ai/memory-cloud/issues/1315). Signing secrets are **write-only**: responses expose `has_active_secret` and revision metadata, never the secret or its ciphertext. Lifecycle mutations emit post-commit audit log events ([#1339](https://github.com/kagura-ai/memory-cloud/issues/1339)).

| Endpoint                                                          | Purpose                                                       |
|-------------------------------------------------------------------|---------------------------------------------------------------|
| `GET /api/v1/admin/worker-apps`                                   | List identities with lifecycle metadata (`status`, `revision`, active/retiring secret revisions). |
| `POST /api/v1/admin/worker-apps`                                  | Create an identity: `platform` (`slack`/`discord`/`teams`), `app_key`, `display_name`, `signing_secret`. |
| `PATCH /api/v1/admin/worker-apps/{platform}/{app_key}`            | Update `display_name` and/or `status` (`active` / `disabled`); at least one field required. |
| `POST /api/v1/admin/worker-apps/{platform}/{app_key}/rotate-secret` | Rotate the signing secret; the previous secret stays verifiable for `retiring_for_seconds` (default 3600). |

---

## MCP Tools

Kagura Memory Cloud provides MCP tools for memory, contexts, agents, files, resources, maintenance, and administration. See the [MCP Tools Reference](mcp-tools.md) for the full catalog, profiles, and required roles. The examples below illustrate commonly used tools; every other tool shares the same JSON-RPC call shape.

### Authentication and sessions on /mcp

`/mcp` (and `/mcp/w/{workspace_id}`) accepts an API key, an OAuth2 access token or a session cookie. A failed check answers with an RFC 6750 challenge that always names the protected-resource metadata (RFC 9728):

| Request | Status | `WWW-Authenticate` |
|---------|--------|--------------------|
| No credentials | `401` | `Bearer realm="Kagura Memory Cloud", resource_metadata="<origin>/.well-known/oauth-protected-resource"` — no error code (RFC 6750 §3.1) |
| Unknown, expired or revoked token, a workspace-scoped key whose owner does not hold its workspace, or an OAuth token issued for another resource | `401` | `Bearer realm="…", error="invalid_token", error_description="…", resource_metadata="…"` |
| Malformed `Authorization` header: not `Bearer <token>` (the scheme is case-insensitive), or an empty token or one containing whitespace | `401` | `Bearer realm="…", error="invalid_request", error_description="…", resource_metadata="…"` |
| OAuth token without the scope a `tools/call` needs | `403` | `Bearer realm="…", error="insufficient_scope", error_description="…", scope="<granted scopes plus the required one>", resource_metadata="…"` |

- **On an additional host profile** ([Additional public host names](deployment.md#additional-public-host-names-issue-3355)) the endpoint is `/mcp` on the host of the profile's issuer and takes only an OAuth access token whose audience is exactly the profile's own MCP resource. Methods other than `GET`, `HEAD`, `POST`, `DELETE` and `OPTIONS` answer `404` there. Its challenges carry the name of the profile as realm and `<issuer>/.well-known/oauth-protected-resource/mcp` as `resource_metadata`, its server info has the issuer's host as `name` and the profile's display name, when it has one, as `title` (#3427), an `Origin` header must be the origin of the issuer or of the profile's `base_url` (the same two origins are the ones CORS allows there), and more than one `Authorization` header is `invalid_request`. The rules below describe the default host profile.
- **Too many requests on an additional host profile (#3428).** The endpoint there answers `429` with `Retry-After: 60`, no `WWW-Authenticate` and `{"error": "rate_limit_exceeded", "error_description": "Too many requests. Retry after 60 seconds."}` when the account is over the requests per minute of its plan (`X-RateLimit-Limit`, `X-RateLimit-Remaining` and `X-RateLimit-Reset` are sent too; a batch counts its messages and runs none of them), or when the same token was refused 30 times in this minute from the same address. Wait for the time in `Retry-After` and send the request again; do not authorize again. The numbers are in [Request limits of the REST API](deployment.md#request-limits-of-the-rest-api).
- **Credentials that cannot be checked.** When the server cannot look a credential up (the database is unreachable, or the lookup fails unexpectedly) it answers `503` with `Retry-After: 5`, no `WWW-Authenticate` and `{"error": "temporarily_unavailable", "error_description": "Could not verify credentials right now; retry shortly.", "correlation_id": "…"}`. The credential may well be valid: retry the request instead of re-authorizing. A failed workspace membership check on `/mcp/w/{workspace_id}` answers the same way.
- **Audience (RFC 8707).** An OAuth access token bound to a resource must be bound to this server's MCP resource. Every form the [resource rule](#authorization-code-grant-mcp-clients) accepts qualifies: `<origin>/mcp`, `<origin>/mcp/` and paths beneath it such as `/mcp/w/{workspace_id}`, the default port given or left out, the host in any case, any query. The rule applies on `/mcp/w/{workspace_id}` too. A token issued without `resource` is accepted. So is a token bound to exactly `<origin>/resource/api-mcp`, the audience that names the REST API and the MCP endpoint together (see the [resource rule](#authorization-code-grant-mcp-clients)); it is issued only to the clients the deployment lists.
- **Scope.** `memory:read` or `memory:write` per tool, checked on `tools/call` only; see [MCP Tools › OAuth scopes](mcp-tools.md#oauth-scopes). API keys, agent-bound keys and session cookies are not scope-checked.
- **Origin.** Checked before authentication on every `/mcp` request. A request without `Origin` (server-side clients such as the Claude and ChatGPT backends, CLI clients) is served. One whose `Origin` is not `CORS_ORIGINS`, the `FRONTEND_URL` origin or an entry of `MCP_ALLOWED_ORIGINS` — including `null` — gets `403` with the JSON-RPC error `-32600` "Forbidden: the request Origin is not allowed for this MCP server".
- **Sessions (session-based Streamable HTTP)** on `/mcp`, `/mcp/` and `/mcp/w/{workspace_id}`:
  - `POST` without `Mcp-Session-Id` opens a session under an id the server chooses (returned in `Mcp-Session-Id`; `mcp-` followed by 16 lowercase hex digits).
  - `POST` naming a session of the caller uses it. One the server does not hold (expired after an hour idle, or lost on a restart or deploy) is re-adopted for the authenticated caller under the same id, so a client keeps working without re-initializing. Only an id of the server-minted shape is re-adopted; any other id was never issued and gets `404`.
  - A session id opened by another user or in another workspace gets `404` with the JSON-RPC error "This session id cannot be used by this connection. Send a new initialize request without Mcp-Session-Id." Such a request does not refresh that session's idle timer.
  - `DELETE` with the caller's `Mcp-Session-Id` ends that session (`204`); an unknown or foreign id gets the same `404`, a request without one `400`. The ended id then gets `404` from every caller until the idle timeout (`MCP_SESSION_TIMEOUT_SECONDS`, default one hour) has passed; the record is kept in process memory, so a restart forgets it.
  - `initialize` echoes `2025-03-26` or `2024-11-05` when the client asks for one of them, and answers any other requested version with `2025-03-26`.
  - A session that negotiated `2025-03-26` accepts JSON-RPC batch arrays (at most 50 messages): the answers to its requests come back as one array, an array of notifications and responses only gets `202`, and an array containing `initialize` or an empty one gets `400` `-32600`. A batch in which a `tools/call` was refused for scope is answered `403` with the `insufficient_scope` challenge; its other messages still ran. A `2024-11-05` session, or one re-adopted after a restart, answers a batch with `400` `-32600`.
  - `GET` gets `405` (`Allow: POST, DELETE`), the Streamable HTTP answer of a server that offers no server-initiated SSE stream. It never opens or re-adopts a session. A `GET` naming a session that was ended by `DELETE`, belongs to another user or workspace, or was never issued still gets the `404` above.
  - Other methods get `405` (`Allow: POST, DELETE`) and other paths `404`. The removed SSE transport answers `410`: `GET /mcp/sse` and `POST /mcp/messages/…`. None of them reads or opens a session.
  - Stateless MCP 2026-07-28 requests have no session and ignore an `Mcp-Session-Id` header.

### 1. remember

Store a new memory.

```python
# MCP Tool Call
{
  "name": "remember",
  "arguments": {
    "summary": "User prefers TDD approach",
    "content": "Always write tests first...",
    "type": "preference",
    "tags": ["testing", "workflow"],
    "importance": 0.9
  }
}
```

### 2. recall

Search memories.

```python
{
  "name": "recall",
  "arguments": {
    "query": "How to implement OAuth2?",
    "k": 5,
    "use_rerank": false
  }
}
```

The top `full` results (default 3; `0` for summaries only) also carry `content`, up to 1,500 characters each, with `content_truncated` / `content_next_offset` when cut — see [MCP Tools › recall](mcp-tools.md#recall).

### 3. reference

Get full memory details. The response is bounded to `max_chars` characters (default 20,000); a larger memory comes back with explicit truncation markers and is read in pages via `content_offset` / `details_offset` / `context_offset` — see [MCP Tools › reference](mcp-tools.md#reference).

```python
{
  "name": "reference",
  "arguments": {
    "memory_id": "550e8400-e29b-41d4-a716-446655440000"
  }
}
```

### 4. forget

Delete memories.

```python
{
  "name": "forget",
  "arguments": {
    "memory_id": "550e8400-e29b-41d4-a716-446655440000"
  }
}
```

### 5. explore

Discover related memories via graph traversal.

```python
{
  "name": "explore",
  "arguments": {
    "memory_id": "550e8400-e29b-41d4-a716-446655440000",
    "depth": 2,
    "min_weight": 0.5
  }
}
```

### 6. list_my_bindings

List your public-bound API keys (read-only introspection, Issue #629). Returns the bindings you own — keys attributed to a single public context for per-key rate-limit, audit, and revoke. Revoked keys are excluded, and so are keys bound to a deleted context or to a context of a workspace that is deleted or that you no longer own or belong to; `key_prefix` is omitted (use `describe_binding`). Takes no arguments.

```python
{
  "name": "list_my_bindings",
  "arguments": {}
}
# → {"status": "success", "count": 1, "bindings": [
#     {"key_id": "akey_3fJ0kQ9pLm2ZtX7cVb1NaR", "name": "slack-bot", "context_id": "…",
#      "context_name": "Slack Bot", "created_at": "2026-06-01T12:00:00Z"}]}
```

### 7. describe_binding

Describe one of your bindings by **exactly one** of `key_id` (the key's public id, `akey_…`, from `list_my_bindings`) or `context_id` (UUID). An integer `key_id` returns `invalid_arguments`. The result is scoped to keys you own and lists them as `list_my_bindings` does; an unknown or not-yours selector, or a binding that tool leaves out, returns a uniform `binding_not_found`. Adds `key_prefix` to the `list_my_bindings` shape. No secret is ever returned.

```python
{
  "name": "describe_binding",
  "arguments": { "key_id": "akey_3fJ0kQ9pLm2ZtX7cVb1NaR" }   # OR { "context_id": "<uuid>" } — not both
}
# → {"status": "success", "binding": {
#     "key_id": "akey_3fJ0kQ9pLm2ZtX7cVb1NaR", "name": "slack-bot", "context_id": "…",
#     "context_name": "Slack Bot", "created_at": "…", "key_prefix": "kagura_pub_…"}}
```

> **Read-only boundary:** minting and revoking bindings stay on the SDK / CLI / HTTP API / dashboard (design decision from #626). Public-bound API keys cannot call any MCP tool — they are rejected at MCP authentication — so these introspection tools are only reachable by the binding's **owner** via a session or workspace-scoped key.

### Agent Substrate tools

These tools back the [Agent Memory Substrate](concepts.md#agent-memory-substrate). `load_pinned`, `load_guardrails` and `recall_upcoming` are deterministic delivery reads; `set_state` / `get_state` drive the agent state lane; `record_measurement`, `recall_series`, `list_measurement_metrics` and `list_measurements` the measurement lane ([Measurement APIs](#measurement-apis)); `feedback` records the retrieval signal.

#### 8. load_pinned

Deterministically load a context's always-load memories (`delivery_mode="always"`) — the complete, unranked set, every call. The deterministic counterpart to probabilistic `recall()`; use it for notes that stay relevant every turn, such as an agent's goal or a standing decision.

```python
{
  "name": "load_pinned",
  "arguments": { "context_id": "550e8400-..." }
}
```

#### 9. load_guardrails

Deterministically load a context's **guardrail set** for a client-side hook: the trusted-tier pinned set plus the memories marked with `details.tool_trigger`, each lane ordered `importance DESC, created_at ASC, id ASC` and capped on its own (`cap` bounds `tool_triggered` only). Read-only, rate-limit exempt, plain SQL. The stored patterns are returned as data — the server validates them on write and never runs them. Full contract, error codes and the shared cache format: [MCP Tools › Tool guardrails](mcp-tools.md#tool-guardrails).

```python
{
  "name": "load_guardrails",
  "arguments": { "context_id": "550e8400-...", "cap": 50 }
}
```

Returns `{status, format, version, pinned: [item], tool_triggered: [item], total_available, truncated, cap, pinned_cap, pinned_total_available, pinned_truncated, tool_triggered_total_available, tool_triggered_truncated, context_id, ...}`; `item = {memory_id, summary, context_summary, type, importance, delivery_mode, tool_trigger|null, source_type, authored_by_caller, created_at, updated_at}`.

#### 10. recall_upcoming

List forward-looking Time Memories (`type="time"` — the lane is keyed on the type; the write path never sets `delivery_mode="on_trigger"`) whose scheduled window is upcoming — deadlines, dated follow-ups. A deterministic time query, not semantic search.

```python
{
  "name": "recall_upcoming",
  "arguments": { "context_id": "550e8400-...", "from": "now" }
}
```

Each item is `{memory_id, summary, type, trigger}`, where `trigger` is the memory's `details.trigger`. Pass `"include_details": true` to get the full `details` object per item instead (it contains the trigger); for a single memory, `reference(memory_id)` is the cheaper way to read it in full.

#### 11. recall_nearby

List memories near a geographic point (`details.location`), nearest first with `distance_m`. A deterministic spatial query over stored coordinates — the WHERE-axis twin of `recall_upcoming`, not semantic search. Store a location with `remember(details={"location": {"lat": 35.68, "lon": 139.76, "label": "optional"}})` — `lat`/`lon` must be JSON numbers (validated server-side), and any memory type can carry one.

```python
{
  "name": "recall_nearby",
  "arguments": { "context_id": "550e8400-...", "lat": 35.6812, "lon": 139.7671, "radius_m": 1000 }
}
```

#### 12. set_state

Upsert agent scratch state (excluded from `recall()`). Requires `Editor`.

```python
{
  "name": "set_state",
  "arguments": {
    "context_id": "550e8400-...",
    "key": "current_task",
    "value": {"step": 3, "plan": "refactor auth"},
    "ttl_seconds": 3600
  }
}
```

#### 13. get_state

Read one key, or omit `key` to list all live state for the context.

```python
{
  "name": "get_state",
  "arguments": { "context_id": "550e8400-...", "key": "current_task" }
}
```

#### 14. feedback

Record whether a recalled memory was helpful (read-adjacent; any `Viewer` may call). Append-only; **collected but not auto-acted-on** (see [eval gate](eval/retrieval-feedback-and-eval-gate.md)).

```python
{
  "name": "feedback",
  "arguments": {
    "context_id": "550e8400-...",
    "memory_id": "660e8400-...",
    "helpful": true,
    "query": "how do I rotate JWT refresh tokens?"
  }
}
```

### Agent Control Plane tools (preview)

| Tool | Purpose |
|---|---|
| `register_agent` / `list_agents` / `get_agent` / `update_agent` / `delete_agent` | Workspace Agent Registry CRUD (Owner/Admin) |
| `bind_agent_context` / `list_agent_bindings` / `update_agent_binding` / `unbind_agent_context` | Purely subtractive context policy (Owner/Admin) |
| `get_agent_bootstrap` | Fail-soft composition of context info + pinned + optional trusted recall + upcoming + state; identity and authorization fail closed |

The control-plane tools use the same JSON-RPC shape as the examples above. Their REST companions and the current preview limitations are documented in [Agent Control Plane APIs](#agent-control-plane-apis-v0490-preview).

---

## Rate Limits

- **API Keys**: 1000 requests/hour
- **OAuth2 Tokens**: 500 requests/hour
- **Web Sessions**: 100 requests/hour

---

## Error Responses

All errors follow this format:

```json
{
  "detail": "Error message description",
  "status_code": 400
}
```

**Common Status Codes:**

- `400 Bad Request` - Invalid request parameters
- `401 Unauthorized` - Missing or invalid authentication
- `403 Forbidden` - Insufficient permissions
- `404 Not Found` - Resource not found
- `429 Too Many Requests` - Rate limit or daily quota exceeded; wait `Retry-After` seconds
  ([Request limits of the REST API](deployment.md#request-limits-of-the-rest-api))
- `500 Internal Server Error` - Server error

### Gate refusals

A refusal caused by the workspace's **plan**, a **quota**, a rollout **allowlist** or a
**deployment** switch carries a machine-readable `details` block, so a client never has to
read the message text or guess from the status code. These refusals use the structured
envelope — `{"error": ..., "message": ..., "details": {...}}` — enumerated in
[`api-surface-1.0/error-responses.md`](api-surface-1.0/error-responses.md#gate-refusals-1644).

Feature refusal (`FEAT-001`, HTTP 403):

```json
{
  "error": "FEAT-001",
  "message": "Feature 'team_invitations' not available on M plan.",
  "details": {
    "gate": "plan",
    "feature": "team_invitations",
    "required_plan": "pro",
    "required_plan_display": "L",
    "current_plan": "basic"
  }
}
```

Quota refusal (`QUOTA-001`, HTTP 429 — or 403 on the resource-token and connector-seat caps,
which have always answered 403):

```json
{
  "error": "QUOTA-001",
  "message": "Context limit reached. Your S plan allows 1 context(s) per workspace.",
  "details": {
    "gate": "quota",
    "quota_type": "contexts",
    "current": 1,
    "limit": 1,
    "required_plan": "basic",
    "required_plan_display": "M",
    "current_plan": "free"
  }
}
```

Reading them:

- **`details.gate`** says *why*. `plan` means a higher tier lifts it. `quota` means a cap was
  reached. `allowlist` means a rollout kill switch and `deployment` means the operator turned
  the feature off — neither of those can be lifted by any tier, so do not offer an upgrade for
  them. Role refusals are `AUTH-101` and carry no details at all.
- **`required_plan`** is the tier **key** to branch on; **`required_plan_display`** is the
  label to render if you have no tier list of your own. Both may be `null`, which means no
  tier lifts this refusal — say so rather than inventing an upgrade.
- **`current` / `limit`** are integers and are absent on the two families that have no integer
  counts: the BYOK embedding spend caps (`QUOTA-002`, which ship `cap_usd` / `current_usd`)
  and the daily API quotas. Render a number-free message when they are missing.
- Pre-existing detail fields (`used_today`, `owned_count`, `max_connectors`, …) are unchanged
  and still shipped; the canonical names were added beside them.
- A `QUOTA-001` with no `gate` and no `quota_type` — the 1 MB memory-size limit, for one — is
  **not** a plan quota: no tier lifts it, so show the message and no upgrade.
- MCP tools return the same keys as top-level fields of their error envelope.

---

## SDKs and Examples

- **Python SDK**: [`kagura-memory-python-sdk`](https://github.com/kagura-ai/kagura-memory-python-sdk) — `KaguraClient` (MCP JSON-RPC) plus REST clients (`ResourceClient`, `FilesClient`, `SecretClient`, `WorkspaceClient`, `AgentsClient`) and a document `FileIngestor`. Supports OAuth2 device flow via `kagura auth login` against the pre-seeded `kagura-cli` public client.
- **JavaScript SDK**: Planned
- **Example Code**: [README Quick Start](../README.md#quick-start) and the [Python SDK](https://github.com/kagura-ai/kagura-memory-python-sdk)

---

## Support

- **GitHub Issues**: [Report bugs](https://github.com/kagura-ai/memory-cloud/issues)
- **Documentation**: [http://localhost:8080/docs](http://localhost:8080/docs)
- **OpenAPI Spec**: `http://localhost:8080/openapi.json`
