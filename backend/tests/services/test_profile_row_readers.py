"""Who asks for the kind of a workspace, and who refuses by it (#3394, #3396).

``is_profile_row`` and ``is_profile_workspace_id`` answer and refuse nothing, so
each use is a decision of its own; the two errors take any text as the name of
the operation. A refusal written with these by hand would be in no table of
``test_workspace_kind_structure.py`` and could name an operation outside
``RESTRICTED_ACTIONS``. The scan reads all of ``backend/src``: only the two
modules of the checks use them, the module that says which workspaces a request
reaches (#3423), and the two loops of the account erasure, which never hand on
a workspace of a host profile. No database.
"""

from __future__ import annotations

import ast

import pytest

from tests.services.test_workspace_kind_structure import _differences, _walk

_FORM = "The refusing form of the same module."
_FIXED = "The check of the fixed settings: the loaded row or the id."
_SIDE = "What a request of the default host reaches (#3423); the caller refuses."
_ERASURE = "Stops the erasure: the workspace is never handed on."

# (file, function) -> (uses of the two readers, reason). One entry per line.
# fmt: off
READERS: dict[tuple[str, str], tuple[int, str]] = {
    ("services/account_erasure_service.py", "_check_no_blocking_workspace_transfers"): (1, _ERASURE),
    ("services/account_erasure_service.py", "_handle_owned_workspaces"): (1, _ERASURE),
    ("services/fixed_settings.py", "assert_fixed_settings"): (2, _FIXED),
    ("services/workspace_kind.py", "assert_standard_workspace"): (1, _FORM),
    ("services/workspace_kind.py", "refuse_on_profile_workspace"): (1, _FORM),
    ("services/workspace_side.py", "id_in_scope"): (1, _SIDE),
    ("services/workspace_side.py", "row_in_scope"): (1, _SIDE),
}

# (file, function) -> (constructions of an error of the kind, reason).
REFUSALS: dict[tuple[str, str], tuple[int, str]] = {
    ("services/fixed_settings.py", "assert_fixed_settings"): (1, _FIXED),
    ("services/workspace_kind.py", "assert_standard_workspace"): (1, _FORM),
    ("services/workspace_kind.py", "refuse_on_profile_workspace"): (1, _FORM),
}
# fmt: on

READER_NAMES = {"is_profile_row", "is_profile_workspace_id"}
ERROR_NAMES = {"WorkspaceKindError", "WorkspaceKindRestrictedError", "FixedSettingError"}


def _named(node: ast.AST, names: set[str]) -> bool:
    return bool({getattr(node, "id", None), getattr(node, "attr", None)} & names)


def _renamed(node: ast.AST, names: set[str]) -> bool:
    """An import under another name: its uses would be out of sight."""
    return isinstance(node, ast.alias) and node.asname is not None and node.name in names


def _uses(tree: ast.AST, names: set[str] = READER_NAMES) -> list[tuple[str, int]]:
    """(function, line) of each mention of a reader outside an import, called or handed on."""
    return [
        (function, getattr(node, "lineno", 0))
        for node, function in _walk(tree)
        if _named(node, names) or _renamed(node, names)
    ]


def _constructions(tree: ast.AST, names: set[str] = ERROR_NAMES) -> list[tuple[str, int]]:
    """(function, line) of each error built; an ``except`` or ``isinstance`` is none."""
    return [
        (function, getattr(node, "lineno", 0))
        for node, function in _walk(tree)
        if (isinstance(node, ast.Call) and _named(node.func, names)) or _renamed(node, names)
    ]


def test_every_reader_of_the_kind_is_pinned() -> None:
    differs = _differences(_uses, READERS)
    assert not differs, differs


def test_every_refusal_by_the_kind_is_pinned() -> None:
    differs = _differences(_constructions, REFUSALS)
    assert not differs, differs


@pytest.mark.parametrize(
    ("source", "uses", "constructions"),
    [
        ("if not admins or is_profile_row(ws): pass", 1, 0),
        ("workspace_kind.is_profile_row(ws)", 1, 0),
        ("await is_profile_workspace_id(db, wid)", 1, 0),
        ("any(map(is_profile_row, rows))", 1, 0),
        ("from services.workspace_kind import is_profile_row", 0, 0),
        ("from services.workspace_kind import is_profile_row as profile", 1, 0),
        ("is_standard(ws)", 0, 0),
        ("raise WorkspaceKindRestrictedError('any_text')", 0, 1),
        ("raise exceptions.FixedSettingError(('is_public',))", 0, 1),
        ("from utils.exceptions import FixedSettingError as Refused", 0, 1),
        ("isinstance(exc, WorkspaceKindError)", 0, 0),
    ],
)
def test_the_scans(source: str, uses: int, constructions: int) -> None:
    tree = ast.parse(source)
    assert _uses(tree) == [("<module>", 1)] * uses
    assert _constructions(tree) == [("<module>", 1)] * constructions
