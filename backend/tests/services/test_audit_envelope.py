"""The ``kagura-audit-event/1`` envelope (#3166): mapping, value rule, privacy.

No database: every builder takes a row-shaped object. The walks over
``backend/src`` pin the actor and resource prefixes the writers use; the
column-coverage tests fail on a model column that is neither exported nor
left out on purpose.
"""

from __future__ import annotations

import ast
import json
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest

from auth import system_admin_mode as sam
from config.settings import get_settings
from models.auth import AuditLog
from models.memory_access_event import MAE_METADATA_KEYS, MemoryAccessEvent
from models.operation_history import OperationHistory
from services import audit_envelope as env
from services.audit_log_catalog import (
    ACCESS_EVENTS_READ_ACTION,
    AUDIT_ACTIONS,
    AUDIT_EXPORT_READ_ACTION,
)
from utils.hashing import hmac_sha256_hex

SRC = Path(__file__).resolve().parents[2] / "src"

ADDRESS = "a@b.example"
OPERATOR = "operator:op@b.example"
NAME = "Alice Example"
CLI_USER = "cli:alice"
SEEDS = (ADDRESS, OPERATOR, NAME, CLI_USER)
# What must never appear in a serialized line (the hashed forms may).
FORBIDDEN = ("a@b.example", "op@b.example", "Alice Example", "Alice", "alice")


def h16(value: str) -> str:
    return hmac_sha256_hex("kagura-audit-event/1:" + value, get_settings().audit_hmac_key)[:16]


def audit_row(**overrides: Any) -> SimpleNamespace:
    values: dict[str, Any] = {
        "id": 7,
        "created_at": datetime(2026, 12, 1, 9, 30, 0, 123456),
        "user_id": "user-1",
        "user_email": "actor@b.example",
        "action": "workspace_member_added",
        "resource": "workspace:11111111-1111-1111-1111-111111111111",
        "old_value_hash": None,
        "new_value_hash": None,
        "user_metadata": None,
        "ip_address": "192.0.2.1",
        "user_agent": "Browser/1.0",
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def history_row(**overrides: Any) -> SimpleNamespace:
    values: dict[str, Any] = {
        "id": uuid4(),
        "workspace_id": uuid4(),
        "context_id": uuid4(),
        "context_private": True,
        "context_owner_id": "owner-1",
        "occurred_at": datetime(2026, 12, 1, 9, 30, tzinfo=UTC),
        "actor_user_id": "user-1",
        "subject_user_id": "user-2",
        "agent_id": uuid4(),
        "principal_kind": "api_key",
        "credential_id": "pk_public",
        "client_id": None,
        "surface": "api",
        "operation": "memory.updated",
        "target_type": "memory",
        "target_id": str(uuid4()),
        "outcome": "success",
        "count": 1,
        "changed_fields": ["summary", "tags"],
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def access_row(**overrides: Any) -> SimpleNamespace:
    values: dict[str, Any] = {
        "id": 42,
        "occurred_at": datetime(2026, 12, 1, 9, 30),
        "workspace_id": uuid4(),
        "context_id": uuid4(),
        "user_id": "user-1",
        "principal_type": "api_key",
        "api_key_prefix": "kmc_abcd",
        "agent_id": uuid4(),
        "session_id": "session Alice Example",
        "run_id": "run a@b.example",
        "trace_id": "0" * 32,
        "span_id": "1" * 16,
        "surface": "mcp",
        "operation": "recall",
        "outcome": "success",
        "policy_decision": "allowed",
        "policy_revision_id": None,
        "memory_id": None,
        "result_count": 3,
        "latency_ms": 12,
        "query_hash": "f" * 64,
        "event_metadata": None,
        # #3165 person columns (NULL on rows written before f82_3165)
        "credential_id": None,
        "client_id": None,
        "auth_session_ref": None,
        "context_private": None,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def line(event: dict[str, Any]) -> str:
    return json.dumps(event, separators=(",", ":"))


# --- the value rule ----------------------------------------------------------------------


class TestValueRule:
    def test_operator_address_is_hashed(self) -> None:
        assert env.value_rule(OPERATOR) == "h:" + h16("op@b.example")

    def test_operator_pseudonym_is_the_address_pseudonym(self) -> None:
        # One person, one pseudonym: ``operator:<address>`` in service mode and
        # the bare address in session mode (as ``operator_address`` compares).
        assert env.value_rule(OPERATOR) == env.value_rule("op@b.example")

    def test_no_value_leaves_in_the_reserved_operator_namespace(self) -> None:
        # ``operator:`` ids are minted only by ``auth.system_admin_mode``; an
        # export line must not carry a value that reads as one.
        for value in (OPERATOR, "operator:", "operator:x", "operator:h:abc", CLI_USER, ADDRESS):
            assert not env.value_rule(value).startswith(sam.RESERVED_USER_ID_PREFIXES), value
            ruled = env.id_value(value)
            assert ruled is None or not ruled.startswith(sam.RESERVED_USER_ID_PREFIXES), value

    def test_os_user_is_hashed_known_cli_actor_kept(self) -> None:
        assert env.value_rule(CLI_USER) == "cli:h:" + h16("alice")
        assert env.value_rule("cli:audit-export") == "cli:audit-export"
        assert env.value_rule("cli:transfer_context_creator") == "cli:transfer_context_creator"
        assert env.value_rule("cli:public-mcp-domains") == "cli:public-mcp-domains"

    def test_any_address_is_hashed(self) -> None:
        assert env.value_rule(ADDRESS) == "h:" + h16(ADDRESS)
        assert env.value_rule("user:a@b.example") == "h:" + h16("user:a@b.example")

    def test_pseudonym_never_matches_a_query_hash(self) -> None:
        # ``memory_access_event_writer`` stores HMAC(query) under the same key as
        # ``query_hash``; a search for an address must not reveal whose ``h:`` id
        # it is, so the pseudonym is domain-separated.
        query_hash = hmac_sha256_hex(ADDRESS, get_settings().audit_hmac_key)
        pseudonym = env.value_rule(ADDRESS).removeprefix("h:")
        assert len(pseudonym) == 16
        assert not query_hash.startswith(pseudonym)
        assert env.hmac16(ADDRESS) != query_hash[:16]

    def test_other_values_unchanged(self) -> None:
        assert env.value_rule("google-123") == "google-123"
        assert env.value_rule("system:capacity-purge") == "system:capacity-purge"

    def test_id_value_drops_names_and_long_values(self) -> None:
        assert env.id_value(NAME) is None
        assert env.id_value("x" * 256) is None
        assert env.id_value("") is None
        assert env.id_value(5) == "5"
        assert env.id_value(True) is None

    @pytest.mark.parametrize(
        ("stored", "kind"),
        [
            (OPERATOR, "operator"),
            ("system", "system"),
            ("system:sync-audit", "system"),
            ("service:billing-publisher", "system"),
            ("audit_reader:0", "audit_reader"),
            ("cli", "cli"),
            ("cli:alice", "cli"),
            (None, "unknown"),
            ("", "unknown"),
            ("google-123", "user"),
            ("anonymous", "anonymous"),
            (ADDRESS, "user"),
        ],
    )
    def test_actor_kinds(self, stored: str | None, kind: str) -> None:
        assert env.actor_of(stored)["kind"] == kind

    def test_kinds(self) -> None:
        assert env.kind_value("enum", "Admin") is None
        assert env.kind_value("enum", "member") == "member"
        assert env.kind_value("int", True) is None
        assert env.kind_value("int", 3) == 3
        assert env.kind_value("id", 12) == 12
        assert env.kind_value("id", True) is None
        assert env.kind_value("id", 1.5) is None
        assert env.kind_value("bool", 1) is None
        assert env.kind_value("time", "2026-12-01T00:00:00Z") == "2026-12-01T00:00:00Z"
        assert env.kind_value("time", "yesterday") is None
        assert env.kind_value("id_list", ["a", NAME, ADDRESS, 3]) == ["a", "h:" + h16(ADDRESS)]
        # a stored list is exported whole (PR #3181 review: a departure
        # affecting 40 agents names all 40)
        assert env.kind_value("id_list", [str(i) for i in range(50)]) == [str(i) for i in range(50)]


# --- the allow-lists ----------------------------------------------------------------------


class TestAllowLists:
    def test_every_catalog_action_is_listed(self) -> None:
        assert set(env.ENVELOPE_METADATA_KEYS) == set(AUDIT_ACTIONS)

    @pytest.mark.parametrize("action", sorted(AUDIT_ACTIONS))
    def test_keys_are_a_subset_of_the_catalog(self, action: str) -> None:
        keys = set(env.ENVELOPE_METADATA_KEYS[action])
        assert keys <= AUDIT_ACTIONS[action].metadata_keys
        assert not keys & env.ENVELOPE_DROPPED_KEYS
        assert set(env.ENVELOPE_METADATA_KEYS[action].values()) <= env.KINDS

    def test_access_event_metadata_kinds(self) -> None:
        assert set(MAE_METADATA_KEYS.values()) <= env.KINDS

    @pytest.mark.parametrize("action", sorted(env.CLOSED_VALUE_KEYS))
    def test_closed_value_keys_are_answered_by_the_catalog(self, action: str) -> None:
        keys = set(env.CLOSED_VALUE_KEYS[action])
        assert keys <= AUDIT_ACTIONS[action].metadata_keys
        assert not keys & set(env.ENVELOPE_METADATA_KEYS[action])

    def test_access_events_read_exports_no_user_filter_hash(self) -> None:
        """#3165: the reader's own audit row keeps the keyed hash of its
        ``user_id`` filter for operator SQL; the export carries the boolean only."""
        event = env.audit_log_event(
            audit_row(
                action=ACCESS_EVENTS_READ_ACTION,
                resource="memory_access_events",
                user_metadata={
                    "workspace_id": "11111111-1111-1111-1111-111111111111",
                    "operation": "recall",
                    "surface": "mcp",
                    "since": "2026-12-01T00:00:00Z",
                    "until": "2026-12-08T00:00:00Z",
                    "limit": 50,
                    "count": 3,
                    "cursor_set": False,
                    "user_id_filter": True,
                    "user_id_filter_hash": "0123456789abcdef0123456789abcdef",
                },
            )
        )
        assert "0123456789abcdef0123456789abcdef" not in line(event)
        assert "user_id_filter_hash" not in env.ENVELOPE_METADATA_KEYS[ACCESS_EVENTS_READ_ACTION]
        assert event["category"] == "audit_read"

    def test_export_read_action_is_in_the_catalog(self) -> None:
        spec = AUDIT_ACTIONS[AUDIT_EXPORT_READ_ACTION]
        assert spec.category == "audit_read"


# --- mapping --------------------------------------------------------------------------------


class TestAuditLogMapping:
    def test_member_added(self) -> None:
        ws = "11111111-1111-1111-1111-111111111111"
        event = env.audit_log_event(
            audit_row(
                user_metadata={
                    "workspace_id": ws,
                    "target": "user-2",
                    "via": "api_key",
                    "key_prefix": "kmc_abcd",
                    "role": "member",
                    "context_count": 2,
                    "extra": "not listed",
                }
            )
        )
        assert event["schema"] == "kagura-audit-event/1"
        assert event["trail"] == "audit_logs"
        assert event["id"] == "7"
        assert event["occurred_at"] == "2026-12-01T09:30:00.123456Z"
        assert event["workspace_id"] == ws
        assert event["actor"] == {"kind": "user", "id": "user-1"}
        assert event["credential"] == {
            "kind": "api_key",
            "id": "kmc_abcd",
            "client_id": None,
            "agent_id": None,
        }
        assert event["target"] == {
            "type": "workspace",
            "id": ws,
            "context_id": None,
            "memory_id": None,
        }
        assert event["operation"] == "workspace_member_added"
        assert event["category"] == "workspace_membership"
        assert event["outcome"] is None and event["surface"] is None
        assert event["details"] == {
            "workspace_id": ws,
            "target": "user-2",
            "via": "api_key",
            "key_prefix": "kmc_abcd",
            "role": "member",
            "context_count": 2,
        }
        env.AuditEvent.model_validate(event)

    def test_sleep_run_phases_are_exported_for_the_trigger_only(self) -> None:
        # #3245: the requested phases of a one-phase run; a full run has none,
        # and the undo, which shares the id keys, never exports the key.
        ids = {
            "target_user_id": "local:alice",
            "workspace_id": str(uuid4()),
            "context_id": str(uuid4()),
            "report_id": str(uuid4()),
        }
        phases = ["dedup_merge", "importance_reeval"]

        def details(action: str, metadata: dict[str, Any]) -> dict[str, Any]:
            row = audit_row(action=action, resource="context:x", user_metadata=metadata)
            return env.audit_log_event(row)["details"]

        assert details("sleep_run_trigger", {**ids, "phases": phases}) == {
            **ids,
            "phases": phases,
        }
        assert details("sleep_run_trigger", ids) == ids
        assert "phases" not in details("sleep_merge_undo", {**ids, "phases": phases})

    def test_plain_values_only_for_plain_value_actions(self) -> None:
        plain = env.audit_log_event(
            audit_row(
                action="system_role_update",
                resource="user:user-2",
                old_value_hash="user",
                new_value_hash="admin",
            )
        )
        assert plain["details"]["old_value"] == "user"
        assert plain["details"]["new_value"] == "admin"
        hashed = env.audit_log_event(
            audit_row(action="oauth_user_email_synced", old_value_hash="a" * 64)
        )
        assert "old_value" not in hashed["details"]

    def test_context_target(self) -> None:
        ctx = str(uuid4())
        event = env.audit_log_event(
            audit_row(action="context_exported", resource=f"context:{ctx}", user_metadata={})
        )
        assert event["target"]["type"] == "context"
        assert event["target"]["context_id"] == ctx

    @pytest.mark.parametrize(
        ("resource", "expected"),
        [
            ("sync:abc", {"type": "sync", "id": "abc"}),
            ("sync-workspace:w1", {"type": "sync-workspace", "id": "w1"}),
            ("sync-service:s1", {"type": "sync-service", "id": "s1"}),
            ("sync-denial", {"type": "sync-denial", "id": None}),
            ("bm25_drift_log:5", {"type": "bm25_drift_log", "id": "5"}),
            ("audit_logs", {"type": "audit_logs", "id": None}),
            ("audit_export:audit_logs", {"type": "audit_export", "id": "audit_logs"}),
            ("user_pseudonym:abcd", {"type": "user_pseudonym", "id": "abcd"}),
            ("user:a@b.example", {"type": "user", "id": "h:" + h16(ADDRESS)}),
            ("unknown:thing", {"type": None, "id": None}),
            ("free text", {"type": None, "id": None}),
        ],
    )
    def test_resource_types(self, resource: str, expected: dict[str, Any]) -> None:
        assert env.resource_target(resource) == expected

    def test_unknown_via_is_unknown_credential(self) -> None:
        event = env.audit_log_event(
            audit_row(action="agent_registered", user_metadata={"via": "mcp"})
        )
        assert event["credential"]["kind"] == "unknown"


class TestSignInRows:
    """#3164: sign-in rows carry ids, enum values and the window; never the
    identifier hash, the address, the IP address or the user agent."""

    def test_anonymous_failure(self) -> None:
        identifier_hash = "ab" * 32
        event = env.audit_log_event(
            audit_row(
                action="sign_in_failed",
                user_id="anonymous",
                user_email="self-service",
                resource="sign_in:password",
                new_value_hash=identifier_hash,
                user_metadata={
                    "method": "password",
                    "reason": "invalid_credentials",
                    "count": 3,
                    "window_start": "2026-12-01T09:30:00Z",
                    "last_at": "2026-12-01T09:31:00Z",
                },
                ip_address="192.0.2.1",
                user_agent="Browser/1.0",
            )
        )
        assert event["actor"] == {"kind": "anonymous", "id": None}
        assert event["target"]["type"] == "sign_in"
        assert event["target"]["id"] == "password"
        assert event["category"] == "sign_in"
        assert event["details"] == {
            "method": "password",
            "reason": "invalid_credentials",
            "count": 3,
            "window_start": "2026-12-01T09:30:00Z",
            "last_at": "2026-12-01T09:31:00Z",
        }
        serialized = line(event)
        for left_out in (identifier_hash, "self-service", "192.0.2.1", "Browser/1.0"):
            assert left_out not in serialized
        env.AuditEvent.model_validate(event)

    def test_reason_outside_the_vocabulary_is_dropped(self) -> None:
        event = env.audit_log_event(
            audit_row(
                action="sign_in_failed",
                resource="sign_in:password",
                user_metadata={"method": "password", "reason": "typed by someone"},
            )
        )
        assert "reason" not in event["details"]

    def test_reason_only_for_failed_sign_ins(self) -> None:
        event = env.audit_log_event(
            audit_row(action="account_erasure", user_metadata={"reason": "invalid_credentials"})
        )
        assert "reason" not in event["details"]

    def test_account_success(self) -> None:
        event = env.audit_log_event(
            audit_row(
                action="sign_in_succeeded",
                user_id="google-123",
                user_email="self-service",
                resource="sign_in:device_flow",
                user_metadata={"method": "device_flow", "client_id": "client-1", "held": True},
            )
        )
        assert event["actor"] == {"kind": "user", "id": "google-123"}
        assert event["details"] == {"method": "device_flow", "client_id": "client-1", "held": True}

    def test_token_issued_targets_the_client(self) -> None:
        event = env.audit_log_event(
            audit_row(
                action="oauth_token_issued",
                user_id="google-123",
                resource="oauth_client:client-1",
                user_metadata={"client_id": "client-1", "grant_type": "refresh_token"},
            )
        )
        assert event["target"]["type"] == "oauth_client"
        assert event["target"]["id"] == "client-1"
        assert event["details"] == {"client_id": "client-1", "grant_type": "refresh_token"}

    def test_rejected_credential(self) -> None:
        credential_hash = "cd" * 32
        event = env.audit_log_event(
            audit_row(
                action="credential_rejected",
                user_id="anonymous",
                resource="credential:api_key",
                new_value_hash=credential_hash,
                user_metadata={
                    "method": "api_key",
                    "surface": "mcp",
                    "count": 1,
                    "window_start": "2026-12-01T09:30:00Z",
                    "last_at": "2026-12-01T09:30:00Z",
                    "overflow": True,
                },
            )
        )
        assert event["actor"]["kind"] == "anonymous"
        assert event["target"]["type"] == "credential"
        assert event["target"]["id"] == "api_key"
        assert event["details"]["surface"] == "mcp"
        assert event["details"]["overflow"] is True
        assert credential_hash not in line(event)


class TestRoleActions:
    """Promote, demote and role assignment store the target in ``user_id``."""

    @pytest.mark.parametrize("action", sorted(env.ACTOR_FROM_EMAIL_ACTIONS))
    def test_admin_address_is_the_actor(self, action: str) -> None:
        event = env.audit_log_event(
            audit_row(
                action=action, user_id="target-1", user_email=ADDRESS, resource=f"user:{ADDRESS}"
            )
        )
        assert event["actor"] == {"kind": "user", "id": "h:" + h16(ADDRESS)}
        assert event["target"]["type"] == "user"
        assert event["target"]["id"] == "target-1"
        assert ADDRESS not in line(event)

    def test_operator_actor(self) -> None:
        event = env.audit_log_event(
            audit_row(action="system_admin_promote", user_id="target-1", user_email=OPERATOR)
        )
        assert event["actor"] == {"kind": "operator", "id": "h:" + h16("op@b.example")}
        assert "operator:" not in line(event)

    def test_system_actor(self) -> None:
        event = env.audit_log_event(
            audit_row(action="role_assign", user_id="target-1", user_email="system")
        )
        assert event["actor"] == {"kind": "system", "id": "system"}


class TestOperationHistoryMapping:
    def test_fields(self) -> None:
        row = history_row()
        event = env.operation_history_event(row)
        assert event["trail"] == "operation_history"
        assert event["id"] == str(row.id)
        assert event["occurred_at"] == "2026-12-01T09:30:00Z"
        assert event["workspace_id"] == str(row.workspace_id)
        assert event["actor"] == {"kind": "user", "id": "user-1"}
        assert event["credential"] == {
            "kind": "api_key",
            "id": "pk_public",
            "client_id": None,
            "agent_id": str(row.agent_id),
        }
        assert event["target"] == {
            "type": "memory",
            "id": row.target_id,
            "context_id": str(row.context_id),
            "memory_id": row.target_id,
        }
        assert event["category"] == "memory"
        assert event["outcome"] == "success" and event["surface"] == "api"
        assert event["details"] == {
            "count": 1,
            "changed_fields": ["summary", "tags"],
            "subject_user_id": "user-2",
            "context_private": True,
        }
        assert "owner-1" not in line(event)
        env.AuditEvent.model_validate(event)

    @pytest.mark.parametrize("kind", ["operator", "system"])
    def test_operator_and_system_rows_have_no_actor_id(self, kind: str) -> None:
        event = env.operation_history_event(
            history_row(principal_kind=kind, actor_user_id="operator:op@b.example")
        )
        assert event["actor"] == {"kind": kind, "id": None}

    def test_no_actor_is_unknown(self) -> None:
        event = env.operation_history_event(
            history_row(principal_kind="unknown", actor_user_id=None)
        )
        assert event["actor"] == {"kind": "unknown", "id": None}


class TestAccessEventDenyRows:
    """#3165 deny rows: what the caller named and the access, the cap marker,
    and never a memory's own context next to the memory id."""

    def test_memory_deny_drops_a_stored_context_claim(self) -> None:
        # Rows written before v0.204.0 (agent gate rows) may hold the memory's
        # context, read from the database: the export leaves it out.
        mid, ctx = str(uuid4()), str(uuid4())
        row = access_row(
            outcome="denied",
            policy_decision="binding_denied",
            context_id=None,
            event_metadata={
                "requested_memory_id": mid,
                "requested_context_id": ctx,
                "access": "read",
            },
        )
        event = env.access_event_event(row, include_query_hash=False)
        assert event["details"]["metadata"] == {"requested_memory_id": mid, "access": "read"}
        assert ctx not in line(event)

    def test_context_deny_keeps_the_named_context(self) -> None:
        ctx = str(uuid4())
        row = access_row(
            outcome="denied",
            context_id=None,
            event_metadata={"requested_context_id": ctx, "access": "write"},
        )
        event = env.access_event_event(row, include_query_hash=False)
        assert event["details"]["metadata"] == {"requested_context_id": ctx, "access": "write"}

    def test_cap_marker_is_exported(self) -> None:
        row = access_row(
            outcome="denied",
            event_metadata={
                "requested_memory_id": str(uuid4()),
                "access": "write",
                "deny_rows_capped": True,
            },
        )
        metadata = env.access_event_event(row, include_query_hash=False)["details"]["metadata"]
        assert metadata["deny_rows_capped"] is True

    async def test_the_writers_deny_keys_are_known(self) -> None:
        """Every key the deny writers store is an export key: the request
        deny (memory and context), the cap marker and the binding gate."""
        from unittest.mock import AsyncMock, MagicMock, patch

        from auth.agent_scope import AgentScope, set_agent_scope
        from services import memory_access_event_writer as writer
        from services.agent_binding_service import AgentBindingService

        stored: list[dict[str, Any]] = []

        async def capture(**kw: Any) -> None:
            stored.append(kw.get("event_metadata") or {})

        scope = AgentScope(agent_id=uuid4(), enforcement_mode="enforce", workspace_id=uuid4())
        set_agent_scope(scope)
        try:
            with patch.object(writer, "_record_or_log_gap", capture):
                for kw in ({"memory_id": uuid4()}, {"context_id": uuid4()}):
                    writer.reset_request_deny_claim()
                    await writer.emit_request_deny("forget", "u", access="write", **kw)
                writer.reset_request_deny_claim()
                with patch.object(writer, "_deny_cap", return_value="write_capped"):
                    await writer.emit_request_deny("forget", "u", access="write", memory_id=uuid4())
                no_binding = MagicMock()
                no_binding.scalar_one_or_none.return_value = None
                db = MagicMock()
                db.execute = AsyncMock(return_value=no_binding)
                for memory_id in (None, uuid4()):
                    writer.reset_request_deny_claim()
                    await AgentBindingService(db).evaluate_context_access(
                        scope,
                        uuid4(),
                        "read",
                        operation="reference",
                        user_id="u",
                        requested_memory_id=memory_id,
                    )
        finally:
            set_agent_scope(None)
            writer.clear_deny_state()
        keys = {key for metadata in stored for key in metadata}
        assert "deny_rows_capped" in keys
        assert keys <= set(MAE_METADATA_KEYS), keys - set(MAE_METADATA_KEYS)


class TestAccessEventLaneRows:
    """#3165 (PR 2): the read-lane and cross-context recall rows export whole."""

    def test_lane_rows_are_exported(self) -> None:
        row = access_row(
            operation="bootstrap",
            event_metadata={
                "lane": "session_bootstrap",
                "pinned_count": 2,
                "upcoming_count": 0,
                "changes_count": 5,
            },
        )
        metadata = env.access_event_event(row, include_query_hash=False)["details"]["metadata"]
        assert metadata == {
            "lane": "session_bootstrap",
            "pinned_count": 2,
            "upcoming_count": 0,
            "changes_count": 5,
        }

    def test_list_and_cross_context_keys_are_exported(self) -> None:
        mid = str(uuid4())
        row = access_row(
            operation="list",
            event_metadata={"lane": "memory_list", "has_q": True, "q": "a guess"},
        )
        metadata = env.access_event_event(row, include_query_hash=False)["details"]["metadata"]
        assert metadata == {"lane": "memory_list", "has_q": True}
        row = access_row(
            event_metadata={
                "content_memory_ids": [mid],
                "content_count": 1,
                "cross_context_count": 3,
            }
        )
        metadata = env.access_event_event(row, include_query_hash=False)["details"]["metadata"]
        assert metadata["cross_context_count"] == 3

    async def test_the_lane_writers_keys_are_known(self) -> None:
        """Every key a lane emit or the per-context recall rows store is an export key."""
        from unittest.mock import patch

        from services import memory_access_event_writer as writer
        from services.memory_service import _recall_audit_metadata

        stored: list[dict[str, Any]] = []

        async def capture(**kw: Any) -> None:
            stored.append(kw.get("event_metadata") or {})
            for more in kw.get("more_contexts") or ():
                stored.append(more.event_metadata or {})

        from auth.history_principal import set_history_principal

        set_history_principal("session", session_ref="s" * 32)
        try:
            with (
                patch.object(writer, "_record_or_log_gap", capture),
                patch.object(writer, "people_level", return_value="all"),
            ):
                for lane, extra in (
                    ("memory_list", {"has_q": True}),
                    ("memory_list_all", None),
                    ("graph", None),
                    (
                        "session_bootstrap",
                        {"pinned_count": 1, "upcoming_count": 1, "changes_count": 1},
                    ),
                ):
                    await writer.emit_read_success(
                        "list",
                        workspace_id=uuid4(),
                        user_id="u",
                        context_id=uuid4(),
                        result_count=1,
                        lane=lane,
                        extra=extra,
                    )
        finally:
            set_history_principal()
        stored.append({**(_recall_audit_metadata([], 2) or {}), "cross_context_count": 2})
        keys = {key for metadata in stored for key in metadata}
        assert {"lane", "has_q", "pinned_count", "cross_context_count"} <= keys
        assert keys <= set(MAE_METADATA_KEYS), keys - set(MAE_METADATA_KEYS)


class TestAccessEventMapping:
    def test_fields(self) -> None:
        row = access_row(
            event_metadata={
                "content_memory_ids": ["m1", "m2"],
                "content_count": 2,
                "query": "what Alice Example said",
            }
        )
        event = env.access_event_event(row, include_query_hash=True)
        assert event["trail"] == "access_events"
        assert event["id"] == "42"
        assert event["occurred_at"] == "2026-12-01T09:30:00Z"
        assert event["actor"] == {"kind": "user", "id": "user-1"}
        assert event["credential"] == {
            "kind": "api_key",
            "id": "kmc_abcd",
            "client_id": None,
            "agent_id": str(row.agent_id),
        }
        assert event["target"] == {
            "type": "context",
            "id": str(row.context_id),
            "context_id": str(row.context_id),
            "memory_id": None,
        }
        assert event["category"] == "memory_access"
        assert event["details"] == {
            "policy_decision": "allowed",
            "result_count": 3,
            "latency_ms": 12,
            "trace_id": "0" * 32,
            "span_id": "1" * 16,
            "query_hash": "f" * 64,
            "metadata": {"content_memory_ids": ["m1", "m2"], "content_count": 2},
        }
        serialized = line(event)
        for forbidden in ("session", "Alice", "a@b.example"):
            assert forbidden not in serialized
        env.AuditEvent.model_validate(event)

    def test_person_columns(self) -> None:
        """#3165: the key's public id is the credential id (as in operation
        history), the prefix moves to details; the OAuth client and the private
        flag are carried; the browser session ref never is."""
        row = access_row(
            principal_type="session",
            credential_id="pk_0123456789abcdef",
            client_id="claude-desktop",
            auth_session_ref="a" * 32,
            context_private=True,
        )
        event = env.access_event_event(row, include_query_hash=False)
        assert event["credential"] == {
            "kind": "session",
            "id": "pk_0123456789abcdef",
            "client_id": "claude-desktop",
            "agent_id": str(row.agent_id),
        }
        assert event["details"]["api_key_prefix"] == "kmc_abcd"
        assert event["details"]["context_private"] is True
        assert "a" * 32 not in line(event)
        env.AuditEvent.model_validate(event)

    def test_rows_before_f82_keep_the_prefix_as_credential_id(self) -> None:
        event = env.access_event_event(access_row(), include_query_hash=False)
        assert event["credential"]["id"] == "kmc_abcd"
        assert event["credential"]["client_id"] is None
        assert "context_private" not in event["details"]

    def test_context_private_false_is_kept(self) -> None:
        event = env.access_event_event(access_row(context_private=False), include_query_hash=False)
        assert event["details"]["context_private"] is False

    def test_query_hash_only_when_asked(self) -> None:
        event = env.access_event_event(access_row(), include_query_hash=False)
        assert "query_hash" not in event["details"]

    def test_memory_target(self) -> None:
        memory = uuid4()
        event = env.access_event_event(access_row(memory_id=memory), include_query_hash=False)
        assert event["target"]["type"] == "memory"
        assert event["target"]["id"] == str(memory)


# --- privacy walk -----------------------------------------------------------------------------


def _seeded(kind: str, seed: str) -> Any:
    return [seed] if kind == "id_list" else seed


class TestPrivacyWalk:
    """No seeded address, operator address, name or OS user leaves in a line."""

    @pytest.mark.parametrize("action", sorted(AUDIT_ACTIONS))
    @pytest.mark.parametrize("seed", SEEDS)
    def test_every_allowed_key(self, action: str, seed: str) -> None:
        kinds = env.ENVELOPE_METADATA_KEYS[action]
        metadata = {key: _seeded(kind, seed) for key, kind in kinds.items()}
        # the keys the envelope drops, with the seed too
        metadata.update(dict.fromkeys(env.ENVELOPE_DROPPED_KEYS, seed))
        row = audit_row(
            action=action,
            user_id=seed,
            user_email=seed,
            resource=f"user:{seed}",
            old_value_hash=seed,
            new_value_hash=seed,
            user_metadata=metadata,
            ip_address="192.0.2.1",
            user_agent=NAME,
        )
        serialized = line(env.audit_log_event(row))
        for forbidden in FORBIDDEN:
            assert forbidden not in serialized, (action, seed, forbidden)
        assert "192.0.2.1" not in serialized

    @pytest.mark.parametrize("seed", SEEDS)
    def test_operation_history(self, seed: str) -> None:
        row = history_row(
            actor_user_id=seed,
            subject_user_id=seed,
            target_id=seed,
            credential_id=seed,
            client_id=seed,
            changed_fields=[seed],
            context_owner_id=seed,
        )
        serialized = line(env.operation_history_event(row))
        for forbidden in FORBIDDEN:
            assert forbidden not in serialized, (seed, forbidden)

    @pytest.mark.parametrize("seed", SEEDS)
    def test_access_events(self, seed: str) -> None:
        row = access_row(
            user_id=seed,
            api_key_prefix=seed,
            session_id=seed,
            run_id=seed,
            trace_id=seed,
            credential_id=seed,
            client_id=seed,
            auth_session_ref=seed,
            event_metadata={
                **{key: _seeded(kind, seed) for key, kind in MAE_METADATA_KEYS.items()},
                "note": seed,
            },
        )
        serialized = line(env.access_event_event(row, include_query_hash=True))
        for forbidden in FORBIDDEN:
            assert forbidden not in serialized, (seed, forbidden)


# --- column coverage ------------------------------------------------------------------------


class _Recorder:
    """A row that records which attributes the builder reads."""

    def __init__(self, row: SimpleNamespace) -> None:
        object.__setattr__(self, "_row", row)
        object.__setattr__(self, "read", set())

    def __getattr__(self, name: str) -> Any:
        self.read.add(name)
        return getattr(self._row, name)


@pytest.mark.parametrize(
    ("model", "mapped", "left_out"),
    [
        (AuditLog, env.AUDIT_LOG_COLUMNS_MAPPED, env.AUDIT_LOG_COLUMNS_LEFT_OUT),
        (
            OperationHistory,
            env.OPERATION_HISTORY_COLUMNS_MAPPED,
            env.OPERATION_HISTORY_COLUMNS_LEFT_OUT,
        ),
        (MemoryAccessEvent, env.ACCESS_EVENT_COLUMNS_MAPPED, env.ACCESS_EVENT_COLUMNS_LEFT_OUT),
    ],
)
def test_every_column_is_mapped_or_left_out(model: Any, mapped: Any, left_out: Any) -> None:
    columns = set(model.__table__.c.keys())
    assert not mapped & left_out
    assert mapped | left_out == columns, (
        "map the new column in services/audit_envelope.py or list it as left out: "
        f"{sorted(columns - (mapped | left_out))}"
    )


def test_builders_read_exactly_the_mapped_columns() -> None:
    audit_read: set[str] = set()
    for action in ("system_role_update", "system_admin_promote"):
        recorder = _Recorder(audit_row(action=action))
        env.audit_log_event(recorder)
        audit_read |= recorder.read
    assert audit_read == env.AUDIT_LOG_COLUMNS_MAPPED

    recorder = _Recorder(history_row())
    env.operation_history_event(recorder)
    assert recorder.read == env.OPERATION_HISTORY_COLUMNS_MAPPED

    recorder = _Recorder(access_row())
    env.access_event_event(recorder, include_query_hash=True)
    assert recorder.read == env.ACCESS_EVENT_COLUMNS_MAPPED


# --- writer walks --------------------------------------------------------------------------


def _module_strings() -> dict[str, str]:
    """Module-level string constants of ``backend/src`` by name (for f-string prefixes)."""
    found: dict[str, str] = {}
    for path in SRC.rglob("*.py"):
        for stmt in ast.parse(path.read_text()).body:
            if (
                isinstance(stmt, ast.Assign)
                and isinstance(stmt.value, ast.Constant)
                and isinstance(stmt.value.value, str)
            ):
                for target in stmt.targets:
                    if isinstance(target, ast.Name):
                        found[target.id] = stmt.value.value
    return found


def _audit_log_keywords(name: str) -> list[tuple[str, int, ast.expr]]:
    sites = []
    for path in SRC.rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text())):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            is_audit = (isinstance(func, ast.Name) and func.id == "AuditLog") or (
                isinstance(func, ast.Attribute) and func.attr == "AuditLog"
            )
            if not is_audit:
                continue
            for kw in node.keywords:
                if kw.arg == name:
                    sites.append((str(path.relative_to(SRC)), node.lineno, kw.value))
    return sites


def _literal_prefix(value: ast.expr, constants: dict[str, str]) -> str | None:
    """The literal text a value starts with (a literal or an f-string), or None."""
    if isinstance(value, ast.Constant) and isinstance(value.value, str):
        return value.value
    if isinstance(value, ast.JoinedStr) and value.values:
        first = value.values[0]
        if isinstance(first, ast.Constant) and isinstance(first.value, str):
            return first.value
        if (
            isinstance(first, ast.FormattedValue)
            and isinstance(first.value, ast.Name)
            and first.value.id in constants
        ):
            return constants[first.value.id]
    return None


def test_resource_prefixes_of_the_writers_are_known() -> None:
    constants = _module_strings()
    sites = _audit_log_keywords("resource")
    assert sites, "the walk found no AuditLog(resource=...)"
    unknown = []
    for module, lineno, value in sites:
        prefix = _literal_prefix(value, constants)
        if prefix is None:
            continue
        if ":" not in prefix:
            if isinstance(value, ast.Constant) and prefix not in env.WHOLE_RESOURCES:
                unknown.append((module, lineno, prefix))
            continue
        head = prefix.split(":", 1)[0]
        if head not in env.RESOURCE_TYPES | env.RESOURCE_PREFIXES_LEFT_OUT:
            unknown.append((module, lineno, head))
    assert not unknown, f"add to RESOURCE_TYPES or RESOURCE_PREFIXES_LEFT_OUT: {unknown}"


def test_literal_actor_prefixes_of_the_writers_are_known() -> None:
    constants = _module_strings()
    unknown = []
    for module, lineno, value in _audit_log_keywords("user_id"):
        prefix = _literal_prefix(value, constants)
        if prefix is None:
            continue
        if not prefix.startswith(env.NON_ACCOUNT_ACTOR_PREFIXES + env.ACCOUNT_ID_PREFIXES):
            unknown.append((module, lineno, prefix))
    assert not unknown, f"add to NON_ACCOUNT_ACTOR_PREFIXES: {unknown}"


def test_fixed_cli_actors_stay_readable() -> None:
    """Every ``cli:<name>`` constant of ``backend/src`` is a known CLI actor."""
    constants = _module_strings()
    fixed = {value[len("cli:") :] for value in constants.values() if value.startswith("cli:")}
    assert fixed <= env.KNOWN_CLI_ACTORS, fixed - env.KNOWN_CLI_ACTORS


def test_export_read_row_stores_no_subject_id() -> None:
    """The ``audit_export_read`` row names its actor only in the actor columns
    (which erasure rewrites); none of its metadata keys holds an account id."""
    from services.erasure_details import AUDIT_ADDRESS_METADATA_KEYS, AUDIT_SUBJECT_METADATA_KEYS

    keys = AUDIT_ACTIONS[AUDIT_EXPORT_READ_ACTION].metadata_keys
    assert not keys & set(AUDIT_SUBJECT_METADATA_KEYS)
    assert AUDIT_EXPORT_READ_ACTION not in AUDIT_ADDRESS_METADATA_KEYS
