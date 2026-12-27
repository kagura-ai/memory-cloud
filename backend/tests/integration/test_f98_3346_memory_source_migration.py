"""DB contract for f98 (#3346): the creation source of a memory.

- upgrade adds ``memories.source_ref`` (existing rows stay NULL), its partial
  index and ``memory_sources``; an interrupted upgrade (the index left INVALID)
  is finished by running it again;
- one row per client registration and workspace, one public id per row, only the
  known kinds; the rows go with their workspace;
- downgrade drops all three and keeps the memories; the round trip is
  repeatable.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.engine import Connection
from sqlalchemy.exc import IntegrityError

from alembic import command
from tests.integration.test_alembic_migrations import (
    _alembic_at_test_db,
    _get_alembic_config,
    _reset_alembic_state,
    _sync_engine,
)

_MIGRATION_PATH = (
    Path(__file__).resolve().parents[2] / "alembic" / "versions" / "f98_3346_memory_source.py"
)


def _migration_module():
    spec = importlib.util.spec_from_file_location("_f98_3346_migration", _MIGRATION_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_MODULE = _migration_module()
F98_REV = _MODULE.revision
PRIOR_REV = _MODULE.down_revision


def _upgrade(rev: str) -> None:
    with _alembic_at_test_db():
        command.upgrade(_get_alembic_config(), rev)


def _downgrade(rev: str) -> None:
    with _alembic_at_test_db():
        command.downgrade(_get_alembic_config(), rev)


def _shape(conn: Connection) -> dict[str, object]:
    """What the revision adds, as the catalog shows it."""
    return {
        "column": conn.scalar(
            text(
                "SELECT is_nullable FROM information_schema.columns"
                " WHERE table_name = 'memories' AND column_name = 'source_ref'"
            )
        ),
        "index_valid": conn.scalar(
            text(
                "SELECT indisvalid FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid"
                " WHERE c.relname = 'idx_memories_context_source_ref'"
            )
        ),
        "sources": conn.scalar(text("SELECT to_regclass('memory_sources')::text")),
    }


ABSENT = {"column": None, "index_valid": None, "sources": None}
PRESENT = {"column": "YES", "index_valid": True, "sources": "memory_sources"}

_SOURCE = text(
    "INSERT INTO memory_sources (workspace_id, kind, subject, public_id)"
    " VALUES (:ws, :kind, :subject, :public_id)"
)


def _seed(conn: Connection) -> dict[str, object]:
    ids = {"ws": uuid4(), "ctx": uuid4(), "mem": uuid4(), "u": f"f98-{uuid4().hex[:8]}"}
    for sql in (
        "INSERT INTO workspaces (id, name, owner_user_id, plan_name) VALUES (:ws, :u, :u, 'free')",
        "INSERT INTO contexts (id, workspace_id, name, created_by) VALUES (:ctx, :ws, :u, :u)",
        "INSERT INTO memories (id, user_id, workspace_id, context_id, summary, content, type,"
        " importance, confidence, scope, embedding_status, client, source, long_term, access_count)"
        " VALUES (:mem, :u, :ws, :ctx, 's', 'c', 'note', 0.5, 1.0, 'working', 'success', 'test',"
        " 'mcp_remember', false, 0)",
    ):
        conn.execute(text(sql), ids)
    return ids


class TestF98MemorySource:
    def test_revision_ids(self) -> None:
        assert F98_REV == "f98_3346_memory_source"
        assert len(F98_REV) <= 32
        assert PRIOR_REV == "f97_3345_measurement_memory_link"

    def test_upgrade_rerun_downgrade_round_trip(self) -> None:
        _reset_alembic_state()
        ids: dict[str, object] = {}
        engine = _sync_engine()
        try:
            _upgrade(PRIOR_REV)
            with engine.begin() as conn:
                assert _shape(conn) == ABSENT
                ids = _seed(conn)

            _upgrade(F98_REV)
            with engine.begin() as conn:
                assert _shape(conn) == PRESENT
                # Nothing is inferred for a row from before.
                assert (
                    conn.scalar(text("SELECT source_ref FROM memories WHERE id = :mem"), ids)
                    is None
                )
                conn.execute(
                    _SOURCE, {**ids, "kind": "api_key", "subject": "akey_a", "public_id": "msrc_a"}
                )
                conn.execute(text("UPDATE memories SET source_ref = 'msrc_a' WHERE id = :mem"), ids)

            for kind, subject, public_id in (
                ("api_key", "akey_a", "msrc_b"),  # the registration again
                ("agent", "a", "msrc_a"),  # another one under the same id
                ("session", "web", "msrc_c"),  # not a client registration
            ):
                with pytest.raises(IntegrityError), engine.begin() as conn:
                    conn.execute(
                        _SOURCE, {**ids, "kind": kind, "subject": subject, "public_id": public_id}
                    )

            # An interrupted upgrade, the version still at the prior revision.
            with engine.begin() as conn:
                conn.execute(
                    text(
                        "UPDATE pg_index SET indisvalid = false"
                        " WHERE indexrelid = 'idx_memories_context_source_ref'::regclass"
                    )
                )
            with _alembic_at_test_db():
                command.stamp(_get_alembic_config(), PRIOR_REV)
            _upgrade(F98_REV)
            with engine.begin() as conn:
                assert _shape(conn) == PRESENT
                assert (
                    conn.scalar(text("SELECT source_ref FROM memories WHERE id = :mem"), ids)
                    == "msrc_a"
                )

            _downgrade(PRIOR_REV)
            with engine.begin() as conn:
                assert _shape(conn) == ABSENT
                assert conn.scalar(text("SELECT count(*) FROM memories WHERE id = :mem"), ids) == 1

            _upgrade(F98_REV)
            with engine.begin() as conn:
                assert _shape(conn) == PRESENT
                conn.execute(
                    _SOURCE, {**ids, "kind": "agent", "subject": "a", "public_id": "msrc_a"}
                )
                conn.execute(text("DELETE FROM workspaces WHERE id = :ws"), ids)
                assert (
                    conn.scalar(
                        text("SELECT count(*) FROM memory_sources WHERE workspace_id = :ws"), ids
                    )
                    == 0
                )
        finally:
            _upgrade("head")
            if ids:
                with engine.begin() as conn:
                    conn.execute(text("DELETE FROM workspaces WHERE id = :ws"), ids)
                    conn.execute(text("DELETE FROM memories WHERE id = :mem"), ids)
            engine.dispose()
