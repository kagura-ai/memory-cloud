"""#3264 (f92): the announcement prompt stamp and the ``prompt`` consent source.

1. The upgrade adds ``users.announcement_prompt_seen_at`` (TIMESTAMP NULL, no
   default) and re-adds the CHECK ``valid_announcement_consent_source`` with
   four sources, validated; it locks no table but those two (it runs while
   ``contexts`` is held in ``ACCESS EXCLUSIVE`` by another transaction).
2. A row that existed reads NULL; an INSERT that does not name the column (the
   previous release's code) gets NULL; ``source = 'prompt'`` is accepted, an
   unknown source is refused.
3. A rerun after an interrupted upgrade keeps the stored stamp; downgrade
   recodes ``prompt`` rows to ``settings`` (value, version and time kept),
   restores the three-source CHECK (validated) and drops the column; the
   upgrade runs again.

Not executed in the local unit run — needs the DB container.
"""

from __future__ import annotations

import re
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

REVISION = "f92_3264_announcement_prompt"
BEFORE = "f91_3260_daily_limit_resets"

_INSERT_USER = (
    "INSERT INTO users (email, user_id, role, timezone, locale, is_initial_admin) "
    "VALUES (:email, :user_id, 'user', 'UTC', 'en', false)"
)
_INSERT_CONSENT = (
    "INSERT INTO announcement_email_consents (user_id, value, wording_version, source) "
    "VALUES (:user_id, :value, :version, :source)"
)
_COLUMN = (
    "SELECT is_nullable, data_type, column_default FROM information_schema.columns "
    "WHERE table_name = 'users' AND column_name = 'announcement_prompt_seen_at'"
)
_STAMP = "SELECT announcement_prompt_seen_at FROM users WHERE user_id = :user_id"
_CHECK = (
    "SELECT convalidated, pg_get_constraintdef(oid) FROM pg_constraint "
    "WHERE conname = 'valid_announcement_consent_source'"
)
_HISTORY = (
    "SELECT value, wording_version, source FROM announcement_email_consents "
    "WHERE user_id = :user_id ORDER BY id"
)


def _check(conn) -> tuple[bool, set[str]]:
    validated, definition = conn.execute(text(_CHECK)).one()
    return validated, set(re.findall(r"'([^']+)'", definition))


def _consent(conn, user_id: str, *, source: str, value: bool = False, version=None) -> None:
    conn.execute(
        text(_INSERT_CONSENT),
        {"user_id": user_id, "value": value, "version": version, "source": source},
    )


def test_f92_round_trip_prompt_stamp_and_source() -> None:
    _reset_alembic_state()
    engine = _sync_engine()
    holder = _sync_engine()
    tag = uuid.uuid4().hex[:8]
    existing, fresh = f"f92-old-{tag}", f"f92-new-{tag}"
    try:
        _upgrade_to(BEFORE)
        with engine.connect() as conn:
            assert conn.execute(text(_COLUMN)).all() == []
            assert _check(conn) == (True, {"signup", "settings", "unsubscribe_link"})
            conn.execute(
                text(_INSERT_USER), {"email": f"{existing}@test.invalid", "user_id": existing}
            )
            _consent(conn, existing, source="signup", value=True, version="2026-11")
            conn.commit()

        with holder.connect() as lock_conn:
            lock_tx = lock_conn.begin()
            lock_conn.execute(text("LOCK TABLE contexts IN ACCESS EXCLUSIVE MODE"))
            try:
                _upgrade_to(REVISION)
            finally:
                lock_tx.rollback()

        with engine.connect() as conn:
            assert tuple(conn.execute(text(_COLUMN)).one()) == (
                "YES",
                "timestamp without time zone",
                None,
            )
            assert _check(conn) == (True, {"signup", "settings", "unsubscribe_link", "prompt"})
            assert conn.execute(text(_STAMP), {"user_id": existing}).scalar_one() is None
            # The previous release's INSERTs do not name the column.
            conn.execute(text(_INSERT_USER), {"email": f"{fresh}@test.invalid", "user_id": fresh})
            assert conn.execute(text(_STAMP), {"user_id": fresh}).scalar_one() is None
            _consent(conn, fresh, source="prompt", value=False, version="2026-11")
            _consent(conn, fresh, source="prompt", value=True, version="2026-11")
            conn.execute(
                text(
                    "UPDATE users SET announcement_prompt_seen_at = "
                    "TIMESTAMP '2026-12-01 10:00:00' WHERE user_id = :user_id"
                ),
                {"user_id": fresh},
            )
            conn.commit()

        with engine.connect() as conn:
            with pytest.raises(IntegrityError, match="valid_announcement_consent_source"):
                _consent(conn, fresh, source="api")
            conn.rollback()

        # A rerun after an interrupted upgrade keeps the stored stamp.
        with engine.begin() as conn:
            conn.execute(text("UPDATE alembic_version SET version_num = :v"), {"v": BEFORE})
        _upgrade_to(REVISION)
        with engine.connect() as conn:
            stamp = conn.execute(text(_STAMP), {"user_id": fresh}).scalar_one()
            assert stamp is not None and stamp.isoformat() == "2026-12-01T10:00:00"
            assert _check(conn) == (True, {"signup", "settings", "unsubscribe_link", "prompt"})

        _downgrade_to(BEFORE)
        with engine.connect() as conn:
            assert conn.execute(text(_COLUMN)).all() == []
            assert _check(conn) == (True, {"signup", "settings", "unsubscribe_link"})
            # The answers stay; only where they came from is recoded.
            assert [tuple(r) for r in conn.execute(text(_HISTORY), {"user_id": fresh})] == [
                (False, "2026-11", "settings"),
                (True, "2026-11", "settings"),
            ]
            assert [tuple(r) for r in conn.execute(text(_HISTORY), {"user_id": existing})] == [
                (True, "2026-11", "signup"),
            ]
            with pytest.raises(IntegrityError, match="valid_announcement_consent_source"):
                _consent(conn, fresh, source="prompt")
            conn.rollback()

        _upgrade_to(REVISION)
        with engine.connect() as conn:
            assert conn.execute(text(_COLUMN)).one()[0] == "YES"
            assert _check(conn) == (True, {"signup", "settings", "unsubscribe_link", "prompt"})
    finally:
        try:
            _reset_alembic_state()
            _upgrade_to("head")
            with engine.connect() as conn:
                conn.execute(
                    text("DELETE FROM users WHERE user_id IN (:a, :b)"),
                    {"a": existing, "b": fresh},
                )
                conn.commit()
        finally:
            engine.dispose()
            holder.dispose()
