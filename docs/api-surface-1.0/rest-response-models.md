# REST API Response Models — pre-1.0 surface enumeration

> Issue: #622 — pre-1.0 public API surface enumeration and freeze
> Enumerated at commit 20ae959a2c79cacd2cf7922512ad780f540e9c60 (main HEAD, 2026-06-12)
> Scope: all BaseModel / TZAwareBaseModel subclasses defined in backend/src/api/routes/ (46 route files, 208 model classes at the enumeration commit; #1008 adds the 4 direct model classes of the later `share_keys.py` — 212 of 212 enumerated)
> Re-frozen after #991 (Phase 1): 3 duplicate class names renamed; dead `APIKey*` schemas removed from `models/schemas.py`; redundant `WorkspaceConnectorCreateResponse.resource_pk` dropped.
> Re-frozen after #991 (Phase 2): `WorkspaceConnectorSummary.resource_pk` → public `resource_id` slug (via Resource JOIN); `TelemetryResponse.embedding_config.ollama_base_url` dropped (internal URL, no consumer); sequential int PKs (`APIKeyResponse.id`, `ExternalKeyResponse.id`, `ResourceTokenResponse.id`, `WorkspaceConnectorCreateResponse.token_id`) **consciously frozen** into the 1.0 contract — opaque-ID replacement deferred to #1008 (post-1.0, breaking/major). #991 is now fully resolved.
> Changed by #1733: `price_monthly` dropped from `PlanTierInfo`, `WorkspacePlanInfo` and `AvailablePlanInfo` — the value was stale, and the external billing service is the source of truth for prices.
> Re-frozen after #1008: the sequential integer PKs that #991 froze are replaced by prefixed opaque public ids (`<prefix>_` + 22 base62 characters): `APIKeyResponse.id` → `akey_…`, `ShareKeyResponse.id` → `skey_…` (the `share_keys.py` models were missing from this enumeration and are added below), `ResourceTokenResponse.id` and `WorkspaceConnectorCreateResponse.token_id` → `rtok_…`; `ExternalKeyResponse.id` is dropped (external keys are addressed by `key_name`). The routes that address these resources take the public id as the path id; an integer path id is a 422 (hard cut, no dual-accept period). Outside this enumeration's scope (`models/schemas.py`): `WorkspaceInvitationResponse.id` / `PendingInvitationItem.id` → `winv_…`, `MemberAPIKeyResponse.id` and `RegenerateAPIKeyResponse.key_id` → `akey_…`.
> Re-frozen after #1813: the remaining integer user / OAuth-client PKs are dropped outright, since each resource already carries the string id clients address it by: `OAuth2ClientResponse.id` (and `OAuth2ClientWithSecretResponse`, which inherits it — including the DCR `/register` response) → use `client_id`. Outside this enumeration's scope (`models/schemas.py`): `UserProfileResponse.id` (`/users/profile`, which gains the string `user_id` it lacked) and `UserWithAdminFlag.id` (`/admin/system-admins`) → use `user_id`; `SystemAdminListResponse.initial_admin_id` is dropped (each entry's `is_initial_admin` marks the protected initial admin). #1882 closes the last gap: `UserStats.user` (`/admin/users/{user_id}/stats`) was an untyped `dict` that still carried the integer `id`; it is now the typed `UserStatsUser` (`user_id`, `email`, `name`, `role`) → use `user_id`.
> Changed by #1678: new `password.py` models (email + password recovery and settings); `PasswordLoginRequest.login_id` now also accepts a verified email address (field name unchanged); `/auth/me` gains `has_password` (defined in `models/schemas.py`, outside this enumeration's scope).
> Changed by #1868: `FailedMemoryInfo` gains the optional `embedding_attempted_at` (the time the embedding last failed); `updated_at` there is the last edit and is null for a never-edited memory. `failed_memories` is ordered latest failure first.
> Changed by #565: `FileObjectOut` gains the required `scan_status` (`unscanned` | `pending` | `clean` | `infected` | `error`, the file's malware-scan state), returned by the file list, the upload confirm and the dedup 409's `existing_file`. It is the only response change while `FILE_SCAN_ENABLED` is off; the download-url refusals it explains (409 `SCAN-001` / `SCAN-002`) are in `error-responses.md`. The field list below also gains `context_id`, which the model already had.
> Changed by #2918 (**experimental**, may change in a minor release): new `me_workspace_slots.py` models for `/api/v1/me/workspace-slots` (below; the routes 404 unless `WORKSPACE_SLOT_SUSPENSION=enforce`); `WorkspaceResponse` gains `slot_suspended` (filled by `GET /workspaces` on every row, false elsewhere and unless enforced); `/auth/me` gains `user.workspace_selection_required` and `/system/info` gains `features.workspace_slots` (plain dicts, outside this enumeration's scope). The refusals (`SLOT-001`..`SLOT-004`) are in `error-responses.md`.
> Changed by #2950: `/system/info` gains `kagura_public_return_url` (the deployment's `KAGURA_PUBLIC_RETURN_URL`, or `null`; a plain dict, outside this enumeration's scope). No model changes.
> Changed by #3038: `IndexerStatusResponse` gains the optional `pending_events` (the resource's events after the indexer's offset, `null` when unknown). The worker's run status (`GET /api/v1/sync/installations/{iid}/runs/{run}`, a plain dict, outside this enumeration's scope) gains `index_progress` (`{indexed, total}`). The member's run read (`GET /api/v1/workspaces/{wid}/sync-installations/{iid}/activity/runs/{run}`, `RunDetail` in `models/sync_activity_schemas.py`, outside this enumeration's scope) gains the same optional `index_progress` (`IndexProgress`); its `search.state` stays the signal that a run is done.
> Changed in v0.196.0: `RotateKmcKeyResponse.kmc_api_key` is `null` unless the caller owns the rotated key, and the new `kmc_api_key_returned` says which. Outside this enumeration's scope (`models/schemas.py`): `RegenerateAPIKeyResponse` and `RegenerateOAuthSecretResponse` gain `status` (`regenerated` | `revoked`), and `key` / `client_secret` are `null` when an owner or admin revoked another member's credential. `APIKeyResponse` (and `MemberAPIKeyResponse`, outside this enumeration's scope) gain `issued_by_other` (default `false`): the key was issued by an account other than its holder and never reaches the holder's private contexts.
> Changed by #3101: new `context_search_config.py` models (below) for `GET /api/v1/contexts/{context_id}/search-config/diagnosis`, what a context holds as counts: `SearchDiagnosisResponse`, `SearchDiagnosisOrigins`, `SearchDiagnosisTypeCount`, `SearchDiagnosisOtherTypes`, `SearchDiagnosisSample`.
> Changed by #3022: new `NeverDeliveredCountResponse` (`contexts.py`, below) for `GET /api/v1/contexts/{context_id}/never-delivered-count`, how many of the caller's memories in the context were never delivered. The memory list's `never_delivered` filter is a query parameter (no model change).
> Changed by #3019: `SleepReportSummary` gains the optional `budget_limited_phases` (`{phase: "skipped" | "cut"}`, derived from the stored phase results; `{}` for a report without such a phase), so the list and the detail (`SleepReportDetail` inherits it) carry it. The detail's `*_result` dicts (untyped pipeline internals) gain the per-phase keys `candidates_considered`, `no_action_reasons` and `budget_cut`, and `merge_retention_result` also holds the `forget_retention` and `measurement_retention` results.
> Changed by #3162: the pending-step body of `POST /api/v1/auth/login` (the one with `mfa_required: true`, returned only for an account with MFA) gains `mfa_methods` (`["totp"]` or `["totp", "passkey"]`) through the subclass `PasswordLoginStep(PasswordLoginResponse)`; a sign-in without a second step keeps the plain `PasswordLoginResponse` body byte for byte. New `passkeys.py` request models `MfaOptions` and `MfaPasskeyVerify` (`CredentialResponse` plus `mfa_session_token`) for `POST /api/v1/auth/passkeys/mfa/options` and `/mfa/verify`; their responses are plain dicts (WebAuthn request options, `{"redirect_url"}`), outside this enumeration's scope. Browser sessions also record their sign-in method server-side; no response carries it.
> Changed by #3162 (`REQUIRE_MFA_FOR_PASSWORD`): `LinkableIdentityItem` (`me_account.py`) gains `second_step_required: bool` (default false; true for a linkable account the setting holds at the set-up page). `/auth/me` gains `user.mfa_enrolment_required`, `user.mfa_enforced` and `user.mfa_password_removal_allowed`, and `/system/info` gains `features.require_mfa_for_password` (plain dicts, outside this enumeration's scope; all false while the setting is off). With the password-only pending step, `mfa_methods` can also be `["passkey"]` (an account in scope whose only second step is a passkey). The refusals (`AUTH-311`, `AUTH-313`) are in `error-responses.md`.
> Changed by #3162 (`PASSWORD_LOGIN_ENABLED`): `AuthConfigResponse.password_login_enabled` (`GET /api/v1/auth/config`) reports the setting instead of a constant `true`; `/system/info` gains `features.password_login` (a plain dict, outside this enumeration's scope; `true` by default). No model gains or loses a field. The refusal (`AUTH-312`) is in `error-responses.md`.
> Changed by #3243 (Turnstile): `AuthConfigResponse` (`GET /api/v1/auth/config`) gains `turnstile_site_key: str | None` (null while Turnstile is off: `TURNSTILE_ENABLED=false`, or `TURNSTILE_SITE_KEY` / `TURNSTILE_SECRET_KEY` unset, the default). The request models `PasswordLoginRequest`, `PasswordResetRequestBody` (`password.py`) and `EmailSignupRequestBody` (`email_signup.py`) gain the optional `turnstile_token` (documented as `str | None`; any JSON value is accepted and never a 422), ignored while Turnstile is off. No response body changes. The refusal (`AUTH-314`) is in `error-responses.md`.
> Changed by #3261: `PublicSearchRequest` gains the optional `filters` (`{field: str | [str, ...]}`, at most 4 fields, 1–16 values of 1–256 characters each), matching resource rows by fields the context's schema makes filterable; absent, `null` or `{}` is an unfiltered search. The response models are unchanged.
> Changed by #3378: `WorkspaceResponse` gains `kind` (`"standard"` | `"profile"`, default `"standard"`): `profile` for a workspace that belongs to a host profile (`HOST_PROFILES`). A profile is enabled only [outside production](../deployment.md#trying-a-host-profile-outside-production-issue-3421), so every other deployment has `standard` workspaces only; the profile id is not returned.

Notes:

- 36 of the 46 route files at the enumeration commit define models (37 of 47 counting the later `share_keys.py` that the Scope line adds); the following define none locally (they reuse models from other modules or return plain dicts; 10 at the enumeration commit, before `context_search_config.py` gained its models in #3101): `__init__.py`, `attachments.py`, `connectors_slack.py`, `invitations.py`, `member_credentials.py`, `resource_ingest.py`, `system_admins.py`, `users.py`, `well_known.py`.
- Three route-file classes subclass an in-scope model rather than `BaseModel` directly and are therefore outside the 212-class grep, but are part of the response surface and noted inline for completeness: `Bm25DriftDetail(Bm25DriftSummary)` (bm25_drift.py L64, adds `context_deleted`, `top_divergent_terms`) and `SleepReportDetail(SleepReportSummary)` (sleep_reports.py L66, adds `context_deleted`, `embedding_calls_made`, `error_message`, and five `*_result: dict` fields), and `ShareKeyCreateResponse(ShareKeyResponse)` (share_keys.py L119, adds the one-time plaintext `share_key`).
- Field convention: `field_name: type — required|optional (default ...)`. Required = no default in the model definition (Pydantic v2 semantics: `X | None` without a default is still required).
- Request models are included for completeness and marked `(request model)`; the freeze priority per #622 is the response surface.
- **⚠ Known gap (to close at rc1 — see `dx-lead-review.md` finding #5):** this enumeration covers only models *defined in* `backend/src/api/routes/`. Response models *defined in* `models/schemas.py` but *returned by* routes via `response_model=` are part of the frozen surface yet **not enumerated here** — notably the core memory API: `RememberResponse`, `RecallResponse`, `RecallConfidence` (incl. the `prominence` field added in #1052), and `ReferenceResponse`. The rc1 re-enumeration must include `models/schemas.py` response models (ideally via the snapshot guard in `dx-lead-review.md` finding #6).

## admin.py

### UserInfo (TZAwareBaseModel, L58)
> User information for admin view.
- `id: str` — required
- `email: str` — required
- `name: str` — required
- `picture: str | None` — optional
- `role: str` — required
- `created_at: datetime` — required
- `last_login: datetime | None` — optional
- `memory_count: int` — required
- `is_active: bool` — required
- `timezone: str` — optional (default `'UTC'`)
- `auth_provider: str | None` — optional
- `workspaces: list[UserWorkspaceInfo]` — optional (default `[]`; typed since #1754, same model as the detail endpoint)
- `owned_count: int` — optional (default `0`)
- `workspace_slot_bonus: int` — optional (default `0`)
- `base_cap: int` — optional (default `BASE_CAP`)
- `cap: int` — optional (default `BASE_CAP`)

### UserStatsUser (BaseModel, added in #1882)
> The account a `UserStats` response describes.
- `user_id: str` — required
- `email: str` — required
- `name: str | None` — required
- `role: str` — required
- ~~`id: int`~~ — ✅ **removed in #1882** (was the sequential integer DB PK, carried as a key of the untyped `user` dict; users are addressed by `user_id`).

### UserStats (BaseModel, L103)
> Detailed statistics for a specific user.
- `user: UserStatsUser` — required (typed since #1882; was `dict`)
- `memories: dict` — required
- `api_usage: dict` — required

### UserListResponse (BaseModel, L111)
> Response for user list.
- `users: list[UserInfo]` — required
- `total: int` — required

### RoleUpdateRequest (BaseModel, L118) (request model)
> Request to update user role.
- `role: str` — required

### AdminErasureRequestBody (BaseModel, L1079) (request model)
> Payload for POST /admin/users/{user_id}/erase.
- `reason_code: AdminErasureReasonCode` — required
- `reason_detail: str | None` — optional

### ContextRecoveryRequest (BaseModel, L1217) (request model)
> Request to recover a deleted context from Qdrant data.
- `context_id: str` — required
- `workspace_id: str | None` — optional
- `context_name: str | None` — optional
- `dry_run: bool` — optional (default `True`)

### ContextRecoveryResponse (BaseModel, L1226)
> Result of context recovery attempt.
- `context_id: str` — required
- `workspace_id: str` — required
- `qdrant_points_found: int` — required
- `memories_recovered: int` — required
- `memories_already_existed: int` — required
- `context_record_created: bool` — required
- `search_config_restored: bool` — required
- `dry_run: bool` — required
- `errors: list[str]` — required

## admin_neural.py

### RecalibrateResponse (BaseModel, L43)
> 202 response body for the admin recalibrate endpoint.
- `accepted: bool` — required
- `model_name: str` — required
- `dimensions: int` — required

## admin_plans.py

### WorkspacePlanInfo (BaseModel, L46)
> Workspace with plan information.
- `id: str` — required
- `name: str` — required
- `plan_name: str` — required
- `owner_user_id: str` — required
- `owner_name: str | None` — optional
- `owner_email: str | None` — optional
- `total_memories: int` — required
- `memory_limit: int` — required
- `mcp_calls_per_day: int` — required
- `mcp_calls_per_week: int` — required

### UpdatePlanRequest (BaseModel, L64) (request model)
> Request to update workspace plan tier.
- `plan_name: str` — required
- `reason: str | None` — optional

### QuotaBreakdown (BaseModel, L71)
> Quota values for a single tier (Issue #665).
- `memory_limit: int` — required
- `mcp_calls_per_day: int` — required
- `max_contexts: int` — required
- `max_members: int` — required
- `analysis_runs_per_day: int` — required
- `rest_calls_per_day: int` — optional (default `0`)
- `public_calls_per_day: int` — optional (default `0`)
- `storage_bytes_limit: int` — optional (default `0`)
- `sleep_enabled_contexts_limit: int` — optional (default `0`)
- `max_resource_tokens: int` — optional (default `0`)
- `max_connectors: int` — optional (default `0`)

### AddonValues (BaseModel, L97)
> Addon bonus values.
- `memory_bonus: int` — optional (default `0`)
- `mcp_quota_bonus: int` — optional (default `0`)
- `rest_quota_bonus: int` — optional (default `0`)
- `public_quota_bonus: int` — optional (default `0`)
- `member_bonus: int` — optional (default `0`)
- `context_bonus: int` — optional (default `0`)
- `analysis_bonus: int` — optional (default `0`)
- `storage_bonus_mb: int` — optional (default `0`)
- `sleep_contexts_bonus: int` — optional (default `0`)
- `connector_bonus: int` — optional (default `0`)

### UsageValues (BaseModel, L117)
> Current usage values.
- `memories: int` — required
- `contexts: int` — required
- `members: int` — required

### SpendCapValues (BaseModel, L125)
> BYOK embedding spend cap values (Issue #709).
- `tier_default_daily_usd: float | None` — optional
- `tier_default_monthly_usd: float | None` — optional
- `override_daily_usd: float | None` — optional
- `override_monthly_usd: float | None` — optional
- `effective_daily_usd: float | None` — optional
- `effective_monthly_usd: float | None` — optional
- `current_daily_usd: float` — optional (default `0.0`)
- `current_monthly_usd: float` — optional (default `0.0`)

### WorkspaceQuotaDetail (BaseModel, L144)
> Detailed quota breakdown for a workspace.
- `workspace_id: str` — required
- `workspace_name: str` — required
- `plan_name: str` — required
- `base: QuotaBreakdown` — required
- `addon: AddonValues` — required
- `effective: QuotaBreakdown` — required
- `usage: UsageValues` — required
- `spend_cap: SpendCapValues | None` — optional

### UpdateAddonRequest (BaseModel, L157) (request model)
> Request to update workspace addon bonuses (Issue #665).
- `addon_memory_bonus: int | None` — optional
- `addon_mcp_quota_bonus: int | None` — optional
- `addon_member_bonus: int | None` — optional
- `addon_context_bonus: int | None` — optional
- `addon_analysis_bonus: int | None` — optional
- `addon_rest_quota_bonus: int | None` — optional
- `addon_public_quota_bonus: int | None` — optional
- `addon_storage_bonus_mb: int | None` — optional
- `addon_sleep_contexts_bonus: int | None` — optional
- `addon_connector_bonus: int | None` — optional

### UpdateSpendCapRequest (BaseModel, L194) (request model)
> Request to update the per-workspace embedding spend cap (Issue #709).
- `embedding_daily_cap_usd: float | None` — optional
- `embedding_monthly_cap_usd: float | None` — optional

### PlanChangeAuditEntry (BaseModel, L212)
> Plan change audit log entry.
- `id: int` — required
- `workspace_id: str` — required
- `workspace_name: str` — required
- `old_plan: str | None` — required
- `new_plan: str` — required
- `changed_by: str` — required
- `changed_at: str` — required
- `reason: str | None` — required

### AddonCacheDriftEntry (BaseModel, L225)
> One drifted addon cache column for a workspace (Issue #799).
- `workspace_id: str` — required
- `workspace_name: str` — required
- `addon_type: str` — required
- `cache_column: str` — required
- `cache_value: int` — required
- `expected_value: int` — required

### PlanTierInfo (BaseModel, L242)
> Plan tier configuration served to the admin tiers comparison table.
- `name: str` — required
- `display_name: str` — required
- `max_contexts_per_workspace: int` — required
- `max_members_per_workspace: int` — required
- `max_resource_tokens: int` — required
- `memory_limit: int` — required
- `mcp_calls_per_day: int` — required
- `mcp_calls_per_week: int` — required
- `rest_calls_per_day: int` — required
- `rest_calls_per_week: int` — required
- `public_calls_per_day: int` — required
- `public_calls_per_week: int` — required
- `bound_public_calls_per_minute: int` — required
- `analysis_runs_per_day: int` — required
- `storage_limit_bytes: int` — required
- `sleep_enabled_contexts_limit: int` — required
- `embedding_daily_cap_usd: float | None` — optional
- `embedding_monthly_cap_usd: float | None` — optional
- `allows_shared_contexts: bool` — required
- `features: list[str]` — required

## admin_signup_gate.py

### SignupGateConfigResponse (BaseModel, L38)
> Config read-model.
- `enabled: bool` — required
- `mode: Literal['manual', 'github_sponsors', 'both']` — required
- `github_sponsors_grace_period_days: int` — required

### SignupGateConfigUpdate (BaseModel, L53) (request model)
- `enabled: bool` — required
- `mode: Literal['manual']` — required

### AllowlistEntryResponse (TZAwareBaseModel, L62)
> Allowlist entry read-model.
- `id: UUID` — required
- `provider: str` — required
- `subject_id: str` — required
- `subject_label: str` — required
- `github_user_id: str` — required
- `github_username: str` — required
- `source: str` — required
- `state: str` — required
- `added_by_user_id: str | None` — required
- `created_at: datetime` — required

### AllowlistAddRequest (BaseModel, L89) (request model)
> Allowlist add payload (provider-aware since #655).
- `provider: Literal['github', 'google']` — optional (default `'github'`)
- `github_username: str | None` — optional
- `email: str | None` — optional

## admin_sleep.py

### SleepRunRequest (BaseModel, L42) (request model)
> Body for POST /admin/sleep/run.
- `context_id: UUID | None` — optional

### SleepRunResponse (BaseModel, L53)
> 202 response for POST /admin/sleep/run.
- `report_ids: list[UUID]` — required

## agent_state.py

### AgentStateSetRequest (BaseModel, L50) (request model)
> Body for upserting an agent-state entry.
- `value: Any` — required
- `ttl_seconds: int | None` — optional

### AgentStateKeyResponse (BaseModel, L69)
> Envelope for a write that returns just the affected key (set / delete).
- `key: str` — required

### AgentStateValueResponse (BaseModel, L75)
> Envelope for a single-key read.
- `key: str` — required
- `value: Any` — required

### AgentStateListResponse (BaseModel, L82)
> Envelope for listing all live entries in a context.
- `states: dict[str, Any]` — required
- `count: int` — required

## analyses.py

### AnalysisPreviewRequest (BaseModel, L102) (request model)
> Pre-flight cost-estimate request body.
- `from_dt: str | None` — optional
- `to_dt: str | None` — optional
- `types: list[str] | None` — optional
- `tags: list[str] | None` — optional
- `min_importance: float | None` — optional
- `query: str | None` — optional
- `model_id: int | None` — optional

### AnalysisPreviewResponse (BaseModel, L149)
> Cost-estimate output (Stage [A] from preview.py).
- `memory_count: int` — required
- `cluster_count_estimate: int` — required
- `estimated_cost_cents: int | None` — required (#1570: `null` when no price is configured for the model — estimate unavailable, not zero; #1571: also `null` when the deployment disables cost display, `ENABLE_COST_DISPLAY=false`)
- `model_id: str` — required
- `breakdown: dict[str, int]` — required

### AnalysisStartResponse (TZAwareBaseModel, L163)
> 202 Accepted body.
- `run_id: UUID` — required
- `status: str` — required
- `started_at: datetime` — required

### AnalysisRow (TZAwareBaseModel, L180)
> One row in list / single-fetch responses.
- `run_id: UUID` — required
- `workspace_id: UUID` — required
- `context_id: UUID` — required
- `status: str` — required
- `triggered_by: str` — required
- `started_at: datetime` — required
- `finished_at: datetime | None` — required
- `input_count: int` — required
- `cost_estimated_cents: int | None` — required (`null` when the run is unpriced or the deployment disables cost display — #1571 `ENABLE_COST_DISPLAY=false`; the key is always present)
- `cost_actual_cents: int | None` — required (same `null` conditions as `cost_estimated_cents`; a `failed` or `cancelled` run carries the spend of the clusters labeled before it stopped — calls in flight at a cancel are not counted — and is `null` when no labeling call was billed, #2088)
- `error: str | None` — required
- `cancellation_reason: str | None` — required

### AnalysisListResponse (BaseModel, L209)
> Paginated list of runs.
- `items: list[AnalysisRow]` — required
- `next_cursor: str | None` — required

### ClusterRow (BaseModel, L216)
> One cluster within an analysis run.
- `cluster_index: int` — required
- `label: str` — required
- `description: str | None` — required
- `count: int` — required
- `centroid_2d: list[float]` — required
- `representative_memory_ids: list[UUID]` — required
- `property_stats: dict[str, Any]` — required
- `label_confidence: float` — required

### ClusterListResponse (BaseModel, L244)
> All clusters for a run, ordered by ``cluster_index``.
- `items: list[ClusterRow]` — required

### PositionRow (BaseModel, L250)
> One ``(memory_id, x, y, cluster_index)`` row for scatter rendering.
- `memory_id: UUID` — required
- `x: float` — required
- `y: float` — required
- `cluster_index: int` — required

### PositionListResponse (BaseModel, L259)
> All scatter positions for a run, ordered by ``cluster_index``.
- `items: list[PositionRow]` — required

### AnalysisCancelResponse (TZAwareBaseModel, L265)
> DELETE /{run_id} response — confirms the soft-cancel.
- `run_id: UUID` — required
- `status: str` — required
- `cancellation_reason: str | None` — required
- `finished_at: datetime | None` — required

## api_keys.py

### APIKeyCreate (BaseModel, L54) (request model)
> Request model for creating an API key.
- `name: str` — required
- `expires_days: int | None` — optional; omitted → server default (365 days, `API_KEY_DEFAULT_EXPIRES_DAYS`), `0` → never expires (explicit opt-in), `1–3650` → that many days (#1537)

### DailyStats (BaseModel, L68)
> Daily usage statistics.
- `date: str` — required
- `count: int` — required

### APIKeyStats (BaseModel, L75)
> API key usage statistics.
- `total_requests: int` — required
- `daily_stats: list[DailyStats]` — required
- `period_start: str` — required
- `period_end: str` — required

### APIKeyResponse (TZAwareBaseModel, L84)
> Response model for API key metadata.
- `id: str` — required ✅ **DONE (#1008):** public id `akey_` + 22 base62 characters (was the sequential integer DB PK, frozen by #991). The `/config/api-keys/{key_id}` routes take it as `key_id`; an integer is a 422.
- `key_prefix: str` — required
- `name: str` — required
- `user_id: str` — required
- `created_at: datetime` — required
- `last_used_at: datetime | None` — optional
- `revoked_at: datetime | None` — optional
- `expires_at: datetime | None` — optional
- `status: Literal['active', 'revoked', 'expired']` — required
- `issued_by_other: bool` — optional (default `false`; v0.196.0)

## auth.py

### LoginResponse (BaseModel, L92)
> OAuth2 login response.
- `authorization_url: str` — required
- `state: str` — required

### CallbackResponse (BaseModel, L99)
> OAuth2 callback response.
- `success: bool` — required
- `user_id: str` — required
- `email: str` — required
- `role: str` — required
- `message: str` — required

### ProviderInfo (BaseModel, L445)
> OAuth provider info.
- `name: str` — required

### ProvidersResponse (BaseModel, L451)
> Available OAuth providers.
- `providers: list[ProviderInfo]` — required

### PasswordLoginRequest (BaseModel, L1293) (request model)
> Password login request.
- `login_id: str` — required (a login ID, or a verified email address since #1678)
- `password: str` — required
- `turnstile_token: str | None` — optional (#3243; read only while Turnstile is on)

### PasswordLoginResponse (BaseModel, L1300)
> Password login response.
- `success: bool` — required
- `mfa_required: bool` — optional (default `False`)
- `mfa_session_token: str | None` — optional
- `redirect_url: str | None` — optional

`PasswordLoginStep(PasswordLoginResponse)` (#3162, the pending-step body only) adds:
- `mfa_methods: list[Literal["totp", "passkey"]]` — required

### MfaVerifyRequest (BaseModel, L1309) (request model)
> MFA verification request.
- `mfa_session_token: str` — required
- `totp_code: str` — required

### AuthConfigResponse (BaseModel, L1316)
> Auth configuration for frontend.
- `password_login_enabled: bool` — required
- `google_oauth_enabled: bool` — required
- `github_oauth_enabled: bool` — required
- `turnstile_site_key: str | None` — optional (#3243; null while Turnstile is off)

## bm25_drift.py

### Bm25DriftSummary (TZAwareBaseModel, L50)
> Drift log row, list-view shape (no top_divergent_terms).
- `id: int` — required
- `context_id: UUID` — required
- `context_name: str | None` — optional
- `measured_at: datetime` — required
- `psi: float | None` — required
- `psi_status: str` — required
- `m_memory_points: int` — required
- `r_resource_points: int` — required
- `num_terms: int` — required

### Bm25DriftListResponse (BaseModel, L71)
- `rows: list[Bm25DriftSummary]` — required
- `total: int` — required
- `limit: int` — required
- `offset: int` — required

### Bm25DriftDetailResponse (BaseModel, L78)
- `row: Bm25DriftDetail` — required (`Bm25DriftDetail(Bm25DriftSummary)` L64 adds `context_deleted: bool = False`, `top_divergent_terms: list[dict] | None`)

### Bm25DriftRunRequest (BaseModel, L82) (request model)
> Body for POST /admin/bm25-drift/run.
- `context_id: UUID | None` — optional

### Bm25DriftRunResponse (BaseModel, L94)
- `scheduled_context_count: int` — required

### Bm25DriftRevealRequest (BaseModel, L98) (request model)
> Body for POST /admin/bm25-drift/{row_id}/reveal-terms.
- `reason: str` — required (`Field(..., min_length=10)`, justification is audit-logged)

### ResolvedTermEntry (BaseModel, L108)
> Single entry from top_divergent_terms with resolved token.
- `index: int` — required
- `df_memory: float` — required
- `df_global: float` — required
- `idf_memory: float` — required
- `idf_global: float` — required
- `delta: float` — required
- `token: str | None` — optional (plaintext term — admin-gated reveal endpoint with audit logging, by design)

## config.py

### ConfigValue (BaseModel, L29)
> Single configuration value.
- `key: str` — required
- `value: Any` — required (#1580: always the **effective** value — `get_settings()` / the neural layer's env defaults — never a `config_overrides` row; credentials embedded in a URL value are masked)
- `category: str` — required (#1580: adds `hosted`, returned to system admins only)
- `description: str | None` — optional
- `is_sensitive: bool` — optional (default `False`)
- `read_only: bool` — optional (default `True`) (#1580, additive: every key is env-backed; `PUT /config/{key}` and `POST /config/batch` answer 409 `CFG-002`)

### ConfigListResponse (BaseModel, L41)
> Configuration list response.
- `configs: list[ConfigValue]` — required
- `total: int` — required

### ConfigUpdateRequest (BaseModel, L48) (request model)
> Update configuration value.
- `value: Any` — required

### ConfigBatchRequest (BaseModel, L54) (request model)
> Batch update configuration.
- `updates: dict[str, Any]` — required

### ConfigValidateRequest (BaseModel, L60) (request model)
> Validate configuration.
- `key: str` — required
- `value: Any` — required

### ConfigKeySchema (BaseModel, L67)
> Configuration key metadata schema.
- `key: str` — required
- `type: str` — required
- `category: str` — required
- `description: str` — required
- `default_value: Any` — required
- `enum_values: list[str] | None` — optional
- `enum_descriptions: dict[str, str] | None` — optional
- `min_value: float | None` — optional
- `max_value: float | None` — optional
- `is_sensitive: bool` — optional (default `False`)
- `requires_restart: bool` — optional (default `False`)
- `impact: str | None` — optional
- `examples: list[str] | None` — optional
- `recommended: str | None` — optional
- `documentation_url: str | None` — optional

## contexts.py

### ContextCreate (BaseModel, L108) (request model)
> Request model for creating a context.
- `name: str` — required
- `display_name: str | None` — optional
- `description: str | None` — optional
- `summary: str | None` — optional
- `usage_guide: str | None` — optional
- `embedding_model: str | None` — optional
- `is_private: bool` — optional (default `True`)

### ContextUpdate (BaseModel, L151) (request model)
> Request model for updating a context.
- `display_name: str | None` — optional
- `description: str | None` — optional
- `summary: str | None` — optional
- `usage_guide: str | None` — optional
- `is_private: bool | None` — optional
- `is_public: bool | None` — optional
- `resource_id: str | None` — optional
- `is_locked: bool | None` — optional
- `sleep_mode: SleepMode | None` — optional

### ContextResponse (TZAwareBaseModel, L198)
> Response model for context data.
- `id: UUID` — required
- `name: str` — required
- `display_name: str | None` — optional
- `description: str | None` — optional
- `summary: str | None` — optional
- `usage_guide: str | None` — optional
- `is_default: bool` — required
- `is_private: bool` — optional (default `True`)
- `is_public: bool` — optional (default `False`)
- `resource_id: str | None` — optional
- `is_locked: bool` — optional (default `False`)
- `sleep_mode: SleepMode` — optional (default `'skip'`)
- `created_by: str | None` — optional
- `created_by_name: str | None` — optional
- `created_at: datetime` — required
- `updated_at: datetime | None` — optional
- `use_rerank: bool | None` — optional
- `reranker_provider: str | None` — optional
- `embedding_model: str | None` — optional
- `embedding_dimensions: int | None` — optional
- `member_count: int | None` — optional
- `memory_count: int` — optional (default `0`)
- `last_activity_at: datetime | None` — optional
- `store_turns: bool` — optional (default `False`; [#3091](https://github.com/kagura-ai/memory-cloud/issues/3091): the context stores conversation turns)
- `external_reranker_provider: 'voyage' | 'cohere' | None` — optional ([#3393](https://github.com/kagura-ai/memory-cloud/issues/3393): `GET /contexts/{context_id}` only)

### ContextListResponse (BaseModel, L253)
> Response model for context list.
- `contexts: list[ContextResponse]` — required
- `total: int` — required

### ContextStatsResponse (BaseModel, L261)
> Response model for context statistics.
- `context_id: UUID` — required
- `context_name: str` — required
- `memory_count: int` — required
- `status: str` — required

### ContextTagsResponse (BaseModel, L273)
> Response model for ``GET /contexts/{context_id}/tags`` (Issue #614).
- `context_id: UUID` — required
- `context_name: str | None` — optional (default `None`; added in #1669)
- `tags: list[RelatedTagItem]` — required
- `total: int` — required

### ContextMemberResponse (BaseModel, L1107)
> Response model for context member.
- `user_id: str` — required
- `user_name: str | None` — optional
- `user_email: str | None` — optional
- `role: str` — required
- `added_at: str | None` — optional
- `is_workspace_admin: bool` — optional (default `False`)

### AddContextMemberRequest (BaseModel, L1131) (request model)
> Request model for adding context member.
- `user_id: str` — required
- `role: str` — required

### UpdateContextMemberRoleRequest (BaseModel, L1138) (request model)
> Request model for updating context member role.
- `role: str` — required

### MemoryStatItem (BaseModel, L1560)
> Per-memory usage statistics.
- `id: str` — required
- `summary: str` — required
- `type: str` — required
- `importance: float` — required
- `scope: str` — required
- `use_count: int` — required
- `access_count: int` — required
- `last_used_at: str | None` — required
- `embedding_status: str` — required
- `created_at: str` — required

### MemoryUsageStatsResponse (BaseModel, L1575)
> Response for per-memory stats endpoint.
- `memories: list[MemoryStatItem]` — required
- `total: int` — required
- `sort_by: str` — required
- `sort_order: str` — required

### DuplicateMemoryInfo (BaseModel, L1665)
> Memory info for duplicate pair display.
- `id: str` — required
- `summary: str` — required
- `type: str` — required
- `created_at: str` — required

### DuplicatePair (BaseModel, L1674)
> A pair of similar memories.
- `memory_a: DuplicateMemoryInfo` — required
- `memory_b: DuplicateMemoryInfo` — required
- `similarity: float` — required

### DuplicatesResponse (BaseModel, L1682)
> Response for duplicate detection endpoint.
- `pairs: list[DuplicatePair]` — required
- `total_pairs: int` — required
- `threshold: float` — required
- `memories_scanned: int` — required

### NeverDeliveredCountResponse (BaseModel, L2080)
> #3022: how many of the caller's memories in a context were never delivered.
- `count: int` — required (never-delivered memories of the caller in this context)
- `older_than_days: int` — required (the age threshold the count applied)
- `exempt_tags: list[str]` — required (tags that keep a memory out of the count, exact match, sorted)

## context_search_config.py

[#3101](https://github.com/kagura-ai/memory-cloud/issues/3101): `GET /api/v1/contexts/{context_id}/search-config/diagnosis`. The search-config routes themselves use `ContextSearchConfigResponse` from `models/schemas.py`.

### SearchDiagnosisResponse (TZAwareBaseModel)
> What a context holds, as counts, to help choose its search settings.
- `context_id: UUID` — required
- `memories: int` — required
- `origins: SearchDiagnosisOrigins` — required
- `types: list[SearchDiagnosisTypeCount]` — required (at most 10, count descending, then type)
- `other_types: SearchDiagnosisOtherTypes` — required
- `not_embedded: int` — required
- `text_sample: SearchDiagnosisSample` — required

### SearchDiagnosisOrigins (TZAwareBaseModel)
> Live memories of the context by where they came from.
- `remembered: int` — required
- `resource: int` — required
- `turn: int` — required

### SearchDiagnosisTypeCount (TZAwareBaseModel)
> One memory type and its live memories.
- `type: str` — required
- `count: int` — required

### SearchDiagnosisOtherTypes (TZAwareBaseModel)
> The types past the listed ones: how many, and their memories.
- `types: int` — required
- `count: int` — required

### SearchDiagnosisSample (TZAwareBaseModel)
> The text sample: the newest memories not from a connected source.
- `rows: int` — required
- `limit: int` — required (200)
- `content_chars: int` — required (500)
- `cjk: int` — required
- `code_like: int` — required


## context_store_turns.py

[#3091](https://github.com/kagura-ai/memory-cloud/issues/3091): `GET` / `PUT /api/v1/contexts/{context_id}/store-turns`. Both models are defined in `models/schemas.py`.

### StoreTurnsResponse (TZAwareBaseModel)
> A context's `store_turns` setting and what a caller can do with it.
- `enabled: bool` — required
- `send: bool` — required
- `reason: Literal['off', 'deployment', 'plan'] | None` — optional
- `type: str` — required (`conversation`)
- `retention_days: int` — required
- `turn_retention_days: int | None` — optional
- `retention_default_days: int` — required
- `tombstone_grace_days: int` — required
- `changed_at: datetime | None` — optional
- `changed_by: str | None` — optional
- `turn_count: int` — required
- `unjudged_count: int` — required
- `unjudged_hold_days: int` — required
- `can_change: bool` — required
- `disabled_reason: Literal['permission', 'deployment', 'not_private', 'share_key', 'plan', 'mark_off', 'web_session'] | None` — optional (`web_session`, #3104: only a web session turns it on)
- `can_turn_off: bool` — optional (default `false`, #3104)
- `notice: str` — required
- `notice_version: str` — required
- `also_changed: list[str]` — optional (default `[]`; set on the `PUT` reply)

### StoreTurnsUpdate (BaseModel) (request model)
> At least one of `enabled` / `turn_retention_days`; unknown fields are refused.
- `enabled: bool | None` — optional
- `ack: str | None` — optional (max 16 characters; the notice version, required to turn it on)
- `turn_retention_days: int | None` — optional (1..365; sent as `null` resets it to the default)


## cost_aggregation.py

(Admin-only routes — `require_admin` guard.)

### CostBreakdownByModelResponse (TZAwareBaseModel, L59)
> Per-model cost split inside a CostAggregationRowResponse.
- `model: str | None` — required
- `calls: int` — required
- `cost_usd: float | None` — required
- `cost_usd_byok: float | None` — required

### CostBreakdownBySourceResponse (TZAwareBaseModel, L76)
> Per-source cost split inside a CostAggregationRowResponse.
- `source: str` — required
- `calls: int` — required
- `cost_usd: float | None` — required
- `cost_usd_byok: float | None` — required

### CostAggregationRowResponse (TZAwareBaseModel, L89)
> One (period × workspace × user) row in the aggregation response.
- `period_start: date` — required
- `workspace_id: UUID | None` — required
- `user_id: str` — required
- `calls: int` — required
- `tokens_in: int` — required
- `tokens_out: int` — required
- `tokens_cached_in: int` — required
- `tokens_cache_write: int` — required
- `embedding_tokens: int` — required
- `cost_usd: float | None` — required
- `cost_usd_byok: float | None` — required
- `cost_breakdown_by_model: list[CostBreakdownByModelResponse]` — required
- `cost_breakdown_by_source: list[CostBreakdownBySourceResponse]` — required

### CostAggregationResponse (TZAwareBaseModel, L118)
> Wrapper around the row list — keeps room for a future cursor.
- `rows: list[CostAggregationRowResponse]` — required

## external_keys.py

### ExternalKeyCreate (BaseModel, L46) (request model)
> Create external API key request.
- `key_name: str` — required
- `provider: str` — required
- `value: str` — required
- `enabled: bool` — optional (default `True`)
- `acknowledged_notice_version: str | None` — optional (default `None`; #3393, additive: required to store or enable a `voyage` or `cohere` key, else 422 `BYOK-002`)

### ExternalKeyUpdate (BaseModel, L55) (request model)
> Update external API key request.
- `value: str` — required
- `acknowledged_notice_version: str | None` — optional (default `None`; #3393, additive: required to store or enable a `voyage` or `cohere` key, else 422 `BYOK-002`)

### ExternalKeyToggle (BaseModel, L61) (request model)
> Toggle enabled/disabled state (Issue #105).
- `enabled: bool` — required
- `acknowledged_notice_version: str | None` — optional (default `None`; #3393, additive: required to store or enable a `voyage` or `cohere` key, else 422 `BYOK-002`)

### ExternalKeyResponse (BaseModel, L92)
> External API key response (masked).
- ~~`id: int`~~ — ✅ **removed in #1008** (was the sequential integer DB PK; external keys are addressed by `key_name`).
- `key_name: str` — required
- `provider: str` — required
- `masked_value: str` — required
- `user_id: str` — required
- `enabled: bool` — required
- `is_protected: bool` — required (#1613, additive: `true` while the key can be neither deleted nor disabled — `OPENAI_API_KEY` while BYOK resolution is on and OpenAI embeddings are in use by the deployment or a live context of the workspace; always `false` with `ENABLE_BYOK=false`)
- `created_at: str` — required
- `updated_at: str` — required

### ExternalKeyListResponse (BaseModel, L80)
> External API keys list response.
- `keys: list[ExternalKeyResponse]` — required
- `total: int` — required
- `accepted_key_kinds: list["llm" | "embedding" | "reranker"]` — required (#3393, additive: the kinds of keys that can be stored now)
- `reranker_notices: dict[str, str]` — required (#3393, additive: provider → current notice version to send as `acknowledged_notice_version`)

## feedback.py

### FeedbackRequest (BaseModel, L35) (request model)
> Body for recording retrieval feedback.
- `memory_id: UUID` — required
- `helpful: bool` — required
- `query: str | None` — optional
- `note: str | None` — optional

### FeedbackResponse (BaseModel, L52)
- `feedback_id: UUID` — required
- `memory_id: UUID` — required
- `helpful: bool` — required

## files.py

### FileReserveRequest (BaseModel, L48) (request model)
> Body for ``POST /api/v1/files/reserve``.
- `workspace_id: UUID` — required
- `filename: str` — required
- `content_type: str` — required
- `size_bytes: int` — required
- `sha256: str` — required

### FileReserveResponse (TZAwareBaseModel, L67)
- `file_id: UUID` — required
- `upload_url: str` — required
- `expires_at: datetime` — required

### FileConfirmRequest (BaseModel, L73) (request model)
> Body for ``POST /api/v1/files/{file_id}/confirm``.
- `sha256: str` — required

### FileObjectOut (TZAwareBaseModel, L83)
> Subset of ``FileObject`` exposed to clients.
- `id: UUID` — required
- `workspace_id: UUID` — required
- `context_id: UUID | None` — optional
- `filename: str` — required
- `content_type: str` — required
- `size_bytes: int` — required
- `sha256: str` — required
- `status: str` — required
- `scan_status: str` — required (#565: `unscanned` uploaded while scanning was off, downloadable; `pending` being scanned, the download URL answers 409 `SCAN-001`; `clean`; `infected` or `error` blocked, 409 `SCAN-002`)
- `created_at: datetime` — required
- `uploaded_at: datetime | None` — optional

### FileDownloadUrlOut (TZAwareBaseModel, L103)
- `download_url: str` — required

## graph.py

### GraphStats (BaseModel, L33)
> Graph statistics response.
- `total_nodes: int` — required
- `total_edges: int` — required
- `avg_edge_weight: float` — required
- `max_edge_weight: float` — required
- `min_edge_weight: float` — required
- `density: float` — required
- `top_connections: list[dict]` — required
- `recent_edges: list[dict]` — required

### GraphStatsResponse (BaseModel, L46)
> Graph stats API response.
- `user_id: str` — required
- `stats: GraphStats` — required
- `last_updated: str` — required

### GraphNode (BaseModel, L54)
> Graph node for visualization.
- `id: str` — required
- `summary: str` — required
- `type: str` — required
- `importance: float` — required
- `degree: int` — required
- `created_at: str | None` — optional

### GraphEdge (BaseModel, L65)
> Graph edge for visualization.
- `source: str` — required
- `target: str` — required
- `weight: float` — required
- `type: str` — required
- `created_at: str | None` — optional
- `confidence: float | None` — optional

### GraphDataResponse (BaseModel, L83)
> Graph data for visualization.
- `nodes: list[GraphNode]` — required
- `edges: list[GraphEdge]` — required
- `stats: dict` — required

## mcp.py

### MCPToolInfo (BaseModel, L23)
> MCP Tool information.
- `name: str` — required
- `description: str` — required
- `input_schema: dict` — required

### MCPToolsResponse (BaseModel, L31)
> MCP tools list response.
- `tools: list[MCPToolInfo]` — required
- `total: int` — required

### MCPStatusResponse (BaseModel, L38)
> MCP server status response.
- `status: str` — required
- `active_sessions: int` — required
- `total_tools: int` — required
- `tools_available: list[str]` — required
- `last_activity: str | None` — required

## me_account.py

### ErasureRequestCreateResponse (TZAwareBaseModel, L57)
> Returned after creating a self-service erasure request.
- `request_id: UUID` — required
- `status: str` — required
- `requested_at: datetime` — required
- `confirm_token: str | None` — optional ⚠ erasure confirmation token returned in the API body for password-auth users (by design per docstring; verify in-band token delivery is acceptable vs out-of-band before freeze)

### ErasureConfirmRequest (BaseModel, L101) (request model)
> Payload for POST /me/account/erasure-confirm.
- `token: str` — required
- `password: str | None` — optional

### ErasureRequestStateResponse (TZAwareBaseModel, L111)
> Read-only view of an erasure request's lifecycle state.
- `request_id: UUID` — required
- `status: str` — required
- `is_self_service: bool` — required
- `requested_at: datetime` — required
- `confirmed_at: datetime | None` — optional
- `scheduled_for: datetime | None` — optional
- `started_at: datetime | None` — optional
- `completed_at: datetime | None` — optional
- `cancelled_at: datetime | None` — optional
- `failure_reason: str | None` — optional

### LinkProviderRequest (BaseModel, L253) (request model)
> Body for POST /me/account/link-provider.
- `provider: Literal['google', 'github']` — required

### LinkProviderResponse (BaseModel, L259)
> Frontend redirects ``window.location`` to ``authorization_url``.
- `authorization_url: str` — required
- `state: str` — required

### UnlinkProviderRequest (BaseModel, L270) (request model)
> Body for POST /me/account/unlink-provider.
- `provider: Literal['google', 'github']` — required

### UnlinkProviderResponse (BaseModel, L276)
> Returned by POST /me/account/unlink-provider on success.
- `status: str` — required

### LinkedProvider (BaseModel, L282)
> One linked OAuth identity, as surfaced to the profile UI.
- `provider: str` — required
- `linked_at: str | None` — optional
- `last_used_at: str | None` — optional

### ProvidersListResponse (BaseModel, L295)
> All OAuth providers currently linked to the session user.
- `providers: list[LinkedProvider]` — required

## me_oauth.py

### RefreshOAuthRequest (BaseModel, L169) (request model)
> Optional ``return_to`` lets the frontend control the post-callback redirect.
- `return_to: str | None` — optional

### RefreshOAuthResponse (BaseModel, L180)
> Frontend redirects ``window.location`` to ``authorization_url``.
- `authorization_url: str` — required
- `state: str` — required

## me_workspace_slots.py

> #2918, **experimental** (may change in a minor release). Routes under `/api/v1/me/workspace-slots`, browser session only; every route of the surface answers 404 `HTTP-404` "Not Found", before authentication, unless `WORKSPACE_SLOT_SUSPENSION=enforce` (a body that is not JSON gets the framework's 422 first). Request-shape errors (more than 500 ids, a malformed UUID, a missing `expected_version`, an unknown `scenario`) are 422 `VAL-001` with `details.errors`; ids that are not owned or are duplicated are 422 `VAL-001` with `details: {"field": "workspace_ids", "invalid_ids": [...]}` (one message whether or not an id exists). `PUT .../selection` also answers 409 `SLOT-003` (stale `expected_version`), 409 `SLOT-002` (paid subscriptions hold every slot) and 409 `RES-002` with `details.reason: "workspace_slots_busy"` while another change for the same owner is in progress (retry the same request). Every model inherits `TZAwareBaseModel` (datetimes end in `Z`). Workspace references in arrays are id strings in the planner's priority order.

| Route | Request | Response |
|---|---|---|
| `GET /api/v1/me/workspace-slots` | — | `WorkspaceSlotsResponse` |
| `POST /api/v1/me/workspace-slots/preview` | `SlotPreviewRequest` | `SlotPreviewResponse` |
| `PUT /api/v1/me/workspace-slots/selection` | `SlotSelectionRequest` | `WorkspaceSlotsResponse` (after applying) |
| `GET /api/v1/me/workspace-slots/workspaces/{workspace_id}/contexts` | — | `SlotContextsResponse` |

### SlotAllowanceResponse (TZAwareBaseModel)
> The owner's workspace cap (#1550), its parts and the next tier that adds slots.
- `cap: int` — required
- `base: int` — required
- `slot_bonus: int` — required
- `tier_grant: int` — required
- `tier: str` — required
- `next_tier: str | None` — required (null on the top tier)
- `cap_on_next_tier: int | None` — required (null when `next_tier` is null)

### SlotSelectionResponse (TZAwareBaseModel)
> The saved selection.
- `workspace_ids: list[UUID]` — required (saved order; live owned workspaces only)
- `saved_at: datetime | None` — required

### PaidPlansEndResponse (TZAwareBaseModel)
> What would be active if every paid subscription of the owner ended (contracted workspaces become Free, admin-granted plans stay; the saved selection applies).
- `cap: int` — required
- `active: list[UUID]` — required
- `suspended: list[UUID]` — required

### SlotWorkspaceResponse (TZAwareBaseModel)
> One live workspace the owner owns.
- `id: UUID` — required
- `name: str` — required
- `plan_name: str` — required
- `status: "active" | "slot_suspended"` — required
- `suspended_at: datetime | None` — required
- `under_billing_contract: bool` — required (a paid subscription runs, a scheduled cancellation included; never suspended)
- `is_current: bool` — required
- `created_at: datetime` — required

### WorkspaceSlotsResponse (TZAwareBaseModel)
> The owner's allowance, selection and owned workspaces. An owner of nothing gets `workspaces: []`.
- `allowance: SlotAllowanceResponse` — required
- `owned_count: int` — required
- `active_count: int` — required
- `active_slots: int` — required (`max(cap, contracted_count, active_count)`: "active `active_count` of `active_slots`")
- `contracted_count: int` — required
- `selection_required: bool` — required
- `selection: SlotSelectionResponse` — required
- `version: int` — required (sent back as `expected_version`; unchanged when a save repeats the stored list)
- `if_paid_plans_end: PaidPlansEndResponse | None` — required (null when no owned workspace is under a billing contract)
- `workspaces: list[SlotWorkspaceResponse]` — required (`created_at` ascending, then `id`)

### SlotChangesResponse (TZAwareBaseModel)
> Differences from the active set now.
- `suspend: list[UUID]` — required
- `resume: list[UUID]` — required

### SlotPreviewResponse (TZAwareBaseModel)
> The outcome of a selection; nothing is saved. `active` / `suspended` are the complete sets after applying.
- `scenario: "current" | "paid_plans_end"` — required
- `cap: int` — required
- `active_slots: int` — required
- `active: list[UUID]` — required
- `suspended: list[UUID]` — required
- `unmet: list[UUID]` — required (selected ids that stay suspended)
- `changes: SlotChangesResponse` — required

### SlotContextResponse (TZAwareBaseModel)
> One context the owner can export (the rule of `GET /contexts/{id}/export`).
- `id: UUID` — required
- `name: str` — required
- `display_name: str | None` — required (show it, or `name` when null)
- `is_private: bool` — required

### SlotContextsResponse (TZAwareBaseModel)
> The exportable contexts of one owned live workspace, active or suspended (deleted contexts and other creators' private contexts left out).
- `workspace_id: UUID` — required
- `contexts: list[SlotContextResponse]` — required (ordered by `name`, then `id`)

### SlotPreviewRequest (BaseModel) (request model)
- `workspace_ids: list[UUID]` — required (at most 500; duplicates and not-owned ids are a 422 `VAL-001` from the service)
- `scenario: "current" | "paid_plans_end"` — required

### SlotSelectionRequest (BaseModel) (request model)
- `workspace_ids: list[UUID]` — required (at most 500; ordered; an empty list means the default order, which clears `selection_required` now but not at a later drop)
- `expected_version: int` — required (`>= 0`)

## memory.py

### MemoryListItem (BaseModel, L443)
> Memory list item.
- `id: str` — required
- `summary: str` — required
- `type: str` — required
- `scope: str` — required
- `importance: float` — required
- `created_at: str` — required
- `updated_at: str` — required

### MemoryListResponse (BaseModel, L455)
> Memory list response.
- `memories: list[MemoryListItem]` — required
- `total: int` — required
- `has_more: bool` — required

## neural_config.py

### NeuralConfigItem (TZAwareBaseModel, L33)
> Neural config item response.
- `key: str` — required
- `value: str` — required
- `value_type: str` — required
- `category: str` — required
- `description: str | None` — required
- `min_value: float | None` — required
- `max_value: float | None` — required
- `updated_at: datetime` — required

### NeuralConfigListResponse (BaseModel, L46)
> List of neural config items.
- `configs: list[NeuralConfigItem]` — required
- `categories: list[str]` — required
- `total: int` — required

### NeuralConfigUpdateRequest (BaseModel, L54) (request model)
> Update neural config request.
- `value: str` — required

### NeuralConfigUpdateResponse (BaseModel, L60)
> Update neural config response.
- `key: str` — required
- `old_value: str` — required
- `new_value: str` — required
- `message: str` — required

### NeuralConfigResetResponse (BaseModel, L69)
> Reset neural config response.
- `message: str` — required
- `reset_count: int` — required

## oauth.py

### OAuth2ClientResponse (BaseModel, L107)
> OAuth2 Client response (without secret).
- ~~`id: int`~~ — ✅ **removed in #1813** (was the sequential integer DB PK; clients are addressed by `client_id`).
- `client_id: str` — required
- `client_name: str` — required
- `redirect_uris: list[str]` — required
- `grant_types: list[str]` — required
- `response_types: list[str]` — required
- `scope: str` — required
- `token_endpoint_auth_method: str` — required
- `owner_id: str | None` — required
- `provider: str` — required
- `created_at: str` — required
- `plaintext_secret: str | None` — optional ⚠ decrypted client secret in a response model whose docstring says "without secret" — gated by owner + visibility window in code, but verify gating and `response_model_exclude` coverage on every endpoint returning this model before freeze
- `is_visible: bool` — required
- `visibility_expires_at: str | None` — optional

### OAuth2ClientCreateRequest (BaseModel, L148) (request model)
> OAuth2 Client creation request.
- `client_name: str` — required
- `redirect_uris: list[str]` — required
- `provider: str` — optional (default `'custom'`)
- `grant_types: list[str]` — optional (default `['authorization_code', 'refresh_token']`)
- `response_types: list[str]` — optional (default `['code']`)
- `scope: str` — optional (default `DCR_DEFAULT_SCOPE`)
- `token_endpoint_auth_method: str` — optional (default `'client_secret_post'`)

### DynamicClientRegistrationRequest (BaseModel, L178) (request model)
> Dynamic Client Registration (DCR) request for MCP clients.
- `client_name: str` — optional (default `'MCP Client'`)
- `redirect_uris: list[str]` — required
- `grant_types: list[str]` — optional (default `['authorization_code', 'refresh_token']`)
- `response_types: list[str]` — optional (default `['code']`)
- `scope: str | None` — optional
- `token_endpoint_auth_method: str` — optional (default `'none'`)

### OAuth2ClientUpdateRequest (BaseModel, L204) (request model)
> OAuth2 Client update request.
- `client_name: str | None` — optional
- `redirect_uris: list[str] | None` — optional
- `scope: str | None` — optional
- `token_endpoint_auth_method: str | None` — optional

### OAuth2ProviderResponse (BaseModel, L223)
> OAuth2 Provider response.
- `name: str` — required
- `display_name: str` — required
- `client_id: str | None` — required
- `authorization_url: str` — required
- `token_url: str` — required
- `scopes: list[str]` — required
- `enabled: bool` — required
- `configured: bool` — required

### DeviceAuthorizationRequest (BaseModel, L241) (request model)
> Device Authorization Request (RFC 8628 Section 3.1).
- `client_id: str` — required
- `scope: str | None` — optional

### DeviceAuthorizationResponse (TZAwareBaseModel, L248)
> Device Authorization Response (RFC 8628 Section 3.2).
- `device_code: str` — required
- `user_code: str` — required
- `verification_uri: str` — required
- `verification_uri_complete: str` — required
- `expires_in: int` — required
- `interval: int` — required

### DeviceVerifyRequest (BaseModel, L259) (request model)
> Request to look up pending device authorization by user_code.
- `user_code: str` — required

### DeviceVerifyResponse (TZAwareBaseModel, L265)
> Pending device authorization info returned for the consent screen.
- `user_code: str` — required
- `client_name: str` — required
- `scope: str | None` — required
- `expires_at: str` — required
- `is_authorized: bool` — required
- `is_expired: bool` — required

### DeviceConfirmRequest (BaseModel, L276) (request model)
> User consent decision for a pending device authorization.
- `user_code: str` — required
- `approve: bool` — optional (default `True`)

### DeviceConfirmResponse (TZAwareBaseModel, L283)
> Result of user consent decision.
- `status: str` — required
- `user_code: str` — required

### DeviceUnauthAuditRequest (BaseModel, L290) (request model)
> Fire-and-forget audit payload for unauthenticated /device hits (Issue #779).
- `user_code_prefix: str` — optional (default `''`)

## password.py

### PasswordResetRequestBody (BaseModel) (request model)
> Body for POST /auth/password/reset-request.
- `email: str` — required
- `turnstile_token: str | None` — optional (#3243; read only while Turnstile is on)

### PasswordEmailAcceptedResponse (BaseModel)
> Identical for every reset request, whether or not an email was sent.
- `status: Literal["accepted"]` — optional (default `'accepted'`)
- `message: str` — optional (default: a fixed sentence)

### PasswordSetupRequestedResponse (BaseModel)
> Returned once the set-up link was emailed to the signed-in user.
- `status: Literal["sent"]` — optional (default `'sent'`)

### PasswordLinkBody (BaseModel) (request model)
> Body for POST /auth/password/reset and /auth/password/setup.
- `token: str` — required
- `new_password: str` — required

### PasswordChangeBody (BaseModel) (request model)
> Body for POST /me/password/change.
- `current_password: str` — required
- `new_password: str` — required

### PasswordRemoveBody (BaseModel) (request model)
> Body for DELETE /me/password.
- `current_password: str` — required

## public_search.py

### PublicSearchRequest (BaseModel, L39) (request model)
> Public search request.
- `query: str` — required
- `limit: int` — optional (default `10`)
- `use_rerank: bool` — optional (default `False`)
- `search_mode: str` — optional (default `'hybrid'`)
- `filters: dict[str, str | list[str]] | None` — optional (default `None`, #3261)

### PublicSearchResult (BaseModel, L52)
> Single search result with schema-aware formatting.
- `memory_id: str` — required
- `content: str` — required
- `score: float` — required
- `metadata: PublicSearchResultMetadata` — required
- `highlighted: dict | None` — optional

### PublicSearchResultMetadata (BaseModel)
> The public fields of one published document (closed: no other keys).
- `doc_id: str | None` — optional
- `resource_id: str | None` — optional
- `version: int | None` — optional
- `updated_at: str | None` — optional
- `type: str | None` — optional
- `tags: list[str]` — optional (default `[]`)
- `facets: dict` — optional (default `{}`): public fields only, under the resource's latest schema
- `sortable: dict` — optional (default `{}`): public fields only, under the resource's latest schema
- `metadata: dict` — optional (default `{}`): public fields only, under the resource's latest schema

### PublicSearchResponse (BaseModel, L62)
> Public search response.
- `status: str` — optional (default `'success'`)
- `query: str` — required
- `results: list[PublicSearchResult]` — required
- `count: int` — required
- `context_id: str` — required
- `resource_id: str | None` — optional
- `schema_version: int | None` — optional

## resource_indexer.py

### IndexerStateMetrics (BaseModel, L50)
> Per-run indexer metrics, flattened from the JSONB column.
- `applied_upserts: int` — optional (default `0`)
- `applied_deletes: int` — optional (default `0`)
- `errors: int` — optional (default `0`)
- `failed_events: int` — optional (default `0`)
- `skipped_reason: IndexerSkippedReason | None` — optional

### IndexerState (BaseModel, L65)
> Indexer state snapshot for one resource/context.
- `job_status: IndexerJobStatus` — required
- `last_run_at: str | None` — optional
- `next_run_at: str | None` — optional
- `active_version: int` — required
- `last_offset: int` — required
- `lag_seconds: float | None` — optional
- `metrics: IndexerStateMetrics` — required

### ResourceEventItem (BaseModel, L100)
> Single row in the recent ingest events list.
- `id: int` — required
- `op: Literal['upsert', 'delete']` — required
- `doc_id: str` — required
- `version: int | None` — optional
- `created_at: str | None` — optional

### IndexerStatusResponse (BaseModel, L116)
> Response body for ``GET /api/v1/resources/{resource_id}/indexer-status``.
- `resource_id: str` — required
- `state: IndexerState | None` — optional
- `recent_events: list[ResourceEventItem]` — optional (default `list()`)
- `pending_events: int | None` — optional

## resource_schema.py

### FieldDefinition (BaseModel, L35)
> Field metadata definition.
- `name: str` — required
- `type: str` — required
- `description: str` — required
- `classification: str` — optional (default `'public'`)
- `index_hint: str` — optional (default `''`)
- `unit: str | None` — optional
- `enum_values: list[str] | None` — optional
- `example: str | None` — optional
- `required: bool` — optional (default `False`)

### SchemaCreateRequest (BaseModel, L63) (request model)
> Request to create a new resource schema.
- `resource_id: str` — required
- `field_definitions: list[FieldDefinition]` — required

### SchemaResponse (BaseModel, L72)
> Response with resource schema.
- `resource_id: str` — required
- `schema_version: int` — required
- `field_definitions: list[FieldDefinition]` — required
- `created_at: str` — required

### ResourceImpactResponse (BaseModel, L81)
> Response with resource change impact information.
- `resource_id: str` — required
- `token_count: int` — required
- `memory_count: int` — required
- `current_schema_version: int | None` — optional

## resource_tokens.py

### ResourceTokenCreate (BaseModel, L54) (request model)
> Request model for creating a resource token.
- `resource_id: str` — required
- `description: str | None` — optional
- `quota_events_per_hour: int` — optional (default `1000`)

### ResourceTokenUpdate (BaseModel, L66) (request model)
> Request model for updating a resource token.
- `description: str | None` — optional
- `quota_events_per_hour: int | None` — optional

### ResourceTokenResponse (TZAwareBaseModel, L75)
> Response model for resource token metadata (no plaintext).
- `id: str` — required ✅ **DONE (#1008):** public id `rtok_` + 22 base62 characters (was the sequential integer DB PK, frozen by #991). `PATCH`/`DELETE /resource-tokens/{token_id}` take it; an integer is a 422.
- `resource_id: str` — required
- `description: str | None` — optional
- `quota_events_per_hour: int` — required
- `created_by: str | None` — optional
- `created_at: datetime` — required
- `last_used_at: datetime | None` — optional
- `is_active: bool` — required
- `status: Literal['active', 'revoked']` — required

### PaginatedResourceTokensResponse (BaseModel, L91)
> Paginated response for resource tokens.
- `tokens: list[ResourceTokenResponse]` — required
- `total: int` — required
- `limit: int` — required
- `offset: int` — required

## resources.py

### ResourceListItem (BaseModel, L44)
> Single resource entry in the workspace resource list.
- `resource_id: str` — required
- `context_id: str` — required
- `context_name: str` — required
- `context_display_name: str | None` — optional
- `token_count: int` — required
- `memory_count: int` — required
- `current_schema_version: int | None` — optional
- `created_at: str` — required
- `updated_at: str` — required

### ResourceListResponse (BaseModel, L66)
> Workspace resource list response.
- `resources: list[ResourceListItem]` — required
- `total: int` — required

### ResourceEventRecord (BaseModel, L260)
> A single ingest event row for the Resource Detail Data tab.
- `id: str` — required
- `op: str` — required
- `doc_id: str` — required
- `version: int | None` — optional
- `idempotency_key: str | None` — optional
- `importance: float` — required
- `created_at: str` — required
- `payload: dict | None` — optional ⚠ raw ingest payload returned verbatim (size-capped only) — confirm raw-vs-derived boundary / classification redaction (#968) applies before 1.0
- `event_metadata: dict | None` — optional ⚠ raw producer-supplied metadata, same raw-data-boundary concern as payload
- `payload_bytes: int` — required
- `payload_truncated: bool` — required

### ResourceEventsResponse (BaseModel, L297)
> Cursor-paginated resource events response.
- `events: list[ResourceEventRecord]` — required
- `next_cursor: str | None` — optional

## share_keys.py

### ShareKeyCreate (BaseModel, L82) (request model)
> Request to mint a share key bound to one owned context.
- `name: str` — required
- `context_id: UUID` — required
- `ttl_days: int | None` — optional

### ShareKeyResponse (TZAwareBaseModel, L97)
> Share-key metadata (never includes the secret).
- `id: str` — required ✅ **DONE (#1008):** public id `skey_` + 22 base62 characters (was the sequential integer DB PK, which this enumeration had missed). `POST /config/share-keys/{key_id}/revoke` takes it; an integer is a 422.
- `key_prefix: str` — required
- `name: str` — required
- `user_id: str` — required
- `context_id: UUID` — required
- `scope: str` — required
- `created_at: datetime` — required
- `last_used_at: datetime | None` — optional
- `revoked_at: datetime | None` — optional
- `expires_at: datetime` — required
- `status: Literal['active', 'revoked', 'expired']` — required

### ShareKeyCreateResponse (ShareKeyResponse, L119)
> Mint response — includes the plaintext key ONCE.
- `share_key: str` — required ⚠ plaintext share key (shown-once by design)

### SharedSessionState (TZAwareBaseModel, L285)
> One agent session-state entry, projected for read-only observation (#1064).
- `key: str` — required
- `status: str | None` — optional
- `awaiting_approval: bool` — required
- `updated_at: datetime` — required
- `value: Any` — required

### SharedSessionsResponse (TZAwareBaseModel, L306)
> The bound context's live agent session-state, for a status board (#1064).
- `sessions: list[SharedSessionState]` — required
- `count: int` — required
- `as_of: datetime` — required

## sleep_reports.py

### SleepReportSummary (TZAwareBaseModel, L46)
> Sleep report summary for list view.
- `id: UUID` — required
- `user_id: str` — required
- `workspace_id: UUID | None` — required
- `context_id: UUID | None` — required
- `context_name: str | None` — optional
- `status: str` — required
- `source: str` — required (`sleep` or `analysis`; the list endpoints filter on it with `source=sleep|analysis|all`, #2219)
- `started_at: datetime` — required
- `completed_at: datetime | None` — required
- `memories_processed: int` — required
- `edges_created: int` — required
- `memories_merged: int` — required
- `memories_promoted: int` — required
- `memories_flagged: int` — required
- `llm_calls_made: int` — required
- `llm_tokens_used: int` — required
- `budget_limited_phases: dict[str, Literal["skipped", "cut"]]` — optional, default `{}` (#3019: the phases the run's budget skipped or cut, derived from the stored phase results)

### SleepActionItem (TZAwareBaseModel, L79)
> Sleep action audit log entry.
- `id: int` — required
- `phase: str` — required
- `action_type: str` — required
- `memory_id: UUID | None` — required
- `target_id: UUID | None` — required
- `details: dict[str, Any] | None` — required
- `created_at: datetime` — required

### SleepReportListResponse (BaseModel, L91)
> List of sleep reports with pagination.
- `reports: list[SleepReportSummary]` — required
- `total: int` — required
- `limit: int` — required
- `offset: int` — required

### SleepReportDetailResponse (BaseModel, L100)
> Sleep report detail with all actions.
- `report: SleepReportDetail` — required (`SleepReportDetail(SleepReportSummary)` L66 adds `context_deleted`, `embedding_calls_made`, `error_message`, `edge_discovery_result`, `dedup_result`, `importance_result`, `consolidation_result`, `reindex_result` — five untyped `dict | None` pipeline internals)
- `actions: list[SleepActionItem]` — required
- `action_count: int` — required

## system.py

### ServiceStatus (BaseModel, L20)
> Individual service status.
- `status: str` — required
- `version: str | None` — optional
- `details: dict | None` — optional

### TelemetryResponse (BaseModel, L28)
> System telemetry response (endpoint is gated by APIKeyOrSessionUser, i.e. any authenticated user).
- `services: dict[str, ServiceStatus]` — required
- `embedding_config: dict | None` — optional ✅ **internal `ollama_base_url` dropped in #991** (it exposed an internal infrastructure URL to any authenticated caller and had no consumer). The remaining `{provider, model, dimensions}` are low-sensitivity capability info already surfaced in the admin environment page; the endpoint stays `APIKeyOrSessionUser` (non-admin consumers depend on it). The payload is built by `_embedding_config_payload()` and pinned by `tests/api/test_system_telemetry.py`. The same internal URL was also removed from the `services.ollama` health-check `details` (kept `status` + `models`; the frontend never read `details.url`), so the telemetry response no longer surfaces it anywhere. ⚠ **RENAMED (#1160): the live health-check key `services.ollama` → `services.self_hosted`** (the self-hosted provider slot is now backend-neutral: Ollama, vLLM). Renaming a response key is breaking; shipped as a pre-1.0 exemption. The `#991 ollama_base_url` note above is retained as history.
- `memory_stats: dict` — required
- `neural_memory: dict` — required
- `uptime_seconds: int` — required
- `version: str` — required

### EmbeddingModelInfo (BaseModel, L358)
> Individual embedding model info.
- `name: str` — required
- `dimensions: int` — required
- `provider: str` — required
- `available: bool` — required

### EmbeddingModelsResponse (BaseModel, L367)
> Response for available embedding models.
- `models: list[EmbeddingModelInfo]` — required
- `default_model: str` — required

## usage.py

### PlanLimits (BaseModel, L29)
> Plan limits and quotas.
- `plan_name: str` — required
- `memory_limit: int` — required
- `daily_total_limit: int` — required
- `weekly_total_limit: int` — required
- `mcp_calls_per_day: int` — optional (default `0`)
- `mcp_calls_per_week: int` — optional (default `0`)
- `rest_calls_per_day: int` — optional (default `0`)
- `rest_calls_per_week: int` — optional (default `0`)
- `public_calls_per_day: int` — optional (default `0`)
- `public_calls_per_week: int` — optional (default `0`)

### AnalysisUsage (BaseModel, L59)
> Memory Analysis daily quota usage (Issue #496).
- `used_today: int` — optional (default `0`)
- `limit_today: int` — optional (default `0`)
- `addon_bonus: int` — optional (default `0`)
- `remaining_today: int` — optional (default `0`)
- `resets_at: str` — required

### SleepContextsUsage (BaseModel, L81)
> Sleep-enabled contexts quota usage (Issue #560).
- `used: int` — optional (default `0`)
- `limit: int` — optional (default `0`)
- `addon_bonus: int` — optional (default `0`)
- `remaining: int` — optional (default `0`)

### WorkspacesUsage (BaseModel, L102)
> Owned-workspace cap usage (Issue #661).
- `used: int` — optional (default `0`)
- `limit: int` — optional (default `0`)
- `remaining: int` — optional (default `0`)

### CurrentUsage (BaseModel, L126)
> Current usage statistics.
- `memory_count: int` — required
- `api_calls_today: int` — required
- `api_calls_this_week: int` — required
- `mcp_calls_today: int` — optional (default `0`)
- `mcp_calls_this_week: int` — optional (default `0`)
- `rest_calls_today: int` — optional (default `0`)
- `rest_calls_this_week: int` — optional (default `0`)
- `public_calls_today: int` — optional (default `0`)
- `public_calls_this_week: int` — optional (default `0`)
- `analysis: AnalysisUsage | None` — optional
- `sleep_contexts: SleepContextsUsage | None` — optional
- `workspaces: WorkspacesUsage` — required

### UsageStatus (BaseModel, L163)
> Usage status with percentage.
- `current: int | float` — required
- `limit: int | float` — required
- `percentage: float` — required
- `is_warning: bool` — required
- `is_critical: bool` — required
- `is_exceeded: bool` — required

### UsageCurrentResponse (BaseModel, L174)
> Current usage vs limits response.
- `plan: PlanLimits` — required
- `usage: CurrentUsage` — required
- `memory_usage: UsageStatus` — required
- `daily_api_usage: UsageStatus` — required
- `weekly_api_usage: UsageStatus` — required

### DailyUsage (BaseModel, L184)
> Daily usage statistics.
- `date: str` — required
- `count: int` — required

### UsageHistoryResponse (BaseModel, L191)
> Historical usage data.
- `daily_stats: list[DailyUsage]` — required
- `total_requests: int` — required
- `period_start: str` — required
- `period_end: str` — required

### EndpointUsage (BaseModel, L200)
> Usage by endpoint.
- `endpoint: str` — required
- `count: int` — required
- `percentage: float` — required

### UsageBreakdownResponse (BaseModel, L208)
> Usage breakdown by endpoint.
- `by_endpoint: list[EndpointUsage]` — required
- `total_requests: int` — required
- `period_days: int` — required

## workers.py

### WorkerConnectorConfig (TZAwareBaseModel, L60)
> Per-connector config handed to the ai-worker. Contains secrets. (Endpoint is gated by `verify_worker_token` — internal worker surface, not for the public 1.0 freeze.)
- `connector_id: UUID` — required
- `workspace_id: UUID` — required
- `context_id: UUID` — required
- `platform: str` — required
- `locale: str | None` — optional
- `slack: dict[str, Any]` — required ⚠ contains plaintext Slack connector secrets per docstring — keep this model out of the public OpenAPI/1.0 surface
- `kmc: dict[str, Any]` — required ⚠ contains plaintext KMC write key — same internal-surface concern
- `resource: dict[str, Any] | None` — optional
- `llm: dict[str, Any] | None` — optional
- `pii_guardrail_config: dict[str, Any] | None` — optional
- `channel_routes: list[WorkerChannelRouteToContext | WorkerChannelRouteSkip] | None` — present only when the request declares `capabilities=channel_routes` (#1759): `{channel_id, action: "route", context_id}` or `{channel_id, action: "skip"}`, the EFFECTIVE destinations (a deleted destination is vended as `skip`). Omitted from the body otherwise.
- `unrouted_private_channels: "default" | "skip" | None` — same condition (#1759). Contract: [`docs/connector-ingest-contract.md`](../connector-ingest-contract.md#worker-config-vend-per-channel-destinations-1759).

## workspace.py

### PrivateContextAggregation (BaseModel, L50)
> Aggregated statistics for inaccessible private contexts.
- `context_count: int` — required
- `memory_count: int` — required

### ContextStats (BaseModel, L60)
> Statistics for a single context.
- `context_id: str` — required
- `context_name: str` — required
- `created_by: str | None` — required
- `created_by_name: str | None` — required
- `memory_count: int` — required
- `is_private: bool` — optional (default `False`)

### WorkspaceStatsResponse (BaseModel, L74)
> Aggregated statistics across all user's contexts.
- `total_memories: int` — required
- `context_count: int` — required
- `contexts: list[ContextStats]` — required
- `private_aggregation: PrivateContextAggregation | None` — optional
- `plan_name: str` — required

### MemberUsageEntry (BaseModel, L575)
> Usage stats for a single workspace member.
- `user_id: str` — required
- `name: str | None` — required
- `email: str | None` — required
- `memory_count: int` — required
- `api_calls_today: int` — required
- `api_calls_week: int` — required

### MemberUsageResponse (BaseModel, L586)
> Per-member usage breakdown for workspace.
- `members: list[MemberUsageEntry]` — required
- `total_members: int` — required

### FailedMemoryInfo (BaseModel, L681)
> Info about a failed embedding memory.
- `id: str` — required
- `summary: str` — required
- `embedding_error: str | None` — required
- `created_at: str` — required
- `updated_at: str | None` — required
- `embedding_attempted_at: str | None` — optional (default `None`)

### EmbeddingStatusResponse (BaseModel, L691)
> Embedding queue status response.
- `total: int` — required
- `by_status: dict[str, int]` — required
- `failed_memories: list[FailedMemoryInfo]` — required

## workspace_connectors.py

### WorkspaceConnectorCreateRequest (BaseModel, L26) (request model)
> Request body for provisioning an ai-worker connector.
- `connector_type: Literal['slack', 'discord', 'teams']` — required
- `resource_id: str` — required
- `display_name: str | None` — optional
- `oauth_tokens: dict[str, Any] | None` — optional
- `pii_guardrail_config: dict[str, Any] | None` — optional
- `litellm_virtual_key_id: str | None` — optional
- `virtual_key_valid_until: datetime | None` — optional
- `quota_events_per_hour: int` — optional (default `1000`)
- `context_id: UUID | None` — optional
- `auto_create_context_name: str | None` — optional
- `llm_config: dict[str, Any] | None` — optional
- `channel_ids: list[Any] | None` — optional
- `locale: str | None` — optional
- `external_team_id: str | None` — optional
- `slack_install_handle: str | None` — optional

### WorkspaceConnectorCreateResponse (BaseModel, L67)
> Connector setup response. The token + KMC key are shown exactly once.
- `connector_id: UUID` — required
- `connector_type: str` — required
- `resource_id: str` — required
- ~~`resource_pk: UUID`~~ — ✅ **removed in #991** (was the internal `resources.id` DB PK, redundant with the public `resource_id` slug above).
- `context_id: UUID | None` — optional
- `token_id: str` — required ✅ **DONE (#1008):** the token's public id `rtok_…` (was `ResourceToken.id`, the integer DB PK frozen by #991).
- `token: str` — required ⚠ plaintext connector token (shown-once by design — verify never logged/cached downstream)
- `kmc_api_key: str | None` — optional ⚠ plaintext KMC write key (shown-once by design)
- `quota_events_per_hour: int` — required
- `idempotency_key_prefix: str` — required

### WorkspaceConnectorSummary (TZAwareBaseModel, L84)
> One connector row for the workspace list view.
- `connector_id: UUID` — required
- `connector_type: str` — required
- `resource_id: str` — required ✅ **public slug exposed in #991** (replaced the internal `resource_pk` DB key, resolved via a `Resource` JOIN in `ConnectorProvisioningService.list_connectors`).
- `context_id: UUID | None` — optional
- `config_version: int` — required
- `created_at: datetime` — required
- `created_by: str | None` — optional
- `channel_routes: list[ConnectorChannelRoute]` — optional (default `[]`, #1759)
- `unrouted_private_channels: "default" | "skip"` — optional (default `"default"`, #1759)
- `pii_guardrail_config: dict[str, Any] | None` — optional (#2971): the stored PII masking config; null when nothing is stored (a connector created before PII masking existed)

### ConnectorChannelRoute (BaseModel) (#1759)
> One stored channel destination as the admin reads it. Shared by the connector list and the settings PATCH response.
- `channel_id: str` — required
- `action: "route" | "skip"` — required (an unknown stored action reads as `skip`)
- `context_id: UUID | None` — optional (null for `skip`, a hard-deleted destination, or a context outside the workspace)
- `context_name: str | None` — optional (set only while the destination is live)
- `context_is_private: bool | None` — optional (same)
- `status: "ok" | "destination_missing"` — required (`destination_missing`: the channel is not ingested until an admin picks a new destination)

### WorkspaceConnectorSettingsUpdateRequest (BaseModel) (request model)
> PATCH body (`PATCH /workspace-connectors/{connector_id}`). Absent fields are untouched.
- `pii_guardrail_config: dict[str, Any]` — optional (#2971): validated as on create and replaces the stored config; null is a 422 (turn masking off with `enabled: false`)

### WorkspaceConnectorSettingsUpdateResponse (BaseModel)
> Post-update connector settings (`PATCH /workspace-connectors/{connector_id}`). The LLM bundle is never echoed.
- `connector_id: UUID`, `channel_ids`, `litellm_virtual_key_id`, `llm_config_present: bool`, `locale`, `config_version: int`, `context_id` — as before
- `channel_routes: list[ConnectorChannelRoute]` — optional (default `[]`, #1759)
- `unrouted_private_channels: "default" | "skip"` — optional (default `"default"`, #1759)

### RotateKmcKeyResponse (TZAwareBaseModel, L96)
> Response after rotating a connector's KMC write key. Shown exactly once, and only to the key's owner.
- `connector_id: UUID` — required
- `kmc_api_key: str | None` — required ⚠ plaintext KMC write key; `null` when the key belongs to another member (the connector's worker receives it with its configuration)
- `kmc_api_key_returned: bool` — required; `false` when `kmc_api_key` was withheld
- `kmc_api_key_expires_at: datetime` — required
- `config_version: int` — required

## workspace_plan.py

### WorkspacePlanInfo (BaseModel, L45)
> Workspace plan information with usage stats. (Collision resolved in #991 — the `admin_plans.py` copy was renamed `AdminWorkspacePlanInfo`; this `workspace_plan.py` model keeps the canonical name.)
- `workspace_id: str` — required
- `workspace_name: str` — required
- `current_plan: str` — required
- `plan_display_name: str` — required
- `usage: dict` — required
- `quotas: dict` — required (since [#3091](https://github.com/kagura-ai/memory-cloud/issues/3091) also `turn_memory_limit`, `turns_per_day`)
- `can_upgrade: bool` — required
- `can_downgrade: bool` — required
- `turn_memory_count: int` — optional (default `0`; #3091: live stored conversation turns, not in `usage.memories`)
- `store_turns_available: bool` — optional (default `False`; #3091: whether the deployment stores conversation turns)

### AvailablePlanInfo (BaseModel, L59)
> Available plan tier information.
- `name: str` — required
- `display_name: str` — required
- `quotas: dict` — required
- `features: list[str]` — required

### UpdatePlanRequest (BaseModel, L69) (request model)
> Request to update workspace plan. (Collision resolved in #991 — the `admin_plans.py` copy was renamed `AdminUpdatePlanRequest`; this `workspace_plan.py` model keeps the canonical name.)
- `plan_name: str` — required
- `reason: str | None` — optional

## workspaces.py

### WorkspaceCreate (BaseModel, L38) (request model)
> Request model for creating workspace.
- `name: str` — required
- `openai_api_key: str | None` — optional
- `description: str | None` — optional
- `default_context_name: str | None` — optional
- `default_context_summary: str | None` — optional
- `default_context_usage_guide: str | None` — optional
- `default_context_embedding_model: str | None` — optional

### WorkspaceUpdate (BaseModel, L58) (request model)
> Request model for updating workspace.
- `name: str | None` — optional
- `description: str | None` — optional

### WorkspaceResponse (BaseModel, L68)
> Response model for workspace.
- `id: UUID` — required
- `name: str` — required
- `description: str | None` — required
- `owner_user_id: str` — required
- `plan_name: str` — required
- `member_count: int` — required
- `context_count: int` — required
- `created_at: str` — required
- `current_user_role: str | None` — optional
- `analyses_enabled: bool` — optional (default `False`)
- `slot_suspended: bool` — optional (default `False`). #2918: the workspace is suspended because its owner owns more workspaces than their allowance. Set by `GET /workspaces` on every row (members' rows too); false on the other routes and always false unless `WORKSPACE_SLOT_SUSPENSION=enforce`.
- `kind: "standard" | "profile"` — optional (default `"standard"`). #3378: see the note above.

### CredentialsStatusInfo (BaseModel, L89)
> Credentials status information for member.
- `api_key_count: int` — optional (default `0`)
- `api_key_visible: bool` — optional (default `False`)
- `claude_app_visible: bool | None` — optional
- `chatgpt_app_visible: bool | None` — optional
- `custom_app_count: int` — optional (default `0`)

### ContextStatsItem (TZAwareBaseModel, L99)
> Context usage statistics item.
- `context_id: str` — required
- `context_name: str` — required
- `memory_count: int` — required
- `last_activity: datetime | None` — required
- `member_count: int` — required
- `api_calls_week: int` — optional (default `0`)
- `active_users_week: int` — optional (default `0`)
- `avg_response_time_ms: float` — optional (default `0.0`)

### WorkspaceTotals (BaseModel, L115)
> Workspace-wide totals.
- `memory_count: int` — required
- `active_users_week: int` — optional (default `0`; distinct users over the same 7-day context-scoped rows as `ContextStatsItem.active_users_week`, not their sum, #2744)

### ContextStatsResponse (BaseModel, L124)
> Response model for context statistics. (Collision resolved in #991 — this `workspaces.py` model was renamed `WorkspaceContextStatsResponse`; the differently-shaped `contexts.py` model keeps the canonical name.)
- `contexts: list[ContextStatsItem]` — required
- `total_contexts: int` — required
- `workspace_totals: WorkspaceTotals` — required

### DailyUsageItem (BaseModel, L135)
> Daily usage statistics item.
- `date: str` — required
- `api_calls: int` — required
- `unique_users: int` — required

### UserActivityItem (TZAwareBaseModel, L146)
> User activity statistics item.
- `user_id: str` — required
- `user_name: str | None` — required
- `user_email: str | None` — required
- `api_calls: int` — required
- `last_activity: datetime | None` — required

### ContextUsageTimelineResponse (BaseModel, L159)
> Response model for context usage timeline.
- `context_id: str` — required
- `context_name: str` — required
- `daily_usage: list[DailyUsageItem]` — required
- `total_calls: int` — required

### ContextUserActivityResponse (BaseModel, L171)
> Response model for context user activity.
- `context_id: str` — required
- `context_name: str` — required
- `users: list[UserActivityItem]` — required
- `total_users: int` — required

### DailyMemoryCount (BaseModel, L183)
> Daily memory count item for timeline.
- `date: str` — required
- `count: int` — required

### MemoryTimelineResponse (BaseModel, L193)
> Response model for workspace memory timeline.
- `workspace_id: str` — required
- `workspace_name: str` — required
- `daily_counts: list[DailyMemoryCount]` — required
- `memories_created_in_period: int` — required
- `period_start: str` — required
- `period_end: str` — required

### TimelineItem (BaseModel, L207)
> Timeline data point.
- `date: str` — required
- `count: int` — required

### SearchTimelineItem (BaseModel, L217)
> Search timeline data point with anonymous/authenticated split.
- `date: str` — required
- `total: int` — required
- `anonymous: int` — required
- `authenticated: int` — required

### ResourceIngestStats (BaseModel, L229)
> Resource Ingest API statistics.
- `total_events: int` — required
- `last_n_days: int` — required
- `avg_per_day: float` — required
- `active_tokens: int` — required
- `timeline: list[TimelineItem]` — required

### PublicSearchStats (BaseModel, L242)
> Public Search API statistics.
- `total_searches: int` — required
- `last_n_days: int` — required
- `anonymous: int` — required
- `authenticated: int` — required
- `timeline: list[SearchTimelineItem]` — required

### PublicAPIStatsResponse (BaseModel, L255)
> Response model for public API statistics.
- `resource_ingest: ResourceIngestStats` — required
- `public_search: PublicSearchStats` — required

### WorkspaceMemberResponse (BaseModel, L265)
> Response model for workspace member.
- `user_id: str` — required
- `user_name: str | None` — optional
- `user_email: str | None` — optional
- `role: str` — required
- `joined_at: str | None` — required
- `credentials_status: CredentialsStatusInfo | None` — optional
- `last_login_at: str | None` — optional
- `allowed_context_ids: list[str] | None` — optional

### AddMemberRequest (BaseModel, L286) (request model)
> Request model for adding member.
- `user_id: str` — required
- `role: str` — required

### UpdateMemberRoleRequest (BaseModel, L293) (request model)
> Request model for updating member role.
- `role: str` — required

### UpdateMemberContextAccessRequest (BaseModel, L299) (request model)
> Request model for updating member's context access.
- `allowed_context_ids: list[UUID] | None` — optional (#1693: was `list[str]`; an entry that is not a UUID is a 422 `VAL-001` instead of a 500. `POST /workspaces/{id}/invitations` — `WorkspaceInvitationCreate` in `models/schemas.py` — types its `allowed_context_ids` the same way.)

## Follow-up candidates

Issue #622 allows at most 2 follow-up sub-issues; candidates below are grouped into two proposed bundles.

### Bundle A — Internal-data and secret exposure hygiene (proposed sub-issue 1)

| Candidate | Priority | Action |
|---|---|---|
| `WorkspaceConnectorCreateResponse.resource_pk` (workspace_connectors.py) | ✅ DONE (#991) | Dropped — redundant with the public `resource_id` slug already on the response |
| `WorkspaceConnectorSummary.resource_pk` (workspace_connectors.py) | ✅ DONE (#991) | Replaced `resource_pk: UUID` with the public `resource_id: str` slug, resolved via a single `Resource` JOIN in `ConnectorProvisioningService.list_connectors` (no N+1). Frontend type synced. |
| `TelemetryResponse.embedding_config` (system.py) | ✅ DONE (#991); key renamed (#1160) | Dropped the internal `ollama_base_url` field (internal infra URL, zero consumers). Kept `{provider, model, dimensions}` (low-sensitivity capability info consumed by the admin environment page). Endpoint stays `APIKeyOrSessionUser` — gating it would break the non-admin telemetry consumers. The same URL was also removed from the `services.ollama` health-check `details` so it is not surfaced anywhere in the response; payload pinned by `tests/api/test_system_telemetry.py`. ⚠ **#1160** renamed the live health-check key `services.ollama` → `services.self_hosted` (backend-neutral self-hosted slot; breaking, pre-1.0 exemption). |
| `ResourceEventRecord.payload` / `event_metadata` (resources.py) | P1 | Confirm raw-vs-derived boundary (#968) / classification redaction applies to the Resource Detail Data tab before freeze |
| `OAuth2ClientResponse.plaintext_secret` (oauth.py) | P1 | Verify owner+visibility gating and `response_model_exclude` coverage on every endpoint returning this model; fix the misleading "without secret" docstring |
| `WorkerConnectorConfig` (workers.py) | P1 | Explicitly exclude the `/workers` surface (plaintext Slack/KMC secrets) from the public 1.0 OpenAPI/freeze scope |
| `ErasureRequestCreateResponse.confirm_token` (me_account.py) | P2 | Decide whether in-band token delivery for password-auth users is acceptable at 1.0, or move out-of-band |
| `WorkspaceConnectorCreateResponse.token` / `kmc_api_key`, `RotateKmcKeyResponse.kmc_api_key` | P2 | Shown-once by design; audit that they are never logged/cached downstream and document the contract |

### Bundle B — Identifier and shape freeze hygiene (proposed sub-issue 2)

| Candidate | Priority | Action |
|---|---|---|
| `APIKeyResponse.id`, `ShareKeyResponse.id`, `ExternalKeyResponse.id`, `ResourceTokenResponse.id`, `WorkspaceConnectorCreateResponse.token_id` (were `int`) | ✅ DONE (#1008) | #991 first froze them into the 1.0 contract; #1008 replaced them before the freeze with prefixed opaque public ids (`akey_`, `skey_`, `rtok_`; 22 base62 characters) stored in a unique `public_id` column (migration `e91_1008_public_ids`, backfilled). `ExternalKeyResponse.id` was dropped (addressed by `key_name`). Path ids on `/config/api-keys/{key_id}`, `/config/share-keys/{key_id}/revoke`, `/resource-tokens/{token_id}`, `/workspaces/{workspace_id}/invitations/{invitation_id}` and `/workspaces/{workspace_id}/members/{user_id}/credentials/api-keys/{key_id}` are the public ids; an integer is a 422 (hard cut). The integer PK stays internal for joins. |
| `OAuth2ClientResponse.id` (oauth.py), `UserProfileResponse.id`, `UserWithAdminFlag.id`, `SystemAdminListResponse.initial_admin_id` (models/schemas.py), `UserStats.user["id"]` (admin.py) (were `int`) | ✅ DONE (#1813, #1882) | Dropped: OAuth clients are addressed by `client_id`, users by `user_id` (added to `UserProfileResponse`, which had no string id), and the initial admin is the entry with `is_initial_admin`. No route takes these integer ids. |
| Untyped `dict` fields on freezable responses: `GraphStats.top_connections`/`recent_edges`, `GraphDataResponse.stats`, `UserStats.memories`/`api_usage` (`user` typed in #1882), `WorkspacePlanInfo.usage`/`quotas` (workspace_plan.py), `AvailablePlanInfo.quotas`, `TelemetryResponse.memory_stats`/`neural_memory`, `SleepReportDetail.*_result` | P2 | Type them with explicit models, or mark them explicitly non-frozen in the 1.0 contract |
| Duplicate class names across route files | ✅ DONE (#991) | Renamed the `admin_plans.py` / `workspaces.py` copies → `AdminWorkspacePlanInfo`, `AdminUpdatePlanRequest`, `WorkspaceContextStatsResponse`; `workspace_plan.py` / `contexts.py` keep the canonical names. Also removed the dead `APIKeyCreate`/`APIKeyResponse`/`APIKeyCreateResponse` duplicates from `models/schemas.py` (zero callers; live versions are in `api_keys.py`). OpenAPI now emits distinct component names per endpoint; field JSON unchanged. |
