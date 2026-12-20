"""#3260 (f91): the daily creation limit reset columns on ``users`` and ``workspaces``.

1. The upgrade adds ``users.daily_limit_resets_used`` (INTEGER NOT NULL
   DEFAULT 0, CHECK ``daily_limit_resets_used_nonneg``), and on
   ``workspaces`` ``daily_limit_reset_extra`` (INTEGER NOT NULL DEFAULT 0,
   CHECK ``daily_limit_reset_extra_nonneg``) and
   ``daily_limit_reset_last_used_at`` (TIMESTAMP NULL), both CHECKs validated;
   it locks no table but those two (it runs while ``contexts`` is held in
   ``ACCESS EXCLUSIVE`` by another transaction).
2. A row that existed reads 0 (users) and 0 / NULL (workspaces); an INSERT
   that does not name the columns (the previous release's code) gets the
   same; a negative value is refused.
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
BEFORE = "f89_3245_lane_decisions"

_COLUMNS = {
    ("users", "daily_limit_resets_used"),
    ("workspaces", "daily_limit_reset_extra"),
    ("workspaces", "daily_limit_reset_last_used_at"),
}
_INSERT_WS = (
    "INSERT INTO workspaces (id, name, owner_user_id, plan_name) "
    "VALUES (:id, :name, 'f91-migration-test', 'free')"
)
_INSERT_USER = (
    "INSERT INTO users (email, user_id, role, timezone, locale, is_initial_admin) "
    "VALUES (:email, :user_id, 'user', 'UTC', 'en', false)"
)
_SELECT_WS = (
    "SELECT daily_limit_reset_extra, daily_limit_reset_last_used_at FROM workspaces WHERE id = :id"
)
_SELECT_USER = "SELECT daily_limit_resets_used FROM users WHERE user_id = :user_id"
_CHECKS = (
    "SELECT conrelid::regclass::text, conname, convalidated FROM pg_constraint WHERE conname IN "
    "('daily_limit_resets_used_nonneg', 'daily_limit_reset_extra_nonneg') ORDER BY conname"
)
_BOTH_VALID = [
    ("workspaces", "daily_limit_reset_extra_nonneg", True),
    ("users", "daily_limit_resets_used_nonneg", True),
]


def _columns(conn) -> dict[tuple[str, str], tuple[str, str, str | None]]:
    rows = conn.execute(
        text(
            "SELECT table_name, column_name, is_nullable, data_type, column_default "
            "FROM information_schema.columns "
            "WHERE table_name IN ('users', 'workspaces') AND column_name = ANY(:names)"
        ),
        {"names": [name for _, name in _COLUMNS]},
    ).all()
    return {(r[0], r[1]): (r[2], r[3], r[4]) for r in rows}


def _insert(conn, workspace_id: uuid.UUID, user_id: str) -> None:
    conn.execute(text(_INSERT_WS), {"id": workspace_id, "name": f"f91-{workspace_id.hex[:8]}"})
    conn.execute(text(_INSERT_USER), {"email": f"{user_id}@test.invalid", "user_id": user_id})


def test_f91_round_trip_reset_columns_locking_only_users_and_workspaces() -> None:
    _reset_alembic_state()
    engine = _sync_engine()
    holder = _sync_engine()
    existing, fresh = uuid.uuid4(), uuid.uuid4()
    existing_user, fresh_user = f"f91-{existing.hex[:8]}", f"f91-{fresh.hex[:8]}"
    try:
        _upgrade_to(BEFORE)
        with engine.connect() as conn:
            assert _columns(conn) == {}
            assert conn.execute(text(_CHECKS)).all() == []
            _insert(conn, existing, existing_user)
            conn.commit()

        with holder.connect() as lock_conn:
            lock_tx = lock_conn.begin()
            lock_conn.execute(text("LOCK TABLE contexts IN ACCESS EXCLUSIVE MODE"))
            try:
                _upgrade_to(REVISION)
            finally:
                lock_tx.rollback()

        with engine.connect() as conn:
            assert _columns(conn) == {
                ("users", "daily_limit_resets_used"): ("NO", "integer", "0"),
                ("workspaces", "daily_limit_reset_extra"): ("NO", "integer", "0"),
                ("workspaces", "daily_limit_reset_last_used_at"): (
                    "YES",
                    "timestamp without time zone",
                    None,
                ),
            }
            assert conn.execute(text(_CHECKS)).all() == _BOTH_VALID
            assert tuple(conn.execute(text(_SELECT_WS), {"id": existing}).one()) == (0, None)
            assert conn.execute(text(_SELECT_USER), {"user_id": existing_user}).scalar_one() == 0
            # The previous release's INSERTs do not name the columns.
            _insert(conn, fresh, fresh_user)
            assert tuple(conn.execute(text(_SELECT_WS), {"id": fresh}).one()) == (0, None)
            assert conn.execute(text(_SELECT_USER), {"user_id": fresh_user}).scalar_one() == 0
            conn.execute(
                text(
                    "UPDATE workspaces SET daily_limit_reset_extra = 40, "
                    "daily_limit_reset_last_used_at = now() WHERE id = :id"
                ),
                {"id": fresh},
            )
            conn.execute(
                text("UPDATE users SET daily_limit_resets_used = 2 WHERE user_id = :user_id"),
                {"user_id": fresh_user},
            )
            conn.commit()

        for statement, params in (
            (
                "UPDATE users SET daily_limit_resets_used = -1 WHERE user_id = :user_id",
                {"user_id": existing_user},
            ),
            (
                "UPDATE workspaces SET daily_limit_reset_extra = -1 WHERE id = :id",
                {"id": existing},
            ),
        ):
            with engine.connect() as conn:
                with pytest.raises(IntegrityError):
                    conn.execute(text(statement), params)
                conn.rollback()

        # A rerun after an interrupted upgrade keeps the stored values.
        with engine.begin() as conn:
            conn.execute(text("UPDATE alembic_version SET version_num = :v"), {"v": BEFORE})
        _upgrade_to(REVISION)
        with engine.connect() as conn:
            assert conn.execute(text(_SELECT_WS), {"id": fresh}).one()[0] == 40
            assert conn.execute(text(_SELECT_USER), {"user_id": fresh_user}).scalar_one() == 2
            assert conn.execute(text(_CHECKS)).all() == _BOTH_VALID

        _downgrade_to(BEFORE)
        with engine.connect() as conn:
            assert _columns(conn) == {}
            assert conn.execute(text(_CHECKS)).all() == []
        _upgrade_to(REVISION)
        with engine.connect() as conn:
            assert set(_columns(conn)) == _COLUMNS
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
                conn.execute(
                    text("DELETE FROM users WHERE user_id IN (:a, :b)"),
                    {"a": existing_user, "b": fresh_user},
                )
                conn.commit()
        finally:
            engine.dispose()
            holder.dispose()
