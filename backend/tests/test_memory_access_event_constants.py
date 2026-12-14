"""Regression tests for #1278: memory_access_events CHECK + classification pins.

The CHECK constraints are derived from ordered Python tuples so
``Base.metadata.create_all()`` produces literals byte-identical to the alembic
migration (``e66``); adding a value requires the coordinated edits caught here.
"""

from models.memory_access_event import (
    MAE_METADATA_MAX_BYTES,
    MAE_MUTABLE_COLUMNS,
    MAE_OPERATIONS,
    MAE_OUTCOMES,
    MAE_POLICY_DECISIONS,
    MAE_PRINCIPAL_TYPES,
    MAE_SURFACES,
    MemoryAccessEvent,
)


def _check(name: str) -> str:
    c = next(c for c in MemoryAccessEvent.__table_args__ if getattr(c, "name", None) == name)
    return c.sqltext.text


def test_operation_tuple_is_the_audited_ops():
    assert MAE_OPERATIONS == (
        "recall",
        "reference",
        "remember",
        "update",
        "forget",
        "load_pinned",
        "bootstrap",
        "feedback",
        "explore",  # #1401 (appended, never reordered)
        "load_guardrails",  # tool guardrails (appended, never reordered)
        "list",  # #2007 (appended, never reordered)
        "changes_since",  # #2007 (appended, never reordered)
        "recall_upcoming",  # #2007 (appended, never reordered)
        "recall_nearby",  # #2007 (appended, never reordered)
        "export",  # #3165 (appended, never reordered)
    )


def test_check_literals_byte_identical_to_migration():
    assert _check("valid_mae_operation") == (
        "operation IN ('recall', 'reference', 'remember', 'update', 'forget', "
        "'load_pinned', 'bootstrap', 'feedback', 'explore', 'load_guardrails', 'list', "
        "'changes_since', 'recall_upcoming', 'recall_nearby', 'export')"
    )
    assert _check("valid_mae_outcome") == "outcome IN ('success', 'denied', 'error', 'partial')"
    assert _check("valid_mae_surface") == "surface IN ('mcp', 'rest')"
    assert _check("valid_mae_principal") == "principal_type IN ('api_key', 'oauth', 'session')"
    assert _check("valid_mae_policy") == (
        "policy_decision IS NULL OR policy_decision IN ('allowed', 'binding_denied', "
        "'rbac_denied', 'would_deny', 'unbound')"
    )
    assert _check("mae_metadata_size") == "octet_length(event_metadata::text) <= 4096"


def test_constant_value_sets():
    assert MAE_OUTCOMES == ("success", "denied", "error", "partial")
    assert MAE_SURFACES == ("mcp", "rest")
    assert MAE_PRINCIPAL_TYPES == ("api_key", "oauth", "session")
    assert MAE_POLICY_DECISIONS == (
        "allowed",
        "binding_denied",
        "rbac_denied",
        "would_deny",
        "unbound",
    )
    assert MAE_METADATA_MAX_BYTES == 4096


def test_erasure_carve_out_columns():
    # The ONLY columns the append-only trigger permits an UPDATE to touch.
    # #3165 appended auth_session_ref (scrubbed to NULL on erasure).
    assert MAE_MUTABLE_COLUMNS == (
        "user_id",
        "session_id",
        "run_id",
        "event_metadata",
        "auth_session_ref",
    )


def test_check_literal_matches_the_f82_migration():
    # The migration literal is byte-identical to the model's CHECK.
    import importlib.util
    from pathlib import Path

    path = Path(__file__).resolve().parents[1] / "alembic" / "versions" / "f82_3165_mae_people.py"
    spec = importlib.util.spec_from_file_location("f82_3165_mae_people", path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    assert module._NEW_CHECK == _check("valid_mae_operation")
    assert module._NEW_CARVE_OUT == ",".join(f"'{c}'" for c in MAE_MUTABLE_COLUMNS)


def test_person_columns_are_nullable_without_default():
    # #3165: four nullable additions with no default (metadata-only ALTER).
    table = MemoryAccessEvent.__table__
    for name, length in (("credential_id", 64), ("client_id", 48), ("auth_session_ref", 32)):
        column = table.c[name]
        assert column.nullable and column.server_default is None
        assert column.type.length == length
    assert table.c["context_private"].nullable
    assert table.c["context_private"].server_default is None


_FORBIDDEN_COLUMN_WORDS = ("content", "summary", "query", "email", "name", "ip", "user_agent")


def test_privacy_column_scan():
    """#3165 §5: no column that could hold content, query text or contact data."""
    for column in MemoryAccessEvent.__table__.columns:
        parts = column.name.split("_")
        for word in _FORBIDDEN_COLUMN_WORDS:
            if column.name == "query_hash":
                continue
            assert word not in parts and column.name != word, column.name
        assert "user_agent" not in column.name


def test_classified_operational():
    from models.data_boundary import OPERATIONAL_TABLES

    assert "memory_access_events" in OPERATIONAL_TABLES


def test_no_foreign_keys():
    # Audit-grade: the trail must survive entity deletion (no FK to
    # agents/contexts/workspaces/keys).
    assert list(MemoryAccessEvent.__table__.foreign_keys) == []
