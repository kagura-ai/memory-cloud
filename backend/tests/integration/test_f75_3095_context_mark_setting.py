"""#3095 (f75): ``context_search_configs.user_fact_mark``, a string with a constant default.

1. The upgrade adds ``user_fact_mark`` VARCHAR(20) NOT NULL DEFAULT 'auto' and
   the CHECK ``user_fact_mark_check`` and takes no lock on another table: it
   runs while ``contexts``, ``workspaces`` and ``users`` are held in
   ``ACCESS EXCLUSIVE`` by another transaction.
2. A row that existed reads ``auto``; an INSERT that does not name the column
   (the previous release's code) gets ``auto``; ``'bogus'`` is refused; the
   constraint is validated.
3. A rerun after an interrupted upgrade is a no-op; downgrade drops the column
   and the CHECK, and the upgrade runs again.

Not executed in the local unit run — needs the DB container.
"""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from tests.integration.test_alembic_migrations import (
    _downgrade_to,
    _reset_alembic_state,
    _sync_engine,
    _upgrade_to,
)

REVISION = "f75_3095_context_mark_setting"
BEFORE = "f74_3068_user_fact_mark"

_INSERT_CONFIG = (
    "INSERT INTO context_search_configs "
    "(context_id, semantic_weight, bm25_weight, fetch_factor, use_rerank, "
    "embedding_model, embedding_dimensions) "
    "VALUES (:id, 0.6, 0.4, 3, false, 'text-embedding-3-small', 512)"
)
_SELECT = "SELECT user_fact_mark FROM context_search_configs WHERE context_id = :id"
_CONSTRAINT = "SELECT convalidated FROM pg_constraint WHERE conname = 'user_fact_mark_check'"


def _column(conn) -> tuple[str, str, str | None] | None:
    row = conn.execute(
        text(
            "SELECT is_nullable, data_type, column_default "
            "FROM information_schema.columns "
            "WHERE table_name = 'context_search_configs' AND column_name = 'user_fact_mark'"
        )
    ).first()
    return tuple(row) if row is not None else None


def _context(conn, workspace_id: uuid.UUID) -> uuid.UUID:
    ctx_id = uuid.uuid4()
    conn.execute(
        text(
            "INSERT INTO contexts (id, workspace_id, name, created_by) "
            "VALUES (:id, :ws, :name, 'f75-migration-test')"
        ),
        {"id": ctx_id, "ws": workspace_id, "name": f"f75-{ctx_id.hex[:8]}"},
    )
    return ctx_id


def test_f75_round_trip_defaults_auto_without_locking_other_tables() -> None:
    _reset_alembic_state()
    engine = _sync_engine()
    holder = _sync_engine()
    workspace_id = uuid.uuid4()
    try:
        _upgrade_to(BEFORE)
        with engine.connect() as conn:
            assert _column(conn) is None
            assert conn.scalar(text(_CONSTRAINT)) is None
            conn.execute(
                text(
                    "INSERT INTO workspaces (id, name, owner_user_id, plan_name) "
                    "VALUES (:id, :name, 'f75-migration-test', 'free')"
                ),
                {"id": workspace_id, "name": f"f75-{workspace_id.hex[:8]}"},
            )
            existing = _context(conn, workspace_id)
            conn.execute(text(_INSERT_CONFIG), {"id": existing})
            fresh = _context(conn, workspace_id)
            conn.commit()

        with holder.connect() as lock_conn:
            lock_tx = lock_conn.begin()
            lock_conn.execute(
                text("LOCK TABLE contexts, workspaces, users IN ACCESS EXCLUSIVE MODE")
            )
            try:
                _upgrade_to(REVISION)
            finally:
                lock_tx.rollback()

        with engine.connect() as conn:
            nullable, data_type, default = _column(conn)
            assert (nullable, data_type) == ("NO", "character varying")
            assert default is not None
            assert default.startswith("'auto'")
            assert conn.scalar(text(_CONSTRAINT)) is True, "validated"
            assert conn.scalar(text(_SELECT), {"id": existing}) == "auto", "no backfill"
            # The previous release's INSERT does not name the column.
            conn.execute(text(_INSERT_CONFIG), {"id": fresh})
            assert conn.scalar(text(_SELECT), {"id": fresh}) == "auto"
            conn.execute(
                text(
                    "UPDATE context_search_configs SET user_fact_mark = 'off' "
                    "WHERE context_id = :id"
                ),
                {"id": fresh},
            )
            conn.commit()

        with engine.connect() as conn:
            with pytest.raises(IntegrityError):
                conn.execute(
                    text(
                        "UPDATE context_search_configs SET user_fact_mark = 'bogus' "
                        "WHERE context_id = :id"
                    ),
                    {"id": existing},
                )
            conn.rollback()

        # A rerun after an interrupted upgrade keeps the stored values.
        with engine.begin() as conn:
            conn.execute(text("UPDATE alembic_version SET version_num = :v"), {"v": BEFORE})
        _upgrade_to(REVISION)
        with engine.connect() as conn:
            assert conn.scalar(text(_SELECT), {"id": fresh}) == "off"
            assert conn.scalar(text(_CONSTRAINT)) is True

        _downgrade_to(BEFORE)
        with engine.connect() as conn:
            assert _column(conn) is None
            assert conn.scalar(text(_CONSTRAINT)) is None
        _upgrade_to(REVISION)
        with engine.connect() as conn:
            assert _column(conn) is not None
            assert conn.scalar(text(_CONSTRAINT)) is True
    finally:
        try:
            _reset_alembic_state()
            _upgrade_to("head")
            with engine.connect() as conn:
                conn.execute(
                    text(
                        "DELETE FROM context_search_configs WHERE context_id IN "
                        "(SELECT id FROM contexts WHERE workspace_id = :ws)"
                    ),
                    {"ws": workspace_id},
                )
                conn.execute(
                    text("DELETE FROM contexts WHERE workspace_id = :ws"), {"ws": workspace_id}
                )
                conn.execute(text("DELETE FROM workspaces WHERE id = :ws"), {"ws": workspace_id})
                conn.commit()
        finally:
            engine.dispose()
            holder.dispose()


def test_a_refused_downgrade_below_f72_from_f75_changes_nothing() -> None:
    """#3060's floor: a downgrade below f72 with a usage epoch above 0 is
    refused by f74 / f73 before they change anything. From f75 the command
    runs f75's downgrade first; it has no commit point, so the refusal rolls
    it back with the rest: the stamp stays at f75 with the column and the
    CHECK in place."""
    _reset_alembic_state()
    engine = _sync_engine()
    try:
        _upgrade_to(REVISION)
        with engine.begin() as conn:
            conn.execute(text("UPDATE public_mcp_usage_retention SET epoch = 1 WHERE id = 1"))
        with pytest.raises(RuntimeError, match="epoch above 0"):
            _downgrade_to("f71_3020_supersede_apply_switch")
        with engine.connect() as conn:
            version = [r[0] for r in conn.execute(text("SELECT version_num FROM alembic_version"))]
            assert version == [REVISION]
            assert _column(conn) is not None
            assert conn.scalar(text(_CONSTRAINT)) is True
    finally:
        try:
            # Drops the schema (and the stored epoch) and builds head again.
            _reset_alembic_state()
            _upgrade_to("head")
        finally:
            engine.dispose()
