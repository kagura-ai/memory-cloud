"""#3091 (f78): the ``store_turns`` columns and CHECKs on ``contexts``.

1. The upgrade adds the four columns and the two CHECKs, validated, and takes
   no lock on another table (it runs while ``memories``, ``workspaces`` and
   ``users`` are held in ``ACCESS EXCLUSIVE`` by another transaction).
2. A row that existed reads false / NULL; an INSERT that names only the
   columns the previous release names succeeds (blue/green).
3. The CHECKs: a context with the setting on cannot be made public, shared,
   given a ``resource_id`` or an external trust tier; ``turn_retention_days``
   0 and 366 are refused, NULL, 1 and 365 accepted.
4. A rerun is a no-op; downgrade drops the columns and the CHECKs; the
   upgrade runs again.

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

REVISION = "f78_3091_store_turns"
BEFORE = "f77_3077_drop_selector_columns"
_COLUMNS = (
    "store_turns",
    "store_turns_changed_at",
    "store_turns_changed_by",
    "turn_retention_days",
)
_CONSTRAINTS = ("ck_contexts_turn_retention_days", "ck_contexts_store_turns_private")


def _columns(conn) -> dict[str, tuple[str, str, str | None]]:
    rows = conn.execute(
        text(
            "SELECT column_name, is_nullable, data_type, column_default "
            "FROM information_schema.columns "
            "WHERE table_name = 'contexts' AND column_name = ANY(:names)"
        ),
        {"names": list(_COLUMNS)},
    ).all()
    return {r[0]: (r[1], r[2], r[3]) for r in rows}


def _validated(conn) -> dict[str, bool]:
    rows = conn.execute(
        text("SELECT conname, convalidated FROM pg_constraint WHERE conname = ANY(:names)"),
        {"names": list(_CONSTRAINTS)},
    ).all()
    return {r[0]: r[1] for r in rows}


def _context(conn, workspace_id: uuid.UUID) -> uuid.UUID:
    # The columns the previous release names on an insert (no store_turns*).
    ctx_id = uuid.uuid4()
    conn.execute(
        text(
            "INSERT INTO contexts (id, workspace_id, name, created_by, is_private, is_public) "
            "VALUES (:id, :ws, :name, 'f78-migration-test', true, false)"
        ),
        {"id": ctx_id, "ws": workspace_id, "name": f"f78-{ctx_id.hex[:8]}"},
    )
    return ctx_id


def _refused(engine, statement: str, params: dict) -> None:
    with engine.connect() as conn:
        with pytest.raises(IntegrityError):
            conn.execute(text(statement), params)
        conn.rollback()


def _accepted(engine, statement: str, params: dict) -> None:
    with engine.connect() as conn:
        conn.execute(text(statement), params)
        conn.rollback()


def test_f78_round_trip_and_checks() -> None:
    _reset_alembic_state()
    engine = _sync_engine()
    holder = _sync_engine()
    workspace_id = uuid.uuid4()
    try:
        _upgrade_to(BEFORE)
        with engine.connect() as conn:
            assert _columns(conn) == {}
            conn.execute(
                text(
                    "INSERT INTO workspaces (id, name, owner_user_id, plan_name) "
                    "VALUES (:id, :name, 'f78-migration-test', 'free')"
                ),
                {"id": workspace_id, "name": f"f78-{workspace_id.hex[:8]}"},
            )
            existing = _context(conn, workspace_id)
            conn.commit()

        with holder.connect() as lock_conn:
            lock_tx = lock_conn.begin()
            lock_conn.execute(
                text("LOCK TABLE memories, workspaces, users IN ACCESS EXCLUSIVE MODE")
            )
            try:
                _upgrade_to(REVISION)
            finally:
                lock_tx.rollback()

        with engine.connect() as conn:
            cols = _columns(conn)
            assert set(cols) == set(_COLUMNS)
            assert cols["store_turns"][:2] == ("NO", "boolean")
            assert cols["store_turns"][2] == "false"
            assert cols["store_turns_changed_at"] == ("YES", "timestamp with time zone", None)
            assert cols["store_turns_changed_by"] == ("YES", "character varying", None)
            assert cols["turn_retention_days"] == ("YES", "integer", None)
            assert _validated(conn) == dict.fromkeys(_CONSTRAINTS, True)
            row = conn.execute(
                text(
                    "SELECT store_turns, store_turns_changed_at, store_turns_changed_by, "
                    "turn_retention_days FROM contexts WHERE id = :id"
                ),
                {"id": existing},
            ).one()
            assert tuple(row) == (False, None, None, None), "no backfill"
            # Blue/green: the previous release's insert.
            fresh = _context(conn, workspace_id)
            conn.execute(
                text("UPDATE contexts SET store_turns = true WHERE id = :id"), {"id": fresh}
            )
            conn.commit()

        for change in (
            "is_public = true",
            "is_private = false",
            "resource_id = 'f78-slug'",
            "trust_tier = 'external'",
        ):
            _refused(engine, f"UPDATE contexts SET {change} WHERE id = :id", {"id": fresh})
        for days in (0, 366):
            _refused(
                engine,
                "UPDATE contexts SET turn_retention_days = :d WHERE id = :id",
                {"id": existing, "d": days},
            )
        for days in (None, 1, 365):
            _accepted(
                engine,
                "UPDATE contexts SET turn_retention_days = :d WHERE id = :id",
                {"id": existing, "d": days},
            )
        # With the setting off the flags move freely.
        _accepted(engine, "UPDATE contexts SET is_public = true WHERE id = :id", {"id": existing})

        # A rerun after an interrupted upgrade keeps the stored values.
        with engine.begin() as conn:
            conn.execute(text("UPDATE alembic_version SET version_num = :v"), {"v": BEFORE})
        _upgrade_to(REVISION)
        with engine.connect() as conn:
            assert conn.scalar(
                text("SELECT store_turns FROM contexts WHERE id = :id"), {"id": fresh}
            )
            assert _validated(conn) == dict.fromkeys(_CONSTRAINTS, True)

        _downgrade_to(BEFORE)
        with engine.connect() as conn:
            assert _columns(conn) == {}
            assert _validated(conn) == {}
        _upgrade_to(REVISION)
        with engine.connect() as conn:
            assert set(_columns(conn)) == set(_COLUMNS)
            assert _validated(conn) == dict.fromkeys(_CONSTRAINTS, True)
    finally:
        try:
            _reset_alembic_state()
            _upgrade_to("head")
            with engine.connect() as conn:
                conn.execute(
                    text("DELETE FROM contexts WHERE workspace_id = :ws"), {"ws": workspace_id}
                )
                conn.execute(text("DELETE FROM workspaces WHERE id = :ws"), {"ws": workspace_id})
                conn.commit()
        finally:
            engine.dispose()
            holder.dispose()
