"""The kind of a workspace is read from its column alone (#3378). No database."""

from __future__ import annotations

import ast
from pathlib import Path
from typing import Any

from sqlalchemy import CheckConstraint, String
from sqlalchemy.dialects import postgresql
from sqlalchemy.orm import aliased

from models.auth import WORKSPACE_KIND_PROFILE, WORKSPACE_KIND_STANDARD, Workspace
from services import workspace_kind
from services.workspace_kind import is_standard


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
