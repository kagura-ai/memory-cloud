"""#3260 (f91): the daily creation limit reset columns on ``workspaces``.

1. The upgrade adds ``daily_limit_resets_used`` and ``daily_limit_reset_extra``
   (INTEGER NOT NULL DEFAULT 0) and ``daily_limit_reset_last_used_at``
   (TIMESTAMP NULL), with the CHECKs ``daily_limit_resets_used_nonneg`` and
   ``daily_limit_reset_extra_nonneg``, both validated; it locks no table but
   ``workspaces`` (it runs while ``contexts`` and ``users`` are held in
   ``ACCESS EXCLUSIVE`` by another transaction).
2. A workspace that existed reads 0 / 0 / NULL; an INSERT that does not name
   the columns (the previous release's code) gets the same; a negative value
   is refused.
3. A rerun after an interrupted upgrade keeps the stored values; downgrade
   drops the columns and the CHECKs, and the upgrade runs again.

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

REVISION = "f91_3260_daily_limit_resets"
BEFORE = "f90_3245_topic_bundles"

_COLUMNS = ("daily_limit_resets_used", "daily_limit_reset_extra", "daily_limit_reset_last_used_at")
_INSERT = (
    "INSERT INTO workspaces (id, name, owner_user_id, plan_name) "
    "VALUES (:id, :name, 'f91-migration-test', 'free')"
)
_SELECT = (
    "SELECT daily_limit_resets_used, daily_limit_reset_extra, daily_limit_reset_last_used_at "
    "FROM workspaces WHERE id = :id"
)
_CHECKS = (
    "SELECT conname, convalidated FROM pg_constraint WHERE conname IN "
    "('daily_limit_resets_used_nonneg', 'daily_limit_reset_extra_nonneg') ORDER BY conname"
)
_NEGATIVE = (
    "UPDATE workspaces SET daily_limit_resets_used = -1 WHERE id = :id",
    "UPDATE workspaces SET daily_limit_reset_extra = -1 WHERE id = :id",
)
_BOTH_VALID = [("daily_limit_reset_extra_nonneg", True), ("daily_limit_resets_used_nonneg", True)]


def _columns(conn) -> dict[str, tuple[str, str, str | None]]:
    rows = conn.execute(
        text(
            "SELECT column_name, is_nullable, data_type, column_default "
            "FROM information_schema.columns "
            "WHERE table_name = 'workspaces' AND column_name = ANY(:names)"
        ),
        {"names": list(_COLUMNS)},
    ).all()
    return {r[0]: (r[1], r[2], r[3]) for r in rows}


def _insert(conn, workspace_id: uuid.UUID) -> None:
    conn.execute(text(_INSERT), {"id": workspace_id, "name": f"f91-{workspace_id.hex[:8]}"})


def test_f91_round_trip_reset_columns_locking_only_workspaces() -> None:
    _reset_alembic_state()
    engine = _sync_engine()
    holder = _sync_engine()
    existing, fresh = uuid.uuid4(), uuid.uuid4()
    try:
        _upgrade_to(BEFORE)
        with engine.connect() as conn:
            assert _columns(conn) == {}
            assert conn.execute(text(_CHECKS)).all() == []
            _insert(conn, existing)
            conn.commit()

        with holder.connect() as lock_conn:
            lock_tx = lock_conn.begin()
            lock_conn.execute(text("LOCK TABLE contexts, users IN ACCESS EXCLUSIVE MODE"))
            try:
                _upgrade_to(REVISION)
            finally:
                lock_tx.rollback()

        with engine.connect() as conn:
            assert _columns(conn) == {
                "daily_limit_resets_used": ("NO", "integer", "0"),
                "daily_limit_reset_extra": ("NO", "integer", "0"),
                "daily_limit_reset_last_used_at": ("YES", "timestamp without time zone", None),
            }
            assert conn.execute(text(_CHECKS)).all() == _BOTH_VALID
            assert tuple(conn.execute(text(_SELECT), {"id": existing}).one()) == (0, 0, None)
            # The previous release's INSERT does not name the columns.
            _insert(conn, fresh)
            assert tuple(conn.execute(text(_SELECT), {"id": fresh}).one()) == (0, 0, None)
            conn.execute(
                text(
                    "UPDATE workspaces SET daily_limit_resets_used = 2, "
                    "daily_limit_reset_extra = 40, daily_limit_reset_last_used_at = now() "
                    "WHERE id = :id"
                ),
                {"id": fresh},
            )
            conn.commit()

        for statement in _NEGATIVE:
            with engine.connect() as conn:
                with pytest.raises(IntegrityError):
                    conn.execute(text(statement), {"id": existing})
                conn.rollback()

        # A rerun after an interrupted upgrade keeps the stored values.
        with engine.begin() as conn:
            conn.execute(text("UPDATE alembic_version SET version_num = :v"), {"v": BEFORE})
        _upgrade_to(REVISION)
        with engine.connect() as conn:
            assert conn.execute(text(_SELECT), {"id": fresh}).one()[:2] == (2, 40)
            assert conn.execute(text(_CHECKS)).all() == _BOTH_VALID

        _downgrade_to(BEFORE)
        with engine.connect() as conn:
            assert _columns(conn) == {}
            assert conn.execute(text(_CHECKS)).all() == []
        _upgrade_to(REVISION)
        with engine.connect() as conn:
            assert set(_columns(conn)) == set(_COLUMNS)
            assert conn.execute(text(_CHECKS)).all() == _BOTH_VALID
    finally:
        try:
            _reset_alembic_state()
            _upgrade_to("head")
            with engine.connect() as conn:
                conn.execute(
                    text("DELETE FROM workspaces WHERE id IN (:a, :b)"),
                    {"a": existing, "b": fresh},
                )
                conn.commit()
        finally:
            engine.dispose()
            holder.dispose()
