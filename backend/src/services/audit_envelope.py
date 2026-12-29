"""One envelope for the three audit trails (#3166).

``audit_logs``, ``workspace_operation_history`` and ``memory_access_events``
store who did what in three shapes. The export (``services.audit_export``,
``cli.audit_export``) writes every row as the same JSON object, the
``kagura-audit-event/1`` envelope built here. This module does no I/O: each
builder takes a row (an ORM instance or anything with the same attributes)
and returns a plain dict.

**Privacy.** An envelope leaves the database: erasure cannot reach an export
file. So it holds identifiers only (account ids, public credential ids, key
prefixes, client, agent, workspace, context and memory ids, operation and
category names, enum values, outcomes, counts, times, field names and keyed
hashes); never an e-mail address, an IP address, a user agent, a name or
typed text, in any field. Three rules enforce it:

- ``value_rule`` on every id and every string in ``details``: an operator's
  address, an OS user name and any value with an ``@`` become a keyed hash
  (``hmac16``); an id field whose value has whitespace or is longer than 255
  characters is dropped. No exported value starts with a reserved
  ``operator:`` prefix (``auth.system_admin_mode`` alone mints those); an
  operator actor is told apart by ``actor.kind``.
- ``details`` of an ``audit_logs`` row carry only the keys of
  ``ENVELOPE_METADATA_KEYS`` for its action, each with a kind its value must
  match; ``ENVELOPE_DROPPED_KEYS`` (addresses, names, typed reasons, client
  tokens) are never exported, except a value of a closed vocabulary that
  ``CLOSED_VALUE_KEYS`` lists (``reason`` of a failed sign-in). Access-event
  metadata goes through ``models.memory_access_event.MAE_METADATA_KEYS`` the
  same way.
- The request metadata columns (``user_email``, ``ip_address``,
  ``user_agent``; ``session_id``, ``run_id`` and ``auth_session_ref`` of an
  access event) are not read, except ``user_email`` as the actor of
  ``ACTOR_FROM_EMAIL_ACTIONS``, through the value rule. Those of ``audit_logs``
  stay readable through ``GET /api/v1/admin/audit-logs``.

**Coverage.** Every column of the three models is either read by its builder
(``*_COLUMNS_MAPPED``) or left out on purpose (``*_COLUMNS_LEFT_OUT``); a test
fails on a column in neither, so a new column (such as the four #3165 added
to ``memory_access_events``) is a reviewed decision. A new ``audit_logs`` action
fails a test until ``ENVELOPE_METADATA_KEYS`` lists it.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any, Literal, get_args
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from auth.system_admin_mode import OPERATOR_PRINCIPAL_PREFIX
from models.memory_access_event import MAE_METADATA_KEYS
from services.audit_log_catalog import (
    ACCESS_EVENTS_READ_ACTION,
    AUDIT_ACTIONS,
    AUDIT_EXPORT_READ_ACTION,
    AUDIT_LOG_READ_ACTION,
    CONTEXT_EXPORTED_ACTION,
    CREDENTIAL_REJECTED_ACTION,
    INVITATION_ACCEPTED_ACTION,
    OAUTH_TOKEN_ISSUED_ACTION,
    REGISTRATION_CLIENT_CREATED_ACTION,
    REGISTRATION_CLIENT_DELETED_ACTION,
    REGISTRATION_CLIENT_UPDATED_ACTION,
    SIGN_IN_FAILED_ACTION,
    SIGN_IN_LOCKED_ACTION,
    SIGN_IN_SUCCEEDED_ACTION,
    SIGNUP_ALLOWLIST_ADDED_ACTION,
    SIGNUP_ALLOWLIST_REMOVED_ACTION,
    SIGNUP_GATE_CONFIG_UPDATED_ACTION,
    USER_DELETED_ACTION,
)
from services.sign_in_records import ANONYMOUS_ACTOR, FAILURE_REASONS
from utils.hashing import hmac_sha256_hex

SCHEMA = "kagura-audit-event/1"

Trail = Literal["audit_logs", "operation_history", "access_events"]
TRAILS: tuple[Trail, ...] = ("audit_logs", "operation_history", "access_events")

Kind = Literal["account_id", "id", "id_list", "enum", "int", "bool", "time"]
KINDS: frozenset[str] = frozenset(("account_id", "id", "id_list", "enum", "int", "bool", "time"))

# --- the value rule -----------------------------------------------------------------

# The fixed actors of operator commands: ``cli:<name>`` stays readable for
# these; any other ``cli:<rest>`` (an OS user name, ``cli/restore_context.py``)
# is hashed.
KNOWN_CLI_ACTORS: frozenset[str] = frozenset(
    {"transfer_context_creator", "public-mcp-domains", "audit-export"}
)
# Actor id prefixes that are not accounts. ``tests/services/test_audit_envelope``
# walks the ``AuditLog(...)`` writers and fails on a literal ``user_id``
# prefix that is neither an account id nor listed here.
NON_ACCOUNT_ACTOR_PREFIXES: tuple[str, ...] = (
    OPERATOR_PRINCIPAL_PREFIX,
    "system",
    "service:",
    "audit_reader:",
    "cli",
)
# Prefixes of account ids written as literals (``local:<login id>`` of the
# admin CLIs): accounts, not actors of another kind.
ACCOUNT_ID_PREFIXES: tuple[str, ...] = ("local:",)
# Ids longer than this, or holding whitespace, are not ids: dropped.
MAX_ID_CHARS = 255
_ENUM_PATTERN = re.compile(r"^[a-z0-9_.:-]{1,64}$")
_UUID_PATTERN = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)


# Domain separation: ``AUDIT_HMAC_KEY`` also keys ``query_hash`` of the access
# events (``memory_access_event_writer``), which the export carries too. Without
# a prefix, a search for an address would share its first 16 hex with that
# address's ``h:`` pseudonym and name the person searched for.
PSEUDONYM_HMAC_PREFIX = SCHEMA + ":"


def hmac16(value: str) -> str:
    """The first 16 hex of the keyed hash (``AUDIT_HMAC_KEY``) of the prefixed value."""
    from config.settings import get_settings

    return hmac_sha256_hex(PSEUDONYM_HMAC_PREFIX + value, get_settings().audit_hmac_key)[:16]


def value_rule(value: str) -> str:
    """One string as the envelope may carry it.

    1. ``operator:<address>`` → ``h:<hmac16(address)>``, the pseudonym of the
       bare address (the value a session admin's stored address gets), so
       no exported value carries the reserved ``operator:`` prefix
       (``actor.kind`` says ``operator``);
    2. ``cli:<rest>`` with ``rest`` not in ``KNOWN_CLI_ACTORS`` →
       ``cli:h:<hmac16(rest)>``;
    3. any other value with an ``@`` → ``h:<hmac16(value)>``;
    4. anything else unchanged.
    """
    if value.startswith(OPERATOR_PRINCIPAL_PREFIX):
        return "h:" + hmac16(value[len(OPERATOR_PRINCIPAL_PREFIX) :])
    if value.startswith("cli:"):
        rest = value[len("cli:") :]
        return value if rest in KNOWN_CLI_ACTORS else "cli:h:" + hmac16(rest)
    if "@" in value:
        return "h:" + hmac16(value)
    return value


def id_value(value: object) -> str | None:
    """An id through the value rule; None when it is not an id-shaped string."""
    if value is None:
        return None
    if isinstance(value, UUID | int) and not isinstance(value, bool):
        return str(value)
    if not isinstance(value, str) or not value:
        return None
    ruled = value_rule(value)
    if len(ruled) > MAX_ID_CHARS or any(ch.isspace() for ch in ruled):
        return None
    return ruled


def _uuid_text(value: object) -> str | None:
    """A UUID (or a UUID-shaped string) as text; anything else None."""
    if isinstance(value, UUID):
        return str(value)
    if isinstance(value, str) and _UUID_PATTERN.match(value):
        return value.lower()
    return None


ActorKind = Literal["user", "operator", "system", "audit_reader", "cli", "anonymous", "unknown"]


def actor_kind(stored: str | None) -> ActorKind:
    """The kind of a stored actor string."""
    if not stored:
        return "unknown"
    if stored == ANONYMOUS_ACTOR:
        # a sign-in attempt that named no account (#3164)
        return "anonymous"
    if stored.startswith(OPERATOR_PRINCIPAL_PREFIX):
        return "operator"
    if stored == "system" or stored.startswith(("system:", "service:")):
        return "system"
    if stored.startswith("audit_reader:"):
        return "audit_reader"
    if stored == "cli" or stored.startswith("cli:"):
        return "cli"
    return "user"


def actor_of(stored: str | None) -> dict[str, str | None]:
    """``{"kind", "id"}`` of a stored actor string; the id through the value rule.

    An anonymous actor has no id: ``anonymous`` names no account.
    """
    kind = actor_kind(stored)
    return {"kind": kind, "id": None if kind == "anonymous" else id_value(stored)}


def kind_value(kind: str, value: object) -> object | None:
    """``value`` when it matches ``kind`` (strings through the value rule), else None."""
    if kind in ("account_id", "id"):
        # an integer id (a row id) as stored; a string through the value rule
        if isinstance(value, int) and not isinstance(value, bool):
            return value
        return id_value(value) if isinstance(value, str) else None
    if kind == "id_list":
        if not isinstance(value, list):
            return None
        # Whole: a stored list is audit evidence (``departed_member_credentials``
        # names every agent it suspended). The access-event writers cap theirs.
        items = [id_value(item) for item in value if isinstance(item, str)]
        return [item for item in items if item is not None]
    if kind == "enum":
        if not isinstance(value, str):
            return None
        ruled = value_rule(value)
        return ruled if _ENUM_PATTERN.match(ruled) else None
    if kind == "int":
        return value if isinstance(value, int) and not isinstance(value, bool) else None
    if kind == "bool":
        return value if isinstance(value, bool) else None
    if kind == "time":
        if not isinstance(value, str) or len(value) > 64:
            return None
        try:
            datetime.fromisoformat(value)
        except ValueError:
            return None
        return value
    raise ValueError(f"unknown kind {kind!r}")


def filtered(stored: object, kinds: Mapping[str, str]) -> dict[str, Any]:
    """The keys of ``stored`` listed in ``kinds`` whose value matches its kind."""
    if not isinstance(stored, Mapping):
        return {}
    out: dict[str, Any] = {}
    for key, kind in kinds.items():
        if key not in stored:
            continue
        kept = kind_value(kind, stored[key])
        if kept is not None:
            out[key] = kept
    return out


# --- ``details`` of ``audit_logs``: the envelope's own allow-list -------------------

# Never exported, whatever the catalog answers: addresses (``promoted_by``,
# ``demoted_by``, ``initiated_by_email``), names and typed text (``name``,
# ``renamed_from``, ``reason``, ``aborted_reason``), client-supplied tokens
# (``run_id``, ``issuer``), a file path, redirect URIs and feedback text.
ENVELOPE_DROPPED_KEYS: frozenset[str] = frozenset(
    {
        "initiated_by_email",
        "name",
        "renamed_from",
        "reason",
        "aborted_reason",
        "promoted_by",
        "demoted_by",
        "run_id",
        "path",
        "redirect_uris",
        "issuer",
        "feedback",
    }
)

_SLEEP_RUN: dict[str, Kind] = {
    "target_user_id": "account_id",
    "workspace_id": "id",
    "context_id": "id",
    "report_id": "id",
}
_WORKSPACE_ACTION: dict[str, Kind] = {
    "workspace_id": "id",
    "target": "id",
    "via": "enum",
    "key_prefix": "id",
}
_PERSONAL_KEY: dict[str, Kind] = {
    "workspace_id": "id",
    "agent_id": "id",
    "minted_key_prefix": "id",
    "via": "enum",
    "expires_at": "time",
}
_AGENT: dict[str, Kind] = {"workspace_id": "id", "via": "enum", "key_prefix": "id"}
_BINDING: dict[str, Kind] = {**_AGENT, "context_id": "id", "binding_id": "id"}
_SYNC: dict[str, Kind] = {
    "schema": "enum",
    "correlation_id": "id",
    "actor_kind": "enum",
    "client_id": "id",
    "mode": "enum",
    "management_epoch": "int",
    "stop_watermark": "int",
    "drain_generation": "int",
    "installation_id": "id",
    "resource_pk": "id",
    "context_id": "id",
    "endpoint_id": "id",
    "workspace_id": "id",
    "service_id": "id",
    "authorization_id": "id",
    "feed_id": "id",
    "operation_id": "id",
    "manual_request_id": "id",
    "key_id": "id",
    "generation": "int",
}
_PUBLIC_MCP_DOMAIN: dict[str, Kind] = {
    "client_id": "id",
    "installation_id": "id",
    "workspace_id": "id",
    "endpoint_id": "id",
    "from_state": "enum",
    "to_state": "enum",
}
_CAPACITY: dict[str, Kind] = {"locked_since": "time", "over_memories": "int", "over_bytes": "int"}
_TURN: dict[str, Kind] = {
    "via": "enum",
    "notice_version": "enum",
    "retention_days": "int",
    "unjudged_hold_days": "int",
    "lane_turned_on": "bool",
}
_REPROCESS: dict[str, Kind] = {
    "request_id": "id",
    "details_restored": "int",
    "details_restored_unavailable": "int",
    "details_stripped": "int",
    "scrub_marked": "int",
    "details_embedding_requeued": "int",
    "details_keys_reverted": "int",
    "details_keys_ambiguous": "int",
    "details_keys_ambiguous_reverted": "int",
    "request_repaired": "bool",
    "request_note_pseudonymized": "bool",
    "payloads_resynced": "int",
    "audit_logs_pseudonymized": "int",
    "audit_mentions_pseudonymized": "int",
    "audit_metadata_cleared": "int",
    "audit_mentions_kept": "int",
    "audit_addresses_not_recovered": "int",
    "force_transfer_requests_pseudonymized": "int",
    "erasure_request_initiators_pseudonymized": "int",
    "earlier_erasure_requests_pseudonymized": "int",
    "tool": "enum",
}
# The coalescing window of a failed sign-in or a rejected credential (#3164).
_SIGN_IN_WINDOW: dict[str, Kind] = {
    "count": "int",
    "window_start": "time",
    "last_at": "time",
    "overflow": "bool",
}
_USER_DELETED_COUNTS = (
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
)


def _per_action() -> dict[str, dict[str, Kind]]:
    from models.sync_activity import SyncActivityAction

    actions: dict[str, dict[str, Kind]] = {
        # --- admin ---------------------------------------------------------------
        "system_role_update": {
            "actor_user_id": "account_id",
            "target_user_id": "account_id",
            "old_role": "enum",
            "new_role": "enum",
        },
        "system_admin_promote": {"is_initial_admin": "bool"},
        "system_admin_demote": {"was_initial_admin": "bool"},
        "role_assign": {},
        "workspace_slot_bonus_update": {
            "actor_user_id": "account_id",
            "target_user_id": "account_id",
            "before_value": "int",
            "after_value": "int",
            "delta": "int",
        },
        "referral_grant_revoke": {
            "actor_user_id": "account_id",
            "referrer_user_id": "account_id",
            "referred_user_id": "account_id",
            "referrer_bonus_memories": "int",
            "referred_bonus_memories": "int",
        },
        "workspace_ownership_force_transfer": {
            "break_glass": "bool",
            "previous_owner_id": "account_id",
            "new_owner_id": "account_id",
            "ownership_epoch": "int",
            "target_was_member": "bool",
            "self_transfer": "bool",
            "dual_control": "bool",
            "force_transfer_request_id": "id",
            "initiated_by_user_id": "account_id",
            "approved_by_user_id": "account_id",
        },
        "context_restore": {
            "workspace_id": "id",
            "deleted_at": "time",
            "deleted_by": "account_id",
            "memories_restored": "int",
            "memories_left_deleted": "int",
            "files_restored": "int",
            "file_bytes_restored": "int",
        },
        "bm25_drift_reveal_terms": {
            "outcome": "enum",
            "context_id": "id",
            "num_terms_resolved": "int",
            "num_terms_total": "int",
        },
        "mcp_notice.created": {
            "text_chars": "int",
            "starts_at": "time",
            "expires_at": "time",
            "plans": "id_list",
        },
        "mcp_notice.withdrawn": {"text_chars": "int"},
        # ``name`` (the entry's name) and ``redirect_uris`` are not exported.
        REGISTRATION_CLIENT_CREATED_ACTION: {"enabled": "bool"},
        REGISTRATION_CLIENT_UPDATED_ACTION: {"enabled": "bool", "changed_fields": "id_list"},
        REGISTRATION_CLIENT_DELETED_ACTION: {"enabled": "bool"},
        # ``phases`` (#3245): phase names, through the same list rule.
        "sleep_run_trigger": {**_SLEEP_RUN, "phases": "id_list"},
        "sleep_merge_undo": {
            **_SLEEP_RUN,
            "action_id": "id",
            "restored_memory_id": "id",
            "winner_id": "id",
        },
        "context_creator_transferred": {
            "workspace_id": "id",
            "memories": "int",
            "edges": "int",
            "edges_dropped": "int",
            "edges_replaced": "int",
            "turns_deleted": "int",
            "sweep": "bool",
        },
        USER_DELETED_ACTION: {
            "target_user_id": "account_id",
            **dict.fromkeys(_USER_DELETED_COUNTS, "int"),
        },
        # --- signup --------------------------------------------------------------
        "signup_blocked": {"provider": "enum"},
        # ``invitations`` (a list of objects) is not exported.
        "signup_admitted": {"provider": "enum", "admission": "enum", "invitation_count": "int"},
        "beta_invite.redeemed": {
            "provider": "enum",
            "inviter_user_id": "account_id",
            "allowlist_entry_id": "id",
        },
        "beta_invite.created": {"expires_at": "time"},
        "beta_invite.revoked": {},
        "user.signed_up": {"method": "enum", "admission": "enum", "role": "enum"},
        SIGNUP_GATE_CONFIG_UPDATED_ACTION: {
            "enabled": "bool",
            "mode": "enum",
            "previous_enabled": "bool",
            "previous_mode": "enum",
        },
        SIGNUP_ALLOWLIST_ADDED_ACTION: {
            "allowlist_entry_id": "id",
            "provider": "enum",
            "pending": "bool",
        },
        SIGNUP_ALLOWLIST_REMOVED_ACTION: {"allowlist_entry_id": "id", "provider": "enum"},
        # --- account -------------------------------------------------------------
        "account_erasure": {
            "request_id": "id",
            "is_self_service": "bool",
            "initiated_by": "account_id",
            "reason_code": "enum",
        },
        "account_erasure_reprocess": dict(_REPROCESS),
        "terms.accepted": {"version": "enum"},
        # --- account_security ----------------------------------------------------
        "oauth_user_email_synced": {"auth_provider": "enum"},
        # --- workspace -----------------------------------------------------------
        "workspace_ownership_transfer": {
            "previous_owner_id": "account_id",
            "new_owner_id": "account_id",
            "ownership_epoch": "int",
        },
        "workspace_purged": {
            "previous_owner_id": "account_id",
            "soft_deleted": "bool",
            "contexts": "int",
            "memories": "int",
            "billing_contract_active": "bool",
        },
        "capacity_purge_started": {**_CAPACITY, "purge_started_at": "time"},
        "capacity_purge": {
            **_CAPACITY,
            "contexts_deleted": "int",
            "contexts_emptied": "int",
            "memories_deleted": "int",
            "files_deleted": "int",
            "bytes_released": "int",
            "aborted": "bool",
        },
        "workspace.daily_limit_reset_used": {
            **_WORKSPACE_ACTION,
            "amount": "int",
            "resets_left": "int",
        },
        "context.store_turns_enabled": dict(_TURN),
        "context.store_turns_disabled": dict(_TURN),
        "context.turn_retention_changed": dict(_TURN),
        # --- workspace_membership ------------------------------------------------
        "workspace_member_added": {**_WORKSPACE_ACTION, "role": "enum", "context_count": "int"},
        "workspace_member_role_changed": {**_WORKSPACE_ACTION, "new_role": "enum"},
        "workspace_member_context_access_set": {**_WORKSPACE_ACTION, "context_count": "int"},
        "workspace_member_removed": dict(_WORKSPACE_ACTION),
        "workspace_member_removed_data": {
            "private_contexts_deleted": "int",
            "private_contexts_to_linked_account": "int",
            "private_memories_deleted": "int",
            "shared_contexts_moved": "int",
            "memories_moved": "int",
        },
        "workspace_invitation_created": {
            "workspace_id": "id",
            "via": "enum",
            "key_prefix": "id",
            "role": "enum",
        },
        "workspace_invitation_revoked": dict(_WORKSPACE_ACTION),
        INVITATION_ACCEPTED_ACTION: {**_WORKSPACE_ACTION, "role": "enum"},
        # --- credentials ---------------------------------------------------------
        "api_key_created": dict(_PERSONAL_KEY),
        "api_key_regenerated": {**_PERSONAL_KEY, "replaced_key_id": "id"},
        "member_api_key_provisioned": {
            **_WORKSPACE_ACTION,
            "minted_key_prefix": "id",
            "expires_days": "int",
            "agent_id": "id",
        },
        "member_api_key_revoked": {
            **_WORKSPACE_ACTION,
            "revoked_key_prefix": "id",
            "self_revoke": "bool",
        },
        "public_bound_key_created": {"bound_context_id": "id", "workspace_id": "id"},
        "public_bound_key_revoked": {"bound_context_id": "id", "workspace_id": "id"},
        "departed_member_credentials": {
            "workspace_id": "id",
            "connector_api_keys_reowned": "int",
            "agent_api_keys_deleted": "int",
            "agents_suspended": "int",
            "agents_reowned": "int",
            "suspended_agent_ids": "id_list",
            "reowned_agent_ids": "id_list",
        },
        # --- agent_registry ------------------------------------------------------
        "agent_registered": dict(_AGENT),
        "agent_updated": dict(_AGENT),
        "agent_enforcement_widened": dict(_AGENT),
        "agent_deleted": dict(_AGENT),
        "agent_bootstrap_on_behalf_of": {"workspace_id": "id", "principal_type": "enum"},
        "agent_binding_created": {
            **_BINDING,
            "can_read": "bool",
            "write_policy": "enum",
            "is_default": "bool",
        },
        "agent_binding_updated": dict(_BINDING),
        "agent_binding_deleted": dict(_BINDING),
        # --- public_mcp ----------------------------------------------------------
        "public_mcp_endpoint.text_updated": {
            "client_id": "id",
            "installation_id": "id",
            "workspace_id": "id",
            "endpoint_id": "id",
            "changed_fields": "id_list",
        },
        # --- feedback ------------------------------------------------------------
        "host_feedback_recorded": {
            "via": "enum",
            "key_prefix": "id",
            "workspace_id": "id",
            "context_id": "id",
            "memory_id": "id",
            "helpful": "bool",
            "verdict_source": "enum",
        },
        # --- export --------------------------------------------------------------
        CONTEXT_EXPORTED_ACTION: {
            "workspace_id": "id",
            "memory_count": "int",
            "via": "enum",
            "key_prefix": "id",
        },
        # --- audit_read ----------------------------------------------------------
        AUDIT_LOG_READ_ACTION: {
            "actions": "id_list",
            "categories": "id_list",
            "user_id_filter": "bool",
            "user_email_filter": "bool",
            "resource_filter": "bool",
            "from": "time",
            "to": "time",
            "limit": "int",
            "before_id": "int",
            "count": "int",
        },
        # #3165: the filters of an access-event read. ``user_id_filter_hash``
        # (a keyed hash of the ``user_id`` filter, for operator SQL) is not
        # in the catalog and not exported; the boolean beside it is.
        ACCESS_EVENTS_READ_ACTION: {
            "workspace_id": "id",
            "context_id": "id",
            "memory_id": "id",
            "agent_id": "id",
            "operation": "enum",
            "outcome": "enum",
            "principal_type": "enum",
            "surface": "enum",
            "since": "time",
            "until": "time",
            "limit": "int",
            "cursor_set": "bool",
            "count": "int",
            "user_id_filter": "bool",
            "credential_id_filter": "bool",
            "client_id_filter": "bool",
            "auth_session_ref_filter": "bool",
        },
        AUDIT_EXPORT_READ_ACTION: {
            "trail": "enum",
            "workspace_id": "id",
            "categories": "id_list",
            "from": "time",
            "to": "time",
            "cursor_given": "bool",
            "max_rows": "int",
            "via": "enum",
        },
        # --- sign_in (#3164) -----------------------------------------------------
        # ``reason`` of a failed sign-in goes through ``CLOSED_VALUE_KEYS``. The
        # keyed hash of the identifier an anonymous row names (``new_value_hash``)
        # is not exported: the admin read never answers it either.
        SIGN_IN_SUCCEEDED_ACTION: {
            "method": "enum",
            "held": "bool",
            "added_to_session": "bool",
            "client_id": "id",
            "provider": "enum",
        },
        SIGN_IN_FAILED_ACTION: {"method": "enum", **_SIGN_IN_WINDOW},
        SIGN_IN_LOCKED_ACTION: {"method": "enum"},
        OAUTH_TOKEN_ISSUED_ACTION: {"client_id": "id", "grant_type": "enum"},
        CREDENTIAL_REJECTED_ACTION: {"method": "enum", "surface": "enum", **_SIGN_IN_WINDOW},
    }
    for action in (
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
        "mfa_enrolment_required",
        "oauth_provider_linked",
        "oauth_provider_auto_linked",
        "oauth_provider_link_confirmed",
        "oauth_provider_link_failed",
        "oauth_provider_unlinked",
        "oauth_provider_link_confirmation_sent",
        "oauth_provider_link_confirmation_declined",
        "identity_linked",
        "identity_unlinked",
    ):
        actions[action] = {}
    for action in (
        "public_mcp_domain.attached",
        "public_mcp_domain.verified",
        "public_mcp_domain.suspended",
        "public_mcp_domain.reinstated",
        "public_mcp_domain.detached",
        "public_mcp_domain.released",
    ):
        actions[action] = dict(_PUBLIC_MCP_DOMAIN)
    for action in get_args(SyncActivityAction):
        actions[action] = dict(_SYNC)
    actions["sync.management.resumed"]["retained_feed_ids"] = "id_list"
    return actions


# Per action, the ``user_metadata`` keys exported and the kind each value must
# have. Every key is also answered by the admin read's catalog (a test pins
# the subset); keys not listed, and every key of ``ENVELOPE_DROPPED_KEYS``,
# are never exported.
ENVELOPE_METADATA_KEYS: dict[str, dict[str, Kind]] = _per_action()

# Keys of ``ENVELOPE_DROPPED_KEYS`` that an action stores as a closed
# vocabulary: exported only when the stored value is one of the listed values.
# ``reason`` of a failed sign-in is a ``FailureReason`` its writer picks, never
# typed text; any other value is dropped as the key is for every other action.
CLOSED_VALUE_KEYS: dict[str, dict[str, frozenset[str]]] = {
    SIGN_IN_FAILED_ACTION: {"reason": frozenset(FAILURE_REASONS)},
}

# The actions whose ``user_id`` holds the affected account and whose
# ``user_email`` holds the acting admin (an address, ``operator:<address>``
# or ``system``): the actor comes from ``user_email``, the target from
# ``user_id``.
ACTOR_FROM_EMAIL_ACTIONS: frozenset[str] = frozenset(
    {"system_admin_promote", "system_admin_demote", "role_assign"}
)

# The actions whose writer stores plain values (roles, numbers, states) in the
# two value columns, exported as ``details.old_value`` / ``new_value``.
PLAIN_VALUE_ACTIONS: frozenset[str] = frozenset(
    action for action, spec in AUDIT_ACTIONS.items() if spec.plain_values
)

# --- ``target`` of ``audit_logs``: the resource prefixes ---------------------------

# ``resource`` is split at the first ``:`` when its prefix is listed here.
RESOURCE_TYPES: frozenset[str] = frozenset(
    {
        "workspace",
        "context",
        "api_key",
        "user",
        "agent",
        "beta_invite",
        "terms_acceptance",
        "signup_gate",
        "signup_allowlist",
        "oauth_provider",
        "sleep_report",
        "referral_grant",
        "public_mcp_endpoint",
        "public_mcp_domain",
        "memory",
        "mcp_notice",
        "oauth_registration_client",
        "user_pseudonym",
        "audit_export",
        # #3164: ``sign_in:<method>``, ``oauth_client:<client id>``,
        # ``credential:<api_key or oauth_bearer>``
        "sign_in",
        "oauth_client",
        "credential",
        "sync",
        "sync-workspace",
        "sync-service",
        "bm25_drift_log",
    }
)
# Whole resource values without an id.
WHOLE_RESOURCES: frozenset[str] = frozenset(
    {"sync-denial", "audit_logs", "passkey", "identity_link", "api_key"}
)
# Prefixes a writer uses that are deliberately not split (none today). The
# resource walk test fails on a prefix in neither set.
RESOURCE_PREFIXES_LEFT_OUT: frozenset[str] = frozenset()

# --- column coverage -----------------------------------------------------------------

AUDIT_LOG_COLUMNS_MAPPED: frozenset[str] = frozenset(
    {
        "id",
        "created_at",
        "user_id",
        # only as the actor of ``ACTOR_FROM_EMAIL_ACTIONS``
        "user_email",
        "action",
        "resource",
        # only for ``PLAIN_VALUE_ACTIONS``
        "old_value_hash",
        "new_value_hash",
        "user_metadata",
    }
)
# Request metadata: addresses and client strings (D-A).
AUDIT_LOG_COLUMNS_LEFT_OUT: frozenset[str] = frozenset({"ip_address", "user_agent"})

OPERATION_HISTORY_COLUMNS_MAPPED: frozenset[str] = frozenset(
    {
        "id",
        "workspace_id",
        "context_id",
        "context_private",
        "occurred_at",
        "actor_user_id",
        "subject_user_id",
        "agent_id",
        "principal_kind",
        "credential_id",
        "client_id",
        "surface",
        "operation",
        "target_type",
        "target_id",
        "outcome",
        "count",
        "changed_fields",
    }
)
# The context owner is a third account not party to the operation.
OPERATION_HISTORY_COLUMNS_LEFT_OUT: frozenset[str] = frozenset({"context_owner_id"})

ACCESS_EVENT_COLUMNS_MAPPED: frozenset[str] = frozenset(
    {
        "id",
        "occurred_at",
        "workspace_id",
        "context_id",
        "user_id",
        "principal_type",
        "api_key_prefix",
        "agent_id",
        "trace_id",
        "span_id",
        "surface",
        "operation",
        "outcome",
        "policy_decision",
        "policy_revision_id",
        "memory_id",
        "result_count",
        "latency_ms",
        # operator export only (``include_query_hash``)
        "query_hash",
        "event_metadata",
        # #3165 person columns: the key's public id (``credential.id``, as in
        # operation history), the registered OAuth client and the private flag.
        "credential_id",
        "client_id",
        "context_private",
    }
)
# ``session_id``, ``run_id``: client-supplied tokens the erasure does not trust
# to be free of personal data. ``auth_session_ref`` (#3165): a keyed hash of a
# browser session that joins one person's rows; account erasure sets it to
# NULL in the table but cannot reach an export copy, and the actor id already
# names the account, so the session link is not exported.
ACCESS_EVENT_COLUMNS_LEFT_OUT: frozenset[str] = frozenset(
    {"session_id", "run_id", "auth_session_ref"}
)

# The credential kind of an ``audit_logs`` row, from its ``metadata.via``.
_VIA_CREDENTIAL: dict[str, str] = {
    "session": "session",
    "api_key": "api_key",
    "oauth_bearer": "oauth",
    "operator": "operator",
    "audit_reader": "audit_reader",
    "cli": "cli",
}


# --- the builders ----------------------------------------------------------------------


def iso_utc(value: datetime) -> str:
    """A stored time as ISO 8601 UTC with ``Z`` (naive values are UTC)."""
    aware = value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)
    return aware.isoformat().replace("+00:00", "Z")


def _event(
    trail: Trail,
    *,
    id: str,
    occurred_at: datetime,
    workspace_id: str | None,
    actor: dict[str, Any],
    credential: dict[str, Any],
    target: dict[str, Any],
    operation: str,
    category: str | None,
    outcome: str | None,
    surface: str | None,
    details: dict[str, Any],
) -> dict[str, Any]:
    return {
        "schema": SCHEMA,
        "trail": trail,
        "id": id,
        "occurred_at": iso_utc(occurred_at),
        "workspace_id": workspace_id,
        "actor": actor,
        "credential": credential,
        "target": target,
        "operation": operation,
        "category": category,
        "outcome": outcome,
        "surface": surface,
        "details": details,
    }


def _credential(
    kind: str | None = None,
    id: object = None,
    client_id: object = None,
    agent_id: object = None,
) -> dict[str, Any]:
    return {
        "kind": kind,
        "id": id_value(id),
        "client_id": id_value(client_id),
        "agent_id": _uuid_text(agent_id),
    }


def resource_target(resource: str | None) -> dict[str, Any]:
    """``{"type", "id"}`` of a stored ``resource``."""
    if not resource:
        return {"type": None, "id": None}
    if resource in WHOLE_RESOURCES:
        return {"type": resource, "id": None}
    prefix, sep, rest = resource.partition(":")
    if sep and prefix in RESOURCE_TYPES:
        return {"type": prefix, "id": id_value(rest)}
    return {"type": None, "id": None}


def audit_log_event(row: Any) -> dict[str, Any]:
    """The envelope of one ``audit_logs`` row."""
    action: str = row.action
    kinds = ENVELOPE_METADATA_KEYS.get(action, {})
    stored = row.user_metadata if isinstance(row.user_metadata, Mapping) else {}
    details = filtered(stored, kinds)
    for key, allowed in CLOSED_VALUE_KEYS.get(action, {}).items():
        value = stored.get(key)
        if isinstance(value, str) and value in allowed:
            details[key] = value
    if action in PLAIN_VALUE_ACTIONS:
        for key, column in (("old_value", row.old_value_hash), ("new_value", row.new_value_hash)):
            kept = kind_value("enum", column)
            if kept is not None:
                details[key] = kept

    if action in ACTOR_FROM_EMAIL_ACTIONS:
        actor = actor_of(row.user_email)
        target: dict[str, Any] = {"type": "user", "id": id_value(row.user_id)}
    else:
        actor = actor_of(row.user_id)
        target = resource_target(row.resource)

    workspace_id = _uuid_text(details.get("workspace_id")) if "workspace_id" in kinds else None
    if workspace_id is None and target["type"] == "workspace":
        workspace_id = _uuid_text(target["id"])
    context_id = _uuid_text(target["id"]) if target["type"] == "context" else None
    if context_id is None and "context_id" in kinds:
        context_id = _uuid_text(details.get("context_id"))
    memory_id = _uuid_text(target["id"]) if target["type"] == "memory" else None
    if memory_id is None and "memory_id" in kinds:
        memory_id = _uuid_text(details.get("memory_id"))
    target = {**target, "context_id": context_id, "memory_id": memory_id}

    via = stored.get("via") if "via" in kinds else None
    credential = _credential(
        kind=_VIA_CREDENTIAL.get(via, "unknown") if isinstance(via, str) else None,
        id=stored.get("key_prefix") if "key_prefix" in kinds else None,
    )
    spec = AUDIT_ACTIONS.get(action)
    return _event(
        "audit_logs",
        id=str(row.id),
        occurred_at=row.created_at,
        workspace_id=workspace_id,
        actor=actor,
        credential=credential,
        target=target,
        operation=action,
        category=spec.category if spec is not None else None,
        outcome=None,
        surface=None,
        details=details,
    )


_HISTORY_DETAIL_KINDS: dict[str, Kind] = {
    "count": "int",
    "changed_fields": "id_list",
    "subject_user_id": "account_id",
    "context_private": "bool",
}


def operation_history_event(row: Any) -> dict[str, Any]:
    """The envelope of one ``workspace_operation_history`` row."""
    principal = row.principal_kind
    if principal in ("system", "operator"):
        # The writer stores no actor for either (#2767); never shown here.
        actor: dict[str, Any] = {"kind": principal, "id": None}
    else:
        actor_id = id_value(row.actor_user_id)
        actor = {"kind": "user" if actor_id is not None else "unknown", "id": actor_id}
    details = filtered(
        {
            "count": row.count,
            "changed_fields": list(row.changed_fields or []),
            "subject_user_id": row.subject_user_id,
            "context_private": row.context_private,
        },
        _HISTORY_DETAIL_KINDS,
    )
    target_id = id_value(row.target_id)
    return _event(
        "operation_history",
        id=str(row.id),
        occurred_at=row.occurred_at,
        workspace_id=_uuid_text(row.workspace_id),
        actor=actor,
        credential=_credential(
            kind=principal,
            id=row.credential_id,
            client_id=row.client_id,
            agent_id=row.agent_id,
        ),
        target={
            "type": row.target_type,
            "id": target_id,
            "context_id": _uuid_text(row.context_id),
            "memory_id": _uuid_text(target_id) if row.target_type == "memory" else None,
        },
        operation=row.operation,
        category=row.target_type,
        outcome=row.outcome,
        surface=row.surface,
        details=details,
    )


_ACCESS_DETAIL_KINDS: dict[str, Kind] = {
    "policy_decision": "enum",
    "policy_revision_id": "id",
    "result_count": "int",
    "latency_ms": "int",
    "trace_id": "id",
    "span_id": "id",
    "context_private": "bool",
}


def access_event_event(row: Any, *, include_query_hash: bool) -> dict[str, Any]:
    """The envelope of one ``memory_access_events`` row.

    ``include_query_hash``: the keyed hash of the query, for the operator
    export only. Anyone who can make the server hash chosen text and read the
    export can test guesses against it.
    """
    details = filtered(
        {
            "policy_decision": row.policy_decision,
            "policy_revision_id": (
                str(row.policy_revision_id) if row.policy_revision_id is not None else None
            ),
            "result_count": row.result_count,
            "latency_ms": row.latency_ms,
            "trace_id": row.trace_id,
            "span_id": row.span_id,
            "context_private": row.context_private,
        },
        _ACCESS_DETAIL_KINDS,
    )
    # The key's public id (#3165) is the credential id, as in operation
    # history; rows without one (before f82_3165) keep the key prefix there.
    # With both, the prefix moves to ``details``.
    credential_id = id_value(row.credential_id)
    api_key_prefix = id_value(row.api_key_prefix)
    if credential_id is not None and api_key_prefix is not None:
        details["api_key_prefix"] = api_key_prefix
    query_hash = row.query_hash
    if include_query_hash and isinstance(query_hash, str) and query_hash:
        details["query_hash"] = query_hash
    metadata = filtered(row.event_metadata, MAE_METADATA_KEYS)
    if "requested_memory_id" in metadata:
        # #3165 (D6): a memory deny names what the caller named. Rows written
        # before v0.204.0 may hold the memory's own context next to it, read
        # from the database; it is not exported.
        metadata.pop("requested_context_id", None)
    if metadata:
        details["metadata"] = metadata
    context_id = _uuid_text(row.context_id)
    memory_id = _uuid_text(row.memory_id)
    return _event(
        "access_events",
        id=str(row.id),
        occurred_at=row.occurred_at,
        workspace_id=_uuid_text(row.workspace_id),
        actor={"kind": "user", "id": id_value(row.user_id)},
        credential=_credential(
            kind=row.principal_type,
            id=credential_id if credential_id is not None else api_key_prefix,
            client_id=row.client_id,
            agent_id=row.agent_id,
        ),
        target={
            "type": "memory" if memory_id is not None else "context",
            "id": memory_id or context_id,
            "context_id": context_id,
            "memory_id": memory_id,
        },
        operation=row.operation,
        category="memory_access",
        outcome=row.outcome,
        surface=row.surface,
        details=details,
    )


def envelope(trail: Trail, row: Any, *, include_query_hash: bool = False) -> dict[str, Any]:
    """The envelope of a row of ``trail``."""
    if trail == "audit_logs":
        return audit_log_event(row)
    if trail == "operation_history":
        return operation_history_event(row)
    if trail == "access_events":
        return access_event_event(row, include_query_hash=include_query_hash)
    raise ValueError(f"unknown trail {trail!r}")


# --- the typed shape (for the API) ---------------------------------------------------


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class AuditEventActor(_Strict):
    kind: ActorKind
    id: str | None


class AuditEventCredential(_Strict):
    kind: str | None
    id: str | None
    client_id: str | None
    agent_id: str | None


class AuditEventTarget(_Strict):
    type: str | None
    id: str | None
    context_id: str | None
    memory_id: str | None


class AuditEvent(_Strict):
    """One ``kagura-audit-event/1`` envelope."""

    schema_: Literal["kagura-audit-event/1"] = Field(alias="schema")
    trail: Trail
    id: str
    occurred_at: str
    workspace_id: str | None
    actor: AuditEventActor
    credential: AuditEventCredential
    target: AuditEventTarget
    operation: str
    category: str | None
    outcome: str | None
    surface: str | None
    details: dict[str, Any]
