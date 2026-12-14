"""Migration round trip for f82_3165_mae_people (#3165).

1. upgrade adds ``credential_id`` / ``client_id`` / ``auth_session_ref`` /
   ``context_private`` (nullable, no default), appends ``'export'`` to
   ``valid_mae_operation`` (validated) and widens the append-only function's
   carve-out with ``auth_session_ref`` only;
2. the previous release's writes still work on the migrated schema: an
   INSERT that names none of the new columns, and its four-column erasure
   UPDATE;
3. downgrade keeps the four columns and their data, restores the
   four-column function, and keeps the wider CHECK (with ``'export'``) while
   an ``export`` row exists, so the previous release's erasure UPDATE still
   passes the CHECK on that row; erasure then leaves ``auth_session_ref`` set
   (the documented residual);
4. upgrade, downgrade, upgrade is idempotent.

The rows are left in place: the next run's ``_reset_alembic_state()`` drops
the schema with them. Not executed in the local unit run — needs the DB
container.
"""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from tests.integration.test_alembic_migrations import (
    _downgrade_to,
    _mae_check,
    _mae_check_validated,
    _reset_alembic_state,
    _sync_engine,
    _upgrade_to,
)

REVISION = "f82_3165_mae_people"
PRIOR = "f81_3118_resource_rows"
NEW_COLUMNS = {
    "credential_id": ("character varying", 64),
    "client_id": ("character varying", 48),
    "auth_session_ref": ("character varying", 32),
    "context_private": ("boolean", None),
}

# The previous release's INSERT and erasure UPDATE, as it issues them.
_OLD_INSERT = (
    "INSERT INTO memory_access_events "
    "(workspace_id, user_id, principal_type, agent_id, session_id, surface, operation, outcome) "
    "VALUES (:ws, :uid, 'api_key', :agent, 'sess', 'mcp', 'recall', 'success')"
)
_OLD_ERASURE = (
    "UPDATE memory_access_events SET user_id = :pseudo, session_id = NULL, run_id = NULL, "
    'event_metadata = \'{"redacted": "erased_subject"}\'::jsonb WHERE user_id = :uid'
)


def _columns(conn) -> dict[str, tuple[str, int | None, str, str | None]]:
    rows = conn.execute(
        text(
            "SELECT column_name, data_type, character_maximum_length, is_nullable, "
            "column_default FROM information_schema.columns "
            "WHERE table_name = 'memory_access_events'"
        )
    ).all()
    return {r[0]: (r[1], r[2], r[3], r[4]) for r in rows}


def _insert_person_row(conn, uid: str, operation: str = "reference") -> None:
    conn.execute(
        text(
            "INSERT INTO memory_access_events "
            "(workspace_id, user_id, principal_type, surface, operation, outcome, "
            " credential_id, client_id, auth_session_ref, context_private) "
            "VALUES (:ws, :uid, 'session', 'rest', :op, 'success', "
            " 'akey_x', 'client-1', :ref, false)"
        ),
        {"ws": str(uuid.uuid4()), "uid": uid, "op": operation, "ref": "a" * 32},
    )


def _update_refused(engine, sql: str, params: dict) -> bool:
    with engine.connect() as conn:
        try:
            conn.execute(text(sql), params)
        except DBAPIError as exc:
            conn.rollback()
            assert getattr(exc.orig, "sqlstate", None) == "23001" or "append-only" in str(exc)
            return True
        conn.rollback()
        return False


def test_f82_round_trip() -> None:
    _reset_alembic_state()
    engine = _sync_engine()
    uid = f"f82-person-{uuid.uuid4().hex[:8]}"
    old_uid = f"f82-agent-{uuid.uuid4().hex[:8]}"
    try:
        _upgrade_to(PRIOR)
        with engine.connect() as conn:
            assert not set(NEW_COLUMNS) & set(_columns(conn))
            assert "'export'" not in _mae_check(conn)

        _upgrade_to(REVISION)
        with engine.connect() as conn:
            columns = _columns(conn)
            for name, (data_type, length) in NEW_COLUMNS.items():
                assert columns[name] == (data_type, length, "YES", None), name
            check = _mae_check(conn)
            assert check.index("'recall_nearby'") < check.index("'export'")
            assert _mae_check_validated(conn) is True

            # The previous release's INSERT and erasure UPDATE still work.
            conn.execute(
                text(_OLD_INSERT),
                {"ws": str(uuid.uuid4()), "uid": old_uid, "agent": str(uuid.uuid4())},
            )
            _insert_person_row(conn, uid, operation="export")
            conn.commit()
            erased = conn.execute(text(_OLD_ERASURE), {"pseudo": "p" * 64, "uid": old_uid})
            assert erased.rowcount == 1
            conn.commit()

        # The carve-out: auth_session_ref alone may change; the rest never.
        assert not _update_refused(
            engine,
            "UPDATE memory_access_events SET auth_session_ref = NULL WHERE user_id = :u",
            {"u": uid},
        )
        for column, value in (
            ("credential_id", "'akey_y'"),
            ("client_id", "'client-2'"),
            ("context_private", "true"),
        ):
            assert _update_refused(
                engine,
                f"UPDATE memory_access_events SET {column} = {value} WHERE user_id = :u",  # noqa: S608 - fixed literals
                {"u": uid},
            ), column
        with engine.connect() as conn:
            with pytest.raises(DBAPIError, match="append-only"):
                conn.execute(
                    text("DELETE FROM memory_access_events WHERE user_id = :u"), {"u": uid}
                )
            conn.rollback()

        # Downgrade with an export row present: columns and rows kept, the
        # wider CHECK kept (validated), four-column function back.
        _downgrade_to(PRIOR)
        with engine.connect() as conn:
            assert set(NEW_COLUMNS) <= set(_columns(conn))
            kept = conn.execute(
                text(
                    "SELECT operation, credential_id FROM memory_access_events WHERE user_id = :u"
                ),
                {"u": uid},
            ).one()
            assert tuple(kept) == ("export", "akey_x")
            assert "'export'" in _mae_check(conn)
            assert _mae_check_validated(conn) is True

            # The previous release erases the account that has the export
            # row: a NOT VALID CHECK without 'export' would refuse this UPDATE.
            export_pseudo = "e" * 64
            assert (
                conn.execute(text(_OLD_ERASURE), {"pseudo": export_pseudo, "uid": uid}).rowcount
                == 1
            )
            conn.commit()
            erased_export = conn.execute(
                text(
                    "SELECT operation, auth_session_ref FROM memory_access_events "
                    "WHERE user_id = :p"
                ),
                {"p": export_pseudo},
            ).one()
            assert tuple(erased_export) == ("export", "a" * 32)  # the residual

            # Erasure by the previous release on the downgraded function: it
            # succeeds and leaves auth_session_ref set (the residual).
            second = f"f82-residual-{uuid.uuid4().hex[:8]}"
            _insert_person_row(conn, second)
            conn.commit()
            assert (
                conn.execute(text(_OLD_ERASURE), {"pseudo": "q" * 64, "uid": second}).rowcount == 1
            )
            conn.commit()
            ref = conn.execute(
                text("SELECT auth_session_ref FROM memory_access_events WHERE user_id = :p"),
                {"p": "q" * 64},
            ).scalar_one()
            assert ref == "a" * 32
        # The four-column function refuses the new scrub.
        assert _update_refused(
            engine,
            "UPDATE memory_access_events SET auth_session_ref = NULL WHERE user_id = :p",
            {"p": "q" * 64},
        )

        # Upgrade again over kept columns: re-runnable, validated.
        _upgrade_to(REVISION)
        with engine.connect() as conn:
            assert _mae_check_validated(conn) is True
            assert set(NEW_COLUMNS) <= set(_columns(conn))
        assert not _update_refused(
            engine,
            "UPDATE memory_access_events SET auth_session_ref = NULL WHERE user_id = :p",
            {"p": "q" * 64},
        )
    finally:
        try:
            _upgrade_to("head")
        finally:
            engine.dispose()


def test_f82_downgrade_without_export_rows_validates() -> None:
    _reset_alembic_state()
    engine = _sync_engine()
    try:
        _upgrade_to(REVISION)
        _downgrade_to(PRIOR)
        with engine.connect() as conn:
            assert _mae_check_validated(conn) is True
            assert "'export'" not in _mae_check(conn)
        _upgrade_to(REVISION)
        _upgrade_to(REVISION)  # no-op at the revision
        with engine.connect() as conn:
            assert _mae_check_validated(conn) is True
    finally:
        try:
            _upgrade_to("head")
        finally:
            engine.dispose()
