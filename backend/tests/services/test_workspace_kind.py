"""The kind of a workspace is read from its column alone (#3378). No database."""

from __future__ import annotations

import ast
import re
from pathlib import Path
from typing import Any
from uuid import uuid4

from sqlalchemy import CheckConstraint, String, create_engine, func, select
from sqlalchemy.dialects import postgresql
from sqlalchemy.orm import Session, aliased
from sqlalchemy.schema import CreateTable

from config import host_profiles
from db.migration_helpers import WORKSPACE_KIND_REVISION
from models.auth import WORKSPACE_KIND_PROFILE, WORKSPACE_KIND_STANDARD, User, Workspace
from services import workspace_kind
from services.workspace_kind import is_standard

_REVISION_FILE = (
    Path(__file__).resolve().parents[2] / "alembic" / "versions" / f"{WORKSPACE_KIND_REVISION}.py"
)


def _sql(clause: Any) -> str:
    return str(clause.compile(dialect=postgresql.dialect()))


def test_is_standard_is_the_null_test() -> None:
    assert _sql(is_standard()) == "workspaces.host_profile_id IS NULL"
    assert _sql(is_standard(aliased(Workspace, name="w"))) == "w.host_profile_id IS NULL"


def test_kind_follows_the_column() -> None:
    """An unflushed row built without the column is standard."""
    assert (WORKSPACE_KIND_STANDARD, WORKSPACE_KIND_PROFILE) == ("standard", "profile")
    assert Workspace(name="w", owner_user_id="u").kind == "standard"
    assert Workspace(name="w", owner_user_id="u", host_profile_id="second").kind == "profile"


def test_the_model_declares_the_index_and_the_check() -> None:
    table = Workspace.__table__
    index = next(i for i in table.indexes if i.name == "ux_workspaces_owner_host_profile")
    assert index.unique
    assert [c.name for c in index.columns] == ["owner_user_id", "host_profile_id"]
    assert str(index.dialect_options["postgresql"]["where"]) == (
        "host_profile_id IS NOT NULL AND deleted_at IS NULL"
    )
    assert "valid_workspace_host_profile_id" in {
        c.name for c in table.constraints if isinstance(c, CheckConstraint)
    }
    column = table.c.host_profile_id
    assert column.nullable
    assert isinstance(column.type, String) and column.type.length == 64
    assert column.default is None and column.server_default is None


def test_the_check_is_part_of_the_postgresql_table() -> None:
    ddl = str(CreateTable(Workspace.__table__).compile(dialect=postgresql.dialect()))
    assert (
        "CONSTRAINT valid_workspace_host_profile_id CHECK (host_profile_id IS NULL OR "
        "(host_profile_id ~ '^[a-z0-9][a-z0-9._-]{0,63}$' AND host_profile_id <> 'default'))"
    ) in ddl


def test_the_check_and_the_column_follow_the_settings_parser() -> None:
    """An id that ``HOST_PROFILES`` accepts can be stored, and no other id."""
    check = next(
        c
        for c in Workspace.__table__.constraints
        if isinstance(c, CheckConstraint) and c.name == "valid_workspace_host_profile_id"
    )
    sql = str(check.sqltext)
    pattern = "'^" + host_profiles._ID_RE.pattern + "$'"
    assert re.findall(r"host_profile_id ~ ('[^']*')", sql) == [pattern]
    reserved = f"host_profile_id <> '{host_profiles.DEFAULT_PROFILE_ID}'"
    assert re.findall(r"host_profile_id <> '[^']*'", sql) == [reserved]

    revision = _REVISION_FILE.read_text(encoding="utf-8")
    assert f"host_profile_id ~ {pattern}" in revision
    assert reserved in revision

    column_type = Workspace.__table__.c.host_profile_id.type
    assert isinstance(column_type, String) and column_type.length is not None
    accepted = [
        n for n in range(column_type.length * 2 + 1) if host_profiles._ID_RE.fullmatch("a" * n)
    ]
    assert max(accepted) == column_type.length


def test_the_tables_can_be_created_on_sqlite() -> None:
    """Several API tests build a few tables on SQLite, which has no ``~``.

    The unique index is not partial there; the NULLs of standard workspaces
    are distinct, so one owner still has any number of them.
    """
    engine = create_engine("sqlite://")
    try:
        User.__table__.create(engine)
        Workspace.__table__.create(engine)
        with Session(engine) as db:
            db.add_all(Workspace(id=uuid4(), name=name, owner_user_id="u") for name in ("a", "b"))
            db.commit()
            assert db.scalar(select(func.count()).select_from(Workspace)) == 2
    finally:
        engine.dispose()


def test_the_module_reads_no_setting() -> None:
    """A workspace keeps its kind when its profile leaves ``HOST_PROFILES``."""
    tree = ast.parse(Path(workspace_kind.__file__).read_text(encoding="utf-8"))
    imported = {
        node.module or "" for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)
    } | {
        alias.name
        for node in ast.walk(tree)
        if isinstance(node, ast.Import)
        for alias in node.names
    }
    assert "models.auth" in imported
    assert not {name for name in imported if name.split(".")[0] == "config"}
