"""Admin read of the audit log: gate, validation and what an entry holds (#2835, #3163).

``GET /api/v1/admin/audit-logs`` with a scripted session, so every
``SYSTEM_ADMIN_MODE`` and every refusal runs without Postgres. The same rules
run against real rows in ``test_admin_audit_logs_db.py``.
"""

from __future__ import annotations

import secrets
from datetime import datetime
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.dialects import postgresql
from structlog.testing import capture_logs

from api.main import app
from auth.dependencies import get_current_user_optional
from config.settings import get_settings
from db.base import get_db

URL = "/api/v1/admin/audit-logs"
ADMIN_SESSION = {"user_id": "1001", "email": "admin@example.com", "role": "admin"}
USER_SESSION = {"user_id": "1002", "email": "user@example.com", "role": "user"}
OPERATOR = "ops@example.com"

# The eighteen actions of #2835; #3163 lists every written action
# (``services.audit_log_catalog``, checked against the writers by
# ``test_audit_log_writers.py``) and keeps what these answered.
ORIGINAL = {
    "system_role_update",
    "system_admin_promote",
    "system_admin_demote",
    "workspace_slot_bonus_update",
    "referral_grant_revoke",
    "workspace_ownership_force_transfer",
    "workspace_ownership_transfer",
    "workspace_purged",
    "account_erasure",
    "context_restore",
    "bm25_drift_reveal_terms",
    "mcp_notice.created",
    "mcp_notice.withdrawn",
    "oauth_registration_client.created",
    "oauth_registration_client.updated",
    "oauth_registration_client.deleted",
    "signup_blocked",
    "signup_admitted",
    "beta_invite.redeemed",
    # #2838: an operator reads back its own Sleep run and merge undo.
    "sleep_run_trigger",
    "sleep_merge_undo",
}
PLAIN = {
    "system_role_update",
    "system_admin_promote",
    "system_admin_demote",
    "workspace_slot_bonus_update",
    "referral_grant_revoke",
    # #3163: roles and agent states
    "role_assign",
    "agent_updated",
    "agent_enforcement_widened",
}
ORIGINAL_METADATA_KEYS = {
    "system_role_update": {"actor_user_id", "target_user_id", "old_role", "new_role"},
    "system_admin_promote": {"promoted_by", "is_initial_admin"},
    "system_admin_demote": {"demoted_by", "was_initial_admin"},
    "workspace_slot_bonus_update": {
        "actor_user_id",
        "target_user_id",
        "before_value",
        "after_value",
        "delta",
        "reason",
    },
    "referral_grant_revoke": {
        "actor_user_id",
        "referrer_user_id",
        "referred_user_id",
        "referrer_bonus_memories",
        "referred_bonus_memories",
        "reason",
    },
    "workspace_ownership_force_transfer": {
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
    },
    "workspace_ownership_transfer": {"previous_owner_id", "new_owner_id", "ownership_epoch"},
    "workspace_purged": {
        "previous_owner_id",
        "soft_deleted",
        "contexts",
        "memories",
        "billing_contract_active",
    },
    "account_erasure": {"request_id", "is_self_service", "initiated_by", "reason_code"},
    "context_restore": {
        "workspace_id",
        "name",
        "renamed_from",
        "deleted_at",
        "deleted_by",
        "memories_restored",
        "memories_left_deleted",
        "files_restored",
        "file_bytes_restored",
    },
    "bm25_drift_reveal_terms": {
        "outcome",
        "context_id",
        "reason",
        "num_terms_resolved",
        "num_terms_total",
    },
    "mcp_notice.created": {"text_chars", "starts_at", "expires_at", "plans"},
    "mcp_notice.withdrawn": {"text_chars"},
    "oauth_registration_client.created": {"name", "enabled", "redirect_uris"},
    "oauth_registration_client.updated": {"name", "enabled", "redirect_uris", "changed_fields"},
    "oauth_registration_client.deleted": {"name", "enabled", "redirect_uris"},
    "signup_blocked": {"provider"},
    "signup_admitted": {"provider", "admission", "invitations", "invitation_count"},
    "beta_invite.redeemed": {"provider", "inviter_user_id", "allowlist_entry_id"},
    "sleep_run_trigger": {"target_user_id", "workspace_id", "context_id", "report_id", "phases"},
    "sleep_merge_undo": {
        "target_user_id",
        "workspace_id",
        "context_id",
        "report_id",
        "action_id",
        "restored_memory_id",
        "winner_id",
    },
}
# The rows #3163 adds, with what the read answers of them.
NEW_METADATA_KEYS = {
    "api_key_created": {"workspace_id", "agent_id", "minted_key_prefix", "via", "expires_at"},
    "api_key_regenerated": {
        "workspace_id",
        "agent_id",
        "minted_key_prefix",
        "via",
        "expires_at",
        "replaced_key_id",
    },
    "user_deleted": {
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
    },
    "signup_gate.config_updated": {"enabled", "mode", "previous_enabled", "previous_mode"},
    "signup_gate.allowlist_added": {"allowlist_entry_id", "provider", "pending"},
    "signup_gate.allowlist_removed": {"allowlist_entry_id", "provider"},
    "context_exported": {"workspace_id", "memory_count", "via", "key_prefix"},
    "workspace_invitation_accepted": {"workspace_id", "target", "via", "key_prefix", "role"},
    "audit_log_read": {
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
    },
    # #3165: the access-event readers' own reads
    "access_events_read": {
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
    },
}
# Keys that hold a value the read must never answer, per action.
NEVER_ANSWERED = {
    "workspace_invitation_created": {"target"},  # an address on rows before v0.203.0
    "public_bound_key_created": {"key_name"},
    "oauth_provider_link_confirmation_sent": {"identity_hmac"},
    "oauth_provider_link_confirmation_declined": {"identity_hmac"},
    "host_feedback_recorded": {"verdict_reference", "experiment_id"},
    "agent_registered": {"agent_name", "changes"},
    "agent_updated": {"agent_name", "changes"},
    "agent_bootstrap_on_behalf_of": {"on_behalf_of", "session_id"},
    "public_mcp_domain.attached": {"hostname_sha256"},
    "account_erasure": {"deleted_data_summary"},
    "context_creator_transferred": {"from_user_id", "to_user_id"},
    # the assigning admin's address: the row's user_email already says it
    "role_assign": {"assigned_by"},
    # a keyed hash of the user_id filter (operator SQL only)
    "access_events_read": {"user_id_filter_hash"},
}
# Writers that store a keyed hash in a value column: never plain.
HASHED_VALUE_ACTIONS = {
    "oauth_user_email_synced",
    "oauth_provider_linked",
    "oauth_provider_auto_linked",
    "oauth_provider_link_confirmed",
    "oauth_provider_link_failed",
    "oauth_provider_unlinked",
    "oauth_provider_link_confirmation_sent",
    "oauth_provider_link_confirmation_declined",
    "identity_linked",
    "identity_unlinked",
    "user.signed_up",
    "departed_member_credentials",
    "signup_blocked",
    "signup_admitted",
    "beta_invite.redeemed",
    "mcp_notice.created",
}
UNLISTED = ["not_an_action", "terms.accepted.v2", "SYSTEM_ROLE_UPDATE"]
ENTRY_KEYS = {
    "id",
    "created_at",
    "action",
    "category",
    "user_id",
    "user_email",
    "resource",
    "old_value",
    "new_value",
    "metadata",
    "ip_address",
    "user_agent",
}
SELECTED = {
    "id",
    "created_at",
    "action",
    "user_id",
    "user_email",
    "resource",
    "old_value_hash",
    "new_value_hash",
    "user_metadata",
    "ip_address",
    "user_agent",
}


def _listed() -> frozenset[str]:
    from api.routes.admin_audit_logs import AUDIT_LOG_ACTIONS

    return AUDIT_LOG_ACTIONS


def _metadata_keys(action: str) -> set[str]:
    from api.routes.admin_audit_logs import AUDIT_METADATA_KEYS

    return set(AUDIT_METADATA_KEYS[action])


def _token() -> str:
    return "tok" + secrets.token_hex(12)


def _row(row_id: int = 7, action: str = "system_role_update", **overrides: Any) -> SimpleNamespace:
    """A row as the entity would come back: every column, tokens in the unanswered ones."""
    values: dict[str, Any] = {
        "id": row_id,
        "user_email": "admin@example.com",
        "user_id": "1001",
        "action": action,
        "resource": "user:local:alice",
        "old_value_hash": "user",
        "new_value_hash": "read_only",
        "user_metadata": {
            "actor_user_id": "1001",
            "target_user_id": "local:alice",
            "old_role": "user",
            "new_role": "read_only",
        },
        "ip_address": _token(),
        "user_agent": _token(),
        "created_at": datetime(2026, 11, 15, 9, 0, 0),  # naive UTC, as the column stores it
    }
    values.update(overrides)
    return SimpleNamespace(**values)


class _Result:
    def __init__(self, rows: list[SimpleNamespace]) -> None:
        self._rows = rows

    def all(self) -> list[SimpleNamespace]:
        return list(self._rows)


class ScriptedSession:
    """Answers the route's statement, keeps it, and keeps the read's own row.

    The route may add rows and commit; every other call is an error.
    """

    def __init__(self, rows: list[SimpleNamespace]) -> None:
        self.rows = rows
        self.statements: list[Any] = []
        self.added: list[Any] = []
        self.commits = 0
        self.added_at_commit: list[int] = []
        self.fail_commit = False

    async def execute(self, statement: Any) -> _Result:
        self.statements.append(statement)
        return _Result(self.rows)

    def add(self, row: Any) -> None:
        self.added.append(row)

    async def commit(self) -> None:
        if self.fail_commit:
            raise RuntimeError("commit failed")
        self.commits += 1
        self.added_at_commit.append(len(self.added))

    async def rollback(self) -> None:
        return None

    def __getattr__(self, name: str) -> Any:
        raise AssertionError(f"the read route must not call session.{name}")


@pytest.fixture
def mode(monkeypatch: pytest.MonkeyPatch):
    def _apply(value: str, **values: str) -> None:
        settings = get_settings()
        monkeypatch.setattr(settings, "system_admin_mode", value)
        defaults = {
            "system_admin_service_token": "",
            "system_admin_service_token_previous": "",
            "system_admin_service_allowed_cidrs": "",
        }
        defaults.update(values)
        for field, item in defaults.items():
            monkeypatch.setattr(settings, field, item)

    return _apply


@pytest.fixture
def session() -> ScriptedSession:
    return ScriptedSession([_row()])


@pytest.fixture
def client(session: ScriptedSession):
    async def _db():
        yield session

    app.dependency_overrides[get_db] = _db
    yield TestClient(app, raise_server_exceptions=False)
    app.dependency_overrides.clear()


def _as(principal: dict | None) -> None:
    if principal is None:
        app.dependency_overrides.pop(get_current_user_optional, None)
        return

    async def _session():
        return dict(principal)

    app.dependency_overrides[get_current_user_optional] = _session


@pytest.fixture
def admin(client, mode):
    mode("session")
    _as(ADMIN_SESSION)
    return client


def _sql(statement: Any) -> str:
    return str(
        statement.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True})
    )


def _sql_of(clause: Any) -> str:
    return str(clause.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}))


def _where(statement: Any) -> str:
    return _sql(statement).split("WHERE")[1].split("ORDER BY")[0]


def _in_list(where: str) -> set[str]:
    inside = where.split("audit_logs.action IN (")[1].split(")")[0]
    return {part.strip().strip("'") for part in inside.split(",")}


# --- the allow-list ------------------------------------------------------------------


def test_the_allow_list_keeps_the_eighteen_and_adds_the_rest() -> None:
    from api.routes import admin_audit_logs as module
    from services.audit_log_catalog import AUDIT_ACTIONS, AUDIT_CATEGORIES

    assert isinstance(module.AUDIT_LOG_ACTIONS, frozenset)
    assert module.AUDIT_LOG_ACTIONS == frozenset(AUDIT_ACTIONS)
    assert ORIGINAL < module.AUDIT_LOG_ACTIONS
    assert set(NEW_METADATA_KEYS) <= module.AUDIT_LOG_ACTIONS
    assert module.PLAIN_VALUE_ACTIONS == PLAIN
    assert set(module.AUDIT_METADATA_KEYS) == module.AUDIT_LOG_ACTIONS
    for action, keys in {**ORIGINAL_METADATA_KEYS, **NEW_METADATA_KEYS}.items():
        assert _metadata_keys(action) == keys, action
    for action, keys in NEVER_ANSWERED.items():
        assert not keys & _metadata_keys(action), action
    assert not HASHED_VALUE_ACTIONS & module.PLAIN_VALUE_ACTIONS
    # every category has an action, every action one category
    assert {spec.category for spec in AUDIT_ACTIONS.values()} == set(AUDIT_CATEGORIES)
    assert {AUDIT_ACTIONS[a].category for a in ("audit_log_read", "access_events_read")} == {
        "audit_read"
    }
    assert AUDIT_ACTIONS["context_exported"].category == "export"


# #3168: the answered keys that hold an e-mail address (the acting admin's)
ADDRESS_KEYS = {"promoted_by", "demoted_by", "initiated_by_email", "assigned_by"}


def test_every_answered_address_key_is_rewritten_by_erasure() -> None:
    """A key that holds an address is answered only where account erasure
    rewrites it (``AUDIT_ADDRESS_METADATA_KEYS``), and the invitation
    ``target`` of rows before v0.203.0 is never answered (#3168)."""
    from services.audit_log_catalog import AUDIT_ACTIONS
    from services.erasure_details import AUDIT_ADDRESS_METADATA_KEYS

    answered = {
        (action, key)
        for action, spec in AUDIT_ACTIONS.items()
        for key in spec.metadata_keys & ADDRESS_KEYS
    }
    assert answered == {
        ("system_admin_promote", "promoted_by"),
        ("system_admin_demote", "demoted_by"),
        ("workspace_ownership_force_transfer", "initiated_by_email"),
    }
    for action, key in answered:
        assert key in AUDIT_ADDRESS_METADATA_KEYS.get(action, ()), (action, key)
    assert "target" not in AUDIT_ACTIONS["workspace_invitation_created"].metadata_keys


def test_no_listed_key_names_a_secret_an_address_or_free_text() -> None:
    """The allow-list holds ids, enums, counts, booleans and times (#3163)."""
    from api.routes.admin_audit_logs import AUDIT_METADATA_KEYS

    keys = set().union(*AUDIT_METADATA_KEYS.values())
    for forbidden in (
        "email",
        "address",
        "key_name",
        "agent_name",
        "identity_hmac",
        "hostname",
        "hostname_sha256",
        "query",
        "content",
        "token",
        "secret",
        "verdict_reference",
        "experiment_id",
        "subject_label",
        "subject_id",
        "github_username",
    ):
        assert forbidden not in keys, forbidden


def test_the_two_sleep_actions_are_the_ones_their_writers_name() -> None:
    """#2838: the read lists the actions by the writers' own constants."""
    from api.routes import admin_audit_logs as module
    from api.routes.admin_sleep import SLEEP_RUN_TRIGGER_AUDIT_ACTION
    from services.sleep.undo import SLEEP_MERGE_UNDO_AUDIT_ACTION

    assert SLEEP_RUN_TRIGGER_AUDIT_ACTION == "sleep_run_trigger"
    assert SLEEP_MERGE_UNDO_AUDIT_ACTION == "sleep_merge_undo"
    for action in (SLEEP_RUN_TRIGGER_AUDIT_ACTION, SLEEP_MERGE_UNDO_AUDIT_ACTION):
        assert action in module.AUDIT_LOG_ACTIONS
        # Their value columns are empty: ids in the metadata only.
        assert action not in module.PLAIN_VALUE_ACTIONS
    run_keys = module.AUDIT_METADATA_KEYS[SLEEP_RUN_TRIGGER_AUDIT_ACTION]
    undo_keys = module.AUDIT_METADATA_KEYS[SLEEP_MERGE_UNDO_AUDIT_ACTION]
    assert undo_keys - run_keys == {"action_id", "restored_memory_id", "winner_id"}
    # The run alone records the requested phases (#3245); the ids are shared.
    assert run_keys - undo_keys == {"phases"}


def test_the_openapi_description_names_every_action_and_its_columns() -> None:
    operation = app.openapi()["paths"][URL]["get"]
    description = operation["description"]
    for action in _listed():
        assert f"`{action}`" in description, action
    for column in ("`user_id`", "`user_email`", "`resource`", "`ip_address`", "`user_agent`"):
        assert column in description
    parameters = {p["name"]: p for p in operation["parameters"]}
    assert set(parameters) == {
        "action",
        "category",
        "user_id",
        "user_email",
        "resource",
        "from",
        "to",
        "limit",
        "before_id",
    }


# --- metadata: each listed key as stored ----------------------------------------------


def _metadata(action: str, stored: Any) -> Any:
    from api.routes.admin_audit_logs import audit_metadata_of

    return audit_metadata_of(action, stored)


@pytest.mark.parametrize("stored", [None, "text", 3, ["a"], True])
def test_metadata_that_is_not_an_object_is_null(stored: Any) -> None:
    assert _metadata("system_role_update", stored) is None


def test_metadata_keeps_the_listed_keys_with_their_stored_scalars() -> None:
    stored = {
        "actor_user_id": "1001",
        "target_user_id": "local:alice",
        "before_value": 0,
        "after_value": 2.5,
        "delta": -3,
        "reason": None,
    }
    assert _metadata("workspace_slot_bonus_update", stored) == stored
    flags = {"promoted_by": "admin@example.com", "is_initial_admin": False}
    assert _metadata("system_admin_promote", flags) == flags
    assert _metadata("signup_blocked", {}) == {}


@pytest.mark.parametrize("action", sorted(_listed()))
def test_metadata_drops_every_key_that_is_not_listed_for_the_action(action: str) -> None:
    token = _token()
    keys = _metadata_keys(action)
    listed = {key: f"value-{index}" for index, key in enumerate(sorted(keys))}
    # a key another action lists, and this one does not
    of_another_action = "provider" if "reason" in keys else "reason"
    assert of_another_action not in keys
    stored = {
        **listed,
        "added_later": token,
        "ip_address": token,
        "nested": {"inner": token},
        "items": [token],
        "deleted_data_summary": {"note": token},
        of_another_action: token,
    }
    answered = _metadata(action, stored)
    assert answered == listed
    assert token not in repr(answered)


@pytest.mark.parametrize("action", sorted(_listed()))
def test_metadata_drops_a_listed_key_that_holds_an_object_or_a_list(action: str) -> None:
    token = _token()
    stored: dict[str, Any] = {}
    for index, key in enumerate(sorted(_metadata_keys(action))):
        stored[key] = {"inner": token} if index % 2 else [token, {"inner": token}]
    answered = _metadata(action, stored)
    assert token not in repr(answered)
    # ``invitations`` stays a list (of nothing: its entries held no listed string)
    assert answered == ({"invitations": [{}]} if action == "signup_admitted" else {})


def test_metadata_plans_is_a_list_of_strings_or_dropped() -> None:
    assert _metadata("mcp_notice.created", {"text_chars": 12, "plans": ["free", "pro"]}) == {
        "text_chars": 12,
        "plans": ["free", "pro"],
    }
    assert _metadata("mcp_notice.created", {"plans": None}) == {"plans": None}
    token = _token()
    for value in (["free", 3], [["free"]], [{"name": token}], {"free": token}):
        assert _metadata("mcp_notice.created", {"text_chars": 12, "plans": value}) == {
            "text_chars": 12
        }
    # only the action that lists the key
    assert _metadata("mcp_notice.withdrawn", {"text_chars": 12, "plans": ["free"]}) == {
        "text_chars": 12
    }
    # a list under another listed key is not ``plans``
    assert _metadata("mcp_notice.created", {"starts_at": ["free"]}) == {}


def test_metadata_invitations_are_reduced_to_three_string_keys() -> None:
    token = _token()
    stored = {
        "provider": "google",
        "admission": "workspace_invitation",
        "invitation_count": 2,
        "invitations": [
            {"id": "inv_1", "workspace_id": "ws-1", "invited_by": "local:bob", "email": token},
            {"id": 17, "workspace_id": {"id": token}, "invited_by": None, "note": [token]},
            token,
            [token],
        ],
    }
    assert _metadata("signup_admitted", stored) == {
        "provider": "google",
        "admission": "workspace_invitation",
        "invitation_count": 2,
        "invitations": [
            {"id": "inv_1", "workspace_id": "ws-1", "invited_by": "local:bob"},
            {},
        ],
    }
    assert _metadata("signup_admitted", {"invitations": {"id": token}}) == {}
    # only the action that lists the key
    assert _metadata("signup_blocked", {"invitations": [{"id": "inv_1"}]}) == {}


def test_metadata_of_an_action_outside_the_list_is_empty() -> None:
    assert _metadata("not_an_action", {"provider": "google", "version": "3"}) == {}


def test_metadata_string_lists_are_answered_for_their_keys_only() -> None:
    ids = ["7d0c4c9e-0000-4000-8000-000000000001"]
    stored = {"workspace_id": "w", "path": "member_removed", "suspended_agent_ids": ids}
    assert _metadata("departed_member_credentials", stored) == stored
    assert _metadata("departed_member_credentials", {"suspended_agent_ids": [1]}) == {}
    assert _metadata("public_mcp_endpoint.text_updated", {"changed_fields": ["title"]}) == {
        "changed_fields": ["title"]
    }
    # #3357: the feeds a resume left out; no other sync action lists the key.
    assert _metadata("sync.management.resumed", {"retained_feed_ids": ids}) == {
        "retained_feed_ids": ids
    }
    assert _metadata("sync.management.stopping", {"retained_feed_ids": ids}) == {}
    assert _metadata("audit_log_read", {"actions": ["a"], "categories": None}) == {
        "actions": ["a"],
        "categories": None,
    }


def test_metadata_sleep_run_phases_is_a_list_for_the_trigger_only() -> None:
    # #3245: a one-phase run's row reads back with its phases; a full run's
    # row has no such key; the undo, which shares the id keys, never lists it.
    ids = {
        "target_user_id": "local:alice",
        "workspace_id": "5d5b1c50-4c6b-4f0e-8a41-3f0f6a7f3c02",
        "context_id": "1b2c3d4e-0000-4000-8000-000000000042",
        "report_id": "7e6d5c4b-0000-4000-8000-000000000011",
    }
    phases = {**ids, "phases": ["dedup_merge", "importance_reeval"]}
    assert _metadata("sleep_run_trigger", phases) == phases
    assert _metadata("sleep_run_trigger", ids) == ids
    assert _metadata("sleep_run_trigger", {**ids, "phases": ["dedup_merge", 3]}) == ids
    assert _metadata("sleep_merge_undo", phases) == ids


# --- the gate ------------------------------------------------------------------------


def test_session_admin_is_answered(client, mode, session) -> None:
    mode("session")
    _as(ADMIN_SESSION)
    response = client.get(URL)
    assert response.status_code == 200, response.text
    assert set(response.json()) == {"entries", "next_before_id"}


def test_session_refusals_read_nothing(client, mode, session) -> None:
    mode("session")
    _as(None)
    assert client.get(URL).status_code == 401
    _as(USER_SESSION)
    assert client.get(URL).status_code == 403
    assert session.statements == []
    assert session.added == [] and session.commits == 0


def test_off_is_an_unknown_path(client, mode, session) -> None:
    mode("off")
    _as(ADMIN_SESSION)
    response = client.get(URL)
    assert response.status_code == 404
    assert response.json() == {"error": "HTTP-404", "message": "Not Found", "details": {}}
    assert session.statements == []
    assert session.added == []


def test_service_operator_is_answered_without_a_users_lookup(client, mode, session) -> None:
    token = secrets.token_hex(32)
    mode("service", system_admin_service_token=token)
    _as(None)
    headers = {"Authorization": f"Bearer {token}", "X-Operator-Email": OPERATOR}
    with capture_logs() as logs:
        response = client.get(URL, headers=headers)
    assert response.status_code == 200, response.text
    [statement] = session.statements
    assert " users" not in _sql(statement)
    [entry] = [e for e in logs if e["event"] == "audit_logs_listed"]
    assert entry["admin_user"] == f"operator:{OPERATOR}"
    # the read's row names the operator as every admin row does
    [row] = session.added
    assert (row.user_id, row.user_email) == (f"operator:{OPERATOR}", f"operator:{OPERATOR}")
    # as every gated route: an admin session without the credential is refused
    _as(ADMIN_SESSION)
    refused = client.get(URL)
    assert refused.status_code == 401
    assert refused.json()["error"] == "SYSADMIN-002"
    assert len(session.statements) == 1


# --- validation: 422, never clamped -----------------------------------------------


@pytest.mark.parametrize(
    "query",
    [
        *(f"action={name}" for name in UNLISTED),
        "action=",
        "action=system_role_update&action=not_an_action",
        "action=system_role_update,account_erasure",
        "category=",
        "category=ADMIN",
        "category=admin,signup",
        "category=sign_ins",
        "category=admin&category=nope",
        "limit=0",
        "limit=101",
        "limit=abc",
        "before_id=0",
        "before_id=-5",
        "before_id=abc",
        # past the largest id the column holds
        "before_id=2147483648",
        "before_id=99999999999999999999",
        "user_id=",
        "user_id=" + "a" * 256,
        "user_email=",
        "user_email=" + "a" * 256,
        "resource=",
        "resource=" + "a" * 256,
        # a NUL is in no stored value and is refused before the statement
        "user_id=local:a%00b",
        "user_email=a%00@example.com",
        "resource=user:a%00",
        # a time with no UTC value inside the calendar
        "from=0001-01-01T00:00:00%2B14:00",
        "to=9999-12-31T23:59:59-12:00",
        "from=0001-01-01T00:00:00%2B00:01&to=2026-11-15T09:00:00Z",
        "from=2026-11-15T09:00:00",
        "from=2026-11-15",
        "from=1763197200",
        "from=yesterday",
        "from=",
        "to=2026-11-15T09:00:00",
        "to=1763197200",
        "to=tomorrow",
        "from=2026-11-15T09:00:01Z&to=2026-11-15T09:00:00Z",
        "from=2026-11-15T09:00:00%2B09:00&to=2026-11-14T23:59:59Z",
    ],
    ids=lambda q: q[:48],
)
def test_a_bad_query_value_is_422(admin, session, query) -> None:
    response = admin.get(f"{URL}?{query}")
    assert response.status_code == 422, response.text
    assert response.json()["error"] == "VAL-001"
    assert session.statements == []
    assert session.added == [] and session.commits == 0


def test_a_refused_value_is_not_echoed(admin) -> None:
    token = _token()
    for query in (
        f"action={token}",
        f"category={token}",
        f"from={token}",
        f"to={token}",
        f"before_id={token}",
    ):
        response = admin.get(f"{URL}?{query}")
        assert response.status_code == 422
        assert token not in response.text


def test_a_refused_request_logs_no_filter_value(admin, session) -> None:
    """A filter value beside a refused parameter reaches neither the statement nor a log line."""
    actor, address, resource = "local:" + _token(), _token() + "@example.com", "user:" + _token()
    filters = f"user_id={actor}&user_email={address}&resource={resource}"
    for bad in (
        "before_id=2147483648",
        "from=0001-01-01T00:00:00%2B14:00",
        "to=9999-12-31T23:59:59-12:00",
        "from=2026-11-15T09:00:01Z&to=2026-11-15T09:00:00Z",
        "limit=101",
        "action=not_an_action",
    ):
        with capture_logs() as logs:
            response = admin.get(f"{URL}?{filters}&{bad}")
        assert response.status_code == 422, bad
        for value in (actor, address, resource):
            assert value not in response.text, bad
            assert value not in repr(logs), bad
    with capture_logs() as logs:
        response = admin.get(f"{URL}?user_email={address}%00")
    assert response.status_code == 422
    assert address not in response.text and address not in repr(logs)
    assert session.statements == []


def test_the_action_predicate_never_names_an_action_outside_the_allow_list() -> None:
    """D2: the predicate is built in one place and holds the allow-list whatever it is handed."""
    from api.routes.admin_audit_logs import _action_predicate

    assert _in_list(_sql_of(_action_predicate(None))) == _listed()
    mixed = _action_predicate(["signup_blocked", "not_an_action", "role_assign"])
    assert _in_list(_sql_of(mixed)) == {"signup_blocked", "role_assign"}
    # only unlisted actions: a predicate that matches no row, never an absent one
    nothing = _sql_of(_action_predicate(["not_an_action"]))
    assert "audit_logs.action IN" in nothing
    assert "not_an_action" not in nothing
    for action in _listed():
        assert f"'{action}'" not in nothing
    # categories narrow; with actions, both must match
    from services.audit_log_catalog import actions_of

    assert _in_list(_sql_of(_action_predicate(None, ["signup"]))) == actions_of(["signup"])
    both = _action_predicate(["signup_blocked", "role_assign"], ["signup"])
    assert _in_list(_sql_of(both)) == {"signup_blocked"}
    none = _sql_of(_action_predicate(["role_assign"], ["signup"]))
    assert "audit_logs.action IN" in none and "role_assign" not in none


def test_the_limits_at_their_bounds_are_accepted(admin, session) -> None:
    assert admin.get(f"{URL}?before_id=2147483647").status_code == 200
    extremes = "from=0001-01-01T00:00:00Z&to=9999-12-31T23:59:59.999999Z"
    assert admin.get(f"{URL}?{extremes}").status_code == 200
    # a stored value may hold any other character: a line break, a percent sign, a space
    assert admin.get(f"{URL}?user_id=a%0Ab%25%20c").status_code == 200
    session.statements.clear()
    assert admin.get(f"{URL}?limit=1&before_id=1").status_code == 200
    assert admin.get(f"{URL}?limit=100").status_code == 200
    assert admin.get(f"{URL}?user_id={'a' * 255}").status_code == 200
    # an empty range is a range
    same = "from=2026-11-15T09:00:00Z&to=2026-11-15T09:00:00Z"
    assert admin.get(f"{URL}?{same}").status_code == 200
    statements = [_sql(statement) for statement in session.statements]
    assert "LIMIT 2" in statements[0] and "audit_logs.id < 1" in statements[0]
    assert "LIMIT 101" in statements[1]
    # the default
    session.statements.clear()
    assert admin.get(URL).status_code == 200
    assert "LIMIT 51" in _sql(session.statements[0])


# --- the statement -----------------------------------------------------------------


def test_the_statement_selects_named_columns_and_always_the_allow_list(admin, session) -> None:
    assert admin.get(URL).status_code == 200
    [statement] = session.statements
    names = {column.name for column in statement.selected_columns}
    assert names == SELECTED
    sql = _sql(statement)
    where = _where(statement)
    # without ``action``: every listed action, and only those
    assert _in_list(where) == _listed()
    assert " AND " not in where and " OR " not in where
    assert sql.split("ORDER BY")[1].split("LIMIT")[0].split() == ["audit_logs.id", "DESC"]


def test_asked_actions_narrow_the_allow_list(admin, session) -> None:
    query = "action=signup_blocked&action=mcp_notice.created&action=signup_blocked"
    assert admin.get(f"{URL}?{query}").status_code == 200
    where = _where(session.statements[0])
    assert _in_list(where) == {"signup_blocked", "mcp_notice.created"}
    assert where.count("signup_blocked") == 1  # duplicates are merged
    assert where.count("audit_logs.action") == 1


def test_the_filters_are_exact_and_combine(admin, session) -> None:
    actor, address, resource = "local:" + _token(), _token() + "_", "user:" + _token()
    response = admin.get(
        URL,
        params={
            "action": "system_role_update",
            "user_id": actor,
            "user_email": " " + address,
            "resource": resource,
            "from": "2026-11-15T09:00:00+09:00",
            "to": "2026-11-15T12:30:00.500000Z",
            "before_id": 900,
            "limit": 10,
        },
    )
    assert response.status_code == 200, response.text
    where = _where(session.statements[0])
    assert _in_list(where) == {"system_role_update"}
    # D4: the stored value, untrimmed, with no wildcard reading
    assert f"audit_logs.user_id = '{actor}'" in where
    assert f"audit_logs.user_email = ' {address}'" in where
    assert f"audit_logs.resource = '{resource}'" in where
    assert "LIKE" not in where and "lower(" not in where
    # D5: ``from`` inclusive, ``to`` exclusive, both as naive UTC
    assert "audit_logs.created_at >= '2026-11-15 00:00:00'" in where
    assert "audit_logs.created_at < '2026-11-15 12:30:00.500000'" in where
    assert "audit_logs.id < 900" in where
    assert where.count(" AND ") == 6 and " OR " not in where


@pytest.mark.parametrize(
    "query",
    [
        "user_id=x",
        "user_email=x",
        "resource=x",
        "from=2026-11-15T09:00:00Z",
        "to=2026-11-15T09:00:00Z",
        "before_id=5",
    ],
)
def test_each_filter_alone_still_carries_the_allow_list(admin, session, query) -> None:
    assert admin.get(f"{URL}?{query}").status_code == 200
    where = _where(session.statements[0])
    assert _in_list(where) == _listed()
    assert where.count(" AND ") == 1


# --- paging ------------------------------------------------------------------------


def test_next_before_id_is_the_last_answered_id_when_one_more_row_exists(admin, session) -> None:
    session.rows = [_row(row_id) for row_id in (9, 8, 7)]  # limit + 1 rows came back
    body = admin.get(f"{URL}?limit=2").json()
    assert [entry["id"] for entry in body["entries"]] == [9, 8]
    assert body["next_before_id"] == 8


def test_next_before_id_is_null_on_the_last_page(admin, session) -> None:
    session.rows = [_row(row_id) for row_id in (9, 8)]
    body = admin.get(f"{URL}?limit=2").json()
    assert [entry["id"] for entry in body["entries"]] == [9, 8]
    assert body["next_before_id"] is None
    session.rows = []
    assert admin.get(URL).json() == {"entries": [], "next_before_id": None}


# --- what an entry holds -----------------------------------------------------------


def test_an_entry_has_the_named_fields_only(admin, session) -> None:
    row = session.rows[0]
    response = admin.get(URL)
    assert response.status_code == 200, response.text
    [entry] = response.json()["entries"]
    assert set(entry) == ENTRY_KEYS
    assert entry == {
        "id": 7,
        "created_at": "2026-11-15T09:00:00Z",
        "action": "system_role_update",
        "category": "admin",
        "ip_address": row.ip_address,
        "user_agent": row.user_agent,
        "user_id": "1001",
        "user_email": "admin@example.com",
        "resource": "user:local:alice",
        "old_value": "user",
        "new_value": "read_only",
        "metadata": {
            "actor_user_id": "1001",
            "target_user_id": "local:alice",
            "old_role": "user",
            "new_role": "read_only",
        },
    }
    for name in ("_hash", "user_metadata"):
        assert name not in response.text


def test_ip_address_and_user_agent_are_answered_and_the_agent_is_cut(admin, session) -> None:
    from api.routes.admin_audit_logs import USER_AGENT_MAX_CHARS

    long_agent = "Mozilla/5.0 " + "x" * 2000
    session.rows = [
        _row(row_id=9, action="password_changed", ip_address="203.0.113.7", user_agent=long_agent),
        _row(row_id=8, action="signup_blocked", ip_address=None, user_agent=None),
    ]
    first, second = admin.get(URL).json()["entries"]
    assert first["ip_address"] == "203.0.113.7"
    assert first["user_agent"] == long_agent[:USER_AGENT_MAX_CHARS]
    assert first["category"] == "account_security"
    assert (second["ip_address"], second["user_agent"]) == (None, None)


@pytest.mark.parametrize("action", sorted(_listed()))
def test_the_value_columns_are_answered_for_the_plain_value_actions_only(
    admin, session, action
) -> None:
    old, new = _token(), _token()
    session.rows = [_row(action=action, old_value_hash=old, new_value_hash=new)]
    response = admin.get(URL)
    assert response.status_code == 200, response.text
    [entry] = response.json()["entries"]
    if action in PLAIN:
        assert (entry["old_value"], entry["new_value"]) == (old, new)
    else:
        assert (entry["old_value"], entry["new_value"]) == (None, None)
        assert old not in response.text and new not in response.text


def test_stored_metadata_is_answered_through_the_key_list(admin, session) -> None:
    token = _token()
    session.rows = [
        _row(
            action="account_erasure",
            user_metadata={
                "request_id": "r-1",
                "is_self_service": False,
                "initiated_by": "1001",
                "reason_code": "legal_order",
                "deleted_data_summary": {"note": token, "postgres": {"memories": 3}},
                "added_later": token,
            },
        ),
        _row(action="signup_blocked", user_metadata=None),
    ]
    response = admin.get(URL)
    assert response.status_code == 200, response.text
    first, second = response.json()["entries"]
    assert first["metadata"] == {
        "request_id": "r-1",
        "is_self_service": False,
        "initiated_by": "1001",
        "reason_code": "legal_order",
    }
    assert second["metadata"] is None
    assert token not in response.text
    assert "deleted_data_summary" not in response.text


# --- the log line ------------------------------------------------------------------


def test_the_log_line_names_the_caller_and_no_filter_value(admin, session) -> None:
    actor, address, resource = "local:" + _token(), _token() + "@example.com", "user:" + _token()
    with capture_logs() as logs:
        response = admin.get(
            URL,
            params={
                "action": ["signup_blocked", "account_erasure", "signup_blocked"],
                "user_id": actor,
                "user_email": address,
                "resource": resource,
                "to": "2026-11-15T12:30:00Z",
                "limit": 10,
            },
        )
    assert response.status_code == 200, response.text
    [entry] = [e for e in logs if e["event"] == "audit_logs_listed"]
    assert entry == {
        "event": "audit_logs_listed",
        "log_level": "info",
        "admin_user": "1001",
        "count": 1,
        "limit": 10,
        "actions": ["account_erasure", "signup_blocked"],
        "categories": None,
        "user_id_filter": True,
        "user_email_filter": True,
        "resource_filter": True,
        "from_set": False,
        "to_set": True,
        "before_id_set": False,
    }
    row = session.rows[0]
    for value in (actor, address, resource, row.resource, row.ip_address, row.user_agent):
        assert value not in repr(logs)

    with capture_logs() as logs:
        assert admin.get(URL).status_code == 200
    [entry] = [e for e in logs if e["event"] == "audit_logs_listed"]
    assert entry["actions"] is None
    assert [entry[key] for key in entry if key.endswith(("_filter", "_set"))] == [False] * 6


# --- the read's own row (#3163) ------------------------------------------------------


def test_each_read_stores_one_row_with_the_filters_and_no_filter_value(admin, session) -> None:
    actor, address, resource = "local:" + _token(), _token() + "@example.com", "user:" + _token()
    response = admin.get(
        URL,
        params={
            "action": ["signup_blocked", "account_erasure", "signup_blocked"],
            "category": ["signup", "account", "signup"],
            "user_id": actor,
            "user_email": address,
            "resource": resource,
            "from": "2026-11-15T09:00:00+09:00",
            "to": "2026-11-15T12:30:00Z",
            "limit": 10,
            "before_id": 900,
        },
    )
    assert response.status_code == 200, response.text
    [row] = session.added
    assert row.action == "audit_log_read"
    assert (row.user_id, row.user_email, row.resource) == (
        "1001",
        "admin@example.com",
        "audit_logs",
    )
    assert row.user_metadata == {
        "actions": ["account_erasure", "signup_blocked"],
        "categories": ["account", "signup"],
        "user_id_filter": True,
        "user_email_filter": True,
        "resource_filter": True,
        "from": "2026-11-15T00:00:00Z",
        "to": "2026-11-15T12:30:00Z",
        "limit": 10,
        "before_id": 900,
        "count": 1,
    }
    for value in (actor, address, resource):
        assert value not in repr(row.user_metadata)
    assert row.ip_address is None and row.user_agent is None
    # committed with the row added, before the answer
    assert session.added_at_commit == [1]


def test_an_unfiltered_read_stores_nulls_and_false(admin, session) -> None:
    session.rows = []
    assert admin.get(URL).status_code == 200
    [row] = session.added
    assert row.user_metadata == {
        "actions": None,
        "categories": None,
        "user_id_filter": False,
        "user_email_filter": False,
        "resource_filter": False,
        "from": None,
        "to": None,
        "limit": 50,
        "before_id": None,
        "count": 0,
    }


def test_a_read_whose_row_cannot_be_stored_answers_no_rows(admin, session) -> None:
    """Fail closed: the commit runs before the answer is built."""
    token = _token()
    session.rows = [_row(resource="user:" + token)]
    session.fail_commit = True
    response = admin.get(URL)
    assert response.status_code == 500
    assert token not in response.text
