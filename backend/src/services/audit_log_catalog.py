"""What the admin read of ``audit_logs`` answers, per action (#2835, #3163).

Every action a writer stores is listed here with its category, the
``user_metadata`` keys the read answers and whether its value columns hold
plain values. ``tests/api/test_audit_log_writers.py`` walks ``backend/src``
for every ``AuditLog(...)`` and fails when a written action is neither listed
here nor in ``EXCLUDED_ACTIONS``, so a new action cannot be written and left
unreadable. Adding to any table here is a reviewed change:

- A metadata key is listed only when its writers store an id, an enum value,
  a count, a boolean or a time there: never memory content, query text, a
  secret, an e-mail address, a person's name, a user-entered label or a value
  a client sends unchecked. The exceptions are ``promoted_by``,
  ``demoted_by`` and ``initiated_by_email``: they hold the acting admin's
  address (the row's ``user_email`` on promote / demote rows, a force
  transfer's initiator), which account erasure rewrites to its pseudonym
  (#3168, ``erasure_details.AUDIT_ADDRESS_METADATA_KEYS``). A key that holds
  an address is answered only if it is listed there.
- ``plain_values`` is set only for writers that store a role, a number or a
  state in ``old_value_hash`` / ``new_value_hash``. A writer that stores a
  keyed hash there (an address, a provider, an identity) never gets it.

This module imports no writer: the constants of the actions added by #3163
live here, and their writers import them.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal, get_args

from models.sync_activity import SyncActivityAction

AuditCategory = Literal[
    "admin",
    "signup",
    "account",
    "account_security",
    "workspace",
    "workspace_membership",
    "credentials",
    "agent_registry",
    "public_mcp",
    "sync",
    "feedback",
    "export",
    "audit_read",
    "sign_in",
]
AUDIT_CATEGORIES: tuple[str, ...] = get_args(AuditCategory)

# --- actions added by #3163 -----------------------------------------------------------

# A personal API key created or rotated by its owner (the key's id and
# prefix, never its name or secret). The two values are the security
# notices' event names.
API_KEY_CREATED_ACTION = "api_key_created"
API_KEY_REGENERATED_ACTION = "api_key_regenerated"
# A system admin deleted an account (``DELETE /admin/users/{id}``).
USER_DELETED_ACTION = "user_deleted"
# A system admin changed the sign-up gate.
SIGNUP_GATE_CONFIG_UPDATED_ACTION = "signup_gate.config_updated"
SIGNUP_ALLOWLIST_ADDED_ACTION = "signup_gate.allowlist_added"
SIGNUP_ALLOWLIST_REMOVED_ACTION = "signup_gate.allowlist_removed"
# A system admin created, changed or deleted an entry of the dynamic client
# registration allowlist (#3298).
REGISTRATION_CLIENT_CREATED_ACTION = "oauth_registration_client.created"
REGISTRATION_CLIENT_UPDATED_ACTION = "oauth_registration_client.updated"
REGISTRATION_CLIENT_DELETED_ACTION = "oauth_registration_client.deleted"
# A completed ``GET /contexts/{id}/export``.
CONTEXT_EXPORTED_ACTION = "context_exported"
# An accepted workspace invitation (the invitee is the actor).
INVITATION_ACCEPTED_ACTION = "workspace_invitation_accepted"
# Each read of ``GET /admin/audit-logs``: the filters, never the rows.
AUDIT_LOG_READ_ACTION = "audit_log_read"
# Each read of the access-event readers (#3165): ``GET /admin/access-events``
# and ``GET /workspaces/{id}/access-events``. The filters, never the rows.
ACCESS_EVENTS_READ_ACTION = "access_events_read"
# Each export of an audit trail that disclosed rows (#3166, the
# ``audit_export`` CLI): the window and filters, never the rows.
AUDIT_EXPORT_READ_ACTION = "audit_export_read"

# --- actions added by #3164 (``services.sign_in_records``) ----------------------------

# One sign-in that opened a session (or, device flow, approved a device).
SIGN_IN_SUCCEEDED_ACTION = "sign_in_succeeded"
# Failed attempts of one account (or keyed identifier) in one window, with a count.
SIGN_IN_FAILED_ACTION = "sign_in_failed"
# The failed attempt that spent a sign-in budget.
SIGN_IN_LOCKED_ACTION = "sign_in_locked"
# A token issued by the OAuth token endpoint (authorization code, refresh, device code).
OAUTH_TOKEN_ISSUED_ACTION = "oauth_token_issued"  # noqa: S105 - an action name
# Rejected API keys or Bearer tokens in one window (``AUDIT_REJECTED_CREDENTIALS``).
CREDENTIAL_REJECTED_ACTION = "credential_rejected"


@dataclass(frozen=True)
class AuditActionSpec:
    """How the read answers one action."""

    category: AuditCategory
    metadata_keys: frozenset[str] = frozenset()
    plain_values: bool = False


def _spec(category: AuditCategory, *keys: str, plain_values: bool = False) -> AuditActionSpec:
    return AuditActionSpec(category, frozenset(keys), plain_values)


# The ids the two Sleep writers store; neither stores a value column.
_SLEEP_RUN_KEYS = ("target_user_id", "workspace_id", "context_id", "report_id")
# The rows of ``auth.programmatic_workspace_auth.audit_workspace_action``.
# ``target`` is the member's id (or the invitation's public id); ``key_prefix``
# is the acting API key's prefix (absent for a browser session).
_WORKSPACE_ACTION_KEYS = ("workspace_id", "target", "via", "key_prefix")
# The rows of ``services.audit_rows.add_personal_key_row``.
_PERSONAL_KEY_KEYS = ("workspace_id", "agent_id", "minted_key_prefix", "via", "expires_at")
# ``agents.py`` ``_actor`` and the MCP registry tools: the credential type and
# the acting key's prefix, then the ids of the change. Never ``agent_name``,
# ``changes`` (free text of the agent) or ``on_behalf_of`` (the member's raw
# account id: not needed to read the change).
_AGENT_KEYS = ("workspace_id", "via", "key_prefix")
_BINDING_KEYS = (*_AGENT_KEYS, "context_id", "binding_id")
# ``sync_audit.add_audit``: the scalars ``sync_audit.event_view`` answers.
_SYNC_KEYS = (
    "schema",
    "correlation_id",
    "actor_kind",
    "client_id",
    "issuer",
    "mode",
    "management_epoch",
    "stop_watermark",
    "drain_generation",
    "reason",
    "installation_id",
    "resource_pk",
    "context_id",
    "endpoint_id",
    "workspace_id",
    "service_id",
    "authorization_id",
    "feed_id",
    "run_id",
    "operation_id",
    "manual_request_id",
    "key_id",
    "generation",
)
# ``public_mcp_domains._audit``: the command's client and installation
# (``InstallationDomainGuard.audit_fields``) and the transition. Never
# ``hostname_sha256`` (an unkeyed digest of the host name).
_PUBLIC_MCP_DOMAIN_KEYS = (
    "client_id",
    "installation_id",
    "workspace_id",
    "endpoint_id",
    "from_state",
    "to_state",
    "reason",
)
_PUBLIC_MCP_DOMAIN_ACTIONS = (
    "public_mcp_domain.attached",
    "public_mcp_domain.verified",
    "public_mcp_domain.suspended",
    "public_mcp_domain.reinstated",
    "public_mcp_domain.detached",
    "public_mcp_domain.released",
)
_CAPACITY_KEYS = ("locked_since", "over_memories", "over_bytes")
_TURN_KEYS = (
    "via",
    "notice_version",
    "retention_days",
    "unjudged_hold_days",
    "lane_turned_on",
)
_REPROCESS_KEYS = (
    "request_id",
    "details_restored",
    "details_restored_unavailable",
    "details_stripped",
    "scrub_marked",
    "details_embedding_requeued",
    "details_keys_reverted",
    "details_keys_ambiguous",
    "details_keys_ambiguous_reverted",
    "request_repaired",
    "request_note_pseudonymized",
    "payloads_resynced",
    "audit_logs_pseudonymized",
    "audit_mentions_pseudonymized",
    "audit_metadata_cleared",
    "audit_mentions_kept",
    "audit_addresses_not_recovered",
    "force_transfer_requests_pseudonymized",
    "erasure_request_initiators_pseudonymized",
    "earlier_erasure_requests_pseudonymized",
    "tool",
)
# Account-security rows store request metadata (IP address, user agent) and,
# for the provider and identity actions, a keyed hash in ``new_value_hash``:
# no metadata key and no value column is answered.
_ACCOUNT_SECURITY_ACTIONS = (
    "password_set",
    "password_changed",
    "password_removed",
    "password_reset",
    "password_reset_requested",
    "password_setup_requested",
    "passkey_added",
    "passkey_removed",
    "mfa_enabled",
    "mfa_disabled",
    "recovery_codes_replaced",
    "recovery_code_used",
    # #3162: a password sign-in held until a second step is set up.
    "mfa_enrolment_required",
    "oauth_provider_linked",
    "oauth_provider_auto_linked",
    "oauth_provider_link_confirmed",
    "oauth_provider_link_failed",
    "oauth_provider_unlinked",
    # ``identity_hmac`` (a keyed hash of the identity) is not answered.
    "oauth_provider_link_confirmation_sent",
    "oauth_provider_link_confirmation_declined",
    "identity_linked",
    "identity_unlinked",
)

AUDIT_ACTIONS: dict[str, AuditActionSpec] = {
    # --- admin: a system admin, an operator or an operator CLI -----------------------
    "system_role_update": _spec(
        "admin", "actor_user_id", "target_user_id", "old_role", "new_role", plain_values=True
    ),
    "system_admin_promote": _spec("admin", "promoted_by", "is_initial_admin", plain_values=True),
    "system_admin_demote": _spec("admin", "demoted_by", "was_initial_admin", plain_values=True),
    # The old and the new role. ``assigned_by`` holds the assigning admin's
    # address (``RoleManager.assign_role``, the row's ``user_email``, which
    # erasure rewrites since #3168); not answered: the read answers the
    # same value as ``user_email``.
    "role_assign": _spec("admin", plain_values=True),
    "workspace_slot_bonus_update": _spec(
        "admin",
        "actor_user_id",
        "target_user_id",
        "before_value",
        "after_value",
        "delta",
        "reason",
        plain_values=True,
    ),
    "referral_grant_revoke": _spec(
        "admin",
        "actor_user_id",
        "referrer_user_id",
        "referred_user_id",
        "referrer_bonus_memories",
        "referred_bonus_memories",
        "reason",
        plain_values=True,
    ),
    "workspace_ownership_force_transfer": _spec(
        "admin",
        "break_glass",
        "reason",
        "previous_owner_id",
        "new_owner_id",
        "ownership_epoch",
        "target_was_member",
        "self_transfer",
        "dual_control",
        "force_transfer_request_id",
        "initiated_by_user_id",
        "initiated_by_email",
        "approved_by_user_id",
    ),
    "context_restore": _spec(
        "admin",
        "workspace_id",
        "name",
        "renamed_from",
        "deleted_at",
        "deleted_by",
        "memories_restored",
        "memories_left_deleted",
        "files_restored",
        "file_bytes_restored",
    ),
    "bm25_drift_reveal_terms": _spec(
        "admin", "outcome", "context_id", "reason", "num_terms_resolved", "num_terms_total"
    ),
    "mcp_notice.created": _spec("admin", "text_chars", "starts_at", "expires_at", "plans"),
    "mcp_notice.withdrawn": _spec("admin", "text_chars"),
    # ``name`` is the entry's name: a client product an admin or operator
    # named for the whole deployment (as ``context_restore`` answers its
    # context's name), never a person's. ``redirect_uris``: the whole
    # list, as stored after a create or change and before a delete, so the
    # history of what was allowed outlives the entry.
    REGISTRATION_CLIENT_CREATED_ACTION: _spec("admin", "name", "enabled", "redirect_uris"),
    REGISTRATION_CLIENT_UPDATED_ACTION: _spec(
        "admin", "name", "enabled", "redirect_uris", "changed_fields"
    ),
    REGISTRATION_CLIENT_DELETED_ACTION: _spec("admin", "name", "enabled", "redirect_uris"),
    # ``phases`` (#3245): the requested phase names in run order, only on a
    # run that named them; not on the undo, which shares the id keys.
    "sleep_run_trigger": _spec("admin", *_SLEEP_RUN_KEYS, "phases"),
    "sleep_merge_undo": _spec(
        "admin", *_SLEEP_RUN_KEYS, "action_id", "restored_memory_id", "winner_id"
    ),
    # ``from_user_id`` / ``to_user_id`` are raw account ids the erasure does
    # not rewrite; the context is in ``resource``.
    "context_creator_transferred": _spec(
        "admin",
        "workspace_id",
        "memories",
        "edges",
        "edges_dropped",
        "edges_replaced",
        "turns_deleted",
        "sweep",
    ),
    USER_DELETED_ACTION: _spec(
        "admin",
        "target_user_id",
        "memories",
        "api_keys",
        "share_keys",
        "contexts",
        "agent_api_keys",
        "bound_api_keys",
        "connector_api_keys_reowned",
        "agents_reowned",
        "agents_suspended",
        "workspaces_transferred",
        "workspaces_purged",
    ),
    # --- signup ----------------------------------------------------------------------
    "signup_blocked": _spec("signup", "provider"),
    "signup_admitted": _spec("signup", "provider", "admission", "invitations", "invitation_count"),
    "beta_invite.redeemed": _spec("signup", "provider", "inviter_user_id", "allowlist_entry_id"),
    "beta_invite.created": _spec("signup", "expires_at"),
    "beta_invite.revoked": _spec("signup"),
    # ``new_value_hash`` is a keyed hash of the address.
    "user.signed_up": _spec("signup", "method", "admission", "role"),
    SIGNUP_GATE_CONFIG_UPDATED_ACTION: _spec(
        "signup", "enabled", "mode", "previous_enabled", "previous_mode"
    ),
    # The entry's id and provider; never its subject, label or address.
    SIGNUP_ALLOWLIST_ADDED_ACTION: _spec("signup", "allowlist_entry_id", "provider", "pending"),
    SIGNUP_ALLOWLIST_REMOVED_ACTION: _spec("signup", "allowlist_entry_id", "provider"),
    # --- account ---------------------------------------------------------------------
    "account_erasure": _spec(
        "account", "request_id", "is_self_service", "initiated_by", "reason_code"
    ),
    "account_erasure_reprocess": _spec("account", *_REPROCESS_KEYS),
    "terms.accepted": _spec("account", "version"),
    # --- account_security ------------------------------------------------------------
    **{action: _spec("account_security") for action in _ACCOUNT_SECURITY_ACTIONS},
    # Both value columns are keyed hashes of the addresses.
    "oauth_user_email_synced": _spec("account_security", "auth_provider"),
    # --- workspace -------------------------------------------------------------------
    "workspace_ownership_transfer": _spec(
        "workspace", "previous_owner_id", "new_owner_id", "ownership_epoch"
    ),
    "workspace_purged": _spec(
        "workspace",
        "previous_owner_id",
        "soft_deleted",
        "contexts",
        "memories",
        "billing_contract_active",
    ),
    "capacity_purge_started": _spec("workspace", *_CAPACITY_KEYS, "purge_started_at"),
    "capacity_purge": _spec(
        "workspace",
        *_CAPACITY_KEYS,
        "contexts_deleted",
        "contexts_emptied",
        "memories_deleted",
        "files_deleted",
        "bytes_released",
        "aborted",
        "aborted_reason",
    ),
    # #3260: a daily creation limit reset was used.
    "workspace.daily_limit_reset_used": _spec(
        "workspace", *_WORKSPACE_ACTION_KEYS, "amount", "resets_left"
    ),
    "context.store_turns_enabled": _spec("workspace", *_TURN_KEYS),
    "context.store_turns_disabled": _spec("workspace", *_TURN_KEYS),
    "context.turn_retention_changed": _spec("workspace", *_TURN_KEYS),
    # --- workspace_membership --------------------------------------------------------
    "workspace_member_added": _spec(
        "workspace_membership", *_WORKSPACE_ACTION_KEYS, "role", "context_count"
    ),
    "workspace_member_role_changed": _spec(
        "workspace_membership", *_WORKSPACE_ACTION_KEYS, "new_role"
    ),
    "workspace_member_context_access_set": _spec(
        "workspace_membership", *_WORKSPACE_ACTION_KEYS, "context_count"
    ),
    "workspace_member_removed": _spec("workspace_membership", *_WORKSPACE_ACTION_KEYS),
    "workspace_member_removed_data": _spec(
        "workspace_membership",
        "private_contexts_deleted",
        "private_contexts_to_linked_account",
        "private_memories_deleted",
        "shared_contexts_moved",
        "memories_moved",
    ),
    # ``target`` is never answered: rows written before v0.203.0 hold the
    # invitee's address there.
    "workspace_invitation_created": _spec(
        "workspace_membership", "workspace_id", "via", "key_prefix", "role"
    ),
    "workspace_invitation_revoked": _spec("workspace_membership", *_WORKSPACE_ACTION_KEYS),
    INVITATION_ACCEPTED_ACTION: _spec("workspace_membership", *_WORKSPACE_ACTION_KEYS, "role"),
    # --- credentials -----------------------------------------------------------------
    API_KEY_CREATED_ACTION: _spec("credentials", *_PERSONAL_KEY_KEYS),
    API_KEY_REGENERATED_ACTION: _spec("credentials", *_PERSONAL_KEY_KEYS, "replaced_key_id"),
    "member_api_key_provisioned": _spec(
        "credentials", *_WORKSPACE_ACTION_KEYS, "minted_key_prefix", "expires_days", "agent_id"
    ),
    "member_api_key_revoked": _spec(
        "credentials", *_WORKSPACE_ACTION_KEYS, "revoked_key_prefix", "self_revoke"
    ),
    # ``key_name`` (the name the user typed) is not answered.
    "public_bound_key_created": _spec("credentials", "bound_context_id", "workspace_id"),
    "public_bound_key_revoked": _spec("credentials", "bound_context_id", "workspace_id"),
    # ``new_value_hash`` is a keyed hash of the departing member's id.
    "departed_member_credentials": _spec(
        "credentials",
        "workspace_id",
        "path",
        "connector_api_keys_reowned",
        "agent_api_keys_deleted",
        "agents_suspended",
        "agents_reowned",
        "suspended_agent_ids",
        "reowned_agent_ids",
    ),
    # --- agent_registry --------------------------------------------------------------
    "agent_registered": _spec("agent_registry", *_AGENT_KEYS),
    # The old and the new ``status`` or ``enforcement_mode`` (a state), when
    # the update changed one.
    "agent_updated": _spec("agent_registry", *_AGENT_KEYS, plain_values=True),
    "agent_enforcement_widened": _spec("agent_registry", *_AGENT_KEYS, plain_values=True),
    "agent_deleted": _spec("agent_registry", *_AGENT_KEYS),
    "agent_bootstrap_on_behalf_of": _spec("agent_registry", "workspace_id", "principal_type"),
    "agent_binding_created": _spec(
        "agent_registry", *_BINDING_KEYS, "can_read", "write_policy", "is_default"
    ),
    "agent_binding_updated": _spec("agent_registry", *_BINDING_KEYS),
    "agent_binding_deleted": _spec("agent_registry", *_BINDING_KEYS),
    # --- public_mcp ------------------------------------------------------------------
    **{
        action: _spec("public_mcp", *_PUBLIC_MCP_DOMAIN_KEYS)
        for action in _PUBLIC_MCP_DOMAIN_ACTIONS
    },
    "public_mcp_endpoint.text_updated": _spec(
        "public_mcp",
        "client_id",
        "installation_id",
        "workspace_id",
        "endpoint_id",
        "changed_fields",
    ),
    # --- sync (pruned after 90 days) -------------------------------------------------
    **{action: _spec("sync", *_SYNC_KEYS) for action in get_args(SyncActivityAction)},
    # The feeds a resume left out (#3357), absent on a full resume.
    "sync.management.resumed": _spec("sync", *_SYNC_KEYS, "retained_feed_ids"),
    # --- feedback --------------------------------------------------------------------
    # ``verdict_reference`` and ``experiment_id`` are values the client sends.
    "host_feedback_recorded": _spec(
        "feedback",
        "via",
        "key_prefix",
        "workspace_id",
        "context_id",
        "memory_id",
        "helpful",
        "verdict_source",
    ),
    # --- export ----------------------------------------------------------------------
    CONTEXT_EXPORTED_ACTION: _spec("export", "workspace_id", "memory_count", "via", "key_prefix"),
    # --- audit_read ------------------------------------------------------------------
    AUDIT_LOG_READ_ACTION: _spec(
        "audit_read",
        "actions",
        "categories",
        "user_id_filter",
        "user_email_filter",
        "resource_filter",
        "from",
        "to",
        "limit",
        "before_id",
        "count",
    ),
    # The non-personal filter values (ids, enum values, the window, the page)
    # and, for the filters that can identify a person or a credential, only
    # whether they were given. ``user_id_filter_hash`` (a keyed hash of the
    # ``user_id`` filter, for operator SQL) is not answered.
    ACCESS_EVENTS_READ_ACTION: _spec(
        "audit_read",
        "workspace_id",
        "context_id",
        "memory_id",
        "agent_id",
        "operation",
        "outcome",
        "principal_type",
        "surface",
        "since",
        "until",
        "limit",
        "cursor_set",
        "count",
        "user_id_filter",
        "credential_id_filter",
        "client_id_filter",
        "auth_session_ref_filter",
    ),
    # --- sign_in (#3164) -------------------------------------------------------------
    # ``method`` and ``reason`` are enum values (``sign_in_records``); the
    # failure rows' ``count`` / ``window_start`` / ``last_at`` describe the
    # coalescing window. ``new_value_hash`` of an anonymous row is a keyed hash
    # of the typed identifier: never answered.
    SIGN_IN_SUCCEEDED_ACTION: _spec(
        "sign_in", "method", "held", "added_to_session", "client_id", "provider"
    ),
    SIGN_IN_FAILED_ACTION: _spec(
        "sign_in", "method", "reason", "count", "window_start", "last_at", "overflow"
    ),
    SIGN_IN_LOCKED_ACTION: _spec("sign_in", "method"),
    OAUTH_TOKEN_ISSUED_ACTION: _spec("sign_in", "client_id", "grant_type"),
    CREDENTIAL_REJECTED_ACTION: _spec(
        "sign_in", "method", "surface", "count", "window_start", "last_at", "overflow"
    ),
    # ``to`` is the settled end of the window actually exported; ``via`` is
    # the principal's kind (``cli``, later ``session``, ``operator`` or
    # ``audit_reader``).
    AUDIT_EXPORT_READ_ACTION: _spec(
        "audit_read",
        "trail",
        "workspace_id",
        "categories",
        "from",
        "to",
        "cursor_given",
        "max_rows",
        "via",
    ),
}

# Written actions the read never answers, each with the reason. Empty: every
# written action is answered.
EXCLUDED_ACTIONS: dict[str, str] = {}

# The metadata keys whose value may be a list of strings (every other listed
# key answers a scalar only).
STRING_LIST_KEYS: frozenset[str] = frozenset(
    {
        "plans",
        "changed_fields",
        "redirect_uris",
        "suspended_agent_ids",
        "reowned_agent_ids",
        "retained_feed_ids",
        "actions",
        "categories",
        "phases",
    }
)


def actions_of(categories: object) -> frozenset[str]:
    """The listed actions of the given categories."""
    asked = set(categories) if isinstance(categories, list | tuple | set | frozenset) else set()
    return frozenset(action for action, spec in AUDIT_ACTIONS.items() if spec.category in asked)
