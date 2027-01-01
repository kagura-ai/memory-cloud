# Audit trails: what is recorded, who reads it, how long it is kept

For operators of a self-hosted Kagura Memory Cloud. Three tables record who did
what: `audit_logs`, `workspace_operation_history` and `memory_access_events`.
This page says what each records, who can read it through the product, how long
it is kept and what account erasure does to it. Since v0.203.0 (#3163) every
`audit_logs` action is readable through the admin API.

None of the three is an immutable external ledger. Database triggers keep all
three append-only except for what account erasure and the retention purges
change ([Append-only protection](#append-only-protection)), but a database role
that can drop or disable triggers can change them, and the actor and target
columns of `audit_logs` stay writable. Back them up and ship copies off the host
if you need that guarantee ([Export](#export) writes them as JSON lines, from
the command line or over HTTP; [the stdout mirror](#forwarding-to-a-log-platform)
forwards them as they are written). This is not a certified audit retention
guarantee.

## Summary

| Trail | Records | Who can read it | Kept | Changed by |
|---|---|---|---|---|
| `audit_logs` | Admin actions, sign-up decisions, sign-ins and OAuth token issuance, account-security changes, member, invitation and credential changes, agent registry changes, context exports, sync activity, reads of the audit log and of the access events | A system admin, `GET /api/v1/admin/audit-logs`; an account owner, their own sign-ins (`GET /api/v1/me/sign-ins`); every trail is also exported by operators ([Export](#export)) | Without limit by default (`AUDIT_LOG_RETENTION_DAYS`); sync activity 90 days | Account erasure (pseudonyms), the sync prune, the retention purge when set |
| `workspace_operation_history` | Changes to memories, contexts, members, credentials, integrations and Sleep runs, with changed field names only | A workspace owner or admin, in a browser session, on a plan with `operation_history` (every plan with `OPERATION_HISTORY_ALL_WORKSPACES`) | 90 days by default (`OPERATION_HISTORY_RETENTION_DAYS`), plus a per-workspace add-on | Account erasure (pseudonyms), the daily retention purge |
| `memory_access_events` | Memory operations of requests made with an agent-bound API key; with `MEMORY_ACCESS_EVENTS_PEOPLE`, also people's refused operations and exports (`denies`) or all their memory operations (`all`) | A workspace owner or admin (their workspace, private contexts only their own), `GET /api/v1/workspaces/{id}/access-events`; a system admin (every workspace), `GET /api/v1/admin/access-events` | Without limit | Account erasure, on five columns only |

## `audit_logs`

**What a row holds.** `created_at` (UTC), `action`, the actor (`user_id`,
`user_email`; an operator in `SYSTEM_ADMIN_MODE=service` is stored as
`operator:<address>`, a system job as a fixed actor string), `resource` (the
object, such as `workspace:<id>`, `api_key:<public id>`, `context:<id>` or
`user:<id>`), two value columns and `user_metadata`. Rows of account-security
changes, sign-up decisions and a few others also hold the request's IP address
and user agent. Rows hold ids, the operation, its outcome and the time: never
memory content, query text or secrets. Rows added in v0.203.0 hold no e-mail
address or name outside the actor columns, and no IP address or user agent.

**Actions**, by the `category` the API answers for each:

| Category | What is recorded |
|---|---|
| `admin` | Role changes, system admin promotion and demotion, slot bonuses, referral grant revocations, forced ownership transfers, context restores, BM25 drift term reveals, MCP notices, OAuth registration clients created, changed and deleted (`oauth_registration_client.created`, `.updated`, `.deleted`), Sleep runs and merge undos started for a user, context creator transfers (CLI), user deletion by an admin (`user_deleted`) |
| `signup` | Sign-ups blocked and admitted, e-mail sign-ups, beta invites created, revoked and redeemed, sign-up gate changes (`signup_gate.config_updated`, `signup_gate.allowlist_added`, `signup_gate.allowlist_removed`) |
| `account` | Account erasure and its re-runs, terms acceptance |
| `account_security` | Password, MFA, passkey and recovery code changes, sign-in provider links and unlinks, identity links, a password sign-in held until a second step is set up (`mfa_enrolment_required`, with `REQUIRE_MFA_FOR_PASSWORD`; not a list of the accounts without one) |
| `workspace` | Ownership transfers, workspace purges, capacity purges, turn storage settings of a context |
| `workspace_membership` | Members added, removed, re-roled or given context access; invitations created, revoked and accepted. From v0.203.0 these are recorded for browser sessions too (`metadata.via`: `session` or `api_key`) |
| `credentials` | Personal API keys created or rotated (`api_key_created`, `api_key_regenerated`, from v0.203.0), member keys provisioned or revoked (from a session too since v0.203.0), public-bound keys, credentials of a departed member |
| `agent_registry` | Agents and their context bindings created, changed and deleted |
| `public_mcp` | Public MCP domain transitions and endpoint text changes |
| `sync` | Synchronization activity (high volume) |
| `feedback` | Host feedback on a memory |
| `export` | A completed context export (`context_exported`): the context, its workspace and the memory count |
| `audit_read` | Each read of the audit log (`audit_log_read`) and of the access events (`access_events_read`), and each export of an audit trail that wrote rows (`audit_export_read`) |
| `sign_in` | Sign-ins and failed attempts (`sign_in_succeeded`, `sign_in_failed`, `sign_in_locked`), OAuth token issuance (`oauth_token_issued`), rejected API keys and Bearer tokens (`credential_rejected`, off by default). From v0.204.0; see [Sign-in records](#sign-in-records) |

The full list of actions is in the API description of
`GET /api/v1/admin/audit-logs` and in [the API reference](../api-reference.md#audit-log).
`backend/src/services/audit_log_catalog.py` lists every action with what the API
answers of it; a test fails when code writes an action that is not listed.

**Who reads it.** A system admin through `GET /api/v1/admin/audit-logs`
(`SYSTEM_ADMIN_MODE=session`: a signed-in system admin; `service`: the operator
token; `off`: the route does not exist). Filters: `action`, `category`,
`user_id`, `user_email`, `resource`, `from`, `to`; pages of at most 100 rows,
newest first. Each entry answers the stored columns, `ip_address`, and
`user_agent` cut to 512 characters. `metadata` carries only the keys listed for
the row's action (ids, enum values, counts, booleans and times), and the value
columns only for actions that store a role, a number or a state there. There is
no page in the web UI.

Each read stores one `audit_log_read` row with the filters used: the actions and
categories, the time range, the page size and cursor, the number of rows
answered, and whether `user_id`, `user_email` or `resource` was given (never
their values). The row is committed before the answer is returned: a read whose
row cannot be stored answers an error. These rows are kept like every other
row. Every read therefore finds the previous one; a script that polls for new rows asks for
every category except `audit_read`.

**Kept.** Without limit by default, except sync activity (`sync.*`): rows older
than 90 days are deleted. `AUDIT_LOG_RETENTION_DAYS` sets a retention for the
other rows; see [Retention and holds](#retention-and-holds). A database trigger
refuses to delete a row younger than 89 days and to change its action, time or
value hashes ([Append-only protection](#append-only-protection)).

**Erasure.** Account erasure rewrites the subject's id and address to their
salted pseudonym in `user_id`, `user_email` (including the `<id>@api` and
`<id>@oauth` stand-ins of a request made with an API key or an OAuth token),
`resource` and the known metadata keys (`target_user_id`, `target`,
`new_owner_id`, `previous_owner_id`, `assigned_by`, `promoted_by`,
`demoted_by`, `inviter_user_id`, `actor_user_id`, `referrer_user_id`,
`referred_user_id`, `from_user_id`, `to_user_id`, `initiated_by_user_id`,
`approved_by_user_id`, `initiated_by_email`, `deleted_by`, `on_behalf_of`,
the `initiated_by` of an `account_erasure` row, invitation inviters), and
clears the IP address and user agent of the rows the subject acted on. Four keys hold the address an admin acted under:
`promoted_by`, `demoted_by`, `assigned_by` and the `initiated_by_email` of a
dual-control force transfer. They become the address's pseudonym on the rows
written while the subject held the address, by the same rule as `user_email`
(on promote, demote and role assignment rows the two hold the same value), and
whenever the row itself names the subject: a promote, demote or role
assignment row whose `user_email` is already a pseudonym (also one re-keyed
after a salt rotation), or a force transfer the subject initiated
(`initiated_by_user_id`; by the raw account id only up to the end of the
subject's last holding, since an account re-created under the same id later is
another holder). An
`operator:<address>` value is never matched, and a force transfer's IP address
and user agent stay: they are the approver's. Invitation rows written before
v0.203.0 hold the invitee's address, as typed, at `target`. It is matched in
any casing, also before the subject's account existed, back to the previous
known holder of the address, and becomes the pseudonym of the account's address.
While another account is known to hold the address in another casing (account
addresses are unique only as typed), only an invitation typed exactly as the
subject's address, outside that account's holding, is rewritten; the others
stay raw and are counted.
A row written while another account held the address is left raw and counted
(`audit_mentions_kept`). The re-run (`cli.reprocess_erasures`) and the pseudonym
re-key (`cli.rekey_erasure_pseudonyms`) cover the same keys. After upgrading
to the release that rewrites these address keys, run the re-run once
(`python -m src.cli.reprocess_erasures --all`, then `--all --apply --yes`):
it rewrites the addresses that erasures before the fix left at these keys. The re-run also rewrites
`user:<id>` and `target_user_id` of an account that no longer exists, such as
the subject of a `user_deleted` row.

The dual-control requests themselves (`workspace_ownership_force_transfer_requests`,
read by `GET /api/v1/admin/force-transfer-requests`) are rewritten by the same
erasure, in the same transaction, before the audit rows (#3176): the subject's
account id in `target_user_id`, `initiated_by_user_id` and `decided_by_user_id`
becomes its pseudonym, and the address beside the subject's id
(`initiated_by_email`, `decided_by_email`) becomes the address's pseudonym,
whenever the request was written: the id and the address come from the same
admin session, so the row itself says whose address it is (the rule of a force
transfer's `initiated_by_email` key above). Where the session had no address,
the account id stands in its place and becomes the account's pseudonym. An
address beside another admin's id stays. A request still `pending` when its
initiator is erased is cancelled by the erasure (`decided_at` set, no
decider): the four-eyes check compares the approver with the stored
initiator by account id and address, and behind the pseudonyms it could no
longer refuse the same person approving from the operator console or from
an account signed up again. The approval locks the request row, so an
erasure running at the same moment either cancels the request before the
approval reads it (the approval is refused) or waits for the approval and
then rewrites its audit row. Filing a request key-share-locks the target's
user row, so a request for an account being erased waits for the erasure
and is refused. Filing, approving and cancelling also key-share-lock the
acting admin's user row (approving also the initiator's) before the
workspace and the request: an admin whose account is being erased waits for
that erasure and is then refused (`401`, `WS-OWNER-003`; an `operator:`
principal has no account and is not concerned), and an approval never holds
the request while the initiator's erasure waits for it. The single-control
force transfer locks the acting admin's row the same way (#3198). Erasures before the fix left these columns raw:
the re-run (`cli.reprocess_erasures`, plan, then `--apply`) rewrites them by
the account id found on the requests (or on the audit rows) whose pseudonym is
the request's, prints `force-transfer requests <request> N row(s)` and counts
them as `force_transfer_requests_pseudonymized` on its audit row (a pending
request the subject initiated is cancelled there too). An account id that
belongs to an account again (re-registered, also during the run: the
request's transaction checks again, after it locked the requests) is left as
it is. An account id found only on the requests also goes to the audit step
of the same transaction, so an approval of such a request during the run
leaves no raw account id in its audit row. The
pseudonym re-key covers these columns too, and finds the address pseudonyms
beside a subject's id there.

### Admin writes and the erasure of the acting admin

From #3198 every admin write that records its actor (an `audit_logs` row,
`plan_changes.changed_by`, `workspace_addons.created_by`,
`worker_app_identities.created_by` / `updated_by`,
`oauth_registration_clients.created_by` / `updated_by`, a recovered context's
`created_by` or memory's `user_id`) locks the acting
admin's `users` row in the transaction that writes it. An account erasure
holds its subject's row from its first step to its commit, and rewrites
`audit_logs` in that transaction. So a write by an admin whose erasure is
running waits for it and is then refused (`401 SYSADMIN-005`; the
force-transfer routes `WS-OWNER-003`), and a write that locked the row first
makes the erasure wait and is then rewritten by it. Either way no row
written after the erasure keeps the erased admin's raw id or address. An
`operator:` principal has no account and is not concerned. Covered: the
role change, promote and demote, the admin user deletion, the force
transfers, the workspace slot bonus, the plan, `eligible_on_grant` and
add-on changes, the referral revoke, the sign-up gate changes, the MCP
notices, the Sleep run and undo of a named user's report, the context
restore, the applied context recovery (`dry_run=false`), the worker app
create, update and secret rotation, the registration client create, change
and delete (#3298), and the BM25 term reveal. The admin force-erase locks its initiator
when it files the request. The run writes its `account_erasure` row later, in
a transaction that locks the initiator's row first (#3206) and is not refused:
when the initiator's erasure committed since the filing, the row carries the
initiator's pseudonym (`initiated_by`); otherwise the raw id, and an erasure
of the initiator that starts meanwhile waits for the row's commit and then
rewrites it. An `operator:` principal, and an id that never had an account,
stay as they are. The request row (`erasure_requests.initiated_by`) keeps the
raw id until the admin's own erasure (#3214): that erasure writes the admin's
pseudonym on every request the admin started for another subject, whatever
its status, after the audit rows. It locks those rows together with its own
request row in one statement, in id order, as the last rows of its
transaction, and counts them as `erasure_request_initiators_pseudonymized`.
A filing by the admin that commits first is rewritten; one that waits for
the erasure is refused (`401 SYSADMIN-005`). A run of another subject's
request still in progress keeps working and keeps the pseudonym when it
completes. An `operator:` principal is not touched. The admin's own earlier
requests that ended without an erasure (cancelled, or failed before the
Postgres step) are pseudonymized in the same statement (#3222): `user_id`, a
self-service `initiated_by`, the IP and the user agent go (another admin's
id in `initiated_by` stays), status and times stay, `failure_reason` keeps
only its structured part (a free-text exception reason, which can name the
account, becomes a neutral marker), and the salt's fingerprint is stamped; counted as `earlier_erasure_requests_pseudonymized`.
The same holds for every erased account, admin or not. A request of the
account still open is left to the sweep: a self-service filing that raced
the erasure stays `pending` with the raw id until its token expires, and the
sweep that cancels it pseudonymizes it in the same transaction (the log line
`erasure_sweep_pending_reclaimed` counts it as `pseudonymized`). The hourly sweep claims due requests
with `SKIP LOCKED`, so a due request being rewritten at that moment is run
by the next sweep. Admins erased before #3214 are still named raw there
until the re-run (`--all`, then `--all --apply --yes`), which prints
`erasure request initiators <admin's request> N row(s)`; an account erased
before #3222 keeps the raw id on its cancelled and failed-before-commit
requests until the same re-run, which prints
`earlier erasure requests <completed request> N row(s)`. An admin's erasure from this release on rewrites every
`account_erasure` row that names them there, older rows included. An admin
erased before it may still be named raw on such a row until the re-run
(`python -m src.cli.reprocess_erasures --all`, then `--all --apply --yes`) is
applied: it now finds the id at that key and writes the admin's pseudonym.

### Sign-in records

From v0.204.0 (#3164) every interactive sign-in writes a row in `audit_logs`,
category `sign_in`. There is nothing to turn on; there is no backfill.

| Action | Written | `metadata` |
|---|---|---|
| `sign_in_succeeded` | One row per sign-in that opened a session; for the device flow, per approved device | `method`; `held` (a password sign-in or an e-mail sign-up held at the second-step set-up page by `REQUIRE_MFA_FOR_PASSWORD`; for a password sign-in the `mfa_enrolment_required` row is written too); `added_to_session` (Google or GitHub "add another account"); `client_id` (device flow); `provider` (`google` or `github`, for `provider_link_confirm`) |
| `sign_in_failed` | One row per account (or typed identifier), method and reason per 15-minute window, however many attempts fail in it | `method`, `reason`, `count`, `window_start`, `last_at`; `overflow` on the shared row described below |
| `sign_in_locked` | One row for the failed attempt that spent a sign-in budget: five wrong passwords or second factors per account in 5 minutes, or five refused passkeys | `method` |
| `oauth_token_issued` | One row per token the OAuth token endpoint issues (authorization code, refresh, device code), in the token's transaction | `client_id`, `grant_type` |
| `credential_rejected` | Only with `AUDIT_REJECTED_CREDENTIALS=true`: one row per rejected credential per 15-minute window | `method` (`api_key` or `oauth_bearer`), `surface` (`rest` or `mcp`), `count`, `window_start`, `last_at` |

`method` is one of `password`, `password_totp`, `password_recovery_code`,
`password_passkey` (the second step of a password sign-in), `passkey`,
`google`, `github`, `device_flow`, `email_signup` (the completion of an
e-mail sign-up) and `provider_link_confirm` (the e-mailed confirmation that
connects a Google or GitHub account to an e-mail sign-up account and signs
the browser in). `reason` is one of `invalid_credentials`, `invalid_code`,
`invalid_passkey`, `password_changed` (the password changed between the check
and the session), `cancelled`, `oauth_failed`, `oauth_expired`,
`oauth_other_browser`, `provider_unlinked`, `email_in_use`,
`registration_disabled`, `terms_required` (the `error` the login page shows
after a Google or GitHub sign-in), `denied`, `invalid_user_code` (device flow),
`invalid_link`, `signup_refused`, `email_in_use` (the address has an
account), `invalid_request` (e-mail sign-up), `profile_not_allowed`,
`password_login_disabled` and `other`. A password step that stops at the second step writes nothing until
the second step ends.

`password_login_disabled`: with `PASSWORD_LOGIN_ENABLED=false` the password
step is refused (403 `AUTH-312`) before any account is looked up, so its row
is anonymous, keyed by the hash of the typed identifier and coalesced like
other anonymous failures (a login id that cannot be hashed counts in the
shared anonymous row); it spends no sign-in budget and writes no
`sign_in_locked` row. The refused second steps (TOTP and passkey, which carry
only a pending token) and the e-mailed password links write no row: the
account behind a pending token is not read while the switch is off.

`profile_not_allowed`: a sign-in whose account may not use the host profile
of the request is refused (403 `AUTH-315`, or
`/login?error=profile_not_allowed` after Google or GitHub;
[deployment](../deployment.md#account-access-per-host-profile-issues-3388-3389-3390-3391)).
The row names the account for a password sign-in and its second step, for a
passkey sign-in, for an e-mail sign-up completion refused after the account
exists and for a link confirmation refused after the provider was connected. It
is anonymous for a Google or GitHub callback, for a link confirmation refused
before the provider is connected and for an e-mail sign-up completion refused
before an account exists. A refused e-mail sign-up request, account switch or
invitation acceptance writes no row. A refusal before the session step counts
no sign-in attempt, and none writes a `sign_in_locked` row. A failed read of
the account's profiles (503 `AUTH-304`) writes no `profile_not_allowed` row (a
Google or GitHub callback records `oauth_failed`, as for any failure inside
it), and neither does a request whose session is held for the same reason: that
one writes the log line `host_profile_session_held` (one per request, on the MCP endpoint too).
The reason is written only where a host profile was enabled, which is possible
only [outside production](../deployment.md#trying-a-host-profile-outside-production-issue-3421): without
one every account is admitted.

A host profile started by its account ([deployment](../deployment.md#account-access-per-host-profile-issues-3388-3389-3390-3391)) has no audit action of its own. The password sign-in that ends in a start ticket writes no `sign_in_succeeded` row; the confirmation writes it, with the method of that sign-in (`password`, `password_totp` or `password_recovery_code`). The start itself is the row of `account_host_profiles` with `started_via` `start` and its `started_at`, and, when the profile has a terms version, the `terms.accepted` row of the acceptance (source `start` in `terms_acceptances`). A confirmation that finds the account no longer allowed writes one `sign_in_failed` row with the reason `profile_not_allowed`; every other refused confirmation writes no row. They are written only where a host profile is enabled.

**Who.** `user_id` is the account. A failed attempt that named no account (an
unknown login id or address, an address not yet verified, a passkey nobody
registered) is stored with `user_id` `anonymous` and a keyed hash
(`AUDIT_HMAC_KEY`) of what was typed in `new_value_hash`, never the identifier
itself; the API never answers that column. Google and GitHub failures, e-mail
sign-up failures (but for `profile_not_allowed` after the account exists), and
rejected credentials are anonymous. `user_email` is `self-service` on every
sign-in row. The IP address and user agent of the
request are stored (for a coalesced row, those of its first attempt; the user
agent cut to 512 characters); MCP credential rejections have none.

**Coalescing.** The first failure of a window inserts the row; the next ones
raise its `count` and `last_at`, on every failure up to 16 and then at each
power of two (so past 16 the count is a lower bound, at most half below the
true number). Failures that arrive while the row is being inserted are added
once it is stored, and a row whose insert failed is inserted by the window's
next failure with the whole count. The window is that of the failed request, not of the
moment its queued row is written. The counters live in Redis for two windows. At most 1,000
anonymous rows of each action are started per window; past that, new identifiers count in one
shared row per method and reason without a hash (`overflow: true`) and leave no Redis key of
their own, and the attempts of an identifier that met the cap while racing its first attempt
all count in the shared row. A row of an account is written only while the account exists: a
row queued before the account's erasure and written after it is dropped (the
`sign_in_record_skipped_account_gone` line), so the erasure's audit sweep is not undone. Attempts
refused with 429 while a budget is spent write no row: the lockout row covers
them.

**Writes never fail or slow a sign-in.** The rows (all but the token's) are
written by a task of the API process after the request has its answer: at
most 4 at a time, 1,000 waiting; past that a row is dropped and the
`sign_in_records_dropped` line counts it. At shutdown the process waits up to
5 seconds for them. A row that cannot be written is logged
(`sign_in_record_failed`, `credential_rejection_record_failed`,
`oauth_token_issued_row_failed`) and the sign-in goes on. A token's row is
written in a savepoint of the token's transaction.

**Account owners** read their own rows (sign-ins, failed attempts and
lockouts; not token issuance, which a client repeats every hour, nor rejected
credentials, which are stored without an account) through `GET /api/v1/me/sign-ins` in a browser
session: the last 30 days, newest first, pages of at most 100. Anonymous rows
are never listed, not even those whose hash matches the owner's address. The
account settings page shows them under "Recent sign-ins".

**Export.** The [export](#export) of `audit_logs` carries the metadata above
(a failed sign-in's `reason` only when it is one of the values listed) and
the target `sign_in` with the method, `oauth_client` with the client id or
`credential` with the credential kind. An anonymous row's actor is
`{"kind": "anonymous", "id": null}`; its keyed hash, `user_email`, the IP
address and the user agent are not exported.

**Erasure.** The account's own sign-in rows go through the erasure like every
row of the account (pseudonymized `user_id`, IP address and user agent
cleared). Anonymous failed attempts whose keyed hash is that of one of the
subject's addresses or its login id keep their action, time and hash, and lose
their IP address and user agent. The Redis counters of the account are deleted
with its other rate-limit keys.

**Volume.** One row per sign-in, per token issuance (a connected client
refreshes about once an hour) and per failure window. Rejected credentials are
off by default because callers without an account drive their volume; turn
them on with `AUDIT_REJECTED_CREDENTIALS=true` on every API process.

## `workspace_operation_history`

Changes to memories, contexts, members, credentials, integrations and Sleep
runs, as operation kinds with changed field names, never values. See
[Workspace operation history](../concepts/operation-history.md) for what is and
is not recorded.

**Recorded only on a plan with the `operation_history` feature.** By default the
`pro` and `promax` tiers have it and `free` and `basic` do not, so on a default
self-hosted install a workspace on a lower tier records no operation history.
To record it for every workspace, set `OPERATION_HISTORY_ALL_WORKSPACES=true`
(see [Recording operation history for every workspace](#recording-operation-history-for-every-workspace)).
To record it on one more tier only, add `operation_history` to the tier's
feature set. The variable replaces the tier's whole set, so list every feature
it keeps, for example for `basic` with its defaults:

```bash
PLAN_BASIC_FEATURES=api_keys,oauth,reranking,managed_embeddings,secret_store,content_chunks,user_fact_mark,operation_history
```

Recording starts with the next change after the API restarts with the new value;
nothing earlier is recorded. See
[Feature set override](../deployment.md#feature-set-override-plan_key_features).

**Who reads it.** A workspace owner or admin, in a browser session (API keys are
refused), under **Workspace settings → Operation history**. Events of a private
context: only its creator.

**Kept.** 90 days by default (`OPERATION_HISTORY_RETENTION_DAYS`, 30 to 36500),
plus up to 3650 days per workspace through the `history_retention_days` add-on.
Expired rows are hidden at once and deleted daily; see
[Retention and holds](#retention-and-holds). Database triggers refuse to change a
row except its account ids, and to delete a row younger than 29 days while its
workspace exists ([Append-only protection](#append-only-protection)).

**Erasure.** Actor, affected user, context owner and member target ids become the
salted pseudonym.

## `memory_access_events`

One row per memory operation of a request made with an agent-bound API key: the
account, principal type, the API key prefix (from v0.203.0; rows written before
have none), agent, workspace, context, operation, outcome, policy decision and a
keyed hash of the query, never the query text. Ten operations write success
rows for agents at every setting; `explore`, `list`, `changes_since`,
`recall_upcoming`, `recall_nearby` and the session `bootstrap` (with the REST
list and graph) write their success rows only with
`MEMORY_ACCESS_EVENTS_AGENT_READ_LANES=true` (default `false`), and deny rows
always. Every completed context export writes an `export` row. A recall over
several contexts writes one row per context.

**People** (requests made with a session, an OAuth token or a key without an
agent, #3165) are recorded at the level `MEMORY_ACCESS_EVENTS_PEOPLE` sets:

| Level | Recorded for people |
|---|---|
| `off` (default) | Nothing |
| `denies` | Every refused operation, and every completed context export |
| `all` | Every memory operation, reads and writes, and every refusal |

The read lanes write counts, never id lists: `lane` in `event_metadata` names the
handler (`memory_list`, `memory_list_all`, `graph`, `session_bootstrap`), the REST
list's `has_q` says a summary filter was given (its text is never stored), and a
session start carries the counts of its components. The REST list without a context
writes one row per context of its page, in that context's workspace, so a private
context or another workspace is never counted in a row of the caller's current
workspace. A recall that finds nothing writes its row too, with `result_count` 0.

A refused request writes one row, for people and agents alike: the operation,
`outcome="denied"`, the ids the caller sent (`requested_memory_id` or
`requested_context_id` in `event_metadata`) and `access`, never the reason and
never an id read from the database, so a missing target and a refused one look
the same (an agent binding's refusal of a named memory included: it is stored as
`rbac_denied`). A refusal because the workspace's slot is suspended writes
nothing. The row's workspace is the caller's: the key's workspace, the
workspace an MCP connection is bound to, else the account's current workspace.
Each MCP tool call is a request of its own, also inside a JSON-RPC batch.
Deny rows are capped at 60 per account (agents: per agent) per minute and API
process; a row with `deny_rows_capped` (at most one a minute) marks where the
rest was dropped. A person row also stores the key's public id (`credential_id`), the
OAuth client (`client_id`) or a keyed hash of the browser session
(`auth_session_ref`), never the cookie. The level needs a private
`AUDIT_HMAC_KEY`; see [Deployment](../deployment.md#access-events-for-people-issue-3165).

**Lost rows.** A row is written on a connection of its own within 0.5 s. A row
that fails or misses that deadline is not retried: the API logs
`memory_access_event_write_failed` at ERROR. Alert on that line. A write that
runs past the deadline after its commit (closing the session) lost nothing: it
logs `memory_access_event_write_late_after_commit` at WARNING instead.

**Who reads it.** Since #3165, two routes, both session or system-admin only, with a
time window of at most 31 days (default the last 7) and 1 to 100 rows a page (`limit`,
default 50):

- a workspace owner or admin reads their workspace's rows
  (`GET /api/v1/workspaces/{id}/access-events`). A private context's rows are answered
  only to its creator (and accounts linked to the creator), as in operation history; rows
  of a purged context only when they were recorded as shared. Refused requests are
  answered without the ids the caller named, and a row without a context without its
  memory id list. On other rows a listed memory id is answered only when the memory is,
  at read time, in the row's context or another context the reader may see (a
  cross-context recall records its first context only); a recall row drops the id of a
  memory that no longer exists.
- a system admin reads every workspace's rows (`GET /api/v1/admin/access-events`),
  soft-deleted and purged workspaces included, with the ids a refused caller named.

Neither answers `query_hash` (`has_query` instead), nor `auth_session_ref`,
`session_id` or `run_id`, the columns the [export](#export) leaves out. Both answer
the metadata keys the export carries, the erasure marker
(`{"redacted": "erased_subject"}`) included. Each read writes an
`access_events_read` row to `audit_logs` (category `audit_read`): the filters, never the
rows, and the `user_id` filter only as a keyed hash (the [export](#export) carries the
boolean beside it only). `query_hash` stays with operators: SQL and the export.

The export below does not go through these routes: it builds its access-event lines
itself (`backend/src/services/audit_envelope.py`, with the metadata allow-list
`MAE_METADATA_KEYS`), for operators, with no visibility rule.

**Kept.** Without limit. Database triggers refuse `UPDATE`, `DELETE` and
`TRUNCATE`, except on the five columns account erasure rewrites. See
[memory_access_events retention](memory-access-events-retention.md).

**Erasure.** The five erasure columns only (`user_id`, `session_id`, `run_id`,
`event_metadata`, `auth_session_ref`). The API key prefix and the key's public
id (`credential_id`, on agent rows) are not among them: both stay on the row
after the key's owner is erased.

## Export

The rows of one trail in a time window, as JSON lines, oldest first, in the
[event envelope](#the-event-envelope): from the command line
(`python -m src.cli.audit_export`, below) or over HTTP
([`GET /api/v1/audit/export`](#over-http)). Both read the same rows, write the
same lines and store the same read row.

### From the command line

`python -m src.cli.audit_export` writes the export. Run
it where the API runs (same environment: `DATABASE_URL`, `AUDIT_HMAC_KEY`), for
example inside the API container:

```bash
python -m src.cli.audit_export --trail audit_logs \
    --from 2026-11-01T00:00:00Z --to 2026-12-01T00:00:00Z --output audit-2026-11.jsonl
python -m src.cli.audit_export --trail operation_history --workspace <uuid> \
    --from 2026-11-01T00:00:00Z --to 2026-12-01T00:00:00Z > history.jsonl
python -m src.cli.audit_export --trail access_events \
    --from 2026-11-01T00:00:00Z --to 2026-12-01T00:00:00Z > access.jsonl
```

- `--trail`: `audit_logs`, `operation_history` or `access_events`.
- `--from` (inclusive) and `--to` (exclusive): ISO 8601 with a zone.
- `--workspace <uuid>`: one workspace (`operation_history` and `access_events`
  only; without it every workspace).
- `--category <c>`: repeatable, `audit_logs` only: the catalog categories of the
  table above. To leave out the export's own read rows, list every category but
  `audit_read`.
- `--max-rows N`: rows per run, 1 to 100,000 (default 10,000).
- `--cursor <c>`: resume after this cursor.
- `--output FILE`: the event lines go there instead of stdout. With `--cursor`
  they are appended to FILE (which must end with a complete line); without it
  FILE must be missing or empty, so a fresh run never overwrites an earlier
  export. FILE is never truncated, is created readable by its owner only, and
  is locked for the run: a second run on the same FILE is refused while the
  first one writes. A run refused for its arguments leaves FILE as it was.

Each event line carries `"type": "event"` and a `cursor`, the position after
that row. The closing line goes to stderr, so stdout stays pure JSON lines:

```json
{"type":"end","window_end":"2026-12-01T00:00:00Z","next_cursor":null,"complete":true,"rows":5120}
```

Exit codes: `0` complete, `3` incomplete (`--max-rows` reached: run again with
the same `--from` / `--to` and `--cursor <next_cursor>`), `2` bad arguments (a
cursor of another trail or window, `--workspace` with `audit_logs`), `1` an
error. A run that stopped half way resumes with the `cursor` of the last
complete line in its output.

Resume into the same output: `--output` appends when `--cursor` is given, and
a shell redirect needs `>>` (a `>` truncates the file before the command runs):

```bash
python -m src.cli.audit_export --trail audit_logs \
    --from 2026-11-01T00:00:00Z --to 2026-12-01T00:00:00Z \
    --cursor <next_cursor> --output audit-2026-11.jsonl
python -m src.cli.audit_export --trail access_events \
    --from 2026-11-01T00:00:00Z --to 2026-12-01T00:00:00Z \
    --cursor <next_cursor> >> access.jsonl
```

If a run was cut off in the middle of a line, delete that partial line first:
the resume refuses a file that does not end with a complete line.

### Over HTTP

`GET /api/v1/audit/export` answers the same lines as `application/x-ndjson`, for
a log shipper or a script that pages the trails on a schedule. A system admin of
the deployment's `SYSTEM_ADMIN_MODE` may call it (a signed-in admin in `session`,
the operator console in `service`), and so may a holder of the
[audit reader token](#audit-reader-token):

```bash
curl -sS -H "Authorization: Bearer $AUDIT_READER_TOKEN" \
  "https://memory.example.com/api/v1/audit/export?trail=operation_history&workspace_id=<uuid>&from=2026-11-01T00:00:00Z&to=2026-12-01T00:00:00Z" \
  > history.jsonl
```

Query parameters: `trail` and `from` / `to` (required, as the CLI's `--trail`,
`--from`, `--to`; percent-encode the `+` of an offset as `%2B`), `workspace_id`,
`category` (repeatable), `cursor` and `max_rows` (1 to 100,000, default
10,000). A request the export cannot answer (no zone, `from` not before `to`,
`workspace_id` with `audit_logs`, `category` with another trail, a cursor of
another trail or before `from`) is a `422`.

Every event line carries its `cursor`; the last line is the end line, the one
the CLI writes to stderr:

```json
{"type":"end","window_end":"2026-11-30T23:55:00Z","next_cursor":null,"complete":true,"rows":5120}
```

When `complete` is false, `max_rows` was reached: call again with the same
`from` / `to` and `cursor=<next_cursor>`. When it is true, start the next window
at `from=<window_end>`. A stream that broke resumes with the `cursor` of its last
complete line. The status is sent before the rows, so an error in the middle of
the stream cannot change it: the stream then ends with
`{"type":"error","code":"<error code>"}` and no end line (the server logs
`audit_export_failed` with the error class); resume from the last event line.
The answer carries `Cache-Control: no-store`.

At most two exports run at once per API process; a third answers `429`
(`RATE-001`, `Retry-After`). Each batch of 1,000 rows runs in a short database
session of its own, as for the CLI.

**Poll interval.** A shipper that polls an empty window stores nothing (see
below), but every poll that finds rows stores one `audit_export_read` row per
trail: polling three trails every minute during continuous activity writes up
to 4,320 rows a day. Poll every 5 to 15 minutes with a large `max_rows`, leave
the `audit_read` category out of the `audit_logs` export if you do not want
your own reads back, and consider `AUDIT_LOG_RETENTION_DAYS`
([Retention and holds](#retention-and-holds)).

### The window, the read row, what is read

**The window end is settled.** Every trail takes its time before the row
commits (the start of the writing transaction, or a time set by the API during
it), so a row of a long transaction (an erasure, a workspace purge, a CLI run)
can commit after a reader passed its time. The export therefore never reads
past 5 minutes before the database clock, nor past 5 minutes before the oldest
transaction still open under the application's database role (the same margin,
for an API clock behind the database's): no row below that end can still
commit. Writers stamp a row with the time they write it, never with an earlier
time carried over from a transaction that already committed (a workspace purge
commits per chunk and stamps each chunk's history rows when it writes them). `window_end` is the end actually used, at most
`--to` (`to` over HTTP). A consumer that exports windows back to back starts the next window at
`window_end`; it needs no overlap and no de-duplication (`(trail, id)` is
unique if it overlaps anyway). A session left idle in a transaction holds the
end back; the export logs `audit_export_window_held` with the age when that
hold is over 15 minutes. Transactions of another database role are not visible
to the export; only the 5-minute margin covers them, so run every API, worker
and CLI process under the same role.

**Recorded as a read.** An export that writes at least one row first stores one
`audit_export_read` row (category `audit_read`) and commits it before the first
line (an export whose row cannot be stored answers an error and no line): the
actor (`cli:audit-export` for the CLI, `audit_reader:<n>` for the reader token,
the admin's account id or `operator:<address>` over HTTP), the trail, the workspace and categories asked
for, `from`, the `to` actually used, whether a cursor was given, `max_rows` and
`via` (`cli`, `audit_reader`, `session` or `operator`). An export that finds nothing to write stores no row, so polling an empty
window does not grow `audit_logs`. These rows come back in the next
`audit_logs` export; ask for the other categories to leave them out.

**What it reads.** What the tables hold: retention is not applied, so
operation history rows past their read window but not yet purged are exported.
`audit_logs` rows of an action the catalog does not list (a removed writer, a
row written by hand) are left out, as in the admin read.
`workspace_operation_history` has an index on `(occurred_at, id)` since
v0.204.0 for the export of every workspace; the export of one workspace and of
the other trails reads the existing indexes. Each batch of 1,000 rows runs in a
short session of its own: no transaction stays open while the file is written.

**Copies are outside erasure.** An exported line keeps the account ids as they
were at export time and the keyed hash of any address. A later account erasure
does not reach it: lines exported before the erasure carry the raw account id,
lines exported after it the pseudonym. An operator who must honour erasure in
copies deletes them where they are kept.

## Audit reader token

`AUDIT_READER_TOKEN` is a read-only service credential for the
[export over HTTP](#over-http): a script presents it as
`Authorization: Bearer <token>` and pages any trail, operation history of one
workspace or of every workspace included. It is accepted by
`GET /api/v1/audit/export` and by no other route; everything else refuses it
like any unknown bearer. It is deployment-wide and not an account: no user row,
nothing for account erasure to reach. Its read rows name it
`audit_reader:0` (the current token) or `audit_reader:<n>` (the n-th previous
one), never an address.

| Variable | Default | Effect |
|---|---|---|
| `AUDIT_READER_TOKEN` | *(empty)* | The token. Empty: no reader credential, the export admits system admins only. No blanks or commas. Under `ENVIRONMENT=production` it must be 32+ characters, not a shipped placeholder, and differ from every other service credential (`SYSTEM_ADMIN_SERVICE_TOKEN` and its previous values, `BILLING_SERVICE_TOKEN`, `WORKER_SERVICE_TOKEN`, `MCP_PUBLIC_DOMAINS_TLS_REPORTER_TOKEN`). Use `openssl rand -hex 32`. |
| `AUDIT_READER_TOKEN_PREVIOUS` | *(empty)* | Comma-separated earlier tokens, still accepted during a rotation (a WARNING at startup while it is set, and an `audit_reader_token_previous_used` log line with the slot each time one matches). The production rules apply to each. |
| `AUDIT_READER_ALLOWED_CIDRS` | *(empty)* | Optional comma-separated CIDR ranges of the shipper; a matching token from any other address answers `404`. Empty allows every address. A malformed range stops startup. The address is the TCP peer unless `FORWARDED_ALLOW_IPS` trusts a proxy. |

**`SYSTEM_ADMIN_MODE`.** The token works in every mode, `off` included: setting
it is an explicit opt-in to this one read-only route, so a deployment that
turned the admin surface off can still ship its audit trail over HTTP. With the
token unset, `off` stays absolute: the export answers `404` before any
credential is read, and `/openapi.json` leaves it out. In `service` the token
needs no `X-Operator-Email`. A bearer that is not the reader token (an API key,
the operator credential) goes on to the system-admin check, which admits or
refuses it as on `GET /api/v1/admin/audit-logs`. Two `Authorization` headers
count as none.

The token is compared in constant time against the current and every previous
value and is never logged (the log lines carry the slot number only). Rotation:
set the new value, move the old one to `AUDIT_READER_TOKEN_PREVIOUS`, restart,
switch the shipper, then remove the previous value and restart again. After a
suspected leak, rotate without a previous value. The token reads every trail
of every workspace, including `query_hash` of the access events (see
[the event envelope](#the-event-envelope)): keep it, and the files it writes,
as private as the database.

## The event envelope

Every exported line is one JSON object (schema `kagura-audit-event/1`):

| Field | Meaning |
|---|---|
| `schema` | `kagura-audit-event/1` |
| `trail` | `audit_logs`, `operation_history` or `access_events` |
| `id` | The row's id in its trail, as text (`(trail, id)` is unique) |
| `occurred_at` | UTC, ISO 8601 with `Z` |
| `workspace_id` | The workspace, or null (an `audit_logs` row with no workspace) |
| `actor` | `kind` (`user`, `operator`, `system`, `audit_reader`, `cli`, `anonymous`, `unknown`) and `id` (none for `anonymous`, a sign-in attempt that named no account) |
| `credential` | `kind` (`session`, `api_key`, `oauth`, an operation history principal kind, `cli`, `unknown` or null), `id` (an API key prefix or public credential id), `client_id`, `agent_id` |
| `target` | `type` (the resource type, the operation history target type, `context` or `memory`), `id`, `context_id`, `memory_id` |
| `operation` | The `audit_logs` action or the operation |
| `category` | The `audit_logs` category, the operation history target type, `memory_access` |
| `outcome` | `success`, `failure`, `denied`, `error`, `partial`, or null for `audit_logs` |
| `surface` | `web`, `api`, `mcp`, `rest`, `system`, `unknown`, or null for `audit_logs` |
| `details` | The trail's extra values (below) |

`details` holds, for `audit_logs`, the metadata keys the export lists for the
action (`backend/src/services/audit_envelope.py`, `ENVELOPE_METADATA_KEYS`, a
subset of what the admin read answers) and `old_value` / `new_value` for the
actions whose value columns hold a role, a number or a state; for operation
history `count`, `changed_fields`, `subject_user_id` and `context_private`;
for access events `policy_decision`, `policy_revision_id`, `result_count`,
`latency_ms`, `trace_id`, `span_id`, `context_private`, `query_hash` and
`metadata` (the ids, counts and enum values the writers store; a deny row that
names a memory never exports a `requested_context_id` next to it, which rows
written before v0.204.0 may hold). An access event
with the key's public id (#3165) carries it as `credential.id`, as operation
history does, and the key prefix in `details.api_key_prefix`; a row without one
keeps the prefix as `credential.id`.

**What a line never holds.** No e-mail address, IP address, user agent, name or
typed text, in any field: the request metadata columns (`user_email`,
`ip_address`, `user_agent`; `session_id`, `run_id` and `auth_session_ref` of an
access event) are not exported, and every id and every string in `details` passes one rule:

- `operator:<address>` becomes `h:<16 hex>` of the address, the same value as the
  bare address (`actor.kind` is `operator`; no line carries the reserved
  `operator:` prefix);
- `cli:<OS user>` becomes `cli:h:<16 hex>` (the fixed command actors such as
  `cli:audit-export` and `cli:transfer_context_creator` stay readable);
- any other value with an `@` becomes `h:<16 hex>`;
- an id with whitespace or longer than 255 characters is dropped.

The 16 hex are the start of an HMAC-SHA256 under `AUDIT_HMAC_KEY` of
`kagura-audit-event/1:` followed by the value, so the same address gives the
same value across lines and exports of one deployment. The prefix keeps it
apart from `query_hash`: a search for an address does not share its first 16
hex with that address's `h:` id. Keys
that hold an address, a name or a typed reason (`promoted_by`, `demoted_by`,
`initiated_by_email`, `name`, `renamed_from`, `reason`, `aborted_reason`) and
client-supplied tokens (`run_id`, `issuer`) are never exported (a failed
sign-in's `reason` is, when it is one of the values its writer picks), and a value is
kept only when it has the kind its key expects (an id, a list of ids, an enum
value, a number, a boolean or a time). Addresses, IP addresses and user agents
stay readable through `GET /api/v1/admin/audit-logs`.

For promote, demote and role assignment rows, whose `user_id` holds the account
the role was given to, `actor` is the acting admin from `user_email` (as a hash,
an operator hash or `system`) and `target` is the account. An operation history
row of an operator or the system has no actor id. `query_hash` (a keyed hash of
the query text, one key per deployment) is in the operator export only: anyone
who can both query the deployment and read export files can test guessed
queries against it, so keep the files as private as the database.

## Forwarding to a log platform

`AUDIT_STDOUT_MIRROR` writes every stored row of the trails it names to the API
process's stdout as one JSON line, as the row is written, so a log agent
(Fluent Bit, Vector, the platform's own) can ship a copy off the host. It is
off by default (empty); set a comma-separated subset of `audit_logs`,
`operation_history` and `access_events` and restart. An unknown name stops
startup, and so does any trail while `AUDIT_HMAC_KEY` is a shipped placeholder
(an address is on a line only as its keyed hash).

```json
{"logger":"kagura.audit","level":"info","event":"audit_event","schema":"kagura-audit-event/1","trail":"audit_logs","id":"48213","occurred_at":"2026-12-15T09:30:00.123456Z", ...}
```

After the first three keys a line is the [event envelope](#the-event-envelope),
the same object the export writes, without `query_hash`. The line does not
depend on `LOG_COLORIZE`: it is plain JSON even when the application log lines
around it are coloured. Keep the lines whose `logger` is `kagura.audit`; the
other lines are application logs.

**What is written, and when.**

- Only rows that were stored, after their transaction committed. A rolled-back
  transaction or savepoint writes nothing; an operation history event a
  workspace is not entitled to, or a duplicate, writes nothing.
- `audit_logs`: every insert, from request handlers and background tasks alike
  (the sign-in rows included). A coalesced row (`sign_in_failed`,
  `credential_rejected`) is written once, when it is inserted, with the count
  of that moment; later raises of its count update the row and are not
  mirrored. The export has the final count.
- `access_events`: written just after the row's own write, not within it: the
  line (and, for a row whose context privacy the database filled in, one read
  of it back for all the rows of the event) does not count against the row's
  0.5 s deadline, so a slow log pipe never turns a stored row into a lost one.
- Updates are never mirrored: account erasure, the pseudonym re-key and the
  retention purges change or delete rows without a line. A line written before
  an erasure keeps the raw account id (see "Copies outside the database"
  below).
- Only the API processes mirror. The CLIs (`audit_export`, the admin and repair
  commands) never do: the export CLI's stdout is the export, and the rows a CLI
  writes reach the copy through the export.

**At most once.** A line is written after the commit; a crash between the
commit and the write, a failed write (`audit_mirror_emit_failed`, with the
trail and the error class) or a process started without the setting loses it.
Writing never fails the request. The export is the reconciliation path:
`(trail, id)` identifies a row in both, so a consumer can fill gaps from the
[export](#export) (CLI or `GET /api/v1/audit/export`) over the same window.

**Blocking write, sizing.** The line is written and flushed in the request's
event loop. A log pipe that stops reading stalls the API. One line is about
400-800 bytes; with `access_events` mirrored there is one per audited memory
operation. The default container log driver keeps 50 MB x 3 per API color
([deployment: changing the cap](../deployment.md#changing-the-cap--issue-2025)):
size it, or run an agent that keeps up, before turning the mirror on, and
mirror `access_events` only when the pipeline is sized for it.

**Copies outside the database.** Erasure cannot reach a line once it is
written. A line keeps the account ids of its time and an address only as its
keyed hash (a pseudonym under `AUDIT_HMAC_KEY`); never an e-mail address, an
IP address, a user agent, a name, typed text or memory content. An operator
who must honour an erasure in the copies deletes them on the log platform.

## Retention and holds

| Setting | Default | Effect |
|---|---|---|
| `OPERATION_HISTORY_RETENTION_DAYS` | `90` | Days every workspace keeps its operation history, before its add-on. 30 to 36500; any other value stops startup. Reads hide older rows at once; the daily job at 05:10 UTC deletes them. |
| `AUDIT_LOG_RETENTION_DAYS` | `0` | `0` keeps every `audit_logs` row. Otherwise 90 to 36500 (1 to 89 stops startup): a daily job at 05:25 UTC deletes rows older than that many days, in batches of 5,000 for at most 10 minutes a day, except the rows below. |
| `AUDIT_RETENTION_PURGES_SUSPENDED` | `false` | `true` holds every retention purge of the audit trails: the operation history purge, the `audit_logs` purge and the sync activity prune skip their runs (`operation_history_purge_skipped`, `audit_log_purge_skipped`, `sync_activity_prune_skipped`, `reason=suspended`). Rows past their retention stay in the table; operation history rows past their window stay hidden from members. |

**What the `audit_logs` purge never deletes.** Code reads some rows back as state,
so the purge keeps them whatever their age:

- `account_erasure` and `account_erasure_reprocess`: the erasure re-run
  (`cli.reprocess_erasures`) and the pseudonym re-key
  (`cli.rekey_erasure_pseudonyms`) find an erasure by its own row;
- `oauth_user_email_synced`: the erasure rebuilds which addresses an account
  held, and when, from these rows (one per address change);
- `context_creator_transferred`: the repair pass of `cli.transfer_context_creator`
  finds what an earlier run moved;
- `member_api_key_provisioned`: `cli.delegated_credentials --mark` finds which
  keys a workspace owner provisioned;
- every row of an erased account: its own rows (its pseudonym in `user_id`) and
  rows about it (`user:<pseudonym>`). The erasure re-run starts the account's
  holdings at its first audit row. The account's own rows hold its pseudonyms
  and no IP address or user agent (the erasure cleared them). A row about it
  written by another actor, such as an admin who disabled the account, still
  holds that actor's address, IP address and user agent, and is kept past
  `AUDIT_LOG_RETENTION_DAYS` like the rest. An erasure interrupted after its
  database step and before its audit-log step (v0.124.x or before) left the
  account's id on its rows until `cli.reprocess_erasures` pseudonymizes them:
  rows that still carry such an id in `user_id` or as `user:<id>` are kept as
  well. Each run finds those ids from the erasure requests (one read of the
  distinct ids older than the cut-off); an account re-created under such an id
  keeps its older rows too.

A run reads the table once: each batch starts after the last row the run
selected. A row another transaction holds (an erasure rewriting it) is skipped
and deleted by the next day's run.

Rows only shown (the admin read, the sync activity feed) are not kept, nor the
rows whose address keys an erasure rewrites (`promoted_by`, `target`, ...): a
purged row needs no rewrite, and an address's plaintext is recovered from the
rows that still name it. A test fails when code starts reading another action
back as state without adding it to the list or saying why it need not.

**Before lowering a retention**, export the rows below the new cut-off, then
count what would go and lower the setting; the next daily run deletes them:

```bash
# inside the API container, from backend/
python -m src.cli.audit_log_purge --dry-run --days 365                            # audit_logs: per action, nothing deleted
python -m src.cli.audit_log_purge --trail operation_history --dry-run --days 60   # operation history: per operation
python -m src.cli.audit_log_purge                                                 # run the audit_logs purge once now (the setting, not --days)
```

The dry run prints action or operation names and counts only, and runs while
purges are held. Without `--dry-run` the command runs the job's code once with
the configured retention: nothing while `AUDIT_RETENTION_PURGES_SUSPENDED` is
on, or for `audit_logs` while `AUDIT_LOG_RETENTION_DAYS` is `0`.

**Holds.** `AUDIT_RETENTION_PURGES_SUSPENDED` does not stop account erasure,
which rewrites rows in place and deletes the operation history of workspaces it
purges. A hold that must stop erasures is a matter for the erasure process (do
not run them while it lasts), not a setting.

**Older releases ignore the hold.** v0.203.0 and earlier know neither
`AUDIT_RETENTION_PURGES_SUSPENDED` nor `OPERATION_HISTORY_RETENTION_DAYS`, and
their purges keep running: the scheduler leader deletes operation history older
than 90 days at 05:10 UTC, and every process prunes `sync.*` rows older than 90
days. Set a hold, or a history retention above 90 days, only once no older
process is left (after a blue/green switch has finished, not during it). A
rollback to an older release lifts both, and the rows the hold protected are
deleted at the next run: export them before rolling back. `memory_access_events` has no
retention setting: its triggers refuse every delete (see
[memory_access_events retention](memory-access-events-retention.md)).

**Volume.** A retention longer than 90 days grows `workspace_operation_history`
in proportion. Check its size with
`SELECT pg_size_pretty(pg_total_relation_size('workspace_operation_history'));`.

## Append-only protection

From v0.204.0 (revision `f84_3166_audit_append_only`), database triggers keep
`audit_logs` and `workspace_operation_history` append-only, apart from what
account erasure, the pseudonym re-key and the retention purges change. A refused
statement fails with SQLSTATE `23001` (`restrict_violation`) and a message that
names the table. `memory_access_events` has had its own triggers since it was
added ([memory_access_events retention](memory-access-events-retention.md)).

| Table | Never changes | May change | May be deleted |
|---|---|---|---|
| `audit_logs` | `id`, `action`, `created_at`, `old_value_hash`, `new_value_hash` | `user_id`, `user_email`, `resource`, `user_metadata` (erasure and the re-key rewrite them); `ip_address` and `user_agent`, to NULL only | A row older than 89 days (the retention purge keeps 90 days at least, the sync prune 90). Never TRUNCATE. |
| `workspace_operation_history` | Every other column | `actor_user_id`, `subject_user_id`, `context_owner_id`; `target_id` on membership rows | A row older than 29 days (the purge keeps 30 days at least), and a younger row together with its workspace. Never TRUNCATE. |

The history's delete rule is checked when the transaction commits: account
erasure and user deletion delete a purged workspace's history and then the
workspace in one transaction, and commit. A transaction that deletes a recent
row of a workspace that still exists, soft-deleted or not, fails at `COMMIT`
and changes nothing. The two floors (89 and 29 days) are fixed in the trigger
functions, not settings; the retention settings' minimums are one day above
them, so a configured purge never reaches a row the database refuses to delete.

**What it does not cover.**

- Who acted and on what. The columns erasure rewrites stay writable, so a
  database role that can update `audit_logs` can still change the actor, the
  resource and the metadata of a row. The triggers protect the action, the time
  and the value hashes.
- A role that can drop or disable triggers (the table owner, a superuser), and a
  session with `session_replication_role = replica`, which skips them all.
- A later migration that must change these rows drops and recreates the
  triggers in its own transaction, and says so in its upgrade notes.

To keep evidence that a database administrator cannot change, copy the rows off
the host with the [export](#export). To remove a recent row by hand (a court
order, say), a role that owns the table disables the trigger
(`ALTER TABLE audit_logs DISABLE TRIGGER audit_logs_no_mutate`), deletes the row
and enables it again, in one transaction.

**Upgrading.** The migration reads no rows. It installs the triggers one table
per transaction under `KAGURA_MIGRATION_LOCK_TIMEOUT` (default 5 s): reads go on,
writers to the table wait at most that long, and on a lock timeout the
migration fails and is run again. The rerun replaces the triggers the first run
committed in place instead of dropping them, so it takes the same locks and
reads go on then too. The previous release's writers already fit the rules, so
the code may switch before or after the migration, and a rollback of the code
keeps working with the triggers in place. A downgrade of the revision removes
them; dropping a trigger locks its table against reads as well, for at most the
lock timeout while it waits and then until the step commits.

## Recording operation history for every workspace

`OPERATION_HISTORY_ALL_WORKSPACES=true` gives every plan tier the
`operation_history` feature, also a tier whose `PLAN_<KEY>_FEATURES` leaves it
out. The writer records every workspace's changes, the read route and the web
UI's **Workspace settings → Operation history** page open for owners and admins
of every workspace, the plan listing shows the feature on every tier, and the
`history_retention_days` add-on applies everywhere. The effective sets are
logged at startup (`plan_tier_features_effective`, with
`operation_history_all_workspaces`).

Recording starts with the next change after the API restarts with the new value;
nothing earlier is recorded. Each covered change then costs one more `INSERT` in
its transaction, as on an entitled plan today. To estimate the volume, count
the memory changes of a day:
`SELECT count(*) FROM memory_revisions WHERE at > now() - interval '1 day';`.
Turning it off again stops recording on the tiers without the feature; the rows
stay and expire by retention, and members of those workspaces no longer see
them.

## Other records

- `secret_access_log`: reads of the secret store, append-only with a
  per-workspace hash chain that workspace admins can verify.
- `usage_stats`: one row per browser-session REST request (path, method, status)
  and one per MCP tool call; a row names neither the memory nor the query.
- `users.last_login_at`, `api_keys.last_used_at` (written at most once per
  `API_KEY_LAST_USED_THROTTLE_SECONDS`) and known devices are overwritten in place.
- Application logs: JSON on stdout with `LOG_COLORIZE=false`, kept by the
  container log driver. Lines with `"logger":"kagura.audit"` are the
  [stdout mirror](#forwarding-to-a-log-platform) of the audit trails. The
  [request limits](../deployment.md#request-limits-of-the-rest-api) write log lines
  only, no audit row: `rate_limit_exceeded`, `request_limit_would_refuse` and, for
  the MCP endpoint of an additional host profile, `mcp_refused_requests_high`. They
  hold no address.

The [sign-in records](#sign-in-records), the [export](#export) (CLI and HTTP,
with the [audit reader token](#audit-reader-token)), the
[stdout mirror](#forwarding-to-a-log-platform), the
[retention settings](#retention-and-holds), the access-event readers
([`memory_access_events`](#memory_access_events)) and the
[append-only triggers](#append-only-protection) are available.
