"""#3245 (f87): the caps of the user facts lane on ``context_search_configs``.

1. The upgrade adds ``user_facts_lane_rows`` SMALLINT NULL and
   ``user_facts_lane_chars`` INTEGER NULL with the CHECKs
   ``user_facts_lane_rows_range`` (1..20) and ``user_facts_lane_chars_range``
   (500..20000), both validated, and takes no lock on another table: it runs
   while ``contexts``, ``workspaces`` and ``users`` are held in
   ``ACCESS EXCLUSIVE`` by another transaction.
2. A row that existed reads NULL for both; an INSERT that does not name them
   (the previous release's code) gets NULL; the bounds are accepted, the values
   past them refused.
3. A rerun after an interrupted upgrade is a no-op; downgrade drops the
   columns and the CHECKs, and the upgrade runs again.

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

REVISION = "f87_3245_lane_caps"
BEFORE = "f84_3166_audit_append_only"

_INSERT_CONFIG = (
    "INSERT INTO context_search_configs "
    "(context_id, semantic_weight, bm25_weight, fetch_factor, use_rerank, "
    "embedding_model, embedding_dimensions) "
    "VALUES (:id, 0.6, 0.4, 3, false, 'text-embedding-3-small', 512)"
)
_SELECT = (
    "SELECT user_facts_lane_rows, user_facts_lane_chars "
    "FROM context_search_configs WHERE context_id = :id"
)
_CHECKS = (
    "SELECT conname, convalidated FROM pg_constraint "
    "WHERE conname IN ('user_facts_lane_rows_range', 'user_facts_lane_chars_range') "
    "ORDER BY conname"
)
_BOTH_VALID = [("user_facts_lane_chars_range", True), ("user_facts_lane_rows_range", True)]


def _columns(conn) -> dict[str, tuple[str, str, str | None]]:
    rows = conn.execute(
        text(
            "SELECT column_name, is_nullable, data_type, column_default "
            "FROM information_schema.columns "
            "WHERE table_name = 'context_search_configs' "
            "AND column_name IN ('user_facts_lane_rows', 'user_facts_lane_chars')"
        )
    ).all()
    return {r[0]: (r[1], r[2], r[3]) for r in rows}


def _context(conn, workspace_id: uuid.UUID) -> uuid.UUID:
    ctx_id = uuid.uuid4()
    conn.execute(
        text(
            "INSERT INTO contexts (id, workspace_id, name, created_by) "
            "VALUES (:id, :ws, :name, 'f87-migration-test')"
        ),
        {"id": ctx_id, "ws": workspace_id, "name": f"f87-{ctx_id.hex[:8]}"},
    )
    return ctx_id


_UPDATES = {
    "user_facts_lane_rows": (
        "UPDATE context_search_configs SET user_facts_lane_rows = :v WHERE context_id = :id"
    ),
    "user_facts_lane_chars": (
        "UPDATE context_search_configs SET user_facts_lane_chars = :v WHERE context_id = :id"
    ),
}


def _set(conn, context_id: uuid.UUID, column: str, value: int) -> None:
    conn.execute(text(_UPDATES[column]), {"v": value, "id": context_id})


def test_f87_round_trip_nullable_caps_without_locking_other_tables() -> None:
    _reset_alembic_state()
    engine = _sync_engine()
    holder = _sync_engine()
    workspace_id = uuid.uuid4()
    try:
        _upgrade_to(BEFORE)
        with engine.connect() as conn:
            assert _columns(conn) == {}
            assert conn.execute(text(_CHECKS)).all() == []
            conn.execute(
                text(
                    "INSERT INTO workspaces (id, name, owner_user_id, plan_name) "
                    "VALUES (:id, :name, 'f87-migration-test', 'free')"
                ),
                {"id": workspace_id, "name": f"f87-{workspace_id.hex[:8]}"},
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
            assert _columns(conn) == {
                "user_facts_lane_rows": ("YES", "smallint", None),
                "user_facts_lane_chars": ("YES", "integer", None),
            }
            assert conn.execute(text(_CHECKS)).all() == _BOTH_VALID
            assert tuple(conn.execute(text(_SELECT), {"id": existing}).one()) == (None, None)
            # The previous release's INSERT does not name the columns.
            conn.execute(text(_INSERT_CONFIG), {"id": fresh})
            assert tuple(conn.execute(text(_SELECT), {"id": fresh}).one()) == (None, None)
            for column, value in (
                ("user_facts_lane_rows", 1),
                ("user_facts_lane_rows", 20),
                ("user_facts_lane_chars", 500),
                ("user_facts_lane_chars", 20000),
            ):
                _set(conn, fresh, column, value)
            conn.commit()
            assert tuple(conn.execute(text(_SELECT), {"id": fresh}).one()) == (20, 20000)

        for column, value in (
            ("user_facts_lane_rows", 0),
            ("user_facts_lane_rows", 21),
            ("user_facts_lane_chars", 499),
            ("user_facts_lane_chars", 20001),
        ):
            with engine.connect() as conn:
                with pytest.raises(IntegrityError):
                    _set(conn, existing, column, value)
                conn.rollback()

        # A rerun after an interrupted upgrade keeps the stored values.
        with engine.begin() as conn:
            conn.execute(text("UPDATE alembic_version SET version_num = :v"), {"v": BEFORE})
        _upgrade_to(REVISION)
        with engine.connect() as conn:
            assert tuple(conn.execute(text(_SELECT), {"id": fresh}).one()) == (20, 20000)
            assert conn.execute(text(_CHECKS)).all() == _BOTH_VALID

        _downgrade_to(BEFORE)
        with engine.connect() as conn:
            assert _columns(conn) == {}
            assert conn.execute(text(_CHECKS)).all() == []
        _upgrade_to(REVISION)
        with engine.connect() as conn:
            assert set(_columns(conn)) == {"user_facts_lane_rows", "user_facts_lane_chars"}
            assert conn.execute(text(_CHECKS)).all() == _BOTH_VALID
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
