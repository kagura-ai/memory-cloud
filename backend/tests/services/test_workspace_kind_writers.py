"""One function under ``backend/src`` writes ``workspaces.host_profile_id`` (#3378).

The column is set once, in the ``Workspace(...)`` constructor of the allocation
of the workspace of a host profile
(``services.profile_workspace.ensure_profile_workspace``, #3384), and never
updated; everything else reads it (``Workspace.kind``,
``services.workspace_kind``). The scan is by name and stricter than needed on
purpose: a call with a ``host_profile_id=`` keyword or a dict with that key is
reported whatever it is passed to, because the dict may reach an INSERT or
UPDATE through a variable. A place that is no write is added to ``ALLOWED`` with
the reason. SQL text is not parsed. No database.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

SRC_ROOT = Path(__file__).resolve().parents[2] / "src"
_NAME = "host_profile_id"

# file -> reported places. One: the allocation (#3384) sets the column in the
# ``Workspace(...)`` constructor. Any other place is reported. The declaration
# in ``models/auth.py`` is an annotated class attribute and
# ``db/migration_helpers.py`` names the column in read-only SQL text; the scan
# reports neither.
ALLOWED: dict[str, int] = {"services/profile_workspace.py": 1}


def _is_name(node: ast.AST | None) -> bool:
    """The string ``"host_profile_id"`` or an attribute ``<x>.host_profile_id``."""
    if isinstance(node, ast.Constant):
        return node.value == _NAME
    return isinstance(node, ast.Attribute) and node.attr == _NAME


def _writes(tree: ast.AST) -> list[int]:
    """Lines that set ``host_profile_id`` or hand a value for it to a call."""
    lines: list[int] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            # Workspace(host_profile_id=...), .values(host_profile_id=...)
            lines += [k.value.lineno for k in node.keywords if k.arg == _NAME]
            if (
                isinstance(node.func, ast.Name)
                and node.func.id == "setattr"
                and len(node.args) > 1
                and _is_name(node.args[1])
            ):
                lines.append(node.lineno)
        elif isinstance(node, ast.Attribute):
            # ws.host_profile_id = ..., also in a tuple or an augmented assignment
            if node.attr == _NAME and isinstance(node.ctx, ast.Store):
                lines.append(node.lineno)
        elif isinstance(node, ast.Subscript):
            # values["host_profile_id"] = ...
            if isinstance(node.ctx, ast.Store) and _is_name(node.slice):
                lines.append(node.lineno)
        elif isinstance(node, ast.Dict):
            # .values({"host_profile_id": ...}), {Workspace.host_profile_id: ...}
            lines += [key.lineno for key in node.keys if key is not None and _is_name(key)]
    return sorted(lines)


def test_only_the_allocation_writes_the_column() -> None:
    sites = {
        path.relative_to(SRC_ROOT).as_posix(): lines
        for path in sorted(SRC_ROOT.rglob("*.py"))
        if (lines := _writes(ast.parse(path.read_text(encoding="utf-8"))))
    }
    assert {file: len(lines) for file, lines in sites.items()} == ALLOWED, sites


@pytest.mark.parametrize(
    "source",
    [
        "Workspace(name='w', host_profile_id=p)",
        "ws.host_profile_id = p",
        "ws.host_profile_id: str = p",
        "ws.name, ws.host_profile_id = n, p",
        "setattr(ws, 'host_profile_id', p)",
        "update(Workspace).where(c).values(host_profile_id=p)",
        "insert(Workspace).values({'host_profile_id': p})",
        "update(Workspace).values({Workspace.host_profile_id: p})",
        "db.execute(insert(Workspace), [{'name': n, 'host_profile_id': p}])",
        "stmt.on_conflict_do_update(index_elements=e, set_={'host_profile_id': p})",
        "values['host_profile_id'] = p",
    ],
)
def test_the_scan_reports_a_write(source: str) -> None:
    assert _writes(ast.parse(source)) == [1]


@pytest.mark.parametrize(
    "source",
    [
        "kind = ws.host_profile_id",
        "ws.host_profile_id is None",
        "select(Workspace.host_profile_id).where(Workspace.host_profile_id == p)",
        "getattr(ws, 'host_profile_id')",
        "row['host_profile_id']",
        "Index('ux', 'owner_user_id', 'host_profile_id', unique=True)",
        "class W:\n    host_profile_id: Mapped[str | None] = mapped_column(String(64))",
        "ws.owner_user_id = p",
    ],
)
def test_the_scan_ignores_a_read_and_the_declaration(source: str) -> None:
    assert _writes(ast.parse(source)) == []
