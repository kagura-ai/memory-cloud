"""DB contract for f99 (#3378): the kind of a workspace.

- upgrade adds ``workspaces.host_profile_id`` (existing rows stay NULL), its
  CHECK (validated) and the partial unique index; an interrupted upgrade (the
  index left INVALID) is finished by running it again;
- one live workspace per owner and profile; standard and soft-deleted rows are
  not limited; a malformed id and ``default`` are refused;
- downgrade refuses, before changing anything, while a row has a value
  (soft-deleted rows too), also when the target is a lower revision; otherwise
  it drops the three and keeps the workspaces.

No code path writes the column: the tests set it with SQL.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.exc import DataError, IntegrityError

from alembic import command
from db.migration_helpers import WORKSPACE_KIND_REVISION
from tests.integration.test_alembic_migrations import (
    _alembic_at_test_db,
    _get_alembic_config,
    _reset_alembic_state,
    _sync_engine,
)

_MIGRATION_PATH = (
    Path(__file__).resolve().parents[2] / "alembic" / "versions" / f"{WORKSPACE_KIND_REVISION}.py"
)


def _migration_module():
    spec = importlib.util.spec_from_file_location("_f99_3378_migration", _MIGRATION_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_MODULE = _migration_module()
F99_REV = _MODULE.revision
PRIOR_REV = _MODULE.down_revision
_REFUSAL = "cannot go below f99_"


def _upgrade(rev: str) -> None:
    with _alembic_at_test_db():
        command.upgrade(_get_alembic_config(), rev)


def _downgrade(rev: str) -> None:
    with _alembic_at_test_db():
        command.downgrade(_get_alembic_config(), rev)


def _shape(conn: Connection) -> dict[str, object]:
    """What the revision adds, as the catalog shows it."""
    column = conn.execute(
        text(
            "SELECT is_nullable, data_type, character_maximum_length, column_default"
            " FROM information_schema.columns"
            " WHERE table_name = 'workspaces' AND column_name = 'host_profile_id'"
        )
    ).one_or_none()
    index = conn.execute(
        text(
            "SELECT i.indisvalid, i.indisunique, pg_get_expr(i.indpred, i.indrelid) AS pred"
            " FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid"
            " WHERE c.relname = 'ux_workspaces_owner_host_profile'"
        )
    ).one_or_none()
    return {
        "column": tuple(column) if column else None,
        "check_validated": conn.scalar(
            text(
                "SELECT convalidated FROM pg_constraint"
                " WHERE conname = 'valid_workspace_host_profile_id'"
            )
        ),
        "index": tuple(index) if index else None,
    }


ABSENT = {"column": None, "check_validated": None, "index": None}
PRESENT = {
    "column": ("YES", "character varying", 64, None),
    "check_validated": True,
    "index": (True, True, "((host_profile_id IS NOT NULL) AND (deleted_at IS NULL))"),
}


def _seed(conn: Connection, *owners_and_deleted: tuple[str, bool]) -> list[str]:
    ids = []
    for owner, deleted in owners_and_deleted:
        workspace_id = str(uuid4())
        conn.execute(
            text(
                "INSERT INTO workspaces (id, name, owner_user_id, plan_name, deleted_at)"
                " VALUES (:id, :n, :owner, 'free', CASE WHEN :deleted THEN now() END)"
            ),
            {"id": workspace_id, "n": "f99", "owner": owner, "deleted": deleted},
        )
        ids.append(workspace_id)
    return ids


def _delete(engine: Engine, ids: list[str]) -> None:
    with engine.begin() as conn:
        for workspace_id in ids:
            conn.execute(text("DELETE FROM workspaces WHERE id = :id"), {"id": workspace_id})


def _set(engine: Engine, workspace_id: str, value: str | None) -> None:
    with engine.begin() as conn:
        conn.execute(
            text("UPDATE workspaces SET host_profile_id = :v WHERE id = :id"),
            {"v": value, "id": workspace_id},
        )


def _values(conn: Connection, ids: list[str]) -> list[str | None]:
    return [
        conn.execute(
            text("SELECT host_profile_id FROM workspaces WHERE id = :id"), {"id": workspace_id}
        ).scalar_one()
        for workspace_id in ids
    ]


def _version(conn: Connection) -> str:
    return conn.execute(text("SELECT version_num FROM alembic_version")).scalar_one()


class TestF99WorkspaceKind:
    def test_revision_ids(self) -> None:
        assert F99_REV == WORKSPACE_KIND_REVISION
        assert len(F99_REV) <= 32
        assert PRIOR_REV == "f98_3346_memory_source"

    def test_upgrade_rerun_downgrade_round_trip(self) -> None:
        _reset_alembic_state()
        a, b = (f"f99-{uuid4().hex[:8]}" for _ in range(2))
        ids: list[str] = []
        engine = _sync_engine()
        try:
            _upgrade(PRIOR_REV)
            with engine.begin() as conn:
                assert _shape(conn) == ABSENT
                ids = _seed(conn, (a, False), (a, False), (a, True), (b, False))
            a_first, a_second, a_deleted, b_only = ids

            _upgrade(F99_REV)
            with engine.begin() as conn:
                assert _shape(conn) == PRESENT
                # Nothing is backfilled.
                assert (
                    conn.scalar(
                        text("SELECT count(*) FROM workspaces WHERE host_profile_id IS NOT NULL")
                    )
                    == 0
                )

            # One live workspace per owner and profile.
            _set(engine, a_first, "second")
            with pytest.raises(IntegrityError, match="ux_workspaces_owner_host_profile"):
                _set(engine, a_second, "second")
            _set(engine, a_second, "third")
            _set(engine, a_deleted, "second")
            _set(engine, b_only, "second")
            # Standard workspaces are not limited.
            _set(engine, a_second, None)
            with engine.begin() as conn:
                ids += _seed(conn, (a, False))

            # The CHECK: an id HOST_PROFILES accepts, never the reserved one.
            for refused in ("Second", "", "-x", "default"):
                with pytest.raises(IntegrityError, match="valid_workspace_host_profile_id"):
                    _set(engine, b_only, refused)
            # The column's length refuses 65 characters before the CHECK is read.
            with pytest.raises(DataError):
                _set(engine, b_only, "x" * 65)
            for accepted in ("a", "second.example-1_x", "x" * 64):
                _set(engine, b_only, accepted)
            _set(engine, b_only, "second")

            # An interrupted upgrade, the version still at the prior revision.
            with engine.begin() as conn:
                conn.execute(
                    text(
                        "UPDATE pg_index SET indisvalid = false"
                        " WHERE indexrelid = 'ux_workspaces_owner_host_profile'::regclass"
                    )
                )
            with _alembic_at_test_db():
                command.stamp(_get_alembic_config(), PRIOR_REV)
            _upgrade(F99_REV)
            with engine.begin() as conn:
                assert _shape(conn) == PRESENT
                assert _values(conn, ids) == ["second", None, "second", "second", None]

            # Refused while a row has a value; nothing changed.
            with pytest.raises(RuntimeError, match=_REFUSAL):
                _downgrade(PRIOR_REV)
            with engine.begin() as conn:
                assert _shape(conn) == PRESENT
                assert _values(conn, ids) == ["second", None, "second", "second", None]
                assert _version(conn) == F99_REV

            # A soft-deleted row alone is enough.
            _set(engine, a_first, None)
            _set(engine, b_only, None)
            with pytest.raises(RuntimeError, match=_REFUSAL):
                _downgrade(PRIOR_REV)
            with engine.begin() as conn:
                assert _shape(conn) == PRESENT
                assert _values(conn, ids) == [None, None, "second", None, None]

            _set(engine, a_deleted, None)
            _downgrade(PRIOR_REV)
            with engine.begin() as conn:
                assert _shape(conn) == ABSENT
                assert _version(conn) == PRIOR_REV
                kept = conn.scalar(
                    text("SELECT count(*) FROM workspaces WHERE owner_user_id IN (:a, :b)"),
                    {"a": a, "b": b},
                )
                assert kept == len(ids)

            _upgrade(F99_REV)
            with engine.begin() as conn:
                assert _shape(conn) == PRESENT
        finally:
            _upgrade("head")
            _delete(engine, ids)
            engine.dispose()

    def test_a_lower_target_is_refused_before_anything_changes(self) -> None:
        """Below f98 too: f98's and f97's floors run after the column is gone."""
        _reset_alembic_state()
        target = "f97_3345_measurement_memory_link"
        ids: list[str] = []
        engine = _sync_engine()

        def _source_ref(conn: Connection) -> int | None:
            return conn.scalar(
                text(
                    "SELECT 1 FROM information_schema.columns"
                    " WHERE table_name = 'memories' AND column_name = 'source_ref'"
                )
            )

        try:
            _upgrade("head")
            with engine.begin() as conn:
                ids = _seed(conn, (f"f99-{uuid4().hex[:8]}", False))
            _set(engine, ids[0], "second")

            with pytest.raises(RuntimeError, match=_REFUSAL):
                _downgrade(target)
            with engine.begin() as conn:
                assert _shape(conn) == PRESENT
                assert _source_ref(conn) == 1
                assert _values(conn, ids) == ["second"]

            _set(engine, ids[0], None)
            _downgrade(target)
            with engine.begin() as conn:
                assert _shape(conn) == ABSENT
                assert _source_ref(conn) is None
                assert _version(conn) == target
        finally:
            _upgrade("head")
            _delete(engine, ids)
            engine.dispose()
